#!/usr/bin/env python3
# Copyright (C) 2026 gestalt contributors
# SPDX-License-Identifier: AGPL-3.0-only
"""Runs Gestalt's suites and deliberate breaks on a node, so the laptop's cores stay free.

far.py HOST open                    checks HOST as Gestalt checks any host, then connects
far.py HOST connect                 connects again, to a node that passed since it started
far.py HOST build COMMIT [-j N]     sends the files of COMMIT, and builds them with their tests
far.py HOST suites COMMIT [-j N]    runs the suites of a built COMMIT, N at once
far.py HOST breaks COMMIT LIST [NAME...] [-j N] [--here M] [--limit S]
                                    runs the breaks of LIST on a built COMMIT, N at once there and
                                    M at once here, or those named alone
far.py HOST close                   ends the connection

HOST is an entry of ~/.ssh/config with pins of its own, or "here", this machine, which needs no
connection. LIST is a Python file whose LIST holds (name, path, old, new, {suite: [tests]}), and
after them the seconds a test may take, for a break that makes one endless. A break replaces old,
which the file holds once, with new; the tests named should notice it.

Only the files of a commit and broken copies of single files go to a node, once it passed Gestalt's
gate. What comes back is text."""

import argparse
import base64
import hashlib
import io
import json
import os
import queue
import re
import shlex
import subprocess
import sys
import tarfile
import threading
import time

ENGINE = os.environ.get("GESTALT", os.path.expanduser("~/gestalt"))
STATE = os.path.expanduser(os.environ.get("FAR_STATE", "~/.cache/gestalt-far"))
# Apple's ssh passes over a key that lives on a security key, even one the agent holds.
SSH = next((p for p in ("/opt/homebrew/bin/ssh", "/usr/local/bin/ssh") if os.path.exists(p)), "ssh")
# The arguments of the test programs that need some, and those that take names of tests as words.
WORDS = {"loop": ["tests/fixtures"], "digest": ["."], "sandbox": ["."],
         "vault": ["tests/fixtures"]}
PICKS = {"task", "worktree", "vault"}


def git(*args):
    return subprocess.run(["git", "-C", ENGINE, *args], capture_output=True, check=True).stdout


def full(commit):
    return git("rev-parse", "--verify", commit + "^{commit}").decode().strip()


def tree(commit):
    """The folder a commit is built in."""
    return full(commit)[:12]


class Node:
    """A node, over the one ssh connection that open made, or this machine."""

    def __init__(self, name):
        self.name = name
        self.here = name == "here"
        self.dir = f"{STATE}/{name}"
        self.known = self.dir + "/known_hosts"
        self.socket = self.dir + "/s"
        self.work = STATE + "/work" if self.here else "/work/far"
        os.makedirs(self.dir, mode=0o700, exist_ok=True)

    def options(self, strict):
        options = ["UserKnownHostsFile=" + self.known, "GlobalKnownHostsFile=/dev/null",
                   "HostKeyAlias=" + self.name, "HostKeyAlgorithms=ssh-ed25519",
                   "StrictHostKeyChecking=" + ("yes" if strict else "accept-new"),
                   "UpdateHostKeys=no", "BatchMode=yes", "ForwardAgent=no",
                   "ClearAllForwardings=yes"]
        return [word for option in options for word in ("-o", option)]

    def command(self, script):
        script = f"mkdir -p {self.work} && cd {self.work} && {script}"
        if self.here:
            return ["sh", "-c", script]
        # Without the open connection, a call fails rather than connect anew.
        return [SSH, *self.options(True), "-S", self.socket, "-o", "ControlMaster=no",
                "-o", "ProxyCommand=false", self.name, script]

    def run(self, script, data=None):
        return subprocess.run(self.command(script), input=data, capture_output=True)

    def text(self, script, data=None):
        p = self.run(script, data)
        if p.returncode:
            said = (p.stdout + p.stderr).decode(errors="replace")[-3000:]
            sys.exit(f"{self.name}: exit {p.returncode}\n{said}")
        return p.stdout.decode(errors="replace")

    def open(self):
        # Gestalt's own gate comes first: Intel's checks of the machine's quote, the measurements
        # the person pinned, and the ssh key the quote binds.
        if subprocess.run([ENGINE + "/build/gestalt", "host", "push", self.name],
                          cwd=ENGINE).returncode:
            sys.exit("the node did not pass, so nothing more goes there")
        self.connect()

    def connect(self):
        # A node makes its ssh key anew at each start, so one that started since its check shows
        # another key, and is refused here.
        with open(f"{ENGINE}/.gestalt/hosts/{self.name}.jsonl") as record:
            lines = [json.loads(line) for line in record if line.strip()]
        session = [line for line in lines if line.get("event") == "session"][-1]
        if not session.get("passed"):
            sys.exit("the last session with the node did not pass")
        for file in (self.known, self.socket):
            if os.path.lexists(file):
                os.remove(file)
        # The key this script sees, read without logging in, must be the one the quote bound.
        subprocess.run([SSH, *self.options(False), "-o", "PreferredAuthentications=none",
                        "-o", "ControlPath=none", self.name, "true"],
                       capture_output=True, timeout=60)
        keys = []
        if os.path.exists(self.known):
            with open(self.known) as known:
                keys = [line.split() for line in known]
        if (len(keys) != 1 or keys[0][1] != "ssh-ed25519" or
                hashlib.sha256(base64.b64decode(keys[0][2])).hexdigest() != session["host_key"]):
            sys.exit("the node shows another ssh key than the one its quote bound")
        print("the ssh key is the one the quote bound; touch your security key now", flush=True)
        if subprocess.run([SSH, *self.options(True), "-M", "-N", "-f", "-S", self.socket,
                           "-o", "ControlPersist=no", "-o", "ServerAliveInterval=30",
                           "-o", "ServerAliveCountMax=4", self.name]).returncode:
            sys.exit("no connection")
        print(self.text("nproc; grep -m1 'model name' /proc/cpuinfo; free -g | sed -n 2p; "
                        "uname -sr; clang++ --version | head -1").strip())

    def close(self):
        subprocess.run([SSH, "-S", self.socket, "-O", "exit", self.name], capture_output=True)


