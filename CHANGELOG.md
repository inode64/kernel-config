# Changelog

All notable changes to kernel-config are documented in this file. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow
[Semantic Versioning](https://semver.org/).

## [Unreleased]

## [1.0.1] - 2027-01-01

### Added

- Compare a QEMU guest, a desktop and a Docker host with WireGuard using the same baseline in the
  [worked examples](examples/README.md). Each run saves its own configuration, log and diff.
- Select the huge page policy of mounted tmpfs filesystems with `--thp-tmpfs` on Linux 6.19 and later.

### Changed

- Profiles use the `advise` policy for mounted tmpfs where supported. They also tune cgroup, key cache,
  FUSE io_uring and PCIe processing hint settings according to the profile and kernel.
- Pruning covers additional development checks in the routing trie, IPsec and Btrfs.

### Fixed

- Respect the CPU vendor and thermal netlink settings when detecting Intel HFI. Check the platform menu
  before requesting the AMD 3D V-Cache driver.
- Check x2APIC and interrupt remapping after applying explicit overrides.
- Keep native acceleration from enabling disabled crypto algorithms and request the PCLMULQDQ CRC32
  driver on Linux 6.12 and 6.13.
- Describe the initramfs inspection result precisely so the pinned type checker can validate it.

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

[Unreleased]: https://github.com/inode64/kernel-config/compare/v1.0.1...main
[1.0.1]: https://github.com/inode64/kernel-config/releases/tag/v1.0.1
[1.0.0]: https://github.com/inode64/kernel-config/releases/tag/v1.0.0
