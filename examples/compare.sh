#!/bin/sh
set -eu

if [ "$#" -lt 1 ] || [ "$#" -gt 2 ] || [ ! -f "$1/.config" ]; then
    echo "Usage: $0 CONFIGURED_LINUX_TREE [KERNEL_CONFIG_PY]" >&2
    exit 2
fi

tree=$(realpath -- "$1")
tool=${2:-$(dirname -- "$0")/../kernel-config.py}
umask 077
work=$(mktemp -d)
work=$(realpath -- "$work")
echo "Configs, logs and diffs in $work"
cp "$tree/.config" "$work/base.config"

compare() {
    name=$1
    shift
    cp "$work/base.config" "$work/$name.config"
    # Ignore tuning and build settings inherited from the caller's shell.
    if ! env -i PATH="$PATH" HOME="$work" LC_ALL=C python3 "$tool" \
        --strict --initramfs-generator=none "$@" \
        --kernel-srcdir "$tree" --config-file "$work/$name.config" >"$work/$name.log" 2>&1; then
        cat "$work/$name.log" >&2
        exit 1
    fi
    "$tree/scripts/diffconfig" "$work/base.config" "$work/$name.config" >"$work/$name.diff"
    # Kconfig can hide disabled symbols entirely when a parent is off.
    awk -F= -v name="$name" '
        /^CONFIG_/ {
            symbols[$1] = 1
            if (NR == FNR) before[$1] = $0
            else after[$1] = $0
        }
        END {
            for (s in symbols) {
                if (before[s] != after[s]) changed++
                if (!before[s] && after[s] ~ /=[ym]$/) enabled++
                if (!after[s] && before[s] ~ /=[ym]$/) disabled++
            }
            printf "%-12s %7d %8d %7d\n", name, enabled, disabled, changed
        }
    ' "$work/base.config" "$work/$name.config"
}

printf '%-12s %7s %8s %7s\n' Case Enabled Disabled Changed
compare qemu --optimization-profile=server --host-type=qemu --prune-old-hw --prune-radios
compare desktop --optimization-profile=desktop --default-qdisc=fq_codel
compare container --optimization-profile=server --applications=docker,wireguard
cmp "$work/base.config" "$tree/.config"