WANTED = """
  const auto wanted = [](const std::string& name) {
    const char* only = std::getenv("ONLY_TESTS");
    return only == nullptr || *only == '\\0' ||
           (" " + std::string(only) + " ").find(" " + name + " ") != std::string::npos;
  };"""


def picking(files):
    """The archive with a digest_test that runs the tests ONLY_TESTS names alone, when it is set:
    whole, it measures times that a busy machine spoils."""
    was = tarfile.open(fileobj=io.BytesIO(files))
    box = io.BytesIO()
    with tarfile.open(fileobj=box, mode="w") as now:
        for item in was.getmembers():
            content = was.extractfile(item).read() if item.isfile() else None
            if item.name == "tests/digest_test.cpp":
                text = content.decode()
                at = text.rindex("int main(")
                body, found = re.subn(r"^  (test_\w+)\((.*)\);$",
                                      r'  if (wanted("\1")) { \1(\2); }', text[at:], flags=re.M)
                if not found:
                    sys.exit("digest_test names its tests in another way now")
                first = body.index("{") + 1
                content = (text[:at] + body[:first] + WANTED + body[first:]).encode()
                item.size = len(content)
            now.addfile(item, io.BytesIO(content) if content is not None else None)
    return box.getvalue()


def build(node, commit, jobs):
    t = tree(commit)
    # The build names the engine by the files git tracks, so the tree is a repository there.
    node.text(f"rm -rf {t} && mkdir {t} && tar -x -C {t} && cd {t} && git init -q && git add -A && "
              "git -c user.name=t -c user.email=t@t commit -qm tree",
              picking(git("archive", full(commit))))
    # The libraries build once for each version of the file that names them and pins their sources.
    pins = hashlib.sha256(git("show", full(commit) + ":cmake/deps.cmake")).hexdigest()[:12]
    deps = f"{node.work}/deps-{pins}"
    compilers = "-DCMAKE_CXX_COMPILER=clang++ -DCMAKE_C_COMPILER=clang"  # half of GCC's time
    if node.here:
        deps, compilers = os.path.expanduser("~/.local/share/gestalt-deps"), ""
    elif node.run(f"test -e {deps}/done").returncode:
        began = time.time()
        node.text(f"rm -rf {deps}; mkdir {deps} && (cd {t} && cmake -DGESTALT_DEPS={deps} "
                  f"-P cmake/deps.cmake) > deps.log 2>&1 && rm -rf {deps}/work && "
                  f"touch {deps}/done || {{ tail -20 deps.log; exit 1; }}")
        print(f"{node.name}: the libraries built in {time.time() - began:.0f} s", flush=True)
    began = time.time()
    p = node.run(f"cd {t} && {{ cmake -S . -B build -DGESTALT_DEPS={deps} {compilers} "
                 "-DCMAKE_EXPORT_COMPILE_COMMANDS=ON -DCMAKE_OPTIMIZE_DEPENDENCIES=ON && "
                 f"cmake --build build -j {jobs} -- -k; }} > ../{t}.log 2>&1; c=$?; "
                 f"grep -E 'error|Error [0-9]' ../{t}.log | head -40; exit $c")
    print(f"{node.name}: {t} built in {time.time() - began:.0f} s, exit {p.returncode}", flush=True)
    if p.returncode:
        print(p.stdout.decode(errors="replace")[-6000:])
    return p.returncode == 0


