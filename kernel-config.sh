#!/usr/bin/env bash
set -Eeuo pipefail

if ((BASH_VERSINFO[0] < 5 || (BASH_VERSINFO[0] == 5 && BASH_VERSINFO[1] < 2))); then
    echo "This script requires bash 5.2 or later (found ${BASH_VERSION})" >&2
    exit 1
fi

SCRIPT_DIR="$(dirname -- "$(realpath -- "${BASH_SOURCE[0]}")")"
# Prefix for host introspection paths (/sys, /proc) used by the auto detectors and the
# initramfs inspector. Tests inject a synthetic host here; it is not a tunable.
HOST_ROOT="${KC_HOST_ROOT:-}"
HOST_ROOT="${HOST_ROOT%/}"

# Usage:
#   ./kernel-config.sh [OPTIONS] [KERNEL_SRCDIR] [CONFIG_FILE] [VAR=VALUE...]
#
# Examples:
#   ./kernel-config.sh /usr/src/linux
#   PRUNE_OBSERVABILITY=true PRUNE_LEGACY=true ./kernel-config.sh /usr/src/linux
#   ./kernel-config.sh /usr/src/linux .config PRUNE_LEGACY=true PRUNE_OBSERVABILITY=true
#   ./kernel-config.sh --kernel-srcdir /usr/src/linux --config-file .config --prune-legacy
#   ./kernel-config.sh --dry-run /usr/src/linux
#   ./kernel-config.sh --kernel-srcdir /usr/src/linux --all-optimizations
#
# Optional variables and flags:
#   ALL_OPTIMIZATIONS         -> enable the script's full optimization preset (flag-only via --all-optimizations)
#   DRY_RUN                   -> show only the config symbols that would change without modifying the real file
#   CHECK                     -> validate inputs and prerequisites without changing files or probing modules
#   STRICT                    -> reject unmet requests or changed protected symbols after olddefconfig
#   SCHED_CACHE=none           -> none, on, off; control cache-aware scheduler load balancing
#   KERNEL_COMPRESSION=keep    -> keep, gzip, bzip2, lzma, xz, lzo, lz4, zstd
#   INITRD_COMPRESSION=keep    -> keep, auto, none, gzip, bzip2, lzma, xz, lzo, lz4, zstd; retain existing decoders
#   INITRAMFS_GENERATOR=auto   -> auto, genkernel, ugrd, none; read-only compatibility inspection
#   INITRAMFS_CONFIG           -> optional producer configuration (relative to invocation directory)
#   INITRAMFS_IMAGE            -> optional existing image to inspect (relative to invocation directory)
#   INITRAMFS_COMPRESSION=auto -> producer CLI compression override; does not edit/run the producer
#   UCLAMP=keep                -> keep, on, off; utilization clamping capability
#   AUTOGROUP=keep             -> keep, on, off; automatic session grouping capability
#   MODULE_FORCE_LOAD=keep     -> keep, on, off; permit forced loading of modules
#   MODULE_FORCE_UNLOAD=keep   -> keep, on, off; permit forced unloading of modules
#   NFS_UDP=keep               -> keep, on, off; NFS client UDP transport (inverse Kconfig option)
#   OBSOLETE_CRYPTO=keep       -> keep, on, off; obsolete algorithms, independent of the AF_ALG ABI
#   AUDIT_KCONFIG              -> read-only warning report; also accepts Kconfig-only snapshots
#   FIRMWARE_COMPRESSION=keep  -> keep, on, off; on enables XZ and ZSTD firmware decoding
#   PREEMPTION=keep       -> keep, none, voluntary, full, lazy, rt; select preemption model
#   PREEMPT_DYNAMIC=keep       -> keep, on, off; allow boot-time preemption changes
#   TICK_MODE=keep       -> keep, periodic, idle, full; select timer tick handling
#   THP=keep       -> keep, off, always, madvise, never; transparent hugepage policy
#   LRU_GEN=keep       -> keep, on, off; multi-generation LRU and its default activation
#   ZSWAP=keep       -> keep, on, off; compressed swap cache and its default activation
#   ZSWAP_COMPRESSOR=keep       -> keep, lzo, lz4, lz4hc, zstd, deflate, 842
#   ZRAM=keep       -> keep, off, module, builtin; compressed RAM block device
#   ZRAM_COMPRESSOR=keep       -> keep, lzo-rle, lzo, lz4, lz4hc, zstd, deflate, 842
#   NUMA_BALANCING=keep       -> keep, on, off; NUMA memory placement and its default activation
#   KMALLOC_PARTITION=keep       -> keep, off, random, typed; slab cache partitioning
#   TCP_CONGESTION=keep       -> keep, cubic, bbr, reno; default TCP congestion control
#   DEFAULT_QDISC=keep        -> keep, pfifo_fast, fq, fq_codel, fq_pie, codel, sfq; default queuing discipline
#   IO_URING=keep       -> keep, on, off; io_uring support
#   PRUNE_RUNTIME_VERIFICATION -> disable Runtime Verification and its monitors
#   OPTIMIZATION_PROFILE=none -> none, auto, server, desktop, realtime; tune scheduler/tick defaults
#   VALIDATION_MODE=warn      -> warn or fail (strict) when olddefconfig overrides requested values
#   PREEMPT_MODE=auto         -> auto, none, voluntary, lazy, full, rt; override profile preemption
#   TIMER_HZ=auto             -> auto, 100, 250, 300, 1000; override profile timer frequency
#   SCHED_CACHE_MODE=auto     -> auto, on, off; control cache-aware scheduler load balancing
#   MGLRU_MODE=auto           -> auto, on, off; control Multi-Gen LRU and its default state
#   NUMA_BALANCING_MODE=auto  -> auto, on, off; control NUMA balancing and 7.2 NUMA migration support
#   NATIVE_CPU=none           -> none, auto, on, off; auto detects hardware acceleration; on also enables -march=native (6.16+, x86_64)
#   NATIVE_ARCH=false         -> detect local devices, validate their drivers, and enable native CPU/platform detection
#   PRUNE_OBSERVABILITY       -> disable perf/bpf/ftrace/debugfs and related observability features
#   PRUNE_LEGACY              -> disable old compatibility options and legacy/deprecated symbols
#   PRUNE_DEBUG_TRACE         -> disable debug/trace symbols
#   PRUNE_HARDENING           -> disable hardening/mitigation symbols
#   PRUNE_SELFTEST            -> disable selftest symbols
#   PRUNE_SANITIZERS          -> disable sanitizer-related symbols
#   PRUNE_COVERAGE            -> disable coverage/profiling symbols
#   PRUNE_FAULT_INJECTION     -> disable fault-injection/test failure symbols
#   PRUNE_DANGEROUS           -> disable symbols explicitly marked DANGEROUS in Kconfig
#   PRUNE_UNUSED_MODULES      -> probe module configs not currently loaded and disable direct module symbols that can be tested safely
#   CPU_VENDOR_FILTER=none    -> none, auto, amd, intel; disable x86 options for the other vendor and select its pstate driver
#   VIDEO_SUPPORT=none        -> none, auto, amd, intel, nvidia, nouveau, ast, mgag200; keep only the selected GPU stack
#   UEFI_SUPPORT=none         -> none, auto, on, off; keep or prune common EFI/UEFI kernel support
#   INITRD_SUPPORT=none       -> none, auto, on, off; keep or prune initramfs/initrd boot support
#   TPM_SUPPORT=none          -> none, auto, on, off; keep or prune TPM support and detect TPM 1.2/2.0 on the host
#   DMA_ENGINE_SUPPORT=none   -> none, auto, on, off; keep or prune DMA Engine support based on currently exposed dmaengine devices
#   SERIAL_SUPPORT=none       -> none, auto; prune native UART drivers only after a complete negative hardware inventory
#   IOMMU_SUPPORT=none        -> none, auto, on, off; keep or prune IOMMU support and select AMD/Intel IOMMU by CPU vendor; auto needs /sys/class/iommu entries or an ACPI DMAR/IVRS table
#   NUMA_SUPPORT=none         -> none, auto, on, off; keep or prune NUMA support based on currently exposed NUMA nodes
#   NR_CPUS=none              -> none, auto, or an integer; adjust CONFIG_NR_CPUS to the detected or requested CPU count
#   PROTECTED_CONFIG_SYMBOLS  -> comma-separated config symbols the script must not alter; defaults to CONFIG_ARCH_PKEY_BITS
#   APPLICATIONS=none         -> comma-separated app profiles: desktop, multimedia, rocm, nebula, warp, samba, firehol, firewalld, iptables-legacy, openvswitch, ceph, nfs-client, nfs-server, openvpn, wireguard, docker, qemu, atop, bmon, btop, htop, iotop-c, cryptsetup, multipath, python, rasdaemon
#   HOST_TYPE=none            -> none, auto, baremetal, qemu (alias: kvm), vmware, hyperv, virtualbox; tune bare-metal or guest-specific options
#   PLATFORM_DRIVERS=none     -> none, auto; auto enables IPMI, ACPI power meter, vendor (HP iLO/Dell), EDAC, Intel/AMD SMBus and watchdog, and CPU sensor drivers evidenced by /sys and /proc/cpuinfo
#
# Recommended:
#   ./kernel-config.sh /path/to/kernel
#   make -j$(nproc)

detect_default_ksrcdir() {
    if [[ -f "$PWD/Kconfig" ]]; then
        printf '%s\n' "$PWD"
        return
    fi

    local candidate
    candidate="$(
        find "$PWD" -maxdepth 1 -mindepth 1 -type d -name 'linux-*' 2>/dev/null \
            | sort -rV \
            | head -n 1
    )"

    if [[ -n "$candidate" && -f "$candidate/Kconfig" ]]; then
        printf '%s\n' "$candidate"
        return
    fi

    printf '%s\n' "$PWD"
}

usage() {
    cat <<'EOF'
Usage:
  ./kernel-config.sh [OPTIONS] [KERNEL_SRCDIR] [CONFIG_FILE] [VAR=VALUE...]

Options:
  --kernel-srcdir PATH
  --config-file PATH
  --dry-run
  --check
  --audit-kconfig
  --strict
  --sched-cache MODE
  --kernel-compression FORMAT
  --initrd-compression FORMAT
  --initramfs-generator NAME
  --initramfs-config PATH
  --initramfs-image PATH
  --initramfs-compression FORMAT
  --uclamp MODE
  --autogroup MODE
  --module-force-load MODE
  --module-force-unload MODE
  --nfs-udp MODE
  --obsolete-crypto MODE
  --firmware-compression MODE
  --preemption VALUE
  --preempt-dynamic VALUE
  --tick-mode VALUE
  --thp VALUE
  --lru-gen VALUE
  --zswap VALUE
  --zswap-compressor VALUE
  --zram VALUE
  --zram-compressor VALUE
  --numa-balancing VALUE
  --kmalloc-partition VALUE
  --tcp-congestion VALUE
  --default-qdisc VALUE
  --io-uring VALUE
  --prune-runtime-verification
  --disable-symbols LIST
  --module-symbols LIST
  --enable-symbols LIST
  --all-optimizations
  --optimization-profile PROFILE
  --validation-mode MODE
  --preempt-mode MODE
  --timer-hz VALUE
  --sched-cache-mode MODE
  --mglru-mode MODE
  --numa-balancing-mode MODE
  --native-cpu MODE
  --native-arch, --nativer-arch
  --cpu-vendor-filter MODE
  --video-support MODE
  --uefi-support MODE
  --initrd-support MODE
  --tpm-support MODE
  --dma-engine-support MODE
  --intel-idxd MODE
  --ipmi-ssif MODE
  --serial-support MODE
  --iommu-support MODE
  --numa-support MODE
  --nr-cpus VALUE
  --protected-config-symbols LIST
  --applications LIST
  --host-type TYPE
  --platform-drivers MODE
  --prune-observability
  --prune-legacy
  --prune-debug-trace
  --prune-hardening
  --prune-selftest
  --prune-sanitizers
  --prune-coverage
  --prune-fault-injection
  --prune-dangerous
  --prune-unused-modules
  --prune-bpf
  --prune-compat32
  --prune-unused-net
  --prune-old-hw
  --prune-x86-old-platforms
  --prune-legacy-ata
  --prune-insecure
  --prune-radios
  --prune-dma-attack-surface
  -h, --help

Notes:
  Environment variables set defaults.
  CLI flags and VAR=VALUE arguments override environment variables.
  Boolean flags are off unless enabled explicitly with --foo.
  VAR=VALUE and --foo=value accept true/false, yes/no, on/off, enable/disable, and 1/0.
  --all-optimizations is flag-only and does not accept a value.
  --dry-run shows only the config symbols that would change without modifying the real file.
  --check validates inputs and prerequisites without running make or probing modules.
  --audit-kconfig reports textual warnings and exits without applying tuning or running make.
  Audit mode accepts Kconfig-only snapshots and an optional .config; needs Python 3.11+.
  --strict rejects unmet config requests and changed protected symbols after olddefconfig.
  --sched-cache accepts: none, on, off (default: none).
  --kernel-compression accepts: keep, gzip, bzip2, lzma, xz, lzo, lz4, zstd.
  --initrd-compression also accepts auto (detected requirements) and none (uncompressed support).
  --initrd-compression adds decoders without removing existing decoders or changing the producer.
  --initramfs-generator accepts auto, genkernel, ugrd, none (default: auto).
  --initramfs-config and --initramfs-image are optional read-only inputs.
  --initramfs-compression accepts auto, none, best, fastest, gzip, bzip2, lzma, xz, lzo, lz4, zstd.
  It describes a producer CLI override; no generator/configuration/image is modified.
  Compression inspection needs Python 3.11+ and lib/initramfs_check.py beside this script.
  --uclamp and --autogroup accept keep, on, off (default: keep).
  --module-force-load, --module-force-unload, --nfs-udp and --obsolete-crypto accept keep, on, off.
  These controls default to keep. --nfs-udp=off enables NFS_DISABLE_UDP_SUPPORT.
  --firmware-compression accepts: keep, on, off (default: keep).
  --preemption accepts: keep, none, voluntary, full, lazy, rt (default: keep).
  --preempt-dynamic accepts: keep, on, off (default: keep).
  --tick-mode accepts: keep, periodic, idle, full (default: keep).
  --thp accepts: keep, off, always, madvise, never (default: keep).
  --lru-gen accepts: keep, on, off (default: keep).
  --zswap accepts: keep, on, off (default: keep).
  --zswap-compressor accepts: keep, lzo, lz4, lz4hc, zstd, deflate, 842 (default: keep).
  --zram accepts: keep, off, module, builtin (default: keep).
  --zram-compressor accepts: keep, lzo-rle, lzo, lz4, lz4hc, zstd, deflate, 842 (default: keep).
  --numa-balancing accepts: keep, on, off (default: keep).
  --kmalloc-partition accepts: keep, off, random, typed (default: keep).
  --tcp-congestion accepts: keep, cubic, bbr, reno (default: keep).
  --default-qdisc accepts: keep, pfifo_fast, fq, fq_codel, fq_pie, codel, sfq (default: keep).
  --io-uring accepts: keep, on, off (default: keep).
  Symbol lists are comma-separated, case-sensitive Kconfig names (optional CONFIG_ prefix).
  --disable-symbols, --module-symbols and --enable-symbols apply last; module requires MODULES=y.
  HUGETLB_PAGE_OPTIMIZE_VMEMMAP_DEFAULT_ON is disabled on trees older than Linux 7.2; requesting or protecting it there is an unmet request.
  Explicit tuning controls override profile defaults. keep leaves the profile/baseline unchanged.
  The all-optimizations preset does not enable --prune-hardening.
  --optimization-profile accepts: none, auto, server, desktop, realtime.
    auto uses declared applications/guest target, then local host/chassis evidence;
    unknown or cross-built targets keep the baseline. Realtime is always explicit.
  --validation-mode accepts: warn or strict.
  --preempt-mode accepts: auto, none, voluntary, lazy, full, or rt.
  --timer-hz accepts: auto, 100, 250, 300, or 1000.
  --sched-cache-mode accepts: auto, on, or off.
  --mglru-mode accepts: auto, on, or off.
  --numa-balancing-mode accepts: auto, on, or off.
  --native-cpu accepts: none, auto, on, or off. auto detects local hardware acceleration;
    on also enables -march=native (x86_64, kernel 6.16+; build on the target CPU).
  --native-arch (alias --nativer-arch) adds detected local device support; needs Python 3.11+.
  --video-support accepts: none, auto, amd, intel, nvidia, nouveau, ast, mgag200.
  --host-type accepts: none, auto, baremetal (alias: native), qemu (alias: kvm), vmware, hyperv, virtualbox.
  --uefi-support accepts: none, auto, on, off.
  --initrd-support accepts: none, auto, on, off.
  --tpm-support accepts: none, auto, on, off.
  --dma-engine-support accepts: none, auto, on, off.
  --iommu-support accepts: none, auto, on, off. auto keeps IOMMU support only with /sys/class/iommu entries or an ACPI DMAR/IVRS table.
  --numa-support accepts: none, auto, on, off.
  --platform-drivers accepts: none, auto (default: none). auto requests the platform drivers evidenced by /sys/bus/acpi, /sys/class/dmi, /sys/bus/pci and /proc/cpuinfo on the running host, printing the evidence for each symbol.
  --intel-idxd accepts: none, auto, on, off. auto checks bound IDXD devices and CPU MOVDIR64B support.
  --ipmi-ssif accepts: none, auto, on, off. auto checks SMBIOS and bound IPMI drivers (Python 3.11+).
  --serial-support accepts: none, auto (default: none). auto prunes unused native UARTs on x86 ACPI hosts, preserving USB serial, PS/2, consoles and uncertain inventories; requires Python 3.11+.
  --nr-cpus accepts: none, auto, or a positive integer.
  --protected-config-symbols accepts a comma-separated list such as CONFIG_FOO,CONFIG_BAR.
  --prune-unused-modules requires root, a configured tree matching the running kernelrelease, and only probes direct one-symbol/one-module Kbuild mappings.
  --applications accepts a comma-separated list of app profiles.
  KERNEL_SRCDIR and CONFIG_FILE can be passed as positional arguments or via flags.
EOF
}

apply_all_optimizations() {
    ALL_OPTIMIZATIONS=true
    OPTIMIZATION_PROFILE=server
    KERNEL_COMPRESSION=zstd
    PRUNE_OBSERVABILITY=true
    PRUNE_LEGACY=true
    PRUNE_DEBUG_TRACE=true
    PRUNE_SELFTEST=true
    PRUNE_SANITIZERS=true
    PRUNE_COVERAGE=true
    PRUNE_FAULT_INJECTION=true
    PRUNE_DANGEROUS=true
    PRUNE_BPF=true
    PRUNE_COMPAT32=true
    PRUNE_UNUSED_NET=true
    PRUNE_OLD_HW=true
    PRUNE_X86_OLD_PLATFORMS=true
    PRUNE_LEGACY_ATA=true
    PRUNE_INSECURE=true
    PRUNE_RADIOS=true
    PRUNE_DMA_ATTACK_SURFACE=true
}

is_boolean_option() {
    case "$1" in
        native-arch | nativer-arch | audit-kconfig | prune-runtime-verification | check | strict | dry-run | all-optimizations | prune-observability | prune-legacy | prune-debug-trace | prune-hardening | prune-selftest | prune-sanitizers | prune-coverage | prune-fault-injection | prune-dangerous | prune-unused-modules | prune-bpf | prune-compat32 | prune-unused-net | prune-old-hw | prune-x86-old-platforms | prune-legacy-ata | prune-insecure | prune-radios | prune-dma-attack-surface)
            return 0
            ;;
        *)
            return 1
            ;;
    esac
}

is_boolean_tunable() {
    case "$1" in
        NATIVE_ARCH | AUDIT_KCONFIG | PRUNE_RUNTIME_VERIFICATION | CHECK | STRICT | DRY_RUN | PRUNE_OBSERVABILITY | PRUNE_LEGACY | PRUNE_DEBUG_TRACE | PRUNE_HARDENING | PRUNE_SELFTEST | PRUNE_SANITIZERS | PRUNE_COVERAGE | PRUNE_FAULT_INJECTION | PRUNE_DANGEROUS | PRUNE_UNUSED_MODULES | PRUNE_BPF | PRUNE_COMPAT32 | PRUNE_UNUSED_NET | PRUNE_OLD_HW | PRUNE_X86_OLD_PLATFORMS | PRUNE_LEGACY_ATA | PRUNE_INSECURE | PRUNE_RADIOS | PRUNE_DMA_ATTACK_SURFACE)
            return 0
            ;;
        *)
            return 1
            ;;
    esac
}

normalize_boolean_value() {
    local value
    value="${1@L}"

    case "$value" in
        1 | true | yes | on | enable | enabled)
            printf '%s\n' "true"
            ;;
        0 | false | no | off | disable | disabled)
            printf '%s\n' "false"
            ;;
        *)
            return 1
            ;;
    esac
}

is_enabled() {
    [[ "$1" == "true" ]]
}

declare -A _USER_TUNABLES=()

init_tunable() {
    local name="$1"
    local default_value="$2"
    local raw_value="${!name:-$default_value}"
    local supplied=false
    [[ -v "$name" ]] && supplied=true

    set_tunable "$name" "$raw_value"
    if ! is_enabled "$supplied"; then
        unset '_USER_TUNABLES[$name]'
    fi
}

set_tunable() {
    local name="$1"
    local value="$2"
    local normalized_value=""
    _USER_TUNABLES["$name"]=1

    if is_boolean_tunable "$name"; then
        if ! normalized_value="$(normalize_boolean_value "$value")"; then
            echo "Invalid boolean for $name: $value" >&2
            exit 1
        fi

        printf -v "$name" '%s' "$normalized_value"
        return
    fi

    case "$name" in
        ALL_OPTIMIZATIONS)
            echo "ALL_OPTIMIZATIONS does not accept values. Use --all-optimizations without true/false." >&2
            exit 1
            ;;
        OPTIMIZATION_PROFILE | VALIDATION_MODE | PREEMPT_MODE | TIMER_HZ | SCHED_CACHE_MODE | MGLRU_MODE | NUMA_BALANCING_MODE | NATIVE_CPU | CPU_VENDOR_FILTER | VIDEO_SUPPORT | UEFI_SUPPORT | INITRD_SUPPORT | TPM_SUPPORT | DMA_ENGINE_SUPPORT | INTEL_IDXD | IPMI_SSIF | SERIAL_SUPPORT | IOMMU_SUPPORT | NUMA_SUPPORT | NR_CPUS | PROTECTED_CONFIG_SYMBOLS | APPLICATIONS | HOST_TYPE | PLATFORM_DRIVERS | MODULE_FORCE_LOAD | MODULE_FORCE_UNLOAD | NFS_UDP | OBSOLETE_CRYPTO | INITRAMFS_GENERATOR | INITRAMFS_CONFIG | INITRAMFS_IMAGE | INITRAMFS_COMPRESSION | UCLAMP | AUTOGROUP | DISABLE_SYMBOLS | MODULE_SYMBOLS | ENABLE_SYMBOLS | PREEMPTION | PREEMPT_DYNAMIC | TICK_MODE | THP | LRU_GEN | ZSWAP | ZSWAP_COMPRESSOR | ZRAM | ZRAM_COMPRESSOR | NUMA_BALANCING | KMALLOC_PARTITION | TCP_CONGESTION | DEFAULT_QDISC | IO_URING | SCHED_CACHE | KERNEL_COMPRESSION | INITRD_COMPRESSION | FIRMWARE_COMPRESSION)
            printf -v "$name" '%s' "$value"
            ;;
        *)
            echo "Unknown setting: $name" >&2
            exit 1
            ;;
    esac
}

set_option() {
    local name="$1"
    local value="$2"

    case "$name" in
        kernel-srcdir)
            KSRCDIR="$value"
            ;;
        config-file)
            CONFIG_FILE="$value"
            ;;
        nativer-arch)
            set_tunable NATIVE_ARCH "$value"
            ;;
        all-optimizations)
            if [[ "$value" != "__flag__" ]]; then
                echo "--all-optimizations is a flag and does not accept true/false values" >&2
                exit 1
            fi
            apply_all_optimizations
            ;;
        *)
            local tunable_name="${name//-/_}"
            set_tunable "${tunable_name@U}" "$value"
            ;;
    esac
}

# flag-only: set by --all-optimizations, never from the environment
if [[ -v ALL_OPTIMIZATIONS ]]; then
    echo "ALL_OPTIMIZATIONS does not accept values. Use --all-optimizations without true/false." >&2
    exit 1
fi
ALL_OPTIMIZATIONS=false
init_tunable DRY_RUN false
init_tunable CHECK false
init_tunable AUDIT_KCONFIG false
init_tunable STRICT false
init_tunable SCHED_CACHE none
init_tunable DISABLE_SYMBOLS none
init_tunable MODULE_SYMBOLS none
init_tunable ENABLE_SYMBOLS none
init_tunable PREEMPTION keep
init_tunable PREEMPT_DYNAMIC keep
init_tunable TICK_MODE keep
init_tunable THP keep
init_tunable LRU_GEN keep
init_tunable ZSWAP keep
init_tunable ZSWAP_COMPRESSOR keep
init_tunable ZRAM keep
init_tunable ZRAM_COMPRESSOR keep
init_tunable NUMA_BALANCING keep
init_tunable KMALLOC_PARTITION keep
init_tunable TCP_CONGESTION keep
init_tunable DEFAULT_QDISC keep
init_tunable IO_URING keep
init_tunable PRUNE_RUNTIME_VERIFICATION false
init_tunable KERNEL_COMPRESSION keep
init_tunable INITRD_COMPRESSION keep
init_tunable INITRAMFS_GENERATOR auto
init_tunable INITRAMFS_CONFIG ""
init_tunable INITRAMFS_IMAGE ""
init_tunable INITRAMFS_COMPRESSION auto
init_tunable UCLAMP keep
init_tunable AUTOGROUP keep
init_tunable MODULE_FORCE_LOAD keep
init_tunable MODULE_FORCE_UNLOAD keep
init_tunable NFS_UDP keep
init_tunable OBSOLETE_CRYPTO keep
init_tunable FIRMWARE_COMPRESSION keep
init_tunable OPTIMIZATION_PROFILE none
init_tunable VALIDATION_MODE warn
init_tunable PREEMPT_MODE auto
init_tunable TIMER_HZ auto
init_tunable SCHED_CACHE_MODE auto
init_tunable MGLRU_MODE auto
init_tunable NUMA_BALANCING_MODE auto
init_tunable NATIVE_CPU none
init_tunable NATIVE_ARCH false
init_tunable PRUNE_OBSERVABILITY false
init_tunable PRUNE_LEGACY false
init_tunable PRUNE_DEBUG_TRACE false
init_tunable PRUNE_HARDENING false
init_tunable PRUNE_SELFTEST false
init_tunable PRUNE_SANITIZERS false
init_tunable PRUNE_COVERAGE false
init_tunable PRUNE_FAULT_INJECTION false
init_tunable PRUNE_DANGEROUS false
init_tunable PRUNE_UNUSED_MODULES false
init_tunable CPU_VENDOR_FILTER none
init_tunable VIDEO_SUPPORT none
init_tunable UEFI_SUPPORT none
init_tunable INITRD_SUPPORT none
init_tunable TPM_SUPPORT none
init_tunable DMA_ENGINE_SUPPORT none
init_tunable INTEL_IDXD none
init_tunable IPMI_SSIF none
init_tunable SERIAL_SUPPORT none
init_tunable IOMMU_SUPPORT none
init_tunable NUMA_SUPPORT none
init_tunable NR_CPUS none
init_tunable PROTECTED_CONFIG_SYMBOLS CONFIG_ARCH_PKEY_BITS
init_tunable APPLICATIONS none
init_tunable HOST_TYPE none
init_tunable PLATFORM_DRIVERS none
init_tunable PRUNE_BPF false
init_tunable PRUNE_COMPAT32 false
init_tunable PRUNE_UNUSED_NET false
init_tunable PRUNE_OLD_HW false
init_tunable PRUNE_X86_OLD_PLATFORMS false
init_tunable PRUNE_LEGACY_ATA false
init_tunable PRUNE_INSECURE false
init_tunable PRUNE_RADIOS false
init_tunable PRUNE_DMA_ATTACK_SURFACE false

KSRCDIR="${KSRCDIR:-}"
CONFIG_FILE="${CONFIG_FILE:-}"
positionals=()

while (($# > 0)); do
    case "$1" in
        -h | --help)
            usage
            exit 0
            ;;
        --)
            shift
            while (($# > 0)); do
                positionals+=("$1")
                shift
            done
            break
            ;;
        --*=*)
            opt_name="${1%%=*}"
            opt_name="${opt_name#--}"
            if [[ -z "$opt_name" ]]; then
                echo "Invalid option: $1" >&2
                exit 1
            fi
            set_option "$opt_name" "${1#*=}"
            ;;
        --*)
            opt_name="${1#--}"
            if is_boolean_option "$opt_name"; then
                if [[ "$opt_name" == "all-optimizations" ]]; then
                    set_option "$opt_name" "__flag__"
                else
                    set_option "$opt_name" "true"
                fi
            else
                shift
                if (($# == 0)); then
                    echo "Missing value for --$opt_name" >&2
                    exit 1
                fi
                set_option "$opt_name" "$1"
            fi
            ;;
        *=*)
            set_tunable "${1%%=*}" "${1#*=}"
            ;;
        *)
            positionals+=("$1")
            ;;
    esac
    shift
done

if ((${#positionals[@]} > 2)); then
    echo "Too many positional arguments: ${positionals[*]}" >&2
    usage >&2
    exit 1
fi

WORK_DIR=""
ORIGINAL_CONFIG_FILE=""
BACKUP=""
MODULE_PROBE_ACTIVE=false
declare -a MODULE_PROBE_BASELINE=()

die() {
    echo "Error: $*" >&2
    exit 1
}

cleanup() {
    local status=$?
    if is_enabled "$MODULE_PROBE_ACTIVE"; then
        if ! restore_loaded_modules_to_initial_state MODULE_PROBE_BASELINE; then
            echo "Error: could not restore the original module set during cleanup" >&2
            status=1
        fi
    fi
    if [[ -n "$WORK_DIR" && -d "$WORK_DIR" ]]; then
        rm -rf -- "$WORK_DIR"
    fi
    exit "$status"
}

trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

prepare_paths() {
    local command_name required
    for command_name in make realpath mktemp cp mv cmp chmod awk sed grep find sort xargs; do
        command -v "$command_name" >/dev/null 2>&1 || die "Required tool not found: $command_name"
    done
    KSRCDIR="${KSRCDIR:-${positionals[0]:-$(detect_default_ksrcdir)}}"
    # Unlike the kernel .config argument, producer/image paths belong to the
    # caller's directory, not the kernel source tree we are about to enter.
    for required in INITRAMFS_CONFIG INITRAMFS_IMAGE; do
        if [[ -n "${!required}" ]]; then
            printf -v "$required" '%s' "$(realpath -m -- "${!required}")"
        fi
    done
    KSRCDIR="$(realpath -e -- "$KSRCDIR")" || die "Invalid kernel source directory: $KSRCDIR"
    [[ -d "$KSRCDIR" ]] || die "Not a directory: $KSRCDIR"
    cd -- "$KSRCDIR"
    # Relative config paths are relative to the selected kernel tree.
    CONFIG_FILE="${CONFIG_FILE:-${positionals[1]:-.config}}"
    for required in Kconfig Makefile scripts/config scripts/Kconfig.include kernel/Kconfig.preempt; do
        [[ -r "$KSRCDIR/$required" ]] || die "Incomplete kernel tree: missing $required in $KSRCDIR"
    done
    [[ -x "$KSRCDIR/scripts/config" ]] || die "scripts/config must be executable (it is supplied with kernel sources)"
    [[ -f "$CONFIG_FILE" && -r "$CONFIG_FILE" ]] || die "Config is not a readable regular file: $CONFIG_FILE"
    ORIGINAL_CONFIG_FILE="$(realpath -e -- "$CONFIG_FILE")"
    CONFIG_FILE="$ORIGINAL_CONFIG_FILE"
    if ! is_enabled "$DRY_RUN"; then
        [[ -w "$ORIGINAL_CONFIG_FILE" && -w "${ORIGINAL_CONFIG_FILE%/*}" ]] \
            || die "Config and its parent directory must be writable: $ORIGINAL_CONFIG_FILE"
    fi
}

prepare_transaction() {
    local temp_parent="${ORIGINAL_CONFIG_FILE%/*}"
    if is_enabled "$DRY_RUN"; then
        temp_parent="${TMPDIR:-/tmp}"
    fi
    WORK_DIR="$(mktemp -d -- "$temp_parent/.kernel-config.XXXXXX")"
    cp -p -- "$ORIGINAL_CONFIG_FILE" "$WORK_DIR/original.config"
    cp -p -- "$ORIGINAL_CONFIG_FILE" "$WORK_DIR/config"
    CONFIG_FILE="$WORK_DIR/config"
    # A read-only baseline is still usable for dry-run.
    chmod u+w -- "$CONFIG_FILE"
    echo "Working on temporary config: $CONFIG_FILE"
}

commit_transaction() {
    cmp -s -- "$ORIGINAL_CONFIG_FILE" "$WORK_DIR/original.config" \
        || die "Original config changed during execution; refusing to overwrite it"
    if cmp -s -- "$ORIGINAL_CONFIG_FILE" "$CONFIG_FILE"; then
        echo "No changes."
        return
    fi
    echo "==> Changes for $ORIGINAL_CONFIG_FILE"
    show_config_changes "$ORIGINAL_CONFIG_FILE" "$CONFIG_FILE"
    echo
    local timestamp
    printf -v timestamp '%(%Y%m%d-%H%M%S)T' -1
    BACKUP="$(mktemp -- "${ORIGINAL_CONFIG_FILE}.bak.${timestamp}.XXXXXX")"
    cp -p -- "$ORIGINAL_CONFIG_FILE" "$BACKUP"
    # olddefconfig may create a replacement file; restore original metadata.
    cp --attributes-only --preserve=mode,ownership -- "$ORIGINAL_CONFIG_FILE" "$CONFIG_FILE"
    mv -f -- "$CONFIG_FILE" "$ORIGINAL_CONFIG_FILE"
    echo "Backup: $BACKUP"
    echo "Done. Review changes with:"
    printf '  diff -u %q %q\n' "$BACKUP" "$ORIGINAL_CONFIG_FILE"
}

show_config_changes() {
    local before_file="$1"
    local after_file="$2"
    local changes

    changes="$(
        awk '
            function capture_config_line(line, source, sym, value) {
                if (line ~ /^CONFIG_[A-Za-z0-9_]+=.*$/) {
                    sym = line
                    sub(/^CONFIG_/, "", sym)
                    value = sym
                    sub(/^[^=]*=/, "", value)
                    sub(/=.*/, "", sym)
                } else if (line ~ /^# CONFIG_[A-Za-z0-9_]+ is not set$/) {
                    sym = line
                    sub(/^# CONFIG_/, "", sym)
                    sub(/ is not set$/, "", sym)
                    value = "n"
                } else {
                    return
                }

                seen[sym] = 1
                if (source == "before") {
                    before[sym] = value
                } else {
                    after[sym] = value
                }
            }

            FNR == NR {
                capture_config_line($0, "before")
                next
            }

            {
                capture_config_line($0, "after")
            }

            END {
                for (sym in seen) {
                    if (sym == "CC_VERSION_TEXT" || sym == "AS_VERSION" || sym == "RUSTC_LLVM_VERSION" || sym == "RUSTC_VERSION" || sym == "LD_VERSION" || sym == "PAHOLE_VERSION") {
                        continue
                    }
                    old_value = (sym in before) ? before[sym] : "n"
                    new_value = (sym in after) ? after[sym] : "n"
                    if (old_value != new_value) {
                        printf "CONFIG_%s\t%s\t%s\n", sym, old_value, new_value
                    }
                }
            }
        ' "$before_file" "$after_file" \
            | sort \
            | awk -F '\t' '{ printf "  %s: %s -> %s\n", $1, $2, $3 }'
    )"

    if [[ -z "$changes" ]]; then
        echo
        echo "No changes."
        return
    fi

    printf '%s\n' "$changes"
}

cfg() {
    "$KSRCDIR/scripts/config" --keep-case --file "$CONFIG_FILE" "$@" \
        || die "scripts/config failed: $*"
}

record_config_request_issue() {
    _UNSUPPORTED_REQUESTS+=("$1")
}

declare -A _SYMBOL_VALUE_CACHE=()
declare -i _SYMBOL_CACHE_LOADED=0
declare -A _DEFINED_SYMBOLS=() _REQUESTED_VALUES=() _PROTECTED_ORIGINAL_VALUES=()
declare -A _KCONFIG_TYPES=() _KCONFIG_PROMPTS=() _EXPLICIT_SYMBOL_VALUES=()
declare -A _KCONFIG_SELECTORS=() _KCONFIG_DEPENDS=()
declare -a _UNSUPPORTED_REQUESTS=()

_load_symbol_cache() {
    _SYMBOL_VALUE_CACHE=()
    local sym value entries
    [[ -f "$CONFIG_FILE" && -r "$CONFIG_FILE" ]] || die "Cannot read config: $CONFIG_FILE"
    entries="$(awk '
        /^CONFIG_[A-Za-z0-9_]+=/ {
            line = $0
            sub(/^CONFIG_/, "", line)
            idx = index(line, "=")
            print substr(line, 1, idx - 1) "\t" substr(line, idx + 1)
        }
        /^# CONFIG_[A-Za-z0-9_]+ is not set$/ {
            sym = $0
            sub(/^# CONFIG_/, "", sym)
            sub(/ is not set$/, "", sym)
            print sym "\tn"
        }
    ' "$CONFIG_FILE")" || die "Could not parse config: $CONFIG_FILE"
    while IFS=$'\t' read -r sym value; do
        [[ -z "$sym" ]] && continue
        _SYMBOL_VALUE_CACHE["$sym"]="$value"
    done <<<"$entries"
    _SYMBOL_CACHE_LOADED=1
}

invalidate_symbol_cache() {
    _SYMBOL_CACHE_LOADED=0
}

# Symbols built as modules in the baseline. Enabling one of them keeps it =m:
# promoting a working module to built-in only grows the image and can break
# drivers that load firmware from the root filesystem (amdgpu, iwlwifi...).
declare -A _BASELINE_MODULE_SYMBOLS=()

load_baseline_module_symbols() {
    local sym

    _BASELINE_MODULE_SYMBOLS=()
    while IFS= read -r sym; do
        _BASELINE_MODULE_SYMBOLS["$sym"]=1
    done < <(sed -n 's/^CONFIG_\([A-Za-z0-9_]\+\)=m$/\1/p' "$CONFIG_FILE")
}

is_baseline_module_symbol() {
    [[ -v _BASELINE_MODULE_SYMBOLS[$1] ]]
}

config_has_symbol() {
    ((_SYMBOL_CACHE_LOADED)) || _load_symbol_cache
    [[ -v _SYMBOL_VALUE_CACHE[$1] ]]
}

have_symbol() {
    [[ -v _DEFINED_SYMBOLS[$1] ]]
}

load_defined_symbols() {
    local symbols sym
    # Keep failures visible instead of hiding them in a process substitution.
    # shellcheck disable=SC2016
    symbols="$(find_kconfig_files | xargs -0 -r awk '
        /^[[:space:]]*(menuconfig|config)[[:space:]]+[A-Za-z0-9_]+/ { print $2 }
    ' | sort -u)" || die "Could not read Kconfig definitions"
    while IFS= read -r sym; do
        [[ -n "$sym" ]] && _DEFINED_SYMBOLS["$sym"]=1
    done <<<"$symbols"
}

resolve_kconfig_srcarch() {
    local srcarch="${ARCH:-$(uname -m)}"
    case "$srcarch" in
        x86_64 | i?86) srcarch=x86 ;;
        aarch64) srcarch=arm64 ;;
        ppc*) srcarch=powerpc ;;
        riscv*) srcarch=riscv ;;
        s390x) srcarch=s390 ;;
    esac
    printf '%s\n' "$srcarch"
}

load_kconfig_metadata() {
    local srcarch entries sym kind guard
    srcarch="$(resolve_kconfig_srcarch)"
    # This is conservative metadata, not a replacement for Kconfig evaluation.
    # Other architectures must not turn a target's hidden symbol into a prompt, so
    # arch/<other>/ is skipped; the generic arch/Kconfig (SCHED_MC, JUMP_LABEL, SECCOMP...)
    # and arch/<target>/ are read. "depends on" lines are collected verbatim for the
    # unmet-request diagnostics; conditions inherited from if/menu blocks are not.
    # shellcheck disable=SC2016
    entries="$(find_kconfig_files | xargs -0 -r awk -v root="$KSRCDIR/arch/" -v arch="$srcarch/" '
        function emit( i) {
            if (sym == "" || kind == "") return
            print sym "\t" kind "\t-"
            for (i = 1; i <= count; i++) print sym "\t" kind "\t" guards[i]
        }
        function reset() { sym = ""; kind = ""; count = 0; delete guards }
        # Read a complete quoted Kconfig string, not an inner pair of quotes.
        # Expose the decoded text and the untouched tail for prompt guards.
        function quoted_property(line, quote, i, ch, escaped) {
            kconfig_text = ""; kconfig_tail = ""
            sub(/^[[:space:]]*[a-z_]+[[:space:]]*/, "", line)
            quote = substr(line, 1, 1)
            if (quote != "\"" && quote != sprintf("%c", 39)) return 0
            for (i = 2; i <= length(line); i++) {
                ch = substr(line, i, 1)
                if (escaped) { kconfig_text = kconfig_text ch; escaped = 0 }
                else if (ch == "\\") escaped = 1
                else if (ch == quote) { kconfig_tail = substr(line, i + 1); return 1 }
                else kconfig_text = kconfig_text ch
            }
            return 0
        }
        function prompt( text, tail) {
            if (quoted_property(text)) {
                tail = kconfig_tail
                sub(/^[[:space:]]*/, "", tail)
                sub(/[[:space:]]*#.*/, "", tail)
                sub(/[[:space:]]*$/, "", tail)
                if (tail == "") guards[++count] = "y"
                else if (tail ~ /^if[[:space:]]+/) {
                    sub(/^if[[:space:]]+/, "", tail)
                    guards[++count] = tail
                }
            }
        }
        FNR == 1 {
            emit(); reset(); in_help = 0
            rest = (index(FILENAME, root) == 1) ? substr(FILENAME, length(root) + 1) : ""
            # Skip arch/<other>/...; keep arch/Kconfig, arch/Kconfig.* and arch/<target>/...
            skip = rest != "" && index(rest, "/") > 0 && index(rest, arch) != 1
        }
        skip { next }
        /^[[:space:]]*(help|---help---)[[:space:]]*$/ { in_help = 1; help_indent = -1; next }
        in_help {
            if (/^[[:space:]]*$/) next
            indent = match($0, /^[[:space:]]+/) ? RLENGTH : 0
            if (help_indent < 0) { help_indent = indent; next }
            if (indent >= help_indent) next
            in_help = 0
        }
        /^[[:space:]]*(choice|endchoice|menu|endmenu|if|endif|source|rsource|osource|orsource|comment)([[:space:]]|$)/ {
            emit(); reset(); next
        }
        /^[[:space:]]*(config|menuconfig)[[:space:]]+[A-Za-z0-9_]+/ {
            emit(); reset(); sym = $2; next
        }
        /^[[:space:]]*(bool|tristate|def_bool|def_tristate|int|hex|string)([[:space:]]|$)/ {
            kind = $1
            if (kind !~ /^def_/) prompt($0)
            sub(/^def_/, "", kind); next
        }
        /^[[:space:]]*select[[:space:]]+[A-Za-z0-9_]+/ {
            if (sym != "") print $2 "\tselect\t" sym
            next
        }
        /^[[:space:]]*depends on[[:space:]]+/ {
            if (sym != "") {
                expr = $0
                sub(/^[[:space:]]*depends on[[:space:]]+/, "", expr)
                sub(/[[:space:]]*#.*$/, "", expr)
                gsub(/\t/, " ", expr)
                print sym "\tdepends\t" expr
            }
            next
        }
        /^[[:space:]]*prompt[[:space:]]/ { prompt($0) }
        END { emit() }
    ')" || die "Could not read Kconfig types/prompts"
    while IFS=$'\t' read -r sym kind guard; do
        [[ -n "$sym" ]] || continue
        if [[ "$kind" == select ]]; then
            _KCONFIG_SELECTORS["$sym"]+="$guard"$'\n'
            continue
        fi
        if [[ "$kind" == depends ]]; then
            _KCONFIG_DEPENDS["$sym"]+="$guard"$'\n'
            continue
        fi
        _KCONFIG_TYPES["$sym"]="$kind"
        [[ "$guard" == - ]] || _KCONFIG_PROMPTS["$sym"]+="$guard"$'\n'
    done <<<"$entries"
}

preserve_selected_prune_targets() {
    local -n targets="$1"
    local sym selector changed=1
    local -A planned=()
    local -a filtered=()
    ((_SYMBOL_CACHE_LOADED)) || _load_symbol_cache
    for sym in "${targets[@]}"; do
        is_protected_config_symbol "$sym" || planned["$sym"]=1
    done
    # Keep the closure of dependencies selected by retained enabled features.
    # Conditional selects are conservatively treated as potentially active.
    while ((changed)); do
        changed=0
        for sym in "${!planned[@]}"; do
            while IFS= read -r selector; do
                [[ -n "$selector" ]] || continue
                if [[ "${_SYMBOL_VALUE_CACHE[$selector]:-n}" != n && ! -v planned[$selector] ]]; then
                    echo "Retaining CONFIG_$sym: selected by enabled CONFIG_$selector"
                    unset 'planned[$sym]'
                    changed=1
                    break
                fi
            done <<<"${_KCONFIG_SELECTORS[$sym]:-}"
        done
    done
    for sym in "${targets[@]}"; do
        [[ -v planned[$sym] ]] && filtered+=("$sym")
    done
    targets=("${filtered[@]}")
}

is_prunable_toggle() {
    local sym="$1" guard
    case "${_KCONFIG_TYPES[$sym]:-}" in bool | tristate) ;; *) return 1 ;; esac
    case "$sym" in ARCH_* | HAVE_*) return 1 ;; esac
    while IFS= read -r guard; do
        [[ -n "$guard" ]] || continue
        case "$guard" in
            y) return 0 ;;
            '!y' | n) continue ;;
        esac
        if [[ "$guard" =~ ^[A-Za-z0-9_]+$ ]] && is_symbol_enabled_now "$guard"; then
            return 0
        fi
        if [[ "$guard" =~ ^![A-Za-z0-9_]+$ ]] && ! is_symbol_enabled_now "${guard:1}"; then
            return 0
        fi
        # Complex/continued prompt guards are left to explicit user controls.
    done <<<"${_KCONFIG_PROMPTS[$sym]:-}"
    return 1
}

_trim_kconfig_expr() {
    local text="$1"
    text="${text#"${text%%[![:space:]]*}"}"
    text="${text%"${text##*[![:space:]]}"}"
    printf '%s' "$text"
}

# Strip balanced outer parentheses: "(A || B)" -> "A || B", but "(A) && (B)" is kept.
_strip_kconfig_parens() {
    local expr i c depth
    expr="$(_trim_kconfig_expr "$1")"
    while [[ "$expr" == "("*")" ]]; do
        depth=0
        for ((i = 0; i < ${#expr} - 1; i++)); do
            c="${expr:i:1}"
            [[ "$c" == "(" ]] && depth=$((depth + 1))
            [[ "$c" == ")" ]] && depth=$((depth - 1))
            ((depth == 0)) && break
        done
        ((i < ${#expr} - 1)) && break
        expr="$(_trim_kconfig_expr "${expr:1:${#expr}-2}")"
    done
    printf '%s' "$expr"
}

# Split "$1" at parenthesis depth 0 on the operator "$2" ("&&" or "||"), one part per line.
_split_kconfig_expr() {
    local expr="$1" op="$2" part="" i c depth=0
    for ((i = 0; i < ${#expr}; i++)); do
        c="${expr:i:1}"
        if [[ "$c" == "(" ]]; then
            depth=$((depth + 1))
        elif [[ "$c" == ")" ]]; then
            depth=$((depth - 1))
        elif ((depth == 0)) && [[ "${expr:i:2}" == "$op" ]]; then
            printf '%s\n' "$part"
            part=""
            i=$((i + 1))
            continue
        fi
        part+="$c"
    done
    printf '%s\n' "$part"
}

# Three-valued check of one dependency term against the final .config:
# 0 = satisfied, 1 = unsatisfied (prints "SYM=value"), 2 = unknown (literals,
# comparisons, nested expressions beyond the depth limit).
_kconfig_term_state() {
    local term value
    term="$(_trim_kconfig_expr "$1")"
    case "$term" in
        y | m) return 0 ;;
        n) return 1 ;;
    esac
    if [[ "$term" =~ ^[A-Za-z0-9_]+$ ]]; then
        value="${_SYMBOL_VALUE_CACHE[$term]:-n}"
        [[ "$value" != n ]] && return 0
        printf '%s\n' "$term=n"
        return 1
    fi
    if [[ "$term" =~ ^![A-Za-z0-9_]+$ ]]; then
        value="${_SYMBOL_VALUE_CACHE[${term:1}]:-n}"
        [[ "$value" == n ]] && return 0
        printf '%s\n' "${term:1}=$value"
        return 1
    fi
    return 2
}

# Print the unsatisfied terms of a dependency expression, one per line.
# "&&" groups must all hold; an "||" group fails only when every alternative does.
_collect_unmet_terms() {
    local expr="$1" depth="${2:-0}" part alt state hit
    local -a parts alternatives sub group
    expr="$(_strip_kconfig_parens "$expr")"
    ((depth > 4)) && return 0
    mapfile -t parts < <(_split_kconfig_expr "$expr" "&&")
    for part in "${parts[@]}"; do
        part="$(_strip_kconfig_parens "$part")"
        [[ -n "$part" ]] || continue
        if [[ "$part" == *"||"* ]]; then
            mapfile -t alternatives < <(_split_kconfig_expr "$part" "||")
            group=()
            hit=0
            for alt in "${alternatives[@]}"; do
                mapfile -t sub < <(_collect_unmet_terms "$alt" $((depth + 1)))
                if ((${#sub[@]} == 0)); then
                    hit=1
                    break
                fi
                group+=("${sub[@]}")
            done
            ((hit)) || printf '%s\n' "${group[@]}"
        elif [[ "$part" == *"&&"* ]]; then
            _collect_unmet_terms "$part" $((depth + 1))
        else
            if state="$(_kconfig_term_state "$part")"; then
                continue
            fi
            [[ -n "$state" ]] && printf '%s\n' "$state"
        fi
    done
    return 0
}

# Prints "depends on EXPR; unmet: A=n, B=y" for the first "depends on" line of
# CONFIG_$1 that the final .config does not satisfy. A hint, not a Kconfig evaluation.
describe_unmet_dependencies() {
    local sym="$1" expr
    local -a unmet
    while IFS= read -r expr; do
        [[ -n "$expr" ]] || continue
        mapfile -t unmet < <(_collect_unmet_terms "$expr")
        if ((${#unmet[@]})); then
            printf 'depends on %s; unmet: %s\n' "$expr" "$(
                IFS=,
                printf '%s' "${unmet[*]}" | sed 's/,/, /g'
            )"
            return
        fi
    done <<<"${_KCONFIG_DEPENDS[$sym]:-}"
}

# True when the symbol exists and every direct "depends on" line holds.
# Terms this parser cannot evaluate are not treated as unmet. Prompt guards
# and conditions inherited from if/menu blocks are not visible here.
kconfig_depends_met() {
    local sym="$1" expr
    local -a unmet=()
    have_symbol "$sym" || return 1
    ((_SYMBOL_CACHE_LOADED)) || _load_symbol_cache
    while IFS= read -r expr; do
        [[ -n "$expr" ]] || continue
        mapfile -t unmet < <(_collect_unmet_terms "$expr")
        ((${#unmet[@]} == 0)) || return 1
    done <<<"${_KCONFIG_DEPENDS[$sym]:-}"
    return 0
}

# Prints "selected by: FOO=y, BAR=m" for the enabled selectors of CONFIG_$1.
describe_active_selectors() {
    local sym="$1" selector value
    local -a active=()
    while IFS= read -r selector; do
        [[ -n "$selector" ]] || continue
        value="${_SYMBOL_VALUE_CACHE[$selector]:-n}"
        [[ "$value" == n ]] || active+=("$selector=$value")
    done <<<"${_KCONFIG_SELECTORS[$sym]:-}"
    ((${#active[@]})) && printf 'selected by: %s\n' "$(
        IFS=,
        printf '%s' "${active[*]}" | sed 's/,/, /g'
    )"
    return 0
}

symbol_value() {
    if config_has_symbol "$1"; then
        printf '%s\n' "${_SYMBOL_VALUE_CACHE[$1]}"
    fi
}

is_symbol_enabled_now() {
    normalize_config_symbol_name "$1"
    ((_SYMBOL_CACHE_LOADED)) || _load_symbol_cache
    [[ -v _SYMBOL_VALUE_CACHE[$REPLY] ]] && [[ "${_SYMBOL_VALUE_CACHE[$REPLY]}" == y ]]
}

find_kconfig_files() {
    find -L "$KSRCDIR" -path "$KSRCDIR/scripts/kconfig/tests" -prune -o \
        -type f \( -name 'Kconfig' -o -name 'Kconfig.*' \) -print0
}

find_kbuild_files() {
    find -L "$KSRCDIR" -type f \( -name 'Makefile' -o -name 'Kbuild' \) -print0 2>/dev/null
}

declare -A MODULE_SYMBOL_TO_MODULES=()
declare -A MODULE_SYMBOL_KBUILD=()
declare -i MODULE_SYMBOL_MAP_READY=0

capture_loaded_modules() {
    lsmod | awk 'NR > 1 { print $1 }'
}

read_loaded_modules() {
    local -n destination="$1"
    local output
    output="$(capture_loaded_modules)" || return 1
    destination=()
    if [[ -n "$output" ]]; then
        # Output is assigned through the caller's nameref.
        # shellcheck disable=SC2034
        mapfile -t destination <<<"$output"
    fi
}

normalize_kernel_module_name() {
    REPLY="${1//[[:space:]]/}"
    REPLY="${REPLY//-/_}"
}

_RUNNING_KERNEL_RELEASE=""

running_kernel_release() {
    if [[ -z "$_RUNNING_KERNEL_RELEASE" ]]; then
        _RUNNING_KERNEL_RELEASE="$(uname -r)"
    fi
    printf '%s\n' "$_RUNNING_KERNEL_RELEASE"
}

module_exists_for_running_kernel() {
    local module_name="$1"
    local normalized_module_name kr

    normalize_kernel_module_name "$module_name"
    normalized_module_name="$REPLY"
    kr="$(running_kernel_release)"

    modinfo -k "$kr" "$module_name" >/dev/null 2>&1 \
        || modinfo -k "$kr" "$normalized_module_name" >/dev/null 2>&1
}

is_module_loaded_now() {
    local module_name="$1"

    normalize_kernel_module_name "$module_name"
    [[ -f "/sys/module/$REPLY/initstate" ]]
}

discover_config_module_symbols() {
    ((_SYMBOL_CACHE_LOADED)) || _load_symbol_cache
    local sym
    for sym in "${!_SYMBOL_VALUE_CACHE[@]}"; do
        [[ "${_SYMBOL_VALUE_CACHE[$sym]}" == "m" ]] && printf '%s\n' "$sym"
    done
}

build_module_symbol_candidate_map() {
    local sym module source existing_modules

    ((MODULE_SYMBOL_MAP_READY)) && return

    MODULE_SYMBOL_TO_MODULES=()
    # Kbuild expressions in the awk program must remain literal.
    # shellcheck disable=SC2016
    while IFS=$'\t' read -r sym module source; do
        [[ -n "$sym" && -n "$module" ]] || continue
        MODULE_SYMBOL_KBUILD["$sym"]="$source"
        if [[ -v MODULE_SYMBOL_TO_MODULES[$sym] ]]; then
            existing_modules="${MODULE_SYMBOL_TO_MODULES[$sym]}"
        else
            existing_modules=""
        fi
        case " $existing_modules " in
            *" $module "*)
                ;;
            *)
                MODULE_SYMBOL_TO_MODULES["$sym"]="${existing_modules:+$existing_modules }$module"
                ;;
        esac
    done < <(
        # shellcheck disable=SC2016
        find_kbuild_files \
            | xargs -0 -r awk '
                function parse_delegated_subdir(sym, sub_dir,    sub_file, sline, sbuf, srest, scount, si, sitem, has_cond, has_sub, obj_count, only_obj, mod, has_comp, has_self) {
                    sub_file = sub_dir "/Kbuild"
                    if ((getline sline < sub_file) < 0) {
                        close(sub_file)
                        sub_file = sub_dir "/Makefile"
                        if ((getline sline < sub_file) < 0) {
                            close(sub_file)
                            return
                        }
                    }
                    has_cond = 0
                    has_sub = 0
                    obj_count = 0
                    only_obj = ""
                    has_comp = 0
                    has_self = 0
                    sbuf = ""
                    do {
                        sub(/[[:space:]]*#.*/, "", sline)
                        if (sbuf != "") {
                            sline = sbuf " " sline
                            sbuf = ""
                        }
                        if (sline ~ /\\$/) {
                            sub(/\\$/, "", sline)
                            sbuf = sline
                            continue
                        }
                        if (sline ~ /^[[:space:]]*obj-\$\(CONFIG_[A-Za-z0-9_]+\)[[:space:]]*[-+?:]?=/) {
                            has_cond = 1
                            if (index(sline, "CONFIG_" sym ")") > 0) {
                                has_self = 1
                            }
                        } else if (sline ~ /^[[:space:]]*obj-[ym][[:space:]]*[-+?:]?=[[:space:]]*/) {
                            srest = sline
                            sub(/^[[:space:]]*obj-[ym][[:space:]]*[-+?:]?=[[:space:]]*/, "", srest)
                            scount = split(srest, sitems, /[[:space:]]+/)
                            for (si = 1; si <= scount; si++) {
                                sitem = sitems[si]
                                if (sitem == "") continue
                                if (sitem ~ /\/$/) {
                                    has_sub = 1
                                } else if (sitem ~ /^[^[:space:]]+\.o$/) {
                                    obj_count++
                                    only_obj = sitem
                                }
                            }
                        } else if (sline ~ /^[[:space:]]*[A-Za-z0-9_-]+-(y|objs)[[:space:]]*[-+?:]?=/) {
                            srest = sline
                            sub(/^[[:space:]]*/, "", srest)
                            sub(/-(y|objs)[[:space:]]*[-+?:]?=.*/, "", srest)
                            comp_targets[srest] = 1
                        }
                    } while ((getline sline < sub_file) > 0)
                    close(sub_file)

                    if (!has_sub && !has_self && obj_count == 1) {
                        mod = only_obj
                        sub(/^.*\//, "", mod)
                        sub(/\.o$/, "", mod)
                        has_comp = (mod in comp_targets)
                        if (!has_cond || has_comp) {
                            print "delegated\t" sym "\t" mod "\t" sub_file
                        }
                    }
                    delete comp_targets
                }

                FNR == 1 { buf = "" }
                {
                    line = $0
                    sub(/[[:space:]]*#.*/, "", line)
                    if (buf != "") {
                        line = buf " " line
                        buf = ""
                    }
                    if (line ~ /\\$/) {
                        sub(/\\$/, "", line)
                        buf = line
                        next
                    }
                }

                line ~ /^[[:space:]]*obj-\$\(CONFIG_[A-Za-z0-9_]+\)[[:space:]]*[-+?:]?=[[:space:]]*/ {
                    sym = line
                    sub(/^[[:space:]]*obj-\$\(CONFIG_/, "", sym)
                    sub(/\).*/, "", sym)

                    rest = line
                    sub(/^[[:space:]]*obj-\$\(CONFIG_[A-Za-z0-9_]+\)[[:space:]]*[-+?:]?=[[:space:]]*/, "", rest)

                    parent_dir = FILENAME
                    sub(/\/[^\/]+$/, "", parent_dir)

                    count = split(rest, items, /[[:space:]]+/)
                    for (i = 1; i <= count; i++) {
                        item = items[i]
                        if (item ~ /^[^[:space:]]+\.o$/) {
                            module = item
                            sub(/^.*\//, "", module)
                            sub(/\.o$/, "", module)
                            print "direct\t" sym "\t" module "\t" FILENAME
                        } else if (item ~ /^[^[:space:]$]+\/$/) {
                            sub_dir = parent_dir "/" item
                            sub(/\/$/, "", sub_dir)
                            parse_delegated_subdir(sym, sub_dir)
                        }
                    }
                }
            ' \
            | awk -F '\t' '
                $1 == "direct" {
                    norm = $3
                    gsub(/-/, "_", norm)
                    direct_mod[norm] = 1
                    print $2 "\t" $3 "\t" $4
                    next
                }
                $1 == "delegated" {
                    d[++n] = $0
                }
                END {
                    for (i = 1; i <= n; i++) {
                        split(d[i], f, "\t")
                        norm = f[3]
                        gsub(/-/, "_", norm)
                        if (!(norm in direct_mod)) {
                            print f[2] "\t" f[3] "\t" f[4]
                        }
                    }
                }
            ' \
            | sort -u
    )

    MODULE_SYMBOL_MAP_READY=1
}

restore_loaded_modules_to_initial_state() {
    local -n initial_modules_arr="$1"
    local current_module normalized idx
    local -A initial_modules_map=()
    local -A current_modules_map=()
    local -a current_modules=()
    local -a extra_modules=()
    local -a missing_modules=()

    for current_module in "${initial_modules_arr[@]}"; do
        normalized="${current_module//-/_}"
        initial_modules_map["$normalized"]=1
    done

    for _ in 1 2 3; do
        current_modules=()
        current_modules_map=()
        extra_modules=()
        missing_modules=()

        read_loaded_modules current_modules || return 1
        for current_module in "${current_modules[@]}"; do
            normalized="${current_module//-/_}"
            current_modules_map["$normalized"]=1
        done

        for ((idx = ${#current_modules[@]} - 1; idx >= 0; idx--)); do
            current_module="${current_modules[idx]}"
            normalized="${current_module//-/_}"
            if ! [[ -v initial_modules_map[$normalized] ]]; then
                extra_modules+=("$current_module")
            fi
        done

        for current_module in "${initial_modules_arr[@]}"; do
            normalized="${current_module//-/_}"
            if ! [[ -v current_modules_map[$normalized] ]]; then
                missing_modules+=("$current_module")
            fi
        done

        if ((${#extra_modules[@]} == 0 && ${#missing_modules[@]} == 0)); then
            return 0
        fi

        for current_module in "${extra_modules[@]}"; do
            modprobe -r "$current_module" >/dev/null 2>&1 || true
        done

        for current_module in "${missing_modules[@]}"; do
            modprobe "$current_module" >/dev/null 2>&1 || true
        done
    done

    current_modules=()
    current_modules_map=()
    extra_modules=()
    missing_modules=()

    read_loaded_modules current_modules || return 1
    for current_module in "${current_modules[@]}"; do
        normalized="${current_module//-/_}"
        current_modules_map["$normalized"]=1
        if ! [[ -v initial_modules_map[$normalized] ]]; then
            extra_modules+=("$current_module")
        fi
    done

    for current_module in "${initial_modules_arr[@]}"; do
        normalized="${current_module//-/_}"
        if ! [[ -v current_modules_map[$normalized] ]]; then
            missing_modules+=("$current_module")
        fi
    done

    ((${#extra_modules[@]} == 0 && ${#missing_modules[@]} == 0))
}

probe_unloaded_module_candidate() {
    local module_name="$1"
    local initial_modules_var_name="$2"

    echo "    Probing module: ${module_name}"

    if ! modprobe "$module_name" >/dev/null 2>&1; then
        echo "      (probe failed: could not load)"
        if restore_loaded_modules_to_initial_state "$initial_modules_var_name"; then
            return 0
        fi
        echo "      (probe failed: could not restore original module set)" >&2
        return 2
    fi

    if ! is_module_loaded_now "$module_name"; then
        echo "      (probe loaded nothing persistent; module did not stay initialized)"
        if restore_loaded_modules_to_initial_state "$initial_modules_var_name"; then
            return 0
        fi

        echo "      (probe failed: could not restore original module set)"
        return 2
    fi

    if restore_loaded_modules_to_initial_state "$initial_modules_var_name"; then
        echo "      (module can be loaded; keeping config and only reporting it)"
        return 1
    fi

    echo "      (probe failed: could not restore original module set)"
    return 2
}

probe_and_prune_unused_module_symbols() {
    local -
    local running_kernel_release target_kernel_release module_name normalized_module_name
    local probe_status
    local symbol module_list
    local -A initially_loaded_map=()
    local -a initially_loaded_modules=()
    local -a module_symbols=()
    local -a module_candidates=()

    echo
    echo "==> Probing currently unloaded module configs"

    if is_enabled "$DRY_RUN"; then
        echo "    (dry-run: active module probing is skipped)"
        return
    fi

    if ((EUID != 0)); then
        echo "    (requires root to load/unload modules safely; skipping)"
        return
    fi

    if ! command -v lsmod >/dev/null 2>&1 || ! command -v modprobe >/dev/null 2>&1 || ! command -v modinfo >/dev/null 2>&1; then
        echo "    (lsmod/modprobe/modinfo are required; skipping)"
        return
    fi

    running_kernel_release="$(running_kernel_release)"
    target_kernel_release="$(make -s KCONFIG_CONFIG="$CONFIG_FILE" kernelrelease 2>/dev/null || true)"
    if [[ -z "$target_kernel_release" ]]; then
        echo "    (could not resolve target kernelrelease; skipping)"
        return
    fi

    if [[ "$target_kernel_release" != "$running_kernel_release" ]]; then
        echo "    (target kernelrelease $target_kernel_release does not match running kernel $running_kernel_release; skipping)"
        return
    fi

    build_module_symbol_candidate_map
    read_loaded_modules initially_loaded_modules || die "Could not read the loaded module set; skipping probes"
    # Referenced by name through the cleanup function's nameref.
    # shellcheck disable=SC2034
    MODULE_PROBE_BASELINE=("${initially_loaded_modules[@]}")
    MODULE_PROBE_ACTIVE=true
    for module_name in "${initially_loaded_modules[@]}"; do
        initially_loaded_map["${module_name//-/_}"]=1
    done

    mapfile -t module_symbols < <(discover_config_module_symbols)
    for symbol in "${module_symbols[@]}"; do
        [[ -v MODULE_SYMBOL_TO_MODULES[$symbol] ]] || continue
        module_list="${MODULE_SYMBOL_TO_MODULES[$symbol]}"

        read -r -a module_candidates <<<"$module_list"
        if ((${#module_candidates[@]} != 1)); then
            continue
        fi

        module_name="${module_candidates[0]}"
        normalized_module_name="${module_name//-/_}"
        if [[ -v initially_loaded_map[$normalized_module_name] ]]; then
            continue
        fi

        if ! module_exists_for_running_kernel "$module_name"; then
            continue
        fi

        if probe_unloaded_module_candidate "$module_name" initially_loaded_modules; then
            probe_status=0
        else
            probe_status=$?
        fi

        case "$probe_status" in
            0)
                echo "    (disabling CONFIG_${symbol})"
                disable_config_symbol "$symbol"
                ;;
            1)
                echo "    (keeping CONFIG_${symbol}; module ${module_name} is currently unused but loadable)"
                ;;
            *)
                die "Module probe could not restore the original module set; config was not committed"
                ;;
        esac
    done

    MODULE_PROBE_ACTIVE=false
    return 0
}

discover_kconfig_symbols_by_pattern() {
    local pattern="$1" srcarch
    srcarch="$(resolve_kconfig_srcarch)"

    # Other architectures can give a shared symbol a different prompt (for
    # example, nios2 calls EARLY_PRINTK "Activate early kernel debugging" and
    # arm marks CPU_BIG_ENDIAN "(DEPRECATED)"), so skip arch/<other>/... just
    # like load_kconfig_metadata does.
    # shellcheck disable=SC2016
    find_kconfig_files \
        | xargs -0 -r awk -v pattern="$pattern" -v root="$KSRCDIR/arch/" -v arch="$srcarch/" '
            BEGIN {
                IGNORECASE = 1
            }

            FNR == 1 {
                sym = ""; is_toggle = 0; is_menuconfig = 0
                in_help = 0; in_continuation = 0
                menu_depth = 0; if_depth = 0
                last_menuconfig_sym = ""; menuconfig_pattern_match = 0
                delete menu_matches; delete if_matches
                IGNORECASE = 0
                rest = (index(FILENAME, root) == 1) ? substr(FILENAME, length(root) + 1) : ""
                skip = rest != "" && index(rest, "/") > 0 && index(rest, arch) != 1
                IGNORECASE = 1
            }

            skip { next }

            /\\[[:space:]]*$/ {
                in_continuation = 1
                next
            }

            in_continuation {
                in_continuation = /\\[[:space:]]*$/
                next
            }

            # Read a complete quoted Kconfig string, not an inner pair of quotes.
            # Expose the decoded text and the untouched tail for prompt guards.
            function quoted_property(line, quote, i, ch, escaped) {
                kconfig_text = ""; kconfig_tail = ""
                sub(/^[[:space:]]*[a-z_]+[[:space:]]*/, "", line)
                quote = substr(line, 1, 1)
                if (quote != "\"" && quote != sprintf("%c", 39)) return 0
                for (i = 2; i <= length(line); i++) {
                    ch = substr(line, i, 1)
                    if (escaped) { kconfig_text = kconfig_text ch; escaped = 0 }
                    else if (ch == "\\") escaped = 1
                    else if (ch == quote) { kconfig_tail = substr(line, i + 1); return 1 }
                    else kconfig_text = kconfig_text ch
                }
                return 0
            }

            function menu_context_matches(depth) {
                for (depth = menu_depth; depth >= 1; depth--) {
                    if (menu_matches[depth]) {
                        return 1
                    }
                }

                for (depth = if_depth; depth >= 1; depth--) {
                    if (if_matches[depth]) {
                        return 1
                    }
                }

                return 0
            }

            function maybe_emit(text) {
                if (sym != "" && is_toggle && (text ~ pattern || menu_context_matches())) {
                    print sym
                }
            }

            function clear_symbol() { sym = ""; is_toggle = 0; is_menuconfig = 0 }

            /^[[:space:]]*(help|---help---)([[:space:]]*)$/ {
                in_help = 1
                help_indent = -1
                next
            }

            in_help {
                if (/^[[:space:]]*$/) next
                if (match($0, /^[[:space:]]+/)) {
                    cur_indent = RLENGTH
                } else {
                    cur_indent = 0
                }
                if (help_indent < 0) {
                    help_indent = cur_indent
                    next
                }
                if (cur_indent >= help_indent) next
                in_help = 0
            }

            /^[[:space:]]*menu[[:space:]]/ {
                clear_symbol()
                menu_depth++
                menu_matches[menu_depth] = (quoted_property($0) && kconfig_text ~ pattern)
                next
            }

            /^[[:space:]]*endmenu([[:space:]]|$)/ {
                clear_symbol()
                if (menu_depth > 0) {
                    delete menu_matches[menu_depth]
                    menu_depth--
                }
                next
            }

            /^[[:space:]]*if[[:space:]]/ {
                save_ic = IGNORECASE; IGNORECASE = 0
                kw = $0; sub(/^[[:space:]]*/, "", kw)
                is_kconfig_kw = (substr(kw, 1, 3) == "if ")
                IGNORECASE = save_ic
                if (!is_kconfig_kw) next

                clear_symbol()
                if_depth++
                if_matches[if_depth] = 0
                if (menuconfig_pattern_match && last_menuconfig_sym != "") {
                    cond = kw
                    sub(/^if[[:space:]]+/, "", cond)
                    if (match(cond, "(^|[^A-Za-z0-9_])" last_menuconfig_sym "($|[^A-Za-z0-9_])")) {
                        if_matches[if_depth] = 1
                    }
                }
                next
            }

            /^[[:space:]]*endif([[:space:]]|$)/ {
                save_ic = IGNORECASE; IGNORECASE = 0
                kw = $0; sub(/^[[:space:]]*/, "", kw)
                is_kconfig_kw = (substr(kw, 1, 5) == "endif")
                IGNORECASE = save_ic
                if (!is_kconfig_kw) next

                clear_symbol()
                if (if_depth > 0) {
                    delete if_matches[if_depth]
                    if_depth--
                }
                next
            }

            /^[[:space:]]*(choice|endchoice|source|rsource|osource|orsource|comment)([[:space:]]|$)/ {
                clear_symbol(); next
            }

            /^[[:space:]]*menuconfig[[:space:]]+[A-Za-z0-9_]+/ {
                sym = $2
                is_toggle = 0
                is_menuconfig = 1
                last_menuconfig_sym = $2
                menuconfig_pattern_match = 0
                next
            }

            /^[[:space:]]*config[[:space:]]+[A-Za-z0-9_]+/ {
                sym = $2
                is_toggle = 0
                is_menuconfig = 0
                next
            }

            /^[[:space:]]*(bool|tristate|def_bool|def_tristate)([[:space:]]|$)/ {
                is_toggle = 1
                # def_* takes a default expression, never an inline prompt.
                if ($1 ~ /^def_/) next
                if (quoted_property($0)) {
                    text = kconfig_text
                    maybe_emit(text)
                    if (is_menuconfig && text ~ pattern) {
                        menuconfig_pattern_match = 1
                    }
                }
                next
            }

            /^[[:space:]]*prompt[[:space:]]/ {
                if (!quoted_property($0)) next
                maybe_emit(kconfig_text)
                if (is_menuconfig && kconfig_text ~ pattern) {
                    menuconfig_pattern_match = 1
                }
            }
        ' \
        | sort -u
}

discover_legacy_kconfig_symbols() {
    # AF_ALG remains an application ABI even when its prompts say deprecated.
    # DRM_AMD_DC_DCE (7.4+, "AMD DC support for legacy DCE ASICs") is the display
    # support of DCE 8-12 GPUs such as Polaris and Vega, unconditional before 7.4.
    # SYSFB_SIMPLEFB (deprecated in 7.4) goes through migrate_sysfb_simplefb.
    # CEPH_FS_INLINE_DATA (7.4+, deprecated, default n) is only enabled for a
    # filesystem that still holds inline data; without it those files read empty.
    discover_kconfig_symbols_by_pattern "(legacy|deprecated|obsolete|obsolet[oa]s?|backward[[:space:]-]?compat(ibility)?|backwards[[:space:]-]?compat(ibility)?|compatibility layer|provided only for backwards compatibility|provided only for backward compatibility|here only for backward compatibility|here only for backwards compatibility|(^|[^[:alpha:]])old([^[:alpha:]]|$))" \
        | awk '!/^CRYPTO_USER_API($|_)/ && $0 != "DRM_FBDEV_EMULATION" && $0 != "DRM_AMD_DC_DCE" && $0 != "SYSFB_SIMPLEFB" && $0 != "CEPH_FS_INLINE_DATA"'
}

discover_debug_trace_kconfig_symbols() {
    # PROC_MEM_FORCE_PTRACE only matches through "ptrace()": it is the hardened
    # /proc/pid/mem choice, and disabling it falls back to PROC_MEM_ALWAYS_FORCE.
    # IPV6_IOAM6_LWTUNNEL is IOAM in-band telemetry ("Trace insertion"), not debugging.
    # IP_NF_RAW/IP6_NF_RAW only mention TRACE as one user ("raw table support
    # (required for NOTRACK/TRACE)"); Docker 28+ writes its DROP rules there.
    # DEBUG_INFO_NONE, DEBUG_INFO_COMPRESSED_NONE, BRANCH_PROFILE_NONE and
    # DEBUG_FS_ALLOW_NONE are the disabled members of their Kconfig choices;
    # disabling them fails strict mode whenever their parent stays enabled.
    discover_kconfig_symbols_by_pattern "(debug|tracing|tracer|trace|ftrace|kgdb|kdb|kprobe|uprobe|sanitizer|gcov|coverage|fault[- ]?injection|runtime testing|developer use only|debugging only|only be enabled for testing|intended for testing|testing purposes|test only|not suitable for production|not for use in production|not in production kernels|not be enabled in production|do not use (it )?on production|do not enable on production|production (systems?|kernels?|builds?))" \
        | awk '$0 != "PROC_MEM_FORCE_PTRACE" && $0 != "IPV6_IOAM6_LWTUNNEL" && $0 != "IP_NF_RAW" && $0 != "IP6_NF_RAW" && $0 != "DEBUG_INFO_NONE" && $0 != "DEBUG_INFO_COMPRESSED_NONE" && $0 != "BRANCH_PROFILE_NONE" && $0 != "DEBUG_FS_ALLOW_NONE"'
}

discover_hardening_kconfig_symbols() {
    # INIT_STACK_NONE and RANDSTRUCT_NONE are the disabled members of their
    # choices in security/Kconfig.hardening; disabling every choice member makes
    # olddefconfig pick the choice default (INIT_STACK_ALL_ZERO on modern
    # compilers) and fails strict validation.
    discover_kconfig_symbols_by_pattern "(hardening|hardened|mitigations? for cpu vulnerabilities|stack protector|shadow stack|fortify|control flow integrity|kcfi|strict kernel rwx|strict module rwx|memory protection keys|remove the kernel mapping in user mode|reset memory attack mitigation)" \
        | awk '$0 != "QCOM_RPMH" && $0 != "INIT_STACK_NONE" && $0 != "RANDSTRUCT_NONE"'
}

discover_selftest_kconfig_symbols() {
    discover_kconfig_symbols_by_pattern "(self[- ]?tests?|selftest|kunit tests?|boot[- ]time self[- ]tests?|unit tests?|test for )"
}

discover_dangerous_kconfig_symbols() {
    discover_kconfig_symbols_by_pattern "(dangerous|unsafe)"
}

discover_coverage_kconfig_symbols() {
    # BRANCH_PROFILE_NONE is the disabled member of the Branch Profiling choice.
    discover_kconfig_symbols_by_pattern "(gcov|coverage|kernel profiling|code profiling|function profiler|branch profil|profile guided optimi[sz]ation|profile all if conditionals|likely/unlikely profiler)" \
        | awk '$0 != "BRANCH_PROFILE_NONE"'
}

discover_fault_injection_kconfig_symbols() {
    discover_kconfig_symbols_by_pattern "(fault[- ]?injection|fault injector|inject faults?|simulate io errors|failure injection|error[- ]?inj)"
}

is_x86_config() {
    ((_SYMBOL_CACHE_LOADED)) || _load_symbol_cache
    [[ "${_SYMBOL_VALUE_CACHE[X86]:-}" == "y" ]] \
        || [[ "${_SYMBOL_VALUE_CACHE[X86_64]:-}" == "y" ]] \
        || [[ "${_SYMBOL_VALUE_CACHE[X86_32]:-}" == "y" ]]
}

detect_host_cpu_vendor() {
    local vendor_id="" line

    if [[ -r "${HOST_ROOT}/proc/cpuinfo" ]]; then
        while IFS= read -r line; do
            if [[ "$line" == vendor_id* ]]; then
                vendor_id="${line#*: }"
                break
            fi
        done <"${HOST_ROOT}/proc/cpuinfo"
    fi

    case "$vendor_id" in
        GenuineIntel)
            printf '%s\n' "intel"
            ;;
        AuthenticAMD | HygonGenuine)
            printf '%s\n' "amd"
            ;;
        *)
            printf '%s\n' "unknown"
            ;;
    esac
}

append_unique_item() {
    local value="$1"
    local -n items_ref="$2"
    local existing

    [[ -n "$value" ]] || return 0

    for existing in "${items_ref[@]}"; do
        if [[ "$existing" == "$value" ]]; then
            return 0
        fi
    done

    items_ref+=("$value")
}

normalize_config_symbol_name() {
    REPLY="${1//[[:space:]]/}"
    REPLY="${REPLY#CONFIG_}"
}

declare -A _PROTECTED_CONFIG_SYMBOL_MAP=()

load_protected_config_symbols() {
    local raw_sym
    local -a raw_symbols=()

    _PROTECTED_CONFIG_SYMBOL_MAP=()

    IFS=',' read -r -a raw_symbols <<<"$PROTECTED_CONFIG_SYMBOLS"
    for raw_sym in "${raw_symbols[@]}"; do
        normalize_config_symbol_name "$raw_sym"
        if [[ -n "$REPLY" ]]; then
            [[ "$REPLY" =~ ^[A-Za-z0-9_]+$ ]] || die "Invalid protected symbol: $raw_sym"
            _PROTECTED_CONFIG_SYMBOL_MAP["$REPLY"]=1
        fi
    done
}

is_protected_config_symbol() {
    [[ -v _PROTECTED_CONFIG_SYMBOL_MAP[$1] ]]
}

disable_config_symbol() {
    normalize_config_symbol_name "$1"
    local normalized_sym="$REPLY"

    case "${_KCONFIG_TYPES[$normalized_sym]:-}" in
        bool | tristate) ;;
        *)
            echo "Skipping non-toggle symbol: CONFIG_${normalized_sym}"; return 0
            ;;
    esac

    if is_protected_config_symbol "$normalized_sym"; then
        echo "Skipping protected symbol: CONFIG_${normalized_sym}"
        return 0
    fi

    echo "Disabling: CONFIG_${normalized_sym}"
    cfg --disable "$normalized_sym"
    _SYMBOL_VALUE_CACHE["$normalized_sym"]=n
    _REQUESTED_VALUES["$normalized_sym"]=n
}

enable_config_symbol() {
    normalize_config_symbol_name "$1"
    local normalized_sym="$REPLY"

    case "${_KCONFIG_TYPES[$normalized_sym]:-}" in
        bool | tristate) ;;
        *)
            echo "Skipping non-toggle symbol: CONFIG_${normalized_sym}"; return 0
            ;;
    esac

    if is_protected_config_symbol "$normalized_sym"; then
        echo "Skipping protected symbol: CONFIG_${normalized_sym}"
        return 0
    fi

    if [[ "${2:-preserve}" == preserve ]] && is_baseline_module_symbol "$normalized_sym"; then
        echo "Enabling: CONFIG_${normalized_sym} (kept as module)"
        module_config_symbol "$normalized_sym"
        return 0
    fi

    echo "Enabling: CONFIG_${normalized_sym}"
    cfg --enable "$normalized_sym"
    _SYMBOL_VALUE_CACHE["$normalized_sym"]=y
    _REQUESTED_VALUES["$normalized_sym"]=y
}

module_config_symbol() {
    normalize_config_symbol_name "$1"
    local normalized_sym="$REPLY"
    if is_protected_config_symbol "$normalized_sym"; then
        echo "Skipping protected symbol: CONFIG_${normalized_sym}"
        return 0
    fi
    echo "Modularizing: CONFIG_${normalized_sym}"
    cfg --module "$normalized_sym"
    _SYMBOL_VALUE_CACHE["$normalized_sym"]=m
    _REQUESTED_VALUES["$normalized_sym"]=m
}

set_val_config_symbol() {
    local value="$2"
    normalize_config_symbol_name "$1"
    local normalized_sym="$REPLY"

    if is_protected_config_symbol "$normalized_sym"; then
        echo "Skipping protected symbol: CONFIG_${normalized_sym}"
        return 0
    fi

    echo "Setting: CONFIG_${normalized_sym}=$value"
    cfg --set-val "$normalized_sym" "$value"
    _SYMBOL_VALUE_CACHE["$normalized_sym"]="$value"
    _REQUESTED_VALUES["$normalized_sym"]="$value"
}

resolve_cpu_vendor_filter() {
    local mode
    mode="${CPU_VENDOR_FILTER@L}"

    case "$mode" in
        "" | none | off | 0)
            printf '%s\n' "none"
            ;;
        auto)
            detect_host_cpu_vendor
            ;;
        amd | intel)
            printf '%s\n' "$mode"
            ;;
        *)
            echo "Invalid CPU_VENDOR_FILTER: $CPU_VENDOR_FILTER (use none, auto, amd, or intel)" >&2
            exit 1
            ;;
    esac
}

detect_host_video_support() {
    local path module vendor class profile=""
    local -a detected_profiles=()

    while IFS= read -r -d '' path; do
        module=""
        if [[ -L "$path/device/driver/module" ]]; then
            module="$(readlink -f "$path/device/driver/module")"
            module="${module##*/}"
        elif [[ -L "$path/device/driver" ]]; then
            module="$(readlink -f "$path/device/driver")"
            module="${module##*/}"
        fi

        case "$module" in
            amdgpu | radeon)
                profile="amd"
                ;;
            i915 | xe)
                profile="intel"
                ;;
            nouveau)
                profile="nouveau"
                ;;
            nvidia | nvidia_drm | nvidia_modeset | nvidia_uvm)
                profile="nvidia"
                ;;
            ast)
                profile="ast"
                ;;
            mgag200)
                profile="mgag200"
                ;;
            *)
                profile=""
                ;;
        esac

        append_unique_item "$profile" detected_profiles
    done < <(find "${HOST_ROOT}/sys/class/drm" -mindepth 1 -maxdepth 1 -type l -name 'card[0-9]*' -print0 2>/dev/null)

    if ((${#detected_profiles[@]} == 1)); then
        printf '%s\n' "${detected_profiles[0]}"
        return
    elif ((${#detected_profiles[@]} > 1)); then
        printf '%s\n' "multiple"
        return
    fi

    while IFS= read -r -d '' path; do
        [[ -r "$path/class" && -r "$path/vendor" ]] || continue
        class="$(<"$path/class")"
        class="${class#0x}"

        case "$class" in
            0300* | 0301* | 0302* | 0380*)
                ;;
            *)
                continue
                ;;
        esac

        vendor="$(<"$path/vendor")"
        case "${vendor@L}" in
            0x1002)
                profile="amd"
                ;;
            0x8086)
                profile="intel"
                ;;
            0x10de)
                profile="nvidia"
                ;;
            0x1a03)
                profile="ast"
                ;;
            0x102b)
                profile="mgag200"
                ;;
            *)
                profile=""
                ;;
        esac

        append_unique_item "$profile" detected_profiles
    done < <(find "${HOST_ROOT}/sys/bus/pci/devices" -mindepth 1 -maxdepth 1 -print0 2>/dev/null)

    if ((${#detected_profiles[@]} == 1)); then
        printf '%s\n' "${detected_profiles[0]}"
    elif ((${#detected_profiles[@]} > 1)); then
        printf '%s\n' "multiple"
    else
        printf '%s\n' "unknown"
    fi
}

resolve_video_support() {
    local mode
    mode="${VIDEO_SUPPORT@L}"

    case "$mode" in
        "" | none | off | 0)
            printf '%s\n' "none"
            ;;
        auto)
            detect_host_video_support
            ;;
        amd | intel | nvidia | nouveau | ast | mgag200)
            printf '%s\n' "$mode"
            ;;
        *)
            echo "Invalid VIDEO_SUPPORT: $VIDEO_SUPPORT (use none, auto, amd, intel, nvidia, nouveau, ast, or mgag200)" >&2
            exit 1
            ;;
    esac
}

detect_host_uefi_support() {
    if [[ -d "${HOST_ROOT}/sys/firmware/efi" ]]; then
        printf '%s\n' "on"
    else
        printf '%s\n' "off"
    fi
}

resolve_on_off_support() {
    local var_name="$1"
    local detect_fn="$2"
    local extra_on="${3:-}"
    local extra_off="${4:-}"
    local raw mode alias

    raw="${!var_name}"
    mode="${raw@L}"

    case "$mode" in
        "" | none)
            printf '%s\n' "none"
            return
            ;;
        auto)
            if [[ -n "$detect_fn" ]]; then
                "$detect_fn"
            else
                printf '%s\n' "auto"
            fi
            return
            ;;
        on | yes | true | 1 | enable | enabled)
            printf '%s\n' "on"
            return
            ;;
        off | no | false | 0 | disable | disabled)
            printf '%s\n' "off"
            return
            ;;
    esac

    for alias in $extra_on; do
        if [[ "$mode" == "$alias" ]]; then
            printf '%s\n' "on"
            return
        fi
    done

    for alias in $extra_off; do
        if [[ "$mode" == "$alias" ]]; then
            printf '%s\n' "off"
            return
        fi
    done

    echo "Invalid $var_name: $raw (use none, auto, on, or off)" >&2
    exit 1
}

resolve_uefi_support() {
    resolve_on_off_support UEFI_SUPPORT detect_host_uefi_support "uefi" "bios legacy"
}

detect_host_initrd_support() {
    local ramdisk_image=""
    local ramdisk_size=""

    if [[ -r "${HOST_ROOT}/sys/kernel/boot_params/data" ]]; then
        ramdisk_image="$(od -An -j $((0x218)) -N 4 -t u4 "${HOST_ROOT}/sys/kernel/boot_params/data" 2>/dev/null)" || true
        ramdisk_image="${ramdisk_image//[[:space:]]/}"
        ramdisk_size="$(od -An -j $((0x21c)) -N 4 -t u4 "${HOST_ROOT}/sys/kernel/boot_params/data" 2>/dev/null)" || true
        ramdisk_size="${ramdisk_size//[[:space:]]/}"

        if [[ -n "$ramdisk_image" && -n "$ramdisk_size" ]]; then
            if [[ "$ramdisk_image" != "0" && "$ramdisk_size" != "0" ]]; then
                printf '%s\n' "on"
            else
                printf '%s\n' "off"
            fi
            return
        fi
    fi

    local _cmdline
    if [[ -r "${HOST_ROOT}/proc/cmdline" ]] && {
        _cmdline="$(<"${HOST_ROOT}/proc/cmdline")"
        [[ "$_cmdline" =~ (^|[[:space:]])initrd= ]]
    }; then
        printf '%s\n' "on"
    else
        printf '%s\n' "unknown"
    fi
}

resolve_initrd_support() {
    resolve_on_off_support INITRD_SUPPORT detect_host_initrd_support "initrd initramfs"
}

detect_host_tpm_versions() {
    local path version description
    local -a versions=()

    for path in "${HOST_ROOT}"/sys/class/tpm/tpm*; do
        [[ -d "$path" ]] || continue

        version=""
        if [[ -r "$path/tpm_version_major" ]]; then
            local tpm_ver_raw
            tpm_ver_raw="$(<"$path/tpm_version_major")"
            tpm_ver_raw="${tpm_ver_raw//[[:space:]]/}"
            case "$tpm_ver_raw" in
                1)
                    version="1.2"
                    ;;
                2)
                    version="2.0"
                    ;;
            esac
        fi

        if [[ -z "$version" ]]; then
            if [[ -r "$path/device/description" ]]; then
                description="$(<"$path/device/description")"
                description="${description@L}"
            elif [[ -r "$path/description" ]]; then
                description="$(<"$path/description")"
                description="${description@L}"
            else
                description=""
            fi

            case "$description" in
                *"2.0"*)
                    version="2.0"
                    ;;
                *"1.2"*)
                    version="1.2"
                    ;;
                *)
                    version="unknown"
                    ;;
            esac
        fi

        append_unique_item "$version" versions
    done

    if ((${#versions[@]} == 0)); then
        printf '%s\n' "none"
        return
    fi

    printf '%s\n' "${versions[@]}"
}

detect_host_tpm_transports() {
    local path driver_mod driver_name dev_name hid modalias candidate sym
    local -a transports=()
    local -a matched=()

    for path in "${HOST_ROOT}"/sys/class/tpm/tpm*; do
        [[ -d "$path" ]] || continue
        driver_mod=""
        driver_name=""
        dev_name=""
        hid=""
        modalias=""
        matched=()

        if [[ -L "$path/device/driver/module" ]]; then
            driver_mod="$(readlink "$path/device/driver/module" 2>/dev/null || true)"
            driver_mod="${driver_mod##*/}"
            driver_mod="${driver_mod//-/_}"
        fi
        if [[ -L "$path/device/driver" ]]; then
            driver_name="$(readlink "$path/device/driver" 2>/dev/null || true)"
            driver_name="${driver_name##*/}"
            driver_name="${driver_name//-/_}"
        fi

        for candidate in "$driver_mod" "$driver_name"; do
            [[ -n "$candidate" ]] || continue
            case "$candidate" in
                tpm_crb | tpm_crb_acpi) matched=(TCG_CRB) ;;
                tpm_crb_ffa) matched=(TCG_CRB TCG_ARM_CRB_FFA) ;;
                tpm_tis | tpm_tis_acpi | tpm_tis_pnp) matched=(TCG_TIS_CORE TCG_TIS) ;;
                tpm_tis_spi) matched=(SPI TCG_TIS_CORE TCG_TIS_SPI) ;;
                tpm_tis_i2c) matched=(I2C TCG_TIS_CORE TCG_TIS_I2C) ;;
                tpm_tis_i2c_cr50 | tcg_tis_i2c_cr50) matched=(I2C TCG_TIS_I2C_CR50) ;;
                tpm_i2c_atmel | tpm_tis_i2c_atmel) matched=(I2C TCG_TIS_I2C_ATMEL) ;;
                tpm_i2c_infineon) matched=(I2C TCG_TIS_I2C_INFINEON) ;;
                tpm_i2c_nuvoton) matched=(I2C TCG_TIS_I2C_NUVOTON) ;;
                tpm_st33zp24_i2c) matched=(I2C TCG_TIS_ST33ZP24 TCG_TIS_ST33ZP24_I2C) ;;
                tpm_st33zp24_spi) matched=(SPI TCG_TIS_ST33ZP24 TCG_TIS_ST33ZP24_SPI) ;;
                tpm_tis_synquacer) matched=(TCG_TIS_CORE TCG_TIS_SYNQUACER) ;;
                tpm_nsc) matched=(TCG_NSC) ;;
                tpm_atmel) matched=(TCG_ATMEL) ;;
                tpm_infineon) matched=(TCG_INFINEON) ;;
                tpm_ibmvtpm) matched=(TCG_IBMVTPM) ;;
                tpm_loongson) matched=(TCG_LOONGSON) ;;
                xen_tpmfront) matched=(TCG_XEN) ;;
                tpm_vtpm_proxy) matched=(TCG_VTPM_PROXY) ;;
                tpm_ftpm_tee) matched=(TCG_FTPM_TEE) ;;
                tpm_svsm) matched=(TCG_SVSM) ;;
            esac
            ((${#matched[@]} > 0)) && break
        done

        if ((${#matched[@]} == 0)); then
            if [[ -r "$path/device/hid" ]]; then
                hid="$(<"$path/device/hid")"
                hid="${hid//[[:space:]]/}"
            elif [[ -L "$path/device" ]]; then
                dev_name="$(readlink "$path/device" 2>/dev/null || true)"
                dev_name="${dev_name##*/}"
                hid="${dev_name%%:*}"
            fi
            if [[ -z "$hid" && -r "$path/device/modalias" ]]; then
                modalias="$(<"$path/device/modalias")"
                if [[ "$modalias" == acpi:* ]]; then
                    hid="${modalias#acpi:}"
                    hid="${hid%%:*}"
                fi
            fi
            case "$hid" in
                PNP0C31 | ATM1200 | IFX0102 | BCM0101 | BCM0102 | NSC1200 | ICO0102 | SMO0768)
                    matched=(TCG_TIS_CORE TCG_TIS)
                    ;;
                GOOG0005)
                    matched=(I2C TCG_TIS_I2C_CR50)
                    ;;
            esac
        fi

        for sym in "${matched[@]}"; do
            append_unique_item "$sym" transports
        done
    done

    if ((${#transports[@]} > 0)); then
        printf '%s\n' "${transports[@]}"
    fi
}

resolve_tpm_support() {
    local mode detected

    mode="${TPM_SUPPORT@L}"
    if [[ "$mode" == "auto" ]]; then
        detected="$(detect_host_tpm_versions)"
        if [[ "$detected" == "none" ]]; then
            printf '%s\n' "off"
        else
            printf '%s\n' "$detected"
        fi
        return
    fi

    resolve_on_off_support TPM_SUPPORT detect_host_tpm_versions "tpm"
}

detect_host_dma_engine_support() {
    local path

    for path in "${HOST_ROOT}"/sys/class/dma/*; do
        [[ -e "$path" ]] || continue
        printf '%s\n' "on"
        return
    done

    printf '%s\n' "off"
}

resolve_dma_engine_support() {
    resolve_on_off_support DMA_ENGINE_SUPPORT detect_host_dma_engine_support "dma dmaengine"
}

# Platform-driver evidence readers. Everything comes from sysfs/procfs under HOST_ROOT;
# no dmidecode/lspci is run.

# Comma-separated ACPI device instances with the given HID (IPI0001:00,...), or nothing.
platform_acpi_instances() {
    local path
    local -a found=()
    for path in "${HOST_ROOT}/sys/bus/acpi/devices/$1:"*; do
        [[ -e "$path" ]] && found+=("${path##*/}")
    done
    ((${#found[@]})) && {
        local IFS=,
        printf '%s\n' "${found[*]}"
    }
    return 0
}

# True when an SMBIOS entry of the given type (38 = IPMI device) is exported.
platform_dmi_has_entry_type() {
    local path
    for path in "${HOST_ROOT}/sys/firmware/dmi/entries/$1-"*; do
        [[ -e "$path" ]] && return 0
    done
    return 1
}

platform_dmi_sys_vendor() {
    local file="${HOST_ROOT}/sys/class/dmi/id/sys_vendor" value
    [[ -r "$file" ]] || return 0
    value="$(<"$file")"
    _trim_kconfig_expr "$value"
    echo
}

# One line per PCI device: "bdf<TAB>vendor<TAB>device<TAB>class" (lower-case 0x.. ids, class without 0x).
list_platform_pci_devices() {
    local path vendor device class
    while IFS= read -r -d '' path; do
        [[ -r "$path/vendor" && -r "$path/device" && -r "$path/class" ]] || continue
        vendor="$(<"$path/vendor")"
        device="$(<"$path/device")"
        class="$(<"$path/class")"
        class="${class#0x}"
        printf '%s\t%s\t%s\t%s\n' "${path##*/}" "${vendor@L}" "${device@L}" "${class@L}"
    done < <(find "${HOST_ROOT}/sys/bus/pci/devices" -mindepth 1 -maxdepth 1 -print0 2>/dev/null | sort -z)
}

# Sets REPLY="<family> <model>" (decimal) from the first CPU of /proc/cpuinfo, or "".
detect_host_cpu_family_model() {
    local line family="" model=""
    REPLY=""
    [[ -r "${HOST_ROOT}/proc/cpuinfo" ]] || return 0
    while IFS= read -r line; do
        case "$line" in
            "cpu family"*) family="${line#*: }" ;;
            model[[:space:]]* | model:*) model="${line#*: }" ;;
            "") [[ -n "$family" || -n "$model" ]] && break ;;
        esac
    done <"${HOST_ROOT}/proc/cpuinfo"
    [[ "$family" =~ ^[0-9]+$ && "$model" =~ ^[0-9]+$ ]] && REPLY="$family $model"
    return 0
}

detect_host_iommu_support() {
    local path

    # The running kernel drives an IOMMU: /sys/class/iommu has entries (dmar0, ivhd0...).
    for path in "${HOST_ROOT}"/sys/class/iommu/*; do
        [[ -e "$path" ]] || continue
        printf '%s\n' "on"
        return
    done

    # Firmware advertises one even when the current kernel lacks the driver or booted
    # with it disabled: ACPI DMAR (Intel VT-d) or IVRS (AMD-Vi). The table itself is
    # root-only, but its existence is visible to everyone. A CPU/firmware without either
    # (a Celeron without VT-d, for example) resolves to off.
    for path in "${HOST_ROOT}/sys/firmware/acpi/tables/DMAR" "${HOST_ROOT}/sys/firmware/acpi/tables/IVRS"; do
        if [[ -e "$path" ]]; then
            printf '%s\n' "on"
            return
        fi
    done

    printf '%s\n' "off"
}

resolve_iommu_support() {
    resolve_on_off_support IOMMU_SUPPORT detect_host_iommu_support "iommu"
}

detect_host_numa_support() {
    local online=""

    if [[ ! -d "${HOST_ROOT}/sys/devices/system/node" ]]; then
        printf '%s\n' "off"
        return
    fi

    if compgen -G "${HOST_ROOT}/sys/devices/system/node/node[1-9]*" >/dev/null; then
        printf '%s\n' "on"
        return
    fi

    if [[ -r "${HOST_ROOT}/sys/devices/system/node/online" ]]; then
        online="$(<"${HOST_ROOT}/sys/devices/system/node/online")"
        online="${online//[[:space:]]/}"
        case "$online" in
            "" | 0)
                printf '%s\n' "off"
                ;;
            *)
                printf '%s\n' "on"
                ;;
        esac
        return
    fi

    printf '%s\n' "off"
}

resolve_numa_support() {
    resolve_on_off_support NUMA_SUPPORT detect_host_numa_support "numa"
}

resolve_numa_support_for_profile() {
    local mode
    mode="${NUMA_SUPPORT@L}"

    case "$mode" in
        "" | none)
            detect_host_numa_support
            ;;
        *)
            resolve_numa_support
            ;;
    esac
}

count_cpu_list_entries() {
    local cpu_list="$1"
    local cpu_tokens token start end count=0

    IFS=',' read -r -a cpu_tokens <<<"$cpu_list"
    for token in "${cpu_tokens[@]}"; do
        case "$token" in
            '')
                ;;
            *-*)
                if [[ "$token" =~ ^([0-9]+)-([0-9]+)$ ]]; then
                    start="${BASH_REMATCH[1]}"
                    end="${BASH_REMATCH[2]}"
                    if ((end < start)); then
                        return 1
                    fi
                    ((count += end - start + 1))
                else
                    return 1
                fi
                ;;
            *)
                if [[ "$token" =~ ^[0-9]+$ ]]; then
                    ((count += 1))
                else
                    return 1
                fi
                ;;
        esac
    done

    printf '%s\n' "$count"
}

detect_host_nr_cpus() {
    local path cpu_list count

    for path in \
        "${HOST_ROOT}/sys/devices/system/cpu/present" \
        "${HOST_ROOT}/sys/devices/system/cpu/possible" \
        "${HOST_ROOT}/sys/devices/system/cpu/online"; do
        [[ -r "$path" ]] || continue
        cpu_list="$(<"$path")"
        cpu_list="${cpu_list//[[:space:]]/}"
        count="$(count_cpu_list_entries "$cpu_list" 2>/dev/null || true)"
        if [[ "$count" =~ ^[1-9][0-9]*$ ]]; then
            printf '%s\n' "$count"
            return
        fi
    done

    if command -v getconf >/dev/null 2>&1; then
        count="$(getconf _NPROCESSORS_CONF 2>/dev/null || true)"
        if [[ "$count" =~ ^[1-9][0-9]*$ ]]; then
            printf '%s\n' "$count"
            return
        fi
    fi

    if command -v nproc >/dev/null 2>&1; then
        count="$(nproc --all 2>/dev/null || true)"
        if [[ "$count" =~ ^[1-9][0-9]*$ ]]; then
            printf '%s\n' "$count"
            return
        fi
    fi

    if [[ -r "${HOST_ROOT}/proc/cpuinfo" ]]; then
        count="$(awk '/^processor[[:space:]]*:/{count++} END{print count+0}' "${HOST_ROOT}/proc/cpuinfo" 2>/dev/null || true)"
        if [[ "$count" =~ ^[1-9][0-9]*$ ]]; then
            printf '%s\n' "$count"
            return
        fi
    fi

    printf '%s\n' "unknown"
}

resolve_nr_cpus() {
    local raw

    raw="${NR_CPUS@L}"

    case "$raw" in
        "" | none | off | keep)
            printf '%s\n' "none"
            ;;
        auto)
            detect_host_nr_cpus
            ;;
        *)
            if [[ "$raw" =~ ^[1-9][0-9]*$ ]]; then
                printf '%s\n' "$raw"
            else
                echo "Invalid NR_CPUS: $NR_CPUS (use none, auto, or a positive integer)" >&2
                exit 1
            fi
            ;;
    esac
}

resolve_application_profiles() {
    local raw normalized token
    local saw_none=0
    local -a profiles=()

    raw="${APPLICATIONS@L}"
    raw="${raw//,/ }"

    for token in $raw; do
        normalized="${token//_/-}"

        case "$normalized" in
            "")
                ;;
            none | off | 0)
                saw_none=1
                ;;
            desktop | multimedia | rocm | nebula | warp | samba | firehol | firewalld | iptables-legacy | openvswitch | ceph | nfs-client | nfs-server | openvpn | wireguard | docker | qemu | atop | bmon | btop | htop | iotop-c | cryptsetup | multipath | python | rasdaemon)
                if [[ "$saw_none" == "1" ]]; then
                    echo "Invalid APPLICATIONS: cannot combine 'none' with app profiles" >&2
                    exit 1
                fi
                append_unique_item "$normalized" profiles
                ;;
            *)
                echo "Invalid APPLICATIONS entry: $token" >&2
                echo "Use: desktop, multimedia, rocm, nebula, warp, samba, firehol, firewalld, iptables-legacy, openvswitch, ceph, nfs-client, nfs-server, openvpn, wireguard, docker, qemu, atop, bmon, btop, htop, iotop-c, cryptsetup, multipath, python, rasdaemon" >&2
                exit 1
                ;;
        esac
    done

    if [[ "$saw_none" == "1" ]]; then
        if ((${#profiles[@]} > 0)); then
            echo "Invalid APPLICATIONS: cannot combine 'none' with app profiles" >&2
            exit 1
        fi
        printf '%s\n' "none"
        return
    fi

    if ((${#profiles[@]} == 0)); then
        printf '%s\n' "none"
        return
    fi

    printf '%s\n' "${profiles[@]}"
}

resolve_cpu_vendor_or_detect() {
    local vendor_mode

    vendor_mode="${CPU_VENDOR_FILTER@L}"
    case "$vendor_mode" in
        "" | none | off | 0)
            detect_host_cpu_vendor
            ;;
        *)
            resolve_cpu_vendor_filter
            ;;
    esac
}

list_xfs_mountpoints() {
    if command -v findmnt >/dev/null 2>&1; then
        findmnt -rn -t xfs -o TARGET 2>/dev/null || true
    else
        awk '$3 == "xfs" { print $2 }' /proc/self/mounts 2>/dev/null || true
    fi
}

probe_xfs_deprecated_features() {
    local mountpoint info
    local saw_xfs=0
    local need_v4=0
    local need_ascii_ci=0

    if ! command -v xfs_info >/dev/null 2>&1; then
        printf '%s\n' "unavailable"
        return
    fi

    while IFS= read -r mountpoint; do
        [[ -n "$mountpoint" ]] || continue
        saw_xfs=1
        info="$(xfs_info "$mountpoint" 2>/dev/null || true)"
        if [[ -z "$info" ]]; then
            printf '%s\n' "unknown"
            return
        fi

        if [[ "$info" == *"crc=0"* ]]; then
            need_v4=1
        fi

        if [[ "$info" == *"ascii-ci=1"* ]]; then
            need_ascii_ci=1
        fi
    done < <(list_xfs_mountpoints)

    if [[ "$saw_xfs" == "0" ]]; then
        printf '%s\n' "none"
        return
    fi

    if [[ "$need_v4" == "0" && "$need_ascii_ci" == "0" ]]; then
        printf '%s\n' "clean"
        return
    fi

    if [[ "$need_v4" == "1" ]]; then
        printf '%s\n' "v4"
    fi

    if [[ "$need_ascii_ci" == "1" ]]; then
        printf '%s\n' "ascii_ci"
    fi
}

resolve_platform_drivers() {
    local mode="${PLATFORM_DRIVERS@L}"
    case "$mode" in
        "" | none | off | 0) printf '%s\n' "none" ;;
        auto) printf '%s\n' "auto" ;;
        *)
            echo "Invalid PLATFORM_DRIVERS: $PLATFORM_DRIVERS (use none or auto)" >&2
            exit 1
            ;;
    esac
}

detect_host_type() {
    local hypervisor_flag=0 has_cpuinfo=0 has_dmi=0
    local hypervisor_type="" dmi_text="" sys_vendor="" product_name="" path line vendor device
    local has_vmbus=0 has_xen=0 has_virtio=0 has_fw_cfg=0 has_vmware_pci=0 has_vbox_pci=0

    if [[ -r "${HOST_ROOT}/sys/hypervisor/type" ]]; then
        hypervisor_type="$(<"${HOST_ROOT}/sys/hypervisor/type")"
        hypervisor_type="${hypervisor_type//[[:space:]]/}"
    fi
    if [[ -r "${HOST_ROOT}/proc/cpuinfo" ]]; then
        while IFS= read -r line; do
            case "$line" in
                processor* | vendor_id*) has_cpuinfo=1 ;;
                flags*)
                    if [[ "$line" =~ (^|[[:space:]:])hypervisor([[:space:]]|$) ]]; then
                        hypervisor_flag=1
                    fi
                    ;;
            esac
        done <"${HOST_ROOT}/proc/cpuinfo"
    fi
    for path in sys_vendor product_name board_vendor bios_vendor chassis_vendor; do
        [[ -r "${HOST_ROOT}/sys/class/dmi/id/$path" ]] || continue
        line="$(<"${HOST_ROOT}/sys/class/dmi/id/$path")"
        line="${line//$'\n'/ }"
        if [[ "$path" == sys_vendor ]]; then sys_vendor="$line"; fi
        if [[ "$path" == product_name ]]; then product_name="$line"; fi
        if [[ -n "${line//[[:space:]]/}" ]]; then
            [[ "$path" == sys_vendor || "$path" == product_name ]] && has_dmi=1
            dmi_text+=" $line"
        fi
    done
    compgen -G "${HOST_ROOT}/sys/bus/vmbus/devices/*" >/dev/null && has_vmbus=1
    compgen -G "${HOST_ROOT}/sys/bus/xen/devices/*" >/dev/null && has_xen=1
    compgen -G "${HOST_ROOT}/sys/bus/virtio/devices/*" >/dev/null && has_virtio=1
    [[ -d "${HOST_ROOT}/sys/firmware/qemu_fw_cfg" ]] && has_fw_cfg=1
    while IFS= read -r -d '' path; do
        [[ -r "$path/vendor" && -r "$path/device" ]] || continue
        vendor="$(<"$path/vendor")"
        device="$(<"$path/device")"
        case "${vendor@L}:${device@L}" in
            0x15ad:*) has_vmware_pci=1 ;;
            0x80ee:0xcafe | 0x80ee:0xbeef) has_vbox_pci=1 ;;
        esac
    done < <(find "${HOST_ROOT}/sys/bus/pci/devices" -mindepth 1 -maxdepth 1 -print0 2>/dev/null)

    if [[ -n "$hypervisor_type" || "$has_xen" == 1 ]]; then
        printf '%s\n' "unknown"
        return
    fi
    if [[ "$has_vmbus" == 1 ]] \
        || { [[ "$hypervisor_flag" == 1 ]] && [[ "${sys_vendor@L}" == *"microsoft corporation"* && "${product_name@L}" == *"virtual machine"* ]]; }; then
        printf '%s\n' "hyperv"
        return
    fi
    if [[ "$has_vmware_pci" == 1 || "${dmi_text@L}" == *"vmware"* ]]; then
        printf '%s\n' "vmware"
        return
    fi
    if [[ "$has_vbox_pci" == 1 || "${dmi_text@L}" == *"virtualbox"* || "${dmi_text@L}" == *"innotek gmbh"* ]]; then
        printf '%s\n' "virtualbox"
        return
    fi
    if [[ "$has_fw_cfg" == 1 ]] \
        || { [[ "$hypervisor_flag" == 1 ]] && { [[ "$has_virtio" == 1 ]] || [[ "${dmi_text@L}" =~ (qemu|kvm|bochs|seabios|ovirt|rhev|openstack|proxmox) ]]; }; }; then
        printf '%s\n' "qemu"
        return
    fi
    if [[ "$hypervisor_flag" == 1 || "$has_virtio" == 1 ]] \
        || [[ "${dmi_text@L}" =~ (qemu|kvm|bochs|virtual|xen|bhyve|parallels|amazon[[:space:]]+ec2|google[[:space:]]+compute[[:space:]]+engine|hvm[[:space:]]+domu) ]]; then
        printf '%s\n' "unknown"
        return
    fi
    if [[ "$has_cpuinfo" == 1 && "$has_dmi" == 1 ]]; then
        printf '%s\n' "baremetal"
        return
    fi
    printf '%s\n' "unknown"
}

resolve_host_type() {
    local mode
    # Assigned by init_tunable through printf -v.
    # shellcheck disable=SC2153
    mode="${HOST_TYPE@L}"

    case "$mode" in
        "" | none)
            printf '%s\n' "none"
            ;;
        auto)
            if native_arch_detection_allowed; then
                detect_host_type
            else
                echo "Host type detection skipped for cross compilation or a different target architecture" >&2
                printf '%s\n' "unknown"
            fi
            ;;
        baremetal | native)
            printf '%s\n' "baremetal"
            ;;
        qemu | kvm)
            printf '%s\n' "qemu"
            ;;
        vmware | hyperv | virtualbox)
            printf '%s\n' "$mode"
            ;;
        *)
            echo "Invalid HOST_TYPE: $HOST_TYPE (use none, auto, baremetal, qemu (or kvm), vmware, hyperv, or virtualbox)" >&2
            exit 1
            ;;
    esac
}

detect_optimization_profile() {
    local profile=none reason="insufficient target role evidence; select server or desktop explicitly"
    local app server_app="" interactive_app="" host_type chassis="" path

    while IFS= read -r app; do
        case "$app" in
            desktop | multimedia) interactive_app="$app" ;;
            qemu | docker | ceph | nfs-server | samba | openvswitch) server_app="$app" ;;
        esac
    done <<<"$APPLICATIONS_RESOLVED"

    if [[ -n "$interactive_app" ]]; then
        profile=desktop
        reason="declared interactive application: $interactive_app"
    elif [[ -n "$server_app" ]]; then
        profile=server
        reason="declared server application: $server_app"
    elif [[ "${HOST_TYPE@L}" =~ ^(qemu|kvm|vmware|hyperv|virtualbox)$ ]]; then
        # Explicit guest targets must not inherit the build machine's chassis.
        profile=server
        reason="explicit guest target: $HOST_TYPE_EFFECTIVE; use desktop for an interactive guest"
    elif ! native_arch_detection_allowed; then
        reason="cross compilation or different target architecture; local role detection skipped"
    else
        host_type="$(detect_host_type)"
        if [[ "$HOST_TYPE_EFFECTIVE" == baremetal && "$host_type" != baremetal ]]; then
            reason="bare-metal target differs from the local host; local role detection skipped"
        elif [[ "$host_type" =~ ^(qemu|vmware|hyperv|virtualbox)$ ]]; then
            profile=server
            reason="detected guest: $host_type; use desktop for an interactive guest"
        elif [[ "$host_type" == baremetal ]]; then
            path="${HOST_ROOT}/sys/class/dmi/id/chassis_type"
            [[ ! -r "$path" ]] || chassis="$(<"$path")"
            chassis="${chassis//[[:space:]]/}"
            # SMBIOS type 3 distinguishes portable/desktop and server enclosures;
            # a GPU (including a BMC) or many CPUs does not establish the workload.
            case "$chassis" in
                3 | 4 | 6 | 7 | 8 | 9 | 10 | 13 | 14 | 15 | 16 | 24 | 30 | 31 | 32 | 35 | 36)
                    profile=desktop
                    reason="local desktop/portable chassis: SMBIOS type $chassis"
                    ;;
                17 | 23 | 25 | 28 | 29)
                    profile=server
                    reason="local server chassis: SMBIOS type $chassis"
                    ;;
            esac
        fi
    fi
    echo "==> Auto optimization profile: $profile ($reason)" >&2
    printf '%s\n' "$profile"
}

resolve_optimization_profile() {
    local mode
    mode="${OPTIMIZATION_PROFILE@L}"

    case "$mode" in
        "" | none | off | 0)
            printf '%s\n' "none"
            ;;
        auto)
            detect_optimization_profile
            ;;
        server | desktop | realtime)
            printf '%s\n' "$mode"
            ;;
        *)
            echo "Invalid OPTIMIZATION_PROFILE: $OPTIMIZATION_PROFILE (use none, auto, server, desktop, or realtime)" >&2
            exit 1
            ;;
    esac
}

resolve_validation_mode() {
    local mode="${VALIDATION_MODE@L}"

    case "$mode" in
        warn | strict)
            printf '%s\n' "$mode"
            ;;
        *)
            echo "Invalid VALIDATION_MODE: $VALIDATION_MODE (use warn or strict)" >&2
            exit 1
            ;;
    esac
}

resolve_preempt_mode() {
    local mode="${PREEMPT_MODE@L}"

    case "$mode" in
        "" | auto)
            printf '%s\n' "auto"
            ;;
        none | voluntary | lazy | full | rt)
            printf '%s\n' "$mode"
            ;;
        *)
            echo "Invalid PREEMPT_MODE: $PREEMPT_MODE (use auto, none, voluntary, lazy, full, or rt)" >&2
            exit 1
            ;;
    esac
}

resolve_timer_hz() {
    local value="${TIMER_HZ@L}"

    case "$value" in
        "" | auto)
            printf '%s\n' "auto"
            ;;
        100 | 250 | 300 | 1000)
            printf '%s\n' "$value"
            ;;
        *)
            echo "Invalid TIMER_HZ: $TIMER_HZ (use auto, 100, 250, 300, or 1000)" >&2
            exit 1
            ;;
    esac
}

resolve_auto_on_off_mode() {
    local name="$1"
    local value="${!name}"
    value="${value@L}"

    case "$value" in
        "" | auto)
            printf '%s\n' "auto"
            ;;
        on | off)
            printf '%s\n' "$value"
            ;;
        *)
            echo "Invalid $name: ${!name} (use auto, on, or off)" >&2
            exit 1
            ;;
    esac
}

resolve_native_cpu_mode() {
    local value="${NATIVE_CPU@L}"

    case "$value" in
        "" | none)
            printf '%s\n' "none"
            ;;
        auto | on | off)
            printf '%s\n' "$value"
            ;;
        *)
            echo "Invalid NATIVE_CPU: $NATIVE_CPU (use none, auto, on, or off)" >&2
            exit 1
            ;;
    esac
}

vendor_kconfig_files() {
    local path

    for path in \
        "$KSRCDIR/arch/x86/Kconfig" \
        "$KSRCDIR/arch/x86/Kconfig.cpu" \
        "$KSRCDIR/arch/x86/events/Kconfig" \
        "$KSRCDIR/arch/x86/kvm/Kconfig" \
        "$KSRCDIR/drivers/cpufreq/Kconfig.x86" \
        "$KSRCDIR/drivers/dma/Kconfig" \
        "$KSRCDIR/drivers/dma/amd/Kconfig" \
        "$KSRCDIR/drivers/edac/Kconfig" \
        "$KSRCDIR/drivers/idle/Kconfig" \
        "$KSRCDIR/drivers/iommu/amd/Kconfig" \
        "$KSRCDIR/drivers/iommu/intel/Kconfig" \
        "$KSRCDIR/drivers/ntb/amd/Kconfig" \
        "$KSRCDIR/drivers/ntb/intel/Kconfig" \
        "$KSRCDIR/drivers/pinctrl/intel/Kconfig" \
        "$KSRCDIR/drivers/platform/x86/amd/Kconfig" \
        "$KSRCDIR/drivers/platform/x86/amd/hfi/Kconfig" \
        "$KSRCDIR/drivers/platform/x86/amd/hsmp/Kconfig" \
        "$KSRCDIR/drivers/platform/x86/amd/pmc/Kconfig" \
        "$KSRCDIR/drivers/platform/x86/amd/pmf/Kconfig" \
        "$KSRCDIR/drivers/platform/x86/intel/Kconfig" \
        "$KSRCDIR/drivers/platform/x86/intel/atomisp2/Kconfig" \
        "$KSRCDIR/drivers/platform/x86/intel/ifs/Kconfig" \
        "$KSRCDIR/drivers/platform/x86/intel/int1092/Kconfig" \
        "$KSRCDIR/drivers/platform/x86/intel/int3472/Kconfig" \
        "$KSRCDIR/drivers/platform/x86/intel/pmc/Kconfig" \
        "$KSRCDIR/drivers/platform/x86/intel/pmt/Kconfig" \
        "$KSRCDIR/drivers/platform/x86/intel/speed_select_if/Kconfig" \
        "$KSRCDIR/drivers/platform/x86/intel/telemetry/Kconfig" \
        "$KSRCDIR/drivers/platform/x86/intel/uncore-frequency/Kconfig" \
        "$KSRCDIR/drivers/platform/x86/intel/wmi/Kconfig" \
        "$KSRCDIR/drivers/thermal/intel/Kconfig" \
        "$KSRCDIR/drivers/virt/coco/tdx-guest/Kconfig" \
        "$KSRCDIR/drivers/virt/coco/sev-guest/Kconfig"; do
        if [[ -f "$path" ]]; then
            printf '%s\0' "$path"
        fi
    done
}

discover_vendor_kconfig_symbols() {
    local vendor="$1"
    local include_re exclude_re

    case "$vendor" in
        intel)
            include_re='CPU_SUP_INTEL|KVM_INTEL|INTEL_TDX|X86_INTEL_|INTEL_IDLE|INTEL_IFS|X86_SGX'
            # OFF is the default of a choice that also exists on AMD hosts.
            # Disabling every choice member just makes Kconfig restore OFF.
            exclude_re='CPU_SUP_AMD|CPU_SUP_HYGON|KVM_AMD|AMD_MEM_ENCRYPT|SEV|X86_AMD_|AMD_HFI|X86_INTEL_TSX_MODE_OFF'
            ;;
        amd)
            include_re='CPU_SUP_AMD|CPU_SUP_HYGON|KVM_AMD|AMD_MEM_ENCRYPT|SEV|X86_AMD_|AMD_HFI'
            exclude_re='CPU_SUP_INTEL|KVM_INTEL|INTEL_TDX|X86_INTEL_|INTEL_IDLE|INTEL_IFS|X86_SGX'
            ;;
        *)
            return 0
            ;;
    esac

    # shellcheck disable=SC2016
    vendor_kconfig_files \
        | xargs -0 -r awk -v include_re="$include_re" -v exclude_re="$exclude_re" '
            function emit() {
                if (sym != "" && is_toggle && saw_include && !saw_exclude) {
                    print sym
                }
            }

            function positive_match(text, pattern, prefix) {
                if (!match(text, pattern)) {
                    return 0
                }

                prefix = substr(text, 1, RSTART - 1)
                gsub(/[[:space:](]+$/, "", prefix)
                return prefix !~ /!$/
            }

            # A dependency is vendor-only when every top-level "||" alternative
            # needs the vendor. MITIGATION_RETBLEED depends on
            # "(CPU_SUP_INTEL && ...) || MITIGATION_UNRET_ENTRY || ..." and also
            # covers AMD Zen 1/2, so a bare match on CPU_SUP_INTEL is not enough.
            function vendor_only_dependency(text, pattern, expr, depth, i, c, part) {
                expr = text
                sub(/^[[:space:]]*depends on[[:space:]]+/, "", expr)
                sub(/[[:space:]]*#.*$/, "", expr)
                depth = 0
                part = ""
                for (i = 1; i <= length(expr); i++) {
                    c = substr(expr, i, 1)
                    if (c == "(") {
                        depth++
                    } else if (c == ")") {
                        depth--
                    } else if (depth == 0 && substr(expr, i, 2) == "||") {
                        if (!positive_match(part, pattern)) {
                            return 0
                        }
                        part = ""
                        i++
                        continue
                    }
                    part = part c
                }

                return positive_match(part, pattern)
            }

            /^[[:space:]]*(config|menuconfig)[[:space:]]+[A-Za-z0-9_]+/ {
                emit()
                sym = $2
                is_toggle = 0
                saw_include = (sym ~ include_re)
                saw_exclude = (sym ~ exclude_re)
                next
            }

            /^[[:space:]]*(bool|tristate)([[:space:]]|$)/ {
                is_toggle = 1
                next
            }

            /^[[:space:]]*depends on[[:space:]]+/ {
                if (vendor_only_dependency($0, include_re)) {
                    saw_include = 1
                }

                if (positive_match($0, exclude_re)) {
                    saw_exclude = 1
                }
            }

            END {
                emit()
            }
        ' \
        | sort -u
}

disable_if_present() {
    local -a unique_syms=()
    local sym

    prepare_sorted_unique_symbols unique_syms "$@"
    for sym in "${unique_syms[@]}"; do
        if have_symbol "$sym"; then
            disable_config_symbol "$sym"
        fi
    done
}

optimize_compression() {
    enable_if_present SWAP
    # See configure_optimization_profile: zswap must stay off throughout.
    [[ "$ZSWAP" != off ]] || return 0
    enable_if_present ZSWAP ZSWAP_DEFAULT_ON
    select_if_present ZSWAP_COMPRESSOR_DEFAULT_LZO \
        ZSWAP_COMPRESSOR_DEFAULT_DEFLATE ZSWAP_COMPRESSOR_DEFAULT_842 \
        ZSWAP_COMPRESSOR_DEFAULT_LZ4 ZSWAP_COMPRESSOR_DEFAULT_LZ4HC \
        ZSWAP_COMPRESSOR_DEFAULT_ZSTD
}

request_explicit_symbol() {
    local sym="$1" value="$2"
    if ! have_symbol "$sym"; then
        _UNSUPPORTED_REQUESTS+=("CONFIG_$sym is not defined in this kernel tree")
        return
    fi
    case "${_KCONFIG_TYPES[$sym]:-}" in
        bool | tristate) ;;
        *)
            _UNSUPPORTED_REQUESTS+=("CONFIG_$sym is not a bool/tristate symbol"); return
            ;;
    esac
    if [[ "$value" == m && "${_KCONFIG_TYPES[$sym]}" != tristate ]]; then
        _UNSUPPORTED_REQUESTS+=("CONFIG_$sym cannot be built as a module")
        return
    fi
    if is_protected_config_symbol "$sym"; then
        # Preserve the symbol, but retain the explicit request for final validation.
        _REQUESTED_VALUES["$sym"]="$value"
        return
    fi
    case "$value" in
        y) enable_config_symbol "$sym" builtin ;;
        m) module_config_symbol "$sym" ;;
        n) disable_config_symbol "$sym" ;;
        *) die "Unsupported symbol request: $sym=$value" ;;
    esac
}

require_control_symbols() {
    local sym missing=0
    for sym in "$@"; do
        if ! have_symbol "$sym"; then
            _UNSUPPORTED_REQUESTS+=("CONFIG_$sym is not defined in this kernel tree")
            missing=1
        fi
    done
    ((missing == 0))
}

forget_control_requests() {
    # A later explicit parent override supersedes a profile's child requests.
    # Protected values are tracked separately and must still be preserved.
    local prefix="$1" sym
    for sym in "${!_REQUESTED_VALUES[@]}"; do
        if [[ "$sym" == "$prefix"* ]]; then
            unset '_REQUESTED_VALUES[$sym]'
        fi
    done
}

request_choice() {
    local selected="$1" sym desired
    shift
    require_control_symbols "$selected" || return 0
    for sym in "$selected" "$@"; do
        desired=n
        [[ "$sym" == "$selected" ]] && desired=y
        if is_protected_config_symbol "$sym" && [[ "${_SYMBOL_VALUE_CACHE[$sym]:-n}" != "$desired" ]]; then
            _UNSUPPORTED_REQUESTS+=("choice CONFIG_$selected conflicts with protected CONFIG_$sym")
            return 0
        fi
    done
    for sym in "$@"; do
        if [[ "$sym" != "$selected" ]] && have_symbol "$sym"; then
            request_explicit_symbol "$sym" n
        fi
    done
    request_explicit_symbol "$selected" y
}

configure_preemption() {
    local mode="$1" selected
    case "$mode" in
        keep) return ;;
        none) selected=PREEMPT_NONE ;;
        voluntary) selected=PREEMPT_VOLUNTARY ;;
        full | rt) selected=PREEMPT ;;
        lazy) selected=PREEMPT_LAZY ;;
    esac
    require_control_symbols "$selected" || return 0
    if [[ "$mode" == rt ]]; then
        require_control_symbols PREEMPT_RT || return 0
        request_explicit_symbol PREEMPT_RT y
    elif have_symbol PREEMPT_RT; then
        request_explicit_symbol PREEMPT_RT n
    fi
    # RT and DYNAMIC are outside the model choice. RT uses the full model.
    request_choice "$selected" PREEMPT_NONE PREEMPT_VOLUNTARY PREEMPT PREEMPT_LAZY
}

configure_tick_mode() {
    local mode="$1" selected
    case "$mode" in
        keep) return ;;
        periodic) selected=HZ_PERIODIC ;;
        idle) selected=NO_HZ_IDLE ;;
        full)
            selected=NO_HZ_FULL
            # Full dynticks selects its own accounting; supersede profile defaults.
            forget_control_requests TICK_CPU_ACCOUNTING
            forget_control_requests VIRT_CPU_ACCOUNTING
            ;;
    esac
    request_choice "$selected" HZ_PERIODIC NO_HZ_IDLE NO_HZ_FULL
    if [[ "$mode" != full ]] && ! is_symbol_enabled_now RCU_EXPERT; then
        # Without full dynticks or expert RCU settings, Kconfig removes offload
        # support. A later explicit symbol override still gets validated.
        forget_control_requests RCU_NOCB_CPU
    fi
}

configure_profile_scheduler() {
    local profile="$1" model="" tick=idle
    # Full dynticks is a realtime/HPC feature. Documentation/timers/no_hz.rst
    # says not to enable it by default: user/kernel transitions get more
    # expensive, and without nohz_full= no CPU is adaptive. It still forces
    # VIRT_CPU_ACCOUNTING_GEN, because TICK_CPU_ACCOUNTING depends on
    # !NO_HZ_FULL. The HAVE_* symbols are architecture capabilities (on for
    # every 64-bit x86 build), not a sign that the baseline asked for it.
    # A server that wants it passes --tick-mode=full.
    if [[ "$profile" == realtime ]] && is_symbol_enabled_now SMP \
        && is_symbol_enabled_now HAVE_CONTEXT_TRACKING_USER \
        && is_symbol_enabled_now HAVE_VIRT_CPU_ACCOUNTING_GEN; then
        tick=full
    fi
    if have_symbol NO_HZ_IDLE; then
        configure_tick_mode "$tick"
    fi
    case "$profile" in
        server)
            # 7.4 (7dadeaa6, "sched: Further restrict the preemption modes")
            # limits PREEMPT_NONE to ARCH_NO_PREEMPT and PREEMPT_VOLUNTARY to
            # architectures without PREEMPT_LAZY. x86, arm64 and the other
            # lazy-preemption targets then only have full and lazy; lazy is the
            # one that recovers the throughput of the old voluntary model.
            # config_has_symbol is the wrong test: a config migrated from 6.18
            # still lists PREEMPT_NONE, and requesting it fails strict mode.
            if kconfig_depends_met PREEMPT_NONE; then
                model=none
            elif kconfig_depends_met PREEMPT_LAZY; then
                model=lazy
            elif kconfig_depends_met PREEMPT_VOLUNTARY; then
                model=voluntary
            elif kconfig_depends_met PREEMPT; then
                model=full
            fi
            disable_if_present PREEMPT_DYNAMIC
            ;;
        desktop)
            if have_symbol PREEMPT && ! is_symbol_enabled_now ARCH_NO_PREEMPT; then
                model=full
            elif config_has_symbol PREEMPT_NONE; then
                model=none
            fi
            # HAVE_PREEMPT_DYNAMIC gates it up to 7.3; it was removed in 7.4,
            # where PREEMPT_DYNAMIC depends on ARCH_HAS_PREEMPT_LAZY instead.
            if config_has_symbol PREEMPT_DYNAMIC || is_symbol_enabled_now HAVE_PREEMPT_DYNAMIC \
                || is_symbol_enabled_now ARCH_HAS_PREEMPT_LAZY; then
                enable_if_present PREEMPT_DYNAMIC
            fi
            ;;
        realtime)
            if have_symbol PREEMPT_RT && is_symbol_enabled_now EXPERT \
                && is_symbol_enabled_now ARCH_SUPPORTS_RT && ! is_symbol_enabled_now COMPILE_TEST; then
                model=rt
            elif have_symbol PREEMPT && ! is_symbol_enabled_now ARCH_NO_PREEMPT; then
                echo "    (PREEMPT_RT prerequisites are not enabled; using full preemption)"
                model=full
            elif config_has_symbol PREEMPT_NONE; then
                echo "    (preemption is unavailable on this target; keeping non-preemptible model)"
                model=none
            fi
            disable_if_present PREEMPT_DYNAMIC
            ;;
    esac
    if [[ -n "$model" ]]; then
        configure_preemption "$model"
    fi
}

configure_thp_control() {
    [[ "$THP" != keep ]] || return 0
    require_control_symbols TRANSPARENT_HUGEPAGE || return 0
    forget_control_requests TRANSPARENT_HUGEPAGE
    if [[ "$THP" == off ]]; then
        forget_control_requests PERSISTENT_HUGE_ZERO_FOLIO
        request_explicit_symbol TRANSPARENT_HUGEPAGE n
    else
        require_control_symbols "TRANSPARENT_HUGEPAGE_${THP@U}" || return 0
        request_explicit_symbol TRANSPARENT_HUGEPAGE y
        request_choice "TRANSPARENT_HUGEPAGE_${THP@U}" \
            TRANSPARENT_HUGEPAGE_ALWAYS TRANSPARENT_HUGEPAGE_MADVISE TRANSPARENT_HUGEPAGE_NEVER
    fi
}

configure_zswap_control() {
    [[ "$ZSWAP" != keep || "$ZSWAP_COMPRESSOR" != keep ]] || return 0
    require_control_symbols ZSWAP || return 0
    if [[ "$ZSWAP" == off ]]; then
        forget_control_requests ZSWAP
        request_explicit_symbol ZSWAP n
        return
    fi
    request_explicit_symbol SWAP y
    request_explicit_symbol ZSWAP y
    if [[ "$ZSWAP" == on ]]; then
        request_explicit_symbol ZSWAP_DEFAULT_ON y
    fi
    if [[ "$ZSWAP_COMPRESSOR" != keep ]]; then
        request_choice "ZSWAP_COMPRESSOR_DEFAULT_${ZSWAP_COMPRESSOR@U}" \
            ZSWAP_COMPRESSOR_DEFAULT_LZO ZSWAP_COMPRESSOR_DEFAULT_LZ4 \
            ZSWAP_COMPRESSOR_DEFAULT_LZ4HC ZSWAP_COMPRESSOR_DEFAULT_ZSTD \
            ZSWAP_COMPRESSOR_DEFAULT_DEFLATE ZSWAP_COMPRESSOR_DEFAULT_842
    fi
}

configure_zram_control() {
    [[ "$ZRAM" != keep || "$ZRAM_COMPRESSOR" != keep ]] || return 0
    require_control_symbols ZRAM || return 0
    local mode="$ZRAM" suffix backend
    if [[ "$mode" == keep ]]; then
        if [[ "$(symbol_value ZRAM)" == m ]]; then
            mode=module
        else
            mode=builtin
        fi
    fi
    if [[ "$mode" == module ]] && ! is_symbol_enabled_now MODULES; then
        _UNSUPPORTED_REQUESTS+=("ZRAM=module requires CONFIG_MODULES=y; module support was not changed")
        return
    fi
    case "$mode" in
        off)
            request_explicit_symbol ZRAM n; return
            ;;
        module) request_explicit_symbol ZRAM m ;;
        builtin) request_explicit_symbol ZRAM y ;;
    esac
    if [[ "$ZRAM_COMPRESSOR" != keep ]]; then
        suffix="${ZRAM_COMPRESSOR@U}"
        backend="$suffix"
        if [[ "$ZRAM_COMPRESSOR" == lzo-rle ]]; then
            suffix=LZORLE
            backend=LZO
        fi
        require_control_symbols "ZRAM_BACKEND_$backend" "ZRAM_DEF_COMP_$suffix" || return 0
        request_explicit_symbol "ZRAM_BACKEND_$backend" y
        request_choice "ZRAM_DEF_COMP_$suffix" ZRAM_DEF_COMP_LZORLE ZRAM_DEF_COMP_LZO \
            ZRAM_DEF_COMP_LZ4 ZRAM_DEF_COMP_LZ4HC ZRAM_DEF_COMP_ZSTD ZRAM_DEF_COMP_DEFLATE ZRAM_DEF_COMP_842
    fi
}

configure_numa_balancing_control() {
    [[ "$NUMA_BALANCING" != keep ]] || return 0
    require_control_symbols NUMA_BALANCING || return 0
    forget_control_requests NUMA_BALANCING
    if [[ "$NUMA_BALANCING" == off ]]; then
        request_explicit_symbol NUMA_BALANCING n
    else
        request_explicit_symbol NUMA y
        if have_symbol NUMA_MIGRATION; then
            request_explicit_symbol NUMA_MIGRATION y
        else
            request_explicit_symbol MIGRATION y
        fi
        request_explicit_symbol NUMA_BALANCING y
        request_explicit_symbol NUMA_BALANCING_DEFAULT_ENABLED y
    fi
}

configure_profile_numa_balancing() {
    [[ "$NUMA_SUPPORT_EFFECTIVE" != off && "$NUMA_BALANCING" != off ]] || return 0
    if [[ "$NUMA_BALANCING" == keep && "$NUMA_BALANCING_MODE_EFFECTIVE" == off ]]; then
        return 0
    fi
    if [[ "$NUMA_SUPPORT_EFFECTIVE" == on ]] || is_symbol_enabled_now NUMA; then
        # Reuse version-aware dependencies without changing the explicit control
        # or enabling NUMA on a non-NUMA baseline.
        NUMA_BALANCING=on configure_numa_balancing_control
    fi
}

configure_kmalloc_partition_control() {
    [[ "$KMALLOC_PARTITION" != keep ]] || return 0
    if have_symbol KMALLOC_PARTITION_CACHES; then
        # RANDOM_KMALLOC_CACHES is transitional in 7.2; do not request its value.
        if [[ "$KMALLOC_PARTITION" == off ]]; then
            request_explicit_symbol KMALLOC_PARTITION_CACHES n
        else
            require_control_symbols "KMALLOC_PARTITION_${KMALLOC_PARTITION@U}" || return 0
            request_explicit_symbol KMALLOC_PARTITION_CACHES y
            request_choice "KMALLOC_PARTITION_${KMALLOC_PARTITION@U}" \
                KMALLOC_PARTITION_RANDOM KMALLOC_PARTITION_TYPED
        fi
    elif [[ "$KMALLOC_PARTITION" == typed ]]; then
        _UNSUPPORTED_REQUESTS+=("typed kmalloc partitioning is not supported by this kernel")
    elif [[ "$KMALLOC_PARTITION" == random ]]; then
        request_explicit_symbol RANDOM_KMALLOC_CACHES y
    else
        request_explicit_symbol RANDOM_KMALLOC_CACHES n
    fi
}

configure_tcp_congestion_control() {
    [[ "$TCP_CONGESTION" != keep ]] || return 0
    require_control_symbols "DEFAULT_${TCP_CONGESTION@U}" || return 0
    request_explicit_symbol NET y
    request_explicit_symbol INET y
    request_explicit_symbol TCP_CONG_ADVANCED y
    if [[ "$TCP_CONGESTION" != reno ]]; then
        request_explicit_symbol "TCP_CONG_${TCP_CONGESTION@U}" y
    fi
    if [[ "$TCP_CONGESTION" == bbr ]]; then
        request_explicit_symbol NET_SCHED y
        request_explicit_symbol NET_SCH_FQ y
    fi
    request_choice "DEFAULT_${TCP_CONGESTION@U}" DEFAULT_BIC DEFAULT_CUBIC DEFAULT_HTCP \
        DEFAULT_HYBLA DEFAULT_VEGAS DEFAULT_VENO DEFAULT_WESTWOOD DEFAULT_DCTCP DEFAULT_CDG DEFAULT_BBR DEFAULT_RENO
}

configure_default_qdisc_control() {
    [[ "$DEFAULT_QDISC" != keep ]] || return 0
    local selected="DEFAULT_${DEFAULT_QDISC@U}"
    require_control_symbols NET_SCH_DEFAULT "$selected" || return 0
    if [[ "$DEFAULT_QDISC" != pfifo_fast ]]; then
        require_control_symbols "NET_SCH_${DEFAULT_QDISC@U}" || return 0
    fi
    if [[ "$DEFAULT_QDISC" == fq_pie ]]; then
        require_control_symbols NET_SCH_PIE || return 0
    fi
    request_explicit_symbol NET y
    request_explicit_symbol NET_SCHED y
    if [[ "$DEFAULT_QDISC" == fq_pie ]]; then
        request_explicit_symbol NET_SCH_PIE y
    fi
    if [[ "$DEFAULT_QDISC" != pfifo_fast ]]; then
        request_explicit_symbol "NET_SCH_${DEFAULT_QDISC@U}" y
    fi
    request_explicit_symbol NET_SCH_DEFAULT y
    request_choice "$selected" DEFAULT_FQ DEFAULT_CODEL DEFAULT_FQ_CODEL \
        DEFAULT_FQ_PIE DEFAULT_SFQ DEFAULT_PFIFO_FAST
}

configure_extended_controls() {
    configure_risk_controls
    case "$UCLAMP" in
        on)
            # Schedutil lives inside `if CPU_FREQ`; UCLAMP_TASK requires it.
            request_explicit_symbol CPU_FREQ y
            request_explicit_symbol CPU_FREQ_GOV_SCHEDUTIL y
            request_explicit_symbol UCLAMP_TASK y
            ;;
        off)
            forget_control_requests UCLAMP_TASK
            request_explicit_symbol UCLAMP_TASK n
            ;;
    esac
    case "$AUTOGROUP" in
        on) request_explicit_symbol SCHED_AUTOGROUP y ;;
        off) request_explicit_symbol SCHED_AUTOGROUP n ;;
    esac
    _load_symbol_cache
    configure_preemption "$PREEMPTION"
    if [[ "$PREEMPTION_EFFECTIVE" == rt ]]; then
        # These profile defaults cannot survive PREEMPT_RT's dependencies.
        forget_control_requests TRANSPARENT_HUGEPAGE
        forget_control_requests PERSISTENT_HUGE_ZERO_FOLIO
        forget_control_requests NUMA_BALANCING
        forget_control_requests DETECT_HUNG_TASK_BLOCKER
        disable_if_present TRANSPARENT_HUGEPAGE NUMA_BALANCING
    fi
    case "$PREEMPT_DYNAMIC" in
        on) request_explicit_symbol PREEMPT_DYNAMIC y ;;
        off) request_explicit_symbol PREEMPT_DYNAMIC n ;;
    esac
    configure_tick_mode "$TICK_MODE"
    configure_thp_control
    case "$LRU_GEN" in
        on)
            request_explicit_symbol LRU_GEN y
            request_explicit_symbol LRU_GEN_ENABLED y
            ;;
        off)
            request_explicit_symbol LRU_GEN_ENABLED n
            request_explicit_symbol LRU_GEN n
            ;;
    esac
    configure_zswap_control
    configure_zram_control
    configure_numa_balancing_control
    configure_kmalloc_partition_control
    configure_tcp_congestion_control
    configure_default_qdisc_control
    case "$IO_URING" in
        on) request_explicit_symbol IO_URING y ;;
        off)
            if is_symbol_enabled_now EXPERT; then
                request_explicit_symbol IO_URING n
            else
                _UNSUPPORTED_REQUESTS+=("IO_URING=off requires CONFIG_EXPERT=y; EXPERT was not changed")
            fi
            ;;
    esac
}

configure_risk_controls() {
    local setting sym mode
    _load_symbol_cache
    for setting in MODULE_FORCE_LOAD MODULE_FORCE_UNLOAD OBSOLETE_CRYPTO; do
        mode="${!setting}"
        [[ "$mode" != keep ]] || continue
        sym="$setting"
        [[ "$setting" != OBSOLETE_CRYPTO ]] || sym=CRYPTO_USER_API_ENABLE_OBSOLETE
        if [[ "$mode" == on ]]; then
            if [[ "$setting" == MODULE_FORCE_* ]] && ! is_symbol_enabled_now MODULES; then
                _UNSUPPORTED_REQUESTS+=("$setting=on requires CONFIG_MODULES=y; module support was not changed")
                continue
            fi
            if [[ "$setting" == MODULE_FORCE_UNLOAD ]] && ! is_symbol_enabled_now MODULE_UNLOAD; then
                _UNSUPPORTED_REQUESTS+=("MODULE_FORCE_UNLOAD=on requires CONFIG_MODULE_UNLOAD=y")
                continue
            fi
            request_explicit_symbol "$sym" y
        else
            request_explicit_symbol "$sym" n
        fi
    done
    if [[ "$NFS_UDP" != keep ]]; then
        _load_symbol_cache
        if [[ "${_SYMBOL_VALUE_CACHE[NFS_FS]:-n}" == n ]]; then
            _UNSUPPORTED_REQUESTS+=("NFS_UDP=$NFS_UDP requires enabled CONFIG_NFS_FS; NFS was not enabled implicitly")
        elif [[ "$NFS_UDP" == off ]]; then
            request_explicit_symbol NFS_DISABLE_UDP_SUPPORT y
        else
            request_explicit_symbol NFS_DISABLE_UDP_SUPPORT n
        fi
    fi
}

prune_deprecated_aliases() {
    local alias replacement desired current
    local -a alias_targets=()
    # These aliases only select/imply replacement drivers in the audited trees.
    # Keep the replacement at least as available as the former alias. Kconfig
    # and strict validation still decide whether its dependencies are satisfied.
    while read -r alias replacement; do
        is_prunable_toggle "$alias" || continue
        _load_symbol_cache
        desired="${_SYMBOL_VALUE_CACHE[$alias]:-n}"
        [[ "$desired" == y || "$desired" == m ]] || continue
        alias_targets=("$alias")
        preserve_selected_prune_targets alias_targets
        ((${#alias_targets[@]})) || continue
        if ! have_symbol "$replacement"; then
            echo "Retaining CONFIG_$alias: replacement CONFIG_$replacement is unavailable"
            continue
        fi
        current="${_SYMBOL_VALUE_CACHE[$replacement]:-n}"
        [[ "$current" != y ]] || desired=y
        if is_protected_config_symbol "$replacement" && [[ "$current" != "$desired" ]]; then
            echo "Retaining CONFIG_$alias: replacement CONFIG_$replacement is protected at $current"
            continue
        fi
        echo "Migrating CONFIG_$alias to CONFIG_$replacement=$desired"
        request_explicit_symbol "$replacement" "$desired"
        disable_config_symbol "$alias"
    done <<'EOF'
HID_THINGM HID_LED
AK09911 AK8975
USB_EHCI_TEGRA USB_CHIPIDEA_TEGRA
USB_OHCI_HCD_OMAP3 USB_OHCI_HCD_PLATFORM
SND_SOC_INTEL_GLK_DA7219_MAX98357A_MACH SND_SOC_INTEL_SOF_DA7219_MACH
SND_SOC_INTEL_GLK_RT5682_MAX98357A_MACH SND_SOC_INTEL_SOF_RT5682_MACH
SND_SOC_INTEL_CML_LP_DA7219_MAX98357A_MACH SND_SOC_INTEL_SOF_DA7219_MACH
SND_SOC_INTEL_SOF_CML_RT1011_RT5682_MACH SND_SOC_INTEL_SOF_RT5682_MACH
EOF
}

# Linux 7.4 deprecates SYSFB_SIMPLEFB in favour of efidrm and vesadrm. Dropping
# it alone leaves simpledrm without the firmware framebuffer, and the host
# without an early console (initramfs prompts, a rescue shell over a BMC), so
# simpledrm users move to the replacements at the same level. A console on the
# fbdev simplefb driver still needs the option and keeps it.
migrate_sysfb_simplefb() {
    local level sym version
    local -a replacements=()
    is_prunable_toggle SYSFB_SIMPLEFB || return 0
    version="$(kernel_tree_version)"
    if ! [[ "$version" =~ ^([0-9]+)\.([0-9]+)$ ]] \
        || ((BASH_REMATCH[1] < 7 || (BASH_REMATCH[1] == 7 && BASH_REMATCH[2] < 4))); then
        return 0
    fi
    _load_symbol_cache
    [[ "${_SYMBOL_VALUE_CACHE[SYSFB_SIMPLEFB]:-n}" == y ]] || return 0
    level="${_SYMBOL_VALUE_CACHE[DRM_SIMPLEDRM]:-n}"
    if [[ "$level" == n ]]; then
        if [[ "${_SYMBOL_VALUE_CACHE[FB_SIMPLE]:-n}" != n ]]; then
            echo "Retaining CONFIG_SYSFB_SIMPLEFB: the fbdev simplefb console uses it"
        else
            disable_config_symbol SYSFB_SIMPLEFB
        fi
        return 0
    fi
    if [[ "${_SYMBOL_VALUE_CACHE[EFI]:-n}" == y ]] && have_symbol DRM_EFIDRM; then
        replacements+=(DRM_EFIDRM)
    fi
    if is_x86_config && have_symbol DRM_VESADRM; then
        replacements+=(DRM_VESADRM)
    fi
    if ((${#replacements[@]} == 0)); then
        echo "Retaining CONFIG_SYSFB_SIMPLEFB: neither efidrm nor vesadrm is available"
        return 0
    fi
    echo "Migrating CONFIG_SYSFB_SIMPLEFB to ${replacements[*]/#/CONFIG_}=$level"
    for sym in "${replacements[@]}"; do
        request_explicit_symbol "$sym" "$level"
    done
    disable_config_symbol SYSFB_SIMPLEFB
}

configure_symbol_overrides() {
    local sym value restored=false
    # Apply built-ins first so an explicit MODULES=y can precede module requests.
    for value in y m n; do
        for sym in "${!_EXPLICIT_SYMBOL_VALUES[@]}"; do
            [[ "${_EXPLICIT_SYMBOL_VALUES[$sym]}" == "$value" ]] || continue
            if [[ "$value" == m ]] && ! is_symbol_enabled_now MODULES; then
                _UNSUPPORTED_REQUESTS+=("CONFIG_$sym=m requires CONFIG_MODULES=y")
                continue
            fi
            ((_SYMBOL_CACHE_LOADED)) || _load_symbol_cache
            [[ "$value" == n || "${_SYMBOL_VALUE_CACHE[$sym]:-n}" != n ]] || restored=true
            request_explicit_symbol "$sym" "$value"
        done
    done
    # A parent the pruning turned off (DEBUG_FS) brings back the children whose
    # "is not set" line a refresh dropped, at their Kconfig default (BLK_DEBUG_FS=y).
    if is_enabled "$restored"; then
        refresh_config_visibility
        reassert_disable_requests "${!_EXPLICIT_SYMBOL_VALUES[@]}"
    fi
}

# VERSION.PATCHLEVEL of the target tree, or nothing when the Makefile does not say.
kernel_tree_version() {
    [[ -r "$KSRCDIR/Makefile" ]] || return 0
    awk -F '[[:space:]]*=[[:space:]]*' '
        $1 == "VERSION" && $2 ~ /^[0-9]+$/ { version = $2 }
        $1 == "PATCHLEVEL" && $2 ~ /^[0-9]+$/ { patchlevel = $2 }
        version != "" && patchlevel != "" { print version "." patchlevel; exit }
    ' "$KSRCDIR/Makefile"
}

# HugeTLB Vmemmap Optimization (HVO) may only default to on from Linux 7.2.
# Stable 6.18.51 took part of the HVO rework: it dropped reset_struct_pages()
# but kept a copy of the head vmemmap page as the shared tail page, because the
# zeroed per-zone tail page of 7.2 did not come with it. Freeing a HugeTLB page
# then copies the head struct pages into every restored vmemmap page (struct
# pages 64-66, 128-130...), and 65 inherits the folio's _nr_pages (512) where
# memcg_data lives. A later free takes 0x200 for a memcg pointer and oopses in
# uncharge_folio. Booted with init_on_free=1, 6.18.57 reports "Bad page state"
# as soon as HugeTLB pages are freed; 6.12.41, 6.18.12, 6.19.6, 7.0.14 and
# 7.2.0 report none.
# Kconfig cannot tell the trees apart, so the version decides, and an unknown
# version counts as affected.
configure_hugetlb_vmemmap_default() {
    local sym=HUGETLB_PAGE_OPTIMIZE_VMEMMAP_DEFAULT_ON version reason
    have_symbol "$sym" || return 0
    version="$(kernel_tree_version)"
    if [[ "$version" =~ ^([0-9]+)\.([0-9]+)$ ]] \
        && ((BASH_REMATCH[1] > 7 || (BASH_REMATCH[1] == 7 && BASH_REMATCH[2] >= 2))); then
        return 0
    fi
    reason="is only allowed from Linux 7.2 (tree: ${version:-unknown}); freeing HugeTLB pages with HVO corrupts struct pages"
    if [[ "${_EXPLICIT_SYMBOL_VALUES[$sym]:-}" == y ]]; then
        record_config_request_issue "CONFIG_$sym=y $reason"
    fi
    _load_symbol_cache
    is_symbol_enabled_now "$sym" || return 0
    if is_protected_config_symbol "$sym"; then
        # Protection keeps the value, but the kernel must not pass strict validation.
        [[ "${_EXPLICIT_SYMBOL_VALUES[$sym]:-}" == y ]] \
            || record_config_request_issue "protected CONFIG_$sym=y $reason"
        return 0
    fi
    echo
    echo "==> Disabling HVO by default on Linux ${version:-unknown} (allowed from 7.2)"
    disable_config_symbol "$sym"
}

_INITRAMFS_EVIDENCE=""
declare -a _INITRAMFS_REQUIRED_SYMBOLS=()
_BASELINE_INITRD=0

prepare_initramfs_check() {
    if [[ "$INITRAMFS_GENERATOR" == none && -z "$INITRAMFS_IMAGE" ]]; then
        [[ -z "$INITRAMFS_CONFIG" && "$INITRAMFS_COMPRESSION" == auto ]] \
            || die "Producer config/compression requires an initramfs generator"
        # Without a producer or an image, auto reads the initrd files that the
        # bootloader loads with every kernel, such as early microcode.
        [[ "$INITRD_COMPRESSION" == auto ]] || return 0
    fi
    command -v python3 >/dev/null || die "Initramfs inspection requires Python 3.11+ (or use --initramfs-generator=none)"
    python3 -B -c 'import sys; sys.exit(sys.version_info < (3, 11))' \
        || die "Initramfs inspection requires Python 3.11 or later"
    [[ -r "$SCRIPT_DIR/lib/initramfs_check.py" ]] || die "Missing helper: $SCRIPT_DIR/lib/initramfs_check.py"
    local -a boot_images=()
    [[ "$INITRD_COMPRESSION" == auto ]] && boot_images=(--bootloader-images)
    _INITRAMFS_EVIDENCE="$(python3 -B "$SCRIPT_DIR/lib/initramfs_check.py" discover \
        --host-root "${HOST_ROOT:-/}" "${boot_images[@]}" \
        --generator "$INITRAMFS_GENERATOR" --producer-config "$INITRAMFS_CONFIG" \
        --image "$INITRAMFS_IMAGE" --compression "$INITRAMFS_COMPRESSION")" \
        || die "Could not inspect initramfs compression; original config was not modified"
    if [[ "$INITRD_COMPRESSION" == auto ]]; then
        local requirements
        if requirements="$(python3 -B "$SCRIPT_DIR/lib/initramfs_check.py" requirements <<<"$_INITRAMFS_EVIDENCE")"; then
            mapfile -t _INITRAMFS_REQUIRED_SYMBOLS <<<"$requirements"
        elif [[ "$INITRAMFS_GENERATOR" == none && -z "$INITRAMFS_IMAGE" ]]; then
            die "INITRD_COMPRESSION=auto requires a generator, an initramfs image or initrd files that the bootloader loads"
        else
            _UNSUPPORTED_REQUESTS+=("Cannot infer initramfs decoder requirements")
        fi
    fi
}

verify_initramfs_result() {
    if [[ -z "$_INITRAMFS_EVIDENCE" ]]; then
        echo "Initramfs compression: not checked (--initramfs-generator=none)"
        return
    fi
    if ! python3 -B "$SCRIPT_DIR/lib/initramfs_check.py" validate --kernel-config "$CONFIG_FILE" <<<"$_INITRAMFS_EVIDENCE"; then
        if is_enabled "$STRICT"; then
            die "Strict initramfs validation failed; original config was not modified"
        fi
        echo "Warning: initramfs compatibility is not established; use --strict to reject this result." >&2
    fi
}

# A bootloader that passes initrd files (early microcode, usually) to every kernel
# expects initrd support; without it the kernel boots and silently ignores them.
warn_ignored_bootloader_images() {
    local images
    is_symbol_enabled_now BLK_DEV_INITRD && return 0
    native_arch_detection_allowed || return 0
    images="$(python3 -B "$SCRIPT_DIR/lib/initramfs_check.py" bootloader --host-root "${HOST_ROOT:-/}" 2>/dev/null)" \
        || return 0
    [[ -n "$images" ]] || return 0
    echo "Warning: the bootloader passes ${images//$'\n'/, } to every kernel, but CONFIG_BLK_DEV_INITRD is off: this kernel ignores them. --initrd-compression=auto adds initrd support and the decoders they need." >&2
}

configure_explicit_controls() {
    local sym selected
    if [[ "$SCHED_CACHE" != none ]]; then
        if [[ "$SCHED_CACHE" == on ]]; then
            request_explicit_symbol SCHED_CACHE y
        else
            request_explicit_symbol SCHED_CACHE n
        fi
    fi
    if [[ "$KERNEL_COMPRESSION" != keep ]]; then
        selected="KERNEL_${KERNEL_COMPRESSION@U}"
        request_choice "$selected" KERNEL_GZIP KERNEL_BZIP2 KERNEL_LZMA KERNEL_XZ KERNEL_LZO KERNEL_LZ4 KERNEL_ZSTD
    fi
    if [[ "$INITRD_COMPRESSION" == auto ]]; then
        for sym in "${_INITRAMFS_REQUIRED_SYMBOLS[@]}"; do
            request_explicit_symbol "$sym" y
        done
        # Turning initrd support on also turns every RD_* decoder on (Kconfig
        # default y). A baseline without it had none, so keep only those that
        # the detected images need; an existing set of decoders is retained.
        if ((! _BASELINE_INITRD)); then
            for sym in RD_GZIP RD_BZIP2 RD_LZMA RD_XZ RD_LZO RD_LZ4 RD_ZSTD; do
                [[ " ${_INITRAMFS_REQUIRED_SYMBOLS[*]} " == *" $sym "* || -v _EXPLICIT_SYMBOL_VALUES[$sym] ]] && continue
                disable_if_present "$sym"
            done
        fi
    elif [[ "$INITRD_COMPRESSION" != keep ]]; then
        request_explicit_symbol BLK_DEV_INITRD y
        if [[ "$INITRD_COMPRESSION" != none ]]; then
            request_explicit_symbol "RD_${INITRD_COMPRESSION@U}" y
        fi
    fi
    case "$FIRMWARE_COMPRESSION" in
        on)
            request_explicit_symbol FW_LOADER_COMPRESS y
            request_explicit_symbol FW_LOADER_COMPRESS_XZ y
            request_explicit_symbol FW_LOADER_COMPRESS_ZSTD y
            ;;
        off)
            request_explicit_symbol FW_LOADER_COMPRESS n
            ;;
    esac
}

prepare_sorted_unique_symbols() {
    local -n symbols_ref="$1"
    local sym
    shift

    symbols_ref=()
    if (($# == 0)); then
        return
    fi

    local -A _dedup=()
    for sym in "$@"; do
        normalize_config_symbol_name "$sym"
        if [[ -n "$REPLY" ]] && ! [[ -v _dedup[$REPLY] ]]; then
            _dedup["$REPLY"]=1
        fi
    done

    # shellcheck disable=SC2034
    readarray -t symbols_ref < <(printf '%s\n' "${!_dedup[@]}" | sort)
}

is_inverse_disable_symbol() {
    normalize_config_symbol_name "$1"
    case "$REPLY" in
        # MTD_SPI_NOR_SWP_DISABLE is a legacy choice member, not an inverse
        # disable of a legacy feature; *_RUNTIME_DISABLE toggles depend on the
        # feature being pruned in the same pass (KSTACK_ERASE / STACKLEAK).
        MTD_SPI_NOR_SWP_DISABLE | *_RUNTIME_DISABLE)
            return 1
            ;;
        *_DISABLE | *_DISABLE_* | *_DISABLED | *_DISABLED_*)
            return 0
            ;;
        *)
            return 1
            ;;
    esac
}

disable_discovered_and_fixed_symbols() {
    local discover_fn="$1"
    shift
    local sym
    local -a syms=()
    local -a disable_syms=()
    local -a enable_inverse_syms=()

    if [[ -n "$discover_fn" ]]; then
        mapfile -t syms < <("$discover_fn")
    fi

    syms+=("$@")
    for sym in "${syms[@]}"; do
        is_prunable_toggle "$sym" || continue
        if is_inverse_disable_symbol "$sym"; then
            # Do not enable an inverse choice whose parent is absent/disabled.
            config_has_symbol "$sym" || continue
            enable_inverse_syms+=("$sym")
        else
            disable_syms+=("$sym")
        fi
    done

    if ((${#disable_syms[@]} > 0)); then
        preserve_selected_prune_targets disable_syms
        disable_if_present "${disable_syms[@]}"
    fi

    if ((${#enable_inverse_syms[@]} > 0)); then
        enable_if_present "${enable_inverse_syms[@]}"
    fi
}

# A parent enabled after pruning (FTRACE for rasdaemon) brings back children
# that the hidden-parent olddefconfig dropped from the file, at their Kconfig
# default (UPROBE_EVENTS=y). Disable again what was already requested off,
# except the symbols the caller is about to request.
reassert_disable_requests() {
    local sym
    local -A wanted=()
    for sym in "$@"; do
        wanted["$sym"]=1
    done
    ((_SYMBOL_CACHE_LOADED)) || _load_symbol_cache
    for sym in "${!_REQUESTED_VALUES[@]}"; do
        [[ "${_REQUESTED_VALUES[$sym]}" == n && ! -v wanted[$sym] ]] || continue
        [[ "${_SYMBOL_VALUE_CACHE[$sym]:-n}" == n ]] && continue
        disable_config_symbol "$sym"
    done
}

# Promptless toggles (SUNRPC, LOCKD, TRACING...) take the value of the options
# that select them, or their default. Pinning one fails as soon as a consumer is
# built in (SUNRPC kept =m while NFSD=y selects it), so application profiles drop
# them, together with any earlier request, instead of setting a value.
drop_hidden_toggle_requests() {
    local -n syms_ref="$1"
    local sym
    local -a kept=() hidden=()
    for sym in "${syms_ref[@]}"; do
        case "${_KCONFIG_TYPES[$sym]:-}" in
            bool | tristate)
                if [[ -z "${_KCONFIG_PROMPTS[$sym]:-}" ]]; then
                    hidden+=("$sym")
                    unset '_REQUESTED_VALUES[$sym]'
                    continue
                fi
                ;;
        esac
        kept+=("$sym")
    done
    syms_ref=("${kept[@]}")
    if ((${#hidden[@]} > 0)); then
        echo "    (no prompt, left to the options that select them: ${hidden[*]})"
    fi
}

# Fixed prune lists keep what an enabled feature selects: olddefconfig would
# turn it back on and --strict reject the run (OPENVSWITCH selects MPLS).
disable_unless_selected() {
    # Not "targets": preserve_selected_prune_targets uses that name as its nameref.
    local -a fixed_targets=("$@")
    preserve_selected_prune_targets fixed_targets
    ((${#fixed_targets[@]} == 0)) || disable_if_present "${fixed_targets[@]}"
}

enable_if_present() {
    local -a unique_syms=()
    local sym

    prepare_sorted_unique_symbols unique_syms "$@"
    for sym in "${unique_syms[@]}"; do
        if have_symbol "$sym"; then
            enable_config_symbol "$sym"
        fi
    done
}

# Refresh effective values after enabling parents; symbol discovery uses Kconfig.
refresh_config_visibility() {
    make KCONFIG_CONFIG="$CONFIG_FILE" olddefconfig >/dev/null
    invalidate_symbol_cache
}

# Like enable_if_present, but refreshes the config when any symbol was not
# already =y, so that symbols depending on it can be configured afterwards.
enable_parents_if_present() {
    local -a unique_syms=()
    local sym
    local needs_refresh=false

    prepare_sorted_unique_symbols unique_syms "$@"
    ((_SYMBOL_CACHE_LOADED)) || _load_symbol_cache
    for sym in "${unique_syms[@]}"; do
        if have_symbol "$sym" && ! is_protected_config_symbol "$sym" \
            && [[ "${_SYMBOL_VALUE_CACHE[$sym]:-n}" != "y" ]]; then
            needs_refresh=true
        fi
    done

    enable_if_present "${unique_syms[@]}"
    if is_enabled "$needs_refresh"; then
        refresh_config_visibility
    fi
}

# Like enable_if_present, but leaves symbols that are already =m or =y alone.
# Used for "make available" items such as I/O schedulers or TCP algorithms.
enable_if_unset() {
    local -a unique_syms=()
    local sym

    prepare_sorted_unique_symbols unique_syms "$@"
    ((_SYMBOL_CACHE_LOADED)) || _load_symbol_cache
    for sym in "${unique_syms[@]}"; do
        if have_symbol "$sym" && [[ "${_SYMBOL_VALUE_CACHE[$sym]:-n}" == "n" ]]; then
            enable_config_symbol "$sym"
        fi
    done
}

list_config_hz_symbols() {
    ((_SYMBOL_CACHE_LOADED)) || _load_symbol_cache
    local sym
    for sym in "${!_SYMBOL_VALUE_CACHE[@]}"; do
        [[ "$sym" == HZ_[0-9]* ]] && printf '%s\n' "$sym"
    done
}

configure_hz_profile() {
    local profile="$1"
    local sym
    local -a hz_syms=()
    local -a preferred_syms=()
    local -a other_syms=()

    mapfile -t hz_syms < <(list_config_hz_symbols)
    if ((${#hz_syms[@]} == 0)); then
        return
    fi

    case "$profile" in
        server)
            preferred_syms=(HZ_100 HZ_250 HZ_300 HZ_1000)
            ;;
        desktop)
            preferred_syms=(HZ_1000 HZ_300 HZ_250 HZ_100)
            ;;
        realtime)
            preferred_syms=(HZ_1000 HZ_300 HZ_250 HZ_100)
            ;;
        *)
            return
            ;;
    esac

    local selected_sym=""
    for sym in "${preferred_syms[@]}"; do
        if have_symbol "$sym"; then
            selected_sym="$sym"
            break
        fi
    done

    if [[ -z "$selected_sym" ]]; then
        echo "    (no compatible HZ_* option found for profile $profile; leaving current HZ selection unchanged)"
        return
    fi

    for sym in "${hz_syms[@]}"; do
        if [[ "$sym" != "$selected_sym" ]]; then
            other_syms+=("$sym")
        fi
    done

    select_if_present "$selected_sym" "${other_syms[@]}"
    if have_symbol HZ; then
        set_val_config_symbol HZ "${selected_sym#HZ_}"
    fi
}

select_if_present() {
    local selected="$1"
    shift
    normalize_config_symbol_name "$selected"
    selected="$REPLY"
    if have_symbol "$selected"; then
        if is_protected_config_symbol "$selected"; then
            echo "Skipping protected choice: CONFIG_${selected}"
            return
        fi
        disable_if_present "$@"
        enable_config_symbol "$selected"
    fi
}

configure_explicit_timer_hz() {
    local value="$1"
    local selected="HZ_${value}"
    local sym
    local -a hz_syms=()
    local -a other_syms=()

    echo
    echo "==> Applying explicit timer frequency: ${value} Hz"

    mapfile -t hz_syms < <(list_config_hz_symbols)
    if have_symbol "$selected"; then
        for sym in "${hz_syms[@]}"; do
            [[ "$sym" == "$selected" ]] || other_syms+=("$sym")
        done
        select_if_present "$selected" "${other_syms[@]}"
        if have_symbol HZ; then
            set_val_config_symbol HZ "$value"
        fi
        return
    fi

    if ((${#hz_syms[@]} == 0)) && have_symbol HZ; then
        set_val_config_symbol HZ "$value"
        return
    fi

    record_config_request_issue "TIMER_HZ=$value is unavailable in this kernel configuration"
}

configure_explicit_preempt_mode() {
    local mode="$1"
    local selected=""

    case "$mode" in
        none) selected="PREEMPT_NONE" ;;
        voluntary) selected="PREEMPT_VOLUNTARY" ;;
        lazy) selected="PREEMPT_LAZY" ;;
        full) selected="PREEMPT" ;;
        rt) selected="PREEMPT_RT" ;;
    esac

    echo
    echo "==> Applying explicit preemption mode: $mode"

    if ! have_symbol "$selected"; then
        record_config_request_issue "PREEMPT_MODE=$mode requires unavailable CONFIG_${selected}"
        return
    fi

    configure_preemption "$mode"

    if [[ "$mode" == "full" || "$mode" == "lazy" ]]; then
        enable_if_present PREEMPT_DYNAMIC
    else
        disable_if_present PREEMPT_DYNAMIC
    fi
}

enable_numa_balancing_support() {
    local explicit_request="${1:-false}"

    if ! have_symbol NUMA_BALANCING; then
        if is_enabled "$explicit_request"; then
            record_config_request_issue "NUMA_BALANCING_MODE=on requires unavailable CONFIG_NUMA_BALANCING"
        fi
        return
    fi

    # Linux 7.2 split NUMA-specific page migration from the generic
    # CONFIG_MIGRATION symbol. Enable whichever dependency exists.
    enable_if_present NUMA_MIGRATION MIGRATION NUMA_BALANCING NUMA_BALANCING_DEFAULT_ENABLED
}

disable_numa_balancing_support() {
    disable_if_present NUMA_BALANCING_DEFAULT_ENABLED NUMA_BALANCING
}

configure_sched_cache_mode() {
    local mode="$1"
    local profile="$2"

    if [[ "$mode" == "auto" ]]; then
        if [[ "$profile" == "server" || "$profile" == "desktop" ]]; then
            enable_if_present SCHED_CACHE
        fi
        return
    fi

    echo
    echo "==> Applying scheduler cache mode: $mode"
    if ! have_symbol SCHED_CACHE; then
        record_config_request_issue "SCHED_CACHE_MODE=$mode requires unavailable CONFIG_SCHED_CACHE"
        return
    fi

    if [[ "$mode" == "on" ]]; then
        enable_if_present SCHED_CACHE
    else
        disable_if_present SCHED_CACHE
    fi
}

configure_mglru_mode() {
    local mode="$1"
    local profile="$2"

    if [[ "$mode" == "auto" ]]; then
        if [[ "$profile" == "server" || "$profile" == "desktop" ]]; then
            enable_parents_if_present LRU_GEN
            enable_if_present LRU_GEN_ENABLED
            disable_if_present LRU_GEN_STATS
        fi
        return
    fi

    echo
    echo "==> Applying Multi-Gen LRU mode: $mode"
    if ! have_symbol LRU_GEN; then
        record_config_request_issue "MGLRU_MODE=$mode requires unavailable CONFIG_LRU_GEN"
        return
    fi

    if [[ "$mode" == "on" ]]; then
        enable_parents_if_present LRU_GEN
        enable_if_present LRU_GEN_ENABLED
        disable_if_present LRU_GEN_STATS
    else
        disable_if_present LRU_GEN_STATS LRU_GEN_ENABLED LRU_GEN
    fi
}

configure_explicit_numa_balancing_mode() {
    local mode="$1"

    [[ "$mode" == "auto" ]] && return

    echo
    echo "==> Applying explicit NUMA balancing mode: $mode"
    if [[ "$mode" == "on" ]]; then
        enable_numa_balancing_support true
    else
        disable_numa_balancing_support
    fi
}

configure_throughput_memory_defaults() {
    local profile="$1"
    local -a zswap_choice=(
        ZSWAP_COMPRESSOR_DEFAULT_DEFLATE
        ZSWAP_COMPRESSOR_DEFAULT_LZO
        ZSWAP_COMPRESSOR_DEFAULT_842
        ZSWAP_COMPRESSOR_DEFAULT_LZ4
        ZSWAP_COMPRESSOR_DEFAULT_LZ4HC
        ZSWAP_COMPRESSOR_DEFAULT_ZSTD
    )
    local -a preferred_compressors=()
    local sym selected=""
    local -a others=()

    # PERSISTENT_HUGE_ZERO_FOLIO (6.18+), RSEQ_SLICE_EXTENSION (7.0+) and
    # ZSWAP_SHRINKER_DEFAULT_ON are no-ops on older trees.
    enable_if_present \
        PERSISTENT_HUGE_ZERO_FOLIO \
        RSEQ_SLICE_EXTENSION
    [[ "$ZSWAP" == off ]] || enable_if_present ZSWAP_SHRINKER_DEFAULT_ON

    # Zswap (its allocator choice on 6.12) selects the required allocator level.
    # Pinning a baseline ZSMALLOC=m would conflict when built-in zswap selects y.

    # zswap compressor: zstd favours ratio (server), lz4 favours latency (desktop)
    [[ "$ZSWAP" == off ]] || case "$profile" in
        server) preferred_compressors=(ZSWAP_COMPRESSOR_DEFAULT_ZSTD ZSWAP_COMPRESSOR_DEFAULT_LZ4) ;;
        desktop) preferred_compressors=(ZSWAP_COMPRESSOR_DEFAULT_LZ4 ZSWAP_COMPRESSOR_DEFAULT_ZSTD) ;;
    esac

    for sym in "${preferred_compressors[@]}"; do
        if have_symbol "$sym"; then
            selected="$sym"
            break
        fi
    done

    if [[ -n "$selected" ]]; then
        for sym in "${zswap_choice[@]}"; do
            [[ "$sym" == "$selected" ]] || others+=("$sym")
        done
        select_if_present "$selected" "${others[@]}"
    fi

    # Tick-based cputime accounting avoids the per-transition overhead of
    # VIRT_CPU_ACCOUNTING_GEN. NO_HZ_FULL selects the latter, so leave it alone then.
    ((_SYMBOL_CACHE_LOADED)) || _load_symbol_cache
    if [[ "${_SYMBOL_VALUE_CACHE[NO_HZ_FULL]:-n}" != "y" ]]; then
        select_if_present TICK_CPU_ACCOUNTING VIRT_CPU_ACCOUNTING_GEN VIRT_CPU_ACCOUNTING_NATIVE
    fi
}

configure_native_cpu_profile() {
    local mode="$1"

    echo
    echo "==> Applying native CPU profile: $mode"

    if [[ "$mode" == on && -n "${CROSS_COMPILE:-}" ]]; then
        record_config_request_issue "NATIVE_CPU=on cannot infer the target CPU with CROSS_COMPILE set"
        return
    fi

    if ! is_x86_config; then
        echo "    (CONFIG_X86_NATIVE_CPU is x86_64 only; .config is not x86, skipping)"
        return
    fi

    if ! have_symbol X86_NATIVE_CPU; then
        if [[ "$mode" == "on" ]]; then
            record_config_request_issue "NATIVE_CPU=on requires unavailable CONFIG_X86_NATIVE_CPU (kernel 6.16+ with -march=native support)"
        else
            echo "    (CONFIG_X86_NATIVE_CPU not present in this tree; nothing to disable)"
        fi
        return
    fi

    if [[ "$mode" == "on" ]]; then
        echo "    (the resulting kernel is only valid on the CPU model used to build it)"
        enable_if_present X86_NATIVE_CPU
    else
        disable_if_present X86_NATIVE_CPU
    fi
}

# With absent=1 require a complete inventory with no matching CPU.
host_has_x86_cpu_flag() {
    [[ -r "${HOST_ROOT}/proc/cpuinfo" ]] || return 1
    # Missing flags or a heterogeneous CPU set cannot establish local support.
    awk -v flag="$1" -v absent="${2:-0}" '
        BEGIN { RS=""; FS="\n" }
        {
            cpu=0; flags=""; flag_lines=0
            for (i=1; i<=NF; i++) {
                if ($i ~ /^processor[[:space:]]*:/) cpu=1
                if ($i ~ /^flags[[:space:]]*:/) {
                    flags=$i; sub(/^[^:]*:[[:space:]]*/, "", flags); flag_lines++
                }
            }
            if (cpu) {
                seen++
                present = (flags ~ ("(^|[[:space:]])" flag "([[:space:]]|$)"))
                if (flag_lines != 1 || flags == "" || present == absent) missing=1
            }
        }
        END { exit !(seen && !missing) }
    ' "${HOST_ROOT}/proc/cpuinfo"
}

detect_host_posted_msi_support() {
    local path cap ecap arg option count=0
    local -a boot_args=() options=()
    REPLY="CPU flag cx16 is not confirmed on every visible CPU"
    host_has_x86_cpu_flag cx16 || return 1

    REPLY="boot parameters are unavailable"
    [[ -r "${HOST_ROOT}/proc/cmdline" ]] || return 1
    read -r -a boot_args <"${HOST_ROOT}/proc/cmdline" || true
    for arg in "${boot_args[@]}"; do
        REPLY="boot parameter $arg disables MSI, IOMMU or interrupt posting"
        case "$arg" in
            nointremap) return 1 ;;
            intremap=* | intel_iommu=* | iommu=* | pci=*)
                IFS=, read -r -a options <<<"${arg#*=}"
                for option in "${options[@]}"; do
                    case "${arg%%=*}:$option" in
                        intremap:off | intremap:nopost | intel_iommu:off | iommu:off | iommu:soft | pci:nomsi)
                            return 1
                            ;;
                    esac
                done
                ;;
        esac
    done

    # Intel's set_irq_posting_cap() requires PI on every remapping unit and
    # CX16 on the CPU. The sysfs ABI exports CAP/ECAP as unprefixed hex values.
    for path in "${HOST_ROOT}"/sys/class/iommu/*; do
        [[ -e "$path" ]] || continue
        REPLY="${path##*/} does not expose readable Intel VT-d capability registers"
        [[ -r "$path/intel-iommu/cap" && -r "$path/intel-iommu/ecap" ]] || return 1
        cap="$(<"$path/intel-iommu/cap")"
        ecap="$(<"$path/intel-iommu/ecap")"
        REPLY="${path##*/} has invalid Intel VT-d capability registers"
        [[ "$cap" =~ ^[[:xdigit:]]{1,16}$ && "$ecap" =~ ^[[:xdigit:]]{1,16}$ ]] || return 1
        REPLY="${path##*/} lacks interrupt remapping or posted-interrupt support"
        (((16#$cap & (1 << 59)) && (16#$ecap & (1 << 3)))) || return 1
        ((count += 1))
    done
    REPLY="no Intel VT-d capability registers are available; a DMAR table alone is insufficient"
    ((count > 0)) || return 1
    REPLY="$count Intel VT-d units support interrupt remapping and posted interrupts; CPU has cx16"
}

_request_native_crypto_accel() {
    local sym="$1" flag="$2" req="$3" label="$4"
    [[ "${_EXPLICIT_SYMBOL_VALUES[$sym]:-}" != n ]] || return 0
    ! is_protected_config_symbol "$sym" || return 0
    have_symbol "$sym" || return 0
    if is_symbol_enabled_now KMSAN \
        || [[ "${_SYMBOL_VALUE_CACHE[CRYPTO]:-n}" == n ]] \
        || [[ "${_SYMBOL_VALUE_CACHE[$req]:-n}" == n ]] \
        || ! kconfig_depends_met "$sym"; then
        echo "    ($label skipped: $req/crypto dependencies are disabled or KMSAN is enabled)"
        return 0
    fi
    if host_has_x86_cpu_flag "$flag"; then
        request_module_or_builtin "$sym" "CPU flag $flag on every visible CPU"
    else
        echo "    ($label skipped: CPU flag $flag is not confirmed on every visible CPU)"
    fi
}

configure_native_acceleration() {
    echo
    echo "==> Detecting local hardware acceleration"
    if [[ -n "${CROSS_COMPILE:-}" ]] || ! is_x86_config; then
        echo "    (local x86 detection skipped for cross compilation or a non-x86 target)"
        return
    fi

    configure_native_cpu_features

    # Newer libaes already supplies accelerated bulk modes through CRYPTO_AES.
    if have_symbol CRYPTO_LIB_AES_XTS; then
        echo "    (bulk AES acceleration is provided by libaes in this kernel)"
    elif [[ "${_EXPLICIT_SYMBOL_VALUES[CRYPTO_AES_NI_INTEL]:-}" != n ]] \
        && ! is_protected_config_symbol CRYPTO_AES_NI_INTEL \
        && have_symbol CRYPTO_AES_NI_INTEL; then
        if ! is_symbol_enabled_now KMSAN \
            && [[ "${_SYMBOL_VALUE_CACHE[CRYPTO]:-n}" != n ]] \
            && [[ "${_SYMBOL_VALUE_CACHE[CRYPTO_AES]:-n}" != n ]] \
            && kconfig_depends_met CRYPTO_AES_NI_INTEL; then
            if host_has_x86_cpu_flag aes; then
                request_module_or_builtin CRYPTO_AES_NI_INTEL "CPU flag aes on every visible CPU"
            else
                echo "    (AES-NI skipped: CPU flag aes is not confirmed on every visible CPU)"
            fi
        else
            echo "    (AES-NI skipped: AES/crypto dependencies are disabled or KMSAN is enabled)"
        fi
    fi

    # On 6.12-6.18 trees where arch-specific crypto modules still exist, enable
    # them only when the base algorithm is already enabled and every CPU confirms
    # the required instruction set. On newer trees these symbols are absent.
    _request_native_crypto_accel CRYPTO_GHASH_CLMUL_NI_INTEL pclmulqdq CRYPTO_GHASH "GHASH CLMUL-NI"
    _request_native_crypto_accel CRYPTO_POLYVAL_CLMUL_NI pclmulqdq CRYPTO_POLYVAL "POLYVAL CLMUL-NI"
    _request_native_crypto_accel CRYPTO_SHA1_SSSE3 ssse3 CRYPTO_SHA1 "SHA-1 SSSE3/SHA-NI"
    _request_native_crypto_accel CRYPTO_SHA256_SSSE3 ssse3 CRYPTO_SHA256 "SHA-256 SSSE3/SHA-NI"
    _request_native_crypto_accel CRYPTO_SHA512_SSSE3 ssse3 CRYPTO_SHA512 "SHA-512 SSSE3"
    _request_native_crypto_accel CRYPTO_CRC32C_INTEL sse4_2 CRYPTO_CRC32C "CRC32C SSE4.2"
    _request_native_crypto_accel CRYPTO_CRCT10DIF_PCLMUL pclmulqdq CRC_T10DIF "CRC-T10DIF PCLMUL"

    # Check after overrides; disabling PCI MSI can leave IRQ_REMAP stale until
    # olddefconfig. Hardware registers provide evidence that Kconfig cannot.
    if [[ "${_EXPLICIT_SYMBOL_VALUES[X86_POSTED_MSI]:-}" != n ]] \
        && ! is_protected_config_symbol X86_POSTED_MSI && have_symbol X86_POSTED_MSI; then
        if is_symbol_enabled_now IOMMU_SUPPORT && is_symbol_enabled_now INTEL_IOMMU \
            && kconfig_depends_met IRQ_REMAP && kconfig_depends_met X86_POSTED_MSI; then
            if detect_host_posted_msi_support; then
                echo "    ($REPLY)"
                enable_if_present X86_POSTED_MSI
                echo "    (runtime use still requires intremap=posted_msi; boot parameters are not modified)"
            else
                echo "    (posted MSI skipped: $REPLY)"
            fi
        else
            echo "    (posted MSI skipped: Intel IOMMU/interrupt-remapping dependencies are not enabled)"
        fi
    fi
}

configure_native_cpu_features() {
    local sym vendor path driver idle
    local -A seen_scaling_drivers=()
    if host_has_x86_cpu_flag x2apic; then
        configure_x86_x2apic
    else
        echo "    (x2APIC skipped: CPU flag x2apic is not confirmed on every visible CPU)"
    fi
    if host_has_x86_cpu_flag fred \
        && [[ "${_EXPLICIT_SYMBOL_VALUES[X86_FRED]:-}" != n ]] \
        && kconfig_depends_met X86_FRED; then
        enable_if_present X86_FRED
    fi
    if ! is_enabled "$PRUNE_HARDENING"; then
        if host_has_x86_cpu_flag umip \
            && [[ "${_EXPLICIT_SYMBOL_VALUES[X86_UMIP]:-}" != n ]] \
            && have_symbol X86_UMIP && [[ -n "${_KCONFIG_PROMPTS[X86_UMIP]:-}" ]] \
            && kconfig_depends_met X86_UMIP; then
            enable_if_present X86_UMIP
        fi
        if host_has_x86_cpu_flag pku \
            && [[ "${_EXPLICIT_SYMBOL_VALUES[X86_INTEL_MEMORY_PROTECTION_KEYS]:-}" != n ]] \
            && kconfig_depends_met X86_INTEL_MEMORY_PROTECTION_KEYS; then
            enable_if_present X86_INTEL_MEMORY_PROTECTION_KEYS
        fi
        if host_has_x86_cpu_flag user_shstk \
            && [[ "${_EXPLICIT_SYMBOL_VALUES[X86_USER_SHADOW_STACK]:-}" != n ]] \
            && kconfig_depends_met X86_USER_SHADOW_STACK; then
            enable_if_present X86_USER_SHADOW_STACK
        fi
    fi
    if host_has_x86_cpu_flag mce && host_has_x86_cpu_flag mca \
        && [[ "${_EXPLICIT_SYMBOL_VALUES[X86_MCE]:-}" != n ]] \
        && kconfig_depends_met X86_MCE; then
        enable_if_present X86_MCE
        vendor="$(detect_host_cpu_vendor)"
        case "$vendor" in
            intel) sym=X86_MCE_INTEL ;;
            amd) sym=X86_MCE_AMD ;;
            *) sym="" ;;
        esac
        if [[ -n "$sym" && "${_EXPLICIT_SYMBOL_VALUES[$sym]:-}" != n ]] && kconfig_depends_met "$sym"; then
            enable_if_present "$sym"
        fi
    fi

    # An active driver is stronger evidence than the CPU vendor: firmware can
    # withhold HWP/CPPC or the required ACPI objects on otherwise capable CPUs.
    for path in "${HOST_ROOT}"/sys/devices/system/cpu/cpufreq/policy*/scaling_driver; do
        [[ -r "$path" ]] || continue
        driver="$(<"$path")"
        [[ -n "$driver" && ! -v seen_scaling_drivers[$driver] ]] || continue
        seen_scaling_drivers["$driver"]=1
        case "$driver" in
            intel_pstate | intel_cpufreq) sym=X86_INTEL_PSTATE ;;
            amd-pstate | amd-pstate-epp | amd_pstate) sym=X86_AMD_PSTATE ;;
            acpi-cpufreq) sym=X86_ACPI_CPUFREQ ;;
            *) continue ;;
        esac
        [[ "${_EXPLICIT_SYMBOL_VALUES[$sym]:-}" != n && "${_EXPLICIT_SYMBOL_VALUES[CPU_FREQ]:-}" != n ]] || continue
        kconfig_depends_met CPU_FREQ || continue
        enable_parents_if_present CPU_FREQ
        is_symbol_enabled_now CPU_FREQ || continue
        kconfig_depends_met "$sym" || continue
        echo "    (active CPU frequency driver: $driver)"
        enable_if_present "$sym"
    done
    path="${HOST_ROOT}/sys/devices/system/cpu/cpuidle/current_driver"
    if [[ -r "$path" ]]; then
        idle="$(<"$path")"
        case "$idle" in
            intel_idle) sym=INTEL_IDLE ;;
            haltpoll) sym=HALTPOLL_CPUIDLE ;;
            *) sym="" ;;
        esac
        if [[ -n "$sym" && "${_EXPLICIT_SYMBOL_VALUES[CPU_IDLE]:-}" != n
            && "${_EXPLICIT_SYMBOL_VALUES[$sym]:-}" != n ]] && kconfig_depends_met CPU_IDLE; then
            enable_parents_if_present CPU_IDLE
            if kconfig_depends_met "$sym"; then
                echo "    (active CPU idle driver: $idle)"
                enable_if_present "$sym"
            fi
        fi
    fi
}

native_arch_detection_allowed() {
    local host_arch
    host_arch="$(uname -m)"
    host_arch="$(ARCH="$host_arch" resolve_kconfig_srcarch)"
    [[ -z "${CROSS_COMPILE:-}" && "$(resolve_kconfig_srcarch)" == "$host_arch" ]]
}

apply_native_arch_defaults() {
    is_enabled "$NATIVE_ARCH" || return 0
    if ! native_arch_detection_allowed; then
        echo "==> Native hardware detection skipped for cross compilation or a different target architecture"
        return 0
    fi
    command -v python3 >/dev/null || die "Native hardware detection requires Python 3.11+"
    [[ -r "$SCRIPT_DIR/lib/hardware_detect.py" && -r "$SCRIPT_DIR/lib/initramfs_check.py" ]] \
        || die "Native hardware detection requires the accompanying lib/ helpers"
    # Explicit controls, including 'none', take precedence regardless of CLI order.
    [[ -v _USER_TUNABLES[NATIVE_CPU] ]] || NATIVE_CPU=auto
    [[ -v _USER_TUNABLES[PLATFORM_DRIVERS] ]] || PLATFORM_DRIVERS=auto
}

native_arch_control_allows() {
    local control=""
    case "$1" in
        EFI*) control=UEFI_SUPPORT ;;
        TCG_* | HW_RANDOM_TPM) control=TPM_SUPPORT ;;
        IOMMU* | INTEL_IOMMU* | AMD_IOMMU*) control=IOMMU_SUPPORT ;;
        DMADEVICES) control=DMA_ENGINE_SUPPORT ;;
        BLK_DEV_INITRD) control=INITRD_SUPPORT ;;
        NUMA*) control=NUMA_SUPPORT ;;
        DRM*) control=VIDEO_SUPPORT ;;
    esac
    [[ -z "$control" || ! -v _USER_TUNABLES[$control] || "${!control}" == auto || "${!control}" == on ]]
}

add_native_arch_candidate() {
    local sym="$1" kind="$2" evidence="$3" value=y
    [[ -n "${_KCONFIG_PROMPTS[$sym]:-}" && ! -v native_blocked[$sym] ]] || return 0
    [[ ! -v _EXPLICIT_SYMBOL_VALUES[$sym] ]] || return 0
    is_protected_config_symbol "$sym" && return 0
    native_arch_control_allows "$sym" || return 0
    if [[ "$PLATFORM_DRIVERS_EFFECTIVE" == auto && "$_MEMORY_ECC_STATE" != on ]] \
        && is_memory_edac_symbol "$sym"; then
        return 0
    fi
    case "${_KCONFIG_TYPES[$sym]:-}" in bool | tristate) ;; *) return 0 ;; esac
    if is_baseline_module_symbol "$sym"; then
        value=m
    elif [[ "${_SYMBOL_VALUE_CACHE[$sym]:-n}" != y && "$kind" == module
        && "${_KCONFIG_TYPES[$sym]}" == tristate ]] && is_symbol_enabled_now MODULES; then
        # Without initrd, newly detected storage drivers must be available at boot.
        if is_symbol_enabled_now BLK_DEV_INITRD; then value=m; fi
    fi
    if [[ "${native_candidates[$sym]:-}" != y ]]; then
        native_candidates["$sym"]="$value"
        native_evidence["$sym"]="$evidence"
    fi
}

# SCSI_LOWLEVEL is the menu of host adapter drivers: the `if SCSI_LOWLEVEL && SCSI`
# block of drivers/scsi/Kconfig and the files it sources. sd, sr, sg and the transport
# classes sit outside it, so a disk behind AHCI, USB storage or virtio does not need it.
scsi_lowlevel_driver() {
    local sym="$1" entry
    local -a block=()
    mapfile -t block < <(awk '
        /^if SCSI_LOWLEVEL/ { inside = 1; print "if"; next }
        /^endif # SCSI_LOWLEVEL/ { inside = 0 }
        inside && $1 ~ /^(config|menuconfig)$/ { print "=" $2 }
        inside && $1 == "source" { gsub(/"/, "", $2); print $2 }
    ' "$KSRCDIR/drivers/scsi/Kconfig" 2>/dev/null)
    # A tree without the block markers keeps the parent.
    [[ "${block[0]:-}" == if ]] || return 0
    for entry in "${block[@]:1}"; do
        [[ "$entry" == "=$sym" ]] && return 0
        if [[ "$entry" != =* ]] && grep -qE "^(menu)?config $sym\$" "$KSRCDIR/$entry" 2>/dev/null; then
            return 0
        fi
    done
    return 1
}

add_native_arch_driver_parents() {
    local sym="$1" source="${MODULE_SYMBOL_KBUILD[$1]:-}" parent directory
    local -a parents=()
    case "${source#"$KSRCDIR/"}" in
        drivers/net/ethernet/*) parents=(NET NETDEVICES ETHERNET) ;;
        drivers/net/wireless/*) parents=(NET NETDEVICES WIRELESS WLAN CFG80211 MAC80211) ;;
        drivers/net/usb/*) parents=(NET NETDEVICES USB_SUPPORT USB USB_NET_DRIVERS) ;;
        drivers/net/phy/*) parents=(NET NETDEVICES PHYLIB) ;;
        drivers/usb/*) parents=(USB_SUPPORT USB) ;;
        drivers/ata/*) parents=(BLOCK SCSI ATA) ;;
        drivers/scsi/*)
            parents=(BLOCK SCSI)
            if scsi_lowlevel_driver "$sym"; then parents+=(SCSI_LOWLEVEL); fi
            ;;
        drivers/nvme/*) parents=(BLOCK) ;;
        drivers/mmc/*) parents=(MMC) ;;
        drivers/md/*) parents=(BLOCK MD) ;;
        drivers/input/*) parents=(INPUT) ;;
        drivers/tty/serial/8250/*) parents=(TTY SERIAL_8250) ;;
        drivers/tty/*) parents=(TTY) ;;
        drivers/hid/*) parents=(INPUT HID) ;;
        drivers/char/tpm/*) parents=(TCG_TPM) ;;
        drivers/i2c/*) parents=(I2C) ;;
        drivers/spi/*) parents=(SPI) ;;
        drivers/gpio/*) parents=(GPIOLIB) ;;
        drivers/pinctrl/*) parents=(PINCTRL) ;;
        drivers/hwmon/*) parents=(HWMON) ;;
        drivers/power/*) parents=(POWER_SUPPLY) ;;
        drivers/powercap/*) parents=(POWERCAP) ;;
        drivers/thermal/*) parents=(THERMAL) ;;
        drivers/watchdog/*) parents=(WATCHDOG) ;;
        drivers/bluetooth/*) parents=(NET BT) ;;
        drivers/rtc/*) parents=(RTC_CLASS) ;;
        drivers/gpu/drm/*) parents=(DRM) ;;
        drivers/dma/*) parents=(DMADEVICES) ;;
        drivers/crypto/*) parents=(CRYPTO CRYPTO_HW) ;;
        drivers/media/*) parents=(MEDIA_SUPPORT) ;;
        drivers/thunderbolt/*) parents=(USB4) ;;
        drivers/infiniband/*) parents=(INFINIBAND) ;;
        drivers/platform/x86/*) parents=(X86_PLATFORM_DEVICES) ;;
        drivers/acpi/*) parents=(ACPI) ;;
        sound/*) parents=(SOUND SND) ;;
    esac
    # Network vendor menus vary between kernel versions; use the target's names.
    directory="${source%/*}"
    while [[ "$directory" == "$KSRCDIR/"* ]]; do
        if [[ -r "$directory/Kconfig" ]]; then
            while read -r parent; do
                parents+=("$parent")
            done < <(awk '$1 ~ /^(menuconfig|config)$/ && $2 ~ /^(NET_VENDOR_|WLAN_VENDOR_)/ {print $2}' "$directory/Kconfig")
        fi
        directory="${directory%/*}"
    done
    for parent in "${parents[@]}"; do
        add_native_arch_candidate "$parent" symbol "parent for CONFIG_$sym"
    done
}

configure_native_arch() {
    native_arch_detection_allowed || return 0
    local kind name evidence sym module selector value changed=1 configured=false
    local facts original_config="$CONFIG_FILE" trial="$WORK_DIR/native.config"
    local -A modules_to_symbols=() native_candidates=() native_evidence=() native_blocked=() actual=()
    local -A hidden_modules=() reported_modules=()
    local -a matches=() ordered=()
    echo
    echo "==> Detecting local devices (sysfs, bound drivers and installed module aliases)"
    if [[ "$PLATFORM_DRIVERS_EFFECTIVE" == auto ]] && is_x86_config; then detect_host_memory_ecc; fi
    facts="$(python3 -B "$SCRIPT_DIR/lib/hardware_detect.py" --host-root "${HOST_ROOT:-/}" --kernel-srcdir "$KSRCDIR")" \
        || die "Native hardware discovery failed"
    ((_SYMBOL_CACHE_LOADED)) || _load_symbol_cache
    # Do not introduce a select chain that overrides an explicit/protected opt-out.
    for sym in "${!_KCONFIG_TYPES[@]}"; do
        if [[ -v _EXPLICIT_SYMBOL_VALUES[$sym] && "${_EXPLICIT_SYMBOL_VALUES[$sym]}" != y ]] \
            || { is_protected_config_symbol "$sym" && [[ "${_SYMBOL_VALUE_CACHE[$sym]:-n}" != y ]]; } \
            || ! native_arch_control_allows "$sym"; then
            native_blocked["$sym"]=1
        fi
    done
    while ((changed)); do
        changed=0
        for sym in "${!native_blocked[@]}"; do
            while read -r selector; do
                [[ -n "$selector" && ! -v native_blocked[$selector] ]] || continue
                native_blocked["$selector"]=1
                changed=1
            done <<<"${_KCONFIG_SELECTORS[$sym]:-}"
        done
    done
    if [[ "$PLATFORM_DRIVERS_EFFECTIVE" == auto && ! -v _USER_TUNABLES[PLATFORM_DRIVERS] ]]; then
        collect_platform_requests
        for sym in "${_PLATFORM_PARENTS[@]}"; do
            add_native_arch_candidate "$sym" symbol "detected platform driver parent"
        done
        for sym in "${_PLATFORM_REQUEST_ORDER[@]}"; do
            add_native_arch_candidate "$sym" module "${_PLATFORM_REQUESTS[$sym]}"
        done
    fi
    build_module_symbol_candidate_map
    for sym in "${!MODULE_SYMBOL_TO_MODULES[@]}"; do
        case "${_KCONFIG_TYPES[$sym]:-}" in bool | tristate) ;; *) continue ;; esac
        for module in ${MODULE_SYMBOL_TO_MODULES[$sym]}; do
            if [[ -n "${_KCONFIG_PROMPTS[$sym]:-}" ]]; then
                modules_to_symbols["${module//-/_}"]+=" $sym"
            else
                hidden_modules["${module//-/_}"]=1
            fi
        done
    done
    while IFS=$'\t' read -r kind name evidence; do
        [[ -n "$name" ]] || continue
        case "$kind" in
            notice) echo "    ($name: $evidence)" ;;
            symbol) add_native_arch_candidate "$name" symbol "$evidence" ;;
            modsymbol) add_native_arch_candidate "$name" module "$evidence" ;;
            module | builtin)
                read -r -a matches <<<"${modules_to_symbols[$name]:-}"
                if ((${#matches[@]} != 1)); then
                    [[ -v reported_modules[$name] ]] && continue
                    reported_modules["$name"]=1
                    if ((${#matches[@]} == 0)) && [[ -v hidden_modules[$name] ]]; then
                        echo "    ($name: hidden Kconfig support, left to its parent/selector options)"
                    else
                        echo "    ($name: no unique visible Kbuild mapping; review manually: $evidence)"
                    fi
                    continue
                fi
                sym="${matches[0]}"
                add_native_arch_candidate "$sym" "$kind" "$evidence"
                [[ -v native_candidates[$sym] ]] && add_native_arch_driver_parents "$sym"
                ;;
        esac
    done <<<"$facts"
    # Reuse firmware/platform detectors; absence never requests removal.
    if [[ "$(detect_host_initrd_support)" == on ]]; then
        add_native_arch_candidate BLK_DEV_INITRD symbol "current boot uses initrd"
    fi
    if [[ "$(detect_host_numa_support)" == on ]]; then
        add_native_arch_candidate NUMA symbol "multiple online NUMA nodes"
    fi
    if [[ "$(detect_host_dma_engine_support)" == on ]]; then
        add_native_arch_candidate DMADEVICES symbol "DMA channels present"
    fi
    if [[ "$(detect_host_uefi_support)" == on ]]; then
        for sym in EFI EFI_STUB EFI_PARTITION EFIVAR_FS; do
            add_native_arch_candidate "$sym" symbol "EFI firmware present"
        done
    fi
    if [[ "$(detect_host_tpm_versions)" != none ]]; then
        add_native_arch_candidate TCG_TPM symbol "TPM class device present"
        while IFS= read -r sym; do
            [[ -n "$sym" ]] || continue
            add_native_arch_candidate "$sym" symbol "detected TPM transport"
        done < <(detect_host_tpm_transports)
    fi
    if [[ "$(detect_host_iommu_support)" == on ]]; then
        add_native_arch_candidate IOMMU_SUPPORT symbol "IOMMU detected"
        if [[ -e "$HOST_ROOT/sys/firmware/acpi/tables/DMAR" ]] \
            || compgen -G "$HOST_ROOT/sys/class/iommu/*/intel-iommu" >/dev/null; then
            add_native_arch_candidate INTEL_IOMMU symbol "Intel VT-d unit or DMAR table"
        fi
        if [[ -e "$HOST_ROOT/sys/firmware/acpi/tables/IVRS" ]]; then
            add_native_arch_candidate AMD_IOMMU symbol "AMD IVRS table"
        fi
    fi
    ((${#native_candidates[@]})) || {
        echo "    (no eligible hardware candidates)"; return 0
    }
    mapfile -t ordered < <(printf '%s\n' "${!native_candidates[@]}" | sort)
    cp -- "$CONFIG_FILE" "$trial"
    # Probe eligibility in a separate config. This is intentionally not the
    # request ledger: only candidates accepted by real Kconfig become requests.
    local CONFIG_FILE="$trial"
    for sym in "${ordered[@]}"; do
        if [[ "${native_candidates[$sym]}" == m ]]; then cfg --module "$sym"; else cfg --enable "$sym"; fi
    done
    make KCONFIG_CONFIG="$trial" olddefconfig >/dev/null
    while IFS='=' read -r sym value; do
        [[ "$sym" == CONFIG_* ]] && actual["${sym#CONFIG_}"]="$value"
    done <"$trial"
    CONFIG_FILE="$original_config"
    for sym in "${ordered[@]}"; do
        value="${actual[$sym]:-n}"
        if [[ "$value" == y || "$value" == m ]]; then
            [[ "${_SYMBOL_VALUE_CACHE[$sym]:-n}" == "$value" ]] || configured=true
            echo "    ${native_evidence[$sym]} -> CONFIG_$sym=$value (Kconfig accepted)"
            request_explicit_symbol "$sym" "$value"
        else
            echo "    (CONFIG_$sym unavailable with current dependencies; review manually: ${native_evidence[$sym]})"
        fi
    done
    # Native CPU checks need the derived remapping/architecture capabilities
    # selected by these drivers in this run, not on a second invocation.
    if is_enabled "$configured"; then
        refresh_config_visibility
        # Restored parents can revive default-y children dropped by an earlier
        # refresh. Accepted hardware candidates already replaced their ledger entries.
        reassert_disable_requests
    fi
}

configure_orc_unwinder() {
    local sym
    # arch/x86/Kconfig.debug: the ORC unwinder is the x86_64 default and is
    # 5-10% faster than frame pointers (about 2-4MB more RAM). Only replace
    # the frame-pointer unwinder. UNWINDER_GUESS is the EXPERT choice with no
    # runtime overhead, so a baseline that picked it stays there. arm64
    # selects FRAME_POINTER itself and has no ORC unwinder; UNWINDER_ORC
    # depends on X86_64, so that target is unchanged. A protected member or
    # an explicit --enable-symbols/--disable-symbols for the choice wins.
    ((_SYMBOL_CACHE_LOADED)) || _load_symbol_cache
    [[ "${_SYMBOL_VALUE_CACHE[UNWINDER_FRAME_POINTER]:-n}" == y ]] || return 0
    for sym in UNWINDER_ORC UNWINDER_FRAME_POINTER UNWINDER_GUESS; do
        if is_protected_config_symbol "$sym" || [[ -v _EXPLICIT_SYMBOL_VALUES[$sym] ]]; then
            return 0
        fi
    done
    kconfig_depends_met UNWINDER_ORC || return 0
    request_choice UNWINDER_ORC UNWINDER_FRAME_POINTER UNWINDER_GUESS
}

configure_fast_checksums() {
    local sym slower
    # lib/crc/Kconfig (6.18+): CRC_OPTIMIZATIONS defaults to y. Disabling it
    # makes CRC much slower; the help says to keep it unless minimizing size.
    # It depends on !UML. CRC*_ARCH is promptless and follows this option, so
    # it is not set here. 6.12 has no CRC_OPTIMIZATIONS symbol.
    if kconfig_depends_met CRC_OPTIMIZATIONS; then
        enable_if_present CRC_OPTIMIZATIONS
    fi

    # lib/raid/Kconfig (6.18+) / lib/Kconfig (6.12): benchmark available RAID6
    # P+Q routines on init so the fastest SIMD implementation is selected when
    # RAID6_PQ is enabled.
    if [[ "${_EXPLICIT_SYMBOL_VALUES[RAID6_PQ]:-}" != n ]] \
        && [[ "${_EXPLICIT_SYMBOL_VALUES[RAID6_PQ_BENCHMARK]:-}" != n ]] \
        && kconfig_depends_met RAID6_PQ_BENCHMARK; then
        enable_if_present RAID6_PQ_BENCHMARK
    fi

    # 6.12 lib/Kconfig: the CRC32 choice defaults to slice-by-8, "the fastest".
    # Slice-by-4, Sarwate and the bit implementation are the slower members.
    # The choice depends on CRC32, so leave it when CRC32 is off.
    have_symbol CRC32_SLICEBY8 || return 0
    ((_SYMBOL_CACHE_LOADED)) || _load_symbol_cache
    [[ "${_SYMBOL_VALUE_CACHE[CRC32]:-y}" != n ]] || return 0
    for slower in CRC32_SLICEBY4 CRC32_SARWATE CRC32_BIT; do
        [[ "${_SYMBOL_VALUE_CACHE[$slower]:-n}" == y ]] || continue
        for sym in CRC32_SLICEBY8 CRC32_SLICEBY4 CRC32_SARWATE CRC32_BIT; do
            if is_protected_config_symbol "$sym" || [[ -v _EXPLICIT_SYMBOL_VALUES[$sym] ]]; then
                return 0
            fi
        done
        select_if_present CRC32_SLICEBY8 CRC32_SLICEBY4 CRC32_SARWATE CRC32_BIT
        return 0
    done
}

configure_bpf_jit() {
    # kernel/bpf/Kconfig: BPF_JIT compiles classic BPF (seccomp-bpf, socket
    # filters) and eBPF programs to native machine code instead of running the
    # software interpreter; architectures with ARCH_WANT_DEFAULT_BPF_JIT
    # (x86_64, arm64, powerpc, s390, loongarch, parisc) also default JIT on at
    # boot. When BPF_SYSCALL and HAVE_EBPF_JIT are enabled, Fedora, RHEL, Arch,
    # Ubuntu and Gentoo dist-kernel also enable BPF_JIT_ALWAYS_ON to remove the
    # interpreter and its speculative-execution gadgets.
    if [[ "${_EXPLICIT_SYMBOL_VALUES[BPF_JIT]:-}" == n ]]; then
        return 0
    fi
    if kconfig_depends_met BPF_JIT; then
        enable_if_present BPF_JIT
    fi
    if [[ "${_EXPLICIT_SYMBOL_VALUES[BPF_JIT_ALWAYS_ON]:-}" != n ]] \
        && kconfig_depends_met BPF_JIT_ALWAYS_ON; then
        enable_if_present BPF_JIT_ALWAYS_ON
    fi
}

configure_network_scaling() {
    # net/Kconfig (all four live inside `if NET` and default y upstream and on
    # Fedora, RHEL, Ubuntu, Debian, Arch and Gentoo dist-kernel):
    # - PCPU_DEV_REFCNT avoids global atomic refcount contention on SMP.
    # - RPS and RFS_ACCEL steer receive processing across CPUs (opt-in via sysfs).
    # - BQL prevents TX ring bufferbloat without reducing throughput.
    if have_symbol NET && ! is_symbol_enabled_now NET; then
        return 0
    fi
    if [[ "${_EXPLICIT_SYMBOL_VALUES[PCPU_DEV_REFCNT]:-}" != n ]] \
        && kconfig_depends_met PCPU_DEV_REFCNT; then
        enable_if_present PCPU_DEV_REFCNT
    fi
    if [[ "${_EXPLICIT_SYMBOL_VALUES[BQL]:-}" != n ]] \
        && kconfig_depends_met BQL; then
        enable_if_present BQL
    fi
    if [[ "${_EXPLICIT_SYMBOL_VALUES[RPS]:-}" != n ]] \
        && kconfig_depends_met RPS; then
        enable_if_present RPS
    fi
    if [[ "${_EXPLICIT_SYMBOL_VALUES[RPS]:-}" != n ]] \
        && [[ "${_EXPLICIT_SYMBOL_VALUES[RFS_ACCEL]:-}" != n ]] \
        && kconfig_depends_met RFS_ACCEL; then
        enable_if_present RFS_ACCEL
    fi
}

configure_x86_x2apic() {
    # arch/x86/Kconfig: x2APIC replaces uncached MMIO local-APIC accesses (and
    # VM-exiting MMIO traps in guests) with faster MSR accesses, falling back to
    # xAPIC on hardware without x2APIC. Linux 6.12 had no default y, so configs
    # migrated from older trees keep it off even when IRQ_REMAP or
    # HYPERVISOR_GUEST is enabled. IRQ_REMAP lives inside `if IOMMU_SUPPORT`, so
    # --iommu-support=off drops it during final olddefconfig.
    [[ "${_EXPLICIT_SYMBOL_VALUES[X86_X2APIC]:-}" != n ]] || return 0
    kconfig_depends_met X86_X2APIC || return 0
    if ! is_symbol_enabled_now HYPERVISOR_GUEST; then
        if have_symbol IOMMU_SUPPORT && ! is_symbol_enabled_now IOMMU_SUPPORT; then
            return 0
        fi
        kconfig_depends_met IRQ_REMAP || return 0
    fi
    enable_if_present X86_X2APIC
}

configure_optimization_profile() {
    local profile="$1"

    if [[ "$profile" == "none" ]]; then
        return
    fi

    echo
    echo "==> Applying optimization profile: $profile"

    local wants_observability=true
    if is_enabled "$PRUNE_OBSERVABILITY" || is_enabled "$PRUNE_DEBUG_TRACE"; then
        wants_observability=false
    fi

    # With --zswap=off the profiles must not turn zswap on even for a moment:
    # an intermediate olddefconfig would apply its default compressor's select,
    # and that crypto would stay built in after zswap is off again.
    local -a zswap_parent=(ZSWAP) zswap_syms=(ZSWAP ZSWAP_DEFAULT_ON)
    if [[ "$ZSWAP" == off ]]; then
        zswap_parent=()
        zswap_syms=()
    fi

    # CGROUPS is the parent of the CPU/IO controllers requested by the profiles;
    # configs built without cgroups otherwise lose those requests in olddefconfig.
    enable_if_present \
        CC_OPTIMIZE_FOR_PERFORMANCE \
        CGROUPS \
        CPU_IDLE \
        CPU_IDLE_GOV_TEO \
        CPU_ISOLATION \
        JUMP_LABEL \
        RSEQ \
        SCHED_CLUSTER \
        SCHED_MC \
        SCHED_MC_PRIO \
        SCHED_SMT

    # SLUB_TINY trades throughput for footprint; never wanted on a tuned kernel
    disable_if_present \
        CC_OPTIMIZE_FOR_SIZE \
        SLUB_TINY

    # BASE_SMALL shrinks core kernel data structures at a performance cost
    # (init/Kconfig; prompt requires EXPERT).
    if is_symbol_enabled_now EXPERT && is_symbol_enabled_now BASE_SMALL \
        && [[ "${_EXPLICIT_SYMBOL_VALUES[BASE_SMALL]:-}" != y ]]; then
        disable_if_present BASE_SMALL
    fi

    # Project C (BMQ/PDS, gentoo-sources USE=experimental) replaces EEVDF and
    # rules out PSI, SCHED_CACHE, SCHED_CORE, NUMA_BALANCING, UCLAMP_TASK,
    # PREEMPT_RT and sched_ext; it defaults to y when the Gentoo defaults patch
    # is not applied. Disable it before scheduler selection across all profiles.
    ((_SYMBOL_CACHE_LOADED)) || _load_symbol_cache
    if [[ "${_SYMBOL_VALUE_CACHE[SCHED_ALT]:-n}" == "y" ]] && ! is_protected_config_symbol SCHED_ALT; then
        disable_if_present SCHED_ALT
        refresh_config_visibility
    fi

    configure_orc_unwinder
    configure_fast_checksums
    configure_bpf_jit
    configure_network_scaling
    configure_profile_scheduler "$profile"
    case "$profile" in
        server)
            echo "    (prioritizes throughput and low background overhead)"

            # NO_PAGE_MAPCOUNT (6.15+) is still EXPERIMENTAL in 7.2; none of
            # the distribution kernels compared enable it.
            # RT_GROUP_SCHED (default n) makes SCHED_FIFO/RR tasks outside the
            # root cgroup fail until each group gets an RT budget, which breaks
            # systemd services and containers that ask for real-time priority.
            disable_if_present \
                CPU_FREQ_DEFAULT_GOV_CONSERVATIVE \
                CPU_FREQ_DEFAULT_GOV_ONDEMAND \
                CPU_FREQ_DEFAULT_GOV_POWERSAVE \
                CPU_FREQ_DEFAULT_GOV_SCHEDUTIL \
                CPU_FREQ_DEFAULT_GOV_USERSPACE \
                NO_PAGE_MAPCOUNT \
                RT_GROUP_SCHED \
                SCHED_AUTOGROUP \
                WQ_POWER_EFFICIENT_DEFAULT

            local -a server_parents=(
                BLK_CGROUP
                CGROUP_SCHED
                SWAP
                TRANSPARENT_HUGEPAGE
                "${zswap_parent[@]}"
            )
            local -a server_available=(
                MQ_IOSCHED_DEADLINE
                MQ_IOSCHED_KYBER
            )
            local tcp_cong_was_basic=0
            if ! have_symbol NET || is_symbol_enabled_now NET; then
                if have_symbol TCP_CONG_ADVANCED && ! is_symbol_enabled_now TCP_CONG_ADVANCED; then
                    tcp_cong_was_basic=1
                fi
                server_parents+=(NET_SCHED TCP_CONG_ADVANCED)
                server_available+=(
                    NET_SCH_FQ
                    NET_SCH_FQ_CODEL
                    TCP_CONG_ADVANCED
                    TCP_CONG_BBR
                )
            fi
            enable_parents_if_present "${server_parents[@]}"

            # I/O schedulers and network algorithms are only made available
            # (existing =m stays =m); DEFAULT_* choices are left untouched.
            enable_if_present \
                BLK_CGROUP \
                BLK_CGROUP_IOCOST \
                BLK_DEV_THROTTLING \
                BLK_WBT \
                BLK_WBT_MQ \
                CFS_BANDWIDTH \
                CGROUP_SCHED \
                CPU_FREQ_DEFAULT_GOV_PERFORMANCE \
                CPU_FREQ_GOV_PERFORMANCE \
                FAIR_GROUP_SCHED \
                KSM \
                MEMCG \
                TRANSPARENT_HUGEPAGE \
                "${zswap_syms[@]}"

            # Offloading every CPU's RCU callbacks adds one kthread per CPU and
            # raises call_rcu() cost (kernel/rcu/Kconfig: "Say N if you are
            # unsure"). Fedora and RHEL build RCU_NOCB_CPU but leave
            # DEFAULT_ALL off, so rcu_nocbs= and nohz_full= still work.
            # RCU_NOCB_CPU itself is not requested here: it needs RCU_EXPERT or
            # NO_HZ_FULL, and NO_HZ_FULL selects it. Requesting it off would
            # clash with a later --tick-mode=full.
            disable_if_present RCU_NOCB_CPU_DEFAULT_ALL

            enable_if_unset "${server_available[@]}"
            # Without TCP_CONG_ADVANCED the kernel builds CUBIC and Reno only.
            # Turning it on to offer BBR also brings BIC, Westwood+ and H-TCP,
            # whose Kconfig default is m; nothing asked for them.
            if ((tcp_cong_was_basic)); then
                disable_if_present TCP_CONG_BIC TCP_CONG_WESTWOOD TCP_CONG_HTCP
            fi

            # 6.12-6.18 LTS (removed when slab sheaves replaced per-CPU partial
            # slabs): keep per-CPU partial caches enabled for SMP throughput.
            if [[ "${_EXPLICIT_SYMBOL_VALUES[SLUB_CPU_PARTIAL]:-}" != n ]] \
                && kconfig_depends_met SLUB_CPU_PARTIAL; then
                enable_if_present SLUB_CPU_PARTIAL
            fi

            if have_symbol TRANSPARENT_HUGEPAGE_MADVISE; then
                select_if_present TRANSPARENT_HUGEPAGE_MADVISE \
                    TRANSPARENT_HUGEPAGE_ALWAYS TRANSPARENT_HUGEPAGE_NEVER
            fi

            configure_throughput_memory_defaults server

            # linux-firmware installs .zst/.xz files with USE=compress-zstd or
            # compress-xz; without the decoders the load fails (ice then runs the
            # E810 in safe mode). An explicit --firmware-compression=off still wins.
            ((_SYMBOL_CACHE_LOADED)) || _load_symbol_cache
            if [[ "${_SYMBOL_VALUE_CACHE[FW_LOADER]:-n}" != n ]]; then
                enable_if_present FW_LOADER_COMPRESS FW_LOADER_COMPRESS_XZ FW_LOADER_COMPRESS_ZSTD
            fi

            # Without MEMORY_FAILURE an uncorrectable error in a user page (a VM's
            # RAM) panics the host instead of killing its owner.
            # configure_server_memory_error_handlers adds the handlers built on it.
            if [[ "${_SYMBOL_VALUE_CACHE[ARCH_SUPPORTS_MEMORY_FAILURE]:-n}" == y ]]; then
                enable_if_present MEMORY_FAILURE
            fi

            # Soft-lockup and hung-task reports ("task blocked for more than 120
            # seconds", with the lock holder) are the main evidence of a storage,
            # NFS or Ceph hang, for one hrtimer per CPU and one kernel thread.
            # Kconfig gates them behind DEBUG_KERNEL. When the profile turns that
            # on, it keeps off what DEBUG_KERNEL would add by default (DEBUG_MISC,
            # X86_DEBUG_FPU, RCU_TRACE) and keeps DEBUG_INFO_NONE, the member of
            # the debug-info choice it exposes. A baseline that already had
            # DEBUG_KERNEL keeps its choices.
            # The hard-lockup detector is left alone; it takes a PMU counter per CPU.
            if have_symbol SOFTLOCKUP_DETECTOR; then
                local -a lockup_syms=(DEBUG_KERNEL LOCKUP_DETECTOR SOFTLOCKUP_DETECTOR DETECT_HUNG_TASK DETECT_HUNG_TASK_BLOCKER)
                local debug_kernel_was="${_SYMBOL_VALUE_CACHE[DEBUG_KERNEL]:-n}"
                [[ "$debug_kernel_was" == y ]] || lockup_syms+=(DEBUG_INFO_NONE)
                # The refresh brings back pruned children of the detectors at their
                # default (SOFTLOCKUP_DETECTOR_INTR_STORM); apply those disables again.
                enable_parents_if_present "${lockup_syms[@]}"
                reassert_disable_requests "${lockup_syms[@]}"
                if [[ "$debug_kernel_was" != y ]]; then
                    disable_if_present DEBUG_MISC X86_DEBUG_FPU RCU_TRACE
                fi
            fi

            # observability: only enable monitoring symbols when not pruning
            if is_enabled "$wants_observability"; then
                enable_if_present \
                    CPU_FREQ_STAT \
                    IRQ_TIME_ACCOUNTING \
                    PSI
                disable_if_present PSI_DEFAULT_DISABLED
            fi

            # NUMA-aware balancing: only if the host actually has NUMA
            configure_profile_numa_balancing

            if [[ "$TIMER_HZ_EFFECTIVE" == "auto" ]]; then
                configure_hz_profile server
            fi

            ;;
        desktop)
            echo "    (prioritizes interactivity and responsive scheduling)"

            disable_if_present \
                CPU_FREQ_DEFAULT_GOV_CONSERVATIVE \
                CPU_FREQ_DEFAULT_GOV_ONDEMAND \
                CPU_FREQ_DEFAULT_GOV_PERFORMANCE \
                CPU_FREQ_DEFAULT_GOV_POWERSAVE \
                CPU_FREQ_DEFAULT_GOV_USERSPACE \
                PREEMPT_RT

            enable_parents_if_present \
                BLK_CGROUP \
                CGROUP_SCHED \
                SWAP \
                TRANSPARENT_HUGEPAGE \
                "${zswap_parent[@]}"

            enable_if_unset \
                BFQ_GROUP_IOSCHED \
                IOSCHED_BFQ \
                MQ_IOSCHED_DEADLINE

            enable_if_present \
                BLK_WBT \
                BLK_WBT_MQ \
                CGROUP_SCHED \
                CPU_FREQ_DEFAULT_GOV_SCHEDUTIL \
                CPU_FREQ_GOV_SCHEDUTIL \
                ENERGY_MODEL \
                FAIR_GROUP_SCHED \
                HIGH_RES_TIMERS \
                KSM \
                MEMCG \
                SCHED_AUTOGROUP \
                TRANSPARENT_HUGEPAGE \
                UCLAMP_TASK \
                WQ_POWER_EFFICIENT_DEFAULT \
                "${zswap_syms[@]}"

            if have_symbol TRANSPARENT_HUGEPAGE_MADVISE; then
                select_if_present TRANSPARENT_HUGEPAGE_MADVISE \
                    TRANSPARENT_HUGEPAGE_ALWAYS TRANSPARENT_HUGEPAGE_NEVER
            fi

            configure_throughput_memory_defaults desktop

            # 6.12-6.18 LTS (removed when slab sheaves replaced per-CPU partial
            # slabs): keep per-CPU partial caches enabled for SMP throughput.
            if [[ "${_EXPLICIT_SYMBOL_VALUES[SLUB_CPU_PARTIAL]:-}" != n ]] \
                && kconfig_depends_met SLUB_CPU_PARTIAL; then
                enable_if_present SLUB_CPU_PARTIAL
            fi

            if is_enabled "$wants_observability"; then
                enable_if_present PSI
                disable_if_present PSI_DEFAULT_DISABLED
            fi

            configure_profile_numa_balancing

            if [[ "$TIMER_HZ_EFFECTIVE" == "auto" ]]; then
                configure_hz_profile desktop
            fi

            ;;
        realtime)
            echo "    (prioritizes low latency and deterministic wakeups)"

            # The compression preset's child requests cannot survive ZSWAP=n.
            forget_control_requests ZSWAP
            disable_if_present \
                CPU_FREQ_DEFAULT_GOV_CONSERVATIVE \
                CPU_FREQ_DEFAULT_GOV_ONDEMAND \
                CPU_FREQ_DEFAULT_GOV_POWERSAVE \
                CPU_FREQ_DEFAULT_GOV_SCHEDUTIL \
                CPU_FREQ_DEFAULT_GOV_USERSPACE \
                KSM \
                PSI \
                PSI_DEFAULT_DISABLED \
                SCHED_AUTOGROUP \
                WQ_POWER_EFFICIENT_DEFAULT \
                ZSWAP

            enable_if_present \
                BLK_WBT \
                BLK_WBT_MQ \
                CGROUP_SCHED \
                CPU_FREQ_DEFAULT_GOV_PERFORMANCE \
                CPU_FREQ_GOV_PERFORMANCE \
                FAIR_GROUP_SCHED \
                HIGH_RES_TIMERS

            # 6.12-6.18 LTS mm/Kconfig explicitly recommends disabling per-CPU
            # partial caches on realtime systems to avoid overflow lock spikes.
            if [[ "${_EXPLICIT_SYMBOL_VALUES[SLUB_CPU_PARTIAL]:-}" != y ]]; then
                disable_if_present SLUB_CPU_PARTIAL
            fi

            if [[ "$NUMA_BALANCING_MODE_EFFECTIVE" == "auto" ]]; then
                disable_numa_balancing_support
            fi

            if [[ "$TIMER_HZ_EFFECTIVE" == "auto" ]]; then
                configure_hz_profile realtime
            fi

            ;;
    esac
}

configure_host_type_profile() {
    local host_type="$1"
    local sym desc
    local -A enable_set=()
    local -a type_syms=()
    local -a disable_syms=()

    local -a common_guest_syms=(
        HYPERVISOR_GUEST
        PARAVIRT
        PARAVIRT_XXL
        PARAVIRT_SPINLOCKS
        PARAVIRT_TIME_ACCOUNTING
    )
    # Promptless symbols (PARAVIRT_XXL, PARAVIRT_CLOCK, VIRTIO, VIRTIO_PCI_LIB,
    # VIRTIO_PCI_LIB_LEGACY, HYPERV_TIMER) stay in the lists for baremetal/cross
    # pruning, while drop_hidden_toggle_requests keeps guest profiles from
    # pinning them directly. VIRTIO_FS follows FUSE_FS (y/m/n) separately below.
    local -a qemu_syms=(
        KVM_GUEST
        PARAVIRT_CLOCK
        VIRTIO_MENU
        VIRTIO
        VIRTIO_PCI
        VIRTIO_PCI_LIB
        VIRTIO_PCI_LIB_LEGACY
        VIRTIO_MMIO
        VIRTIO_MMIO_CMDLINE_DEVICES
        VIRTIO_BLK
        VIRTIO_NET
        VIRTIO_CONSOLE
        VIRTIO_BALLOON
        SCSI_VIRTIO
        HW_RANDOM_VIRTIO
        VSOCKETS
        VSOCKETS_LOOPBACK
        VIRTIO_VSOCKETS
        PVPANIC
        PVPANIC_MMIO
        PVPANIC_PCI
        FW_CFG_SYSFS
        FW_CFG_SYSFS_CMDLINE
    )
    local -a qemu_optional_syms=(
        CPU_IDLE_GOV_HALTPOLL
        HALTPOLL_CPUIDLE
        VIRTIO_FS
    )
    local -a vmware_syms=(
        VMWARE_VMCI
        VMWARE_BALLOON
        VMWARE_PVSCSI
        VMXNET3
        VSOCKETS
        VSOCKETS_LOOPBACK
        VMWARE_VMCI_VSOCKETS
    )
    local -a hyperv_syms=(
        HYPERV
        HYPERV_TIMER
        HYPERV_BALLOON
        HYPERV_VMBUS
        HYPERV_NET
        HYPERV_STORAGE
        PCI_HYPERV
        PCI_HYPERV_INTERFACE
        HYPERV_IOMMU # removed in 7.1+; the IRQ remapping code is built with HYPERV
        VSOCKETS
        VSOCKETS_LOOPBACK
        HYPERV_VSOCKETS
        HYPERV_KEYBOARD
        HID_HYPERV_MOUSE
    )
    local -a hyperv_optional_syms=(
        HYPERV_UTILS
    )
    # Synthetic video: DRM_HYPERV replaces FB_HYPERV, which Kconfig marks as
    # deprecated (so PRUNE_LEGACY disables it) but is the only console driver
    # when the baseline has no DRM. FB_HYPERV removed in 7.0: DRM_HYPERV only.
    local -a hyperv_video_syms=(
        DRM_HYPERV
        FB_HYPERV
    )
    local -a virtualbox_syms=(
        VBOXGUEST
        VBOXSF_FS
    )

    local -a all_guest_syms=(
        "${common_guest_syms[@]}"
        "${qemu_syms[@]}"
        "${qemu_optional_syms[@]}"
        "${vmware_syms[@]}"
        "${hyperv_syms[@]}"
        "${hyperv_optional_syms[@]}"
        "${hyperv_video_syms[@]}"
        "${virtualbox_syms[@]}"
    )

    echo
    echo "==> Applying host type profile: $host_type"

    case "$host_type" in
        baremetal)
            echo "    (disabling guest virtualization drivers for bare metal)"
            disable_if_present "${all_guest_syms[@]}"
            ;;
        qemu | vmware | hyperv | virtualbox)
            # Subsystem menus required by each guest stack stay out of
            # all_guest_syms so baremetal never disables shared parents.
            local -a parent_syms=()
            case "$host_type" in
                qemu)
                    parent_syms=(SCSI SCSI_LOWLEVEL)
                    type_syms=("${qemu_syms[@]}")
                    desc="enabling KVM/QEMU guest drivers and disabling other guest stacks"
                    ;;
                vmware)
                    parent_syms=(SCSI SCSI_LOWLEVEL)
                    type_syms=("${vmware_syms[@]}")
                    desc="enabling VMware guest drivers and disabling other guest stacks"
                    ;;
                hyperv)
                    parent_syms=(SCSI SCSI_LOWLEVEL SERIO)
                    type_syms=("${hyperv_syms[@]}")
                    desc="enabling Hyper-V guest drivers and disabling other guest stacks"
                    ;;
                virtualbox)
                    parent_syms=(VIRT_DRIVERS)
                    type_syms=("${virtualbox_syms[@]}")
                    desc="enabling VirtualBox guest drivers and disabling other guest stacks"
                    ;;
            esac

            echo "    ($desc)"

            for sym in "${common_guest_syms[@]}" "${type_syms[@]}"; do
                enable_set["$sym"]=1
            done
            if [[ "$host_type" == "qemu" ]]; then
                for sym in "${qemu_optional_syms[@]}"; do
                    enable_set["$sym"]=1
                done
            elif [[ "$host_type" == "hyperv" ]]; then
                for sym in "${hyperv_optional_syms[@]}"; do
                    enable_set["$sym"]=1
                done
            fi

            for sym in "${all_guest_syms[@]}"; do
                if ! [[ -v enable_set[$sym] ]]; then
                    disable_syms+=("$sym")
                fi
            done

            local -a enable_syms=("${parent_syms[@]}" "${common_guest_syms[@]}" "${type_syms[@]}")
            drop_hidden_toggle_requests enable_syms
            drop_hidden_toggle_requests type_syms

            enable_parents_if_present "${enable_syms[@]}"
            enable_if_present "${type_syms[@]}"
            if ((${#disable_syms[@]} > 0)); then
                disable_if_present "${disable_syms[@]}"
            fi

            if [[ "$host_type" == "qemu" ]]; then
                ((_SYMBOL_CACHE_LOADED)) || _load_symbol_cache
                if have_symbol VIRTIO_FS; then
                    if ! have_symbol FUSE_FS || [[ "${_SYMBOL_VALUE_CACHE[FUSE_FS]:-n}" == "y" ]]; then
                        enable_if_present VIRTIO_FS
                    elif [[ "${_SYMBOL_VALUE_CACHE[FUSE_FS]:-n}" == "m" ]]; then
                        module_config_symbol VIRTIO_FS
                    fi
                fi
                # drivers/cpuidle/Kconfig (inside `if CPU_IDLE`): guest-side halt
                # polling avoids VM-exits and remote vCPU wakeup IPIs during short
                # idle periods (Documentation/virt/guest-halt-polling.rst). It
                # selects CPU_IDLE_GOV_HALTPOLL automatically.
                if have_symbol HALTPOLL_CPUIDLE \
                    && [[ "${_EXPLICIT_SYMBOL_VALUES[HALTPOLL_CPUIDLE]:-}" != n ]] \
                    && is_x86_config \
                    && (! have_symbol CPU_IDLE || is_symbol_enabled_now CPU_IDLE) \
                    && kconfig_depends_met HALTPOLL_CPUIDLE; then
                    enable_if_present HALTPOLL_CPUIDLE
                fi
            fi

            if [[ "$host_type" == "hyperv" ]]; then
                ((_SYMBOL_CACHE_LOADED)) || _load_symbol_cache
                if have_symbol HYPERV_UTILS; then
                    if ! have_symbol CONNECTOR || [[ "${_SYMBOL_VALUE_CACHE[CONNECTOR]:-n}" == "y" ]]; then
                        enable_if_present HYPERV_UTILS
                    elif [[ "${_SYMBOL_VALUE_CACHE[CONNECTOR]:-n}" == "m" ]]; then
                        module_config_symbol HYPERV_UTILS
                    fi
                fi
                if [[ "${_SYMBOL_VALUE_CACHE[DRM]:-n}" == "y" ]] && have_symbol DRM_HYPERV; then
                    enable_if_present DRM_HYPERV
                elif [[ "${_SYMBOL_VALUE_CACHE[DRM]:-n}" == "m" ]] && have_symbol DRM_HYPERV; then
                    module_config_symbol DRM_HYPERV
                else
                    echo "    (DRM_HYPERV is unavailable; keeping FB_HYPERV for the console)"
                    enable_if_present FB_HYPERV
                fi
            fi
            ;;
    esac
}

configure_video_support_profile() {
    local mode="$1"
    local -a enable_syms=()
    local -a disable_syms=()

    echo
    echo "==> Applying video support profile: $mode"

    case "$mode" in
        amd)
            echo "    (keeping AMD display drivers and pruning Intel/NVIDIA stacks)"
            # DRM_RADEON and FB_RADEON (pre-2015 cards) stay as the baseline has them
            enable_syms=(
                DRM_AMDGPU
            )
            disable_syms=(
                DRM_I915
                DRM_XE
                INTEL_GTT
                DRM_NOUVEAU
                FB_NVIDIA
            )
            ;;
        intel)
            echo "    (keeping Intel display drivers and pruning AMD/NVIDIA stacks)"
            enable_syms=(
                DRM_I915
                DRM_XE
                INTEL_GTT
            )
            disable_syms=(
                DRM_AMDGPU
                DRM_RADEON
                FB_RADEON
                DRM_NOUVEAU
                FB_NVIDIA
            )
            ;;
        nouveau)
            echo "    (keeping Nouveau support and pruning AMD/Intel stacks)"
            enable_syms=(
                DRM_NOUVEAU
                FB_NVIDIA
            )
            disable_syms=(
                DRM_AMDGPU
                DRM_RADEON
                FB_RADEON
                DRM_I915
                DRM_XE
                INTEL_GTT
            )
            ;;
        nvidia)
            echo "    (for proprietary NVIDIA modules; pruning in-kernel AMD/Intel/Nouveau drivers)"
            disable_syms=(
                DRM_AMDGPU
                DRM_RADEON
                FB_RADEON
                DRM_I915
                DRM_XE
                INTEL_GTT
                DRM_NOUVEAU
                FB_NVIDIA
            )
            ;;
        ast)
            echo "    (keeping Aspeed BMC display driver and pruning AMD/Intel/NVIDIA/Matrox stacks)"
            enable_syms=(
                DRM_AST
            )
            disable_syms=(
                DRM_AMDGPU
                DRM_RADEON
                FB_RADEON
                DRM_I915
                DRM_XE
                INTEL_GTT
                DRM_NOUVEAU
                FB_NVIDIA
                DRM_MGAG200
            )
            ;;
        mgag200)
            echo "    (keeping Matrox G200 BMC display driver and pruning AMD/Intel/NVIDIA/Aspeed stacks)"
            enable_syms=(
                DRM_MGAG200
            )
            disable_syms=(
                DRM_AMDGPU
                DRM_RADEON
                FB_RADEON
                DRM_I915
                DRM_XE
                INTEL_GTT
                DRM_NOUVEAU
                FB_NVIDIA
                DRM_AST
            )
            ;;
    esac

    if ((${#enable_syms[@]} > 0)); then
        enable_parents_if_present DRM
        enable_if_present "${enable_syms[@]}"
    fi

    if ((${#disable_syms[@]} > 0)); then
        disable_if_present "${disable_syms[@]}"
    fi
}

configure_xfs_feature_support() {
    local probe_result
    local need_v4=0
    local need_ascii_ci=0
    local -a probe_results=()

    if ! have_symbol XFS_SUPPORT_V4 && ! have_symbol XFS_SUPPORT_ASCII_CI; then
        return
    fi

    echo
    echo "==> Checking mounted XFS filesystems for deprecated format features"

    mapfile -t probe_results < <(probe_xfs_deprecated_features)
    if ((${#probe_results[@]} == 0)); then
        echo "    (no XFS probe result; leaving XFS deprecated feature support unchanged)"
        return
    fi

    for probe_result in "${probe_results[@]}"; do
        case "$probe_result" in
            unavailable)
                echo "    (xfs_info not available; leaving XFS deprecated feature support unchanged)"
                return
                ;;
            unknown)
                echo "    (could not inspect one or more mounted XFS filesystems; leaving settings unchanged)"
                return
                ;;
            none)
                echo "    (no mounted XFS filesystems detected)"
                ;;
            clean)
                echo "    (all mounted XFS filesystems use modern format; disabling deprecated feature support)"
                ;;
            v4)
                need_v4=1
                ;;
            ascii_ci)
                need_ascii_ci=1
                ;;
        esac
    done

    if [[ "$need_v4" == "1" ]]; then
        enable_if_present XFS_SUPPORT_V4
    else
        disable_if_present XFS_SUPPORT_V4
    fi

    if [[ "$need_ascii_ci" == "1" ]]; then
        enable_if_present XFS_SUPPORT_ASCII_CI
    else
        disable_if_present XFS_SUPPORT_ASCII_CI
    fi
}

configure_uefi_support_profile() {
    local mode="$1"
    local -a enable_syms=()
    local -a disable_syms=()

    echo
    echo "==> Applying UEFI support profile: $mode"

    case "$mode" in
        on)
            echo "    (keeping common EFI runtime, boot stub, and EFI partition support)"
            enable_syms=(
                EFI
                EFI_STUB
                EFI_PARTITION
                EFIVAR_FS
                EFI_VARS_PSTORE
            )
            ;;
        off)
            echo "    (pruning common EFI runtime and boot stub support; keeping GPT/EFI_PARTITION)"
            disable_syms=(
                EFI
                EFI_STUB
                EFI_HANDOVER_PROTOCOL
                EFI_MIXED
                EFI_ESRT
                EFI_VARS_PSTORE
                EFI_VARS_PSTORE_DEFAULT_DISABLE
                EFI_SOFT_RESERVE
                EFI_DXE_MEM_ATTRIBUTES
                EFI_BOOTLOADER_CONTROL
                EFI_CAPSULE_LOADER
                EFI_TEST
                EFI_DISABLE_PCI_DMA
                EFI_EARLYCON
                EFI_CUSTOM_SSDT_OVERLAYS
                EFI_DISABLE_RUNTIME
                EFI_EMBEDDED_FIRMWARE
                EFIVAR_FS
            )
            ;;
    esac

    if ((${#enable_syms[@]} > 0)); then
        enable_if_present "${enable_syms[@]}"
    fi

    if ((${#disable_syms[@]} > 0)); then
        disable_if_present "${disable_syms[@]}"
    fi
}

configure_initrd_support_profile() {
    local mode="$1"

    echo
    echo "==> Applying initrd support profile: $mode"

    case "$mode" in
        on)
            echo "    (keeping initramfs/initrd boot support)"
            enable_if_present BLK_DEV_INITRD
            ;;
        off)
            echo "    (pruning initramfs/initrd boot support)"
            disable_if_present BLK_DEV_INITRD
            ;;
    esac
}

configure_tpm_support_profile() {
    local mode="$1"
    local is_auto="$2"
    shift 2
    local version sym
    local logged_version=0
    local -a enable_syms=()
    local -a disable_syms=()
    local -a detected_transports=()

    echo
    echo "==> Applying TPM support profile: $mode"

    for version in "$@"; do
        case "$version" in
            2.0)
                echo "    (host TPM version detected: 2.0)"
                logged_version=1
                ;;
            1.2)
                echo "    (host TPM version detected: 1.2)"
                logged_version=1
                ;;
            unknown)
                echo "    (host TPM present but version could not be determined)"
                logged_version=1
                ;;
        esac
    done

    if [[ "$logged_version" == "0" && "$mode" == "off" ]]; then
        echo "    (no host TPM detected)"
    fi

    case "$mode" in
        on)
            # TCG_TPM2_HMAC stays as the baseline has it: upstream defaults to n
            # and it adds HMAC and encryption to every kernel-to-TPM transaction.
            if [[ "$is_auto" == "1" ]]; then
                mapfile -t detected_transports < <(detect_host_tpm_transports)
                enable_syms=(
                    TCG_TPM
                    HW_RANDOM_TPM
                )
                if ((${#detected_transports[@]} > 0)); then
                    echo "    (keeping detected TPM transport: ${detected_transports[*]})"
                    for sym in "${detected_transports[@]}"; do
                        append_unique_item "$sym" enable_syms
                    done
                else
                    echo "    (TPM transport could not be identified; keeping generic TIS/CRB support)"
                    for version in "$@"; do
                        case "$version" in
                            2.0 | unknown)
                                append_unique_item "TCG_TIS_CORE" enable_syms
                                append_unique_item "TCG_TIS" enable_syms
                                append_unique_item "TCG_CRB" enable_syms
                                ;;
                            1.2)
                                append_unique_item "TCG_TIS_CORE" enable_syms
                                append_unique_item "TCG_TIS" enable_syms
                                ;;
                        esac
                    done
                fi
            else
                echo "    (keeping generic TPM support)"
                enable_syms=(
                    TCG_TPM
                    HW_RANDOM_TPM
                    TCG_TIS_CORE
                    TCG_TIS
                    TCG_CRB
                    TCG_VTPM_PROXY
                )
                for version in "$@"; do
                    case "$version" in
                        2.0)
                            append_unique_item "TCG_CRB" enable_syms
                            append_unique_item "TCG_TIS" enable_syms
                            ;;
                        1.2)
                            append_unique_item "TCG_TIS" enable_syms
                            ;;
                    esac
                done
            fi
            ;;
        off)
            echo "    (pruning TPM support)"
            disable_syms=(
                HW_RANDOM_TPM
                TCG_TPM2_HMAC
                TCG_TIS
                TCG_TIS_CORE
                TCG_TIS_SPI
                TCG_TIS_SPI_CR50
                TCG_TIS_I2C
                TCG_TIS_I2C_CR50
                TCG_TIS_I2C_ATMEL
                TCG_TIS_I2C_INFINEON
                TCG_TIS_I2C_NUVOTON
                TCG_NSC
                TCG_ATMEL
                TCG_INFINEON
                TCG_CRB
                TCG_VTPM_PROXY
                TCG_TIS_ST33ZP24
                TCG_TIS_ST33ZP24_I2C
                TCG_IBMVTPM
                TCG_XEN
                TCG_TPM
            )
            ;;
    esac

    if ((${#enable_syms[@]} > 0)); then
        enable_if_present "${enable_syms[@]}"
    fi

    if ((${#disable_syms[@]} > 0)); then
        disable_if_present "${disable_syms[@]}"
    fi
}

configure_dma_engine_support_profile() {
    local mode="$1"

    echo
    echo "==> Applying DMA Engine support profile: $mode"

    case "$mode" in
        on)
            echo "    (keeping CONFIG_DMADEVICES enabled)"
            enable_if_present DMADEVICES
            ;;
        off)
            echo "    (pruning CONFIG_DMADEVICES)"
            disable_if_present DMADEVICES
            ;;
    esac
}

configure_iommu_support_profile() {
    local mode="$1"
    local cpu_vendor="$2"
    local -a enable_syms=()
    local -a disable_syms=()

    echo
    echo "==> Applying IOMMU support profile: $mode"

    case "$mode" in
        on | auto)
            case "$cpu_vendor" in
                intel)
                    echo "    (keeping generic IOMMU support and selecting Intel IOMMU)"
                    enable_syms=(
                        IOMMU_SUPPORT
                        IOMMUFD
                        IOMMU_DMA
                        INTEL_IOMMU
                    )
                    disable_syms=(
                        AMD_IOMMU
                    )
                    ;;
                amd)
                    echo "    (keeping generic IOMMU support and selecting AMD IOMMU)"
                    enable_syms=(
                        IOMMU_SUPPORT
                        IOMMUFD
                        IOMMU_DMA
                        AMD_IOMMU
                    )
                    disable_syms=(
                        INTEL_IOMMU
                    )
                    ;;
                *)
                    echo "    (CPU vendor could not be determined; keeping only generic IOMMU support)"
                    enable_syms=(
                        IOMMU_SUPPORT
                        IOMMUFD
                        IOMMU_DMA
                    )
                    disable_syms=(
                        AMD_IOMMU
                        INTEL_IOMMU
                    )
                    ;;
            esac
            ;;
        off)
            echo "    (pruning generic and vendor-specific IOMMU support)"
            disable_syms=(
                AMD_IOMMU
                INTEL_IOMMU
                IOMMUFD
                IOMMUFD_DRIVER
                IOMMU_DMA
                IOMMU_SVA
                IOMMU_IOPF
                IOMMU_SUPPORT
            )
            ;;
    esac

    if ((${#enable_syms[@]} > 0)); then
        enable_if_present "${enable_syms[@]}"
    fi

    if ((${#disable_syms[@]} > 0)); then
        disable_if_present "${disable_syms[@]}"
    fi
}

configure_numa_support_profile() {
    local mode="$1"

    echo
    echo "==> Applying NUMA support profile: $mode"

    case "$mode" in
        on)
            echo "    (keeping CONFIG_NUMA enabled)"
            enable_if_present NUMA
            ;;
        off)
            echo "    (pruning CONFIG_NUMA)"
            disable_if_present NUMA
            ;;
    esac
}

get_config_numeric_value() {
    ((_SYMBOL_CACHE_LOADED)) || _load_symbol_cache
    if [[ -v _SYMBOL_VALUE_CACHE[$1] ]]; then
        printf '%s\n' "${_SYMBOL_VALUE_CACHE[$1]}"
    fi
}

clamp_nr_cpus_to_config_range() {
    local requested="$1"
    local adjusted="$requested"
    local range_begin range_end

    range_begin="$(get_config_numeric_value NR_CPUS_RANGE_BEGIN)"
    range_end="$(get_config_numeric_value NR_CPUS_RANGE_END)"

    if [[ "$range_begin" =~ ^[1-9][0-9]*$ ]] && ((adjusted < range_begin)); then
        adjusted="$range_begin"
    fi

    if [[ "$range_end" =~ ^[1-9][0-9]*$ ]] && ((adjusted > range_end)); then
        adjusted="$range_end"
    fi

    printf '%s\n' "$adjusted"
}

configure_nr_cpus_profile() {
    local requested="$1"
    local adjusted

    echo
    echo "==> Applying NR_CPUS profile: $requested"

    if ! have_symbol NR_CPUS; then
        echo "    (CONFIG_NR_CPUS is not present in this .config; skipping)"
        return
    fi

    adjusted="$(clamp_nr_cpus_to_config_range "$requested")"
    if [[ "$adjusted" != "$requested" ]]; then
        echo "    (requested $requested CPUs, clamped to $adjusted by the configured NR_CPUS range)"
    else
        echo "    (setting CONFIG_NR_CPUS=$adjusted)"
    fi

    set_val_config_symbol NR_CPUS "$adjusted"
}

# --- Platform drivers (PLATFORM_DRIVERS=auto) ---------------------------------------
# Evidence from the running host is turned into driver requests. Each request is
# printed with its evidence; the value follows one rule (request_module_or_builtin).

declare -A _PLATFORM_REQUESTS=()
declare -a _PLATFORM_REQUEST_ORDER=() _PLATFORM_PARENTS=()
_MEMORY_ECC_STATE=""
_MEMORY_ECC_EVIDENCE=""

detect_host_memory_ecc() {
    [[ -z "$_MEMORY_ECC_STATE" ]] || return 0
    local result
    _MEMORY_ECC_STATE=unknown
    _MEMORY_ECC_EVIDENCE="Python/helper unavailable; preserving existing memory drivers"
    if command -v python3 >/dev/null && [[ -r "$SCRIPT_DIR/lib/hardware_detect.py" ]] \
        && result="$(python3 -B "$SCRIPT_DIR/lib/hardware_detect.py" --host-root "${HOST_ROOT:-/}" --memory-ecc)"; then
        IFS=$'\t' read -r _MEMORY_ECC_STATE _MEMORY_ECC_EVIDENCE <<<"$result"
        case "$_MEMORY_ECC_STATE" in on | off | unknown) ;; *) _MEMORY_ECC_STATE=unknown ;; esac
    fi
    echo "    DRAM ECC: $_MEMORY_ECC_STATE ($_MEMORY_ECC_EVIDENCE)"
}

is_memory_edac_symbol() {
    case "$1" in
        EDAC_AMD64 | EDAC_IE31200 | EDAC_SBRIDGE | EDAC_SKX | EDAC_I10NM | AMD_ATL) return 0 ;;
        *) return 1 ;;
    esac
}

# The APEI variant of MEMORY_FAILURE covers errors the firmware reports through
# GHES; RAS_CEC soft-offlines pages with repeated corrected errors, but Kconfig
# ties it to DEBUG_FS. Application profiles and --native-arch run after the
# server profile and may turn ACPI_APEI or DEBUG_FS on (rasdaemon does, from the
# HEST table), so these are decided once they have run: deciding them earlier
# left them for a second run to add.
configure_server_memory_error_handlers() {
    is_symbol_enabled_now MEMORY_FAILURE || return 0
    if is_symbol_enabled_now ACPI_APEI && [[ "${_EXPLICIT_SYMBOL_VALUES[ACPI_APEI_MEMORY_FAILURE]:-}" != n ]]; then
        enable_if_present ACPI_APEI_MEMORY_FAILURE
    fi
    is_symbol_enabled_now X86_MCE || return 0
    if ! is_symbol_enabled_now DEBUG_FS; then
        if have_symbol RAS_CEC; then
            echo "    (RAS_CEC needs DEBUG_FS; rasdaemon can soft-offline pages with repeated corrected errors instead)"
        fi
    elif [[ "${_EXPLICIT_SYMBOL_VALUES[RAS_CEC]:-}" != n ]]; then
        enable_if_present RAS_CEC
    fi
}

configure_memory_ecc_policy() {
    [[ "$PLATFORM_DRIVERS_EFFECTIVE" == auto && "$_MEMORY_ECC_STATE" == off ]] || return 0
    local sym
    echo
    echo "==> Removing memory ECC drivers unsupported by the detected DIMMs"
    # Keep EDAC_DECODE_MCE: AMD CPU/cache machine checks do not require ECC DIMMs.
    # Missing/unknown evidence never prunes a baseline, and user overrides win.
    for sym in EDAC_AMD64 EDAC_IE31200 EDAC_SBRIDGE EDAC_SKX EDAC_I10NM AMD_ATL RAS_CEC; do
        [[ -v _EXPLICIT_SYMBOL_VALUES[$sym] ]] && continue
        disable_if_present "$sym"
    done
}

configure_intel_idxd() {
    local mode="$INTEL_IDXD" device
    [[ "$mode" != none && ! -v _EXPLICIT_SYMBOL_VALUES[INTEL_IDXD] ]] || return 0
    if [[ "$mode" == auto ]]; then
        native_arch_detection_allowed && is_x86_config || return 0
        [[ "$HOST_TYPE_EFFECTIVE" == none || "$HOST_TYPE_EFFECTIVE" == baremetal ]] || return 0
        for device in "$HOST_ROOT"/sys/bus/pci/drivers/idxd/????:??:??.?; do
            if [[ -e "$device" ]]; then
                mode=on
                echo "    IDXD device: ${device##*/}"
                break
            fi
        done
        # A failed positive flag test also covers partial and mixed inventories.
        if [[ "$mode" == auto ]] && host_has_x86_cpu_flag '(movdir64b|hypervisor)' 1; then
            echo "    IDXD unavailable: CPU lacks MOVDIR64B"
            mode=off
        fi
    fi
    case "$mode" in
        on)
            enable_parents_if_present DMADEVICES
            request_module_or_builtin INTEL_IDXD "Intel IDXD"
            ;;
        off) disable_if_present INTEL_IDXD ;;
        auto) echo "    IDXD: no conclusive device or CPU evidence, keeping baseline" ;;
    esac
}

configure_ipmi_ssif() {
    local mode="$IPMI_SSIF" evidence
    [[ "$mode" != none && ! -v _EXPLICIT_SYMBOL_VALUES[IPMI_SSIF] ]] || return 0
    if [[ "$mode" == auto ]]; then
        native_arch_detection_allowed || return 0
        [[ "$HOST_TYPE_EFFECTIVE" == none || "$HOST_TYPE_EFFECTIVE" == baremetal ]] || return 0
        evidence="$(python3 -B "$SCRIPT_DIR/lib/hardware_detect.py" --host-root "${HOST_ROOT:-/}" \
            --ipmi-ssif)" || die "IPMI SSIF discovery failed"
        IFS=$'\t' read -r mode evidence <<<"$evidence"
        echo "    IPMI SSIF: $mode ($evidence)"
    fi
    case "$mode" in
        on)
            if ! is_symbol_enabled_now I2C || ! is_symbol_enabled_now IPMI_HANDLER; then
                enable_if_unset I2C IPMI_HANDLER
                refresh_config_visibility
            fi
            request_module_or_builtin IPMI_SSIF "IPMI SSIF"
            ;;
        off) disable_if_present IPMI_SSIF ;;
    esac
}

configure_serial_support() {
    [[ "$SERIAL_SUPPORT" == auto ]] || return 0
    echo
    echo "==> Checking native serial ports"
    if ! native_arch_detection_allowed || ! is_x86_config \
        || [[ "$HOST_TYPE_EFFECTIVE" != none && "$HOST_TYPE_EFFECTIVE" != baremetal && "$HOST_TYPE_EFFECTIVE" != unknown ]]; then
        echo "    Native UART pruning skipped for a different target or virtual machine"
        return 0
    fi
    command -v python3 >/dev/null || die "Serial detection requires Python 3.11+"
    local evidence state sym entries
    local -a uart_symbols=() prune=()
    evidence="$(python3 -B "$SCRIPT_DIR/lib/hardware_detect.py" --host-root "${HOST_ROOT:-/}" \
        --serial-ports --kernel-srcdir "$KSRCDIR")" || die "Serial hardware discovery failed"
    IFS=$'\t' read -r state evidence <<<"$evidence"
    echo "    Native UART: $state ($evidence)"
    [[ "$state" == off ]] || return 0
    # Scope by source, not SERIAL_*: SERIAL_MULTI_INSTANTIATE is I2C/SPI glue.
    entries="$(find "$KSRCDIR/drivers/tty/serial" -type f -name 'Kconfig*' -print0 \
        | xargs -0 -r sed -nE 's/^[[:space:]]*(menuconfig|config)[[:space:]]+([A-Za-z0-9_]+).*/\2/p' \
        | sort -u)" || die "Could not read UART Kconfig definitions"
    mapfile -t uart_symbols <<<"$entries"
    for sym in "${uart_symbols[@]}"; do
        [[ -n "$sym" ]] || continue
        # Keeping the whole stack also preserves parents of a protected child.
        if is_symbol_enabled_now "$sym" && { is_protected_config_symbol "$sym" \
            || [[ -v _EXPLICIT_SYMBOL_VALUES[$sym] ]]; }; then
            echo "    Retaining UART stack: explicit/protected CONFIG_$sym"
            return 0
        fi
        is_prunable_toggle "$sym" && prune+=("$sym")
    done
    disable_unless_selected "${prune[@]}"
}

add_platform_request() {
    local evidence="$1" sym
    shift
    for sym in "$@"; do
        [[ -v _PLATFORM_REQUESTS[$sym] ]] && continue
        _PLATFORM_REQUESTS["$sym"]="$evidence"
        _PLATFORM_REQUEST_ORDER+=("$sym")
    done
}

add_platform_parents() {
    local sym
    for sym in "$@"; do
        append_unique_item "$sym" _PLATFORM_PARENTS
    done
}

# Already built in stays built in; tristate with MODULES=y becomes a module; else built in.
# A symbol missing from this tree is reported and skipped without failing --strict.
request_module_or_builtin() {
    local sym="$1" evidence="$2" current
    if ! have_symbol "$sym"; then
        echo "    $evidence -> CONFIG_$sym not available in this tree"
        return 0
    fi
    ((_SYMBOL_CACHE_LOADED)) || _load_symbol_cache
    current="${_SYMBOL_VALUE_CACHE[$sym]:-n}"
    if [[ "$current" == y ]]; then
        echo "    $evidence -> CONFIG_$sym=y"
        enable_config_symbol "$sym" builtin
    elif is_symbol_enabled_now MODULES && [[ "${_KCONFIG_TYPES[$sym]:-}" == tristate ]]; then
        echo "    $evidence -> CONFIG_$sym=m"
        module_config_symbol "$sym"
    else
        echo "    $evidence -> CONFIG_$sym=y"
        enable_config_symbol "$sym" builtin
    fi
}

platform_dmi_ipmi_interface() {
    local path iface=""
    for path in "${HOST_ROOT}/sys/firmware/dmi/entries/38-"*/raw; do
        [[ -r "$path" ]] || continue
        iface="$(od -An -j 4 -N 1 -t u1 "$path" 2>/dev/null || true)"
        iface="${iface//[[:space:]]/}"
        if [[ "$iface" =~ ^[0-9]+$ ]]; then
            printf '%s\n' "$iface"
            return 0
        fi
    done
    return 1
}

collect_platform_ipmi_requests() {
    local ipi power_meter reason="" dmi_iface=""
    ipi="$(platform_acpi_instances IPI0001)"
    power_meter="$(platform_acpi_instances ACPI000D)"
    if [[ -n "$ipi" ]]; then
        reason="$ipi"
    elif platform_dmi_has_entry_type 38; then
        dmi_iface="$(platform_dmi_ipmi_interface || true)"
        if [[ "$dmi_iface" == 4 ]]; then
            reason="DMI type 38 (IPMI SSIF device)"
        else
            reason="DMI type 38 (IPMI device)"
        fi
    elif [[ -n "$power_meter" ]]; then
        # acpi_power_meter's _PMM reads an IPMI OperationRegion; without acpi_ipmi the
        # kernel logs "No handler for Region [POWR] [IPMI]" on every hwmon read.
        reason="$power_meter (ACPI power meter _PMM uses an IPMI OperationRegion)"
    fi
    if [[ -n "$reason" ]]; then
        add_platform_parents IPMI_HANDLER
        if [[ "$dmi_iface" == 4 ]]; then
            add_platform_parents I2C
            add_platform_request "$reason" IPMI_HANDLER IPMI_DEVICE_INTERFACE IPMI_SSIF ACPI_IPMI
        else
            add_platform_request "$reason" IPMI_HANDLER IPMI_DEVICE_INTERFACE IPMI_SI ACPI_IPMI
        fi
    fi
    if [[ -n "$power_meter" ]]; then
        add_platform_parents HWMON
        add_platform_request "$power_meter" SENSORS_ACPI_POWER
    fi
}

collect_platform_dmi_vendor_requests() {
    local pci_table="$1" vendor pci_hint=""
    vendor="$(platform_dmi_sys_vendor)"
    if [[ -z "$vendor" ]]; then
        echo "    (dmi/id/sys_vendor not readable; skipping the vendor table)"
        return 0
    fi
    case "$vendor" in
        HP | HPE | Hewlett-Packard | "Hewlett Packard Enterprise")
            pci_hint="$(awk -F'\t' '$2 == "0x103c" && ($3 == "0x3306" || $3 == "0x3307") { print $1 " 103c:" substr($3, 3); exit }' <<<"$pci_table")"
            if [[ -n "$pci_hint" ]]; then
                pci_hint="PCI $pci_hint"
            else
                pci_hint="DMI only"
            fi
            add_platform_parents PCI WATCHDOG
            add_platform_request "sys_vendor=$vendor ($pci_hint)" HP_ILO HP_WATCHDOG
            ;;
        "Dell Inc.")
            add_platform_request "sys_vendor=$vendor" DCDBAS DELL_SMBIOS
            ;;
        Supermicro)
            echo "    (sys_vendor=Supermicro: IPMI is covered by the ACPI/DMI evidence)"
            ;;
        *)
            echo "    (sys_vendor=$vendor: no vendor-specific platform drivers in the table)"
            ;;
    esac
}

# Host bridges handled by ie31200_edac (drivers/edac/ie31200_edac.c, 7.2).
_IE31200_HOST_BRIDGES=" 0x0108 0x010c 0x0150 0x0158 0x015c 0x0c04 0x0c08 0x190f 0x1918 0x191f 0x3e00 0x3e0f 0x3e18 0x3e1f 0x3e30 0x3e31 0x3e32 0x3e33 0x3ec2 0x3ec6 0x3eca 0x4630 0x4639 0x463c 0x4640 0x4642 0x4643 0x4648 0x4660 0x4668 0x590f 0x5918 0xa700 0xa702 0xa703 0xa704 0xa731 0xa732 0xa733 0xa740 0xa741 0xa744 0xa745 "

collect_platform_edac_requests() {
    local pci_table="$1" cpu_vendor="$2" line bdf vendor device class family model driver=""
    local -a parents=(RAS EDAC X86_MCE)
    detect_host_memory_ecc
    case "$cpu_vendor" in
        intel)
            [[ "$_MEMORY_ECC_STATE" == on ]] || return 0
            while IFS=$'\t' read -r bdf vendor device class; do
                [[ "$vendor" == 0x8086 && "$class" == 060000 ]] || continue
                if [[ "$_IE31200_HOST_BRIDGES" == *" $device "* ]]; then
                    add_platform_parents "${parents[@]}" X86_MCE_INTEL
                    add_platform_request "PCI $bdf 8086:${device#0x} (host bridge)" EDAC_IE31200
                fi
            done <<<"$pci_table"
            detect_host_cpu_family_model
            [[ -n "$REPLY" ]] || return 0
            read -r family model <<<"$REPLY"
            ((family == 6)) || return 0
            case "$model" in
                45 | 62 | 63 | 79 | 86 | 87 | 133) driver=EDAC_SBRIDGE ;;                       # SNB/IVB/HSW/BDW-X, BDW-D, KNL, KNM
                85) driver=EDAC_SKX ;;                                                          # Skylake-X
                106 | 108 | 134 | 143 | 207 | 173 | 174 | 175 | 182 | 221) driver=EDAC_I10NM ;; # ICX/ICX-D, SNR, SPR, EMR, GNR-X/D, SRF, Grand Ridge, CWF
            esac
            if [[ -n "$driver" ]]; then
                add_platform_parents "${parents[@]}" X86_MCE_INTEL
                add_platform_request "$(printf 'cpuinfo family 6 model 0x%x' "$model")" "$driver"
            fi
            ;;
        amd)
            detect_host_cpu_family_model
            [[ -n "$REPLY" ]] || return 0
            read -r family model <<<"$REPLY"
            # CPU MCE decoding remains useful even with non-ECC DIMMs.
            if ((family >= 15)); then
                add_platform_parents "${parents[@]}" X86_MCE_AMD
                add_platform_request "$(printf 'cpuinfo family 0x%x (AMD)' "$family")" EDAC_DECODE_MCE
                if [[ "$_MEMORY_ECC_STATE" == on ]]; then
                    add_platform_request "$_MEMORY_ECC_EVIDENCE" EDAC_AMD64
                    if ((family >= 23)) && have_symbol AMD_ATL; then
                        add_platform_parents MEMORY_FAILURE
                        add_platform_request "$_MEMORY_ECC_EVIDENCE (Zen address translation)" AMD_ATL
                    fi
                fi
            fi
            ;;
    esac
}

collect_platform_pch_requests() {
    local pci_table="$1" cpu_vendor="$2" bdf vendor device class
    while IFS=$'\t' read -r bdf vendor device class; do
        case "$vendor:$device" in
            0x8086:*)
                case "$class" in
                    0c0500)
                        add_platform_parents I2C
                        add_platform_request "PCI $bdf 8086:${device#0x} (SMBus)" I2C_I801
                        ;;
                    0601*)
                        add_platform_parents WATCHDOG
                        add_platform_request "PCI $bdf 8086:${device#0x} (LPC/eSPI bridge)" ITCO_WDT
                        # ITCO_WDT selects LPC_ICH only when EXPERT=n.
                        is_symbol_enabled_now EXPERT && add_platform_request "PCI $bdf 8086:${device#0x} (LPC/eSPI bridge, EXPERT=y)" LPC_ICH
                        ;;
                esac
                ;;
            # AMD/ATI/Hygon FCH SMBus devices (drivers/i2c/busses/i2c-piix4.c and
            # drivers/watchdog/sp5100_tco.c). sp5100_tco does not register a pci_driver
            # so i2c-piix4 can bind to the same PCI function.
            0x1022:0x790b | 0x1022:0x780b | 0x1d94:0x790b | 0x1002:0x4385)
                add_platform_parents I2C WATCHDOG
                add_platform_request "PCI $bdf ${vendor#0x}:${device#0x} (FCH SMBus)" I2C_PIIX4
                add_platform_request "PCI $bdf ${vendor#0x}:${device#0x} (FCH TCO watchdog)" SP5100_TCO
                ;;
        esac
    done <<<"$pci_table"
    case "$cpu_vendor" in
        intel)
            add_platform_parents HWMON
            add_platform_request "cpuinfo vendor GenuineIntel" SENSORS_CORETEMP
            if host_has_x86_cpu_flag pts && is_symbol_enabled_now NET \
                && have_symbol X86_PKG_TEMP_THERMAL \
                && { ! have_symbol X86_THERMAL_VECTOR || is_symbol_enabled_now X86_THERMAL_VECTOR; }; then
                add_platform_parents THERMAL
                add_platform_request "cpuinfo flag pts (Intel package thermal sensor)" X86_PKG_TEMP_THERMAL
            fi
            ;;
        amd)
            add_platform_parents HWMON
            add_platform_request "cpuinfo vendor AuthenticAMD" SENSORS_K10TEMP
            ;;
    esac
}

collect_platform_requests() {
    local pci_table cpu_vendor
    _PLATFORM_REQUESTS=()
    _PLATFORM_REQUEST_ORDER=()
    _PLATFORM_PARENTS=()
    [[ -n "$HOST_ROOT" ]] && echo "    (host root: $HOST_ROOT)"
    pci_table="$(list_platform_pci_devices)"
    collect_platform_ipmi_requests
    collect_platform_dmi_vendor_requests "$pci_table"
    if is_x86_config; then
        cpu_vendor="$(resolve_cpu_vendor_or_detect)"
        collect_platform_edac_requests "$pci_table" "$cpu_vendor"
        collect_platform_pch_requests "$pci_table" "$cpu_vendor"
    else
        echo "    (.config is not x86: skipping EDAC, PCH, hwmon and watchdog detection)"
    fi
}

configure_platform_drivers_profile() {
    local sym
    echo
    echo "==> Applying platform drivers profile: auto"
    collect_platform_requests
    if ((${#_PLATFORM_REQUEST_ORDER[@]} == 0)); then
        echo "    (no platform driver evidence found on this host)"
        return 0
    fi
    ((${#_PLATFORM_PARENTS[@]})) && enable_parents_if_present "${_PLATFORM_PARENTS[@]}"
    for sym in "${_PLATFORM_REQUEST_ORDER[@]}"; do
        request_module_or_builtin "$sym" "${_PLATFORM_REQUESTS[$sym]}"
    done
    if [[ -v _PLATFORM_REQUESTS[HP_WATCHDOG] && -v _PLATFORM_REQUESTS[ITCO_WDT] ]]; then
        echo "    (hpwdt and iTCO_wdt can coexist; both are requested)"
    fi
}

# acpi_extlog loads only when \_SB has the eMCA _DSM
# (663e35af-cc10-41a4-88ea-5470af055295); AML stores that ToUUID as these
# 16 bytes. True when DSDT and every SSDT are readable and none contains them;
# the tables are root-only, so an unprivileged run rules nothing out.
acpi_tables_lack_emca_dsm() {
    local tables="$1" table emca status=0
    local -a files=()
    [[ -r "$tables/DSDT" ]] || return 1
    printf -v emca '\xaf\x35\x3e\x66\x10\xcc\xa4\x41\x88\xea\x54\x70\xaf\x05\x52\x95'
    for table in "$tables"/DSDT "$tables"/SSDT* "$tables"/dynamic/SSDT*; do
        [[ -e "$table" ]] && files+=("$table")
    done
    # grep exits 1 only when it read every file and found no match.
    LC_ALL=C grep -qF -- "$emca" "${files[@]}" 2>/dev/null || status=$?
    ((status == 1))
}

# rasdaemon symbols whose only consumers depend on the hardware or on the
# rasdaemon release. Host evidence (PLATFORM_DRIVERS=auto) leaves one out only
# when it rules out every consumer; missing or unreadable evidence keeps it.
collect_rasdaemon_requests() {
    local target="$1"
    local tables="${HOST_ROOT}/sys/firmware/acpi/tables" version="${KC_RASDAEMON_VERSION:-}"
    local vendor=unknown path class
    local legacy=1 extlog=1 apei=1 ghes=1 ecc=1 memory_errors=1
    local extlog_reason="ACPI EXTLOG needs an Intel CPU"
    local -a skipped=()

    if [[ "$PLATFORM_DRIVERS_EFFECTIVE" == auto ]]; then
        # A captured host cannot run its binary; KC_RASDAEMON_VERSION supplies it.
        if [[ -z "$version" && -z "$HOST_ROOT" ]] && command -v rasdaemon >/dev/null; then
            version="$(rasdaemon --version 2>/dev/null || true)"
        fi
        version="${version#rasdaemon }"
        # 1.0 reads /sys/kernel/tracing; older releases find tracefs only through debugfs.
        if [[ "$version" =~ ^([0-9]+)\. ]] && ((BASH_REMATCH[1] >= 1)); then
            legacy=0
        fi
        # ACPI EXTLOG, the only debugfs user left, needs Intel eMCA (MCG_ELOG_P).
        if is_x86_config; then
            vendor="$(resolve_cpu_vendor_or_detect)"
            [[ "$vendor" != amd ]] || extlog=0
        else
            extlog=0
        fi
        if ((extlog)) && acpi_tables_lack_emca_dsm "$tables"; then
            extlog=0
            extlog_reason="the ACPI tables have no eMCA _DSM for ACPI EXTLOG"
        fi
        # The profile never enables ACPI_EXTLOG itself: eMCA support on the host
        # gives debugfs no consumer unless the config keeps or requests the driver.
        if ((extlog)); then
            ((_SYMBOL_CACHE_LOADED)) || _load_symbol_cache
            case "${_EXPLICIT_SYMBOL_VALUES[ACPI_EXTLOG]:-${_SYMBOL_VALUE_CACHE[ACPI_EXTLOG]:-n}}" in
                y | m) ;;
                *)
                    extlog=0
                    extlog_reason="ACPI_EXTLOG is off in this config"
                    ;;
            esac
        fi
        if [[ -d "$tables" ]]; then
            [[ -e "$tables/HEST" ]] || ghes=0
            [[ -e "$tables/HEST" || -e "$tables/ERST" ]] || apei=0
        fi
        detect_host_memory_ecc
        if [[ "$_MEMORY_ECC_STATE" == off ]]; then
            ecc=0
            memory_errors=0
            # CXL memory devices (PCI class 0502) report DRAM errors without EDAC.
            for path in "${HOST_ROOT}"/sys/bus/pci/devices/*/class; do
                [[ -r "$path" ]] || continue
                class="$(<"$path")"
                if [[ "$class" == 0x0502* ]]; then
                    memory_errors=1
                    break
                fi
            done
        fi
    fi

    if ((ecc)); then
        append_unique_item EDAC "$target"
    else
        skipped+=("EDAC: DRAM ECC is off")
    fi
    if ((apei)); then
        append_unique_item ACPI_APEI "$target"
    else
        skipped+=("ACPI_APEI: no HEST or ERST ACPI table")
    fi
    # When the firmware keeps AER through _OSC, PCIe errors arrive as GHES
    # records; without ACPI_APEI_PCIEAER (a bool with no default) GHES only
    # prints them: no ras:aer_event for rasdaemon and no device recovery.
    if ((ghes)); then
        append_unique_item ACPI_APEI_GHES "$target"
        append_unique_item ACPI_APEI_PCIEAER "$target"
    else
        skipped+=("ACPI_APEI_GHES, ACPI_APEI_PCIEAER: no HEST ACPI table")
    fi
    if ((legacy || extlog)); then
        append_unique_item DEBUG_FS "$target"
        append_unique_item DEBUG_FS_ALLOW_ALL "$target"
    else
        skipped+=("DEBUG_FS, DEBUG_FS_ALLOW_ALL: rasdaemon $version reads tracefs and $extlog_reason")
    fi
    if ((legacy)); then
        append_unique_item TRACEFS_AUTOMOUNT_DEPRECATED "$target"
    else
        skipped+=("TRACEFS_AUTOMOUNT_DEPRECATED: rasdaemon $version reads /sys/kernel/tracing")
    fi
    # Userspace page offlining needs MEMORY_FAILURE and the sysfs interface in
    # drivers/base/memory.c, built with MEMORY_HOTPLUG.
    ((_SYMBOL_CACHE_LOADED)) || _load_symbol_cache
    if [[ "${_SYMBOL_VALUE_CACHE[ARCH_SUPPORTS_MEMORY_FAILURE]:-n}" == y ]]; then
        if ((memory_errors)); then
            append_unique_item MEMORY_FAILURE "$target"
            append_unique_item MEMORY_HOTPLUG "$target"
        else
            skipped+=("MEMORY_FAILURE, MEMORY_HOTPLUG: DRAM ECC is off and no CXL memory device is present")
        fi
    fi
    for path in "${skipped[@]}"; do
        echo "    (rasdaemon does not request $path)"
    done
}

configure_application_profiles() {
    local profile sym
    local qemu_cpu_vendor=""
    local -a enable_syms=()
    local -a available_syms=()
    # Extensions that userland loads on demand: modules when the kernel has
    # MODULES, so a new request never exceeds a modular parent.
    local -A loadable_syms=()
    # Tables and shared NAT/TTL targets used by iptables-legacy. The old
    # IP_NF_TARGET_* wrappers can be pruned without removing these targets.
    # 6.17+ gates them behind NETFILTER_XTABLES_LEGACY, which PRUNE_LEGACY disables.
    local -a iptables_legacy_syms=(
        NETFILTER NETFILTER_ADVANCED NETFILTER_XTABLES NETFILTER_XTABLES_LEGACY NF_CONNTRACK NF_NAT
        IP_NF_IPTABLES IP6_NF_IPTABLES IP_NF_IPTABLES_LEGACY IP6_NF_IPTABLES_LEGACY
        IP_NF_FILTER IP6_NF_FILTER IP_NF_MANGLE IP6_NF_MANGLE IP_NF_RAW IP6_NF_RAW IP_NF_NAT IP6_NF_NAT
        NETFILTER_XT_TARGET_MASQUERADE NETFILTER_XT_TARGET_HL
    )

    echo
    echo "==> Enabling application profiles: $*"

    for profile in "$@"; do
        case "$profile" in
            desktop)
                # GNOME/Wayland, browser sandboxes, IDE file watchers and portals.
                # Scheduling policy remains in OPTIMIZATION_PROFILE=desktop.
                for sym in NET UNIX INET NAMESPACES USER_NS PID_NS IPC_NS UTS_NS NET_NS SECCOMP SECCOMP_FILTER CGROUPS MEMCG CGROUP_PIDS CGROUP_SCHED FAIR_GROUP_SCHED CFS_BANDWIDTH FUTEX EPOLL EVENTFD SIGNALFD TIMERFD INOTIFY_USER FANOTIFY UNIX98_PTYS INPUT INPUT_EVDEV INPUT_UINPUT HID HIDRAW USB_SUPPORT USB USB_HID DRM SYNC_FILE; do
                    append_unique_item "$sym" enable_syms
                done
                append_unique_item FUSE_FS available_syms
                ;;
            multimedia)
                # PipeWire/OBS/Resolve: ALSA, USB audio/cameras and userspace HID
                # controllers. GPU compute is opt-in via rocm, not vendor-implied.
                for sym in SOUND SND SND_PCM SND_TIMER SND_HRTIMER HIGH_RES_TIMERS USB_SUPPORT USB SND_USB MEDIA_SUPPORT MEDIA_CAMERA_SUPPORT MEDIA_USB_SUPPORT VIDEO_DEV INPUT HID HIDRAW USB_HID; do
                    append_unique_item "$sym" enable_syms
                done
                for sym in SND_USB_AUDIO USB_VIDEO_CLASS; do
                    append_unique_item "$sym" available_syms
                done
                ;;
            rocm)
                # KFD is part of amdgpu, so it will not appear separately in lsmod.
                # DEVICE_PRIVATE supplies HMM/SVM; Kconfig selects HMM_MIRROR.
                for sym in PCI DRM HSA_AMD DRM_AMDGPU_USERPTR MEMORY_HOTPLUG MEMORY_HOTREMOVE ZONE_DEVICE DEVICE_PRIVATE HSA_AMD_SVM; do
                    append_unique_item "$sym" enable_syms
                done
                append_unique_item DRM_AMDGPU available_syms
                ;;
            nebula)
                # Userspace tunnel (nebula 1.11: /dev/net/tun with IFF_MULTI_QUEUE,
                # addresses/routes over rtnetlink in the main table, SO_MARK on its
                # UDP socket). No netfilter or policy routing; not the in-kernel
                # WireGuard driver. An IPv6 overlay needs IPV6 on top of this.
                for sym in NET INET TUN; do
                    append_unique_item "$sym" enable_syms
                done
                ;;
            warp)
                # Cloudflare WARP (warp-svc): userspace WireGuard/MASQUE over TUN,
                # an nftables table "inet cloudflare-warp" (reject expressions
                # included) and fwmark policy-routing rules for IPv4 *and* IPv6.
                # Since client 2026.8 the IPv6 rule is installed unconditionally:
                # without IPV6_MULTIPLE_TABLES the tunnel never comes up
                # ("IPv6 fwmark rule install: Address family not supported by
                # protocol (os error 97)").
                for sym in NET INET IPV6 TUN IP_ADVANCED_ROUTER IP_MULTIPLE_TABLES IPV6_MULTIPLE_TABLES NETFILTER NF_TABLES NF_TABLES_INET NF_TABLES_IPV4 NF_TABLES_IPV6 NFT_REJECT NFT_REJECT_INET; do
                    append_unique_item "$sym" enable_syms
                done
                ;;
            samba)
                for sym in CIFS CIFS_XATTR CIFS_UPCALL CIFS_DFS_UPCALL DNS_RESOLVER KEYS KEY_DH_OPERATIONS CRYPTO_MD4 CRYPTO_MD5 CRYPTO_HMAC CRYPTO_SHA256 CRYPTO_SHA512 CRYPTO_AES CRYPTO_CMAC CRYPTO_DES; do
                    append_unique_item "$sym" enable_syms
                done
                ;;
            iptables-legacy)
                for sym in "${iptables_legacy_syms[@]}"; do
                    loadable_syms["$sym"]="$profile"
                done
                ;;
            firehol)
                # FireHOL still drives the legacy tables with that backend.
                for sym in "${iptables_legacy_syms[@]}"; do
                    loadable_syms["$sym"]="$profile"
                done
                for sym in NF_TABLES IP_SET; do
                    append_unique_item "$sym" enable_syms
                done
                # Targets and matches that `firehol debug` emits for a plain
                # version 5/6 configuration (interface/router with physdev,
                # dnat/snat/redirect, `tcpmss auto`, `tosfix`, mark/connmark,
                # limit/connlimit/hashlimit/recent, owner/mac/iprange/pkttype,
                # CT --helper and the FTP helper). Missing symbols are skipped;
                # iptables loads them on demand, so they are modules when possible.
                for sym in NFT_CT NFT_NAT NFT_MASQ NFT_REDIR NETFILTER_XT_MATCH_CONNTRACK NETFILTER_XT_MATCH_COMMENT NETFILTER_XT_MATCH_ADDRTYPE NETFILTER_XT_SET NETFILTER_XT_TARGET_MASQUERADE NETFILTER_XT_TARGET_REDIRECT NETFILTER_XT_TARGET_LOG \
                    NETFILTER_XT_TARGET_CT NETFILTER_XT_TARGET_TCPMSS NETFILTER_XT_TARGET_DSCP NETFILTER_XT_TARGET_NETMAP NETFILTER_XT_TARGET_NFLOG NETFILTER_XT_MARK NETFILTER_XT_CONNMARK NETFILTER_XT_MATCH_MULTIPORT NETFILTER_XT_MATCH_LIMIT NETFILTER_XT_MATCH_STATE NETFILTER_XT_MATCH_OWNER NETFILTER_XT_MATCH_PHYSDEV NETFILTER_XT_MATCH_MAC NETFILTER_XT_MATCH_IPRANGE NETFILTER_XT_MATCH_RECENT NETFILTER_XT_MATCH_HASHLIMIT NETFILTER_XT_MATCH_CONNLIMIT NETFILTER_XT_MATCH_HELPER NETFILTER_XT_MATCH_PKTTYPE NF_CONNTRACK_FTP NF_NAT_FTP IP_NF_TARGET_NETMAP IP_NF_TARGET_REDIRECT IP_NF_TARGET_TTL IP6_NF_TARGET_HL; do
                    loadable_syms["$sym"]="$profile"
                done
                ;;
            firewalld)
                for sym in NETFILTER NETFILTER_ADVANCED NETFILTER_XTABLES NF_CONNTRACK NF_NAT NF_TABLES NF_TABLES_INET NF_TABLES_IPV4 NF_TABLES_IPV6 NF_TABLES_ARP NF_TABLES_BRIDGE NF_CONNTRACK_BRIDGE BRIDGE_NETFILTER IP_SET NFT_CT NFT_NAT NFT_MASQ NFT_REDIR NFT_REJECT NFT_REJECT_INET NFT_FIB NFT_FIB_INET NFT_FIB_IPV4 NFT_FIB_IPV6 IP_NF_IPTABLES IP6_NF_IPTABLES; do
                    append_unique_item "$sym" enable_syms
                done
                # Since 6.17 these require explicitly opting into legacy tables.
                # The nftables backend does not need that stack. Preserve any
                # existing legacy configuration, and cover older kernels below.
                if ! have_symbol NETFILTER_XTABLES_LEGACY; then
                    append_unique_item IP_NF_NAT enable_syms
                    append_unique_item IP6_NF_NAT enable_syms
                fi
                ;;
            openvswitch)
                # OPENVSWITCH selects MPLS; request it so an earlier
                # PRUNE_UNUSED_NET disable does not contradict the result.
                for sym in MPLS NF_CONNTRACK NETFILTER; do
                    append_unique_item "$sym" enable_syms
                done
                # The datapath and its tunnel drivers load on demand; with a
                # modular NF_CONNTRACK, Kconfig caps OPENVSWITCH at =m.
                for sym in OPENVSWITCH VXLAN GENEVE NET_IPGRE_DEMUX; do
                    loadable_syms["$sym"]="$profile"
                done
                ;;
            ceph)
                # LIBCRC32C was removed in 6.15; newer trees select CRC32 from CEPH_LIB.
                for sym in CEPH_LIB CEPH_FS CRYPTO LIBCRC32C; do
                    append_unique_item "$sym" enable_syms
                done
                # 7.4 made inline data optional: without it the client takes every
                # inode as having none, so a file whose data is still inline reads
                # empty and is overwritten without being uninlined.
                if have_symbol CEPH_FS_INLINE_DATA && ! is_symbol_enabled_now CEPH_FS_INLINE_DATA; then
                    echo "    (CephFS: CEPH_FS_INLINE_DATA is off; check that \`ceph fs get <fs>\` shows inline_data disabled and uninline old files with an MDS scrub, or pass --enable-symbols=CEPH_FS_INLINE_DATA)"
                fi
                ;;
            nfs-client)
                # NFS_V4_1 was folded into NFS_V4 in 7.0; NFS_V4_2 still exists.
                for sym in NFS_FS NFS_V3 NFS_V4 NFS_V4_1 NFS_V4_2 SUNRPC SUNRPC_GSS LOCKD LOCKD_V4 GRACE_PERIOD DNS_RESOLVER; do
                    append_unique_item "$sym" enable_syms
                done
                ;;
            nfs-server)
                for sym in NFSD NFSD_V3_ACL NFSD_V4 NFSD_PNFS NFSD_BLOCKLAYOUT NFSD_SCSILAYOUT SUNRPC SUNRPC_GSS LOCKD LOCKD_V4 GRACE_PERIOD EXPORTFS FSNOTIFY; do
                    append_unique_item "$sym" enable_syms
                done
                # 6.9+ made the in-kernel NFSv4 client tracking opt-in and
                # deprecated; without it nfsd logs "Unable to initialize client
                # recovery tracking" unless the nfsdcld daemon runs before nfsd.
                if have_symbol NFSD_LEGACY_CLIENT_TRACKING && ! is_symbol_enabled_now NFSD_LEGACY_CLIENT_TRACKING; then
                    echo "    (NFSv4 client tracking: run nfsdcld from nfs-utils before nfsd, or pass --enable-symbols=NFSD_LEGACY_CLIENT_TRACKING)"
                fi
                ;;
            openvpn)
                for sym in TUN CRYPTO_USER_API CRYPTO_USER_API_AEAD CRYPTO_USER_API_SKCIPHER CRYPTO_USER_API_HASH CRYPTO_AES CRYPTO_GCM CRYPTO_SHA256; do
                    append_unique_item "$sym" enable_syms
                done
                ;;
            wireguard)
                # CRYPTO_CURVE25519 moved to the promptless CRYPTO_LIB_CURVE25519 in 6.18
                # (selected by WIREGUARD); the old name is kept for 6.12-6.17 trees.
                # WIREGUARD also selects the hidden NET_UDP_TUNNEL at its own level.
                for sym in WIREGUARD CRYPTO_CHACHA20POLY1305 CRYPTO_CURVE25519 CRYPTO_LIB_CHACHA20POLY1305; do
                    append_unique_item "$sym" enable_syms
                done
                ;;
            docker)
                for sym in NAMESPACES UTS_NS IPC_NS USER_NS PID_NS NET_NS CGROUPS CGROUP_BPF CGROUP_CPUACCT CGROUP_DEVICE CGROUP_FREEZER CGROUP_PIDS CGROUP_SCHED CFS_BANDWIDTH FAIR_GROUP_SCHED MEMCG BLK_CGROUP POSIX_MQUEUE VETH BRIDGE BRIDGE_NETFILTER OVERLAY_FS NF_CONNTRACK NF_NAT NF_TABLES NF_TABLES_IPV4 NF_TABLES_IPV6 NFT_CT NFT_NAT NFT_MASQ NETFILTER_XTABLES IP_NF_IPTABLES IP6_NF_IPTABLES VXLAN; do
                    append_unique_item "$sym" enable_syms
                done
                # Docker's rules (filter, nat and raw tables with -m addrtype,
                # -m conntrack, -j DNAT and -j MASQUERADE) go through NFT_COMPAT
                # when the userland is iptables-nft.
                for sym in NFT_COMPAT NETFILTER_XT_MATCH_ADDRTYPE NETFILTER_XT_MATCH_CONNTRACK NETFILTER_XT_NAT NETFILTER_XT_TARGET_MASQUERADE; do
                    loadable_syms["$sym"]="$profile"
                done
                # 6.17+ only offers the iptables nat table behind
                # NETFILTER_XTABLES_LEGACY; requesting it here would conflict
                # with PRUNE_LEGACY on hosts that use iptables-nft.
                if ! have_symbol NETFILTER_XTABLES_LEGACY; then
                    append_unique_item IP_NF_NAT enable_syms
                    append_unique_item IP6_NF_NAT enable_syms
                elif [[ " $* " != *" iptables-legacy "* && " $* " != *" firehol "* ]]; then
                    echo "    (docker: if \`iptables -V\` says legacy, add the iptables-legacy profile; iptables-nft needs nothing else)"
                fi
                ;;
            qemu)
                qemu_cpu_vendor="$(resolve_cpu_vendor_or_detect)"
                case "$qemu_cpu_vendor" in
                    amd | intel)
                        echo "    (qemu uses ${qemu_cpu_vendor@U} host virtualization support)"
                        ;;
                    unknown)
                        echo "    (qemu host CPU vendor could not be detected; enabling generic KVM support only)"
                        ;;
                esac

                # VSOCKETS is the parent of VHOST_VSOCK; HOST_TYPE=baremetal disables it
                # together with the guest transports.
                # VHOST/VHOST_IOTLB are hidden tristates selected by the drivers;
                # pinning their old =m conflicts with a newly built-in consumer.
                # Bridged guests and explicit hugepage memory backends must work
                # without relying on Docker or an already populated baseline.
                # HUGETLBFS provides the facility; it reserves no hugepage pool.
                for sym in KVM KVM_X86 KVM_VFIO TUN BRIDGE HUGETLBFS VHOST_MENU VSOCKETS; do
                    append_unique_item "$sym" enable_syms
                done
                # Modular IOMMUFD, TAP or VSOCKETS cap these drivers at =m.
                # QEMU loads them on demand; retain existing built-ins.
                for sym in VFIO VHOST_NET VHOST_VSOCK; do
                    loadable_syms["$sym"]="$profile"
                done

                case "$qemu_cpu_vendor" in
                    intel)
                        append_unique_item "KVM_INTEL" enable_syms
                        ;;
                    amd)
                        append_unique_item "KVM_AMD" enable_syms
                        ;;
                esac
                ;;
            atop)
                for sym in TASKSTATS TASK_DELAY_ACCT PSI SCHEDSTATS PROC_EVENTS; do
                    append_unique_item "$sym" enable_syms
                done
                # PROC_EVENTS depends on CONNECTOR=y: a modular connector hides it.
                if have_symbol CONNECTOR; then
                    request_explicit_symbol CONNECTOR y
                fi
                ;;
            bmon)
                for sym in PACKET PACKET_DIAG NETLINK_DIAG INET_DIAG UNIX_DIAG; do
                    append_unique_item "$sym" enable_syms
                done
                ;;
            btop | htop)
                for sym in TASKSTATS TASK_DELAY_ACCT PSI; do
                    append_unique_item "$sym" enable_syms
                done
                ;;
            iotop-c)
                for sym in TASKSTATS TASK_DELAY_ACCT TASK_IO_ACCOUNTING PSI; do
                    append_unique_item "$sym" enable_syms
                done
                ;;
            cryptsetup)
                for sym in BLK_DEV_DM DM_CRYPT CRYPTO CRYPTO_USER_API CRYPTO_USER_API_AEAD CRYPTO_USER_API_SKCIPHER CRYPTO_USER_API_HASH CRYPTO_AES CRYPTO_XTS CRYPTO_SHA256; do
                    append_unique_item "$sym" enable_syms
                done
                ;;
            multipath)
                for sym in BLOCK MD; do
                    append_unique_item "$sym" enable_syms
                done
                # Path selectors are software policies, independent of the
                # attached storage vendor. multipath-tools defaults to service-time.
                for sym in BLK_DEV_DM DM_MULTIPATH DM_MULTIPATH_QL DM_MULTIPATH_ST DM_MULTIPATH_HST DM_MULTIPATH_IOA DM_UEVENT; do
                    loadable_syms["$sym"]="$profile"
                done
                ;;
            rasdaemon)
                # rasdaemon records PCIe AER, machine-check and memory errors
                # from tracefs events (ras:*, mce:mce_record), so it needs
                # TRACING even when the observability prune drops the tracers:
                # FTRACE plus ENABLE_DEFAULT_TRACERS provide the events without
                # the function tracer. AER is requested without host evidence:
                # sysfs does not show whether the firmware grants it to the OS.
                # BRANCH_PROFILE_NONE is the default of the branch-profiling choice
                # FTRACE exposes; the coverage prune may have requested it off.
                # collect_rasdaemon_requests adds what depends on the hardware.
                for sym in RAS PCIEPORTBUS PCIEAER FTRACE ENABLE_DEFAULT_TRACERS TRACING TRACEPOINTS EVENT_TRACING BRANCH_PROFILE_NONE; do
                    append_unique_item "$sym" enable_syms
                done
                if is_x86_config; then
                    append_unique_item X86_MCE enable_syms
                fi
                collect_rasdaemon_requests enable_syms
                ;;
            python)
                # The options dev-lang/python checks (PYTHON_KERNEL_CHECKS).
                # Without CROSS_MEMORY_ATTACH, process_vm_readv/writev return
                # ENOSYS and 3.14+ remote debugging (pdb -p, sys.remote_exec)
                # falls back to opening /proc/PID/mem read-write. Portage's
                # sandbox denies that during the USE=pgo profiling run, so the
                # build dies right after "Source compiled.". DNOTIFY only gates
                # test_fcntl.
                for sym in CROSS_MEMORY_ATTACH DNOTIFY; do
                    append_unique_item "$sym" enable_syms
                done
                ;;
        esac
    done

    local -a loadable_keys=("${!loadable_syms[@]}")
    drop_hidden_toggle_requests enable_syms
    drop_hidden_toggle_requests loadable_keys
    if ((${#enable_syms[@]} > 0)); then
        enable_parents_if_present "${enable_syms[@]}"
        reassert_disable_requests "${enable_syms[@]}" "${loadable_keys[@]}"
        if ((${#available_syms[@]} > 0)); then
            # Keep already modular hotplug/GPU drivers modular. Refresh after
            # making their parents available, then reapply child capabilities.
            enable_if_unset "${available_syms[@]}"
            refresh_config_visibility
        fi
        enable_if_present "${enable_syms[@]}"
    fi
    if ((${#loadable_keys[@]} > 0)); then
        while IFS= read -r sym; do
            request_module_or_builtin "$sym" "${loadable_syms[$sym]}"
        done < <(printf '%s\n' "${loadable_keys[@]}" | sort)
    fi
}

validate_enum() {
    local setting="$1" choices="$2" raw allowed
    local -a values=()
    raw="${!setting}"
    raw="${raw@L}"
    IFS='|' read -r -a values <<<"$choices"
    for allowed in "${values[@]}"; do
        if [[ "$raw" == "$allowed" ]]; then
            printf -v "$setting" '%s' "$raw"
            return
        fi
    done
    die "Invalid $setting: $raw (use ${choices//|/, })"
}

validate_tunables() {
    local setting value sym raw effective_numa_balancing
    local -a symbols=()
    VALIDATION_MODE_EFFECTIVE="$(resolve_validation_mode)"
    PREEMPT_MODE_EFFECTIVE="$(resolve_preempt_mode)"
    TIMER_HZ_EFFECTIVE="$(resolve_timer_hz)"
    SCHED_CACHE_MODE_EFFECTIVE="$(resolve_auto_on_off_mode SCHED_CACHE_MODE)"
    MGLRU_MODE_EFFECTIVE="$(resolve_auto_on_off_mode MGLRU_MODE)"
    NUMA_BALANCING_MODE_EFFECTIVE="$(resolve_auto_on_off_mode NUMA_BALANCING_MODE)"
    NATIVE_CPU_EFFECTIVE="$(resolve_native_cpu_mode)"
    if [[ "$VALIDATION_MODE_EFFECTIVE" == strict ]]; then
        STRICT=true
    fi
    for setting in DISABLE_SYMBOLS MODULE_SYMBOLS ENABLE_SYMBOLS; do
        case "$setting" in
            DISABLE_SYMBOLS) value=n ;;
            MODULE_SYMBOLS) value=m ;;
            ENABLE_SYMBOLS) value=y ;;
        esac
        raw="${!setting}"
        [[ "$raw" == none || -z "$raw" ]] && continue
        IFS=',' read -r -a symbols <<<"$raw"
        for sym in "${symbols[@]}"; do
            normalize_config_symbol_name "$sym"
            sym="$REPLY"
            [[ "$sym" =~ ^[A-Za-z0-9_]+$ ]] || die "Invalid symbol in $setting: $sym"
            if [[ -v _EXPLICIT_SYMBOL_VALUES[$sym] && "${_EXPLICIT_SYMBOL_VALUES[$sym]}" != "$value" ]]; then
                die "Conflicting explicit values for CONFIG_$sym"
            fi
            _EXPLICIT_SYMBOL_VALUES["$sym"]="$value"
        done
    done
    CPU_VENDOR_EFFECTIVE="$(resolve_cpu_vendor_filter)"
    VIDEO_SUPPORT_EFFECTIVE="$(resolve_video_support)"
    UEFI_SUPPORT_EFFECTIVE="$(resolve_uefi_support)"
    INITRD_SUPPORT_EFFECTIVE="$(resolve_initrd_support)"
    TPM_RESOLVED="$(resolve_tpm_support)"
    DMA_ENGINE_SUPPORT_EFFECTIVE="$(resolve_dma_engine_support)"
    IOMMU_SUPPORT_EFFECTIVE="$(resolve_iommu_support)"
    NUMA_SUPPORT_EFFECTIVE="$(resolve_numa_support)"
    NR_CPUS_EFFECTIVE="$(resolve_nr_cpus)"
    HOST_TYPE_EFFECTIVE="$(resolve_host_type)"
    PLATFORM_DRIVERS_EFFECTIVE="$(resolve_platform_drivers)"
    validate_enum INTEL_IDXD 'none|auto|on|off'
    validate_enum IPMI_SSIF 'none|auto|on|off'
    validate_enum SERIAL_SUPPORT 'none|auto'
    APPLICATIONS_RESOLVED="$(resolve_application_profiles)"
    OPTIMIZATION_PROFILE_EFFECTIVE="$(resolve_optimization_profile)"
    validate_enum PREEMPTION 'keep|none|voluntary|full|lazy|rt'
    validate_enum PREEMPT_DYNAMIC 'keep|on|off'
    validate_enum TICK_MODE 'keep|periodic|idle|full'
    validate_enum THP 'keep|off|always|madvise|never'
    validate_enum LRU_GEN 'keep|on|off'
    validate_enum ZSWAP 'keep|on|off'
    validate_enum ZSWAP_COMPRESSOR 'keep|lzo|lz4|lz4hc|zstd|deflate|842'
    validate_enum ZRAM 'keep|off|module|builtin'
    validate_enum ZRAM_COMPRESSOR 'keep|lzo-rle|lzo|lz4|lz4hc|zstd|deflate|842'
    validate_enum NUMA_BALANCING 'keep|on|off'
    validate_enum KMALLOC_PARTITION 'keep|off|random|typed'
    validate_enum TCP_CONGESTION 'keep|cubic|bbr|reno'
    validate_enum DEFAULT_QDISC 'keep|pfifo_fast|fq|fq_codel|fq_pie|codel|sfq'
    validate_enum IO_URING 'keep|on|off'
    validate_enum UCLAMP 'keep|on|off'
    validate_enum AUTOGROUP 'keep|on|off'
    validate_enum MODULE_FORCE_LOAD 'keep|on|off'
    validate_enum MODULE_FORCE_UNLOAD 'keep|on|off'
    validate_enum NFS_UDP 'keep|on|off'
    validate_enum OBSOLETE_CRYPTO 'keep|on|off'
    validate_enum INITRAMFS_GENERATOR 'auto|none|genkernel|ugrd'
    validate_enum INITRAMFS_COMPRESSION 'auto|none|best|fastest|gzip|bzip2|lzma|xz|lzo|lz4|zstd'
    validate_enum INITRD_COMPRESSION 'keep|auto|none|gzip|bzip2|lzma|xz|lzo|lz4|zstd'
    if [[ "$ZSWAP" == off && "$ZSWAP_COMPRESSOR" != keep ]]; then
        die "ZSWAP=off conflicts with ZSWAP_COMPRESSOR=$ZSWAP_COMPRESSOR"
    fi
    if [[ "$ZRAM" == off && "$ZRAM_COMPRESSOR" != keep ]]; then
        die "ZRAM=off conflicts with ZRAM_COMPRESSOR=$ZRAM_COMPRESSOR"
    fi
    # Resolve cross-family precedence before checking conflicts or applying
    # legacy controls. An overridden control must not leave requests behind.
    PREEMPTION_EFFECTIVE="$PREEMPTION"
    if [[ "$PREEMPTION" == keep && "$PREEMPT_MODE_EFFECTIVE" != auto ]]; then
        PREEMPTION_EFFECTIVE="$PREEMPT_MODE_EFFECTIVE"
    fi
    effective_numa_balancing="$NUMA_BALANCING"
    if [[ "$effective_numa_balancing" == keep ]]; then
        effective_numa_balancing="$NUMA_BALANCING_MODE_EFFECTIVE"
    fi
    if [[ "$effective_numa_balancing" == on && "$NUMA_SUPPORT_EFFECTIVE" == off ]]; then
        die "NUMA balancing=on conflicts with NUMA_SUPPORT=off"
    fi
    if [[ "$PREEMPTION_EFFECTIVE" == rt ]]; then
        if [[ "$THP" != keep && "$THP" != off ]]; then
            die "PREEMPTION=rt conflicts with THP=$THP"
        fi
        if [[ "$effective_numa_balancing" == on ]]; then
            die "PREEMPTION=rt conflicts with NUMA balancing=on"
        fi
    fi
    SCHED_CACHE="${SCHED_CACHE@L}"
    case "$SCHED_CACHE" in
        none | on | off) ;;
        *) die "Invalid SCHED_CACHE: $SCHED_CACHE (use none, on, off)" ;;
    esac
    validate_enum KERNEL_COMPRESSION 'keep|gzip|bzip2|lzma|xz|lzo|lz4|zstd'
    FIRMWARE_COMPRESSION="${FIRMWARE_COMPRESSION@L}"
    case "$FIRMWARE_COMPRESSION" in
        keep | on | off) ;;
        *) die "Invalid FIRMWARE_COMPRESSION: $FIRMWARE_COMPRESSION (use keep, on, off)" ;;
    esac
    if [[ "$INITRD_COMPRESSION" != keep && "$INITRD_SUPPORT_EFFECTIVE" == off ]]; then
        die "INITRD_COMPRESSION conflicts with INITRD_SUPPORT=off"
    fi
}

capture_protected_values() {
    local sym
    _load_symbol_cache
    for sym in "${!_PROTECTED_CONFIG_SYMBOL_MAP[@]}"; do
        _PROTECTED_ORIGINAL_VALUES["$sym"]="${_SYMBOL_VALUE_CACHE[$sym]:-__absent__}"
    done
}

verify_config_result() {
    local sym actual expected issue hint
    local failures=0
    _load_symbol_cache
    for issue in "${_UNSUPPORTED_REQUESTS[@]}"; do
        echo "Unmet request: $issue" >&2
        failures=$((failures + 1))
    done
    for sym in "${!_REQUESTED_VALUES[@]}"; do
        expected="${_REQUESTED_VALUES[$sym]}"
        actual="${_SYMBOL_VALUE_CACHE[$sym]:-n}"
        if [[ "$expected" != "$actual" ]]; then
            if [[ "$expected" == n ]]; then
                hint="$(describe_active_selectors "$sym")"
            else
                hint="$(describe_unmet_dependencies "$sym")"
            fi
            echo "Unmet request: CONFIG_$sym requested=$expected final=$actual (check Kconfig dependencies/choices${hint:+; $hint})" >&2
            failures=$((failures + 1))
        fi
    done
    for sym in "${!_PROTECTED_ORIGINAL_VALUES[@]}"; do
        expected="${_PROTECTED_ORIGINAL_VALUES[$sym]}"
        actual="${_SYMBOL_VALUE_CACHE[$sym]:-__absent__}"
        # A disabled symbol whose prompt disappears after olddefconfig (or the reverse) is
        # unchanged: "# CONFIG_X is not set" and an absent line both mean n.
        if [[ "${expected/__absent__/n}" != "${actual/__absent__/n}" ]]; then
            echo "Protected symbol changed: CONFIG_$sym before=$expected final=$actual" >&2
            failures=$((failures + 1))
        fi
    done
    if ((failures > 0)); then
        if is_enabled "$STRICT"; then
            die "Strict validation failed ($failures issues); original config was not modified"
        fi
        echo "Validation: $failures unmet requests/protected changes; use --strict to reject them." >&2
    else
        echo "==> Validation passed: ${#_REQUESTED_VALUES[@]} requested CONFIG values are effective"
    fi
}

if is_enabled "$AUDIT_KCONFIG"; then
    command -v python3 >/dev/null || die "Kconfig audit requires Python 3.11+"
    audit_tree="${KSRCDIR:-${positionals[0]:-$(detect_default_ksrcdir)}}"
    audit_args=(--kernel-srcdir "$audit_tree" --arch "${ARCH:-$(uname -m)}")
    if [[ -n "${CONFIG_FILE:-${positionals[1]:-}}" ]]; then
        audit_args+=(--config-file "${CONFIG_FILE:-${positionals[1]}}")
    fi
    python3 -B "$SCRIPT_DIR/lib/kconfig_audit.py" "${audit_args[@]}"
    exit 0
fi

prepare_paths
apply_native_arch_defaults
validate_tunables
load_protected_config_symbols
prepare_initramfs_check
if is_enabled "$CHECK"; then
    verify_initramfs_result
    echo "Check passed: inputs and kernel tree prerequisites are valid. No files were modified."
    exit 0
fi
load_defined_symbols
load_kconfig_metadata
capture_protected_values
prepare_transaction
load_baseline_module_symbols
is_symbol_enabled_now BLK_DEV_INITRD && _BASELINE_INITRD=1

if is_enabled "$ALL_OPTIMIZATIONS"; then
    echo
    echo "==> Applying compression optimization preset"
    optimize_compression
fi

if is_enabled "$PRUNE_SANITIZERS"; then
    echo
    echo "==> Disabling sanitizers"

    disable_if_present \
        KASAN \
        KASAN_GENERIC \
        KASAN_HW_TAGS \
        KASAN_SW_TAGS \
        KCOV \
        KCSAN \
        DEBUG_KMEMLEAK \
        MEMTEST \
        UBSAN \
        UBSAN_BOUNDS \
        UBSAN_LOCAL_BOUNDS \
        UBSAN_TRAP
fi

if is_enabled "$PRUNE_COVERAGE"; then
    echo
    echo "==> Disabling coverage and profiling"

    disable_discovered_and_fixed_symbols \
        discover_coverage_kconfig_symbols \
        GCOV_KERNEL \
        GCOV_PROFILE_ALL
fi

if is_enabled "$PRUNE_FAULT_INJECTION"; then
    echo
    echo "==> Disabling fault injection"

    disable_discovered_and_fixed_symbols \
        discover_fault_injection_kconfig_symbols \
        FAILSLAB \
        FAIL_FUTEX \
        FAIL_IO_TIMEOUT \
        FAIL_MAKE_REQUEST \
        FAIL_PAGE_ALLOC \
        FAULT_INJECTION \
        FAULT_INJECTION_DEBUG_FS
fi

if is_enabled "$PRUNE_DANGEROUS"; then
    echo
    echo "==> Disabling dangerous/unsafe options and reviewed non-production features"

    disable_discovered_and_fixed_symbols \
        discover_dangerous_kconfig_symbols \
        ADFS_FS_RW \
        CXL_MEM_RAW_COMMANDS \
        DRM_FBDEV_LEAK_PHYS_SMEM \
        FB_VIA_DIRECT_PROCFS \
        MEMSTICK_UNSAFE_RESUME \
        MICROCODE_LATE_LOADING \
        MODULE_FORCE_LOAD \
        MODULE_FORCE_UNLOAD \
        MMC_TEST \
        IOMMUFD_TEST \
        I2C_AT91_SLAVE_EXPERIMENTAL \
        MTD_TESTS \
        NFSD_FLEXFILELAYOUT \
        SPI_INTEL_PLATFORM \
        UFS_FS_WRITE \
        USB4_DEBUGFS_MARGINING \
        USB4_DEBUGFS_WRITE
fi

if is_enabled "$PRUNE_SELFTEST"; then
    echo
    echo "==> Disabling selftest symbols"

    disable_discovered_and_fixed_symbols \
        discover_selftest_kconfig_symbols \
        CORESIGHT \
        CRYPTO_BENCHMARK \
        HVC_UDBG \
        IOMMUFD_TEST \
        MMC_TEST \
        NFSD_FLEXFILELAYOUT \
        KDB \
        KGDB \
        KGDB_KDB \
        KGDB_TESTS \
        KUNIT \
        KUNIT_ALL_TESTS \
        KUNIT_TEST \
        IO_URING_MOCK_FILE \
        LKDTM \
        RUNTIME_TESTING_MENU \
        TEST_KSTRTOX \
        TEST_LIST_SORT
fi

if is_enabled "$PRUNE_OBSERVABILITY"; then
    echo
    echo "==> Aggressive mode: disabling tracing/observability"
    echo "    (this can affect perf/ftrace/bpftrace and similar tools)"

    disable_if_present \
        DYNAMIC_FTRACE \
        BLK_DEV_IO_TRACE \
        DEBUG_FS \
        FTRACE \
        FUNCTION_GRAPH_TRACER \
        FUNCTION_TRACER \
        HIST_TRIGGERS \
        IRQSOFF_TRACER \
        KPROBE_EVENTS \
        MAGIC_SYSRQ \
        PREEMPT_TRACER \
        PROFILE_ALL_BRANCHES \
        SCHED_TRACER \
        STACK_TRACER \
        TRACEPOINTS \
        TRACING \
        UPROBE_EVENTS
fi

if is_enabled "$PRUNE_LEGACY"; then
    echo
    echo "==> Disabling legacy/obsolete interfaces"
    echo "    (optional block; review compatibility before using it in production)"

    # Remove https://git.kernel.org/pub/scm/linux/kernel/git/netdev/net-next.git/commit/?id=d6e0f04bf22d9b25b530c5e04f82664eac942719 UPP-LITE

    # Version notes (kept for 6.12 LTS; missing symbols are skipped by have_symbol):
    #   NF_CT_PROTO_UDPLITE -> removed in 7.1+
    #   USELIB              -> removed in 6.15
    disable_discovered_and_fixed_symbols \
        discover_legacy_kconfig_symbols \
        BLK_DEV_FD \
        COMPAT_BRK \
        FAST_SYSCALL_XTENSA \
        FAST_SYSCALL_SPILL_REGISTERS \
        GPIO_SYSFS \
        GPIO_CDEV_V1 \
        LEGACY_PTYS \
        NF_CT_PROTO_UDPLITE \
        NO_HZ \
        PARPORT \
        PROVE_RCU \
        S390_HYPFS_FS \
        SGETMASK_SYSCALL \
        SND_HDA_CTL_DEV_ID \
        SYSFS_DEPRECATED \
        SYSFS_DEPRECATED_V2 \
        SYSFS_SYSCALL \
        UID16 \
        USELIB

    prune_deprecated_aliases
    migrate_sysfb_simplefb
    if is_symbol_enabled_now SGETMASK_SYSCALL && ! is_symbol_enabled_now EXPERT; then
        echo "Retaining CONFIG_SGETMASK_SYSCALL: its prompt requires CONFIG_EXPERT=y; EXPERT was not changed"
    fi
fi

# optional: BPF/observability
if is_enabled "$PRUNE_BPF"; then
    echo
    echo "==> Disabling BPF features"
    disable_if_present DEBUG_INFO_BTF KPROBES
fi

# optional: 32-bit compat
if is_enabled "$PRUNE_COMPAT32"; then
    echo
    echo "==> Disabling COMPATIBILITY 32BIT support"
    disable_if_present IA32_EMULATION
fi

if is_enabled "$PRUNE_DEBUG_TRACE"; then
    echo
    echo "==> Disabling debug/trace symbols"

    # Fixed entries cover symbols whose Kconfig prompt does not mention debugging
    # or that live in Kconfig.* files outside the menu context (KFENCE, stats).
    # SCHED_DEBUG exists up to 6.14 only (always-on since 6.15).
    disable_discovered_and_fixed_symbols \
        discover_debug_trace_kconfig_symbols \
        BOOTPARAM_HARDLOCKUP_PANIC \
        BOOTPARAM_HUNG_TASK_PANIC \
        BOOTPARAM_SOFTLOCKUP_PANIC \
        CONTEXT_TRACKING_USER_FORCE \
        DAMON_DEBUG_SANITY \
        DEBUG_ATOMIC_SLEEP \
        DEBUG_INFO_DWARF_TOOLCHAIN_DEFAULT \
        DEBUG_INFO_REDUCED \
        DEBUG_IRQFLAGS \
        DEBUG_KERNEL \
        DEBUG_LIST \
        DEBUG_LOCK_ALLOC \
        DEBUG_MEMORY_INIT \
        DEBUG_MUTEXES \
        DEBUG_NOTIFIERS \
        DEBUG_OBJECTS \
        DEBUG_OBJECTS_FREE \
        DEBUG_OBJECTS_RCU_HEAD \
        DEBUG_OBJECTS_SELFTEST \
        DEBUG_OBJECTS_TIMERS \
        DEBUG_OBJECTS_WORK \
        DEBUG_PAGEALLOC \
        DEBUG_PER_CPU_MAPS \
        DEBUG_PLIST \
        DEBUG_PREEMPT \
        DEBUG_RT_MUTEXES \
        DEBUG_RWSEMS \
        DEBUG_SG \
        DEBUG_SPINLOCK \
        DEBUG_VIRTUAL \
        DEBUG_VM \
        DEBUG_VM_PGFLAGS \
        DEBUG_WW_MUTEX_SLOWPATH \
        DETECT_HUNG_TASK \
        DM_DEBUG_BLOCK_MANAGER_LOCKING \
        DYNAMIC_DEBUG \
        GDB_SCRIPTS \
        HARDLOCKUP_DETECTOR \
        KFENCE \
        LATENCYTOP \
        LOCKDEP \
        LOCKUP_DETECTOR \
        LOCK_STAT \
        PAGE_EXTENSION \
        PAGE_OWNER \
        PAGE_POISONING \
        PROVE_LOCKING \
        RSEQ_STATS \
        SCHEDSTATS \
        SCHED_DEBUG \
        SLUB_DEBUG \
        SLUB_DEBUG_ON \
        SLUB_STATS \
        ZRAM_MEMORY_TRACKING \
        SOFTLOCKUP_DETECTOR \
        ZSMALLOC_STAT
fi

# Debug information choice depends on DEBUG_KERNEL. Run after PRUNE_DEBUG_TRACE
# so it only selects DEBUG_INFO_NONE when DEBUG_KERNEL remains enabled (e.g.
# selected by EXPERT, protected, or only pruning coverage).
if is_enabled "$PRUNE_DEBUG_TRACE" || is_enabled "$PRUNE_COVERAGE"; then
    if have_symbol DEBUG_INFO_NONE && is_symbol_enabled_now DEBUG_KERNEL \
        && ! { is_protected_config_symbol DEBUG_INFO_DWARF_TOOLCHAIN_DEFAULT && is_symbol_enabled_now DEBUG_INFO_DWARF_TOOLCHAIN_DEFAULT; } \
        && ! { is_protected_config_symbol DEBUG_INFO_DWARF4 && is_symbol_enabled_now DEBUG_INFO_DWARF4; } \
        && ! { is_protected_config_symbol DEBUG_INFO_DWARF5 && is_symbol_enabled_now DEBUG_INFO_DWARF5; }; then
        echo "Selecting: CONFIG_DEBUG_INFO_NONE"
        select_if_present DEBUG_INFO_NONE DEBUG_INFO_DWARF_TOOLCHAIN_DEFAULT DEBUG_INFO_DWARF4 DEBUG_INFO_DWARF5
    fi
fi

# Branch Profiling lives inside `if FTRACE`. Run after PRUNE_OBSERVABILITY and
# PRUNE_DEBUG_TRACE so BRANCH_PROFILE_NONE is only selected when FTRACE remains
# enabled (e.g. protected or only pruning coverage).
if is_enabled "$PRUNE_COVERAGE" || is_enabled "$PRUNE_OBSERVABILITY" || is_enabled "$PRUNE_DEBUG_TRACE"; then
    if is_symbol_enabled_now FTRACE \
        && [[ "${_EXPLICIT_SYMBOL_VALUES[FTRACE]:-}" != n ]] \
        && ! { is_protected_config_symbol PROFILE_ANNOTATED_BRANCHES && is_symbol_enabled_now PROFILE_ANNOTATED_BRANCHES; } \
        && ! { is_protected_config_symbol PROFILE_ALL_BRANCHES && is_symbol_enabled_now PROFILE_ALL_BRANCHES; }; then
        select_if_present BRANCH_PROFILE_NONE PROFILE_ANNOTATED_BRANCHES PROFILE_ALL_BRANCHES
    fi
fi

if is_enabled "$PRUNE_RUNTIME_VERIFICATION" || is_enabled "$PRUNE_OBSERVABILITY" || is_enabled "$PRUNE_DEBUG_TRACE"; then
    echo
    echo "==> Disabling Runtime Verification and its dependent monitors"
    disable_if_present RV
fi

if is_enabled "$PRUNE_HARDENING"; then
    echo
    echo "==> Disabling hardening/mitigation symbols"
    echo "    (this reduces kernel security hardening)"

    # Fixed entries: allocator/page randomization and page-table checking cost
    # runtime but their prompts do not say "hardening", so pattern discovery misses them.
    # RANDOM_KMALLOC_CACHES is the 6.12-7.0 name of KMALLOC_PARTITION_* (7.2+).
    disable_discovered_and_fixed_symbols \
        discover_hardening_kconfig_symbols \
        KMALLOC_PARTITION_CACHES \
        KMALLOC_PARTITION_RANDOM \
        KMALLOC_PARTITION_TYPED \
        PAGE_TABLE_CHECK \
        PAGE_TABLE_CHECK_ENFORCED \
        RANDOMIZE_KSTACK_OFFSET_DEFAULT \
        RANDOM_KMALLOC_CACHES \
        SHUFFLE_PAGE_ALLOCATOR \
        SLAB_FREELIST_HARDENED \
        SLAB_FREELIST_RANDOM

    # Select the disabled choice members explicitly so olddefconfig does not
    # fall back to INIT_STACK_ALL_ZERO (default when the compiler supports it)
    # unless a sibling choice member was protected at y.
    if have_symbol INIT_STACK_NONE \
        && ! { is_protected_config_symbol INIT_STACK_ALL_ZERO && is_symbol_enabled_now INIT_STACK_ALL_ZERO; } \
        && ! { is_protected_config_symbol INIT_STACK_ALL_PATTERN && is_symbol_enabled_now INIT_STACK_ALL_PATTERN; }; then
        enable_if_present INIT_STACK_NONE
    fi
    if have_symbol RANDSTRUCT_NONE \
        && ! { is_protected_config_symbol RANDSTRUCT_FULL && is_symbol_enabled_now RANDSTRUCT_FULL; } \
        && ! { is_protected_config_symbol RANDSTRUCT_PERFORMANCE && is_symbol_enabled_now RANDSTRUCT_PERFORMANCE; }; then
        enable_if_present RANDSTRUCT_NONE
    fi
fi

invalidate_symbol_cache

configure_optimization_profile "$OPTIMIZATION_PROFILE_EFFECTIVE"

if [[ "$PREEMPTION" == keep && "$PREEMPT_MODE_EFFECTIVE" != auto ]]; then
    configure_explicit_preempt_mode "$PREEMPT_MODE_EFFECTIVE"
fi

if [[ "$TIMER_HZ_EFFECTIVE" != "auto" ]]; then
    configure_explicit_timer_hz "$TIMER_HZ_EFFECTIVE"
fi

if [[ "$SCHED_CACHE" == none ]]; then
    configure_sched_cache_mode "$SCHED_CACHE_MODE_EFFECTIVE" "$OPTIMIZATION_PROFILE_EFFECTIVE"
fi
if [[ "$LRU_GEN" == keep ]]; then
    configure_mglru_mode "$MGLRU_MODE_EFFECTIVE" "$OPTIMIZATION_PROFILE_EFFECTIVE"
fi
if [[ "$NUMA_BALANCING" == keep ]]; then
    configure_explicit_numa_balancing_mode "$NUMA_BALANCING_MODE_EFFECTIVE"
fi

CPU_VENDOR_EFFECTIVE="$(resolve_cpu_vendor_filter)"
if [[ "$CPU_VENDOR_EFFECTIVE" != "none" ]]; then
    echo

    if ! is_x86_config; then
        echo "==> Skipping CPU_VENDOR_FILTER: .config is not x86"
    elif [[ "$CPU_VENDOR_EFFECTIVE" == "unknown" ]]; then
        echo "==> Could not detect local CPU vendor; use CPU_VENDOR_FILTER=amd or intel"
    else
        if [[ "$CPU_VENDOR_EFFECTIVE" == "amd" ]]; then
            CPU_VENDOR_TO_DISABLE="intel"
        else
            CPU_VENDOR_TO_DISABLE="amd"
        fi

        echo "==> Adjusting x86 options for ${CPU_VENDOR_EFFECTIVE@U} CPU"
        echo "    (disabling ${CPU_VENDOR_TO_DISABLE@U}-specific symbols)"

        # CPU_SUP_* only get a prompt under PROCESSOR_SELECT, which itself
        # needs EXPERT. Without that, olddefconfig forces them back to y and
        # SCHED_MC_PRIO re-selects the other vendor's pstate driver.
        ((_SYMBOL_CACHE_LOADED)) || _load_symbol_cache
        can_prune_cpu_sup=false
        if [[ "${_SYMBOL_VALUE_CACHE[EXPERT]:-n}" == "y" ]] && have_symbol PROCESSOR_SELECT; then
            enable_if_present PROCESSOR_SELECT
            can_prune_cpu_sup=true
        else
            echo "    (CONFIG_EXPERT is off: CPU_SUP_* vendor support and the ${CPU_VENDOR_TO_DISABLE@U} pstate driver stay as-is)"
        fi

        mapfile -t cpu_vendor_syms < <(discover_vendor_kconfig_symbols "$CPU_VENDOR_TO_DISABLE")
        if ! is_enabled "$can_prune_cpu_sup"; then
            cpu_vendor_syms_filtered=()
            for cpu_vendor_sym in "${cpu_vendor_syms[@]}"; do
                case "$cpu_vendor_sym" in
                    CPU_SUP_* | X86_INTEL_PSTATE | X86_AMD_PSTATE) ;;
                    *) cpu_vendor_syms_filtered+=("$cpu_vendor_sym") ;;
                esac
            done
            cpu_vendor_syms=("${cpu_vendor_syms_filtered[@]}")
        fi

        if ((${#cpu_vendor_syms[@]} > 0)); then
            disable_if_present "${cpu_vendor_syms[@]}"
        fi

        # keep the vendor's own cpufreq driver (amd-pstate / intel_pstate)
        if [[ "$CPU_VENDOR_EFFECTIVE" == "amd" ]]; then
            enable_if_present X86_AMD_PSTATE
        else
            enable_if_present X86_INTEL_PSTATE
            # drivers/idle/Kconfig: intel_idle uses native Intel C-state tables
            # (lower wakeup latency and deeper package C-states than acpi_idle,
            # falling back to acpi_idle on unsupported CPUs).
            if [[ "${_EXPLICIT_SYMBOL_VALUES[INTEL_IDLE]:-}" != n ]] \
                && kconfig_depends_met INTEL_IDLE; then
                enable_if_present INTEL_IDLE
            fi
        fi
        # acpi-cpufreq is the fallback when the pstate driver refuses to load
        # (no CPPC/HWP, firmware settings): without it the host has no cpufreq
        # driver at all. It is a late_initcall, so the pstate driver binds first.
        enable_if_present X86_ACPI_CPUFREQ
    fi
fi

if [[ "$NATIVE_CPU_EFFECTIVE" == on || "$NATIVE_CPU_EFFECTIVE" == off ]]; then
    configure_native_cpu_profile "$NATIVE_CPU_EFFECTIVE"
fi

VIDEO_SUPPORT_EFFECTIVE="$(resolve_video_support)"
if [[ "$VIDEO_SUPPORT_EFFECTIVE" != "none" ]]; then
    if [[ "$VIDEO_SUPPORT_EFFECTIVE" == "unknown" ]]; then
        echo
        echo "==> Could not detect local video stack; use VIDEO_SUPPORT=amd, intel, nvidia, or nouveau"
    elif [[ "$VIDEO_SUPPORT_EFFECTIVE" == "multiple" ]]; then
        echo
        echo "==> Multiple local video stacks detected; use VIDEO_SUPPORT=amd, intel, nvidia, or nouveau"
    else
        configure_video_support_profile "$VIDEO_SUPPORT_EFFECTIVE"
    fi
fi

configure_xfs_feature_support

if [[ "$UEFI_SUPPORT_EFFECTIVE" != "none" ]]; then
    configure_uefi_support_profile "$UEFI_SUPPORT_EFFECTIVE"
fi

if [[ "$INITRD_SUPPORT_EFFECTIVE" != "none" ]]; then
    if [[ "$INITRD_SUPPORT_EFFECTIVE" == "unknown" ]]; then
        echo
        echo "==> Could not detect current initrd usage; use INITRD_SUPPORT=on or off"
    else
        configure_initrd_support_profile "$INITRD_SUPPORT_EFFECTIVE"
    fi
fi

if [[ "$TPM_RESOLVED" != "none" ]]; then
    TPM_MODE="$TPM_RESOLVED"
    TPM_IS_AUTO=0

    if [[ "$TPM_MODE" != "on" && "$TPM_MODE" != "off" ]]; then
        # auto-detected: TPM_RESOLVED contains version strings (1.2, 2.0, unknown)
        # reuse them directly instead of calling detect_host_tpm_versions again
        TPM_HOST_VERSIONS="$TPM_RESOLVED"
        TPM_MODE="on"
        TPM_IS_AUTO=1
    else
        # explicit on/off: detect versions for informational logging
        TPM_HOST_VERSIONS="$(detect_host_tpm_versions)"
    fi

    if [[ "$TPM_HOST_VERSIONS" != "none" ]]; then
        mapfile -t TPM_EFFECTIVE <<<"$TPM_HOST_VERSIONS"
        configure_tpm_support_profile "$TPM_MODE" "$TPM_IS_AUTO" "${TPM_EFFECTIVE[@]}"
    else
        configure_tpm_support_profile "$TPM_MODE" "$TPM_IS_AUTO"
    fi
fi

if [[ "$DMA_ENGINE_SUPPORT_EFFECTIVE" != "none" ]]; then
    configure_dma_engine_support_profile "$DMA_ENGINE_SUPPORT_EFFECTIVE"
fi

if [[ "$IOMMU_SUPPORT_EFFECTIVE" != "none" ]]; then
    if ! is_x86_config; then
        echo
        echo "==> Skipping IOMMU_SUPPORT: .config is not x86"
    else
        IOMMU_CPU_VENDOR="$(resolve_cpu_vendor_or_detect)"
        configure_iommu_support_profile "$IOMMU_SUPPORT_EFFECTIVE" "$IOMMU_CPU_VENDOR"
    fi
fi

if [[ "$NUMA_SUPPORT_EFFECTIVE" != "none" ]]; then
    configure_numa_support_profile "$NUMA_SUPPORT_EFFECTIVE"
fi

if [[ "$NR_CPUS_EFFECTIVE" != "none" ]]; then
    if [[ "$NR_CPUS_EFFECTIVE" == "unknown" ]]; then
        echo
        echo "==> Could not detect host CPU count; use NR_CPUS=<number>"
    else
        configure_nr_cpus_profile "$NR_CPUS_EFFECTIVE"
    fi
fi

if [[ "$HOST_TYPE_EFFECTIVE" != "none" ]]; then
    if [[ "$HOST_TYPE_EFFECTIVE" == "unknown" ]]; then
        echo
        echo "==> Could not detect host type; use HOST_TYPE=baremetal, qemu, vmware, hyperv, or virtualbox"
    else
        configure_host_type_profile "$HOST_TYPE_EFFECTIVE"
    fi
fi

if [[ "$NATIVE_CPU_EFFECTIVE" != auto && "$NATIVE_CPU_EFFECTIVE" != on ]] \
    && { [[ "$OPTIMIZATION_PROFILE_EFFECTIVE" != "none" ]] \
        || [[ "$HOST_TYPE_EFFECTIVE" =~ ^(qemu|vmware|hyperv|virtualbox)$ ]]; }; then
    configure_x86_x2apic
fi

if [[ "$PLATFORM_DRIVERS_EFFECTIVE" == "auto" ]] \
    && { ! is_enabled "$NATIVE_ARCH" || [[ -v _USER_TUNABLES[PLATFORM_DRIVERS] ]]; }; then
    configure_platform_drivers_profile
fi

# Uncommon or legacy network protocols for a general-purpose server
if is_enabled "$PRUNE_UNUSED_NET"; then
    echo
    echo "==> Disabling uncommon/legacy network protocols"
    # Version notes: IP_DCCP removed in 6.16; ATALK, CAIF removed in 7.1+.
    disable_unless_selected \
        6LOWPAN \
        AF_RXRPC \
        ATALK \
        ATM \
        BATMAN_ADV \
        CAIF \
        IEEE802154 \
        IP_DCCP \
        L2TP \
        LAPB \
        MAC802154 \
        MPLS \
        PHONET \
        RDS \
        TIPC \
        X25
fi

# Old / obsolete hardware
if is_enabled "$PRUNE_OLD_HW"; then
    echo
    echo "==> Disabling legacy or uncommon hardware"
    disable_unless_selected \
        BLK_DEV_FD \
        FIREWIRE \
        GAMEPORT \
        GAMEPORT_NS558 \
        PARPORT \
        PCCARD \
        PCMCIA \
        PNPBIOS \
        PPDEV \
        SND_FIREWIRE
fi

if is_enabled "$PRUNE_X86_OLD_PLATFORMS"; then
    echo
    echo "==> Disabling special/old x86 platforms"
    # X86_RDC321X removed in 7.1+.
    disable_unless_selected \
        X86_EXTENDED_PLATFORM \
        X86_GOLDFISH \
        X86_INTEL_CE \
        X86_INTEL_MID \
        X86_INTEL_QUARK \
        X86_NUMACHIP \
        X86_RDC321X \
        X86_UV \
        X86_VSMP
fi

if is_enabled "$PRUNE_LEGACY_ATA"; then
    echo
    echo "==> Disabling legacy ATA/PATA support"
    disable_unless_selected ATA_SFF
fi

# Insecure or legacy protocols/compat
if is_enabled "$PRUNE_INSECURE"; then
    echo
    echo "==> Disabling legacy or less secure protocols/compat"
    disable_unless_selected \
        CIFS_ALLOW_INSECURE_LEGACY \
        NFS_V2 \
        NFSD_V2
fi

# Radio / proximity / IoT features usually unnecessary on servers
if is_enabled "$PRUNE_RADIOS"; then
    echo
    echo "==> Disabling unused radio and proximity protocols"
    # HAMRADIO removed in 7.1+.
    disable_unless_selected \
        NFC \
        IEEE802154 \
        6LOWPAN \
        HAMRADIO
fi

# FireWire / USB4-Thunderbolt / gadget debug
if is_enabled "$PRUNE_DMA_ATTACK_SURFACE"; then
    echo
    echo "==> Disabling buses and features with extra physical attack surface"
    disable_unless_selected \
        FIREWIRE \
        FIREWIRE_OHCI \
        FIREWIRE_SBP2 \
        FIREWIRE_NET \
        USB4_DEBUGFS_WRITE \
        USB4_DEBUGFS_MARGINING \
        USB4_DMA_TEST \
        USB_GADGETFS
fi

invalidate_symbol_cache

if [[ "$APPLICATIONS_RESOLVED" != "none" ]]; then
    mapfile -t APPLICATIONS_EFFECTIVE <<<"$APPLICATIONS_RESOLVED"
    configure_application_profiles "${APPLICATIONS_EFFECTIVE[@]}"
fi

configure_explicit_controls
configure_extended_controls
configure_intel_idxd
configure_ipmi_ssif
configure_symbol_overrides
configure_hugetlb_vmemmap_default

if is_enabled "$NATIVE_ARCH"; then
    configure_native_arch
fi

if [[ "$NATIVE_CPU_EFFECTIVE" == auto || "$NATIVE_CPU_EFFECTIVE" == on ]]; then
    configure_native_acceleration
fi

if [[ "$OPTIMIZATION_PROFILE_EFFECTIVE" == server ]]; then
    configure_server_memory_error_handlers
fi
configure_memory_ecc_policy
configure_serial_support

# Cgroup utilization hints need both the CPU controller and per-task uclamp.
# Apply this after overrides so --uclamp=off and disabled parents still win.
if [[ "$OPTIMIZATION_PROFILE_EFFECTIVE" == desktop || "$UCLAMP" == on ]] \
    && [[ "${_EXPLICIT_SYMBOL_VALUES[UCLAMP_TASK_GROUP]:-}" != n ]] \
    && is_symbol_enabled_now CGROUPS \
    && kconfig_depends_met UCLAMP_TASK \
    && kconfig_depends_met UCLAMP_TASK_GROUP; then
    enable_if_present UCLAMP_TASK_GROUP
fi

if [[ "$OPTIMIZATION_PROFILE_EFFECTIVE" == realtime ]]; then
    # Resolve derived PREEMPT_RCU/TREE_RCU after all preemption/tick overrides.
    # Full-preemption fallback without RCU_EXPERT cannot provide RCU_BOOST;
    # idle/periodic ticks without RCU_EXPERT also remove callback offloading.
    echo
    echo "==> Configuring RCU for the final realtime scheduler settings"
    refresh_config_visibility
    for rcu_sym in RCU_NOCB_CPU RCU_BOOST RCU_NOCB_CPU_CB_BOOST; do
        if [[ "${_EXPLICIT_SYMBOL_VALUES[$rcu_sym]:-}" != n ]] && kconfig_depends_met "$rcu_sym"; then
            enable_if_present "$rcu_sym"
        fi
    done
fi

if is_enabled "$PRUNE_UNUSED_MODULES"; then
    probe_and_prune_unused_module_symbols
fi

echo
echo "==> Running olddefconfig to normalize dependencies"
echo "    (note: Kconfig 'select' statements may re-enable symbols that were disabled above)"
make KCONFIG_CONFIG="$CONFIG_FILE" olddefconfig >/dev/null
verify_config_result
verify_initramfs_result
warn_ignored_bootloader_images

echo "Scheduler capabilities for the next build: UCLAMP_TASK=${_SYMBOL_VALUE_CACHE[UCLAMP_TASK]:-n}, UCLAMP_TASK_GROUP=${_SYMBOL_VALUE_CACHE[UCLAMP_TASK_GROUP]:-n}, SCHED_AUTOGROUP=${_SYMBOL_VALUE_CACHE[SCHED_AUTOGROUP]:-n}"
echo "These capabilities do not establish a measured performance improvement."

echo
if is_enabled "$DRY_RUN"; then
    echo "==> Dry-run changes for $ORIGINAL_CONFIG_FILE"
    show_config_changes "$ORIGINAL_CONFIG_FILE" "$CONFIG_FILE"
    echo
    echo "Dry-run complete. Original config was not modified; active module probes were skipped."
else
    commit_transaction
fi
