#!/usr/bin/env python3
# Copyright (C) 2026 gestalt contributors
# SPDX-License-Identifier: AGPL-3.0-only
"""Tests far.py on this machine, in less than a minute: far_test.py [CASE...]

Each case runs a small project of its own making, whose one function says how its test behaves, in a
state of its own, so all run at once. What only a node shows, a connection that ends under a run, is
not among them."""

import concurrent.futures
import glob
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time

FAR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "far.py")
ROOT = tempfile.mkdtemp(prefix="far-test-", dir="/tmp")
REPO = ROOT + "/repo"
AS_ME = "git -c user.name=t -c user.email=t@example.com"
FILES = {
    ".gitignore": "build/\n",
    "cmake/deps.cmake": "# This project needs no libraries.\n",
    "tests/fixtures/data.txt": "good\n",
    "src/a.cpp": "int value() { return 1; }\n",
    "CMakeLists.txt": """cmake_minimum_required(VERSION 3.20)
project(small CXX)
enable_testing()
add_library(gestalt_small STATIC src/a.cpp)
foreach(name loop vault)
  add_executable(${name}_test tests/${name}_test.cpp)
  target_link_libraries(${name}_test PRIVATE gestalt_small)
  add_test(NAME ${name}_test COMMAND ${name}_test WORKING_DIRECTORY "${CMAKE_SOURCE_DIR}")
endforeach()
""",
    "tests/vault_test.cpp": "int main() { return 0; }\n",
    "tests/loop_test.cpp": r"""#include <cstdio>
#include <cstdlib>
#include <fstream>
#include <string>
#include <sys/stat.h>
#include <unistd.h>
int value();
int main() {
  const std::string temp = std::getenv("TMPDIR");
  std::string word;
  std::ifstream("tests/fixtures/data.txt") >> word;
  if (word != "good") return std::puts("failed: the fixture is not good"), 1;
  if (const char* time = std::getenv("SMALL_SLEEPS")) sleep(std::atoi(time));
  switch (value()) {
    case 2: return std::puts("failed: the value is two"), 1;
    case 3: return std::puts("failed: wanted\t3"), 1;
    case 4: for (;;) {}
    case 5: for (;;) std::puts("and again and again");
    case 6: std::ofstream("tests/fixtures/data.txt") << "bad\n"; return 0;
    case 7:
      mkdir((temp + "/closed").c_str(), 0700);
      std::ofstream(temp + "/closed/file") << "x";
      chmod((temp + "/closed").c_str(), 0);
      return sleep(30), 0;
    case 8: return sleep(30), 0;
  }
  return 0;
}
""",
    "list.py": """def value(name, number, kinds=("loop",), *seconds):
    return (name, "src/a.cpp", "return 1;", f"return {number};", {k: [] for k in kinds}, *seconds)
LIST = [value("same", 1, ("loop", "vault")), value("two", 2), value("tab", 3, ("vault", "loop")),
        value("spins", 4, ("loop",), 2), value("prints", 5, ("loop",), 5), value("writes", 6),
        value("closes", 7), value("sleeps", 8)]
""",
}
LIST = REPO + "/list.py"


def sh(script, folder=None):
    return subprocess.run(["sh", "-c", script], cwd=folder, capture_output=True, text=True).stdout


class Case:
    """A state of its own, and the calls of far.py in it."""

    def __init__(self, name):
        self.state = f"{ROOT}/{name}"
        self.runs = self.state + "/work/r"

    def call(self, *words, **more):
        return subprocess.Popen(
            [sys.executable, "-I", FAR, "here", *map(str, words)], text=True,
            env={**os.environ, "GESTALT": REPO, "FAR_STATE": self.state, **more},
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT)

    def far(self, *words, **more):
        """How a call ended, and what it said."""
        p = self.call(*words, **more)
        said = p.communicate()[0]
        return p.returncode, said

    def built(self):
        assert self.far("build", "HEAD")[0] == 0
        return self

    def going(self):
        """The runs that go on."""
        return re.findall(r"^(\S+) goes on$", self.far("runs")[1], re.M)

    def tests(self):
        """How many processes of breaks are at work."""
        return len(sh(f"pgrep -f '^[^ ]*timeout .*{self.runs}/.*/todo/'").split())

    def made(self, run, out="", **files):
        """A run that somebody else left."""
        os.makedirs(f"{self.runs}/{run}")
        for name, text in {"out": out, **files}.items():
            with open(f"{self.runs}/{run}/{name}", "w") as file:
                file.write(text)