def suites(node, commit, jobs):
    t = tree(commit)
    began = time.time()
    p = node.run(f"cd {t} && mkdir -p ../{t}-tmp ../{t}-config && TMPDIR=$PWD/../{t}-tmp "
                 f"XDG_CONFIG_HOME=$PWD/../{t}-config ctest --test-dir build --output-on-failure "
                 f"--no-tests=error -j {jobs}")
    out = p.stdout.decode(errors="replace")
    with open(f"{node.dir}/{t}-suites.txt", "w") as kept:
        kept.write(out + p.stderr.decode(errors="replace"))
    print(f"{node.name}: suites of {t}: exit {p.returncode} in {time.time() - began:.0f} s; " +
          "".join(re.findall(r"\d+% tests passed.*", out)))
    for line in out.split("\n"):
        if re.match(r"\s*\d+/\d+ Test", line) or line.startswith("failed"):
            print("  " + line[:260])
    return p.returncode == 0


# Compiles one break against the built tree, links it ahead of the libraries, and runs the tests
# that should notice; a line for each says how that ended. A compile is all processor and memory
# while a test mostly waits, so more breaks run at once than may compile.
GO = r"""cd @TREE@/build || exit 1
B=$PWD/../../b/@NAME@; S=$PWD/../../b/.slots; n=
say() { printf '%s\t%s\t%s\t%s\n' '@NAME@' "$1" "$2" "$3"; }
trap '[ -z "$n" ] || rmdir $S/$n; say done 0 ""' EXIT
while [ -z "$n" ]; do
  for i in $(seq 1 @SLOTS@); do mkdir $S/$i 2>/dev/null && { n=$i; break; }; done
  [ -n "$n" ] || sleep 0.2
done
sh -c @COMPILE@ > $B/compile.txt 2>&1 ||
  { say compile 1 "$(grep -m1 error $B/compile.txt | cut -c1-200)"; exit 0; }
@LINKS@rmdir $S/$n; n=
@SUITES@"""
LINK = r"""sh -c @LINK@ > $B/link.txt 2>&1 ||
  { say link 1 "$(tail -1 $B/link.txt | cut -c1-200)"; exit 0; }
"""
# The program stands apart from its temporary files, since a sandbox test lets a command read all
# that is beside it.
SUITE = r"""mkdir -p $B/@KIND@/t $B/@KIND@/c $B/@KIND@.d && mv $B/@KIND@.bin $B/@KIND@.d/
( cd @TREE@ && TMPDIR=$B/@KIND@/t XDG_CONFIG_HOME=$B/@KIND@/c ONLY_TESTS='@PICKED@' \
  ASAN_OPTIONS=detect_leaks=0:symbolize=0 timeout -k 5 @LIMIT@ $B/@KIND@.d/@KIND@.bin @WORDS@ \
) > $B/@KIND@.txt 2>&1; c=$?
rm -rf $B/@KIND@ $B/@KIND@.d
say @KIND@ $c "$( { grep -m1 '^failed' $B/@KIND@.txt ||
  grep -m1 -E 'ERROR|terminating|runtime error|no test' $B/@KIND@.txt ||
  tail -1 $B/@KIND@.txt; } | cut -c1-190)"
[ $c -eq 0 ] || exit 0
"""
# A broken engine leaves closed folders behind.
CLEAR = "if [ -d b ]; then chmod -R u+rwx b 2>/dev/null; rm -rf b; fi"


