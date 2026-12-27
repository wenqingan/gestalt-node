// Copyright (C) 2026 gestalt contributors
// SPDX-License-Identifier: AGPL-3.0-only

// Makes what Gestalt's sandbox gives a command on Linux, a root, processes, and a network of its
// own, by the calls and flags that Gestalt makes, but for pivot_root, which it tries before chroot
// and the profile refuses. Then it asks for what the profile closes, which the kernel by itself
// would let through. It exits 0 when a filter refuses just that. profile.yml runs it as the node's
// user under the profile that pre-launch.sh writes.
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <linux/mount.h>
#include <sched.h>
#include <signal.h>
#include <stdio.h>
#include <string.h>
#include <sys/mount.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/syscall.h>
#include <sys/wait.h>
#include <unistd.h>

static int failures = 0;
static char user[64], group[64];  // each id mapped to itself, from before a namespace hides it

static int made(const char *call, long result) {
  printf("%-56s %s\n", call, result < 0 ? strerror(errno) : "done");
  failures += result < 0;
  return (int)result;
}

static void refused(const char *call, long result) {
  const int by_filter = result < 0 && errno == EPERM;
  printf("%-56s %s\n", call, by_filter ? "refused" : "NOT REFUSED");
  failures += !by_filter;
}

static int ended_well(long child) {
  int status = 0;
  return child > 0 && waitpid((pid_t)child, &status, 0) == child && status == 0;
}

static void put(const char *path, const char *text) {
  const int fd = open(path, O_WRONLY | O_CLOEXEC);
  made(path, fd < 0 ? -1 : write(fd, text, strlen(text)));
  close(fd);
}

static void map_ids(void) {
  put("/proc/self/setgroups", "deny");
  put("/proc/self/uid_map", user);
  put("/proc/self/gid_map", group);
  made("mount(MS_REC|MS_PRIVATE) of /", mount(NULL, "/", NULL, MS_REC | MS_PRIVATE, NULL));
}

static void take_processes(int root) {
  const int kind = made("fsopen of proc", fsopen("proc", FSOPEN_CLOEXEC));
  made("fsconfig(FSCONFIG_SET_STRING) of hidepid",
       fsconfig(kind, FSCONFIG_SET_STRING, "hidepid", "ptraceable", 0));
  made("fsconfig(FSCONFIG_CMD_CREATE)", fsconfig(kind, FSCONFIG_CMD_CREATE, NULL, NULL, 0));
  const unsigned closed =
      MOUNT_ATTR_RDONLY | MOUNT_ATTR_NOSUID | MOUNT_ATTR_NODEV | MOUNT_ATTR_NOEXEC;
  const int proc = made("fsmount of proc, beside one with no hidden part",
                        fsmount(kind, FSMOUNT_CLOEXEC, closed));
  made("move_mount of proc", move_mount(proc, "", root, "proc", MOVE_MOUNT_F_EMPTY_PATH));
}

static void take_root(int apart) {
  map_ids();
  made("mount of a tmpfs over /", mount("tmpfs", "/", "tmpfs", 0, "mode=0755"));
  const int root = made("open of /..", open("/..", O_PATH | O_DIRECTORY | O_CLOEXEC));
  made("mkdirat", mkdirat(root, "usr", 0755) + mkdirat(root, "proc", 0755));
  if (apart) {
    take_processes(root);
  }
  struct mount_attr read_only = {.attr_set = MOUNT_ATTR_RDONLY};
  const unsigned whole = OPEN_TREE_CLONE | OPEN_TREE_CLOEXEC | AT_RECURSIVE | AT_EMPTY_PATH;
  const int usr = open("/usr", O_PATH | O_CLOEXEC);
  const int copy = made("open_tree of /usr", open_tree(usr, "", whole));
  made("mount_setattr of the copy",
       mount_setattr(copy, "", AT_RECURSIVE | AT_EMPTY_PATH, &read_only, sizeof read_only));
  made("move_mount of the copy", move_mount(copy, "", root, "usr", MOVE_MOUNT_F_EMPTY_PATH));
  made("mount_setattr of the root",
       mount_setattr(root, "", AT_EMPTY_PATH, &read_only, sizeof read_only));
  made("fchdir", fchdir(root));
  made("chroot", chroot("."));
  struct stat info;
  made("the system's /etc is out of sight", stat("/etc", &info) == 0 ? -1 : 0);
}

static void try_sockets(void) {
  int pair[2];
  made("pair of Unix's family", socketpair(AF_UNIX, SOCK_STREAM, 0, pair));
  refused("pair of netlink", socketpair(AF_NETLINK, SOCK_RAW, 0, pair));
  made("socket of Unix's family", socket(AF_UNIX, SOCK_STREAM, 0));
  made("socket of IPv4", socket(AF_INET, SOCK_STREAM, 0));
  made("socket of IPv6", socket(AF_INET6, SOCK_STREAM, 0));
  refused("socket of netlink", socket(AF_NETLINK, SOCK_RAW, 0));
  refused("socket of packets", socket(AF_PACKET, SOCK_RAW, 0));
#ifdef __x86_64__
  const pid_t child = fork();
  if (child == 0) {
    long number = 20;  // getpid's among the 32-bit calls
    __asm__ volatile("int $0x80" : "+a"(number) : : "memory", "r8", "r9", "r10", "r11");
    _exit(0);
  }
  int status = 0;
  waitpid(child, &status, 0);
  made("a 32-bit call ends its thread", WTERMSIG(status) == SIGSYS ? 0 : -1);
#endif
}

// Gestalt asks for each of the three before it runs a command, /tmp alone among them, which it
// falls back to.
int main(void) {
  setbuf(stdout, NULL);
  snprintf(user, sizeof user, "%d %d 1", getuid(), getuid());
  snprintf(group, sizeof group, "%d %d 1", getgid(), getgid());
  long child = fork();
  if (child == 0) {
    made("unshare(CLONE_NEWUSER|CLONE_NEWNS)", unshare(CLONE_NEWUSER | CLONE_NEWNS));
    map_ids();
    made("mount(MS_BIND|MS_REC) over /tmp", mount("/", "/tmp", NULL, MS_BIND | MS_REC, NULL));
    _exit(failures);
  }
  failures += !ended_well(child);
  child = fork();
  if (child == 0) {
    made("unshare(CLONE_NEWUSER|CLONE_NEWNS|CLONE_NEWIPC)",
         unshare(CLONE_NEWUSER | CLONE_NEWNS | CLONE_NEWIPC));
    take_root(0);
    _exit(failures);
  }
  failures += !ended_well(child);
  const unsigned long five =
      CLONE_NEWUSER | CLONE_NEWNS | CLONE_NEWIPC | CLONE_NEWPID | CLONE_NEWNET;
  child = syscall(SYS_clone, five | SIGCHLD, NULL, NULL, NULL, NULL);
  if (child == 0) {
    try_sockets();
    take_root(1);
    _exit(failures);
  }
  made("clone into five namespaces", child);
  failures += !ended_well(child);
  return failures != 0;
}