def until(test, seconds=15):
    end = time.time() + seconds
    while time.time() < end:
        if test():
            return True
        time.sleep(0.1)
    return False


def test_tells_how_each_ended(case):
    case.built()
    code, said = case.far("suites", "HEAD")
    assert code == 0 and "100% tests passed" in said, said
    code, said = case.far("breaks", "HEAD", LIST, "same", "two", "tab", "spins", "-j", 4)
    for name, how in {"same": "SURVIVED", "two": "caught: loop: failed: the value is two",
                      "tab": "caught: loop: failed: wanted\t3", "spins": "caught: loop: HUNG",
                      "control-a.cpp-loop-all": "passes"}.items():
        assert re.search(rf"^{name} +{how}$", said, re.M), said
    assert code == 1, said
    code, said = case.far("suites", "HEAD~1")
    assert code == 1 and "is not built there" in said, said


def test_a_break_that_prints_for_ever(case):
    said = case.built().far("breaks", "HEAD", LIST, "prints")[1]
    assert "caught: loop: and again" in said, said  # once it is too much, not at the limit
    kept, = glob.glob(case.runs + "/*/said/prints-loop.txt")
    assert os.path.getsize(kept) <= 100000
    assert "and again" in case.far("text", kept.split("/")[-3], "prints")[1]


def test_a_break_that_writes_in_the_tree(case):
    case.built().far("breaks", "HEAD", LIST, "writes")
    assert case.far("suites", "HEAD")[0] == 0
    assert case.far("breaks", "HEAD", LIST, "two")[0] == 0


def test_stop(case):
    waits = case.built().call("breaks", "HEAD", LIST, "spins", "closes", "sleeps", "-j", 4)
    assert until(lambda: case.tests() == 3)
    run, = case.going()
    assert case.far("stop", run)[0] == 0 and case.tests() == 0
    said = waits.communicate()[0]
    assert waits.returncode == 1 and said.count("NO ANSWER") == 3, said
    assert not os.path.exists(f"{case.runs}/{run}/t") and not case.going()


def test_a_run_ends_with_its_call(case):
    case.built()
    for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP, signal.SIGKILL):
        call = case.call("breaks", "HEAD", LIST, "sleeps", "spins", "-j", 3)
        assert until(lambda: case.tests() == 2)
        call.send_signal(number)
        call.wait()
        assert until(lambda: case.tests() == 0 and not case.going(), 6), number


def test_a_second_call_that_waits(case):
    first = case.built().call("suites", "HEAD", SMALL_SLEEPS="4")
    assert until(case.going)
    second = case.call("follow", *case.going())
    time.sleep(1)
    second.terminate()
    second.wait()
    assert "100% tests passed" in first.communicate()[0] and first.returncode == 0


def test_the_person_s_own_git_and_shell(case):
    mine = case.state + "-mine"
    sh(f"git init -q {mine} && cd {mine} && echo a > a && git add a && {AS_ME} commit -qm mine")
    odd = {"GIT_DIR": mine + "/.git", "GIT_WORK_TREE": mine, "CDPATH": ".:/tmp",
           "TERM": "xterm-256color", "CLICOLOR": "1", "CLICOLOR_FORCE": "1"}
    assert case.far("build", "HEAD", **odd)[0] == 0
    assert sh("git log --format=%s", mine) == "mine\n"
    assert case.far("breaks", "HEAD", LIST, "two", **odd)[0] == 0
    code, said = case.far("runs", FAR_STATE=ROOT + "/a b/far")
    assert code == 1 and "without spaces" in said and not os.path.exists(ROOT + "/a b")


def test_what_a_restart_leaves(case):
    case.built()
    stranger = subprocess.Popen(["sleep", "60"], start_new_session=True)
    about = json.dumps({"verb": "suites", "tree": "0" * 12})
    dead, cut = "suites-0000000-0001", "suites-0000000-0002"
    case.made(dead, about=about, pid=str(stranger.pid))
    case.made(cut, about=about, pid=str(stranger.pid), end="")
    assert not case.going()
    for run in (dead, cut):
        assert "exit 137" in case.far("follow", run)[1]
    case.far("stop", dead)
    assert stranger.poll() is None
    stranger.kill()