def filled(script, **values):
    for name, value in values.items():
        script = script.replace(f"@{name.upper()}@", str(value))
    return script


class Place:
    """One machine's share of the breaks: a runner there takes the next name whenever one ends."""

    def __init__(self, node, commit, todo, jobs, compiles):
        self.node, self.jobs, self.compiles = node, jobs, compiles
        self.began, self.took = {}, {}
        t = tree(commit)
        here = node.text(f"cd {t} && pwd -P").strip()
        commands = json.loads(node.text(f"cat {t}/build/compile_commands.json"))
        self.flags = {os.path.relpath(e["file"], here): e["command"] for e in commands}
        kinds = {kind for each in todo for kind in each["kinds"]}
        self.links = {kind: node.text(f"cat {t}/build/CMakeFiles/{kind}_test.dir/link.txt")
                      .split("\n")[0] for kind in kinds}
        box = io.BytesIO()
        with tarfile.open(fileobj=box, mode="w:gz") as send:
            for each in todo:
                for file, text in (("s.cpp", each["text"]), ("go.sh", self.script(here, each))):
                    item = tarfile.TarInfo(f"b/{each['name']}/{file}")
                    item.size = len(text.encode())
                    send.addfile(item, io.BytesIO(text.encode()))
        node.text(CLEAR + " && tar -xz && mkdir b/.slots", box.getvalue())

    def script(self, here, each):
        path, at = each["path"], f"{here}/../b/{each['name']}"
        whole = os.path.join(here, path)
        compile_ = re.sub(r"-o \S+", f"-o {at}/o.o", self.flags[path]).replace(whole, at + "/s.cpp")
        compile_ += f" -I{os.path.dirname(whole)} -I{here}/src -I{here}/tests"
        links = runs = ""
        for kind, tests in each["kinds"].items():
            link, own = self.links[kind], f"CMakeFiles/{kind}_test.dir/{path}.o"
            first = re.search(r"CMakeFiles/\S+\.o", link).group(0)
            link = (link.replace(own, at + "/o.o", 1) if own in link
                    else link.replace(first, f"{first} {at}/o.o", 1))
            link = re.sub(r"-o \S+", f"-o {at}/{kind}.bin", link, count=1)
            links += filled(LINK, link=shlex.quote(link))
            words = WORDS.get(kind, []) + (tests if kind in PICKS else [])
            runs += filled(SUITE, picked=" ".join(tests), limit=each["limit"], kind=kind,
                           words=" ".join(map(shlex.quote, words)))
        return filled(GO, suites=runs, links=links, compile=shlex.quote(compile_),
                      slots=self.compiles, tree=here, name=each["name"])

    def start(self, own, names, told):
        """Runs own, then what names gives, and tells how each ended in told."""
        runner = subprocess.Popen(
            self.node.command(f"xargs -P {self.jobs} -I NAME sh b/NAME/go.sh 2>/dev/null"),
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, errors="replace")

        def give():
            if runner.stdin.closed:
                return
            try:
                name = own.pop(0) if own else names.get_nowait()
            except queue.Empty:
                runner.stdin.close()
                return
            self.began[name] = time.time()
            runner.stdin.write(name + "\n")
            runner.stdin.flush()

        def read():
            for _ in range(self.jobs):
                give()
            for line in runner.stdout:
                if line.count("\t") != 3:
                    continue
                name, kind, code, why = line.rstrip("\n").split("\t")
                if kind == "done":
                    self.took[name] = time.time() - self.began[name]
                    give()
                else:
                    told.setdefault(name, []).append((kind, int(code), why, self.node.name))
            runner.wait()
            self.node.text(CLEAR)

        self.thread = threading.Thread(target=read)
        self.thread.start()


def ended(control, lines, machines):
    """How a break or a control ended, from what the machines said of it."""
    if not lines or control and len({line[3] for line in lines}) < machines:
        return "NO ANSWER"
    kind, code, why, _ = next((line for line in lines if line[1]), lines[0])
    if not code:
        return "passes" if control else "SURVIVED"
    if kind in ("compile", "link"):
        return f"DID NOT {kind.upper()} {why}"
    said = "HUNG" if code in (124, 137) else why
    return ("FAILS" if control else "caught") + f": {kind}: {said}"


