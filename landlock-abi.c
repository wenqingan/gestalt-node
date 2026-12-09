// Copyright (C) 2026 gestalt contributors
// SPDX-License-Identifier: AGPL-3.0-only

// Prints the kernel's Landlock ABI version. Exits 0 only from version 4 on, which restricts TCP
// as well as files, as the Linux sandbox needs.
#include <linux/landlock.h>
#include <stdio.h>
#include <sys/syscall.h>
#include <unistd.h>

int main(void) {
  const long abi = syscall(SYS_landlock_create_ruleset, NULL, 0, LANDLOCK_CREATE_RULESET_VERSION);
  if (abi < 0) {
    perror("landlock_create_ruleset");
    return 1;
  }
  printf("Landlock ABI %ld\n", abi);
  return abi >= 4 ? 0 : 2;
}
