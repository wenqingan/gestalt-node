#!/usr/bin/env python3
# Copyright (C) 2026 gestalt contributors
# SPDX-License-Identifier: AGPL-3.0-only
"""Runs Gestalt's suites and deliberate breaks on a node, so the laptop's cores stay free.

far.py HOST open                    checks HOST as Gestalt checks any host, then connects
far.py HOST connect                 connects again, to a node that passed since it started
far.py HOST build COMMIT [-j N]     sends the files of COMMIT, and builds them with their tests
far.py HOST suites COMMIT [-j N]    runs the suites of a built COMMIT, N at once
far.py HOST breaks COMMIT LIST [NAME...] [-j N] [--limit S]
                                    runs the breaks of LIST on a built COMMIT, N at once, or those
                                    named alone
far.py HOST runs                    lists the runs there, and how each stands
far.py HOST follow RUN              waits for a run, and tells how it ended
far.py HOST text RUN NAME           prints what the tests of one break said
far.py HOST stop RUN                ends a run
far.py HOST close                   ends the connection

HOST is an entry of ~/.ssh/config with pins of its own, or "here", this machine, which needs no
connection. COMMIT may be one that git stash create makes of changes not committed yet. LIST is a
Python file whose LIST holds (name, path, old, new, {suite: [tests]}), and after them the seconds a
test may take, for a break that makes one endless. A break replaces old, which the file holds once,
with new; the tests named should notice it. FAR_PROJECT names another repository than Gestalt's, one
that builds on Gestalt's libraries, whose commits then go there.

A run on a node goes on without the connection, which Phala's gateway ends after five hours. The
call that waits for the run then waits for the next connection as well, and picks up where it was.
Every session on this laptop shares the one connection, and may start runs of its own at any time.
A run on the laptop ends with the call that started it.

Only the files of a commit and broken copies of single files go to a node, once it passed Gestalt's
gate. What comes back is text."""

import argparse
import base64
import glob
import hashlib
import io
import json
import os
import re
import shlex
import subprocess
import sys
import tarfile
import time

ENGINE = os.environ.get("GESTALT", os.path.expanduser("~/gestalt"))
PROJECT = os.environ.get("FAR_PROJECT", ENGINE)
STATE = os.path.expanduser(os.environ.get("FAR_STATE", "~/.cache/gestalt-far"))
if not re.fullmatch(r"/[\w./+-]+", STATE):  # the scripts name it without quotes, and remove in it
    sys.exit("FAR_STATE must be a whole path without spaces")
# What git sets for a hook, or the person for a shell, would lead the scripts elsewhere.
for name in [n for n in os.environ if n.startswith("GIT_") or n in ("CDPATH", "CLICOLOR_FORCE")]:
    del os.environ[name]
# Apple's ssh passes over a key that lives on a security key, even one the agent holds.
SSH = next((p for p in ("/opt/homebrew/bin/ssh", "/usr/local/bin/ssh") if os.path.exists(p)), "ssh")
# The arguments of the test programs that need some, and those that take names of tests as words.
WORDS = {"loop": ["tests/fixtures"], "digest": ["."], "sandbox": ["."],
         "vault": ["tests/fixtures"]}
PICKS = {"task", "worktree", "vault"}


def git(*args, at=PROJECT):
    return subprocess.run(["git", "-C", at, *args], capture_output=True, check=True).stdout