def breaks(machines, commit, path, names, limit):
    scope = {}
    with open(path) as file:
        exec(file.read(), scope)
    picked = [each for each in scope["LIST"] if not names or each[0] in names]
    source = {p: git("show", f"{full(commit)}:{p}").decode() for p in {each[1] for each in picked}}
    out, todo = {}, []
    # Each machine runs every control itself, the tests on the files as they are, since a test that
    # fails on one for its own reasons would make a break look caught there.
    for p, kind, test in sorted({(each[1], kind, test) for each in picked
                                 for kind, tests in each[4].items() for test in tests or [""]}):
        todo.append({"name": f"control-{os.path.basename(p)}-{kind}-{test or 'all'}", "path": p,
                     "text": source[p], "kinds": {kind: [test] if test else []}, "limit": limit,
                     "control": True})
    for name, p, old, new, kinds, *seconds in picked:
        if source[p].count(old) != 1:
            out[name] = f"PATTERN FOUND {source[p].count(old)} TIMES"
            continue
        todo.append({"name": name, "path": p, "text": source[p].replace(old, new), "kinds": kinds,
                     "limit": seconds[0] if seconds else limit, "control": False})
    controls = [each["name"] for each in todo if each["control"]]
    # The breaks go to whichever machine is free, and those that took longest the last time first,
    # so none starts late and holds up the end.
    times, last = f"{STATE}/times.json", {}
    if os.path.exists(times):
        with open(times) as file:
            last = json.load(file)
    began, told, waiting = time.time(), {}, queue.Queue()
    for each in sorted((e for e in todo if not e["control"]),
                       key=lambda e: -last.get(e["name"], 1e9)):
        waiting.put(each["name"])
    places = [Place(node, commit, todo, jobs, compiles) for node, jobs, compiles in machines]
    for place in places:
        place.start(list(controls), waiting, told)
    for place in places:
        place.thread.join()
        last.update({n: s for n, s in place.took.items() if n not in controls})
    with open(times, "w") as file:
        json.dump(last, file)
    # A rule only one system needs breaks unseen on the other, so a break counts as unnoticed once
    # no machine noticed it.
    for place in places if len(places) > 1 else []:
        again = [e for e in todo if not e["control"] and e["name"] in told and
                 not any(line[1] for line in told[e["name"]]) and
                 told[e["name"]][0][3] != place.node.name]
        if again:
            second, rest = {}, queue.Queue()
            for each in again:
                rest.put(each["name"])
            retry = Place(place.node, commit, again, place.jobs, place.compiles)
            retry.start([], rest, second)
            retry.thread.join()
            told.update({n: lines for n, lines in second.items() if any(x[1] for x in lines)})
    for each in todo:
        out[each["name"]] = ended(each["control"], told.get(each["name"], []), len(places))
    good = True
    for name in controls + [each[0] for each in picked]:
        good &= out[name].startswith("passes" if name in controls else "caught")
        where = "+".join(sorted({line[3] for line in told.get(name, [])})) or "-"
        print(f"{name:34} {where:11} {out[name][:220]}")
    caught = sum(out[each[0]].startswith("caught") for each in picked)
    passed = sum(out[name] == "passes" for name in controls)
    print(f"{len(picked)} breaks, {caught} caught, {passed} of {len(controls)} controls pass, "
          f"{time.time() - began:.0f} s; " +
          ", ".join(f"{len(p.took)} on {p.node.name}, {p.jobs} at once" for p in places))
    return good


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("host")
    parser.add_argument("verb", choices=["open", "connect", "build", "suites", "breaks", "close"])
    parser.add_argument("words", nargs="*")
    parser.add_argument("-j", type=int, default=8)
    parser.add_argument("--here", type=int, default=0)
    parser.add_argument("--limit", type=int, default=240)
    args = parser.parse_intermixed_args()
    node = Node(args.host)
    if args.verb in ("open", "connect", "close"):
        getattr(node, args.verb)()
    elif args.verb == "breaks":
        # This machine keeps two cores for the person.
        mine = max(1, os.cpu_count() - 2)
        machines = [(node, args.j, mine if node.here else int(node.text("nproc")))]
        if args.here and not node.here:
            machines.append((Node("here"), args.here, mine))
        commit, path, *names = args.words
        sys.exit(not breaks(machines, commit, path, names, args.limit))
    else:
        sys.exit(not (build if args.verb == "build" else suites)(node, args.words[0], args.j))


if __name__ == "__main__":
    main()
