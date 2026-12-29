# Changelog

All notable changes to kernel-config are documented in this file. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow
[Semantic Versioning](https://semver.org/).

## [1.0.0] - 2026-12-29

The first published version. `kernel-config.py` is one Python file that:

- removes debugging, tests, old hardware and protocols, radios and other groups of options from the `.config` of a
  Linux kernel, each with its own option
- when asked, fits the processor, graphics, TPM, IOMMU, NUMA and platform options to the machine where it runs
- sets the scheduler, memory and network defaults of a server, a desktop or a realtime system
- turns on what Docker, QEMU, Ceph, NFS, Samba, WireGuard and other applications need from the kernel
- checks the result with `make olddefconfig`, names each request that Kconfig did not accept and, with `--strict`,
  saves nothing then
- shows the changes without saving them with `--dry-run`, and otherwise keeps a backup and replaces the file in one step
- inspects the initramfs and its builder for a compression that the new kernel could not read

[1.0.0]: https://github.com/inode64/kernel-config/releases/tag/v1.0.0