def test_room_for_a_new_tree(case):
    trees = {}
    for commit in ("HEAD~1", "HEAD"):
        assert case.far("build", commit)[0] == 0
        trees[commit] = f"{case.state}/work/{sh(f'git rev-parse {commit}', REPO)[:12]}"
    busy = case.call("suites", "HEAD~1", SMALL_SLEEPS="5")
    assert until(case.going)
    for folder in trees.values():
        os.utime(folder + "/used", (time.time() - 4000,) * 2)
    third = sh(f"{AS_ME} commit-tree HEAD^{{tree}} -m three", REPO).strip()
    assert case.far("build", third)[0] == 0
    assert "100% tests passed" in busy.communicate()[0]
    assert os.path.exists(trees["HEAD~1"] + "/built") and not os.path.exists(trees["HEAD"])


def test_old_runs_go(case):
    case.built()
    for run, days in (("suites-0000000-0001", 9), ("suites-0000000-0002", 3)):
        case.made(run)
        os.makedirs(f"{case.runs}/{run}/t/closed/in")
        os.chmod(f"{case.runs}/{run}/t/closed", 0)
        os.utime(f"{case.runs}/{run}", (time.time() - days * 86400,) * 2)
    assert case.far("suites", "HEAD")[0] == 0
    assert [os.path.exists(f"{case.runs}/suites-0000000-000{n}") for n in (1, 2)] == [False, True]


def test_several_calls_at_once(case):
    builds = [case.call("build", "HEAD") for _ in range(3)]
    assert sum("it was built already" in each.communicate()[0] for each in builds) == 2
    calls = [case.call("suites", "HEAD", SMALL_SLEEPS="2") for _ in range(2)]
    calls.append(case.call("breaks", "HEAD", LIST, "two"))
    assert all(each.communicate() and each.returncode == 0 for each in calls)


def test_a_test_ended_from_outside(case):
    call = case.built().call("breaks", "HEAD", LIST, "sleeps")
    program = f"pgrep -f '^{case.runs}/.*/todo/001/loop.d/loop.bin'"
    assert until(lambda: sh(program))
    sh(f"kill -KILL $({program})")
    assert "KILLED from outside in loop" in call.communicate()[0] and call.returncode == 1


def test_another_project(case):
    other = ROOT + "/other"
    sh(f"git clone -q {REPO} {other} && cd {other} && git rm -q cmake/deps.cmake && "
       f"{AS_ME} commit -qm other")
    for verb in ("build", "suites"):
        code, said = case.far(verb, "HEAD", FAR_PROJECT=other)
        assert code == 0 and sh("git rev-parse HEAD", other)[:7] in said, said


def test_a_node_that_lies(case):
    case.built()
    case.made("breaks-0000000-0001", out="\x1b[31mred\n", pid="1", about=json.dumps(
        {"verb": "breaks", "tree": "0" * 12, "names": ["\x1b]52;c;eA==\x07"], "controls": [],
         "lost": {}, "jobs": "\x1b[2A"}))
    said = case.far("follow", "breaks-0000000-0001")[1]
    assert "red" in said and "\x1b" not in said and "\x07" not in said, repr(said)
    case.made("suites-0000000-0002", pid="1", about='{"verb": "suites", "tree": "../../../x"}')
    assert "is about no tree" in case.far("follow", "suites-0000000-0002")[1]


def main():
    for name, text in FILES.items():
        os.makedirs(os.path.dirname(f"{REPO}/{name}"), exist_ok=True)
        with open(f"{REPO}/{name}", "w") as file:
            file.write(text)
    sh(f"git init -q && git add -A && {AS_ME} commit -qm one && echo >> src/a.cpp && "
       f"{AS_ME} commit -qam two", REPO)
    names = sys.argv[1:] or [name for name in globals() if name.startswith("test_")]
    failed = 0
    with concurrent.futures.ThreadPoolExecutor(6) as pool:
        for name, end in {n: pool.submit(globals()[n], Case(n)) for n in names}.items():
            wrong = end.exception()
            failed += wrong is not None
            print("passed" if wrong is None else f"FAILED {type(wrong).__name__}: {wrong}", name)
    sh(f"chmod -R u+rwx {ROOT}")
    shutil.rmtree(ROOT, ignore_errors=True)
    sys.exit(f"{failed} of {len(names)} failed" if failed else 0)


if __name__ == "__main__":
    main()
