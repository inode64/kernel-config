# Security policy

kernel-config.py often runs as root, reads files of the machine and decides which protections a kernel is built with,
so reports about it are welcome and come first.

## Reporting a vulnerability

Report it in private with [Report a vulnerability](https://github.com/inode64/kernel-config/security/advisories/new),
in the Security tab of the repository, and not in a public issue. Include the release that you downloaded, or the
answer of `sha256sum kernel-config.py`, the version of the kernel sources, a sanitized command and the steps to
reproduce it.

You will get an answer there, and the credit in the advisory if you want it.

## Sharing a reproducer

Start with a stock configuration such as `x86_64_defconfig` and share the few settings needed to trigger the
problem. The [worked examples](examples/README.md) show how to compare copies. If the problem only occurs
with your own configuration, review the diff before sharing it.

- Replace host names, user names, addresses, device identifiers and private paths in commands and logs.
- Check `CONFIG_DEFAULT_HOSTNAME`, `CONFIG_LOCALVERSION`, `CONFIG_CMDLINE`, `CONFIG_INITRAMFS_SOURCE` and
  paths to keys and certificates. A diff can reveal both the original and the new values.
- Keep backups, private keys, bootloader files and initramfs images private. Never include a password or token.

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
