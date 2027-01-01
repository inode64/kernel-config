# Compare three kernels from the same starting configuration

Use the [comparison script](compare.sh) to try a headless QEMU guest, a desktop and a Docker host with
WireGuard. It runs the real `make olddefconfig` with strict validation and compares each result with the same
baseline. You need a complete, trusted Linux source tree, Python 3.11 or later and the
[kernel configuration tools](../README.md#requirements). Run as an ordinary user on x86-64.

## Reproduce the 1.0.1 results

From the root of this checkout, point `tree` at a **fresh, disposable** copy of Linux 7.4.
The [CI workflow](../.github/workflows/check.yml) gives the archive URLs and SHA-256 digests.
The first `make` replaces any existing `.config` in that tree. Skip it to compare an existing baseline.

```bash
tree=/path/to/linux-7.4
make -C "$tree" x86_64_defconfig
```

Download the [published script](https://github.com/inode64/kernel-config/releases/tag/v1.0.1) into a separate
directory. The comparison runs only if its checksum matches.

```bash
lab=$(mktemp -d)
url=https://github.com/inode64/kernel-config/releases/download/v1.0.1/kernel-config.py
sha=8995d96f21a770aa92259e2b59934fcb42870b6883e4cc622916861a2e5c237d
curl -fsSL "$url" -o "$lab/kernel-config.py" &&
  (cd "$lab" && echo "$sha  kernel-config.py" | sha256sum --check -) &&
  examples/compare.sh "$tree" "$lab/kernel-config.py"
```

The first line names a private temporary directory. Each case leaves a config, a backup, a log and a
`scripts/diffconfig` diff there. The final `cmp` checks the original file byte for byte. The example disables
initramfs inspection because this stock configuration has no associated boot image. It never builds or installs
a kernel. Review the target hardware and boot requirements before using a result on a machine.

## Read the results

With Linux 7.4, GCC 16.2.1 and `x86_64_defconfig`, version 1.0.1 printed the following counts.

```text
Case         Enabled Disabled Changed
qemu              83       19     109
desktop           48        3      56
container        107        6     121
```

**Enabled** counts options that went from off or absent to `y` or `m`. **Disabled** counts the reverse.
**Changed** includes both, plus changes to strings, numbers and built-in versus module selections.
Kconfig can change other options to satisfy a request. These counts measure configuration changes.
Build size, throughput and latency need separate measurements.

| Case | What to look for in the Linux 7.4 diff | When to use it |
| --- | --- | --- |
| `qemu` | `HZ` goes from 1000 to 100, `VIRTIO_BALLOON` turns on and `PCCARD` turns off. | A server guest that uses virtio and has no legacy cards or radios passed through. |
| `desktop` | `SCHED_AUTOGROUP` and `PREEMPT` turn on, and `DEFAULT_NET_SCH` becomes `"fq_codel"`. | An interactive system that should group tasks by session and use fair queueing. |
| `container` | `BRIDGE`, `VETH`, `OVERLAY_FS` and `WIREGUARD` become built-in. | A Docker host that needs bridge networking, overlay storage and a WireGuard tunnel. |

The same commands on the three CI baselines yielded these totals for **Changed** with version 1.0.1.
Compiler capabilities and the starting configuration can affect the totals.

| Linux | QEMU guest | Desktop | Docker and WireGuard |
| --- | ---: | ---: | ---: |
| 6.12.123 | 118 | 57 | 145 |
| 6.18.71 | 117 | 55 | 130 |
| 7.4 | 109 | 56 | 121 |

Compared with 1.0.0, all three cases on Linux 7.4 enable `KEYS_REQUEST_CACHE` and switch the huge page
policy on mounted tmpfs from `never` to `advise`. The two server cases also enable `PCIE_TPH`.

To try the checkout instead, omit the second argument. Compare the two `qemu.config` files with
`scripts/diffconfig` to see which defaults changed since the release.

```bash
examples/compare.sh "$tree"
```

## Preview a single case

For the guest alone, the following command shows the proposed settings without saving a config or creating a backup.
The kernel build system may update its configuration tools in the source tree.

```bash
python3 "$lab/kernel-config.py" --dry-run --strict --initramfs-generator=none \
  --optimization-profile=server --host-type=qemu --prune-old-hw --prune-radios "$tree"
```

## See strict validation protect the file

On all three stock baselines, `VIRTIO_PCI`, `VIRTIO_CONSOLE` and `DRM_VIRTIO_GPU` select `VIRTIO`.
Try disabling just `VIRTIO` on a copy. The script exits with status 1 and reports
`CONFIG_VIRTIO requested=n final=y`. The final `cmp` succeeds silently.

```bash
cp "$tree/.config" "$lab/reject.config"
python3 "$lab/kernel-config.py" --strict --initramfs-generator=none \
  --disable-symbols=VIRTIO "$tree" "$lab/reject.config"
cmp "$tree/.config" "$lab/reject.config"
```

Keep the selecting drivers if the guest needs them. When finished, remove the temporary directories you
created. Review any [sensitive settings](../SECURITY.md#sharing-a-reproducer) before sharing a diff.
