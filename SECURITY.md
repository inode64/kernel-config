# Security policy

kernel-config.py often runs as root, reads files of the machine and decides which protections a kernel is built with,
so reports about it are welcome and come first.

## Reporting a vulnerability

Report it in private with [Report a vulnerability](https://github.com/inode64/kernel-config/security/advisories/new),
in the Security tab of the repository, and not in a public issue. Include the release that you downloaded, or the
answer of `sha256sum kernel-config.py`, the version of the kernel sources, the whole command and the steps to
reproduce it. If the starting `.config` matters, attach it.

You will get an answer there, and the credit in the advisory if you want it.

## Supported versions

Fixes go into the latest release. There are no maintenance branches for older ones.

## What counts

- A user without privileges who can make a run of root write, replace or execute something, through a temporary file,
  an initramfs image, the settings of an initramfs builder or the menu of the bootloader.
- A run that leaves out a mitigation or a hardening option that the starting `.config` had, when the options given do
  not ask for it and the output does not say so.
- A run that replaces the `.config` although a check failed, or without keeping the backup.

The kernel sources are trusted: the script runs their `make` and their `scripts/config`. Use sources that you
verified. `--prune-hardening` removes protections because that is what it is for.
