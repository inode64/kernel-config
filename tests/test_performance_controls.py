"""Scheduler, profile and vendor-filter regressions on a fixture tree driven by the real make."""

import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

from script import SCRIPT, kernel_config
from test_kernel_config import CONFIG_TOOL

PROFILES = SCRIPT.parent / "profiles"

MAKEFILE = r"""kernelversion:
	@echo 7.2.0-test

scripts:
	@:

olddefconfig:
	@if [ "$${FORCE_SCHED_CACHE:-}" = y ]; then scripts/config --file "$$KCONFIG_CONFIG" --enable SCHED_CACHE; fi
	@for sym in $${DROP_SYMBOLS:-}; do \
		sed -i -e "/^CONFIG_$$sym=/d" -e "/^# CONFIG_$$sym is not set$$/d" "$$KCONFIG_CONFIG"; done
"""

KCONFIG_CPU = """config PROCESSOR_SELECT
	bool "Supported processor vendors" if EXPERT

config CPU_SUP_INTEL
	default y
	bool "Support Intel processors" if PROCESSOR_SELECT

config CPU_SUP_AMD
	default y
	bool "Support AMD processors" if PROCESSOR_SELECT
"""

KCONFIG_CPUFREQ = """config X86_INTEL_PSTATE
	bool "Intel P state control"

config X86_AMD_PSTATE
	bool "AMD Processor P-State driver"

config X86_AMD_PSTATE_DEFAULT_MODE
	int "AMD Processor P-State default mode"
	depends on X86_AMD_PSTATE

config X86_ACPI_CPUFREQ
	tristate "ACPI Processor P-States driver"
"""

# A dependency with a non-vendor "||" alternative is shared: RETBLEED also covers AMD Zen 1/2.
KCONFIG_MITIGATIONS = """config MITIGATION_GDS
	bool "Mitigate Gather Data Sampling"
	depends on CPU_SUP_INTEL

config MITIGATION_RETBLEED
	bool "Mitigate RETBleed hardware bug"
	depends on (CPU_SUP_INTEL && MITIGATION_SPECTRE_V2) || MITIGATION_UNRET_ENTRY || MITIGATION_IBPB_ENTRY
"""

BASELINE = """CONFIG_X86=y
CONFIG_MMU=y
CONFIG_SMP=y
CONFIG_PREEMPT=y
CONFIG_PREEMPT_DYNAMIC=y
# CONFIG_PREEMPT_NONE is not set
# CONFIG_PREEMPT_VOLUNTARY is not set
# CONFIG_PREEMPT_LAZY is not set
# CONFIG_PREEMPT_RT is not set
# CONFIG_HZ_100 is not set
# CONFIG_HZ_250 is not set
# CONFIG_HZ_300 is not set
CONFIG_HZ_1000=y
CONFIG_HZ=1000
CONFIG_SCHED_CACHE=y
# CONFIG_LRU_GEN is not set
# CONFIG_LRU_GEN_ENABLED is not set
CONFIG_LRU_GEN_STATS=y
CONFIG_NUMA=y
# CONFIG_MIGRATION is not set
# CONFIG_NUMA_MIGRATION is not set
# CONFIG_NUMA_BALANCING is not set
# CONFIG_NUMA_BALANCING_DEFAULT_ENABLED is not set
CONFIG_ARCH_PKEY_BITS=4
# CONFIG_SCHED_MC is not set
# CONFIG_CPU_IDLE_GOV_TEO is not set
CONFIG_SLUB_TINY=y
CONFIG_ZSWAP=y
CONFIG_ZSWAP_COMPRESSOR_DEFAULT_LZO=y
# CONFIG_ZSWAP_COMPRESSOR_DEFAULT_LZ4 is not set
# CONFIG_ZSWAP_COMPRESSOR_DEFAULT_ZSTD is not set
CONFIG_VIRT_CPU_ACCOUNTING_GEN=y
# CONFIG_TICK_CPU_ACCOUNTING is not set
# CONFIG_NO_HZ_FULL is not set
# CONFIG_X86_NATIVE_CPU is not set
# CONFIG_MQ_IOSCHED_DEADLINE is not set
# CONFIG_IOSCHED_BFQ is not set
# CONFIG_TCP_CONG_BBR is not set
CONFIG_KFENCE=y
CONFIG_SLAB_FREELIST_RANDOM=y
CONFIG_FIREWIRE=y
CONFIG_FIREWIRE_OHCI=y
CONFIG_NET_SCH_FQ=m
CONFIG_EXPERT=y
# CONFIG_PROCESSOR_SELECT is not set
CONFIG_CPU_SUP_INTEL=y
CONFIG_CPU_SUP_AMD=y
# CONFIG_X86_INTEL_PSTATE is not set
CONFIG_X86_AMD_PSTATE=y
CONFIG_X86_AMD_PSTATE_DEFAULT_MODE=3
# CONFIG_X86_ACPI_CPUFREQ is not set
"""