def tell(said):
    """Prints what a node may have said, without the characters that steer a terminal."""
    print(re.sub(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]", "?", said), flush=True)


def filled(script, **values):
    for name, value in values.items():
        script = script.replace(f"@{name.upper()}@", str(value))
    return script


# hold NAME N COMMAND...: runs COMMAND while it holds one of the N locks of NAME. It keeps the lock
# to itself, since what COMMAND leaves running would keep it too.
HOLD = r"""use Fcntl ":flock";
my ($name, $n) = splice @ARGV, 0, 2;
while (1) {
  for my $i (1 .. $n) {
    open my $lock, ">", "$name.$i" or die "$name.$i: $!\n";
    next unless flock $lock, LOCK_EX | LOCK_NB;
    my $c = system @ARGV; exit($c & 127 ? 128 + ($c & 127) : $c >> 8);
  }
  select undef, undef, undef, 0.2;
}
"""
# state RUN prints a run's exit status and seconds, or - - while it goes on. Its process must name
# the run, since the number may be anybody's after a restart, and a run that is gone without a word
# was ended from outside. finish RUN ends it with all it started; timeout has groups of its own.
FUNCTIONS = r"""state() {
  if [ ! -s r/$1/end ] && ps -ww -o args= -p "$(cat r/$1/pid || echo 0)" 2>&1 | grep -q "r/$1/"
  then echo - -; else echo $(cat r/$1/end) 137 0 | cut -d" " -f1,2; fi 2>/dev/null
}
finish() {
  [ "$(state $1)" = "- -" ] || return 0
  for s in TERM KILL; do
    pkill -$s -f "r/$1/todo/"; [ $s = TERM ] || clear $1; kill -$s -$(cat r/$1/pid); sleep 1
  done
}
clear() { chmod -R u+rwx r/$1/todo r/$1/t r/$1/c; rm -rf r/$1/todo r/$1/t r/$1/c; }
"""
# A run's folder holds what it is about, what it said, and once it ended, how and after how long.
RUN = FUNCTIONS + r"""@WATCH@began=$(date +%s)
perl r/@RUN@/hold @LOCK@ 1 sh r/@RUN@/go >> r/@RUN@/out 2>&1; c=$?
echo "$c $(( $(date +%s) - began ))" > r/@RUN@/new; mv r/@RUN@/new r/@RUN@/end"""
# On the laptop, which is the person's, a run ends with the call that started it, however that ends.
WATCH = r"""( trap "" TERM; while kill -0 @CALL@; do sleep 1; done; finish @RUN@ ) &
"""
# Starts a command in a session of its own, which the end of a connection does not reach.
APART = r"""my $run = shift; my $p = fork; defined $p or die "fork: $!\n";
if ($p) { open my $f, ">", "$run/pid" or die; print $f $p; exit }
setsid; open STDIN, "<", "/dev/null"; open STDOUT, ">", "/dev/null"; open STDERR, ">", "/dev/null";
exec @ARGV"""


class Node:
    """A node, over the one ssh connection that open made, or this machine."""

    def __init__(self, name):
        self.name = name
        self.here = name == "here"
        self.dir = f"{STATE}/{name}"
        self.socket = self.dir + "/s"
        self.work = STATE + "/work" if self.here else "/work/far"
        os.makedirs(self.dir, mode=0o700, exist_ok=True)

    def options(self, known="known_hosts", strict=True):
        options = [f"UserKnownHostsFile={self.dir}/{known}", "GlobalKnownHostsFile=/dev/null",
                   "HostKeyAlias=" + self.name, "HostKeyAlgorithms=ssh-ed25519",
                   "StrictHostKeyChecking=" + ("yes" if strict else "accept-new"),
                   "UpdateHostKeys=no", "BatchMode=yes", "ForwardAgent=no",
                   "ClearAllForwardings=yes"]
        return [word for option in options for word in ("-o", option)]

    def command(self, script):
        script = f"{FUNCTIONS}mkdir -p {self.work}/r && cd {self.work} && {script}"
        if self.here:
            return ["sh", "-c", script]
        # Without the open connection, a call fails rather than connect anew.
        return [SSH, *self.options(), "-S", self.socket, "-o", "ControlMaster=no",
                "-o", "ProxyCommand=false", self.name, script]

    def ask(self, script, data=None):
        """What script prints there. While there is no connection, this waits for the next one."""
        told = False
        while True:
            p = subprocess.run(self.command(script), input=data, capture_output=True)
            if self.here or p.returncode != 255:  # which is ssh's own, for a connection it lacks
                break
            if b"refused by peer" in p.stderr:  # sshd takes ten calls at once
                time.sleep(1)
                continue
            if not told:
                tell(f"{self.name}: no connection. What runs there goes on, and this waits until "
                     f"somebody connects again: far.py {self.name} connect")
                told = True
            time.sleep(5)
        if p.returncode:
            tell(f"{self.name}: " + (p.stdout + p.stderr).decode(errors="replace").strip()[-3000:])
            sys.exit(1)
        return p.stdout

    def start(self, verb, commit, lock, script, files=(), **about):
        """Starts script there as a run of its own, once it has the lock, and returns its name."""
        t = commit[:12]
        run = f"{verb}-{t[:7]}-{os.urandom(2).hex()}"
        known = {"run": run, "tree": t, "work": self.work, "call": os.getpid()}
        about = json.dumps({"verb": verb, "tree": t, **about})
        box = io.BytesIO()
        with tarfile.open(fileobj=box, mode="w:gz") as send:
            for file, content in [("about", about), ("hold", HOLD), ("go", script), *files]:
                if isinstance(content, str):
                    content = filled(content, **known).encode()
                item = tarfile.TarInfo(file)
                item.size = len(content)
                send.addfile(item, io.BytesIO(content))
        go = filled(filled(RUN, watch=WATCH if self.here else "", lock=lock), **known)
        apart = f"perl -MPOSIX=setsid -e {shlex.quote(APART)} r/{run} sh -c {shlex.quote(go)}"
        # Asked again after the connection ended halfway, this starts the run once all the same.
        self.ask(f"[ -e r/{run}/pid ] || {{ rm -rf r/{run} && mkdir r/{run} && "
                 f"tar -xz -C r/{run} && : > r/{run}/out && {{ touch {t}/used || :; }} && "
                 f"{apart}; }}; "
                 "c=$?; find r -mindepth 1 -maxdepth 1 -mtime +7 | while read -r old; do "
                 "chmod -R u+rwx $old; rm -rf $old; done; exit $c", box.getvalue())
        tell(f"{self.name}: {run}")
        return run

    def follow(self, run):
        """Waits for a run, and tells how it ended. True when all in it went as it should."""
        about = json.loads(self.ask(f"cat r/{run}/about"))
        if not re.fullmatch("[0-9a-f]{12}", about["tree"]):  # it names a file on the laptop too
            sys.exit(f"{self.name}: {run} is about no tree")
        out, end = b"", b"- -"
        while end == b"- -" or len(new) == 1000000:
            if len(out) > 50000000:
                sys.exit(f"{self.name}: {run} says too much")
            end, _, new = self.ask(
                f"n=0; while [ ! -s r/{run}/end ] && [ $n -lt 40 ] && "
                f"[ $(wc -c < r/{run}/out) -le {len(out)} ]; do sleep 0.5; n=$((n + 1)); done; "
                f"state {run}; tail -c +{len(out) + 1} r/{run}/out | head -c 1000000"
            ).partition(b"\n")
            out += new
        code, took = map(int, end.split())
        tells = {"build": built, "suites": tested, "breaks": broken}
        lines = out.decode(errors="replace").split("\n")
        return tells[about["verb"]](self, about, [line for line in lines if line], code, took)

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
        # The key this script sees, read without logging in, must be the one the quote bound.
        seen = f"{self.dir}/known_hosts.{os.getpid()}"
        subprocess.run([SSH, *self.options(os.path.basename(seen), strict=False), "-o",
                        "PreferredAuthentications=none", "-o", "ControlPath=none", self.name,
                        "true"], capture_output=True, timeout=60)
        keys = []
        if os.path.exists(seen):
            with open(seen) as known:
                keys = [line.split() for line in known]
            os.remove(seen)
        if (len(keys) != 1 or keys[0][1] != "ssh-ed25519" or
                hashlib.sha256(base64.b64decode(keys[0][2])).hexdigest() != session["host_key"]):
            sys.exit("the node shows another ssh key than the one its quote bound")
        with open(f"{self.dir}/known_hosts", "w") as known:
            known.write(" ".join(keys[0][:3]) + "\n")
        print("the ssh key is the one the quote bound; touch your security key now", flush=True)
        # A connection removes its socket when it ends, so each has its own, and the newest a link
        # to it. An older one serves what it carries to the end.
        socket = f"{self.socket}.{os.getpid()}"
        if subprocess.run([SSH, *self.options(), "-M", "-N", "-f", "-S", socket,
                           "-o", "ControlPersist=no", "-o", "ServerAliveInterval=30",
                           "-o", "ServerAliveCountMax=4", self.name]).returncode:
            sys.exit("no connection")
        os.symlink(socket, socket + ".link")
        os.replace(socket + ".link", self.socket)
        until = time.strftime("%H:%M", time.localtime(time.time() + 5 * 3600))
        tell(self.ask("nproc; grep -m1 'model name' /proc/cpuinfo; free -g | sed -n 2p; "
                      "uname -sr; clang++ --version | head -1").decode(errors="replace").strip())
        tell(f"Phala's gateway ends this connection at about {until}, but nothing that runs there; "
             f"far.py {self.name} connect makes the next, also before that")

    def close(self):
        for socket in glob.glob(self.socket + ".*"):
            subprocess.run([SSH, "-S", socket, "-O", "exit", self.name], capture_output=True)


WANTED = """
  const auto wanted = [](const std::string& name) {
    const char* only = std::getenv("ONLY_TESTS");
    return only == nullptr || *only == '\\0' ||
           (" " + std::string(only) + " ").find(" " + name + " ") != std::string::npos;
  };"""


def picking(files):
    """The archive with a digest_test that runs the tests ONLY_TESTS names alone, when it is set."""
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


# A commit is built once. Its tree is a repository, since the build names the engine by the files
# git tracks, and one that knows nothing of the person's own git. Trees that no run used for an hour
# make room first.
PLAIN_GIT = 'git="env GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1 git"\n'
BUILD = FUNCTIONS + PLAIN_GIT + r"""T=@TREE@; R=$PWD/r/@RUN@
[ ! -e $T/built ] || { echo "it was built already"; exit 0; }
for used in $(find . -mindepth 2 -maxdepth 2 -name used -mmin +60); do
  old=$(basename $(dirname $used)); busy=
  for run in $(ls r | grep -e "-$(echo $old | cut -c1-7)-"); do
    [ "$(state $run)" != "- -" ] || busy=yes
  done
  [ -n "$busy" ] || { chmod -R u+rwx $old; rm -rf $old $old.log; }
done
[ ! -e $T ] || { chmod -R u+rwx $T; rm -rf $T; }
mkdir $T && tar -xf $R/files -C $T && rm $R/files && touch $T/used && cd $T || exit 1
$git init -q && $git add -A && $git -c user.name=t -c user.email=t@t commit -qm tree || exit 1
@LIBRARIES@
{ cmake -S . -B build -DGESTALT_DEPS=@DEPS@ @COMPILERS@ -DCMAKE_EXPORT_COMPILE_COMMANDS=ON \
  -DCMAKE_OPTIMIZE_DEPENDENCIES=ON && cmake --build build -j @JOBS@ -- -k; } > ../$T.log 2>&1; c=$?
grep -E 'error|Error [0-9]' ../$T.log | head -40
[ $c -ne 0 ] || touch built
exit $c"""
# The libraries build once for each version of the file that names them and pins their sources.
LIBRARIES = r"""perl $R/hold @DEPS@ 1 sh -c 'D=@DEPS@; [ -e $D/done ] || { rm -rf $D; mkdir $D &&
  cmake -DGESTALT_DEPS=$D -P @WORK@/r/@RUN@/deps.cmake > $D.log 2>&1 && rm -rf $D/work &&
  touch $D/done || { tail -20 $D.log; exit 1; }; }' || exit 1"""


def build(node, commit, jobs):
    file = "cmake/deps.cmake"
    if git("ls-tree", "--name-only", commit, file):
        pins = git("show", f"{commit}:{file}")
    else:  # another project builds on the libraries that Gestalt pins now
        pins = git("show", f"HEAD:{file}", at=ENGINE)
    deps, libraries = f"{node.work}/deps-{hashlib.sha256(pins).hexdigest()[:12]}", LIBRARIES
    compilers = "-DCMAKE_CXX_COMPILER=clang++ -DCMAKE_C_COMPILER=clang"  # half of GCC's time
    if node.here:
        deps, libraries, compilers = os.path.expanduser("~/.local/share/gestalt-deps"), "", ""
    script = filled(filled(BUILD, libraries=libraries), deps=deps, compilers=compilers, jobs=jobs)
    return node.follow(node.start("build", commit, "@TREE@", script,
                                  [("files", picking(git("archive", commit))),
                                   ("deps.cmake", pins)]))


def built(node, about, lines, code, took):
    tell(f"{node.name}: {about['tree']} built in {took} s, exit {code}")
    if code or "it was built already" in lines:
        tell("\n".join(lines)[-6000:])
    return code == 0


# The files are as the commit has them before each use, since a break may have written among them.
USE = PLAIN_GIT + r"""T=@TREE@; R=$PWD/r/@RUN@
[ -e $T/built ] || { echo "$T is not built there"; exit 1; }
$git -C $T checkout -q -f . && $git -C $T clean -fdq -e build -e built -e used; mkdir $R/t $R/c
"""
# ctest keeps its log in the tree, so one run of the suites uses a tree at a time.
SUITES = USE + r"""cd $T && TMPDIR=$R/t XDG_CONFIG_HOME=$R/c \
  ctest --test-dir build --output-on-failure --no-tests=error -j @JOBS@; c=$?
chmod -R u+rwx $R/t $R/c; rm -rf $R/t $R/c; exit $c"""


def suites(node, commit, jobs):
    return node.follow(node.start("suites", commit, "@TREE@.suites", filled(SUITES, jobs=jobs)))


def tested(node, about, lines, code, took):
    t = about["tree"]
    with open(f"{node.dir}/{t}-suites.txt", "w") as kept:
        kept.write("\n".join(lines) + "\n")
    tell(f"{node.name}: suites of {t}: exit {code} in {took} s; " +
         "".join(re.findall(r"\d+% tests passed.*", "\n".join(lines))))
    for line in lines:
        if re.match(r"\s*\d+/\d+ Test", line) or line.startswith("failed") or len(lines) < 3:
            tell("  " + line[:260])
    return code == 0


BREAKS = USE + r"""mkdir $R/said
ls $R/todo | xargs -P @JOBS@ -I %% sh -c 'sh $0; :' $R/todo/%%/go"""
# Compiles one break against the built tree, links it ahead of the libraries, and runs the tests
# that should notice; a line for each says how that ended, and one that all of them ran. A compile
# is all processor and memory while a test mostly waits, so more breaks run at once than may
# compile, of all runs together.
SAY = r"""cd @WORK@/@TREE@/build || exit 1; R=@WORK@/r/@RUN@; B=$R/todo/@N@
say() { printf '%s\t%s\t%s\t%s\n' '@NAME@' "$1" "$2" "$3"; }
"""
GO = SAY + r"""began=$(date +%s)
trap 'for f in $B/*.txt; do tail -c 100000 $f > $R/said/@NAME@-${f##*/}; done
  chmod -R u+rwx $B $R/t/@N@ $R/c/@N@; rm -rf $B $R/t/@N@ $R/c/@N@
  say done $(( $(date +%s) - began )) ""' EXIT
perl $R/hold @WORK@/compile @COMPILES@ sh $B/make || exit 0
@SUITES@say all 0 ""
"""
MAKE = SAY + r"""sh -c @COMPILE@ > $B/compile.txt 2>&1 ||
  { say compile 1 "$(grep -m1 error $B/compile.txt | cut -c1-200)"; exit 1; }
@LINKS@"""
LINK = r"""mkdir $B/@KIND@.d; sh -c @LINK@ > $B/link.txt 2>&1 ||
  { say link 1 "$(tail -1 $B/link.txt | cut -c1-200)"; exit 1; }
"""
# The program stands apart from its temporary files, since a sandbox test lets a command read all
# that is beside it. Their path is short, since some tests make sockets in it, and what it prints
# has an end, though a break may print for ever.
SUITE = r"""S=$B/@KIND@.txt; s=$(date +%s); mkdir -p $R/t/@N@/@KIND@ $R/c/@N@/@KIND@
( ulimit -f 200000; cd .. && TMPDIR=$R/t/@N@/@KIND@ XDG_CONFIG_HOME=$R/c/@N@/@KIND@ \
  ONLY_TESTS='@PICKED@' ASAN_OPTIONS=detect_leaks=0:symbolize=0 \
  timeout -k 5 @LIMIT@ $B/@KIND@.d/@KIND@.bin @WORDS@ ) > $S 2>&1; c=$?
[ $c -ne 137 ] || [ $(( $(date +%s) - s )) -ge @LIMIT@ ] || { say killed 1 @KIND@; exit 0; }
say @KIND@ $c "$( { grep -m1 '^failed' $S ||
  grep -m1 -E 'ERROR|terminating|runtime error|no test' $S || tail -1 $S; } | cut -c1-190)"
[ $c -eq 0 ] || exit 0
"""


def job(n, each, here, flags, links, compiles):
    """The files of one break, in the tree that lies here."""
    path, at = each["path"], f"@WORK@/r/@RUN@/todo/{n:03}"
    whole = f"{here}/{path}"
    compile_ = re.sub(r"-o \S+", f"-o {at}/o.o", flags[path]).replace(whole, at + "/s.cpp")
    compile_ += f" -I{os.path.dirname(whole)} -I{here}/src -I{here}/tests"
    linking = runs = ""
    for kind, tests in each["kinds"].items():
        link, own = links[kind], f"CMakeFiles/{kind}_test.dir/{path}.o"
        first = re.search(r"CMakeFiles/\S+\.o", link).group(0)
        link = (link.replace(own, at + "/o.o", 1) if own in link
                else link.replace(first, f"{first} {at}/o.o", 1))
        link = re.sub(r"-o \S+", f"-o {at}/{kind}.d/{kind}.bin", link, count=1)
        linking += filled(LINK, link=shlex.quote(link), kind=kind)
        words = WORDS.get(kind, []) + (tests if kind in PICKS else [])
        runs += filled(SUITE, picked=" ".join(tests), limit=each["limit"], kind=kind,
                       words=" ".join(map(shlex.quote, words)))
    known = {"n": f"{n:03}", "name": each["name"], "compiles": compiles}
    return [(f"todo/{n:03}/s.cpp", each["text"].encode()),
            (f"todo/{n:03}/go", filled(filled(GO, suites=runs), **known)),
            (f"todo/{n:03}/make", filled(filled(MAKE, links=linking, compile=shlex.quote(compile_)),
                                         **known))]


def breaks(node, commit, path, names, jobs, limit):
    scope = {}
    with open(path) as file:
        exec(file.read(), scope)
    picked = [each for each in scope["LIST"] if not names or each[0] in names]
    if odd := [each[0] for each in picked if not re.fullmatch(r"[\w.-]+", each[0])]:
        sys.exit(f"names that a file cannot bear here: {odd}")
    source = {p: git("show", f"{commit}:{p}").decode() for p in {each[1] for each in picked}}
    controls, todo, lost = [], [], {}
    # The controls run the tests on the files as they are, since a test that fails for its own
    # reasons would make a break look caught.
    for p, kind, test in sorted({(each[1], kind, test) for each in picked
                                 for kind, tests in each[4].items() for test in tests or [""]}):
        controls.append({"name": f"control-{os.path.basename(p)}-{kind}-{test or 'all'}",
                         "path": p, "text": source[p], "kinds": {kind: [test] if test else []},
                         "limit": limit})
    for name, p, old, new, kinds, *seconds in picked:
        if source[p].count(old) != 1:
            lost[name] = f"PATTERN FOUND {source[p].count(old)} TIMES"
            continue
        todo.append({"name": name, "path": p, "text": source[p].replace(old, new), "kinds": kinds,
                     "limit": seconds[0] if seconds else limit})
    # Those that took longest the last time go first, so none starts late and holds up the end.
    last = seconds_of()
    todo = controls + sorted(todo, key=lambda each: -last.get(each["name"], 1e9))
    t = commit[:12]
    kinds = sorted({kind for each in todo for kind in each["kinds"]})
    said = node.ask(f"[ -e {t}/built ] || {{ echo {t} is not built there; exit 1; }}; "
                    f"cat {t}/build/compile_commands.json && echo && "
                    "{ nproc 2>/dev/null || sysctl -n hw.ncpu; } && " +
                    " && ".join(f"head -1 {t}/build/CMakeFiles/{kind}_test.dir/link.txt"
                                for kind in kinds)).decode()
    commands, _, others = said.rpartition("\n]")
    commands = json.loads(commands + "]")
    cores, *links = others.strip().split("\n")
    here = os.path.commonpath([commands[0]["file"], commands[0]["directory"]])
    flags = {os.path.relpath(e["file"], here): e["command"] for e in commands}
    # The laptop keeps two cores for the person.
    compiles = max(1, int(cores) - (2 if node.here else 0))
    files = [file for n, each in enumerate(todo)
             for file in job(n, each, here, flags, dict(zip(kinds, links)), compiles)]
    return node.follow(node.start(
        "breaks", commit, "r/@RUN@/lock", filled(BREAKS, jobs=jobs), files, jobs=jobs, lost=lost,
        controls=[each["name"] for each in controls], names=[each[0] for each in picked]))


def seconds_of():
    """How long each break took the last time."""
    try:
        with open(f"{STATE}/times.json") as file:
            return json.load(file)
    except FileNotFoundError:
        return {}


def ended(control, lines):
    """How a break or a control ended, from what the machine said of it."""
    kind, code, why = next((line for line in lines if line[1]), ("", 0, ""))
    if kind in ("compile", "link"):
        return f"DID NOT {kind.upper()} {why}"
    if kind == "killed":  # as by a kernel short of memory, so nobody noticed anything
        return f"KILLED from outside in {why}"
    if kind:
        said = "HUNG" if code in (124, 137) else why
        return ("FAILS" if control else "caught") + f": {kind}: {said}"
    if ("all", 0, "") not in lines:
        return "NO ANSWER"
    return "passes" if control else "SURVIVED"


def broken(node, about, lines, code, took):
    told, times = {}, seconds_of()
    for line in lines:
        if line.count("\t") < 3:
            tell("  " + line[:260])
            continue
        name, kind, number, why = line.split("\t", 3)
        if kind == "done":
            times[name] = int(number)
        else:
            told.setdefault(name, []).append((kind, int(number), why))
    with open(f"{STATE}/times.json.{os.getpid()}", "w") as file:
        json.dump(times, file)
    os.replace(file.name, f"{STATE}/times.json")
    controls, names = about["controls"], about["names"]
    out = {name: about["lost"].get(name) or ended(name in controls, told.get(name, []))
           for name in controls + names}
    for name, said in out.items():
        tell(f"{name:34} {said[:220]}")
    caught = sum(out[name].startswith("caught") for name in names)
    passed = sum(out[name] == "passes" for name in controls)
    tell(f"{node.name}: {len(names)} breaks of {about['tree']}, {caught} caught, {passed} of "
         f"{len(controls)} controls pass, exit {code} in {took} s, {about['jobs']} at once")
    return code == 0 and caught == len(names) and passed == len(controls)


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("host")
    parser.add_argument("verb", choices=["open", "connect", "build", "suites", "breaks", "runs",
                                         "follow", "text", "stop", "close"])
    parser.add_argument("words", nargs="*")
    parser.add_argument("-j", type=int, default=8)
    parser.add_argument("--limit", type=int, default=240)
    args = parser.parse_intermixed_args()
    node, words = Node(args.host), args.words
    if args.verb in ("build", "suites", "breaks"):  # what a branch names may change meanwhile
        words[0] = git("rev-parse", "--verify", words[0] + "^{commit}").decode().strip()
    if args.verb in ("open", "connect", "close"):
        return getattr(node, args.verb)()
    if args.verb in ("build", "suites"):
        return sys.exit(not (build if args.verb == "build" else suites)(node, words[0], args.j))
    if args.verb == "breaks":
        return sys.exit(not breaks(node, words[0], words[1], words[2:], args.j, args.limit))
    known = [line.split() for line in node.ask(
        'for run in $(ls -tr r); do echo "$run $(state $run)"; done').decode().splitlines()]
    if args.verb == "runs":
        for run, code, took in known:
            tell(f"{run} " + ("goes on" if code == "-" else f"ended after {took} s with {code}"))
        return None
    if not words or words[0] not in [run for run, _, _ in known]:
        sys.exit(f"{node.name} has no such run; far.py {node.name} runs lists them")
    if args.verb == "follow":
        return sys.exit(not node.follow(words[0]))
    if args.verb == "stop":
        return node.ask(f"finish {words[0]}")
    if not re.fullmatch(r"[\w.-]+", words[1]):
        sys.exit("no such break")
    said = node.ask(f"cd r/{words[0]}/said && tail -n +1 {words[1]}-*")
    return tell(said.decode(errors="replace"))


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(130)