# Defined in the two Kconfig files above, with their real prompts and dependencies.
VENDOR_SYMBOLS = re.compile(r"PROCESSOR_SELECT|CPU_SUP_|X86_.*PSTATE|X86_ACPI_CPUFREQ")


# Members of a Kconfig choice each. From Linux 6.13 PREEMPT_RT is not one of the models.
CHOICES = (
    re.compile(r"PREEMPT(_NONE|_VOLUNTARY|_LAZY)?"),
    re.compile(r"HZ_\d+"),
    re.compile(r"ZSWAP_COMPRESSOR_DEFAULT_\w+"),
    re.compile(r"(TICK|VIRT)_CPU_ACCOUNTING\w*"),
)


def kconfig_definitions(config):
    """Define every symbol of a .config: the script reads types, prompts and choices from Kconfig."""
    blocks: list[str] = []
    groups: dict[re.Pattern[str], list[str]] = {pattern: [] for pattern in CHOICES}
    for sym, value in re.findall(r"^(?:# )?CONFIG_(\w+)(?:=(.*)| is not set)$", config, re.MULTILINE):
        if not VENDOR_SYMBOLS.match(sym):
            kind = "tristate" if value == "m" else "int" if value.isdigit() else "bool"
            group = next((members for pattern, members in groups.items() if pattern.fullmatch(sym)), blocks)
            group.append(f'config {sym}\n    {kind} "{sym}"\n')
    for members in groups.values():
        blocks += ["choice\n", *members, "endchoice\n"]
    return "".join(blocks)


class PerformanceControlTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="kernel-config-tests-")
        self.addCleanup(temp.cleanup)
        self.tree = Path(temp.name) / "linux"
        self.config = self.tree / ".config"
        for name, content in {
            "Makefile": MAKEFILE,
            "Kconfig": kconfig_definitions(BASELINE) + 'config SCHED_ALT\n    bool "Alternative scheduler"\n',
            "arch/x86/Kconfig.cpu": KCONFIG_CPU,
            "drivers/cpufreq/Kconfig.x86": KCONFIG_CPUFREQ,
            "kernel/Kconfig.preempt": "",
            "scripts/Kconfig.include": "",
            "scripts/config": CONFIG_TOOL,
            ".config": BASELINE,
        }.items():
            path = self.tree / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content)
        (self.tree / "scripts/config").chmod(0o755)
        # Isolate tests from any tuning inherited from the developer's shell.
        inherited = {
            *kernel_config.DEFAULTS,
            "ALL_OPTIMIZATIONS",
            "KSRCDIR",
            "CONFIG_FILE",
            "KBUILD_OUTPUT",
            "KC_HOST_ROOT",
        }
        self.env = {name: value for name, value in os.environ.items() if name not in inherited}
        self.env["INITRAMFS_GENERATOR"] = "none"

    def set_symbol(self, operation, symbol):
        subprocess.run(
            [str(self.tree / "scripts/config"), "--file", str(self.config), operation, symbol], env=self.env, check=True
        )

    def run_script(self, *args, script=SCRIPT, **env):
        return subprocess.run(
            [str(script), *args, str(self.tree), str(self.config)],
            env=self.env | env,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=30,
            check=False,
        )

    def preview(self, *args, script=SCRIPT, **env):
        """Output of a strict dry run that must succeed."""
        result = self.run_script("--dry-run", "--validation-mode", "strict", *args, script=script, **env)
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn("Validation passed:", result.stdout)
        return result.stdout

    def assert_reported(self, output, *expected):
        for text in expected:
            self.assertIn(text, output)

    def test_explicit_controls(self):
        output = self.preview(
            "--preempt-mode",
            "voluntary",
            "--timer-hz",
            "250",
            "--sched-cache-mode",
            "off",
            "--mglru-mode",
            "on",
            "--numa-balancing-mode",
            "on",
        )
        self.assert_reported(
            output,
            "CONFIG_PREEMPT_VOLUNTARY: n -> y",
            "CONFIG_HZ: 1000 -> 250",
            "CONFIG_SCHED_CACHE: y -> n",
            "CONFIG_LRU_GEN: n -> y",
            "CONFIG_LRU_GEN_STATS: y -> n",
            "CONFIG_NUMA_MIGRATION: n -> y",
            "CONFIG_NUMA_BALANCING: n -> y",
        )
        self.assertEqual(self.config.read_text(), BASELINE, "dry-run modified the original config")

    def test_server_profile(self):
        self.set_symbol("--disable", "SCHED_CACHE")
        self.set_symbol("--enable", "SCHED_ALT")
        output = self.preview("--optimization-profile", "server")
        self.assert_reported(
            output,
            "CONFIG_HZ_100: n -> y",
            "CONFIG_PREEMPT_NONE: n -> y",
            "CONFIG_SCHED_CACHE: n -> y",
            "CONFIG_SCHED_ALT: y -> n",
            "CONFIG_LRU_GEN_ENABLED: n -> y",
            "CONFIG_SCHED_MC: n -> y",
            "CONFIG_CPU_IDLE_GOV_TEO: n -> y",
            "CONFIG_SLUB_TINY: y -> n",
            "CONFIG_ZSWAP_COMPRESSOR_DEFAULT_ZSTD: n -> y",
            "CONFIG_ZSWAP_COMPRESSOR_DEFAULT_LZO: y -> n",
            "CONFIG_TICK_CPU_ACCOUNTING: n -> y",
            "CONFIG_VIRT_CPU_ACCOUNTING_GEN: y -> n",
            "CONFIG_MQ_IOSCHED_DEADLINE: n -> y",
            "CONFIG_TCP_CONG_BBR: n -> y",
            "CONFIG_X86_AMD_PSTATE_DEFAULT_MODE: 3 -> 2",
        )
        self.assertNotIn("CONFIG_X86_NATIVE_CPU", output)
        self.assertNotIn("CONFIG_NET_SCH_FQ:", output, "the server profile must keep NET_SCH_FQ=m")

    def test_desktop_profile(self):
        self.assert_reported(
            self.preview("--optimization-profile", "desktop"),
            "CONFIG_ZSWAP_COMPRESSOR_DEFAULT_LZ4: n -> y",
            "CONFIG_IOSCHED_BFQ: n -> y",
            "CONFIG_TICK_CPU_ACCOUNTING: n -> y",
            "CONFIG_CPU_IDLE_GOV_TEO: n -> y",
            "CONFIG_X86_AMD_PSTATE_DEFAULT_MODE: 3 -> 2",
        )

    def test_desktop_example_defaults_to_a_preview_and_accepts_overrides(self):
        desktop = PROFILES / "desktop.py"
        self.assertIn("CONFIG_IOSCHED_BFQ: n -> y", self.preview(script=desktop))
        self.assertEqual(self.config.read_text(), BASELINE)

        result = self.run_script("--timer-hz=500", script=desktop)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Invalid TIMER_HZ", result.stdout)

        result = self.run_script("--dry-run=false", "--applications=none", script=desktop)
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn("CONFIG_IOSCHED_BFQ=y", self.config.read_text())

    def test_server_kvm_host_example(self):
        # Symbols the server profile touches that the shared fixture lacks.
        # MAGIC_SYSRQ off and RCU_NOCB_CPU_DEFAULT_ALL on: a baseline left by an older run.
        extra = (
            "# CONFIG_MAGIC_SYSRQ is not set\nCONFIG_MAGIC_SYSRQ_SERIAL=y\nCONFIG_RCU_NOCB_CPU_DEFAULT_ALL=y\n"
            "CONFIG_MODULES=y\nCONFIG_MODULE_FORCE_LOAD=y\nCONFIG_MODULE_FORCE_UNLOAD=y\n"
            "CONFIG_KERNEL_GZIP=y\n# CONFIG_KERNEL_ZSTD is not set\n"
        )
        for path, content in ((self.config, extra), (self.tree / "Kconfig", kconfig_definitions(extra))):
            with path.open("a") as stream:
                stream.write(content)
        # Run on this host: the auto filters read the local hardware, which is fine for a preview.
        output = self.preview(
            "--prune-insecure",
            "--cpu-vendor-filter=none",
            "--uefi-support=none",
            "--tpm-support=none",
            "--dma-engine-support=none",
            "--iommu-support=none",
            "--numa-support=none",
            script=PROFILES / "server-kvm-host.py",
        )
        self.assert_reported(
            output,
            "CONFIG_ZSWAP_COMPRESSOR_DEFAULT_ZSTD: n -> y",
            "CONFIG_CPU_IDLE_GOV_TEO: n -> y",
            "CONFIG_SLUB_TINY: y -> n",
            "CONFIG_HZ_100: n -> y",
            "CONFIG_KERNEL_ZSTD: n -> y",
            "CONFIG_MODULE_FORCE_LOAD: y -> n",
            "CONFIG_MAGIC_SYSRQ: n -> y",
            "CONFIG_MAGIC_SYSRQ_SERIAL: y -> n",
            "CONFIG_RCU_NOCB_CPU_DEFAULT_ALL: y -> n",
            "CONFIG_X86_AMD_PSTATE_DEFAULT_MODE: 3 -> 2",
        )

    def test_cpu_vendor_filter(self):
        output = self.preview("--cpu-vendor-filter", "intel")
        self.assert_reported(
            output,
            "CONFIG_PROCESSOR_SELECT: n -> y",
            "CONFIG_CPU_SUP_AMD: y -> n",
            "CONFIG_X86_AMD_PSTATE: y -> n",
            "CONFIG_X86_INTEL_PSTATE: n -> y",
            "CONFIG_X86_ACPI_CPUFREQ: n -> y",
        )
        self.assertNotIn(
            "Disabling: CONFIG_X86_AMD_PSTATE_DEFAULT_MODE", output, "int symbols must not be pruned by vendor"
        )
        self.assertNotIn("CONFIG_X86_AMD_PSTATE_DEFAULT_MODE:", output)

    def test_cpu_vendor_filter_without_expert_leaves_hidden_prompts_alone(self):
        self.set_symbol("--disable", "EXPERT")
        output = self.preview("--cpu-vendor-filter", "intel")
        self.assert_reported(output, "CONFIG_EXPERT is off", "CONFIG_X86_INTEL_PSTATE: n -> y")
        self.assertNotIn("CONFIG_CPU_SUP_AMD:", output)
        self.assertNotIn("CONFIG_X86_AMD_PSTATE:", output)

    def test_cpu_vendor_filter_keeps_shared_mitigations(self):
        (self.tree / "arch/x86/Kconfig").write_text(KCONFIG_MITIGATIONS)
        self.set_symbol("--enable", "MITIGATION_GDS")
        self.set_symbol("--enable", "MITIGATION_RETBLEED")
        output = self.preview("--cpu-vendor-filter", "amd")
        self.assertIn("CONFIG_MITIGATION_GDS: y -> n", output)
        self.assertNotIn("CONFIG_MITIGATION_RETBLEED:", output)

    def test_native_cpu(self):
        self.assertIn("CONFIG_X86_NATIVE_CPU: n -> y", self.preview("--native-cpu", "on"))

    def test_native_cpu_on_a_tree_without_the_symbol(self):
        # Kernels before 6.16: an explicit request is reported, auto falls back.
        self.config.write_text(BASELINE.replace("# CONFIG_X86_NATIVE_CPU is not set\n", ""))
        kconfig = self.tree / "Kconfig"
        kconfig.write_text(kconfig.read_text().replace('config X86_NATIVE_CPU\n    bool "X86_NATIVE_CPU"\n', ""))
        self.assertNotIn("X86_NATIVE_CPU", self.config.read_text() + kconfig.read_text())

        result = self.run_script("--dry-run", "--validation-mode", "strict", "--native-cpu", "on")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("requires unavailable CONFIG_X86_NATIVE_CPU", result.stdout)
        self.assertIn("Detecting local hardware acceleration", self.preview("--native-cpu", "auto"))

    def test_hardening_and_debug_pruning(self):
        self.assert_reported(
            self.preview("--prune-hardening", "--prune-debug-trace"),
            "CONFIG_SLAB_FREELIST_RANDOM: y -> n",
            "CONFIG_KFENCE: y -> n",
        )

    def test_missing_symbol_counts_as_disabled(self):
        # FIREWIRE_OHCI becomes invisible once FIREWIRE is off and vanishes from .config.
        self.assert_reported(
            self.preview("--prune-dma-attack-surface", DROP_SYMBOLS="FIREWIRE_OHCI"),
            "CONFIG_FIREWIRE: y -> n",
            "CONFIG_FIREWIRE_OHCI: y -> n",
        )

    def test_strict_validation_failure(self):
        result = self.run_script(
            "--dry-run", "--validation-mode", "strict", "--sched-cache-mode", "off", FORCE_SCHED_CACHE="y"
        )
        self.assertNotEqual(result.returncode, 0)
        self.assert_reported(result.stdout, "CONFIG_SCHED_CACHE requested=n final=y", "Strict validation failed")

    def test_invalid_value(self):
        result = self.run_script("--dry-run", "--timer-hz", "500")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Invalid TIMER_HZ", result.stdout)


if __name__ == "__main__":
    unittest.main()
