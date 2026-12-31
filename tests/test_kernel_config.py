"""End-to-end regressions with isolated config/make tools; never probe real modules."""

import contextlib
import gzip
import io
import lzma
import os
import shutil
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from script import SCRIPT, kernel_config
from test_hardware_detect import memory_table, serial_host
from test_initramfs_check import cpio

CONFIG_TOOL = Path(__file__).with_name("fake_config.py").read_text()
MAKE_TOOL = Path(__file__).with_name("fake_make.py").read_text()


class ScriptTests(unittest.TestCase):
    script = SCRIPT

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="kernel-config-test-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.tree = self.root / "linux fixture"
        (self.tree / "scripts").mkdir(parents=True)
        (self.tree / "kernel").mkdir()
        (self.root / "bin").mkdir()
        (self.root / "tmp").mkdir()
        (self.tree / "Makefile").write_text("# test fixture\n")
        (self.tree / "scripts/Kconfig.include").write_text("")
        (self.tree / "kernel/Kconfig.preempt").write_text("")
        symbols = [
            "SMP",
            "SCHED_CACHE",
            "KASAN",
            "DAMON_DEBUG_SANITY",
            "DEBUG_KERNEL",
            "ARCH_PKEY_BITS",
            "BLK_DEV_INITRD",
            "RD_GZIP",
            "RD_XZ",
            "RD_ZSTD",
            "FW_LOADER_COMPRESS",
            "FW_LOADER_COMPRESS_XZ",
            "FW_LOADER_COMPRESS_ZSTD",
            "ZSWAP",
            "ZSWAP_DEFAULT_ON",
            "CGROUPS",
            "CGROUP_PIDS",
        ]
        (self.tree / "Kconfig").write_text(
            "\n".join(
                f'config {sym}\n\tbool "' + ("Check sanity of DAMON code" if sym == "DAMON_DEBUG_SANITY" else sym) + '"'
                for sym in symbols
            )
        )
        self.add_choice("KERNEL_GZIP", "KERNEL_ZSTD")
        self.add_choice("ZSWAP_COMPRESSOR_DEFAULT_LZO", "ZSWAP_COMPRESSOR_DEFAULT_DEFLATE")
        self.config = self.tree / ".config"
        self.baseline = (
            "CONFIG_SMP=y\nCONFIG_ARCH_PKEY_BITS=4\nCONFIG_KASAN=y\n"
            "CONFIG_DAMON_DEBUG_SANITY=y\nCONFIG_BLK_DEV_INITRD=y\n"
            "CONFIG_RD_GZIP=y\nCONFIG_RD_XZ=y\n# CONFIG_RD_ZSTD is not set\n"
            "CONFIG_KERNEL_GZIP=y\n# CONFIG_KERNEL_ZSTD is not set\n"
            "CONFIG_FW_LOADER_COMPRESS=y\nCONFIG_FW_LOADER_COMPRESS_XZ=y\n"
            "CONFIG_FW_LOADER_COMPRESS_ZSTD=y\n# CONFIG_CGROUPS is not set\n"
        )
        self.config.write_text(self.baseline)
        self.write_tool(self.tree / "scripts/config", CONFIG_TOOL)
        self.write_tool(self.root / "bin/make", MAKE_TOOL)
        self.env = os.environ.copy()
        # Isolate tests from any tuning inherited from the developer's shell.
        for name in kernel_config.DEFAULTS:
            self.env.pop(name, None)
        for name in ("ALL_OPTIMIZATIONS", "KSRCDIR", "CONFIG_FILE", "KBUILD_OUTPUT", "KC_HOST_ROOT"):
            self.env.pop(name, None)
        self.env.update(
            PATH=f"{self.root / 'bin'}:{os.environ['PATH']}",
            TMPDIR=str(self.root / "tmp"),
            MAKE_LOG=str(self.root / "make.log"),
            ORIGINAL_CONFIG=str(self.config),
            INITRAMFS_GENERATOR="none",
        )

    @staticmethod
    def write_tool(path, content):
        path.write_text(content)
        path.chmod(0o755)

    def run_script(self, *args, env=None, source=None):
        result = subprocess.run(
            [str(self.script), str(source or self.tree), *args],
            cwd=self.root,
            env=self.env | (env or {}),
            text=True,
            capture_output=True,
            timeout=30,
            check=False,
        )
        self.assertFalse(list(self.tree.glob(".kernel-config.*")), result.stderr)
        self.assertFalse(list((self.root / "tmp").iterdir()), result.stderr)
        return result

    def assert_success(self, result):
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def assert_untouched(self):
        self.assertEqual(self.config.read_text(), self.baseline)
        self.assertFalse(list(self.tree.glob(".config.bak.*")))

    def add_symbols(self, *symbols, kind=None):
        with (self.tree / "Kconfig").open("a") as stream:
            for sym in symbols:
                sym_kind = kind or ("tristate" if sym == "ZRAM" else "bool")
                stream.write(f'\nconfig {sym}\n\t{sym_kind} "{sym}"\n')

    def add_choice(self, *members):
        kconfig = self.tree / "Kconfig"
        kconfig.write_text(kconfig.read_text() + '\nchoice\n\tprompt "One of them"\n')
        self.add_symbols(*members)
        kconfig.write_text(kconfig.read_text() + "\nendchoice\n")

    @unittest.skipIf(os.geteuid() == 0, "root can write anywhere")
    def test_a_tree_that_make_cannot_write_is_rejected_before_any_change(self):
        # Kconfig would take every failed compiler test for an unsupported option.
        outside = self.root / "outside.config"
        outside.write_text(self.baseline)
        output = self.root / "output"
        output.mkdir()
        self.tree.chmod(0o555)
        self.addCleanup(self.tree.chmod, 0o755)
        for args in ((), ("--dry-run",), ("--check", "--dry-run"), ("--strict",)):
            with self.subTest(args=args):
                result = self.run_script(str(outside), *args)
                self.assertEqual(result.returncode, 1, result.stdout)
                self.assertIn("Kernel build directory must be writable", result.stderr)
                self.assertFalse((self.root / "make.log").exists())
                self.assertEqual(outside.read_text(), self.baseline)
        self.assert_success(self.run_script(str(outside), "--dry-run", env={"KBUILD_OUTPUT": str(output)}))

    def test_a_disk_without_space_stops_the_run_before_make(self):
        # Kconfig would take a compiler test that cannot write for an unsupported option, and then drop the mitigations.
        for args in ((), ("--dry-run",)):
            with self.subTest(args=args):
                result = subprocess.run(
                    ["bash", "-c", 'ulimit -f 512; exec "$@"', "bash", str(self.script), str(self.tree), *args],
                    env=self.env,
                    text=True,
                    capture_output=True,
                    timeout=30,
                    check=False,
                )
                self.assertEqual(result.returncode, 1, result.stdout)
                self.assertIn(f"Error: Cannot write in {self.tree}", result.stderr)
                self.assertFalse((self.root / "make.log").exists())
                self.assert_untouched()

    def test_idxd_auto_distinguishes_negative_incomplete_and_bound_hosts(self):
        self.add_symbols("X86", "MODULES", "DMADEVICES", "INTEL_IOATDMA")
        self.add_symbols("INTEL_IDXD", kind="tristate")
        self.set_baseline_symbols(X86="y", MODULES="y", DMADEVICES="y", INTEL_IOATDMA="y", INTEL_IDXD="y")
        cpu = "processor : 0\nflags : fpu sse\n"
        env = self.make_host_root(cpuinfo=cpu)
        root = Path(env["KC_HOST_ROOT"])
        args = ("--strict", "--intel-idxd=auto")
        self.assert_success(self.run_script(*args, env=env | {"CROSS_COMPILE": "x86_64-linux-gnu-"}))
        self.assert_symbol("INTEL_IDXD", "y")
        for other in ("processor : 1\n", "processor : 1\nflags : fpu movdir64b\n"):
            (root / "proc/cpuinfo").write_text(cpu + "\n" + other)
            self.assert_success(self.run_script(*args, env=env))
            self.assert_symbol("INTEL_IDXD", "y")
        (root / "proc/cpuinfo").write_text(cpu)
        self.assert_success(self.run_script(*args, "--protected-config-symbols=INTEL_IDXD", env=env))
        self.assert_symbol("INTEL_IDXD", "y")
        self.assert_success(self.run_script(*args, env=env))
        self.assert_symbol("INTEL_IDXD", "n")
        self.assert_symbol("INTEL_IOATDMA", "y")
        (root / "sys/bus/pci/drivers/idxd/0000:01:00.0").mkdir(parents=True)
        self.assert_success(self.run_script(*args, env=env))
        self.assert_symbol("INTEL_IDXD", "m")
        self.assert_success(self.run_script(*args, "--disable-symbols=INTEL_IDXD", env=env))
        self.assert_symbol("INTEL_IDXD", "n")

    def test_serial_auto_is_opt_in_and_skips_cross_compilation_and_guests(self):
        host = self.root / "serial-host"
        serial_host(host)
        source = self.tree / "drivers/tty/serial"
        source.mkdir(parents=True)
        (source / "uart.c").write_text('"PNP0500" "PNP0501"')
        self.add_kconfig('config SERIAL_8250\n\tbool "UART"\n', "drivers/tty/serial/Kconfig")
        self.add_symbols("X86")
        self.set_baseline_symbols(X86="y", SERIAL_8250="y")
        env = {"KC_HOST_ROOT": str(host)}
        for args, extra in (
            ((), {}),
            (("--serial-support=auto",), {"CROSS_COMPILE": "aarch64-"}),
            (("--serial-support=auto", "--host-type=qemu"), {}),
        ):
            result = self.run_script(*args, env=env | extra)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assert_symbol("SERIAL_8250", "y")
        result = self.run_script("--serial-support=auto", env=env)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assert_symbol("SERIAL_8250", "n")

    def add_kconfig(self, text, path="Kconfig"):
        target = self.tree / path
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("a") as stream:
            stream.write("\n" + textwrap.dedent(text))

    def make_host_root(
        self,
        *,
        cpuinfo=None,
        cmdline=None,
        sys_vendor=None,
        acpi=(),
        dmi_entries=(),
        pci=(),
        iommu=(),
        iommu_caps=(),
        acpi_tables=(),
        efi=False,
        dma=(),
        nodes=(),
        memory=None,
    ):
        """Build a synthetic /sys and /proc for the auto detectors (KC_HOST_ROOT)."""
        host = self.root / "host"
        host.mkdir(exist_ok=True)
        if memory is not None:
            (host / "sys/firmware/dmi/tables").mkdir(parents=True, exist_ok=True)
            (host / "sys/firmware/dmi/tables/DMI").write_bytes(memory)
        if cpuinfo is not None:
            (host / "proc").mkdir(exist_ok=True)
            (host / "proc/cpuinfo").write_text(cpuinfo)
        if cmdline is not None:
            (host / "proc").mkdir(exist_ok=True)
            (host / "proc/cmdline").write_text(cmdline)
        if sys_vendor is not None:
            (host / "sys/class/dmi/id").mkdir(parents=True, exist_ok=True)
            (host / "sys/class/dmi/id/sys_vendor").write_text(sys_vendor + "\n")
        for hid in acpi:
            (host / "sys/bus/acpi/devices" / hid).mkdir(parents=True, exist_ok=True)
        for entry in dmi_entries:
            (host / "sys/firmware/dmi/entries" / entry).mkdir(parents=True, exist_ok=True)
        for bdf, vendor, device, cls in pci:
            dev = host / "sys/bus/pci/devices" / bdf
            dev.mkdir(parents=True, exist_ok=True)
            for name, value in (("vendor", vendor), ("device", device), ("class", cls)):
                (dev / name).write_text(value + "\n")
        for unit in iommu:
            (host / "sys/class/iommu" / unit).mkdir(parents=True, exist_ok=True)
        for unit, cap, ecap in iommu_caps:
            directory = host / "sys/class/iommu" / unit / "intel-iommu"
            directory.mkdir(parents=True, exist_ok=True)
            for name, value in (("cap", cap), ("ecap", ecap)):
                if value is not None:
                    (directory / name).write_text(value + "\n")
        for table in acpi_tables:
            (host / "sys/firmware/acpi/tables").mkdir(parents=True, exist_ok=True)
            (host / "sys/firmware/acpi/tables" / table).write_bytes(b"")
        if efi:
            (host / "sys/firmware/efi").mkdir(parents=True, exist_ok=True)
        for channel in dma:
            (host / "sys/class/dma" / channel).mkdir(parents=True, exist_ok=True)
        for node in nodes:
            (host / "sys/devices/system/node" / node).mkdir(parents=True, exist_ok=True)
        return {"KC_HOST_ROOT": str(host)}

    def set_baseline_symbols(self, **values):
        lines = self.config.read_text().splitlines()
        for sym, value in values.items():
            lines = [
                line for line in lines if not line.startswith(f"CONFIG_{sym}=") and line != f"# CONFIG_{sym} is not set"
            ]
            lines.append(f"# CONFIG_{sym} is not set" if value == "n" else f"CONFIG_{sym}={value}")
        self.baseline = "\n".join(lines) + "\n"
        self.config.write_text(self.baseline)

    def assert_symbol(self, sym, value):
        expected = f"# CONFIG_{sym} is not set" if value == "n" else f"CONFIG_{sym}={value}"
        self.assertIn(expected, self.config.read_text().splitlines())

    def test_relative_source_and_config_paths_with_spaces(self):
        result = self.run_script("--config-file", ".config", "--sched-cache", "on", source=self.tree.name)
        self.assert_success(result)
        self.assertIn("CONFIG_SCHED_CACHE=y", self.config.read_text())

    def test_relative_source_default_config(self):
        self.assert_success(self.run_script("--sched-cache=on", source=self.tree.name))

    def test_check_is_read_only(self):
        self.assert_success(self.run_script("--check", "--sched-cache=on"))
        self.assert_untouched()
        self.assertFalse((self.root / "make.log").exists())

    def test_invalid_values_are_rejected_before_mutation(self):
        for option in [
            "applications",
            "host-type",
            "nr-cpus",
            "cpu-vendor-filter",
            "video-support",
            "optimization-profile",
            "tpm-support",
            "sched-cache",
            "kernel-compression",
            "initrd-compression",
            "firmware-compression",
            "uefi-support",
            "numa-support",
        ]:
            with self.subTest(option=option):
                result = self.run_script("--prune-sanitizers", f"--{option}=invalid")
                self.assertNotEqual(result.returncode, 0)
                self.assert_untouched()
        self.assertFalse((self.root / "make.log").exists())

    def test_invalid_extended_options_and_conflicts_are_read_only(self):
        options = [
            "preemption",
            "preempt-dynamic",
            "tick-mode",
            "thp",
            "thp-shmem",
            "lru-gen",
            "zswap",
            "zswap-compressor",
            "zram",
            "zram-compressor",
            "numa-balancing",
            "kmalloc-partition",
            "tcp-congestion",
            "default-qdisc",
            "io-uring",
        ]
        cases = [[f"--{option}=bad"] for option in options] + [
            ["--zswap=keep|on"],
            ["--prune-runtime-verification=bad"],
            ["--zswap=off", "--zswap-compressor=zstd"],
            ["--zram=off", "--zram-compressor=lz4"],
            ["--numa-support=off", "--numa-balancing=on"],
            ["--preemption=rt", "--thp=madvise"],
            ["--preemption=rt", "--thp-shmem=advise"],
            ["--thp=off", "--thp-shmem=advise"],
            ["--preemption=rt", "--numa-balancing=on"],
        ]
        for args in cases:
            with self.subTest(args=args):
                result = self.run_script("--prune-sanitizers", *args)
                self.assertNotEqual(result.returncode, 0)
                self.assert_untouched()
        self.assertFalse((self.root / "make.log").exists())

    def test_preemption_models_and_dynamic_are_independent(self):
        models = {
            "none": "PREEMPT_NONE",
            "voluntary": "PREEMPT_VOLUNTARY",
            "full": "PREEMPT",
            "lazy": "PREEMPT_LAZY",
            "rt": "PREEMPT",
        }
        self.add_choice(*set(models.values()))
        self.add_symbols("PREEMPT_DYNAMIC", "PREEMPT_RT")
        for mode, selected in models.items():
            with self.subTest(mode=mode):
                self.config.write_text(self.baseline)
                result = self.run_script("--strict", f"--preemption={mode}", "--preempt-dynamic=on")
                self.assert_success(result)
                for sym in set(models.values()):
                    self.assert_symbol(sym, "y" if sym == selected else "n")
                self.assert_symbol("PREEMPT_DYNAMIC", "y")
                self.assert_symbol("PREEMPT_RT", "y" if mode == "rt" else "n")

    def test_rt_replaces_the_other_models_where_it_belongs_to_their_choice(self):
        # Linux 6.12; later kernels define PREEMPT_RT after endchoice.
        models = ("PREEMPT_NONE", "PREEMPT_VOLUNTARY", "PREEMPT", "PREEMPT_RT")
        members = "\n".join(f'config {sym}\n\tbool "{sym}"\n' for sym in models)
        (self.tree / "kernel/Kconfig.preempt").write_text(f'choice\n\tprompt "Model"\n\n{members}\nendchoice\n')
        self.set_baseline_symbols(PREEMPT_VOLUNTARY="y", EXPERT="y", ARCH_SUPPORTS_RT="y")
        baseline = self.config.read_text()
        for args, selected in (
            (("--preemption=rt",), "PREEMPT_RT"),
            (("--preempt-mode=rt",), "PREEMPT_RT"),
            (("--optimization-profile=realtime",), "PREEMPT_RT"),
            (("--preemption=full",), "PREEMPT"),
        ):
            with self.subTest(args=args):
                self.config.write_text(baseline)
                self.assert_success(self.run_script("--strict", *args))
                for sym in models:
                    self.assert_symbol(sym, "y" if sym == selected else "n")

    def test_initrd_decoder_is_selected_for_an_image_that_does_not_cover_the_root(self):
        # The producer's format is known; the missing mdraid module is a separate problem.
        interpreter = self.root / "python/python3"
        interpreter.parent.mkdir()
        self.write_tool(
            interpreter, """#!/bin/sh\necho '{"version": "2.2.0", "default": "xz", "xz": true, "zstd": true}'\n"""
        )
        self.write_tool(self.root / "bin/ugrd", f"#!{interpreter}\n")
        env = self.make_host_root(cmdline="\n")
        host = Path(env["KC_HOST_ROOT"])
        md = host / "sys/class/block/md0/md"
        md.mkdir(parents=True)
        (md / "level").write_text("raid1\n")
        (md / "metadata_version").write_text("0.90\n")
        (host / "proc/self").mkdir()
        (host / "proc/self/mountinfo").write_text("26 2 9:0 / / rw - ext4 /dev/md0 rw\n")
        self.set_baseline_symbols(RD_XZ="n")
        args = ("--initramfs-generator=ugrd", "--initrd-compression=auto")
        result = self.run_script("--strict", *args, env=env)
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("Strict initramfs validation failed", result.stderr)
        self.assert_untouched()
        result = self.run_script(*args, env=env)
        self.assert_success(result)
        self.assertIn("incompatible: ugrd root coverage: ugrd.fs.mdraid is not listed", result.stdout)
        self.assertNotIn("Cannot infer", result.stderr)
        self.assert_symbol("RD_XZ", "y")

    def test_tick_modes_are_exclusive(self):
        modes = {"periodic": "HZ_PERIODIC", "idle": "NO_HZ_IDLE", "full": "NO_HZ_FULL"}
        self.add_choice(*modes.values())
        for mode, selected in modes.items():
            with self.subTest(mode=mode):
                self.assert_success(self.run_script("--strict", f"--tick-mode={mode}"))
                for sym in modes.values():
                    self.assert_symbol(sym, "y" if sym == selected else "n")

    def test_auto_profile_uses_declared_workload_before_local_chassis(self):
        env = self.make_host_root(cpuinfo="processor : 0\nflags : sse2\n", sys_vendor="Example")
        (Path(env["KC_HOST_ROOT"]) / "sys/class/dmi/id/chassis_type").write_text("10\n")
        cases = [
            (("--applications=desktop,docker",), "desktop", "interactive application"),
            (("--applications=qemu,multimedia",), "desktop", "interactive application"),
            (("--applications=qemu",), "server", "server application"),
            (("--applications=ceph",), "server", "server application"),
            (("--applications=nfs-server",), "server", "server application"),
            (("--applications=btop,python,nfs-client",), "desktop", "portable chassis"),
            (("--host-type=qemu",), "server", "explicit guest target"),
            (("--host-type=qemu", "--applications=desktop"), "desktop", "interactive application"),
        ]
        for args, profile, reason in cases:
            with self.subTest(args=args):
                result = self.run_script("--check", "--optimization-profile=auto", *args, env=env)
                self.assert_success(result)
                self.assertIn(f"Auto optimization profile: {profile}", result.stderr)
                self.assertIn(reason, result.stderr)
                self.assert_untouched()
        self.assertFalse((self.root / "make.log").exists())

    def test_auto_profile_detects_chassis_and_preserves_unknown_roles(self):
        env = self.make_host_root(cpuinfo="processor : 0\nflags : sse2\n", sys_vendor="Example")
        chassis = Path(env["KC_HOST_ROOT"]) / "sys/class/dmi/id/chassis_type"
        for value, profile in [
            ("3", "desktop"),
            ("9", "desktop"),
            ("31", "desktop"),
            ("17", "server"),
            ("23", "server"),
            ("28", "server"),
            ("2", "none"),
            ("", "none"),
            ("invalid", "none"),
        ]:
            with self.subTest(chassis=value):
                chassis.write_text(value + "\n")
                result = self.run_script("--check", "--optimization-profile=auto", env=env)
                self.assert_success(result)
                self.assertIn(f"Auto optimization profile: {profile}", result.stderr)
                self.assert_untouched()
        shutil.rmtree(Path(env["KC_HOST_ROOT"]))
        result = self.run_script("--check", "--optimization-profile=auto", env=env)
        self.assert_success(result)
        self.assertIn("Auto optimization profile: none", result.stderr)
        self.assertIn("insufficient target role evidence", result.stderr)

    def test_auto_profile_leaves_a_desktop_chassis_with_a_bmc_undecided(self):
        for evidence in ({"dmi_entries": ("38-0",)}, {"acpi": ("IPI0001:00",)}, {"ipmi": True}):
            with self.subTest(evidence=evidence):
                shutil.rmtree(self.root / "host", ignore_errors=True)
                device = evidence.pop("ipmi", False)
                env = self.make_host_root(cpuinfo="processor : 0\nflags : sse2\n", sys_vendor="Example", **evidence)
                host = Path(env["KC_HOST_ROOT"])
                if device:
                    (host / "sys/class/ipmi/ipmi0").mkdir(parents=True)
                chassis = host / "sys/class/dmi/id/chassis_type"
                for value, profile, reason in (("7", "none", "has a BMC"), ("23", "server", "server chassis")):
                    chassis.write_text(value + "\n")
                    result = self.run_script("--check", "--optimization-profile=auto", env=env)
                    self.assert_success(result)
                    self.assertIn(f"Auto optimization profile: {profile}", result.stderr)
                    self.assertIn(reason, result.stderr)
                result = self.run_script("--check", "--optimization-profile=auto", "--applications=desktop", env=env)
                self.assertIn("Auto optimization profile: desktop", result.stderr)

    def test_auto_profile_distinguishes_local_guest_from_a_baremetal_target(self):
        env = self.make_host_root(cpuinfo="processor : 0\nflags : hypervisor\n", sys_vendor="QEMU")
        (Path(env["KC_HOST_ROOT"]) / "sys/class/dmi/id/chassis_type").write_text("3\n")
        for target in [(), ("--host-type=auto",)]:
            result = self.run_script("--check", "--optimization-profile=auto", *target, env=env)
            self.assert_success(result)
            self.assertIn("Auto optimization profile: server (detected guest: qemu", result.stderr)
        result = self.run_script("--check", "--optimization-profile=auto", "--host-type=baremetal", env=env)
        self.assert_success(result)
        self.assertIn("Auto optimization profile: none", result.stderr)
        self.assertIn("target differs from the local host", result.stderr)

    def test_auto_profile_does_not_probe_builder_role_when_cross_compiling(self):
        env = self.make_host_root(cpuinfo="processor : 0\nflags : sse2\n", sys_vendor="Example")
        (Path(env["KC_HOST_ROOT"]) / "sys/class/dmi/id/chassis_type").write_text("10\n")
        for cross in [{"CROSS_COMPILE": "aarch64-linux-gnu-"}, {"ARCH": "arm64"}]:
            result = self.run_script("--check", "--optimization-profile=auto", env=env | cross)
            self.assert_success(result)
            self.assertIn("Auto optimization profile: none", result.stderr)
            self.assertIn("local role detection skipped", result.stderr)
            self.assert_untouched()
        for args, profile in [
            (("--host-type=qemu",), "server"),
            (("--applications=desktop",), "desktop"),
            (("--applications=qemu",), "server"),
        ]:
            result = self.run_script(
                "--check", "--optimization-profile=auto", *args, env=env | {"CROSS_COMPILE": "aarch64-linux-gnu-"}
            )
            self.assert_success(result)
            self.assertIn(f"Auto optimization profile: {profile}", result.stderr)

    def test_auto_profile_is_opt_in_and_explicit_selection_wins(self):
        env = self.make_host_root(cpuinfo="processor : 0\nflags : sse2\n", sys_vendor="Example")
        (Path(env["KC_HOST_ROOT"]) / "sys/class/dmi/id/chassis_type").write_text("23\n")
        for args in [
            (),
            ("--optimization-profile=none",),
            ("--optimization-profile=auto", "--optimization-profile=desktop"),
        ]:
            result = self.run_script("--check", *args, env=env)
            self.assert_success(result)
            self.assertNotIn("Auto optimization profile:", result.stderr)
            self.assert_untouched()

    def test_auto_profile_applies_scheduler_and_respects_explicit_controls(self):
        self.add_choice("PREEMPT_NONE", "PREEMPT", "PREEMPT_LAZY")
        self.add_choice("NO_HZ_IDLE", "NO_HZ_FULL", "HZ_PERIODIC")
        self.add_choice("HZ_100", "HZ_1000")
        self.add_symbols("PREEMPT_DYNAMIC")
        self.add_symbols("HZ", kind="int")
        self.set_baseline_symbols(
            PREEMPT_NONE="n", PREEMPT="y", PREEMPT_DYNAMIC="y", HZ_100="n", HZ_1000="y", HZ="1000"
        )
        env = self.make_host_root(cpuinfo="processor : 0\nflags : sse2\n", sys_vendor="Example")
        (Path(env["KC_HOST_ROOT"]) / "sys/class/dmi/id/chassis_type").write_text("23\n")
        args = ("--strict", "--optimization-profile=auto")
        self.assert_success(self.run_script(*args, env=env))
        for symbol, value in dict(
            PREEMPT_NONE="y", PREEMPT="n", PREEMPT_DYNAMIC="n", NO_HZ_IDLE="y", HZ_100="y", HZ_1000="n", HZ="100"
        ).items():
            self.assert_symbol(symbol, value)
        repeat = self.run_script(*args, "--dry-run", env=env)
        self.assert_success(repeat)
        self.assertIn("No changes.", repeat.stdout)
        self.assert_success(self.run_script(*args, "--preemption=full", "--timer-hz=1000", env=env))
        self.assert_symbol("PREEMPT", "y")
        self.assert_symbol("PREEMPT_NONE", "n")
        self.assert_symbol("HZ", "1000")

    def test_scheduler_profiles_choose_one_model_and_tick(self):
        models = ["PREEMPT_NONE", "PREEMPT_VOLUNTARY", "PREEMPT", "PREEMPT_LAZY"]
        ticks = ["HZ_PERIODIC", "NO_HZ_IDLE", "NO_HZ_FULL"]
        self.add_choice(*models)
        self.add_choice(*ticks)
        self.add_symbols("PREEMPT_RT", "PREEMPT_DYNAMIC")
        self.set_baseline_symbols(
            PREEMPT_NONE="n",
            PREEMPT_DYNAMIC="n",
            EXPERT="y",
            ARCH_SUPPORTS_RT="y",
            HAVE_CONTEXT_TRACKING_USER="y",
            HAVE_VIRT_CPU_ACCOUNTING_GEN="y",
        )
        # HAVE_* are architecture capabilities. Only realtime treats them as a
        # reason to select full dynticks; server stays on idle ticks.
        for profile, model, tick in [
            ("server", "PREEMPT_NONE", "NO_HZ_IDLE"),
            ("desktop", "PREEMPT", "NO_HZ_IDLE"),
            ("realtime", "PREEMPT", "NO_HZ_FULL"),
        ]:
            with self.subTest(profile=profile):
                self.config.write_text(self.baseline)
                self.assert_success(self.run_script(f"--optimization-profile={profile}"))
                for sym in models:
                    self.assert_symbol(sym, "y" if sym == model else "n")
                for sym in ticks:
                    self.assert_symbol(sym, "y" if sym == tick else "n")
                self.assert_symbol("PREEMPT_DYNAMIC", "y" if profile == "desktop" else "n")
                self.assert_symbol("PREEMPT_RT", "y" if profile == "realtime" else "n")

    def test_desktop_profile_leaves_power_efficient_workqueues_off_without_pm(self):
        self.add_kconfig("""
            config PM
            \tbool "Device power management core functionality"

            config WQ_POWER_EFFICIENT_DEFAULT
            \tbool "Enable workqueue power-efficient mode by default"
            \tdepends on PM
        """)
        for pm in ("n", "y"):
            with self.subTest(PM=pm):
                self.set_baseline_symbols(PM=pm, WQ_POWER_EFFICIENT_DEFAULT="n")
                result = self.run_script("--strict", "--optimization-profile=desktop")
                self.assert_success(result)
                self.assertEqual("Enabling: CONFIG_WQ_POWER_EFFICIENT_DEFAULT" in result.stdout, pm == "y")
                self.assert_symbol("WQ_POWER_EFFICIENT_DEFAULT", pm)

    def test_server_profile_skips_preemption_models_with_unmet_dependencies(self):
        # Linux 7.0 gates PREEMPT_NONE on ARCH_NO_PREEMPT and drops voluntary
        # preemption where the lazy model exists. A migrated config still lists
        # the old symbols as "is not set".
        self.add_kconfig("""
            config ARCH_NO_PREEMPT
            \tbool

            config ARCH_HAS_PREEMPT_LAZY
            \tbool

            choice
            \tprompt "Preemption Model"

            config PREEMPT_NONE
            \tbool "No Forced Preemption (Server)"
            \tdepends on !PREEMPT_RT
            \tdepends on ARCH_NO_PREEMPT

            config PREEMPT_VOLUNTARY
            \tbool "Voluntary Kernel Preemption (Desktop)"
            \tdepends on !ARCH_HAS_PREEMPT_LAZY
            \tdepends on !ARCH_NO_PREEMPT

            config PREEMPT_LAZY
            \tbool "Scheduler controlled preemption model"
            \tdepends on !ARCH_NO_PREEMPT
            \tdepends on ARCH_HAS_PREEMPT_LAZY

            config PREEMPT
            \tbool "Preemptible Kernel (Low-Latency Desktop)"
            \tdepends on !ARCH_NO_PREEMPT

            endchoice

            config PREEMPT_RT
            \tbool "Fully Preemptible Kernel (Real-Time)"
            \tdepends on EXPERT
        """)
        self.add_symbols("PREEMPT_DYNAMIC")
        self.set_baseline_symbols(
            ARCH_HAS_PREEMPT_LAZY="y",
            PREEMPT="y",
            PREEMPT_NONE="n",
            PREEMPT_VOLUNTARY="n",
            PREEMPT_LAZY="n",
            PREEMPT_DYNAMIC="y",
            EXPERT="n",
        )
        self.assert_success(self.run_script("--strict", "--optimization-profile=server"))
        self.assert_symbol("PREEMPT_LAZY", "y")
        self.assert_symbol("PREEMPT_NONE", "n")
        self.assert_symbol("PREEMPT_VOLUNTARY", "n")
        self.assert_symbol("PREEMPT", "n")
        self.assert_symbol("PREEMPT_DYNAMIC", "n")

        # An architecture that cannot preempt still gets the throughput model.
        self.config.write_text(self.baseline)
        self.set_baseline_symbols(ARCH_NO_PREEMPT="y", ARCH_HAS_PREEMPT_LAZY="n")
        self.assert_success(self.run_script("--strict", "--optimization-profile=server"))
        self.assert_symbol("PREEMPT_NONE", "y")
        self.assert_symbol("PREEMPT_LAZY", "n")

    def test_server_profile_applies_a_conditional_dependency_only_while_it_holds(self):
        # depends on ARCH_NO_PREEMPT if REQUIRE: the model is unavailable only
        # when REQUIRE is on and the architecture symbol is off.
        self.add_kconfig("""
            config REQUIRE
            \tbool

            config ARCH_NO_PREEMPT
            \tbool

            config PREEMPT_NONE
            \tbool "No Forced Preemption (Server)"
            \tdepends on ARCH_NO_PREEMPT if REQUIRE
        """)
        self.set_baseline_symbols(REQUIRE="y", ARCH_NO_PREEMPT="n", PREEMPT_NONE="n")
        self.assert_success(self.run_script("--strict", "--optimization-profile=server"))
        self.assert_symbol("PREEMPT_NONE", "n")
        self.set_baseline_symbols(REQUIRE="n", ARCH_NO_PREEMPT="n", PREEMPT_NONE="n")
        self.assert_success(self.run_script("--strict", "--optimization-profile=server"))
        self.assert_symbol("PREEMPT_NONE", "y")

    def test_an_unmet_request_names_a_conditional_dependency_only_when_it_applies(self):
        self.add_kconfig("""
            config REQUIRE
            \tbool
            config NEEDED
            \tbool
            config TARGET
            \tbool "Target"
            \tdepends on NEEDED if REQUIRE
        """)
        config = kernel_config.KernelConfig(self.tree, self.config, kernel_config.Options(), set())
        config.load_metadata()
        config.before = {}
        config.protected = set()

        def report(require):
            config.values = {"REQUIRE": require, "NEEDED": "n", "TARGET": "n"}
            config.requests = {"TARGET": "y"}
            buffer = io.StringIO()
            with contextlib.redirect_stderr(buffer):
                config.verify()
            return next(line for line in buffer.getvalue().splitlines() if "CONFIG_TARGET" in line)

        self.assertIn("depends on NEEDED if REQUIRE; unmet: NEEDED=n", report("y"))
        self.assertNotIn("unmet:", report("n"))

    def test_server_profile_uses_idle_ticks_and_drops_rcu_offload_default(self):
        # A 64-bit SMP baseline advertises full-dynticks capabilities and may
        # still offload every CPU. The server profile must not keep that.
        self.add_choice("NO_HZ_FULL", "NO_HZ_IDLE", "HZ_PERIODIC")
        self.add_choice("TICK_CPU_ACCOUNTING", "VIRT_CPU_ACCOUNTING_GEN", "VIRT_CPU_ACCOUNTING_NATIVE")
        self.add_symbols("RCU_NOCB_CPU", "RCU_NOCB_CPU_DEFAULT_ALL")
        self.set_baseline_symbols(
            HAVE_CONTEXT_TRACKING_USER="y",
            HAVE_VIRT_CPU_ACCOUNTING_GEN="y",
            RCU_EXPERT="n",
            RCU_NOCB_CPU="y",
            RCU_NOCB_CPU_DEFAULT_ALL="y",
            NO_HZ_FULL="y",
            NO_HZ_IDLE="n",
            HZ_PERIODIC="n",
            TICK_CPU_ACCOUNTING="n",
            VIRT_CPU_ACCOUNTING_GEN="y",
            VIRT_CPU_ACCOUNTING_NATIVE="n",
        )
        self.assert_success(self.run_script("--strict", "--optimization-profile=server"))
        self.assert_symbol("NO_HZ_IDLE", "y")
        self.assert_symbol("NO_HZ_FULL", "n")
        self.assert_symbol("HZ_PERIODIC", "n")
        self.assert_symbol("RCU_NOCB_CPU_DEFAULT_ALL", "n")
        self.assert_symbol("TICK_CPU_ACCOUNTING", "y")
        self.assert_symbol("VIRT_CPU_ACCOUNTING_GEN", "n")
        self.assert_symbol("VIRT_CPU_ACCOUNTING_NATIVE", "n")

    def test_profiles_replace_frame_pointer_unwinder_with_orc(self):
        self.add_kconfig("""
            config X86_64
            \tbool

            choice
            \tprompt "Choose kernel unwinder"

            config UNWINDER_ORC
            \tbool "ORC unwinder"
            \tdepends on X86_64

            config UNWINDER_FRAME_POINTER
            \tbool "Frame pointer unwinder"

            config UNWINDER_GUESS
            \tbool "Guess unwinder"
            \tdepends on EXPERT

            endchoice
        """)
        self.set_baseline_symbols(
            X86_64="y",
            UNWINDER_FRAME_POINTER="y",
            UNWINDER_ORC="n",
            UNWINDER_GUESS="n",
        )
        self.assert_success(self.run_script("--strict", "--optimization-profile=desktop"))
        self.assert_symbol("UNWINDER_ORC", "y")
        self.assert_symbol("UNWINDER_FRAME_POINTER", "n")
        self.assert_symbol("UNWINDER_GUESS", "n")

        # x86_32 and any target where ORC's dependency is unmet stay put.
        self.config.write_text(self.baseline)
        self.set_baseline_symbols(X86_64="n", UNWINDER_FRAME_POINTER="y", UNWINDER_ORC="n")
        self.assert_success(self.run_script("--strict", "--optimization-profile=server"))
        self.assert_symbol("UNWINDER_FRAME_POINTER", "y")
        self.assert_symbol("UNWINDER_ORC", "n")

        # The guess unwinder is the EXPERT choice with no runtime overhead.
        self.config.write_text(self.baseline)
        self.set_baseline_symbols(
            X86_64="y",
            UNWINDER_GUESS="y",
            UNWINDER_FRAME_POINTER="n",
            UNWINDER_ORC="n",
            EXPERT="y",
        )
        self.assert_success(self.run_script("--strict", "--optimization-profile=server"))
        self.assert_symbol("UNWINDER_GUESS", "y")
        self.assert_symbol("UNWINDER_ORC", "n")
        self.assert_symbol("UNWINDER_FRAME_POINTER", "n")

        # A protected frame-pointer unwinder, or an explicit enable, wins.
        self.config.write_text(self.baseline)
        self.set_baseline_symbols(
            X86_64="y",
            UNWINDER_FRAME_POINTER="y",
            UNWINDER_ORC="n",
            UNWINDER_GUESS="n",
        )
        self.assert_success(
            self.run_script(
                "--strict",
                "--optimization-profile=server",
                "--protected-config-symbols=UNWINDER_FRAME_POINTER",
            )
        )
        self.assert_symbol("UNWINDER_FRAME_POINTER", "y")
        self.assert_symbol("UNWINDER_ORC", "n")
        self.config.write_text(self.baseline)
        self.assert_success(
            self.run_script(
                "--strict",
                "--optimization-profile=server",
                "--enable-symbols=UNWINDER_FRAME_POINTER",
            )
        )
        self.assert_symbol("UNWINDER_FRAME_POINTER", "y")
        self.assert_symbol("UNWINDER_ORC", "n")

    def test_profiles_enable_fast_crc(self):
        self.add_kconfig("""
            config CRC_OPTIMIZATIONS
            \tbool "Enable optimized CRC implementations" if EXPERT
            \tdepends on !UML

            config CRC32
            \ttristate "CRC32/CRC32c functions"

            choice
            \tprompt "CRC32 implementation"

            config CRC32_SLICEBY8
            \tbool "Slice by 8 bytes"

            config CRC32_SLICEBY4
            \tbool "Slice by 4 bytes"

            config CRC32_SARWATE
            \tbool "Sarwate's Algorithm"

            config CRC32_BIT
            \tbool "Classic Algorithm"

            endchoice
        """)
        self.set_baseline_symbols(
            CRC_OPTIMIZATIONS="n",
            CRC32="y",
            UML="n",
            CRC32_SARWATE="y",
            CRC32_SLICEBY8="n",
            CRC32_SLICEBY4="n",
            CRC32_BIT="n",
        )
        self.assert_success(self.run_script("--strict", "--optimization-profile=server"))
        self.assert_symbol("CRC_OPTIMIZATIONS", "y")
        self.assert_symbol("CRC32_SLICEBY8", "y")
        self.assert_symbol("CRC32_SARWATE", "n")
        self.assert_symbol("CRC32_SLICEBY4", "n")
        self.assert_symbol("CRC32_BIT", "n")

        # The 6.12 choice depends on CRC32. Leave a slower member when it is off.
        self.config.write_text(self.baseline)
        self.set_baseline_symbols(CRC32="n", CRC32_SARWATE="y", CRC32_SLICEBY8="n", CRC_OPTIMIZATIONS="n")
        self.assert_success(self.run_script("--strict", "--optimization-profile=desktop"))
        self.assert_symbol("CRC_OPTIMIZATIONS", "y")
        self.assert_symbol("CRC32", "n")
        self.assert_symbol("CRC32_SARWATE", "y")
        self.assert_symbol("CRC32_SLICEBY8", "n")

        # An explicit choice wins, and UML cannot select CRC_OPTIMIZATIONS.
        self.config.write_text(self.baseline)
        self.set_baseline_symbols(
            CRC32="y",
            CRC32_SARWATE="y",
            CRC32_SLICEBY8="n",
            CRC_OPTIMIZATIONS="n",
            UML="y",
        )
        self.assert_success(
            self.run_script(
                "--strict",
                "--optimization-profile=server",
                "--enable-symbols=CRC32_SARWATE",
            )
        )
        self.assert_symbol("CRC32_SARWATE", "y")
        self.assert_symbol("CRC32_SLICEBY8", "n")
        self.assert_symbol("CRC_OPTIMIZATIONS", "n")

    def test_crc_tuning_skips_absent_symbols(self):
        result = self.run_script("--strict", "--optimization-profile=realtime")
        self.assert_success(result)
        self.assertNotIn("CRC_OPTIMIZATIONS", result.stdout)
        self.assertNotIn("CRC32_SLICEBY8", result.stdout)

    def test_explicit_controls_override_profile_in_strict_mode(self):
        self.add_symbols(
            "PREEMPT_NONE",
            "PREEMPT_VOLUNTARY",
            "PREEMPT",
            "PREEMPT_LAZY",
            "PREEMPT_DYNAMIC",
            "PREEMPT_RT",
            "NO_HZ_FULL",
            "NO_HZ_IDLE",
            "HZ_PERIODIC",
            "TRANSPARENT_HUGEPAGE",
            "TRANSPARENT_HUGEPAGE_ALWAYS",
            "TRANSPARENT_HUGEPAGE_MADVISE",
            "TRANSPARENT_HUGEPAGE_NEVER",
            "NUMA_BALANCING",
        )
        result = self.run_script(
            "--strict",
            "--optimization-profile=server",
            "--preemption=lazy",
            "--preempt-dynamic=on",
            "--tick-mode=periodic",
            "--thp=off",
            "--zswap=off",
            "--numa-balancing=off",
        )
        self.assert_success(result)
        self.assert_symbol("PREEMPT_LAZY", "y")
        self.assert_symbol("PREEMPT_DYNAMIC", "y")
        self.assert_symbol("HZ_PERIODIC", "y")
        self.assert_symbol("TRANSPARENT_HUGEPAGE", "n")
        self.assert_symbol("ZSWAP", "n")
        self.assert_symbol("NUMA_BALANCING", "n")

    def test_realtime_profile_clears_disabled_children(self):
        self.add_symbols("PSI", "PSI_DEFAULT_DISABLED")
        result = self.run_script(
            "--strict",
            "--all-optimizations",
            "--optimization-profile=realtime",
            env={"DROP_SYMBOLS": "PSI_DEFAULT_DISABLED ZSWAP_DEFAULT_ON ZSWAP_COMPRESSOR_DEFAULT_LZO"},
        )
        self.assert_success(result)
        self.assert_symbol("PSI", "n")
        self.assert_symbol("PSI_DEFAULT_DISABLED", "n")
        self.assert_symbol("ZSWAP", "n")

    def test_profile_statistics_give_way_to_the_observability_prunes(self):
        server_only = ("CPU_FREQ_STAT", "IRQ_TIME_ACCOUNTING")
        self.add_symbols(*server_only, "PSI", "PSI_DEFAULT_DISABLED")
        self.set_baseline_symbols(PSI="n", **dict.fromkeys(server_only, "n"))
        for profile, prune, psi, others in (
            ("server", (), "y", "y"),
            ("desktop", (), "y", "n"),
            ("server", ("--prune-observability",), "n", "n"),
            ("server", ("--prune-debug-trace",), "n", "n"),
        ):
            with self.subTest(profile=profile, prune=prune):
                self.config.write_text(self.baseline)
                self.assert_success(self.run_script("--strict", f"--optimization-profile={profile}", *prune))
                self.assert_symbol("PSI", psi)
                for sym in server_only:
                    self.assert_symbol(sym, others)

    def test_keep_controls_preserve_baseline(self):
        self.add_symbols(
            "PREEMPT",
            "PREEMPT_DYNAMIC",
            "NO_HZ_IDLE",
            "TRANSPARENT_HUGEPAGE",
            "LRU_GEN",
            "ZRAM",
            "NUMA_BALANCING",
            "RANDOM_KMALLOC_CACHES",
            "IO_URING",
        )
        self.set_baseline_symbols(
            PREEMPT="y",
            PREEMPT_DYNAMIC="n",
            NO_HZ_IDLE="y",
            TRANSPARENT_HUGEPAGE="y",
            LRU_GEN="y",
            ZRAM="m",
            NUMA_BALANCING="n",
            RANDOM_KMALLOC_CACHES="y",
            IO_URING="y",
        )
        controls = [
            "preemption",
            "preempt-dynamic",
            "tick-mode",
            "thp",
            "thp-shmem",
            "lru-gen",
            "zswap",
            "zswap-compressor",
            "zram",
            "zram-compressor",
            "numa-balancing",
            "kmalloc-partition",
            "tcp-congestion",
            "default-qdisc",
            "io-uring",
        ]
        self.assert_success(self.run_script("--strict", *(f"--{name}=keep" for name in controls)))
        self.assertEqual(self.config.read_text(), self.baseline)

    def test_thp_off_and_never_are_distinct(self):
        self.add_symbols("TRANSPARENT_HUGEPAGE")
        self.add_choice("TRANSPARENT_HUGEPAGE_ALWAYS", "TRANSPARENT_HUGEPAGE_MADVISE", "TRANSPARENT_HUGEPAGE_NEVER")
        for mode in ["always", "madvise", "never", "off"]:
            with self.subTest(mode=mode):
                self.assert_success(self.run_script("--strict", f"--thp={mode}"))
                self.assert_symbol("TRANSPARENT_HUGEPAGE", "n" if mode == "off" else "y")
                if mode != "off":
                    for suffix in ["ALWAYS", "MADVISE", "NEVER"]:
                        self.assert_symbol(f"TRANSPARENT_HUGEPAGE_{suffix}", "y" if suffix == mode.upper() else "n")

    def test_thp_shmem_selects_one_policy_and_enables_thp(self):
        modes = ["never", "always", "within_size", "advise"]
        prefix = "TRANSPARENT_HUGEPAGE_SHMEM_HUGE_"
        self.add_symbols("TRANSPARENT_HUGEPAGE")
        self.add_choice(*(prefix + mode.upper() for mode in modes))
        self.set_baseline_symbols(TRANSPARENT_HUGEPAGE="n")
        for mode in modes:
            with self.subTest(mode=mode):
                self.assert_success(self.run_script("--strict", f"--thp-shmem={mode}"))
                self.assert_symbol("TRANSPARENT_HUGEPAGE", "y")
                for other in modes:
                    self.assert_symbol(prefix + other.upper(), "y" if other == mode else "n")

    def test_thp_shmem_is_rejected_on_trees_without_the_choice(self):
        # The choice appeared in Linux 6.19; 6.12 and 6.18 LTS only have the sysfs knob.
        self.add_symbols("TRANSPARENT_HUGEPAGE", "TRANSPARENT_HUGEPAGE_MADVISE")
        self.set_baseline_symbols(TRANSPARENT_HUGEPAGE="n")
        result = self.run_script("--strict", "--thp-shmem=advise")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("CONFIG_TRANSPARENT_HUGEPAGE_SHMEM_HUGE_ADVISE is not defined", result.stderr)
        self.assert_untouched()
        self.assert_success(self.run_script("--strict", "--optimization-profile=server"))
        self.assertNotIn("SHMEM_HUGE", self.config.read_text())

    def test_thp_tmpfs_selects_one_policy_and_follows_profile_and_conflicts(self):
        modes = ["never", "always", "within_size", "advise"]
        prefix = "TRANSPARENT_HUGEPAGE_TMPFS_HUGE_"
        self.add_symbols("TRANSPARENT_HUGEPAGE", "TRANSPARENT_HUGEPAGE_MADVISE")
        self.add_choice(*(prefix + mode.upper() for mode in modes))
        self.set_baseline_symbols(TRANSPARENT_HUGEPAGE="n")
        for mode in modes:
            with self.subTest(mode=mode):
                self.assert_success(self.run_script("--strict", f"--thp-tmpfs={mode}"))
                self.assert_symbol("TRANSPARENT_HUGEPAGE", "y")
                for other in modes:
                    self.assert_symbol(prefix + other.upper(), "y" if other == mode else "n")
        for profile in ("server", "desktop"):
            with self.subTest(profile=profile):
                self.set_baseline_symbols(TRANSPARENT_HUGEPAGE="y", **{prefix + "NEVER": "y", prefix + "ADVISE": "n"})
                self.assert_success(self.run_script("--strict", f"--optimization-profile={profile}"))
                self.assert_symbol(prefix + "ADVISE", "y")
                self.assert_symbol(prefix + "NEVER", "n")
        for args in (("--thp=off", "--thp-tmpfs=advise"), ("--preemption=rt", "--thp-tmpfs=advise")):
            with self.subTest(args=args):
                result = self.run_script("--strict", *args)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("THP_TMPFS=advise", result.stderr)

    def test_thp_tmpfs_is_rejected_on_trees_without_the_choice(self):
        self.add_symbols("TRANSPARENT_HUGEPAGE", "TRANSPARENT_HUGEPAGE_MADVISE")
        self.set_baseline_symbols(TRANSPARENT_HUGEPAGE="n")
        result = self.run_script("--strict", "--thp-tmpfs=advise")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("CONFIG_TRANSPARENT_HUGEPAGE_TMPFS_HUGE_ADVISE is not defined", result.stderr)
        self.assert_untouched()
        self.assert_success(self.run_script("--strict", "--optimization-profile=server"))
        self.assertNotIn("TMPFS_HUGE", self.config.read_text())

    def test_lru_gen_support_and_default(self):
        self.add_symbols("LRU_GEN", "LRU_GEN_ENABLED")
        for mode, value in [("on", "y"), ("off", "n")]:
            self.assert_success(self.run_script("--strict", f"--lru-gen={mode}"))
            self.assert_symbol("LRU_GEN", value)
            self.assert_symbol("LRU_GEN_ENABLED", value)

    def test_zswap_compressors_replace_preset_choice(self):
        algorithms = ["lzo", "lz4", "lz4hc", "zstd", "deflate", "842"]
        self.add_symbols("SWAP")
        self.add_choice(*(f"ZSWAP_COMPRESSOR_DEFAULT_{a.upper()}" for a in algorithms))
        for algorithm in algorithms:
            with self.subTest(algorithm=algorithm):
                self.assert_success(
                    self.run_script("--strict", "--all-optimizations", "--zswap=on", f"--zswap-compressor={algorithm}")
                )
                self.assert_symbol("ZSWAP", "y")
                self.assert_symbol("ZSWAP_DEFAULT_ON", "y")
                for other in algorithms:
                    self.assert_symbol(f"ZSWAP_COMPRESSOR_DEFAULT_{other.upper()}", "y" if algorithm == other else "n")
        # The compressor alone builds zswap, but does not turn it on at boot.
        self.set_baseline_symbols(ZSWAP="n", ZSWAP_DEFAULT_ON="n")
        self.assert_success(self.run_script("--strict", "--zswap-compressor=lz4"))
        self.assert_symbol("ZSWAP", "y")
        self.assert_symbol("ZSWAP_DEFAULT_ON", "n")

    def test_compression_preset_enables_swap_without_an_optimization_profile(self):
        self.add_symbols("SWAP")
        self.set_baseline_symbols(SWAP="n")
        self.assert_success(self.run_script("--strict", "--all-optimizations", "--optimization-profile=none"))
        self.assert_symbol("SWAP", "y")
        self.assert_symbol("ZSWAP", "y")
        self.assert_symbol("ZSWAP_DEFAULT_ON", "y")

    def test_zram_module_and_compressor(self):
        self.add_symbols("ZRAM", "ZRAM_BACKEND_LZO", "ZRAM_BACKEND_ZSTD")
        self.add_choice("ZRAM_DEF_COMP_LZORLE", "ZRAM_DEF_COMP_ZSTD")
        self.set_baseline_symbols(MODULES="y", ZRAM="m", ZRAM_DEF_COMP_LZORLE="y")
        self.assert_success(self.run_script("--strict", "--zram-compressor=zstd"))
        self.assert_symbol("ZRAM", "m")
        self.assert_symbol("ZRAM_BACKEND_ZSTD", "y")
        self.assert_symbol("ZRAM_DEF_COMP_ZSTD", "y")
        self.assert_symbol("ZRAM_DEF_COMP_LZORLE", "n")
        self.assert_success(self.run_script("--strict", "--zram=builtin", "--zram-compressor=lzo-rle"))
        self.assert_symbol("ZRAM", "y")
        self.assert_symbol("ZRAM_BACKEND_LZO", "y")
        self.assert_symbol("ZRAM_DEF_COMP_LZORLE", "y")

    def test_zram_module_requires_modules_without_enabling_them(self):
        self.add_symbols("ZRAM")
        result = self.run_script("--strict", "--zram=module")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("requires CONFIG_MODULES=y", result.stderr)
        self.assert_untouched()

    def test_numa_migration_mapping_across_versions(self):
        self.add_symbols("NUMA", "MIGRATION", "NUMA_BALANCING", "NUMA_BALANCING_DEFAULT_ENABLED")
        self.assert_success(self.run_script("--strict", "--numa-balancing=on"))
        self.assert_symbol("MIGRATION", "y")
        self.config.write_text(self.baseline)
        self.add_symbols("NUMA_MIGRATION")
        self.assert_success(self.run_script("--strict", "--numa-balancing=on"))
        self.assert_symbol("NUMA_MIGRATION", "y")
        self.assert_symbol("NUMA_BALANCING", "y")

    def test_kmalloc_legacy_and_new_mapping(self):
        self.add_symbols("RANDOM_KMALLOC_CACHES")
        self.assert_success(self.run_script("--strict", "--kmalloc-partition=random"))
        self.assert_symbol("RANDOM_KMALLOC_CACHES", "y")
        self.config.write_text(self.baseline)
        self.add_symbols("KMALLOC_PARTITION_CACHES", "KMALLOC_PARTITION_RANDOM", "KMALLOC_PARTITION_TYPED")
        self.assert_success(self.run_script("--strict", "--kmalloc-partition=typed"))
        self.assert_symbol("KMALLOC_PARTITION_CACHES", "y")
        self.assert_symbol("KMALLOC_PARTITION_TYPED", "y")
        self.assertNotIn("CONFIG_RANDOM_KMALLOC_CACHES=", self.config.read_text())

    def test_typed_kmalloc_on_old_kernel_fails_strictly(self):
        self.add_symbols("RANDOM_KMALLOC_CACHES")
        result = self.run_script("--strict", "--kmalloc-partition=typed")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("not supported", result.stderr)
        self.assert_untouched()

    def test_kconfig_rejects_typed_mode_without_compiler_capability(self):
        self.add_symbols("KMALLOC_PARTITION_CACHES", "KMALLOC_PARTITION_RANDOM", "KMALLOC_PARTITION_TYPED")
        result = self.run_script(
            "--strict", "--kmalloc-partition=typed", env={"DROP_SYMBOLS": "KMALLOC_PARTITION_TYPED"}
        )
        self.assertNotEqual(result.returncode, 0)
        self.assert_untouched()

    def test_tcp_algorithm_and_bbr_fq_support(self):
        self.add_symbols(
            "NET",
            "INET",
            "TCP_CONG_ADVANCED",
            "TCP_CONG_CUBIC",
            "TCP_CONG_BBR",
            "NET_SCHED",
            "NET_SCH_FQ",
        )
        self.add_choice("DEFAULT_CUBIC", "DEFAULT_BBR", "DEFAULT_RENO")
        for algorithm in ["cubic", "bbr", "reno"]:
            with self.subTest(algorithm=algorithm):
                self.assert_success(self.run_script("--strict", f"--tcp-congestion={algorithm}"))
                for other in ["cubic", "bbr", "reno"]:
                    self.assert_symbol(f"DEFAULT_{other.upper()}", "y" if other == algorithm else "n")
                if algorithm == "bbr":
                    self.assert_symbol("NET_SCH_FQ", "y")
                    self.assert_symbol("TCP_CONG_BBR", "y")

    def test_default_qdisc_control_and_dependencies(self):
        qdiscs = ["pfifo_fast", "fq", "fq_codel", "fq_pie", "codel", "sfq"]
        self.add_symbols(
            "NET",
            "NET_SCHED",
            "NET_SCH_DEFAULT",
            "NET_SCH_PIE",
            *(f"NET_SCH_{q.upper()}" for q in qdiscs if q != "pfifo_fast"),
        )
        self.add_choice(*(f"DEFAULT_{q.upper()}" for q in qdiscs))
        for qdisc in qdiscs:
            with self.subTest(qdisc=qdisc):
                self.config.write_text(self.baseline)
                self.assert_success(self.run_script("--strict", f"--default-qdisc={qdisc}"))
                self.assert_symbol("NET", "y")
                self.assert_symbol("NET_SCHED", "y")
                self.assert_symbol("NET_SCH_DEFAULT", "y")
                for other in qdiscs:
                    self.assert_symbol(f"DEFAULT_{other.upper()}", "y" if other == qdisc else "n")
                if qdisc != "pfifo_fast":
                    self.assert_symbol(f"NET_SCH_{qdisc.upper()}", "y")
                if qdisc == "fq_pie":
                    self.assert_symbol("NET_SCH_PIE", "y")
        # Protected sibling choice blocks switching under --strict.
        self.set_baseline_symbols(DEFAULT_PFIFO_FAST="y")
        before = self.config.read_bytes()
        backups = sorted(self.tree.glob(".config.bak.*"))
        result = self.run_script(
            "--strict",
            "--default-qdisc=fq_codel",
            "--protected-config-symbols=DEFAULT_PFIFO_FAST",
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("conflicts with protected CONFIG_DEFAULT_PFIFO_FAST", result.stderr)
        self.assertEqual(self.config.read_bytes(), before)
        self.assertEqual(sorted(self.tree.glob(".config.bak.*")), backups)

    def test_io_uring_off_requires_expert(self):
        self.add_symbols("IO_URING")
        result = self.run_script("--strict", "--io-uring=off")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("requires CONFIG_EXPERT=y", result.stderr)
        self.assert_untouched()
        self.set_baseline_symbols(EXPERT="y")
        self.assert_success(self.run_script("--strict", "--io-uring=off"))
        self.assert_symbol("IO_URING", "n")

    def test_protected_choice_does_not_disable_siblings(self):
        self.add_choice("NO_HZ_FULL", "NO_HZ_IDLE", "HZ_PERIODIC")
        self.set_baseline_symbols(NO_HZ_IDLE="y")
        result = self.run_script("--tick-mode=full", "--protected-config-symbols=NO_HZ_IDLE")
        self.assert_success(result)
        self.assertIn("conflicts with protected", result.stderr)
        self.assert_untouched()

    def test_expanded_pruning(self):
        # Prompts intentionally avoid the old discovery keywords.
        with (self.tree / "Kconfig").open("a") as stream:
            for sym, prompt in [
                ("RV", "Runtime Verification"),
                ("SLUB_STATS", "Enable performance statistics"),
                ("ZRAM_MEMORY_TRACKING", "Track zRam block status"),
                ("IO_URING_MOCK_FILE", "Enable io_uring mock files (Experimental)"),
            ]:
                stream.write(f'\nconfig {sym}\n\tbool "{prompt}"\n')
        self.set_baseline_symbols(RV="y", SLUB_STATS="y", ZRAM_MEMORY_TRACKING="y", IO_URING_MOCK_FILE="y")
        for args, disabled in [
            (["--prune-runtime-verification"], ["RV"]),
            (["--prune-observability"], ["RV"]),
            (["--prune-debug-trace"], ["RV", "SLUB_STATS", "ZRAM_MEMORY_TRACKING"]),
            (["--prune-selftest"], ["IO_URING_MOCK_FILE"]),
        ]:
            with self.subTest(args=args):
                self.config.write_text(self.baseline)
                self.assert_success(self.run_script("--strict", *args))
                for sym in disabled:
                    self.assert_symbol(sym, "n")

    def test_invalid_protected_symbol(self):
        result = self.run_script("--protected-config-symbols=FOO;BAR")
        self.assertNotEqual(result.returncode, 0)
        self.assert_untouched()

    def test_mixed_case_symbols_survive_config_tool_cache_and_diff(self):
        self.add_symbols("SND_SOC_AMD_ACP3x")
        self.set_baseline_symbols(SND_SOC_AMD_ACP3x="m")
        result = self.run_script("--strict", "--dry-run", "--disable-symbols=CONFIG_SND_SOC_AMD_ACP3x")
        self.assert_success(result)
        self.assertIn("CONFIG_SND_SOC_AMD_ACP3x: m -> n", result.stdout)
        self.assertNotIn("CONFIG_SND_SOC_AMD_ACP3X", result.stdout)
        self.assert_untouched()
        self.assert_success(self.run_script("--strict", "--disable-symbols=SND_SOC_AMD_ACP3x"))
        self.assert_symbol("SND_SOC_AMD_ACP3x", "n")

    def test_protected_mixed_case_symbol_is_preserved(self):
        self.add_symbols("SND_SOC_AMD_ACP3x")
        self.set_baseline_symbols(SND_SOC_AMD_ACP3x="m")
        result = self.run_script(
            "--strict", "--protected-config-symbols=SND_SOC_AMD_ACP3x", "--disable-symbols=SND_SOC_AMD_ACP3x"
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("CONFIG_SND_SOC_AMD_ACP3x requested=n final=m", result.stderr)
        self.assert_untouched()

    def test_explicit_symbol_lists_types_modules_and_conflicts(self):
        self.add_symbols("ZRAM", "IO_URING")
        self.set_baseline_symbols(MODULES="y")
        self.assert_success(self.run_script("--strict", "--module-symbols=ZRAM", "--enable-symbols=IO_URING"))
        self.assert_symbol("ZRAM", "m")
        self.assert_symbol("IO_URING", "y")
        for args in [
            ("--disable-symbols=ZRAM", "--enable-symbols=ZRAM"),
            ("--disable-symbols=ZRAM;id",),
            ("--strict", "--module-symbols=IO_URING"),
        ]:
            with self.subTest(args=args):
                before = self.config.read_bytes()
                result = self.run_script(*args)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(self.config.read_bytes(), before)

    def test_explicit_choice_member_replaces_the_current_one(self):
        # With two members on, olddefconfig keeps the last one of the file, whichever was requested.
        self.add_choice("HZ_100", "HZ_300", "HZ_1000")
        self.add_symbols("HZ", kind="int")
        for args in ((), ("--optimization-profile=server",), ("--timer-hz=100",)):
            with self.subTest(args=args):
                self.set_baseline_symbols(HZ_100="n", HZ_300="n", HZ_1000="y", HZ="1000")
                self.assert_success(self.run_script("--strict", "--enable-symbols=HZ_300", *args))
                self.assert_symbol("HZ_300", "y")
                self.assert_symbol("HZ_100", "n")
                self.assert_symbol("HZ_1000", "n")
                # Kconfig derives it from the member.
                self.assertIn("CONFIG_HZ=1000\n", self.config.read_text())
        result = self.run_script("--strict", "--enable-symbols=HZ_300", "--protected-config-symbols=HZ_1000")
        self.assert_success(result)
        self.set_baseline_symbols(HZ_300="n", HZ_1000="y")
        result = self.run_script("--strict", "--enable-symbols=HZ_300", "--protected-config-symbols=HZ_1000")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("choice CONFIG_HZ_300 conflicts with protected CONFIG_HZ_1000", result.stderr)

    def test_profile_gives_way_to_protected_choice_members(self):
        thp = [f"TRANSPARENT_HUGEPAGE_{mode}" for mode in ("ALWAYS", "MADVISE", "NEVER")]
        governors = [f"CPU_FREQ_DEFAULT_GOV_{name}" for name in ("PERFORMANCE", "SCHEDUTIL")]
        groups = {
            "HZ_1000": ["HZ_100", "HZ_300", "HZ_1000"],
            "PREEMPT_VOLUNTARY": ["PREEMPT_NONE", "PREEMPT_VOLUNTARY", "PREEMPT"],
            "HZ_PERIODIC": ["HZ_PERIODIC", "NO_HZ_IDLE", "NO_HZ_FULL"],
            "TRANSPARENT_HUGEPAGE_ALWAYS": thp,
            "CPU_FREQ_DEFAULT_GOV_SCHEDUTIL": governors,
        }
        for group in groups.values():
            self.add_choice(*group)
        self.add_symbols("TRANSPARENT_HUGEPAGE")
        self.add_symbols("HZ", kind="int")
        for args in ((), ("--protected-config-symbols=" + ",".join(groups),)):
            with self.subTest(args=args):
                self.set_baseline_symbols(
                    TRANSPARENT_HUGEPAGE="y",
                    HZ="1000",
                    **{sym: "y" if sym in groups else "n" for group in groups.values() for sym in group},
                )
                self.assert_success(self.run_script("--strict", "--optimization-profile=server", *args))
                for kept, group in groups.items():
                    for sym in group:
                        if args:
                            self.assert_symbol(sym, "y" if sym == kept else "n")
                    self.assertEqual(sum(f"CONFIG_{sym}=y\n" in self.config.read_text() for sym in group), 1, group)
        result = self.run_script("--strict", "--timer-hz=300", "--protected-config-symbols=HZ_1000")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("choice CONFIG_HZ_300 conflicts with protected CONFIG_HZ_1000", result.stderr)

    def test_profile_does_not_select_a_choice_member_disabled_explicitly(self):
        modes = [f"TRANSPARENT_HUGEPAGE_{mode}" for mode in ("ALWAYS", "MADVISE", "NEVER")]
        self.add_choice(*modes)
        self.add_symbols("TRANSPARENT_HUGEPAGE")
        self.set_baseline_symbols(TRANSPARENT_HUGEPAGE="y", **dict(zip(modes, "yyn", strict=True)))
        self.assert_success(
            self.run_script(
                "--strict", "--optimization-profile=server", "--disable-symbols=TRANSPARENT_HUGEPAGE_MADVISE"
            )
        )
        self.assert_symbol("TRANSPARENT_HUGEPAGE_ALWAYS", "y")
        self.assert_symbol("TRANSPARENT_HUGEPAGE_MADVISE", "n")

    def test_profile_leaves_alone_the_model_and_the_tick_disabled_explicitly(self):
        models = ("PREEMPT_NONE", "PREEMPT_VOLUNTARY", "PREEMPT", "PREEMPT_LAZY")
        ticks = ("HZ_PERIODIC", "NO_HZ_IDLE", "NO_HZ_FULL")
        self.add_choice(*models)
        self.add_choice(*ticks)
        self.add_symbols("PREEMPT_RT")
        capable = dict(
            EXPERT="y", ARCH_SUPPORTS_RT="y", HAVE_CONTEXT_TRACKING_USER="y", HAVE_VIRT_CPU_ACCOUNTING_GEN="y"
        )
        # The current members are not the ones that the profile would select either.
        self.set_baseline_symbols(
            **capable,
            PREEMPT_RT="n",
            **dict.fromkeys(models + ticks, "n") | dict(PREEMPT_VOLUNTARY="y", HZ_PERIODIC="y"),
        )
        for profile, disabled, expected in (
            ("server", "NO_HZ_IDLE", dict(PREEMPT_NONE="y", PREEMPT_VOLUNTARY="n", HZ_PERIODIC="y")),
            # The server profile goes on to its next model.
            ("server", "PREEMPT_NONE", dict(PREEMPT_LAZY="y", PREEMPT_VOLUNTARY="n", NO_HZ_IDLE="y")),
            ("desktop", "PREEMPT", dict(PREEMPT_VOLUNTARY="y", PREEMPT_NONE="n", NO_HZ_IDLE="y")),
            # Voluntary preemption depends on !PREEMPT_RT.
            ("realtime", "PREEMPT", dict(PREEMPT_RT="y", PREEMPT_LAZY="y", PREEMPT_VOLUNTARY="n", NO_HZ_FULL="y")),
            ("realtime", "PREEMPT_RT", dict(PREEMPT="y", PREEMPT_VOLUNTARY="n", NO_HZ_FULL="y")),
            # Without full dynticks the realtime profile uses the idle ones, as on a kernel that lacks them.
            ("realtime", "NO_HZ_FULL", dict(PREEMPT_RT="y", NO_HZ_IDLE="y", HZ_PERIODIC="n")),
        ):
            with self.subTest(profile=profile, disabled=disabled):
                self.config.write_text(self.baseline)
                self.assert_success(
                    self.run_script("--strict", f"--optimization-profile={profile}", f"--disable-symbols={disabled}")
                )
                for sym, value in (expected | {disabled: "n"}).items():
                    self.assert_symbol(sym, value)

    def test_pruning_skips_hidden_capabilities_integers_and_guarded_prompts(self):
        with (self.tree / "Kconfig").open("a") as stream:
            stream.write("""
menu "Debugging"
config ARCH_HAS_DEBUG_VM_PGTABLE
    bool "Architecture debug capability"
config INTERNAL_DEBUG
    bool
    default y
config BOOTPARAM_HUNG_TASK_PANIC
    int "Debug panic threshold"
    default 0
config SLUB_DEBUG
    bool "SLUB debugging" if EXPERT
config RealDebug_x
    bool "Device debug"
endmenu
""")
        self.set_baseline_symbols(
            ARCH_HAS_DEBUG_VM_PGTABLE="y",
            INTERNAL_DEBUG="y",
            BOOTPARAM_HUNG_TASK_PANIC="3",
            SLUB_DEBUG="y",
            RealDebug_x="y",
        )
        self.assert_success(self.run_script("--strict", "--prune-debug-trace"))
        for sym in ("ARCH_HAS_DEBUG_VM_PGTABLE", "INTERNAL_DEBUG", "SLUB_DEBUG"):
            self.assert_symbol(sym, "y")
        self.assert_symbol("BOOTPARAM_HUNG_TASK_PANIC", "3")
        self.assert_symbol("RealDebug_x", "n")
        result = self.run_script("--strict", "--disable-symbols=BOOTPARAM_HUNG_TASK_PANIC")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("not a bool/tristate", result.stderr)

    def test_pruning_honors_expert_prompt_on_target_architecture(self):
        (self.tree / "arch/x86").mkdir(parents=True)
        (self.tree / "arch/arm64").mkdir(parents=True)
        (self.tree / "arch/x86/Kconfig").write_text('config EARLY_PRINTK\n bool "Early debug" if EXPERT\n')
        (self.tree / "arch/arm64/Kconfig").write_text('config EARLY_PRINTK\n bool "Early debug"\n')
        self.set_baseline_symbols(EARLY_PRINTK="y", EXPERT="n")
        self.assert_success(self.run_script("--strict", "--prune-debug-trace", env={"ARCH": "x86"}))
        self.assert_symbol("EARLY_PRINTK", "y")
        self.set_baseline_symbols(EXPERT="y")
        self.assert_success(self.run_script("--strict", "--prune-debug-trace", env={"ARCH": "x86"}))
        self.assert_symbol("EARLY_PRINTK", "n")

    def test_pattern_discovery_ignores_foreign_architecture_prompts(self):
        self.add_kconfig(
            """
            config EARLY_PRINTK
            \tbool "Early printk" if EXPERT
        """,
            path="arch/x86/Kconfig.debug",
        )
        self.add_kconfig(
            """
            config EARLY_PRINTK
            \tbool "Activate early kernel debugging"
        """,
            path="arch/nios2/Kconfig.debug",
        )
        self.add_kconfig(
            """
            config CPU_BIG_ENDIAN
            \tbool "Build big-endian kernel (DEPRECATED)"
        """,
            path="arch/arm/mm/Kconfig",
        )
        self.add_kconfig(
            """
            config CPU_BIG_ENDIAN
            \tbool "Build big endian kernel"
        """,
            path="arch/powerpc/Kconfig",
        )
        self.set_baseline_symbols(EARLY_PRINTK="y", EXPERT="y")
        self.assert_success(self.run_script("--strict", "--prune-debug-trace", env={"ARCH": "x86"}))
        self.assert_symbol("EARLY_PRINTK", "y")
        self.set_baseline_symbols(CPU_BIG_ENDIAN="y")
        self.assert_success(self.run_script("--strict", "--prune-legacy", env={"ARCH": "powerpc"}))
        self.assert_symbol("CPU_BIG_ENDIAN", "y")

    def test_hardening_pruning_selects_none_choices_and_disables_runtime_toggles(self):
        self.add_kconfig("""
            menu "Kernel hardening options"
            choice
            \tprompt "Initialize kernel stack variables at function entry"
            config INIT_STACK_NONE
            \tbool "no automatic stack variable initialization (weakest)"
            config GCC_PLUGIN_STRUCTLEAK_BYREF_ALL
            \tbool "zero-init everything passed by reference (very strong)"
            config INIT_STACK_ALL_ZERO
            \tbool "zero-init everything (strongest and safest)"
            config INIT_STACK_ALL_PATTERN
            \tbool "pattern-init everything (strongest)"
            endchoice
            choice
            \tprompt "Randomize layout of sensitive kernel structures"
            config RANDSTRUCT_NONE
            \tbool "Disable structure layout randomization"
            config RANDSTRUCT_FULL
            \tbool "Fully randomize structure layout"
            config RANDSTRUCT_PERFORMANCE
            \tbool "Limit randomization of structure layout to cache-lines"
            endchoice
            config KSTACK_ERASE
            \tbool "Poison kernel stack before returning from syscalls"
            config KSTACK_ERASE_RUNTIME_DISABLE
            \tbool "Allow runtime disabling of kernel stack erasing"
            endmenu
        """)
        self.set_baseline_symbols(
            INIT_STACK_NONE="n",
            INIT_STACK_ALL_ZERO="y",
            INIT_STACK_ALL_PATTERN="n",
            RANDSTRUCT_NONE="n",
            RANDSTRUCT_FULL="y",
            RANDSTRUCT_PERFORMANCE="n",
            KSTACK_ERASE="y",
            KSTACK_ERASE_RUNTIME_DISABLE="n",
        )
        self.assert_success(self.run_script("--strict", "--prune-hardening"))
        self.assert_symbol("INIT_STACK_NONE", "y")
        self.assert_symbol("INIT_STACK_ALL_ZERO", "n")
        self.assert_symbol("RANDSTRUCT_NONE", "y")
        self.assert_symbol("RANDSTRUCT_FULL", "n")
        self.assert_symbol("KSTACK_ERASE", "n")
        self.assert_symbol("KSTACK_ERASE_RUNTIME_DISABLE", "n")
        # A protected hardening choice member prevents selecting the NONE sibling. Linux 6.12 also offers a GCC plugin.
        for kept, other in (
            ("INIT_STACK_ALL_ZERO", "GCC_PLUGIN_STRUCTLEAK_BYREF_ALL"),
            ("GCC_PLUGIN_STRUCTLEAK_BYREF_ALL", "INIT_STACK_ALL_ZERO"),
        ):
            with self.subTest(kept=kept):
                self.config.write_text(self.baseline)
                self.set_baseline_symbols(**{kept: "y", other: "n"})
                self.assert_success(
                    self.run_script("--strict", "--prune-hardening", f"--protected-config-symbols={kept}")
                )
                self.assert_symbol(kept, "y")
                self.assert_symbol("INIT_STACK_NONE", "n")
                self.assert_symbol("RANDSTRUCT_NONE", "y")

    def test_inverse_disable_excludes_legacy_spi_nor_swp_and_keeps_crypto_tests(self):
        self.add_kconfig("""
            config MTD_SPI_NOR_SWP_DISABLE
            \tbool "Disable SWP on any flashes (legacy behavior)"
            config CRYPTO_MANAGER_DISABLE_TESTS
            \tbool "Disable run-time self tests"
        """)
        self.set_baseline_symbols(MTD_SPI_NOR_SWP_DISABLE="y", CRYPTO_MANAGER_DISABLE_TESTS="n")
        self.assert_success(self.run_script("--strict", "--prune-legacy", "--prune-selftest"))
        self.assert_symbol("MTD_SPI_NOR_SWP_DISABLE", "n")
        self.assert_symbol("CRYPTO_MANAGER_DISABLE_TESTS", "y")

    def test_debug_coverage_observability_pruning_respects_choice_parents(self):
        self.add_kconfig("""
            menu "Compile-time checks and compiler options"
            config DEBUG_INFO_NONE
            \tbool "Disable debug information"
            config DEBUG_INFO_DWARF5
            \tbool "Generate DWARF Version 5 debuginfo"
            endmenu
            config FTRACE
            \tbool "Tracers"
            config BRANCH_PROFILE_NONE
            \tbool "No branch profiling"
            config PROFILE_ALL_BRANCHES
            \tbool "Profile all if conditionals"
        """)
        # When DEBUG_KERNEL and FTRACE are off, neither NONE choice should be requested.
        self.set_baseline_symbols(
            DEBUG_KERNEL="n",
            DEBUG_INFO_NONE="n",
            DEBUG_INFO_DWARF5="n",
            FTRACE="n",
            BRANCH_PROFILE_NONE="n",
            PROFILE_ALL_BRANCHES="n",
        )
        self.assert_success(
            self.run_script(
                "--strict", "--prune-coverage", env={"REMOVE_SYMBOLS": "DEBUG_INFO_NONE BRANCH_PROFILE_NONE"}
            )
        )
        self.assert_success(
            self.run_script("--strict", "--prune-observability", env={"REMOVE_SYMBOLS": "BRANCH_PROFILE_NONE"})
        )
        # When DEBUG_KERNEL stays on (protected), PRUNE_DEBUG_TRACE selects DEBUG_INFO_NONE.
        self.set_baseline_symbols(
            DEBUG_KERNEL="y",
            DEBUG_INFO_NONE="n",
            DEBUG_INFO_DWARF5="y",
            FTRACE="y",
            BRANCH_PROFILE_NONE="n",
            PROFILE_ALL_BRANCHES="y",
        )
        self.assert_success(
            self.run_script(
                "--strict",
                "--prune-debug-trace",
                "--protected-config-symbols=DEBUG_KERNEL",
            )
        )
        self.assert_symbol("DEBUG_KERNEL", "y")
        self.assert_symbol("DEBUG_INFO_NONE", "y")
        self.assert_symbol("DEBUG_INFO_DWARF5", "n")
        # When FTRACE stays on (protected), PRUNE_OBSERVABILITY selects BRANCH_PROFILE_NONE.
        self.config.write_text(self.baseline)
        self.assert_success(
            self.run_script(
                "--strict",
                "--prune-observability",
                "--protected-config-symbols=FTRACE",
            )
        )
        self.assert_symbol("FTRACE", "y")
        self.assert_symbol("BRANCH_PROFILE_NONE", "y")
        self.assert_symbol("PROFILE_ALL_BRANCHES", "n")
        # When PRUNE_COVERAGE runs alone with FTRACE=y, BRANCH_PROFILE_NONE is selected.
        self.config.write_text(self.baseline)
        self.assert_success(self.run_script("--strict", "--prune-coverage"))
        self.assert_symbol("FTRACE", "y")
        self.assert_symbol("BRANCH_PROFILE_NONE", "y")
        self.assert_symbol("PROFILE_ALL_BRANCHES", "n")
        # Combining PRUNE_COVERAGE with PRUNE_OBSERVABILITY or PRUNE_DEBUG_TRACE
        # disables FTRACE, so BRANCH_PROFILE_NONE must not be requested and dropped.
        for extra, removed in (
            ("--prune-observability", "BRANCH_PROFILE_NONE"),
            ("--prune-debug-trace", "DEBUG_INFO_NONE BRANCH_PROFILE_NONE"),
        ):
            with self.subTest(extra=extra):
                self.config.write_text(self.baseline)
                self.assert_success(
                    self.run_script(
                        "--strict",
                        "--prune-coverage",
                        extra,
                        env={"REMOVE_SYMBOLS": removed},
                    )
                )
                self.assert_symbol("FTRACE", "n")

    def test_legacy_pruning_preserves_af_alg_application_abi(self):
        with (self.tree / "Kconfig").open("a") as stream:
            stream.write("""
config CRYPTO_USER_API
    tristate
config CRYPTO_USER_API_SKCIPHER
    tristate "Symmetric key cipher algorithms (deprecated)"
config CRYPTO_USER_API_ENABLE_OBSOLETE
    bool "Obsolete cryptographic algorithms"
config OLD_DRIVER
    tristate "Obsolete device driver"
""")
        self.set_baseline_symbols(
            CRYPTO_USER_API="y", CRYPTO_USER_API_SKCIPHER="m", CRYPTO_USER_API_ENABLE_OBSOLETE="y", OLD_DRIVER="m"
        )
        self.assert_success(self.run_script("--strict", "--prune-legacy"))
        self.assert_symbol("CRYPTO_USER_API", "y")
        self.assert_symbol("CRYPTO_USER_API_SKCIPHER", "m")
        self.assert_symbol("CRYPTO_USER_API_ENABLE_OBSOLETE", "y")
        self.assert_symbol("OLD_DRIVER", "n")

    def test_pruning_stops_at_commented_menu_and_condition_boundaries(self):
        self.add_kconfig("""
            menu "Memory debugging"
            config INSIDE_MENU
                bool "Memory checks"
            endmenu # Memory debugging
            config STRICT_DEVMEM
                bool "Filter access to /dev/mem"
            menuconfig DIAGNOSTICS
                bool "Debug diagnostics"
            if DIAGNOSTICS
            config INSIDE_CONDITION
                bool "More checks"
            endif # DIAGNOSTICS
            config OUTSIDE_CONDITION
                bool "Keep this setting"
        """)
        self.set_baseline_symbols(
            INSIDE_MENU="y", STRICT_DEVMEM="y", DIAGNOSTICS="y", INSIDE_CONDITION="y", OUTSIDE_CONDITION="y"
        )
        self.assert_success(self.run_script("--strict", "--prune-debug-trace"))
        for sym in ("INSIDE_MENU", "INSIDE_CONDITION", "DIAGNOSTICS"):
            self.assert_symbol(sym, "n")
        for sym in ("STRICT_DEVMEM", "OUTSIDE_CONDITION"):
            self.assert_symbol(sym, "y")

    def test_pruning_preserves_transitive_selects_from_retained_features(self):
        with (self.tree / "Kconfig").open("a") as stream:
            stream.write("""
config ACTIVE_DRIVER
    bool "Required driver"
    select DEBUG_HELPER
config DEBUG_HELPER
    bool "Debug helper"
    select DEBUG_LEAF
config DEBUG_LEAF
    bool "Debug leaf"
config UNUSED_DEBUG_DRIVER
    bool "Debug driver"
    select UNUSED_DEBUG_HELPER
config UNUSED_DEBUG_HELPER
    bool "Debug helper"
""")
        self.set_baseline_symbols(
            ACTIVE_DRIVER="y", DEBUG_HELPER="y", DEBUG_LEAF="y", UNUSED_DEBUG_DRIVER="y", UNUSED_DEBUG_HELPER="y"
        )
        self.assert_success(self.run_script("--strict", "--prune-debug-trace"))
        for sym in ("ACTIVE_DRIVER", "DEBUG_HELPER", "DEBUG_LEAF"):
            self.assert_symbol(sym, "y")
        for sym in ("UNUSED_DEBUG_DRIVER", "UNUSED_DEBUG_HELPER"):
            self.assert_symbol(sym, "n")

    def test_incomplete_tree(self):
        (self.tree / "scripts/Kconfig.include").unlink()
        result = self.run_script("--check")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Incomplete kernel tree", result.stderr)
        self.assert_untouched()

    def test_single_escaped_quotes_menus_and_def_bool_prompts(self):
        with (self.tree / "Kconfig").open("a") as stream:
            stream.write(r"""
config NETFILTER_XT_MATCH_DCCP
    tristate '"dccp" protocol match support (DEPRECATED)'
config QUOTED_LEGACY
    bool "Support \"old device\" (deprecated)"
config GUARDED_LEGACY
    bool 'Deprecated guarded ABI' if EXPERT
config EXPLICIT_PROMPT
    def_bool n
    prompt 'Deprecated compatibility API'
config HIDDEN_LEGACY
    def_bool y
menu 'Legacy devices'
config MENU_CHILD
    bool 'Supported device'
config HIDDEN_QUOTED_DEFAULT
    def_bool "y"
endmenu
config REPLACEMENT
    bool 'New interface'
    help
      This replaces the deprecated old interface.
config BEFORE_CHOICE
    def_bool n
    prompt 'Regular driver' if EXPERT
choice
    prompt 'Legacy ABI selection'
config CHOICE_ITEM
    bool 'Current ABI'
endchoice
""")
        self.set_baseline_symbols(
            NETFILTER_XT_MATCH_DCCP="m",
            QUOTED_LEGACY="y",
            GUARDED_LEGACY="y",
            EXPLICIT_PROMPT="y",
            HIDDEN_LEGACY="y",
            MENU_CHILD="y",
            REPLACEMENT="y",
            BEFORE_CHOICE="y",
            CHOICE_ITEM="y",
            HIDDEN_QUOTED_DEFAULT="y",
            EXPERT="n",
        )
        self.assert_success(self.run_script("--strict", "--prune-legacy"))
        for sym in ("NETFILTER_XT_MATCH_DCCP", "QUOTED_LEGACY", "EXPLICIT_PROMPT", "MENU_CHILD"):
            self.assert_symbol(sym, "n")
        for sym in (
            "GUARDED_LEGACY",
            "HIDDEN_LEGACY",
            "REPLACEMENT",
            "BEFORE_CHOICE",
            "CHOICE_ITEM",
            "HIDDEN_QUOTED_DEFAULT",
        ):
            self.assert_symbol(sym, "y")

    def test_reviewed_help_only_rules_and_expert_visibility(self):
        symbols = (
            "GPIO_CDEV_V1",
            "SND_HDA_CTL_DEV_ID",
            "MODULE_FORCE_LOAD",
            "MODULE_FORCE_UNLOAD",
            "NFSD_FLEXFILELAYOUT",
            "CXL_MEM_RAW_COMMANDS",
            "I2C_AT91_SLAVE_EXPERIMENTAL",
            "CRYPTO_BENCHMARK",
            "MMC_TEST",
            "IOMMUFD_TEST",
            "HVC_UDBG",
        )
        self.add_symbols(*symbols)
        with (self.tree / "Kconfig").open("a") as stream:
            stream.write('\nconfig SGETMASK_SYSCALL\n bool "sgetmask/ssetmask syscalls" if EXPERT\n')
        self.set_baseline_symbols(**dict.fromkeys(symbols, "y"), SGETMASK_SYSCALL="y", EXPERT="n")
        result = self.run_script("--strict", "--prune-legacy", "--prune-dangerous", "--prune-selftest")
        self.assert_success(result)
        for sym in symbols:
            self.assert_symbol(sym, "n")
        self.assert_symbol("SGETMASK_SYSCALL", "y")
        self.assertIn("Retaining CONFIG_SGETMASK_SYSCALL", result.stdout)

    def test_nfs_profile_does_not_request_flexfile_testing(self):
        self.add_symbols("NFSD", "NFSD_V4", "NFSD_FLEXFILELAYOUT")
        self.set_baseline_symbols(NFSD_FLEXFILELAYOUT="n")
        self.assert_success(self.run_script("--strict", "--applications=nfs-server"))
        self.assert_symbol("NFSD_FLEXFILELAYOUT", "n")
        self.set_baseline_symbols(NFSD_FLEXFILELAYOUT="y")
        self.assert_success(self.run_script("--strict", "--applications=nfs-server", "--prune-dangerous"))
        self.assert_symbol("NFSD_FLEXFILELAYOUT", "n")
        self.assert_success(
            self.run_script(
                "--strict", "--applications=nfs-server", "--prune-dangerous", "--enable-symbols=NFSD_FLEXFILELAYOUT"
            )
        )
        self.assert_symbol("NFSD_FLEXFILELAYOUT", "y")

    def test_risk_controls_keep_inversion_and_override_pruning(self):
        symbols = (
            "MODULES",
            "MODULE_UNLOAD",
            "MODULE_FORCE_LOAD",
            "MODULE_FORCE_UNLOAD",
            "NFS_FS",
            "NFS_DISABLE_UDP_SUPPORT",
            "CRYPTO_USER_API_ENABLE_OBSOLETE",
            "CRYPTO_USER_API_HASH",
        )
        self.add_symbols(*symbols)
        self.set_baseline_symbols(**dict.fromkeys(symbols, "y"))
        self.set_baseline_symbols(NFS_FS="m", NFS_DISABLE_UDP_SUPPORT="n")
        before = self.config.read_bytes()
        self.assert_success(self.run_script("--strict"))
        self.assertEqual(self.config.read_bytes(), before)
        self.assert_success(
            self.run_script(
                "--strict",
                "--module-force-load=off",
                "--module-force-unload=off",
                "--nfs-udp=off",
                "--obsolete-crypto=off",
            )
        )
        for sym in ("MODULE_FORCE_LOAD", "MODULE_FORCE_UNLOAD", "CRYPTO_USER_API_ENABLE_OBSOLETE"):
            self.assert_symbol(sym, "n")
        self.assert_symbol("NFS_DISABLE_UDP_SUPPORT", "y")
        self.assert_symbol("CRYPTO_USER_API_HASH", "y")
        self.assert_success(
            self.run_script(
                "--strict", "--prune-dangerous", "--module-force-load=on", "--module-force-unload=on", "--nfs-udp=on"
            )
        )
        self.assert_symbol("MODULE_FORCE_LOAD", "y")
        self.assert_symbol("MODULE_FORCE_UNLOAD", "y")
        self.assert_symbol("NFS_DISABLE_UDP_SUPPORT", "n")

    def test_risk_controls_reject_missing_parents_invalid_modes_and_protection(self):
        self.add_symbols("MODULE_FORCE_LOAD", "MODULE_FORCE_UNLOAD", "NFS_DISABLE_UDP_SUPPORT")
        for flag in (
            "--module-force-load=on",
            "--module-force-unload=on",
            "--nfs-udp=off",
            "--obsolete-crypto=off",
            "--module-force-load=invalid",
            "--nfs-udp=auto",
        ):
            with self.subTest(flag=flag):
                result = self.run_script("--strict", flag)
                self.assertNotEqual(result.returncode, 0)
                self.assert_untouched()
        self.set_baseline_symbols(MODULE_FORCE_UNLOAD="y")
        before = self.config.read_bytes()
        result = self.run_script(
            "--strict", "--module-force-unload=off", "--protected-config-symbols=MODULE_FORCE_UNLOAD"
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.config.read_bytes(), before)

    def test_deprecated_alias_migration_preserves_replacement_and_protection(self):
        with (self.tree / "Kconfig").open("a") as stream:
            stream.write("""
config HID_THINGM
    tristate "ThingM blink(1) USB RGB LED"
    select HID_LED
config HID_LED
    tristate "USB LED support"
""")
        self.set_baseline_symbols(HID_THINGM="m", HID_LED="y")
        self.assert_success(self.run_script("--strict", "--prune-legacy"))
        self.assert_symbol("HID_THINGM", "n")
        self.assert_symbol("HID_LED", "y")
        self.set_baseline_symbols(HID_THINGM="m", HID_LED="n")
        self.assert_success(self.run_script("--strict", "--prune-legacy", "--protected-config-symbols=HID_LED"))
        self.assert_symbol("HID_THINGM", "m")
        self.assert_symbol("HID_LED", "n")
        self.assert_success(self.run_script("--strict", "--prune-legacy"))
        self.assert_symbol("HID_THINGM", "n")
        self.assert_symbol("HID_LED", "m")

    def test_alias_selected_by_retained_driver_is_not_migrated(self):
        self.add_symbols("HID_THINGM", "HID_LED")
        with (self.tree / "Kconfig").open("a") as stream:
            stream.write('\nconfig PARENT\n bool "Required parent"\n select HID_THINGM\n')
        self.set_baseline_symbols(PARENT="y", HID_THINGM="y", HID_LED="y")
        self.assert_success(self.run_script("--strict", "--prune-legacy"))
        self.assert_symbol("HID_THINGM", "y")

    def test_audit_mode_accepts_incomplete_tree_without_make_or_writes(self):
        (self.tree / "Makefile").unlink()
        with (self.tree / "Kconfig").open("a") as stream:
            stream.write('\nconfig REVIEW_ME\n bool "Device"\n help\n   This is deprecated.\n')
        self.assert_success(result := self.run_script("--audit-kconfig", "--prune-legacy"))
        self.assertIn("CONFIG_REVIEW_ME", result.stdout)
        self.assert_untouched()
        self.assertFalse((self.root / "make.log").exists())

    def test_missing_config_tool_is_not_generated(self):
        (self.tree / "scripts/config").unlink()
        result = self.run_script()
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse((self.root / "make.log").exists())
        self.assert_untouched()

    def test_config_tool_failure_rolls_back(self):
        result = self.run_script("--prune-sanitizers", "--sched-cache=on", env={"FAIL_CONFIG": "SCHED_CACHE"})
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("scripts/config failed", result.stderr)
        self.assert_untouched()

    def test_olddefconfig_failure_rolls_back(self):
        result = self.run_script("--prune-sanitizers", env={"FAIL_MAKE": "1"})
        self.assertNotEqual(result.returncode, 0)
        self.assert_untouched()

    def test_missing_normalized_config_is_fatal(self):
        result = self.run_script("--sched-cache=off", env={"DELETE_TEMP": "1"})
        self.assertNotEqual(result.returncode, 0)
        self.assert_untouched()

    def test_sigterm_cleans_up_without_committing(self):
        result = self.run_script("--prune-sanitizers", env={"SIGNAL_PARENT": "1"})
        self.assertEqual(result.returncode, 143)
        self.assert_untouched()

    def test_dry_run_changes_and_cleanup(self):
        result = self.run_script("--dry-run", "--sched-cache=on")
        self.assert_success(result)
        self.assertIn("CONFIG_SCHED_CACHE: n -> y", result.stdout)
        self.assert_untouched()

    def test_dry_run_never_probes_modules(self):
        result = self.run_script("--dry-run", "--prune-unused-modules")
        self.assert_success(result)
        self.assertIn("dry-run: active module probing is skipped", result.stdout)
        calls = (self.root / "make.log").read_text().splitlines()
        self.assertEqual(len(calls), 1)
        self.assertTrue(calls[0].endswith(" olddefconfig"))
        self.assert_untouched()

    def test_strict_rejects_dependency_reversal(self):
        result = self.run_script("--strict", "--sched-cache=on", env={"DROP_SYMBOLS": "SCHED_CACHE"})
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("requested=y final=n", result.stderr)
        self.assert_untouched()

    def test_non_strict_reports_dependency_reversal(self):
        result = self.run_script("--sched-cache=on", env={"DROP_SYMBOLS": "SCHED_CACHE"})
        self.assert_success(result)
        self.assertIn("Unmet request", result.stderr)

    def test_strict_accepts_satisfied_request(self):
        self.assert_success(self.run_script("--strict", "--sched-cache=on"))

    def test_strict_protects_against_indirect_changes(self):
        result = self.run_script("--strict", env={"DROP_SYMBOLS": "ARCH_PKEY_BITS"})
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Protected symbol changed", result.stderr)
        self.assert_untouched()

    def test_protected_explicit_request_conflict(self):
        result = self.run_script("--strict", "--sched-cache=on", "--protected-config-symbols=SCHED_CACHE")
        self.assertNotEqual(result.returncode, 0)
        self.assert_untouched()

    def test_absent_but_defined_children_can_be_enabled(self):
        result = self.run_script("--applications=docker")
        self.assert_success(result)
        self.assertIn("CONFIG_CGROUPS=y", self.config.read_text())
        self.assertIn("CONFIG_CGROUP_PIDS=y", self.config.read_text())

    def test_desktop_apps_preserve_modular_drivers_and_explicit_overrides(self):
        self.add_symbols(
            "DRM",
            "DRM_AMDGPU",
            "HSA_AMD",
            "HSA_AMD_SVM",
            "FUSE_FS",
            "SND_USB_AUDIO",
            "USB_VIDEO_CLASS",
            "HIDRAW",
            "INOTIFY_USER",
            "USER_NS",
            "SECCOMP",
            "TUN",
            "WIREGUARD",
        )
        drivers = dict.fromkeys(("DRM_AMDGPU", "FUSE_FS", "SND_USB_AUDIO", "USB_VIDEO_CLASS"), "m")
        self.set_baseline_symbols(**drivers, WIREGUARD="n", HIDRAW="n")
        args = ("--strict", "--video-support=amd", "--applications=desktop,multimedia,rocm,nebula,warp")
        self.assert_success(self.run_script(*args))
        for symbol in drivers:
            self.assert_symbol(symbol, "m")
        for symbol in ("HSA_AMD", "HSA_AMD_SVM", "HIDRAW", "INOTIFY_USER", "USER_NS", "SECCOMP", "TUN"):
            self.assert_symbol(symbol, "y")
        self.assert_symbol("WIREGUARD", "n")
        self.assert_success(self.run_script(*args, "--disable-symbols=HIDRAW"))
        self.assert_symbol("HIDRAW", "n")

    def test_warp_profile_enables_policy_routing_and_nftables(self):
        self.add_symbols(
            "TUN", "IP_MULTIPLE_TABLES", "IPV6_MULTIPLE_TABLES", "NF_TABLES", "NF_TABLES_INET", "NFT_REJECT_INET"
        )
        self.set_baseline_symbols(
            TUN="n",
            IP_MULTIPLE_TABLES="n",
            IPV6_MULTIPLE_TABLES="n",
            NF_TABLES="n",
            NF_TABLES_INET="n",
            NFT_REJECT_INET="n",
        )
        self.assert_success(self.run_script("--strict", "--applications=nebula"))
        self.assert_symbol("TUN", "y")
        self.assert_symbol("IPV6_MULTIPLE_TABLES", "n")
        self.assert_success(self.run_script("--strict", "--applications=warp"))
        for symbol in (
            "TUN",
            "IP_MULTIPLE_TABLES",
            "IPV6_MULTIPLE_TABLES",
            "NF_TABLES",
            "NF_TABLES_INET",
            "NFT_REJECT_INET",
        ):
            self.assert_symbol(symbol, "y")

    def test_python_profile_enables_remote_debugging_syscalls(self):
        self.add_symbols("CROSS_MEMORY_ATTACH", "DNOTIFY")
        self.set_baseline_symbols(CROSS_MEMORY_ATTACH="n", DNOTIFY="n")
        self.assert_success(self.run_script("--strict", "--applications=python"))
        self.assert_symbol("CROSS_MEMORY_ATTACH", "y")
        self.assert_symbol("DNOTIFY", "y")
        self.assert_success(self.run_script("--strict", "--applications=python", "--disable-symbols=DNOTIFY"))
        self.assert_symbol("DNOTIFY", "n")

    def write_tree_version(self, version, patchlevel):
        (self.tree / "Makefile").write_text(f"VERSION = {version}\nPATCHLEVEL = {patchlevel}\nSUBLEVEL = 0\n")

    def test_hvo_default_is_disabled_before_7_2(self):
        sym = "HUGETLB_PAGE_OPTIMIZE_VMEMMAP_DEFAULT_ON"
        self.add_symbols(sym)
        self.set_baseline_symbols(**{sym: "y"})
        # The fixture Makefile has no version, which counts as affected.
        for version, expected in ((None, "n"), ((6, 18), "n"), ((7, 1), "n"), ((7, 2), "y"), ((8, 0), "y")):
            with self.subTest(version=version):
                self.config.write_text(self.baseline)
                if version:
                    self.write_tree_version(*version)
                result = self.run_script("--strict")
                self.assert_success(result)
                self.assert_symbol(sym, expected)
                self.assertEqual("Disabling HVO by default" in result.stdout, expected == "n")

    def test_hvo_default_explicit_request_requires_7_2(self):
        sym = "HUGETLB_PAGE_OPTIMIZE_VMEMMAP_DEFAULT_ON"
        self.add_symbols(sym)
        self.set_baseline_symbols(**{sym: "n"})
        self.write_tree_version(6, 18)
        result = self.run_script("--strict", f"--enable-symbols={sym}")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(f"CONFIG_{sym}=y is only allowed from Linux 7.2 (tree: 6.18)", result.stderr)
        self.assert_untouched()
        result = self.run_script(f"--enable-symbols={sym}")
        self.assert_success(result)
        self.assertIn("only allowed from Linux 7.2", result.stderr)
        self.assert_untouched()
        self.write_tree_version(7, 2)
        self.assert_success(self.run_script("--strict", f"--enable-symbols={sym}"))
        self.assert_symbol(sym, "y")

    def test_hvo_default_protected_before_7_2_is_kept_but_rejected(self):
        sym = "HUGETLB_PAGE_OPTIMIZE_VMEMMAP_DEFAULT_ON"
        self.add_symbols(sym)
        self.set_baseline_symbols(**{sym: "y"})
        self.write_tree_version(6, 18)
        protect = f"--protected-config-symbols={sym}"
        for args in ((protect,), (protect, f"--enable-symbols={sym}")):
            with self.subTest(args=args):
                result = self.run_script("--strict", *args)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(result.stderr.count("only allowed from Linux 7.2 (tree: 6.18)"), 1)
                self.assertNotIn("Disabling HVO by default", result.stdout)
                self.assert_untouched()
        result = self.run_script(protect)
        self.assert_success(result)
        self.assertIn(f"protected CONFIG_{sym}=y is only allowed from Linux 7.2", result.stderr)
        self.assert_symbol(sym, "y")
        self.write_tree_version(7, 2)
        result = self.run_script("--strict", protect)
        self.assert_success(result)
        self.assertNotIn("only allowed from Linux 7.2", result.stderr)

    def test_server_profile_defaults_hvo_on_from_7_2_when_hugetlbfs_is_on(self):
        sym = "HUGETLB_PAGE_OPTIMIZE_VMEMMAP_DEFAULT_ON"
        self.add_symbols("HUGETLBFS", sym)
        self.set_baseline_symbols(HUGETLBFS="y", **{sym: "n"})
        self.write_tree_version(7, 2)
        result = self.run_script("--strict", "--optimization-profile=server")
        self.assert_success(result)
        self.assert_symbol(sym, "y")
        self.assertIn(f"Enabling: CONFIG_{sym}", result.stdout)
        for profile in ("desktop", "realtime"):
            with self.subTest(profile=profile):
                self.config.write_text(self.baseline)
                result = self.run_script("--strict", f"--optimization-profile={profile}")
                self.assert_success(result)
                self.assert_symbol(sym, "n")
                self.assertNotIn(f"Enabling: CONFIG_{sym}", result.stdout)
        self.config.write_text(self.baseline)
        result = self.run_script("--strict", "--optimization-profile=server", f"--disable-symbols={sym}")
        self.assert_success(result)
        self.assert_symbol(sym, "n")
        self.assertNotIn(f"Enabling: CONFIG_{sym}", result.stdout)
        enabled = self.baseline
        self.set_baseline_symbols(**{sym: "y"})
        for version in (None, (6, 18), (7, 1)):
            with self.subTest(version=version):
                self.config.write_text(self.baseline)
                if version:
                    self.write_tree_version(*version)
                else:
                    (self.tree / "Makefile").write_text("# test fixture\n")
                result = self.run_script("--strict", "--optimization-profile=server")
                self.assert_success(result)
                self.assert_symbol(sym, "n")
                self.assertIn("Disabling HVO by default", result.stdout)
                self.assertNotIn(f"Enabling: CONFIG_{sym}", result.stdout)
        self.baseline = enabled
        self.config.write_text(enabled)
        self.set_baseline_symbols(HUGETLBFS="n", **{sym: "n"})
        self.write_tree_version(7, 2)
        self.assert_success(self.run_script("--strict", "--optimization-profile=server"))
        self.assert_symbol("HUGETLBFS", "n")
        self.assert_symbol(sym, "n")
        self.config.write_text(self.baseline)
        result = self.run_script("--strict", "--applications=qemu")
        self.assert_success(result)
        self.assert_symbol("HUGETLBFS", "y")
        self.assert_symbol(sym, "n")
        self.config.write_text(self.baseline)
        result = self.run_script("--strict", "--optimization-profile=server", "--applications=qemu")
        self.assert_success(result)
        self.assert_symbol("HUGETLBFS", "y")
        self.assert_symbol(sym, "y")

    def test_server_hvo_stays_off_when_its_dependency_is_off(self):
        sym = "HUGETLB_PAGE_OPTIMIZE_VMEMMAP_DEFAULT_ON"
        parent = "HUGETLB_PAGE_OPTIMIZE_VMEMMAP"
        self.add_kconfig(f"""
            config HUGETLBFS
            \tbool "HugeTLB file system support"
            config {parent}
            \tbool
            config {sym}
            \tbool "HugeTLB Vmemmap Optimization (HVO) defaults to on"
            \tdepends on {parent}
        """)
        self.set_baseline_symbols(HUGETLBFS="y", **{parent: "n", sym: "n"})
        self.write_tree_version(7, 2)
        result = self.run_script("--strict", "--optimization-profile=server")
        self.assert_success(result)
        self.assert_symbol(sym, "n")
        self.assertNotIn(f"Enabling: CONFIG_{sym}", result.stdout)
        self.config.write_text(self.baseline)
        self.set_baseline_symbols(**{parent: "y"})
        result = self.run_script("--strict", "--optimization-profile=server")
        self.assert_success(result)
        self.assert_symbol(sym, "y")

    def test_xfs_features_follow_the_mounts_of_the_live_native_host(self):
        features = {"XFS_SUPPORT_V4": "y", "XFS_SUPPORT_ASCII_CI": "y"}
        self.add_symbols(*features)
        self.write_tool(self.root / "bin/findmnt", '#!/bin/sh\nprintf "%b" "$XFS_MOUNTS"\n')
        self.write_tool(self.root / "bin/xfs_info", '#!/bin/sh\n[ "$1" = /bad ] || echo "crc=${1#/v} ascii-ci=0"\n')
        off = dict.fromkeys(features, "n")
        for mounts, env, expected in (
            ("/v1\\n", {}, off),
            ("/v1\\n/v0\\n", {}, off | {"XFS_SUPPORT_V4": "y"}),
            ("/v1\\n/bad\\n", {}, features),
            ("", {}, features),
            ("/v1\\n", {"KC_HOST_ROOT": str(self.root / "captured-host")}, features),
            ("/v1\\n", {"CROSS_COMPILE": "aarch64-linux-gnu-"}, features),
        ):
            with self.subTest(mounts=mounts, env=env):
                self.set_baseline_symbols(**features)
                self.assert_success(self.run_script("--strict", env=env | {"XFS_MOUNTS": mounts}))
                for sym, value in expected.items():
                    self.assert_symbol(sym, value)

    def test_new_application_profiles_respect_protection_and_none(self):
        self.add_symbols("HIDRAW", "TUN")
        self.set_baseline_symbols(HIDRAW="n", TUN="n")
        self.assert_success(
            self.run_script("--strict", "--applications=multimedia,nebula", "--protected-config-symbols=HIDRAW,TUN")
        )
        self.assert_symbol("HIDRAW", "n")
        self.assert_symbol("TUN", "n")
        for profiles in ("none,desktop", "rocm,none"):
            self.assertNotEqual(self.run_script(f"--applications={profiles}").returncode, 0)

    def test_firewalld_nat_does_not_force_legacy_tables_on_new_kernels(self):
        self.add_symbols("IP_NF_NAT", "IP6_NF_NAT", "NF_TABLES", "NFT_NAT")
        self.assert_success(self.run_script("--strict", "--applications=firewalld"))
        self.assert_symbol("IP_NF_NAT", "y")
        self.add_symbols("NETFILTER_XTABLES_LEGACY")
        self.set_baseline_symbols(IP_NF_NAT="n", IP6_NF_NAT="n", NETFILTER_XTABLES_LEGACY="n")
        self.assert_success(self.run_script("--strict", "--applications=firewalld"))
        for symbol in ("IP_NF_NAT", "IP6_NF_NAT", "NETFILTER_XTABLES_LEGACY"):
            self.assert_symbol(symbol, "n")
        self.assert_symbol("NFT_NAT", "y")

    def test_firewalld_filters_bridged_traffic_only_with_a_bridge(self):
        filters = ("BRIDGE_NETFILTER", "NF_TABLES_BRIDGE", "NF_CONNTRACK_BRIDGE")
        self.add_symbols("BRIDGE", *filters)
        for bridge, args, expected in (
            ("n", ("--applications=firewalld",), "n"),
            ("y", ("--applications=firewalld",), "y"),
            ("n", ("--applications=firewalld,docker",), "y"),
            ("n", ("--applications=firewalld", "--enable-symbols=BRIDGE"), "y"),
        ):
            with self.subTest(bridge=bridge, args=args):
                self.set_baseline_symbols(BRIDGE=bridge, **dict.fromkeys(filters, "n"))
                self.assert_success(self.run_script("--strict", *args))
                for sym in filters:
                    self.assert_symbol(sym, expected)

    def test_uefi_support_registers_the_pstore_backend_only_with_pstore(self):
        self.add_symbols("EFI", "PSTORE")
        self.add_kconfig("""
            config EFI_VARS_PSTORE
            \ttristate "Register efivars backend for pstore"
            \tdepends on PSTORE
        """)
        for pstore in ("n", "y"):
            with self.subTest(pstore=pstore):
                self.set_baseline_symbols(EFI="n", PSTORE=pstore, EFI_VARS_PSTORE="n")
                self.assert_success(self.run_script("--strict", "--uefi-support=on"))
                self.assert_symbol("EFI", "y")
                self.assert_symbol("EFI_VARS_PSTORE", pstore)

    def test_nouveau_does_not_add_the_fbdev_driver_of_the_same_cards(self):
        self.add_symbols("DRM", "DRM_NOUVEAU", "DRM_I915", "FB_NVIDIA")
        for option, current, expected in (("nouveau", "n", "n"), ("nouveau", "y", "y"), ("intel", "y", "n")):
            with self.subTest(option=option, current=current):
                self.set_baseline_symbols(DRM="y", DRM_NOUVEAU="n", DRM_I915="n", FB_NVIDIA=current)
                self.assert_success(self.run_script("--strict", f"--video-support={option}"))
                self.assert_symbol("DRM_NOUVEAU", "y" if option == "nouveau" else "n")
                self.assert_symbol("FB_NVIDIA", expected)

    def test_docker_uses_nft_compat_unless_the_legacy_profile_is_added(self):
        nft = (
            "NFT_COMPAT",
            "NETFILTER_XT_MATCH_ADDRTYPE",
            "NETFILTER_XT_MATCH_CONNTRACK",
            "NETFILTER_XT_NAT",
            "NETFILTER_XT_TARGET_MASQUERADE",
        )
        legacy = (
            "NETFILTER_XTABLES_LEGACY",
            "IP_NF_IPTABLES_LEGACY",
            "IP6_NF_IPTABLES_LEGACY",
            "IP_NF_FILTER",
            "IP_NF_NAT",
            "IP6_NF_NAT",
            "IP_NF_RAW",
            "IP6_NF_RAW",
        )
        self.add_symbols(*nft, *legacy)
        self.set_baseline_symbols(**dict.fromkeys(nft + legacy, "n"))
        result = self.run_script("--strict", "--prune-legacy", "--applications=docker")
        self.assert_success(result)
        self.assertIn("add the iptables-legacy profile", result.stdout)
        for symbol in nft:
            self.assert_symbol(symbol, "y")
        for symbol in legacy:
            self.assert_symbol(symbol, "n")
        result = self.run_script("--strict", "--prune-legacy", "--applications=docker,iptables-legacy")
        self.assert_success(result)
        self.assertNotIn("add the iptables-legacy profile", result.stdout)
        for symbol in legacy:
            self.assert_symbol(symbol, "y")

    def test_legacy_firewall_targets_do_not_need_compatibility_wrappers(self):
        targets = ("NETFILTER_XT_TARGET_MASQUERADE", "NETFILTER_XT_TARGET_HL")
        wrappers = ("IP_NF_TARGET_MASQUERADE", "IP_NF_TARGET_TTL")
        self.add_symbols("MODULES")
        self.add_symbols(*targets, *wrappers, kind="tristate")
        for profile in ("iptables-legacy", "docker,iptables-legacy", "firehol"):
            with self.subTest(profile=profile):
                self.set_baseline_symbols(MODULES="y", **dict.fromkeys(targets + wrappers, "n"))
                self.assert_success(
                    self.run_script(
                        "--strict",
                        "--prune-legacy",
                        f"--applications={profile}",
                        "--disable-symbols=" + ",".join(wrappers),
                    )
                )
                for symbol in targets:
                    self.assert_symbol(symbol, "m")
                for symbol in wrappers:
                    self.assert_symbol(symbol, "n")

    def test_tunnel_profiles_do_not_pin_the_hidden_udp_tunnel(self):
        self.add_kconfig("""
            config NET_UDP_TUNNEL
            \ttristate
        """)
        self.add_symbols("OPENVSWITCH", "VXLAN", "WIREGUARD", kind="tristate")
        self.add_symbols("MODULES")
        self.set_baseline_symbols(MODULES="y", NET_UDP_TUNNEL="m", VXLAN="m")
        result = self.run_script("--strict", "--applications=openvswitch,wireguard")
        self.assert_success(result)
        self.assertNotIn("CONFIG_NET_UDP_TUNNEL", result.stdout)
        self.assert_symbol("VXLAN", "m")

    def test_fixed_prune_lists_keep_symbols_selected_by_enabled_features(self):
        self.add_kconfig("""
            config OPENVSWITCH
            \ttristate "Open vSwitch"
            \tselect MPLS
            config MPLS
            \tbool "MultiProtocol Label Switching"
            config TIPC
            \ttristate "The TIPC Protocol"
        """)
        self.set_baseline_symbols(OPENVSWITCH="m", MPLS="y", TIPC="m")
        result = self.run_script("--strict", "--prune-unused-net")
        self.assert_success(result)
        self.assertIn("Retaining CONFIG_MPLS: selected by enabled CONFIG_OPENVSWITCH", result.stdout)
        self.assert_symbol("MPLS", "y")
        self.assert_symbol("TIPC", "n")
        # A profile that enables Open vSwitch also overrides the earlier prune.
        self.set_baseline_symbols(OPENVSWITCH="n", MPLS="y")
        self.assert_success(self.run_script("--strict", "--prune-unused-net", "--applications=openvswitch"))
        self.assert_symbol("OPENVSWITCH", "y")
        self.assert_symbol("MPLS", "y")

    def test_a_select_whose_condition_is_off_does_not_keep_the_symbol(self):
        self.add_kconfig("""
            config OPENVSWITCH
            \ttristate "Open vSwitch"
            \tselect MPLS if UNUSED
            config UNUSED
            \tbool "Unused"
            config MPLS
            \tbool "MultiProtocol Label Switching"
            config TIPC
            \ttristate "The TIPC Protocol"
        """)
        for unused, kept in (("n", False), ("m", True), ("y", True)):
            with self.subTest(unused=unused):
                self.set_baseline_symbols(OPENVSWITCH="m", UNUSED=unused, MPLS="y", TIPC="m")
                result = self.run_script("--strict", "--prune-unused-net")
                self.assert_success(result)
                self.assertEqual("Retaining CONFIG_MPLS" in result.stdout, kept)
                self.assert_symbol("MPLS", "y" if kept else "n")
                self.assert_symbol("TIPC", "n")

    def test_an_imply_does_not_keep_a_pruned_symbol(self):
        self.add_kconfig("""
            config OPENVSWITCH
            \ttristate "Open vSwitch"
            \timply MPLS if UNUSED
            config UNUSED
            \tbool "Unused"
            config MPLS
            \tbool "MultiProtocol Label Switching"
            config TIPC
            \ttristate "The TIPC Protocol"
        """)
        self.set_baseline_symbols(OPENVSWITCH="m", UNUSED="y", MPLS="y", TIPC="m")
        result = self.run_script("--strict", "--prune-unused-net")
        self.assert_success(result)
        self.assertNotIn("Retaining CONFIG_MPLS", result.stdout)
        self.assert_symbol("MPLS", "n")
        self.assert_symbol("TIPC", "n")

    def test_an_unmet_disable_names_an_imply_whose_condition_holds(self):
        self.add_kconfig("""
            config PARENT
            \tbool "Parent"
            \timply CHILD if NEED
            \tselect OTHER
            config NEED
            \tbool "Need"
            config CHILD
            \tbool "Child"
            config OTHER
            \tbool "Other"
        """)
        config = kernel_config.KernelConfig(self.tree, self.config, kernel_config.Options(), set())
        config.load_metadata()
        config.before = {}
        config.protected = set()
        config.values = {"PARENT": "y", "NEED": "y", "CHILD": "y", "OTHER": "y"}
        config.requests = {"CHILD": "n", "OTHER": "n"}
        buffer = io.StringIO()
        with contextlib.redirect_stderr(buffer):
            config.verify()
        text = buffer.getvalue()
        child = next(line for line in text.splitlines() if "CONFIG_CHILD" in line)
        other = next(line for line in text.splitlines() if "CONFIG_OTHER" in line)
        self.assertIn("implied by: PARENT=y", child)
        self.assertNotIn("selected by", child)
        self.assertIn("selected by: PARENT=y", other)
        self.assertNotIn("implied by", other)
        config.values["NEED"] = "n"
        buffer = io.StringIO()
        with contextlib.redirect_stderr(buffer):
            config.verify()
        child = next(line for line in buffer.getvalue().splitlines() if "CONFIG_CHILD" in line)
        self.assertNotIn("implied by", child)

    def test_a_select_whose_condition_cannot_be_decided_still_keeps_the_symbol(self):
        self.add_kconfig("""
            config OPENVSWITCH
            \ttristate "Open vSwitch"
            \tselect MPLS if UNUSED = y
            config MPLS
            \tbool "MultiProtocol Label Switching"
        """)
        self.set_baseline_symbols(OPENVSWITCH="m", MPLS="y")
        result = self.run_script("--strict", "--prune-unused-net")
        self.assert_success(result)
        self.assertIn("Retaining CONFIG_MPLS: selected by enabled CONFIG_OPENVSWITCH", result.stdout)
        self.assert_symbol("MPLS", "y")

    def test_an_unmet_disable_ignores_a_select_whose_condition_is_off(self):
        self.add_kconfig("""
            config PARENT
            \tbool "Parent"
            \tselect CHILD if NEED
            \tselect OTHER if !NEED
            config NEED
            \tbool "Need"
            config CHILD
            \tbool "Child"
            config OTHER
            \tbool "Other"
        """)
        config = kernel_config.KernelConfig(self.tree, self.config, kernel_config.Options(), set())
        config.load_metadata()
        config.before = {}
        config.protected = set()
        config.values = {"PARENT": "y", "NEED": "y", "CHILD": "y", "OTHER": "y"}
        config.requests = {"CHILD": "n", "OTHER": "n"}
        buffer = io.StringIO()
        with contextlib.redirect_stderr(buffer):
            config.verify()
        text = buffer.getvalue()
        child = next(line for line in text.splitlines() if "CONFIG_CHILD" in line)
        other = next(line for line in text.splitlines() if "CONFIG_OTHER" in line)
        self.assertIn("selected by: PARENT=y", child)
        self.assertNotIn("selected by", other)

    def test_every_fixed_prune_list_keeps_symbols_selected_by_enabled_features(self):
        self.add_kconfig("""
            config KGDB_HONOUR_BLOCKLIST
            \tbool "KGDB: use kprobe blocklist to prohibit unsafe breakpoints"
            \tselect KPROBES
            config KPROBES
            \tbool "Kprobes"
            config KGDB_SERIAL_CONSOLE
            \ttristate "KGDB: use kgdb over the serial console"
            \tselect MAGIC_SYSRQ
            config MAGIC_SYSRQ
            \tbool "Magic SysRq key"
        """)
        for option, sym, selector in (
            ("--prune-bpf", "KPROBES", "KGDB_HONOUR_BLOCKLIST"),
            ("--prune-observability", "MAGIC_SYSRQ", "KGDB_SERIAL_CONSOLE"),
        ):
            with self.subTest(option=option):
                self.set_baseline_symbols(**{sym: "y", selector: "y"})
                result = self.run_script("--strict", option)
                self.assert_success(result)
                self.assertIn(f"Retaining CONFIG_{sym}: selected by enabled CONFIG_{selector}", result.stdout)
                self.assert_symbol(sym, "y")
                self.set_baseline_symbols(**{sym: "y", selector: "n"})
                self.assert_success(self.run_script("--strict", option))
                self.assert_symbol(sym, "n")

    def test_a_selector_that_goes_away_with_the_prune_keeps_nothing(self):
        self.add_kconfig("""
            config NOTIFIER_ERROR_INJECTION
            \ttristate "Notifier errors"
            \tdepends on TRACING
            \tselect DEBUG_FS
            config TRACING
            \tbool "Tracing"
            config DEBUG_FS
            \tbool "Debug Filesystem"
        """)
        self.set_baseline_symbols(NOTIFIER_ERROR_INJECTION="y", TRACING="y", DEBUG_FS="y")
        env = {"DEFAULT_ON": "NOTIFIER_ERROR_INJECTION:TRACING"}
        self.assert_success(self.run_script("--strict", "--prune-observability", env=env))
        self.assert_symbol("DEBUG_FS", "n")

    def test_debug_trace_pruning_does_not_open_debugfs(self):
        members = ("DEBUG_FS_ALLOW_ALL", "DEBUG_FS_DISALLOW_MOUNT", "DEBUG_FS_ALLOW_NONE")
        self.add_choice(*members)
        for chosen in members:
            with self.subTest(chosen=chosen):
                self.set_baseline_symbols(**{sym: "y" if sym == chosen else "n" for sym in members})
                self.assert_success(self.run_script("--strict", "--prune-debug-trace"))
                self.assert_symbol(chosen, "y")

    def test_debug_trace_pruning_keeps_the_iptables_raw_table(self):
        self.add_kconfig("""
            config IP_NF_RAW
            \ttristate  'raw table support (required for NOTRACK/TRACE)'
            config NETFILTER_XT_TARGET_TRACE
            \ttristate  '"TRACE" target support'
        """)
        self.set_baseline_symbols(IP_NF_RAW="m", NETFILTER_XT_TARGET_TRACE="m")
        self.assert_success(self.run_script("--strict", "--prune-debug-trace"))
        self.assert_symbol("IP_NF_RAW", "m")
        self.assert_symbol("NETFILTER_XT_TARGET_TRACE", "n")

    def test_debug_trace_pruning_removes_dm_block_manager_locking(self):
        # Its prompt ("Block manager locking") does not say debug; the fixed list catches it.
        self.add_kconfig("""
            config DM_DEBUG_BLOCK_MANAGER_LOCKING
            \tbool "Block manager locking"
        """)
        self.set_baseline_symbols(DM_DEBUG_BLOCK_MANAGER_LOCKING="y")
        self.assert_success(self.run_script("--strict", "--prune-debug-trace"))
        self.assert_symbol("DM_DEBUG_BLOCK_MANAGER_LOCKING", "n")

    def test_tpm_on_leaves_tpm2_hmac_to_the_baseline(self):
        self.add_symbols(
            "TCG_TPM", "HW_RANDOM_TPM", "TCG_TIS_CORE", "TCG_TIS", "TCG_CRB", "TCG_VTPM_PROXY", "TCG_TPM2_HMAC"
        )
        env = self.make_host_root()
        tpm = Path(env["KC_HOST_ROOT"]) / "sys/class/tpm/tpm0"
        tpm.mkdir(parents=True)
        (tpm / "tpm_version_major").write_text("2\n")
        for baseline in ("n", "y"):
            with self.subTest(baseline=baseline):
                self.set_baseline_symbols(TCG_CRB="n", TCG_TPM2_HMAC=baseline)
                result = self.run_script("--strict", "--tpm-support=on", env=env)
                self.assert_success(result)
                self.assert_symbol("TCG_CRB", "y")
                self.assert_symbol("TCG_TPM2_HMAC", baseline)
                self.assertNotIn("CONFIG_TCG_TPM2_HMAC", result.stdout)

    def test_tpm_is_a_random_source_only_where_kconfig_allows_it(self):
        self.add_symbols("TCG_TPM", "HW_RANDOM", kind="tristate")
        self.add_symbols("HW_RANDOM_TPM")
        for chip, core, expected in (
            ("y", "y", "y"),
            ("y", "m", "n"),
            ("m", "m", "y"),
            ("m", "y", "y"),
            ("y", "n", "n"),
        ):
            with self.subTest(chip=chip, core=core):
                self.set_baseline_symbols(TCG_TPM=chip, HW_RANDOM=core, HW_RANDOM_TPM="n")
                # Without a TPM in the host: "on" does not depend on it.
                self.assert_success(self.run_script("--strict", "--tpm-support=on", env=self.make_host_root()))
                self.assert_symbol("HW_RANDOM_TPM", expected)

    def test_tpm_transport_of_a_built_in_driver(self):
        # Without a module link, sysfs only has the name in the driver structure.
        host = Path(self.make_host_root()["KC_HOST_ROOT"])
        link = host / "sys/class/tpm/tpm0/device/driver"
        link.parent.mkdir(parents=True)
        config = SimpleNamespace(host=kernel_config.Host(host))
        for driver, symbol in (
            ("tpm_tis", "TCG_TIS"),
            ("tpm_inf_pnp", "TCG_INFINEON"),
            ("cr50_i2c", "TCG_TIS_I2C_CR50"),
            ("st33zp24-i2c", "TCG_TIS_ST33ZP24_I2C"),
            ("st33zp24-spi", "TCG_TIS_ST33ZP24_SPI"),
            ("ftpm-tee", "TCG_FTPM_TEE"),
            ("optee-ftpm", "TCG_FTPM_TEE"),
            ("ffa-crb", "TCG_ARM_CRB_FFA"),
        ):
            with self.subTest(driver=driver):
                link.unlink(missing_ok=True)
                link.symlink_to(f"/sys/bus/platform/drivers/{driver}")
                self.assertIn(symbol, kernel_config.KernelConfig.tpm_transports(config, ["tpm0"])[0])

    def test_tpm_auto_detects_specific_transport_without_forcing_vtpm_proxy(self):
        self.add_symbols(
            "TCG_TPM",
            "HW_RANDOM",
            "HW_RANDOM_TPM",
            "TCG_TIS_CORE",
            "TCG_TIS",
            "TCG_CRB",
            "TCG_VTPM_PROXY",
            "SPI",
            "TCG_TIS_SPI",
            "I2C",
            "TCG_TIS_I2C",
        )
        base = dict(
            TCG_TPM="n",
            HW_RANDOM="y",
            HW_RANDOM_TPM="n",
            TCG_TIS_CORE="n",
            TCG_TIS="n",
            TCG_CRB="n",
            TCG_VTPM_PROXY="n",
            SPI="n",
            TCG_TIS_SPI="n",
            I2C="n",
            TCG_TIS_I2C="n",
        )
        # CRB-only TPM 2.0 (e.g. AMD fTPM / Intel PTT): enables TCG_CRB only.
        env = self.make_host_root()
        tpm_dev = Path(env["KC_HOST_ROOT"]) / "sys/class/tpm/tpm0/device"
        tpm_dev.mkdir(parents=True)
        (tpm_dev.parent / "tpm_version_major").write_text("2\n")
        (tpm_dev / "driver").symlink_to("/sys/bus/acpi/drivers/tpm_crb_acpi")
        self.set_baseline_symbols(**base)
        self.assert_success(self.run_script("--strict", "--tpm-support=auto", env=env))
        self.assert_symbol("TCG_TPM", "y")
        self.assert_symbol("HW_RANDOM_TPM", "y")
        self.assert_symbol("TCG_CRB", "y")
        self.assert_symbol("TCG_TIS", "n")
        self.assert_symbol("TCG_VTPM_PROXY", "n")
        # SPI TPM: enables SPI parent, TCG_TIS_CORE, and TCG_TIS_SPI only.
        shutil.rmtree(self.root / "host")
        env = self.make_host_root()
        tpm_drv = Path(env["KC_HOST_ROOT"]) / "sys/class/tpm/tpm0/device/driver"
        tpm_drv.mkdir(parents=True)
        (tpm_drv.parent.parent / "tpm_version_major").write_text("2\n")
        (tpm_drv / "module").symlink_to("/sys/module/tpm_tis_spi")
        self.set_baseline_symbols(**base)
        self.assert_success(self.run_script("--strict", "--tpm-support=auto", env=env))
        self.assert_symbol("SPI", "y")
        self.assert_symbol("TCG_TIS_SPI", "y")
        self.assert_symbol("TCG_CRB", "n")
        self.assert_symbol("TCG_VTPM_PROXY", "n")
        # Unidentified transport on TPM 1.2 falls back to TIS without CRB or vTPM proxy.
        shutil.rmtree(self.root / "host")
        env = self.make_host_root()
        tpm = Path(env["KC_HOST_ROOT"]) / "sys/class/tpm/tpm0"
        tpm.mkdir(parents=True)
        (tpm / "tpm_version_major").write_text("1\n")
        self.set_baseline_symbols(**base)
        self.assert_success(self.run_script("--strict", "--tpm-support=auto", env=env))
        self.assert_symbol("TCG_TIS", "y")
        self.assert_symbol("TCG_CRB", "n")
        self.assert_symbol("TCG_VTPM_PROXY", "n")
        # Explicit --tpm-support=on still enables generic TIS/CRB and TCG_VTPM_PROXY.
        self.set_baseline_symbols(**base)
        self.assert_success(self.run_script("--strict", "--tpm-support=on", env=env))
        self.assert_symbol("TCG_TIS", "y")
        self.assert_symbol("TCG_CRB", "y")
        self.assert_symbol("TCG_VTPM_PROXY", "y")

    def test_server_profile_enables_compressed_firmware(self):
        self.add_symbols("FW_LOADER")
        self.set_baseline_symbols(
            FW_LOADER="y", FW_LOADER_COMPRESS="n", FW_LOADER_COMPRESS_XZ="n", FW_LOADER_COMPRESS_ZSTD="n"
        )
        self.assert_success(self.run_script("--strict", "--optimization-profile=server"))
        for symbol in ("FW_LOADER_COMPRESS", "FW_LOADER_COMPRESS_XZ", "FW_LOADER_COMPRESS_ZSTD"):
            self.assert_symbol(symbol, "y")
        self.set_baseline_symbols(FW_LOADER_COMPRESS="n")
        self.assert_success(self.run_script("--strict", "--optimization-profile=server", "--firmware-compression=off"))
        self.assert_symbol("FW_LOADER_COMPRESS", "n")
        # Without a firmware loader there is nothing to decompress.
        self.set_baseline_symbols(FW_LOADER="n", FW_LOADER_COMPRESS="n")
        self.assert_success(self.run_script("--strict", "--optimization-profile=server"))
        self.assert_symbol("FW_LOADER_COMPRESS", "n")

    def test_server_profile_enables_memory_error_recovery(self):
        recovery = ("MEMORY_FAILURE", "ACPI_APEI_MEMORY_FAILURE", "RAS_CEC")
        self.add_symbols("ARCH_SUPPORTS_MEMORY_FAILURE", "ACPI_APEI", "X86_MCE", "DEBUG_FS", *recovery)
        base = dict(
            ARCH_SUPPORTS_MEMORY_FAILURE="y", ACPI_APEI="y", X86_MCE="y", DEBUG_FS="y", **dict.fromkeys(recovery, "n")
        )
        self.set_baseline_symbols(**base)
        self.assert_success(self.run_script("--strict", "--optimization-profile=server"))
        for symbol in recovery:
            self.assert_symbol(symbol, "y")
        # RAS_CEC depends on DEBUG_FS; the rest does not.
        self.set_baseline_symbols(**base | {"DEBUG_FS": "n"})
        result = self.run_script("--strict", "--optimization-profile=server")
        self.assert_success(result)
        self.assertIn("RAS_CEC needs DEBUG_FS", result.stdout)
        self.assert_symbol("MEMORY_FAILURE", "y")
        self.assert_symbol("RAS_CEC", "n")
        # RAS_CEC is defined inside "if RAS", which "make defconfig" leaves off.
        self.add_symbols("RAS")
        self.set_baseline_symbols(**base, RAS="n")
        self.assert_success(self.run_script("--strict", "--optimization-profile=server"))
        self.assert_symbol("RAS", "y")
        self.assert_symbol("RAS_CEC", "y")
        self.set_baseline_symbols(**base, RAS="n")
        self.assert_success(self.run_script("--strict", "--optimization-profile=server", "--disable-symbols=RAS"))
        self.assert_symbol("RAS", "n")
        self.assert_symbol("RAS_CEC", "n")
        # Architectures without memory-failure support are left alone.
        self.set_baseline_symbols(**base | {"ARCH_SUPPORTS_MEMORY_FAILURE": "n"})
        self.assert_success(self.run_script("--strict", "--optimization-profile=server"))
        for symbol in recovery:
            self.assert_symbol(symbol, "n")

    def test_server_profile_memory_error_handlers_follow_application_profiles(self):
        # rasdaemon turns ACPI_APEI on (HEST) and, before 1.0, DEBUG_FS; the
        # server profile runs earlier, so a single run must still add the
        # handlers that depend on them, and a second run must change nothing.
        handlers = ("ACPI_APEI_MEMORY_FAILURE", "RAS_CEC")
        parents = ("ACPI_APEI", "ACPI_APEI_GHES", "DEBUG_FS", "DEBUG_FS_ALLOW_ALL")
        self.add_symbols("X86", "ARCH_SUPPORTS_MEMORY_FAILURE", "MEMORY_FAILURE", "X86_MCE", "RAS", *parents, *handlers)

        def run(*extra):
            self.set_baseline_symbols(
                X86="y",
                ARCH_SUPPORTS_MEMORY_FAILURE="y",
                X86_MCE="y",
                **dict.fromkeys(("MEMORY_FAILURE", "RAS", *parents, *handlers), "n"),
            )
            env = self.make_host_root(
                cpuinfo=self.INTEL_CPUINFO, acpi_tables=("HEST",), memory=memory_table(correction=6, total=72)
            )
            env["KC_RASDAEMON_VERSION"] = "rasdaemon 0.8.4"
            args = (
                "--strict",
                "--optimization-profile=server",
                "--platform-drivers=auto",
                "--applications=rasdaemon",
                *extra,
            )
            self.assert_success(self.run_script(*args, env=env))
            first = self.config.read_bytes()
            self.assert_success(self.run_script(*args, env=env))
            self.assertEqual(self.config.read_bytes(), first)

        run()
        for symbol in (*parents, *handlers):
            self.assert_symbol(symbol, "y")
        run("--disable-symbols=ACPI_APEI_MEMORY_FAILURE,RAS_CEC")
        self.assert_symbol("ACPI_APEI", "y")
        for symbol in handlers:
            self.assert_symbol(symbol, "n")

    def test_server_profile_disables_experimental_no_page_mapcount(self):
        self.add_symbols("NO_PAGE_MAPCOUNT")
        self.set_baseline_symbols(NO_PAGE_MAPCOUNT="y")
        self.assert_success(self.run_script("--strict", "--optimization-profile=desktop"))
        self.assert_symbol("NO_PAGE_MAPCOUNT", "y")
        self.assert_success(self.run_script("--strict", "--optimization-profile=server"))
        self.assert_symbol("NO_PAGE_MAPCOUNT", "n")
        self.assert_success(
            self.run_script("--strict", "--optimization-profile=server", "--enable-symbols=NO_PAGE_MAPCOUNT")
        )
        self.assert_symbol("NO_PAGE_MAPCOUNT", "y")

    def test_server_profile_disables_rt_group_scheduling(self):
        self.add_symbols("RT_GROUP_SCHED")
        self.set_baseline_symbols(RT_GROUP_SCHED="y")
        self.assert_success(self.run_script("--strict", "--optimization-profile=server"))
        self.assert_symbol("RT_GROUP_SCHED", "n")
        self.assert_success(
            self.run_script("--strict", "--optimization-profile=server", "--enable-symbols=RT_GROUP_SCHED")
        )
        self.assert_symbol("RT_GROUP_SCHED", "y")

    def test_server_profile_enables_net_sched_before_qdiscs(self):
        self.add_symbols("NET", "NET_SCHED", "NET_SCH_FQ", "NET_SCH_FQ_CODEL", "TCP_CONG_ADVANCED", "TCP_CONG_BBR")
        self.set_baseline_symbols(
            NET="y", NET_SCHED="n", NET_SCH_FQ="n", NET_SCH_FQ_CODEL="n", TCP_CONG_ADVANCED="n", TCP_CONG_BBR="n"
        )
        self.assert_success(self.run_script("--strict", "--optimization-profile=server"))
        for sym in ("NET_SCHED", "NET_SCH_FQ", "NET_SCH_FQ_CODEL", "TCP_CONG_ADVANCED", "TCP_CONG_BBR"):
            self.assert_symbol(sym, "y")
        # Without NET, none of the network algorithms or qdiscs are requested.
        self.set_baseline_symbols(
            NET="n", NET_SCHED="n", NET_SCH_FQ="n", NET_SCH_FQ_CODEL="n", TCP_CONG_ADVANCED="n", TCP_CONG_BBR="n"
        )
        self.assert_success(self.run_script("--strict", "--optimization-profile=server"))
        for sym in ("NET_SCHED", "NET_SCH_FQ", "NET_SCH_FQ_CODEL", "TCP_CONG_ADVANCED", "TCP_CONG_BBR"):
            self.assert_symbol(sym, "n")

    def test_server_profile_does_not_add_default_tcp_algorithms(self):
        # Kconfig defaults BIC, Westwood+ and H-TCP to m once TCP_CONG_ADVANCED
        # is on; the profile turns it on for BBR only.
        extra = ("TCP_CONG_BIC", "TCP_CONG_WESTWOOD", "TCP_CONG_HTCP")
        self.add_symbols("MODULES", "NET", "INET", "NET_SCHED", "TCP_CONG_ADVANCED", "TCP_CONG_BBR")
        self.add_symbols(*extra, kind="tristate")
        self.set_baseline_symbols(
            MODULES="y", NET="y", INET="y", TCP_CONG_ADVANCED="n", TCP_CONG_BBR="n", **dict.fromkeys(extra, "m")
        )
        self.assert_success(self.run_script("--strict", "--optimization-profile=server"))
        self.assert_symbol("TCP_CONG_ADVANCED", "y")
        self.assert_symbol("TCP_CONG_BBR", "y")
        for sym in extra:
            self.assert_symbol(sym, "n")
        # An explicit request still wins.
        self.set_baseline_symbols(TCP_CONG_ADVANCED="n", **dict.fromkeys(extra, "m"))
        self.assert_success(
            self.run_script("--strict", "--optimization-profile=server", "--module-symbols=TCP_CONG_HTCP")
        )
        self.assert_symbol("TCP_CONG_HTCP", "m")
        self.assert_symbol("TCP_CONG_BIC", "n")
        # A baseline that already offered them keeps its choice.
        self.set_baseline_symbols(TCP_CONG_ADVANCED="y", **dict.fromkeys(extra, "m"))
        self.assert_success(self.run_script("--strict", "--optimization-profile=server"))
        for sym in extra:
            self.assert_symbol(sym, "m")

    def test_all_optimization_profiles_disable_sched_alt(self):
        self.add_symbols("SCHED_ALT")
        for profile in ("server", "desktop", "realtime"):
            with self.subTest(profile=profile):
                self.set_baseline_symbols(SCHED_ALT="y")
                self.assert_success(self.run_script("--strict", f"--optimization-profile={profile}"))
                self.assert_symbol("SCHED_ALT", "n")
        # Protecting SCHED_ALT keeps it across profiles.
        self.set_baseline_symbols(SCHED_ALT="y")
        self.assert_success(
            self.run_script(
                "--strict",
                "--optimization-profile=desktop",
                "--protected-config-symbols=SCHED_ALT",
            )
        )
        self.assert_symbol("SCHED_ALT", "y")

    def test_profiles_enable_bpf_jit_when_dependencies_are_met(self):
        self.add_kconfig("""
            config BPF
            \tbool
            config HAVE_CBPF_JIT
            \tbool
            config HAVE_EBPF_JIT
            \tbool
            config BPF_SYSCALL
            \tbool "Enable bpf() system call"
            config BPF_JIT
            \tbool "Enable BPF Just In Time compiler"
            \tdepends on BPF
            \tdepends on HAVE_CBPF_JIT || HAVE_EBPF_JIT
            config BPF_JIT_ALWAYS_ON
            \tbool "Permanently enable BPF JIT and remove BPF interpreter"
            \tdepends on BPF_SYSCALL && HAVE_EBPF_JIT && BPF_JIT
        """)
        self.set_baseline_symbols(BPF="y", HAVE_EBPF_JIT="y", BPF_SYSCALL="y", BPF_JIT="n", BPF_JIT_ALWAYS_ON="n")
        self.assert_success(self.run_script("--strict", "--optimization-profile=server"))
        self.assert_symbol("BPF_JIT", "y")
        self.assert_symbol("BPF_JIT_ALWAYS_ON", "y")
        # An application can bring BPF_SYSCALL after the profile.
        self.set_baseline_symbols(BPF="y", HAVE_EBPF_JIT="y", BPF_SYSCALL="n", BPF_JIT="n", BPF_JIT_ALWAYS_ON="n")
        self.assert_success(self.run_script("--strict", "--optimization-profile=server", "--applications=docker"))
        self.assert_symbol("BPF_SYSCALL", "y")
        self.assert_symbol("BPF_JIT_ALWAYS_ON", "y")
        # Without BPF_SYSCALL, classic BPF JIT is still enabled without BPF_JIT_ALWAYS_ON.
        self.set_baseline_symbols(BPF="y", HAVE_EBPF_JIT="y", BPF_SYSCALL="n", BPF_JIT="n", BPF_JIT_ALWAYS_ON="n")
        self.assert_success(self.run_script("--strict", "--optimization-profile=desktop"))
        self.assert_symbol("BPF_JIT", "y")
        self.assert_symbol("BPF_JIT_ALWAYS_ON", "n")
        # Explicit --disable-symbols=BPF_JIT suppresses both without strict conflict.
        self.set_baseline_symbols(BPF="y", HAVE_EBPF_JIT="y", BPF_SYSCALL="y", BPF_JIT="y", BPF_JIT_ALWAYS_ON="y")
        self.assert_success(self.run_script("--strict", "--optimization-profile=server", "--disable-symbols=BPF_JIT"))
        self.assert_symbol("BPF_JIT", "n")
        # Explicit --disable-symbols=BPF_JIT_ALWAYS_ON keeps BPF_JIT on.
        self.set_baseline_symbols(BPF="y", HAVE_EBPF_JIT="y", BPF_SYSCALL="y", BPF_JIT="n", BPF_JIT_ALWAYS_ON="n")
        self.assert_success(
            self.run_script("--strict", "--optimization-profile=server", "--disable-symbols=BPF_JIT_ALWAYS_ON")
        )
        self.assert_symbol("BPF_JIT", "y")
        self.assert_symbol("BPF_JIT_ALWAYS_ON", "n")
        # Protected BPF_JIT=n prevents enabling BPF_JIT_ALWAYS_ON.
        self.set_baseline_symbols(BPF="y", HAVE_EBPF_JIT="y", BPF_SYSCALL="y", BPF_JIT="n", BPF_JIT_ALWAYS_ON="n")
        self.assert_success(
            self.run_script("--strict", "--optimization-profile=server", "--protected-config-symbols=BPF_JIT")
        )
        self.assert_symbol("BPF_JIT", "n")
        self.assert_symbol("BPF_JIT_ALWAYS_ON", "n")

    def test_profiles_enable_network_scaling_when_net_and_deps_are_met(self):
        self.add_kconfig("""
            config NET
            \tbool "Networking support"
            config SYSFS
            \tbool "sysfs file system support"
            config PCPU_DEV_REFCNT
            \tbool "Use percpu variables to maintain network device refcount"
            \tdepends on SMP
            config BQL
            \tbool "Enable Byte Queue Limits"
            \tdepends on SYSFS
            config RPS
            \tbool "Receive packet steering"
            \tdepends on SMP && SYSFS
            config RFS_ACCEL
            \tbool "Hardware acceleration of RFS"
            \tdepends on RPS
        """)
        self.set_baseline_symbols(NET="y", SMP="y", SYSFS="y", PCPU_DEV_REFCNT="n", BQL="n", RPS="n", RFS_ACCEL="n")
        self.assert_success(self.run_script("--strict", "--optimization-profile=server"))
        for sym in ("PCPU_DEV_REFCNT", "BQL", "RPS", "RFS_ACCEL"):
            self.assert_symbol(sym, "y")
        # NET=n skips all four.
        self.set_baseline_symbols(NET="n", SMP="y", SYSFS="y", PCPU_DEV_REFCNT="n", BQL="n", RPS="n", RFS_ACCEL="n")
        self.assert_success(self.run_script("--strict", "--optimization-profile=server"))
        for sym in ("PCPU_DEV_REFCNT", "BQL", "RPS", "RFS_ACCEL"):
            self.assert_symbol(sym, "n")
        # Disabling or protecting RPS off skips RFS_ACCEL too.
        self.set_baseline_symbols(NET="y", SMP="y", SYSFS="y", PCPU_DEV_REFCNT="n", BQL="n", RPS="n", RFS_ACCEL="n")
        self.assert_success(self.run_script("--strict", "--optimization-profile=desktop", "--disable-symbols=RPS"))
        self.assert_symbol("PCPU_DEV_REFCNT", "y")
        self.assert_symbol("BQL", "y")
        self.assert_symbol("RPS", "n")
        self.assert_symbol("RFS_ACCEL", "n")

    def test_x86_x2apic_follows_iommu_and_guest_prerequisites(self):
        self.add_kconfig("""
            config X86
            \tbool
            config X86_64
            \tbool
            config X86_LOCAL_APIC
            \tbool
            config IOMMU_SUPPORT
            \tbool "IOMMU Hardware Support"
            config PCI_MSI
            \tbool "Message Signaled Interrupts"
            config IRQ_REMAP
            \tbool "Support for Interrupt Remapping"
            \tdepends on PCI_MSI
            config HYPERVISOR_GUEST
            \tbool "Linux guest support"
            config PARAVIRT
            \tbool "Enable paravirtualization code"
            config KVM_GUEST
            \tbool "KVM Guest support"
            config X86_X2APIC
            \tbool "x2APIC interrupt controller architecture support"
            \tdepends on X86_LOCAL_APIC && X86_64 && (IRQ_REMAP || HYPERVISOR_GUEST)
        """)
        # Bare-metal with IOMMU enables IRQ_REMAP and X86_X2APIC even when IRQ_REMAP starts off.
        self.set_baseline_symbols(
            X86="y",
            X86_64="y",
            X86_LOCAL_APIC="y",
            IOMMU_SUPPORT="y",
            PCI_MSI="y",
            IRQ_REMAP="n",
            HYPERVISOR_GUEST="n",
            X86_X2APIC="n",
        )
        self.assert_success(self.run_script("--strict", "--optimization-profile=server"))
        self.assert_symbol("IRQ_REMAP", "y")
        self.assert_symbol("X86_X2APIC", "y")
        for option in (
            "--disable-symbols=IOMMU_SUPPORT",
            "--disable-symbols=PCI_MSI",
            "--disable-symbols=IRQ_REMAP",
            "--protected-config-symbols=IRQ_REMAP",
            "--disable-symbols=X86_X2APIC",
            "--protected-config-symbols=X86_X2APIC",
        ):
            with self.subTest(option=option):
                self.config.write_text(self.baseline)
                self.assert_success(self.run_script("--strict", "--optimization-profile=server", option))
                self.assert_symbol("IRQ_REMAP", "n")
                self.assert_symbol("X86_X2APIC", "n")
        # Turning off IOMMU on bare metal must not request X86_X2APIC.
        self.config.write_text(self.baseline)
        self.assert_success(
            self.run_script("--strict", "--optimization-profile=server", "--host-type=baremetal", "--iommu-support=off")
        )
        self.assert_symbol("X86_X2APIC", "n")
        # A KVM guest enables X86_X2APIC via HYPERVISOR_GUEST even with IOMMU off.
        self.config.write_text(self.baseline)
        self.assert_success(self.run_script("--strict", "--host-type=qemu", "--iommu-support=off"))
        self.assert_symbol("X86_X2APIC", "y")

    def test_profiles_tune_cgroup_keys_fuse_and_pcie_tph(self):
        self.add_symbols(
            "CGROUPS",
            "CGROUP_FAVOR_DYNMODS",
            "KEYS",
            "KEYS_REQUEST_CACHE",
            "IO_URING",
            "PCI",
            "PCIE_TPH",
        )
        self.add_symbols("FUSE_FS", kind="tristate")
        self.add_kconfig("""
            config FUSE_IO_URING
            \tbool "FUSE over io_uring"
            \tdepends on FUSE_FS && IO_URING
        """)
        self.set_baseline_symbols(
            CGROUPS="y",
            CGROUP_FAVOR_DYNMODS="y",
            KEYS="y",
            KEYS_REQUEST_CACHE="n",
            FUSE_FS="m",
            IO_URING="y",
            FUSE_IO_URING="n",
            PCI="y",
            PCIE_TPH="n",
        )
        self.assert_success(self.run_script("--strict", "--optimization-profile=server"))
        self.assert_symbol("CGROUP_FAVOR_DYNMODS", "n")
        self.assert_symbol("KEYS_REQUEST_CACHE", "y")
        self.assert_symbol("FUSE_IO_URING", "y")
        self.assert_symbol("PCIE_TPH", "y")
        # Desktop disables CGROUP_FAVOR_DYNMODS and enables KEYS/FUSE, but leaves PCIE_TPH alone.
        self.set_baseline_symbols(
            CGROUPS="y",
            CGROUP_FAVOR_DYNMODS="y",
            KEYS="y",
            KEYS_REQUEST_CACHE="n",
            FUSE_FS="m",
            IO_URING="y",
            FUSE_IO_URING="n",
            PCI="y",
            PCIE_TPH="n",
        )
        self.assert_success(self.run_script("--strict", "--optimization-profile=desktop"))
        self.assert_symbol("CGROUP_FAVOR_DYNMODS", "n")
        self.assert_symbol("KEYS_REQUEST_CACHE", "y")
        self.assert_symbol("FUSE_IO_URING", "y")
        self.assert_symbol("PCIE_TPH", "n")
        # Disabling parents suppresses the dependent optimizations cleanly.
        self.set_baseline_symbols(
            CGROUPS="y",
            CGROUP_FAVOR_DYNMODS="y",
            KEYS="n",
            KEYS_REQUEST_CACHE="n",
            FUSE_FS="n",
            IO_URING="y",
            FUSE_IO_URING="n",
            PCI="n",
            PCIE_TPH="n",
        )
        self.assert_success(self.run_script("--strict", "--optimization-profile=server"))
        self.assert_symbol("CGROUP_FAVOR_DYNMODS", "n")
        self.assert_symbol("KEYS_REQUEST_CACHE", "n")
        self.assert_symbol("FUSE_IO_URING", "n")
        self.assert_symbol("PCIE_TPH", "n")

    def test_prune_debug_trace_disables_hotpath_developer_stats(self):
        self.add_symbols("IP_FIB_TRIE_STATS", "XFRM_STATISTICS", "BTRFS_ASSERT")
        self.set_baseline_symbols(IP_FIB_TRIE_STATS="y", XFRM_STATISTICS="y", BTRFS_ASSERT="y")
        self.assert_success(self.run_script("--strict", "--prune-debug-trace"))
        self.assert_symbol("IP_FIB_TRIE_STATS", "n")
        self.assert_symbol("XFRM_STATISTICS", "n")
        self.assert_symbol("BTRFS_ASSERT", "n")

    def test_server_profile_selects_the_aspm_performance_policy(self):
        self.add_kconfig("""
            config PCI
            \tbool "PCI support"
            config PCIEASPM
            \tbool "PCI Express ASPM control"
            \tdepends on PCI
            choice
            \tprompt "Default ASPM policy"
            \tdepends on PCIEASPM
            config PCIEASPM_DEFAULT
            \tbool "BIOS default"
            config PCIEASPM_POWERSAVE
            \tbool "Powersave"
            config PCIEASPM_POWER_SUPERSAVE
            \tbool "Power Supersave"
            config PCIEASPM_PERFORMANCE
            \tbool "Performance"
            endchoice
        """)
        self.set_baseline_symbols(PCI="y", PCIEASPM="n", PCIEASPM_DEFAULT="y")
        self.assert_success(self.run_script("--strict", "--optimization-profile=server"))
        self.assert_symbol("PCIEASPM", "y")
        self.assert_symbol("PCIEASPM_PERFORMANCE", "y")
        self.assert_symbol("PCIEASPM_DEFAULT", "n")
        self.config.write_text(self.baseline)
        self.assert_success(self.run_script("--strict", "--optimization-profile=desktop"))
        self.assert_symbol("PCIEASPM", "n")
        self.assert_symbol("PCIEASPM_DEFAULT", "y")
        self.config.write_text(self.baseline)
        self.assert_success(self.run_script("--strict", "--optimization-profile=server", "--disable-symbols=PCIEASPM"))
        self.assert_symbol("PCIEASPM", "n")
        self.assert_symbol("PCIEASPM_DEFAULT", "y")
        self.config.write_text(self.baseline)
        self.set_baseline_symbols(PCI="n", PCIEASPM="n", PCIEASPM_DEFAULT="y")
        self.assert_success(self.run_script("--strict", "--optimization-profile=server"))
        self.assert_symbol("PCIEASPM", "n")
        self.assert_symbol("PCI", "n")

    def test_iommu_domain_applies_only_while_support_stays_on(self):
        members = ("IOMMU_DEFAULT_DMA_STRICT", "IOMMU_DEFAULT_DMA_LAZY", "IOMMU_DEFAULT_PASSTHROUGH")
        self.add_symbols("IOMMU_SUPPORT", "X86")
        self.add_choice(*members)
        self.set_baseline_symbols(IOMMU_SUPPORT="y", IOMMU_DEFAULT_DMA_LAZY="y")
        self.assert_success(self.run_script("--strict", "--iommu-domain=passthrough"))
        self.assert_symbol("IOMMU_DEFAULT_PASSTHROUGH", "y")
        self.assert_symbol("IOMMU_DEFAULT_DMA_LAZY", "n")
        self.assert_symbol("IOMMU_DEFAULT_DMA_STRICT", "n")
        self.config.write_text(self.baseline)
        self.set_baseline_symbols(IOMMU_SUPPORT="n", IOMMU_DEFAULT_DMA_LAZY="y")
        result = self.run_script("--strict", "--iommu-domain=passthrough")
        self.assert_success(result)
        self.assertIn("left unchanged", result.stdout)
        self.assert_symbol("IOMMU_DEFAULT_DMA_LAZY", "y")
        self.assert_symbol("IOMMU_SUPPORT", "n")
        self.config.write_text(self.baseline)
        self.set_baseline_symbols(X86="y", IOMMU_SUPPORT="n", IOMMU_DEFAULT_DMA_STRICT="y")
        self.assert_success(self.run_script("--strict", "--iommu-support=on", "--iommu-domain=lazy"))
        self.assert_symbol("IOMMU_SUPPORT", "y")
        self.assert_symbol("IOMMU_DEFAULT_DMA_LAZY", "y")
        self.assert_symbol("IOMMU_DEFAULT_DMA_STRICT", "n")
        self.config.write_text(self.baseline)
        before = self.config.read_text()
        result = self.run_script("--iommu-support=off", "--iommu-domain=lazy")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("conflicts with IOMMU_SUPPORT=off", result.stderr)
        self.assertEqual(self.config.read_text(), before)
        self.set_baseline_symbols(IOMMU_SUPPORT="y", IOMMU_DEFAULT_DMA_LAZY="y")
        self.assert_success(
            self.run_script("--strict", "--iommu-domain=passthrough", "--disable-symbols=IOMMU_DEFAULT_PASSTHROUGH")
        )
        self.assert_symbol("IOMMU_DEFAULT_PASSTHROUGH", "n")
        self.assert_symbol("IOMMU_DEFAULT_DMA_LAZY", "y")

    def test_guest_host_types_enable_parents_drop_hidden_and_follow_modular_deps(self):
        self.add_kconfig("""
            config HYPERVISOR_GUEST
            \tbool "Linux guest support"
            config PARAVIRT
            \tbool "Enable paravirtualization code"
            config PARAVIRT_XXL
            \tbool
            config KVM_GUEST
            \tbool "KVM Guest support"
            config VIRTIO_MENU
            \tbool "Virtio drivers"
            config VIRTIO
            \ttristate
            config VIRTIO_PCI
            \ttristate "PCI driver for virtio devices"
            config SCSI
            \ttristate "SCSI device support"
            config SCSI_LOWLEVEL
            \tbool "SCSI low-level drivers"
            config SCSI_VIRTIO
            \ttristate "virtio-scsi support"
            config FUSE_FS
            \ttristate "FUSE support"
            config VIRTIO_FS
            \ttristate "Virtio Filesystem"
            config VIRT_DRIVERS
            \tbool "Virtualization drivers"
            config VBOXGUEST
            \ttristate "Virtual Box Guest integration support"
            config VBOXSF_FS
            \ttristate "VirtualBox guest shared folder support"
        """)
        self.set_baseline_symbols(
            HYPERVISOR_GUEST="n",
            PARAVIRT="n",
            PARAVIRT_XXL="n",
            KVM_GUEST="n",
            VIRTIO_MENU="n",
            VIRTIO="n",
            VIRTIO_PCI="n",
            SCSI="y",
            SCSI_LOWLEVEL="n",
            SCSI_VIRTIO="n",
            FUSE_FS="m",
            VIRTIO_FS="n",
            VIRT_DRIVERS="n",
            VBOXGUEST="n",
            VBOXSF_FS="n",
        )
        result = self.run_script("--strict", "--host-type=qemu")
        self.assert_success(result)
        self.assertNotIn("Enabling: CONFIG_PARAVIRT_XXL", result.stdout)
        self.assertNotIn("Enabling: CONFIG_VIRTIO\n", result.stdout)
        self.assert_symbol("VIRTIO_MENU", "y")
        self.assert_symbol("SCSI_LOWLEVEL", "y")
        self.assert_symbol("SCSI_VIRTIO", "y")
        self.assert_symbol("VIRTIO_FS", "m")
        # VirtualBox enables VIRT_DRIVERS; baremetal leaves shared parents untouched.
        self.config.write_text(self.baseline)
        self.assert_success(self.run_script("--strict", "--host-type=virtualbox"))
        self.assert_symbol("VIRT_DRIVERS", "y")
        self.assert_symbol("VBOXGUEST", "y")
        self.assert_symbol("VBOXSF_FS", "y")
        # A symbol without a prompt follows the drivers that select it, which may stay.
        self.set_baseline_symbols(SCSI_LOWLEVEL="y", VIRT_DRIVERS="y", VIRTIO="y", KVM_GUEST="y")
        result = self.run_script("--strict", "--host-type=baremetal")
        self.assert_success(result)
        self.assertNotIn("Disabling: CONFIG_VIRTIO\n", result.stdout)
        self.assert_symbol("KVM_GUEST", "n")
        self.assert_symbol("SCSI_LOWLEVEL", "y")
        self.assert_symbol("VIRT_DRIVERS", "y")

    def test_qemu_guest_enables_haltpoll_cpuidle_when_cpu_idle_and_x86(self):
        self.add_kconfig("""
            config X86
            \tbool
            config CPU_IDLE
            \tbool "CPU idle PM support"
            config HYPERVISOR_GUEST
            \tbool "Linux guest support"
            config PARAVIRT
            \tbool "Enable paravirtualization code"
            config KVM_GUEST
            \tbool "KVM Guest support"
            config CPU_IDLE_GOV_HALTPOLL
            \tbool "Haltpoll governor (for virtualized systems)"
            \tdepends on KVM_GUEST
            config HALTPOLL_CPUIDLE
            \ttristate "Halt poll cpuidle driver"
            \tdepends on X86 && KVM_GUEST
        """)
        self.set_baseline_symbols(
            X86="y",
            CPU_IDLE="y",
            HYPERVISOR_GUEST="n",
            PARAVIRT="n",
            KVM_GUEST="n",
            HALTPOLL_CPUIDLE="n",
            CPU_IDLE_GOV_HALTPOLL="n",
        )
        self.assert_success(self.run_script("--strict", "--host-type=qemu"))
        self.assert_symbol("HALTPOLL_CPUIDLE", "y")
        # CPU_IDLE=n leaves HALTPOLL_CPUIDLE untouched without failing strict mode.
        self.set_baseline_symbols(CPU_IDLE="n", HALTPOLL_CPUIDLE="n")
        self.assert_success(self.run_script("--strict", "--host-type=qemu"))
        self.assert_symbol("HALTPOLL_CPUIDLE", "n")
        # Baremetal prunes both haltpoll options.
        self.set_baseline_symbols(CPU_IDLE="y", HALTPOLL_CPUIDLE="y", CPU_IDLE_GOV_HALTPOLL="y")
        self.assert_success(self.run_script("--strict", "--host-type=baremetal"))
        self.assert_symbol("HALTPOLL_CPUIDLE", "n")
        self.assert_symbol("CPU_IDLE_GOV_HALTPOLL", "n")

    def test_intel_cpu_vendor_filter_enables_intel_idle_when_deps_met(self):
        self.add_kconfig("""
            config X86
            \tbool
            config CPU_IDLE
            \tbool "CPU idle PM support"
            config CPU_SUP_INTEL
            \tbool "Support Intel processors"
            config X86_INTEL_PSTATE
            \tbool "Intel P state control"
            config X86_ACPI_CPUFREQ
            \ttristate "ACPI Processor P-States driver"
        """)
        self.add_kconfig(
            """
            config INTEL_IDLE
            \tbool "Cpuidle Driver for Intel Processors"
            \tdepends on CPU_IDLE
            \tdepends on X86
            \tdepends on CPU_SUP_INTEL
        """,
            path="drivers/idle/Kconfig",
        )
        self.set_baseline_symbols(
            X86="y",
            CPU_IDLE="y",
            CPU_SUP_INTEL="y",
            X86_INTEL_PSTATE="n",
            X86_ACPI_CPUFREQ="n",
            INTEL_IDLE="n",
        )
        self.assert_success(self.run_script("--strict", "--cpu-vendor-filter=intel"))
        self.assert_symbol("X86_INTEL_PSTATE", "y")
        self.assert_symbol("X86_ACPI_CPUFREQ", "y")
        self.assert_symbol("INTEL_IDLE", "y")
        # Respects explicit opt-out and missing CPU_IDLE.
        self.config.write_text(self.baseline)
        self.assert_success(
            self.run_script(
                "--strict",
                "--cpu-vendor-filter=intel",
                "--disable-symbols=INTEL_IDLE",
            )
        )
        self.assert_symbol("INTEL_IDLE", "n")
        self.set_baseline_symbols(CPU_IDLE="n", INTEL_IDLE="n")
        self.assert_success(self.run_script("--strict", "--cpu-vendor-filter=intel"))
        self.assert_symbol("INTEL_IDLE", "n")
        # AMD filter prunes INTEL_IDLE.
        self.set_baseline_symbols(CPU_IDLE="y", INTEL_IDLE="y")
        self.assert_success(self.run_script("--strict", "--cpu-vendor-filter=amd"))
        self.assert_symbol("INTEL_IDLE", "n")

    def test_profiles_select_passive_amd_pstate_while_the_driver_stays_on(self):
        mode = "X86_AMD_PSTATE_DEFAULT_MODE"
        self.add_symbols("X86", "EXPERT")
        self.add_kconfig(
            """
            config PROCESSOR_SELECT
            \tbool "Supported processor vendors" if EXPERT
            config CPU_SUP_AMD
            \tbool "Support AMD processors" if PROCESSOR_SELECT
            config CPU_SUP_INTEL
            \tbool "Support Intel processors" if PROCESSOR_SELECT
        """,
            path="arch/x86/Kconfig.cpu",
        )
        self.add_kconfig(
            """
            config X86_INTEL_PSTATE
            \tbool "Intel P state control"
            config X86_AMD_PSTATE
            \tbool "AMD Processor P-State driver"
            config X86_AMD_PSTATE_DEFAULT_MODE
            \tint "AMD Processor P-State default mode"
            \tdepends on X86_AMD_PSTATE
            config X86_ACPI_CPUFREQ
            \ttristate "ACPI Processor P-States driver"
        """,
            path="drivers/cpufreq/Kconfig.x86",
        )
        self.set_baseline_symbols(
            X86="y",
            EXPERT="y",
            PROCESSOR_SELECT="n",
            CPU_SUP_AMD="y",
            CPU_SUP_INTEL="y",
            X86_AMD_PSTATE="y",
            X86_INTEL_PSTATE="n",
            X86_ACPI_CPUFREQ="n",
            **{mode: "3"},
        )
        kept = self.baseline
        for profile in ("server", "desktop", "realtime"):
            with self.subTest(profile=profile):
                self.config.write_text(kept)
                result = self.run_script("--strict", f"--optimization-profile={profile}")
                self.assert_success(result)
                self.assert_symbol("X86_AMD_PSTATE", "y")
                self.assert_symbol(mode, "2")
        self.config.write_text(kept)
        result = self.run_script("--strict")
        self.assert_success(result)
        self.assert_symbol(mode, "3")
        self.assertNotIn(f"Setting: CONFIG_{mode}", result.stdout)
        self.config.write_text(kept)
        result = self.run_script("--strict", "--optimization-profile=server", f"--protected-config-symbols={mode}")
        self.assert_success(result)
        self.assert_symbol(mode, "3")
        self.assertIn(f"Skipping protected symbol: CONFIG_{mode}", result.stdout)
        self.assertNotIn(f"Setting: CONFIG_{mode}", result.stdout)
        self.config.write_text(kept)
        self.baseline = kept
        self.set_baseline_symbols(X86_AMD_PSTATE="n")
        result = self.run_script("--strict", "--optimization-profile=server")
        self.assert_success(result)
        self.assert_symbol("X86_AMD_PSTATE", "n")
        self.assert_symbol(mode, "3")
        self.assertNotIn(f"Setting: CONFIG_{mode}", result.stdout)
        self.baseline = kept
        self.config.write_text(kept)
        result = self.run_script("--strict", "--optimization-profile=server", "--disable-symbols=X86_AMD_PSTATE")
        self.assert_success(result)
        self.assert_symbol("X86_AMD_PSTATE", "n")
        self.assert_symbol(mode, "3")
        self.assertNotIn(f"Setting: CONFIG_{mode}", result.stdout)
        self.config.write_text(kept)
        result = self.run_script("--strict", "--optimization-profile=server", "--cpu-vendor-filter=intel")
        self.assert_success(result)
        self.assert_symbol("X86_AMD_PSTATE", "n")
        self.assert_symbol("X86_INTEL_PSTATE", "y")
        self.assert_symbol(mode, "3")
        self.assertNotIn(f"Setting: CONFIG_{mode}", result.stdout)
        self.assertNotIn(f"Disabling: CONFIG_{mode}", result.stdout)

    def test_profiles_tune_slub_cpu_partial_base_small_and_raid6_benchmark(self):
        self.add_kconfig("""
            config EXPERT
            \tbool "Configure standard kernel features (expert users)"
            config BASE_SMALL
            \tbool "Enable smaller-sized data structures for core" if EXPERT
            config SLUB_TINY
            \tbool "Configure SLUB for minimal memory footprint"
            config SLUB_CPU_PARTIAL
            \tbool "Enable per cpu partial caches"
            \tdepends on SMP && !SLUB_TINY
            config RAID6_PQ
            \ttristate
            config RAID6_PQ_BENCHMARK
            \tbool "Automatically choose fastest RAID6 PQ functions"
            \tdepends on RAID6_PQ
        """)
        # server and desktop enable SLUB_CPU_PARTIAL (6.12-6.18), disable BASE_SMALL,
        # and enable RAID6_PQ_BENCHMARK when RAID6_PQ is enabled (y or m).
        for profile in ("server", "desktop"):
            with self.subTest(profile=profile):
                self.set_baseline_symbols(
                    SMP="y",
                    EXPERT="y",
                    BASE_SMALL="y",
                    SLUB_TINY="y",
                    SLUB_CPU_PARTIAL="n",
                    RAID6_PQ="m",
                    RAID6_PQ_BENCHMARK="n",
                )
                self.assert_success(self.run_script("--strict", f"--optimization-profile={profile}"))
                self.assert_symbol("SLUB_TINY", "n")
                self.assert_symbol("SLUB_CPU_PARTIAL", "y")
                self.assert_symbol("BASE_SMALL", "n")
                self.assert_symbol("RAID6_PQ_BENCHMARK", "y")
        # realtime disables SLUB_CPU_PARTIAL, still disables BASE_SMALL and keeps RAID6 benchmark.
        self.set_baseline_symbols(
            SMP="y",
            EXPERT="y",
            BASE_SMALL="y",
            SLUB_TINY="n",
            SLUB_CPU_PARTIAL="y",
            RAID6_PQ="y",
            RAID6_PQ_BENCHMARK="n",
        )
        self.assert_success(self.run_script("--strict", "--optimization-profile=realtime"))
        self.assert_symbol("SLUB_CPU_PARTIAL", "n")
        self.assert_symbol("BASE_SMALL", "n")
        self.assert_symbol("RAID6_PQ_BENCHMARK", "y")
        # Protected SLUB_TINY=y, EXPERT=n, RAID6_PQ=n, and explicit overrides are respected.
        self.set_baseline_symbols(
            SMP="y",
            EXPERT="n",
            BASE_SMALL="y",
            SLUB_TINY="y",
            SLUB_CPU_PARTIAL="n",
            RAID6_PQ="n",
            RAID6_PQ_BENCHMARK="n",
        )
        self.assert_success(
            self.run_script(
                "--strict",
                "--optimization-profile=server",
                "--protected-config-symbols=SLUB_TINY",
            )
        )
        self.assert_symbol("SLUB_TINY", "y")
        self.assert_symbol("SLUB_CPU_PARTIAL", "n")
        self.assert_symbol("BASE_SMALL", "y")
        self.assert_symbol("RAID6_PQ_BENCHMARK", "n")
        self.set_baseline_symbols(
            SMP="y",
            EXPERT="y",
            BASE_SMALL="y",
            SLUB_TINY="n",
            SLUB_CPU_PARTIAL="n",
            RAID6_PQ="m",
            RAID6_PQ_BENCHMARK="n",
        )
        self.assert_success(
            self.run_script(
                "--strict",
                "--optimization-profile=server",
                "--enable-symbols=BASE_SMALL",
                "--disable-symbols=SLUB_CPU_PARTIAL,RAID6_PQ_BENCHMARK",
            )
        )
        self.assert_symbol("BASE_SMALL", "y")
        self.assert_symbol("SLUB_CPU_PARTIAL", "n")
        self.assert_symbol("RAID6_PQ_BENCHMARK", "n")

    def test_multipath_profile_keeps_selectors_without_active_paths(self):
        selectors = ("DM_MULTIPATH_QL", "DM_MULTIPATH_ST", "DM_MULTIPATH_HST", "DM_MULTIPATH_IOA")
        self.add_symbols("MODULES", "BLOCK", "MD", "DM_UEVENT")
        self.add_symbols("BLK_DEV_DM", "DM_MULTIPATH", *selectors, kind="tristate")
        for modules, existing in (("y", "n"), ("y", "m"), ("y", "y"), ("n", "n")):
            with self.subTest(modules=modules, existing=existing):
                self.set_baseline_symbols(
                    MODULES=modules,
                    BLOCK="y",
                    MD="n",
                    DM_UEVENT="n",
                    BLK_DEV_DM=existing,
                    DM_MULTIPATH=existing,
                    **dict.fromkeys(selectors, "n"),
                )
                self.assert_success(self.run_script("--strict", "--applications=multipath"))
                for symbol in ("MD", "DM_UEVENT"):
                    self.assert_symbol(symbol, "y")
                wanted = "m" if modules == "y" else "y"
                for symbol in selectors:
                    self.assert_symbol(symbol, wanted)
                for symbol in ("BLK_DEV_DM", "DM_MULTIPATH"):
                    self.assert_symbol(symbol, existing if existing != "n" else wanted)
                before = self.config.read_bytes()
                self.assert_success(self.run_script("--strict", "--applications=multipath"))
                self.assertEqual(self.config.read_bytes(), before)

        self.set_baseline_symbols(MODULES="y", DM_MULTIPATH_ST="y", DM_MULTIPATH_QL="n")
        self.assert_success(
            self.run_script(
                "--strict",
                "--applications=multipath",
                "--protected-config-symbols=DM_MULTIPATH_QL",
                "--disable-symbols=DM_MULTIPATH_IOA",
            )
        )
        self.assert_symbol("DM_MULTIPATH_ST", "y")
        self.assert_symbol("DM_MULTIPATH_QL", "n")
        self.assert_symbol("DM_MULTIPATH_IOA", "n")

    def test_multipath_profile_skips_unavailable_selectors(self):
        self.add_symbols("MODULES", "BLOCK", "MD", "DM_UEVENT")
        self.add_symbols("BLK_DEV_DM", "DM_MULTIPATH", "DM_MULTIPATH_QL", "DM_MULTIPATH_ST", kind="tristate")
        self.set_baseline_symbols(MODULES="y")
        result = self.run_script("--strict", "--applications=multipath")
        self.assert_success(result)
        self.assert_symbol("DM_MULTIPATH_ST", "m")
        self.assertIn("CONFIG_DM_MULTIPATH_HST not available", result.stdout)
        self.assertIn("CONFIG_DM_MULTIPATH_IOA not available", result.stdout)

    def test_rasdaemon_profile_keeps_trace_events_after_observability_pruning(self):
        wanted = (
            "RAS",
            "EDAC",
            "ACPI_APEI",
            "ACPI_APEI_GHES",
            "ACPI_APEI_PCIEAER",
            "PCIEPORTBUS",
            "PCIEAER",
            "FTRACE",
            "ENABLE_DEFAULT_TRACERS",
            "TRACING",
            "TRACEPOINTS",
            "EVENT_TRACING",
            "X86_MCE",
            "MEMORY_FAILURE",
            "MEMORY_HOTPLUG",
            "DEBUG_FS",
            "DEBUG_FS_ALLOW_ALL",
            "TRACEFS_AUTOMOUNT_DEPRECATED",
        )
        self.add_symbols("X86", "ARCH_SUPPORTS_MEMORY_FAILURE", "FUNCTION_TRACER", *wanted)
        self.set_baseline_symbols(
            X86="y", ARCH_SUPPORTS_MEMORY_FAILURE="y", FUNCTION_TRACER="y", **dict.fromkeys(wanted, "n")
        )
        self.assert_success(self.run_script("--strict", "--prune-observability", "--applications=rasdaemon"))
        for symbol in wanted:
            self.assert_symbol(symbol, "y")
        self.assert_symbol("FUNCTION_TRACER", "n")

        self.assert_success(
            self.run_script(
                "--strict",
                "--prune-observability",
                "--applications=rasdaemon",
                "--disable-symbols=TRACEFS_AUTOMOUNT_DEPRECATED",
            )
        )
        for symbol in wanted:
            self.assert_symbol(symbol, "n" if symbol == "TRACEFS_AUTOMOUNT_DEPRECATED" else "y")

    def test_rasdaemon_page_offlining_respects_architecture_and_overrides(self):
        self.add_symbols("ARCH_SUPPORTS_MEMORY_FAILURE", "MEMORY_FAILURE", "MEMORY_HOTPLUG", "MEMORY_HOTREMOVE")
        self.set_baseline_symbols(
            ARCH_SUPPORTS_MEMORY_FAILURE="n", MEMORY_FAILURE="n", MEMORY_HOTPLUG="n", MEMORY_HOTREMOVE="n"
        )
        self.assert_success(self.run_script("--strict", "--applications=rasdaemon"))
        self.assert_symbol("MEMORY_FAILURE", "n")
        self.assert_symbol("MEMORY_HOTPLUG", "n")
        self.set_baseline_symbols(ARCH_SUPPORTS_MEMORY_FAILURE="y")
        for override in ("--disable-symbols=MEMORY_HOTPLUG", "--protected-config-symbols=MEMORY_HOTPLUG"):
            with self.subTest(override=override):
                self.assert_success(self.run_script("--strict", "--applications=rasdaemon", override))
                self.assert_symbol("MEMORY_FAILURE", "y")
                self.assert_symbol("MEMORY_HOTPLUG", "n")
                self.assert_symbol("MEMORY_HOTREMOVE", "n")
        self.assert_success(self.run_script("--strict", "--applications=rasdaemon"))
        self.assert_symbol("MEMORY_HOTPLUG", "y")
        self.assert_symbol("MEMORY_HOTREMOVE", "n")

    def test_rasdaemon_profile_requests_hardware_support_only_with_evidence(self):
        always = (
            "RAS",
            "PCIEPORTBUS",
            "PCIEAER",
            "FTRACE",
            "ENABLE_DEFAULT_TRACERS",
            "TRACING",
            "TRACEPOINTS",
            "EVENT_TRACING",
            "X86_MCE",
        )
        apei = ("ACPI_APEI", "ACPI_APEI_GHES", "ACPI_APEI_PCIEAER")
        debugfs = ("DEBUG_FS", "DEBUG_FS_ALLOW_ALL")
        memory = ("MEMORY_FAILURE", "MEMORY_HOTPLUG")
        optional = (*apei, *debugfs, "TRACEFS_AUTOMOUNT_DEPRECATED", *memory)
        self.add_symbols("X86", "ARCH_SUPPORTS_MEMORY_FAILURE", "EDAC", "ACPI_EXTLOG", *always, *optional)
        non_ecc = memory_table(correction=3, total=64)

        def run(
            *extra,
            cpuinfo=self.AMD_CPUINFO,
            tables=("MCFG",),
            memory_dmi=non_ecc,
            pci=(),
            version="rasdaemon 1.0.0",
            table_data=None,
            unreadable=(),
            extlog="y",
        ):
            shutil.rmtree(self.root / "host", ignore_errors=True)
            self.set_baseline_symbols(
                X86="y",
                ARCH_SUPPORTS_MEMORY_FAILURE="y",
                ACPI_EXTLOG=extlog,
                **dict.fromkeys((*always, *optional), "n"),
            )
            env = self.make_host_root(cpuinfo=cpuinfo, acpi_tables=tables, memory=memory_dmi, pci=pci)
            for name, data in (table_data or {}).items():
                (self.root / "host/sys/firmware/acpi/tables" / name).write_bytes(data)
            for name in unreadable:
                (self.root / "host/sys/firmware/acpi/tables" / name).chmod(0)
            if version is not None:
                env["KC_RASDAEMON_VERSION"] = version
            result = self.run_script("--strict", "--platform-drivers=auto", "--applications=rasdaemon", *extra, env=env)
            self.assert_success(result)
            for symbol in always:
                self.assert_symbol(symbol, "y")
            return result

        # AMD, non-ECC DIMMs, no HEST/ERST and rasdaemon 1.0: only the trace events remain.
        result = run()
        for symbol in optional:
            self.assert_symbol(symbol, "n")
        for text in (
            "EDAC: DRAM ECC is off",
            "ACPI_APEI: no HEST or ERST ACPI table",
            "DEBUG_FS, DEBUG_FS_ALLOW_ALL: rasdaemon 1.0.0 reads tracefs",
            "TRACEFS_AUTOMOUNT_DEPRECATED: rasdaemon 1.0.0 reads /sys/kernel/tracing",
            "MEMORY_FAILURE, MEMORY_HOTPLUG: DRAM ECC is off",
        ):
            self.assertIn(f"rasdaemon does not request {text}", result.stdout)

        # Older or unknown releases still find tracefs only through debugfs.
        for version in ("rasdaemon 0.8.4", None):
            with self.subTest(version=version):
                run(version=version)
                for symbol in (*debugfs, "TRACEFS_AUTOMOUNT_DEPRECATED"):
                    self.assert_symbol(symbol, "y")

        # An Intel CPU may expose ACPI EXTLOG, which needs debugfs ras/daemon_active.
        run(cpuinfo=self.INTEL_CPUINFO)
        for symbol in debugfs:
            self.assert_symbol(symbol, "y")
        self.assert_symbol("TRACEFS_AUTOMOUNT_DEPRECATED", "n")

        # acpi_extlog also needs the eMCA _DSM under \_SB: readable tables without
        # its UUID rule it out, and the UUID in any SSDT keeps debugfs.
        emca_dsm = b"\x08_DSM\x11\x13\x0a\x10" + bytes.fromhex("af353e6610cca44188ea5470af055295")
        result = run(cpuinfo=self.INTEL_CPUINFO, tables=("DSDT", "SSDT1", "SSDT2"))
        for symbol in debugfs:
            self.assert_symbol(symbol, "n")
        self.assertIn(
            "rasdaemon does not request DEBUG_FS, DEBUG_FS_ALLOW_ALL: rasdaemon 1.0.0 reads "
            "tracefs and the ACPI tables have no eMCA _DSM for ACPI EXTLOG",
            result.stdout,
        )
        run(cpuinfo=self.INTEL_CPUINFO, tables=("DSDT", "SSDT1", "SSDT2"), table_data={"SSDT2": b"SSDT" + emca_dsm})
        for symbol in debugfs:
            self.assert_symbol(symbol, "y")
        # eMCA on the host is not enough: the profile never enables acpi_extlog,
        # so debugfs follows the ACPI_EXTLOG the config keeps or the caller requests.
        emca = {"cpuinfo": self.INTEL_CPUINFO, "tables": ("DSDT",), "table_data": {"DSDT": b"DSDT" + emca_dsm}}
        for extlog, extra, expected in (
            ("n", (), "n"),
            ("n", ("--enable-symbols=ACPI_EXTLOG",), "y"),
            ("y", ("--disable-symbols=ACPI_EXTLOG",), "n"),
        ):
            with self.subTest(extlog=extlog, extra=extra):
                result = run(*extra, extlog=extlog, **emca)
                for symbol in debugfs:
                    self.assert_symbol(symbol, expected)
                if expected == "n":
                    self.assertIn(
                        "rasdaemon does not request DEBUG_FS, DEBUG_FS_ALLOW_ALL: rasdaemon 1.0.0 "
                        "reads tracefs and ACPI_EXTLOG is off in this config",
                        result.stdout,
                    )
        if os.geteuid() != 0:
            # The tables are root-only on a real host; an unreadable one rules nothing out.
            run(cpuinfo=self.INTEL_CPUINFO, tables=("DSDT", "SSDT1"), unreadable=("SSDT1",))
            for symbol in debugfs:
                self.assert_symbol(symbol, "y")

        # HEST means firmware-first errors through GHES, PCIe AER ones included;
        # ERST alone needs only APEI.
        run(tables=("HEST",))
        for symbol in apei:
            self.assert_symbol(symbol, "y")
        result = run(tables=("ERST",))
        self.assert_symbol("ACPI_APEI", "y")
        self.assert_symbol("ACPI_APEI_GHES", "n")
        self.assert_symbol("ACPI_APEI_PCIEAER", "n")
        self.assertIn("rasdaemon does not request ACPI_APEI_GHES, ACPI_APEI_PCIEAER: no HEST ACPI table", result.stdout)
        # Without a readable ACPI table directory nothing is ruled out.
        run(tables=())
        for symbol in apei:
            self.assert_symbol(symbol, "y")

        # Unknown ECC, or a CXL memory device, keeps memory error handling.
        result = run(memory_dmi=None)
        self.assertNotIn("rasdaemon does not request EDAC", result.stdout)
        for symbol in memory:
            self.assert_symbol(symbol, "y")
        run(pci=(("0000:40:00.0", "0x8086", "0x0d93", "0x050210"),))
        for symbol in memory:
            self.assert_symbol(symbol, "y")

        # Explicit overrides still win over the profile request.
        run("--disable-symbols=DEBUG_FS", version=None)
        self.assert_symbol("DEBUG_FS", "n")
        self.assert_symbol("TRACEFS_AUTOMOUNT_DEPRECATED", "y")

    def test_server_profile_keeps_lockup_and_hung_task_detection(self):
        detectors = (
            "DEBUG_KERNEL",
            "LOCKUP_DETECTOR",
            "SOFTLOCKUP_DETECTOR",
            "DETECT_HUNG_TASK",
            "DETECT_HUNG_TASK_BLOCKER",
        )
        side_effects = ("DEBUG_MISC", "X86_DEBUG_FPU", "RCU_TRACE")
        self.add_symbols(*detectors, *side_effects)
        self.set_baseline_symbols(**dict.fromkeys(detectors, "n"), **dict.fromkeys(side_effects, "y"))
        # The debug/trace prune lists every one of them; the server profile runs later.
        self.assert_success(self.run_script("--strict", "--prune-debug-trace", "--optimization-profile=server"))
        for symbol in detectors:
            self.assert_symbol(symbol, "y")
        for symbol in side_effects:
            self.assert_symbol(symbol, "n")
        self.assert_success(self.run_script("--strict", "--prune-debug-trace"))
        for symbol in detectors[:4]:  # the fixed list; the blocker dump is found by menu in real trees
            self.assert_symbol(symbol, "n")
        self.assert_success(
            self.run_script(
                "--strict", "--optimization-profile=server", "--disable-symbols=SOFTLOCKUP_DETECTOR,DETECT_HUNG_TASK"
            )
        )
        self.assert_symbol("SOFTLOCKUP_DETECTOR", "n")
        self.assert_symbol("DETECT_HUNG_TASK", "n")
        # A baseline that already debugs keeps its own debug choices.
        self.set_baseline_symbols(DEBUG_KERNEL="y", DEBUG_MISC="y", SOFTLOCKUP_DETECTOR="n")
        self.assert_success(self.run_script("--strict", "--optimization-profile=server"))
        self.assert_symbol("SOFTLOCKUP_DETECTOR", "y")
        self.assert_symbol("DEBUG_MISC", "y")

    def test_profiles_leave_promptless_symbols_to_their_selectors(self):
        self.add_kconfig("""
            config SUNRPC
            \ttristate
            config NFSD
            \ttristate "NFS server support"
        """)
        self.set_baseline_symbols(SUNRPC="m", NFSD="n")
        # An earlier explicit request for the hidden symbol is dropped as well.
        result = self.run_script("--strict", "--applications=nfs-server")
        self.assert_success(result)
        self.assertIn("no prompt, left to the options that select them:", result.stdout)
        self.assertNotIn("Enabling: CONFIG_SUNRPC", result.stdout)
        self.assert_symbol("SUNRPC", "m")
        self.assert_symbol("NFSD", "y")

    def test_atop_builds_the_connector_in_for_proc_events(self):
        self.add_symbols("MODULES", "TASKSTATS", "PROC_EVENTS")
        self.add_symbols("CONNECTOR", kind="tristate")
        self.set_baseline_symbols(MODULES="y", CONNECTOR="m", PROC_EVENTS="n")
        self.assert_success(self.run_script("--strict", "--applications=atop"))
        self.assert_symbol("CONNECTOR", "y")
        self.assert_symbol("PROC_EVENTS", "y")

    def test_debug_wx_value_is_carried_to_check_wx(self):
        self.add_symbols("MMU")
        self.add_kconfig("""
            config CHECK_WX
            \tbool "Warn on W+X mappings at boot"
            \tdepends on MMU
        """)
        original = self.baseline

        def use(**values):
            self.baseline = original
            self.config.write_text(original)
            self.set_baseline_symbols(MMU="y", **values)

        use(DEBUG_WX="n")
        self.assert_success(self.run_script("--strict"))
        self.assert_symbol("CHECK_WX", "n")
        use(DEBUG_WX="y")
        self.assert_success(self.run_script("--strict"))
        self.assert_symbol("CHECK_WX", "y")
        use(DEBUG_WX="y", CHECK_WX="n")
        self.assert_success(self.run_script("--strict"))
        self.assert_symbol("CHECK_WX", "n")
        use()
        self.assert_success(self.run_script("--strict"))
        self.assertNotIn("CHECK_WX", self.config.read_text())
        self.baseline = original
        self.config.write_text(original)
        self.set_baseline_symbols(MMU="n", DEBUG_WX="y")
        self.assert_success(self.run_script("--strict"))
        self.assertNotIn("CHECK_WX", self.config.read_text())
        use(DEBUG_WX="y")
        self.assert_success(self.run_script("--strict", "--disable-symbols=CHECK_WX"))
        self.assert_symbol("CHECK_WX", "n")
        use(DEBUG_WX="y")
        result = self.run_script("--strict", "--protected-config-symbols=CHECK_WX")
        self.assert_success(result)
        self.assertNotIn("CHECK_WX", self.config.read_text())
        self.assertIn("Skipping protected symbol: CONFIG_CHECK_WX", result.stdout)

    def test_pnfs_block_layout_follows_an_enabled_pnfs_block(self):
        self.add_kconfig("""
            config NFS_V4
            \ttristate "NFS client support for NFS version 4"
            config BLOCK
            \tbool
            config BLK_DEV_DM
            \ttristate "Device mapper support"
            config PNFS_BLOCK_LAYOUT
            \tbool "NFS client support for pNFS block layouts"
            \tdepends on NFS_V4 && BLOCK && BLK_DEV_DM
        """)
        original = self.baseline

        def use(**values):
            self.baseline = original
            self.config.write_text(original)
            self.set_baseline_symbols(NFS_V4="y", BLOCK="y", BLK_DEV_DM="y", **values)

        for old in ("y", "m"):
            with self.subTest(old=old):
                use(PNFS_BLOCK=old)
                self.assert_success(self.run_script("--strict"))
                self.assert_symbol("PNFS_BLOCK_LAYOUT", "y")
        use(PNFS_BLOCK="n")
        self.assert_success(self.run_script("--strict"))
        self.assertNotIn("PNFS_BLOCK_LAYOUT", self.config.read_text())
        use()
        self.assert_success(self.run_script("--strict"))
        self.assertNotIn("PNFS_BLOCK_LAYOUT", self.config.read_text())
        use(PNFS_BLOCK="y", PNFS_BLOCK_LAYOUT="n")
        self.assert_success(self.run_script("--strict"))
        self.assert_symbol("PNFS_BLOCK_LAYOUT", "n")
        use(PNFS_BLOCK="y")
        self.assert_success(self.run_script("--strict", "--disable-symbols=PNFS_BLOCK_LAYOUT"))
        self.assert_symbol("PNFS_BLOCK_LAYOUT", "n")
        self.baseline = original
        self.config.write_text(original)
        self.set_baseline_symbols(NFS_V4="y", BLOCK="n", BLK_DEV_DM="y", PNFS_BLOCK="y")
        self.assert_success(self.run_script("--strict"))
        self.assertNotIn("PNFS_BLOCK_LAYOUT", self.config.read_text())

    def test_desktop_enables_preempt_dynamic_on_7_4_lazy_targets(self):
        # 7.4 dropped HAVE_PREEMPT_DYNAMIC; ARCH_HAS_PREEMPT_LAZY gates PREEMPT_DYNAMIC.
        self.add_symbols("ARCH_HAS_PREEMPT_LAZY", "PREEMPT_DYNAMIC")
        self.set_baseline_symbols(ARCH_HAS_PREEMPT_LAZY="y")
        lines = [line for line in self.config.read_text().splitlines() if "PREEMPT_DYNAMIC" not in line]
        self.baseline = "\n".join(lines) + "\n"
        self.config.write_text(self.baseline)
        self.assert_success(self.run_script("--strict", "--optimization-profile=desktop"))
        self.assert_symbol("PREEMPT_DYNAMIC", "y")

    def test_legacy_pruning_moves_sysfb_simplefb_to_efidrm_and_vesadrm(self):
        self.add_kconfig("""
            config SYSFB_SIMPLEFB
            \tbool "Mark VGA/VBE/EFI FB as generic system framebuffer (deprecated)"
        """)
        self.add_symbols("X86", "EFI", "MODULES", "FB_SIMPLE")
        self.add_symbols("DRM_SIMPLEDRM", "DRM_EFIDRM", "DRM_VESADRM", kind="tristate")
        base = dict(
            X86="y",
            EFI="y",
            MODULES="y",
            SYSFB_SIMPLEFB="y",
            DRM_SIMPLEDRM="y",
            DRM_EFIDRM="n",
            DRM_VESADRM="n",
            FB_SIMPLE="n",
        )
        # 7.2 does not deprecate it yet: nothing changes.
        self.write_tree_version(7, 2)
        self.set_baseline_symbols(**base)
        self.assert_success(self.run_script("--strict", "--prune-legacy"))
        self.assert_symbol("SYSFB_SIMPLEFB", "y")
        self.write_tree_version(7, 3)
        for simpledrm in ("y", "m"):
            with self.subTest(simpledrm=simpledrm):
                self.set_baseline_symbols(**base | {"DRM_SIMPLEDRM": simpledrm})
                result = self.run_script("--strict", "--prune-legacy")
                self.assert_success(result)
                self.assertIn("Migrating CONFIG_SYSFB_SIMPLEFB to CONFIG_DRM_EFIDRM CONFIG_DRM_VESADRM", result.stdout)
                self.assert_symbol("SYSFB_SIMPLEFB", "n")
                self.assert_symbol("DRM_EFIDRM", simpledrm)
                self.assert_symbol("DRM_VESADRM", simpledrm)
        # The fbdev simplefb console still needs it; with no user it just goes.
        self.set_baseline_symbols(**base | {"DRM_SIMPLEDRM": "n", "FB_SIMPLE": "y"})
        result = self.run_script("--strict", "--prune-legacy")
        self.assert_success(result)
        self.assertIn("Retaining CONFIG_SYSFB_SIMPLEFB", result.stdout)
        self.assert_symbol("SYSFB_SIMPLEFB", "y")
        self.set_baseline_symbols(**base | {"DRM_SIMPLEDRM": "n", "FB_SIMPLE": "n"})
        self.assert_success(self.run_script("--strict", "--prune-legacy"))
        self.assert_symbol("SYSFB_SIMPLEFB", "n")
        self.assert_symbol("DRM_EFIDRM", "n")

    def test_cephfs_inline_data_is_kept_and_its_absence_reported(self):
        self.add_kconfig("""
            config CEPH_FS_INLINE_DATA
            \tbool "Enable CephFS inline data support (deprecated)"
        """)
        self.add_symbols("CEPH_LIB", "CEPH_FS")
        # A filesystem that still holds inline data needs it: legacy pruning keeps it.
        self.set_baseline_symbols(CEPH_LIB="y", CEPH_FS="y", CEPH_FS_INLINE_DATA="y")
        result = self.run_script("--strict", "--prune-legacy", "--applications=ceph")
        self.assert_success(result)
        self.assert_symbol("CEPH_FS_INLINE_DATA", "y")
        self.assertNotIn("CEPH_FS_INLINE_DATA is off", result.stdout)
        self.set_baseline_symbols(CEPH_FS_INLINE_DATA="n")
        result = self.run_script("--strict", "--applications=ceph")
        self.assert_success(result)
        self.assertIn("CEPH_FS_INLINE_DATA is off", result.stdout)
        self.assert_symbol("CEPH_FS_INLINE_DATA", "n")

    def test_firehol_requests_the_xtables_its_rules_use(self):
        syms = (
            "NETFILTER_XTABLES_LEGACY",
            "IP_NF_IPTABLES_LEGACY",
            "NETFILTER_XT_TARGET_TCPMSS",
            "NETFILTER_XT_TARGET_NETMAP",
            "NETFILTER_XT_TARGET_CT",
            "NETFILTER_XT_MATCH_PHYSDEV",
            "NF_NAT_FTP",
            "NFT_NAT",
        )
        self.add_symbols("BRIDGE", "BRIDGE_NETFILTER", *syms)
        # physdev only matches bridged traffic: without BRIDGE it cannot be enabled.
        for bridge in ("n", "y"):
            with self.subTest(bridge=bridge):
                self.set_baseline_symbols(BRIDGE=bridge, BRIDGE_NETFILTER="n", **dict.fromkeys(syms, "n"))
                self.assert_success(self.run_script("--strict", "--prune-legacy", "--applications=firehol"))
                for symbol in syms:
                    self.assert_symbol(symbol, bridge if symbol == "NETFILTER_XT_MATCH_PHYSDEV" else "y")
                self.assert_symbol("BRIDGE_NETFILTER", bridge)

    def test_a_profile_accepts_a_module_and_an_explicit_request_does_not(self):
        self.add_symbols("BRIDGE", "BRIDGE_NETFILTER", kind="tristate")
        self.set_baseline_symbols(BRIDGE="m", BRIDGE_NETFILTER="n")
        env = {"LIMIT_TO_MODULE": "BRIDGE_NETFILTER"}
        self.assert_success(self.run_script("--strict", "--applications=docker", env=env))
        self.assert_symbol("BRIDGE_NETFILTER", "m")
        for args in ((), ("--applications=docker",)):
            with self.subTest(args=args):
                result = self.run_script("--strict", "--enable-symbols=BRIDGE_NETFILTER", *args, env=env)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("CONFIG_BRIDGE_NETFILTER requested=y final=m", result.stderr)

    def test_an_on_demand_module_of_a_profile_is_accepted_as_a_module(self):
        # iptables-legacy sees the symbol enabled by docker and asks for y; a modular NF_NAT only allows m.
        self.add_symbols("MODULES")
        self.add_symbols("IP_NF_NAT", kind="tristate")
        self.set_baseline_symbols(MODULES="y", IP_NF_NAT="y")
        env = {"LIMIT_TO_MODULE": "IP_NF_NAT"}
        self.assert_success(self.run_script("--strict", "--applications=docker,iptables-legacy", env=env))
        self.assert_symbol("IP_NF_NAT", "m")
        result = self.run_script(
            "--strict", "--applications=docker,iptables-legacy", "--enable-symbols=IP_NF_NAT", env=env
        )
        self.assertNotEqual(result.returncode, 0)

    def test_docker_enables_the_parents_that_a_minimal_config_leaves_off(self):
        parents = ("NETFILTER", "NETFILTER_ADVANCED", "BPF_SYSCALL")
        self.add_symbols(*parents, "BRIDGE_NETFILTER", "CGROUP_BPF")
        self.set_baseline_symbols(**dict.fromkeys(parents, "n"))
        self.assert_success(self.run_script("--strict", "--applications=docker"))
        for symbol in (*parents, "BRIDGE_NETFILTER", "CGROUP_BPF"):
            self.assert_symbol(symbol, "y")

    def test_a_pruned_child_stays_off_when_an_application_turns_its_parent_on(self):
        # Turning IP_SET on runs olddefconfig, which forgets the pruned child while its parent is still off.
        self.add_symbols("IP_SET", "NETFILTER_ADVANCED", "NF_CT_PROTO_UDPLITE")
        self.set_baseline_symbols(IP_SET="n", NETFILTER_ADVANCED="n", NF_CT_PROTO_UDPLITE="n")
        result = self.run_script(
            "--strict",
            "--prune-legacy",
            "--applications=firehol",
            env={"DEFAULT_ON": "NF_CT_PROTO_UDPLITE:NETFILTER_ADVANCED"},
        )
        self.assert_success(result)
        self.assert_symbol("NETFILTER_ADVANCED", "y")
        self.assert_symbol("NF_CT_PROTO_UDPLITE", "n")

    def test_rasdaemon_needs_no_default_tracer_when_another_one_is_on(self):
        env = self.make_host_root(cpuinfo=self.INTEL_CPUINFO)
        self.add_symbols("GENERIC_TRACER", "ENABLE_DEFAULT_TRACERS")
        args = ("--strict", "--applications=rasdaemon")
        for tracer, extra, accepted in (("y", (), True), ("n", (), False), ("y", ("ENABLE_DEFAULT_TRACERS",), False)):
            with self.subTest(tracer=tracer, explicit=extra):
                self.set_baseline_symbols(GENERIC_TRACER=tracer, ENABLE_DEFAULT_TRACERS="n")
                result = self.run_script(
                    *args,
                    *(f"--enable-symbols={sym}" for sym in extra),
                    env=env | {"DROP_SYMBOLS": "ENABLE_DEFAULT_TRACERS"},
                )
                self.assertEqual(result.returncode == 0, accepted, result.stderr)

    def test_video_leaves_the_gtt_helper_to_the_options_that_select_it(self):
        self.add_symbols("DRM", "DRM_AMDGPU", "DRM_I915", "AGP_INTEL")
        self.add_kconfig("config INTEL_GTT\n\ttristate\n")
        self.set_baseline_symbols(DRM="y", DRM_I915="y", AGP_INTEL="y", INTEL_GTT="y")
        self.assert_success(self.run_script("--strict", "--video-support=amd"))
        self.assert_symbol("DRM_I915", "n")
        self.assert_symbol("INTEL_GTT", "y")

    def test_nfs_server_reminds_about_nfsdcld_without_enabling_legacy_tracking(self):
        self.add_symbols("NFSD", "NFSD_V4", "NFSD_LEGACY_CLIENT_TRACKING")
        self.set_baseline_symbols(NFSD="y", NFSD_V4="y", NFSD_LEGACY_CLIENT_TRACKING="n")
        result = self.run_script("--strict", "--applications=nfs-server")
        self.assert_success(result)
        self.assertIn("nfsdcld", result.stdout)
        self.assert_symbol("NFSD_LEGACY_CLIENT_TRACKING", "n")
        self.assert_success(
            self.run_script("--strict", "--applications=nfs-server", "--enable-symbols=NFSD_LEGACY_CLIENT_TRACKING")
        )
        self.assert_symbol("NFSD_LEGACY_CLIENT_TRACKING", "y")

    def test_unsupported_control_does_not_invent_symbol(self):
        kconfig = self.tree / "Kconfig"
        kconfig.write_text(
            kconfig.read_text().replace('config SCHED_CACHE\n\tbool "SCHED_CACHE"', 'config OTHER\n\tbool "OTHER"')
        )
        result = self.run_script("--strict", "--sched-cache=on")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("not defined", result.stderr)
        self.assert_untouched()

    def test_kconfig_parser_fixtures_are_not_kernel_symbols(self):
        kconfig = self.tree / "Kconfig"
        kconfig.write_text(kconfig.read_text().replace("SCHED_CACHE", "OTHER"))
        tests = self.tree / "scripts/kconfig/tests/example"
        tests.mkdir(parents=True)
        (tests / "Kconfig").write_text('config SCHED_CACHE\n\tbool "Test"\n')
        result = self.run_script("--strict", "--sched-cache=on")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("not defined", result.stderr)

    def test_damon_sanity_pruning(self):
        result = self.run_script("--prune-debug-trace")
        self.assert_success(result)
        self.assertIn("# CONFIG_DAMON_DEBUG_SANITY is not set", self.config.read_text())

    def test_compression_preset_preserves_boot_decoders(self):
        result = self.run_script("--all-optimizations")
        self.assert_success(result)
        after = self.config.read_text()
        for sym in [
            "RD_GZIP",
            "RD_XZ",
            "FW_LOADER_COMPRESS",
            "FW_LOADER_COMPRESS_XZ",
            "FW_LOADER_COMPRESS_ZSTD",
            "KERNEL_ZSTD",
        ]:
            self.assertIn(f"CONFIG_{sym}=y", after)

    def test_explicit_initrd_decoder_is_additive(self):
        self.assert_success(self.run_script("--initrd-compression=zstd"))
        for sym in ["RD_GZIP", "RD_XZ", "RD_ZSTD"]:
            self.assertIn(f"CONFIG_{sym}=y", self.config.read_text())

    def test_conflicting_initrd_options(self):
        result = self.run_script("--initrd-compression=zstd", "--initrd-support=off")
        self.assertNotEqual(result.returncode, 0)
        self.assert_untouched()

    def test_explicit_firmware_compression(self):
        self.assert_success(self.run_script("--firmware-compression=off"))
        self.assertIn("# CONFIG_FW_LOADER_COMPRESS is not set", self.config.read_text())

    def test_environment_and_cli_precedence(self):
        result = self.run_script("--sched-cache=off", env={"SCHED_CACHE": "on"})
        self.assert_success(result)
        self.assertIn("# CONFIG_SCHED_CACHE is not set", self.config.read_text())

    def test_empty_environment_variable_is_not_an_explicit_choice(self):
        self.add_symbols("X86", "EFI", "EFI_STUB", "EFIVAR_FS")
        env = self.make_host_root(cpuinfo="processor : 0\nflags : fpu sse\n", efi=True)
        for extra in ({}, {"UEFI_SUPPORT": ""}):
            with self.subTest(extra=extra):
                self.set_baseline_symbols(X86="y", EFI="n")
                self.assert_success(self.run_script("--native-arch", env=env | extra))
                self.assert_symbol("EFI", "y")

    def test_positional_paths_override_the_environment(self):
        other = self.root / "other"
        shutil.copytree(self.tree, other)
        other_config = other / "custom.config"
        other_config.write_text(self.baseline)
        env = {"KSRCDIR": str(self.tree), "CONFIG_FILE": ".config"}
        self.assert_success(self.run_script("custom.config", "--sched-cache=on", source=other, env=env))
        self.assert_untouched()
        self.assertEqual((other / ".config").read_text(), self.baseline)
        self.assertIn("CONFIG_SCHED_CACHE=y\n", other_config.read_text())
        flags = (f"--kernel-srcdir={self.tree}", "--config-file=.config")
        self.assert_success(self.run_script("custom.config", *flags, "--sched-cache=on", source=other))
        self.assertIn("CONFIG_SCHED_CACHE=y\n", self.config.read_text())

    def test_permissions_and_backup_are_preserved(self):
        self.config.chmod(0o640)
        self.assert_success(self.run_script("--sched-cache=on"))
        self.assertEqual(self.config.stat().st_mode & 0o777, 0o640)
        backups = list(self.tree.glob(".config.bak.*"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_text(), self.baseline)

    def test_backups_are_unique_and_repeated_run_is_idempotent(self):
        self.assert_success(self.run_script("--sched-cache=on"))
        self.assert_success(self.run_script("--sched-cache=off"))
        backups = list(self.tree.glob(".config.bak.*"))
        self.assertEqual(len(backups), 2)
        before = self.config.read_bytes()
        self.assert_success(self.run_script("--sched-cache=off"))
        self.assertEqual(self.config.read_bytes(), before)
        self.assertEqual(len(list(self.tree.glob(".config.bak.*"))), 2)

    def test_concurrent_edit_is_preserved(self):
        result = self.run_script("--sched-cache=on", env={"CHANGE_ORIGINAL": "1"})
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Original config changed", result.stderr)
        self.assertEqual(self.config.read_text(), "CONFIG_EDITED_EXTERNALLY=y\n")
        self.assertFalse(list(self.tree.glob(".config.bak.*")))

    def test_symlink_target_is_updated_without_replacing_link(self):
        target = self.tree / "target.config"
        self.config.rename(target)
        self.config.symlink_to(target.name)
        self.assert_success(self.run_script("--sched-cache=on"))
        self.assertTrue(self.config.is_symlink())
        self.assertIn("CONFIG_SCHED_CACHE=y", target.read_text())

    def test_kernel_compression_choice_respects_protected_sibling(self):
        result = self.run_script("--strict", "--kernel-compression=zstd", "--protected-config-symbols=KERNEL_GZIP")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("conflicts with protected CONFIG_KERNEL_GZIP", result.stderr)
        self.assert_untouched()

    def test_uclamp_autogroup_override_desktop_and_keep(self):
        self.add_symbols("UCLAMP_TASK", "SCHED_AUTOGROUP", "CPU_FREQ", "CPU_FREQ_GOV_SCHEDUTIL")
        self.assert_success(
            self.run_script("--strict", "--optimization-profile=desktop", "--uclamp=off", "--autogroup=off")
        )
        self.assert_symbol("UCLAMP_TASK", "n")
        self.assert_symbol("SCHED_AUTOGROUP", "n")
        self.assert_success(self.run_script("--strict", "--uclamp=on", "--autogroup=on"))
        self.assert_symbol("UCLAMP_TASK", "y")
        self.assert_symbol("CPU_FREQ", "y")
        self.assert_symbol("CPU_FREQ_GOV_SCHEDUTIL", "y")
        self.assert_symbol("SCHED_AUTOGROUP", "y")
        self.assert_success(self.run_script("--strict", "--uclamp=keep", "--autogroup=keep"))
        self.assert_symbol("UCLAMP_TASK", "y")
        self.assert_symbol("SCHED_AUTOGROUP", "y")

    def test_native_aes_acceleration_for_supported_trees(self):
        self.add_symbols("X86", "MODULES", "KMSAN", "X86_NATIVE_CPU")
        env = self.make_host_root(cpuinfo="processor : 0\nflags : aes cx16\n")
        self.add_symbols("CRYPTO", "CRYPTO_AES", kind="tristate")
        self.add_kconfig(
            """
            config CRYPTO_AES_NI_INTEL
            \ttristate "AES-NI/VAES"
            \tdepends on X86
        """,
            path="arch/x86/crypto/Kconfig",
        )
        cases: tuple[tuple[tuple[str, ...], dict[str, str], str], ...] = (
            ((), {}, "m"),
            ((), {"CRYPTO": "m", "CRYPTO_AES": "m"}, "m"),
            ((), {"MODULES": "n"}, "y"),
            ((), {"CRYPTO_AES_NI_INTEL": "y"}, "y"),
            ((), {"CRYPTO_AES_NI_INTEL": "m"}, "m"),
            (("--enable-symbols=CRYPTO_AES_NI_INTEL",), {"CRYPTO_AES_NI_INTEL": "m"}, "y"),
            (("--disable-symbols=CRYPTO_AES_NI_INTEL",), {}, "n"),
            (("--protected-config-symbols=CRYPTO_AES_NI_INTEL",), {}, "n"),
            (("--optimization-profile=none",), {}, "m"),
            (("--native-cpu=none",), {}, "n"),
            (("--native-cpu=off",), {}, "n"),
            (("--native-cpu=off",), {"CRYPTO_AES_NI_INTEL": "m"}, "m"),
            (("--native-cpu=on",), {}, "m"),
            ((), {"X86": "n"}, "n"),
            ((), {"KMSAN": "y"}, "n"),
            ((), {"CRYPTO": "n", "CRYPTO_AES": "n"}, "n"),
            ((), {"CRYPTO_AES": "n"}, "n"),
        )
        for args, overrides, expected in cases:
            with self.subTest(args=args, overrides=overrides):
                self.set_baseline_symbols(
                    **dict(
                        X86="y",
                        MODULES="y",
                        KMSAN="n",
                        CRYPTO="y",
                        X86_NATIVE_CPU="n",
                        CRYPTO_AES="y",
                        CRYPTO_AES_NI_INTEL="n",
                    )
                    | overrides
                )
                self.assert_success(
                    self.run_script("--strict", "--optimization-profile=server", "--native-cpu=auto", *args, env=env)
                )
                self.assert_symbol("CRYPTO_AES_NI_INTEL", expected)
                self.assert_symbol("X86_NATIVE_CPU", "y" if "--native-cpu=on" in args else "n")
        # Linux 7.3 defines CRYPTO_LIB_AES_XTS, yet aesni-intel still provides VAES/AVX512 bulk modes.
        self.add_symbols("CRYPTO_LIB_AES_XTS", kind="tristate")
        self.set_baseline_symbols(X86="y", MODULES="y", CRYPTO="y", CRYPTO_AES="y", CRYPTO_AES_NI_INTEL="n")
        self.assert_success(self.run_script("--strict", "--native-cpu=auto", env=env))
        self.assert_symbol("CRYPTO_AES_NI_INTEL", "m")
        # Linux 7.4+ moves bulk skciphers to libaes and aesni-intel selects CRYPTO_XTS while keeping GCM.
        self.add_symbols("CRYPTO_GCM", "CRYPTO_XTS", "CRYPTO_CBC", kind="tristate")
        (self.tree / "arch/x86/crypto/Kconfig").write_text(
            'config CRYPTO_AES_NI_INTEL\n\ttristate "AES-GCM"\n\tdepends on X86\n\tselect CRYPTO_XTS\n\tselect CRYPTO_CBC\n'
        )
        self.set_baseline_symbols(
            X86="y", MODULES="y", CRYPTO="y", CRYPTO_AES="y", CRYPTO_GCM="n", CRYPTO_AES_NI_INTEL="n"
        )
        self.assert_success(self.run_script("--strict", "--native-cpu=auto", env=env))
        self.assert_symbol("CRYPTO_AES_NI_INTEL", "n")
        self.set_baseline_symbols(CRYPTO_GCM="y", CRYPTO_AES_NI_INTEL="n", CRYPTO_XTS="n", CRYPTO_CBC="n")
        for override in ("--disable-symbols=CRYPTO_CBC", "--protected-config-symbols=CRYPTO_XTS"):
            with self.subTest(override=override):
                self.config.write_text(self.baseline)
                self.assert_success(self.run_script("--strict", "--native-cpu=auto", override, env=env))
                self.assert_symbol("CRYPTO_AES_NI_INTEL", "n")
        self.config.write_text(self.baseline)
        self.assert_success(self.run_script("--strict", "--native-cpu=auto", env=env))
        self.assert_symbol("CRYPTO_AES_NI_INTEL", "m")

    def test_native_aes_requires_evidence_from_every_cpu(self):
        self.add_symbols("X86", "MODULES", "CRYPTO", "CRYPTO_AES")
        self.add_symbols("CRYPTO_AES_NI_INTEL", kind="tristate")
        cases = (
            ("", "n"),
            ("processor : 0\nflags : vaes aes_extra\n", "n"),
            ("processor : 0\nFeatures : aes\n", "n"),
            ("processor : 0\nflags : aes\n\nprocessor : 1\nflags : cx16\n", "n"),
            ("processor : 0\nflags : aes\n\nprocessor : 1\n", "n"),
            ("processor : 0\nflags : aes\n\nprocessor : 1\nflags : aes cx16\n", "m"),
        )
        env = self.make_host_root()
        for cpuinfo, expected in cases:
            with self.subTest(cpuinfo=cpuinfo):
                env = self.make_host_root(cpuinfo=cpuinfo)
                self.set_baseline_symbols(X86="y", MODULES="y", CRYPTO="y", CRYPTO_AES="y", CRYPTO_AES_NI_INTEL="n")
                result = self.run_script("--strict", "--native-cpu=auto", env=env)
                self.assert_success(result)
                self.assert_symbol("CRYPTO_AES_NI_INTEL", expected)
                if expected == "n":
                    self.assertIn("CPU flag aes is not confirmed", result.stdout)
        self.set_baseline_symbols(CRYPTO_AES_NI_INTEL="n")
        self.assert_success(
            self.run_script("--strict", "--native-cpu=auto", env=env | {"CROSS_COMPILE": "x86_64-linux-gnu-"})
        )
        self.assert_symbol("CRYPTO_AES_NI_INTEL", "n")
        (self.root / "host/proc/cpuinfo").unlink()
        self.assert_success(self.run_script("--strict", "--native-cpu=auto", env=env))
        self.assert_symbol("CRYPTO_AES_NI_INTEL", "n")

    def test_native_posted_msi_follows_profiles_and_final_iommu_settings(self):
        env = self.make_host_root(
            cpuinfo="processor : 0\nflags : cx16\n", cmdline="\n", iommu_caps=(("dmar0", "800000000000000", "8"),)
        )
        self.add_symbols("X86", "X86_64", "IOMMU_SUPPORT", "INTEL_IOMMU", "PCI_MSI", "ACPI", "X86_IO_APIC")
        self.add_kconfig(
            """
            config IRQ_REMAP
            \tbool "Interrupt remapping"
            \tdepends on X86_64 && X86_IO_APIC && PCI_MSI && ACPI
        """,
            path="drivers/iommu/Kconfig",
        )
        self.add_kconfig(
            """
            config X86_POSTED_MSI
            \tbool "MSI delivery by posted interrupts"
            \tdepends on X86_64 && IRQ_REMAP
        """,
            path="arch/x86/Kconfig",
        )
        cases: tuple[tuple[str, tuple[str, ...], dict[str, str], str], ...] = (
            ("server", (), {}, "y"),
            ("desktop", (), {}, "y"),
            ("none", (), {}, "y"),
            ("realtime", (), {}, "y"),
            ("realtime", (), {"X86_POSTED_MSI": "y"}, "y"),
            ("server", ("--native-cpu=none",), {}, "n"),
            ("desktop", ("--native-cpu=none",), {}, "n"),
            ("server", ("--iommu-support=off",), {}, "n"),
            ("server", ("--disable-symbols=IRQ_REMAP",), {}, "n"),
            ("server", ("--disable-symbols=PCI_MSI",), {}, "n"),
            ("server", ("--disable-symbols=ACPI",), {}, "n"),
            ("server", ("--disable-symbols=X86_POSTED_MSI",), {}, "n"),
            ("server", ("--protected-config-symbols=X86_POSTED_MSI",), {}, "n"),
            ("server", (), {"INTEL_IOMMU": "n"}, "n"),
            ("server", (), {"X86_64": "n"}, "n"),
            ("server", (), {"IOMMU_SUPPORT": "n"}, "n"),
        )
        for profile, args, overrides, expected in cases:
            with self.subTest(profile=profile, args=args, overrides=overrides):
                self.set_baseline_symbols(
                    **dict(
                        X86="y",
                        X86_64="y",
                        IOMMU_SUPPORT="y",
                        PCI_MSI="y",
                        ACPI="y",
                        X86_IO_APIC="y",
                        INTEL_IOMMU="y",
                        IRQ_REMAP="y",
                        X86_POSTED_MSI="n",
                    )
                    | overrides
                )
                self.assert_success(
                    self.run_script(
                        "--strict", f"--optimization-profile={profile}", "--native-cpu=auto", *args, env=env
                    )
                )
                self.assert_symbol("X86_POSTED_MSI", expected)

    def test_native_posted_msi_requires_all_iommu_capabilities(self):
        self.add_symbols("X86", "X86_64", "IOMMU_SUPPORT", "INTEL_IOMMU", "IRQ_REMAP", "X86_POSTED_MSI")
        good = ("dmar0", "800000000000000", "8")
        cases = (
            ((good,), "cx16", "", "y"),
            ((good, ("dmar1", "ffffffffffffffff", "ffffffffffffffff")), "cx16", "", "y"),
            ((good, ("dmar1", "0", "8")), "cx16", "", "n"),
            ((good, ("dmar1", "800000000000000", "0")), "cx16", "", "n"),
            ((("dmar0", "800000000000000", None),), "cx16", "", "n"),
            ((("dmar0", "not-hex", "8"),), "cx16", "", "n"),
            ((("dmar0", "18000000000000000", "8"),), "cx16", "", "n"),
            ((), "cx16", "", "n"),
            ((good,), "aes", "", "n"),
            ((good,), "cx16", "intremap=posted_msi", "y"),
            ((good,), "cx16", "intremap=on,nopost", "n"),
            ((good,), "cx16", "intremap=off", "n"),
            ((good,), "cx16", "nointremap", "n"),
            ((good,), "cx16", "intel_iommu=off", "n"),
            ((good,), "cx16", "pci=nomsi", "n"),
        )
        env = self.make_host_root()
        for units, flags, cmdline, expected in cases:
            with self.subTest(units=units, flags=flags, cmdline=cmdline):
                shutil.rmtree(self.root / "host", ignore_errors=True)
                env = self.make_host_root(
                    cpuinfo=f"processor : 0\nflags : {flags}\n",
                    cmdline=cmdline + "\n",
                    iommu_caps=units,
                    acpi_tables=("DMAR",),
                )
                self.set_baseline_symbols(
                    X86="y", X86_64="y", IOMMU_SUPPORT="y", INTEL_IOMMU="y", IRQ_REMAP="y", X86_POSTED_MSI="n"
                )
                result = self.run_script("--strict", "--native-cpu=auto", env=env)
                self.assert_success(result)
                self.assert_symbol("X86_POSTED_MSI", expected)
                self.assertIn("runtime use still requires" if expected == "y" else "posted MSI skipped", result.stdout)
        self.set_baseline_symbols(X86_POSTED_MSI="n")
        (self.root / "host/proc/cmdline").unlink()
        self.assert_success(self.run_script("--strict", "--native-cpu=auto", env=env))
        self.assert_symbol("X86_POSTED_MSI", "n")

    def test_native_arch_alias_mapping_overrides_and_unavailable_candidates(self):
        self.add_symbols("PCI", "PCI_MSI", "NET", "NETDEVICES", "ETHERNET", "NET_VENDOR_TEST", "MODULES")
        self.add_symbols("TEST_NIC", "TEST_UNRELATED", kind="tristate")
        self.add_kconfig("config TEST_HIDDEN\n\ttristate\n")
        source = self.tree / "drivers/net/ethernet/test"
        source.mkdir(parents=True)
        (source / "Makefile").write_text(
            "obj-$(CONFIG_TEST_NIC) += test-nic.o\nobj-$(CONFIG_TEST_HIDDEN) += test-nic.o\n"
        )
        (source / "Kconfig").write_text('config NET_VENDOR_TEST\n\tbool "Test vendor"\n')
        self.set_baseline_symbols(
            PCI="n",
            PCI_MSI="n",
            NET="n",
            NETDEVICES="n",
            ETHERNET="n",
            NET_VENDOR_TEST="n",
            TEST_NIC="n",
            TEST_UNRELATED="m",
            MODULES="y",
        )
        env = self.make_host_root()
        host = Path(env["KC_HOST_ROOT"])
        device = host / "sys/bus/pci/devices/nic"
        device.mkdir(parents=True)
        (device / "class").write_text("0x020000\n")
        (device / "msi_irqs").mkdir()
        (device / "msi_irqs/32").write_text("msix\n")
        driver = host / "sys/bus/pci/drivers/test"
        driver.mkdir(parents=True)
        (driver / "module").symlink_to("/sys/module/test_nic")
        (device / "driver").symlink_to("/sys/bus/pci/drivers/test")
        for flag in ("--native-arch", "--nativer-arch", "NATIVE_ARCH=true"):
            with self.subTest(flag=flag):
                self.config.write_text(self.baseline)
                backups = set(self.tree.glob(".config.bak.*"))
                result = self.run_script("--strict", flag, "--dry-run", env=env)
                self.assert_success(result)
                self.assertEqual(self.config.read_text(), self.baseline)
                self.assertEqual(set(self.tree.glob(".config.bak.*")), backups)
                self.assert_success(self.run_script("--strict", flag, env=env))
                for sym in ("PCI", "PCI_MSI", "NET", "NETDEVICES", "ETHERNET", "NET_VENDOR_TEST"):
                    self.assert_symbol(sym, "y")
                self.assert_symbol("TEST_NIC", "m")
                self.assert_symbol("TEST_UNRELATED", "m")
                self.assertNotIn("CONFIG_TEST_HIDDEN=", self.config.read_text())
        self.config.write_text(self.baseline)
        result = self.run_script("--strict", "--native-arch", env=env | {"DROP_SYMBOLS": "TEST_NIC"})
        self.assert_success(result)
        self.assert_symbol("TEST_NIC", "n")
        self.assertIn("CONFIG_TEST_NIC unavailable with current dependencies", result.stdout)
        for override in ("--disable-symbols=TEST_NIC", "--protected-config-symbols=TEST_NIC"):
            self.config.write_text(self.baseline)
            self.assert_success(self.run_script("--strict", "--native-arch", override, env=env))
            self.assert_symbol("TEST_NIC", "n")
        self.config.write_text(self.baseline)
        backups = set(self.tree.glob(".config.bak.*"))
        self.assert_success(self.run_script("--native-arch", env=env | {"CROSS_COMPILE": "test-"}))
        self.assertEqual(self.config.read_text(), self.baseline)
        self.assertEqual(set(self.tree.glob(".config.bak.*")), backups)
        self.assert_success(self.run_script("--nativer-arch=false", env=env))
        self.assertEqual(self.config.read_text(), self.baseline)
        self.assertEqual(set(self.tree.glob(".config.bak.*")), backups)

    def test_native_arch_requests_the_scsi_lowlevel_menu_only_for_host_adapters(self):
        self.add_symbols("MODULES", "BLOCK", "PCI")
        self.add_kconfig(
            """
            config SCSI
            \ttristate "SCSI device support"
            config BLK_DEV_SD
            \ttristate "SCSI disk support"
            menuconfig SCSI_LOWLEVEL
            \tbool "SCSI low-level drivers"
            if SCSI_LOWLEVEL && SCSI
            config TEST_HBA
            \ttristate "Test host adapter"
            source "drivers/scsi/testraid/Kconfig"
            endif # SCSI_LOWLEVEL
        """,
            "drivers/scsi/Kconfig",
        )
        self.add_kconfig('config TEST_RAID\n\ttristate "Test RAID adapter"\n', "drivers/scsi/testraid/Kconfig")
        (self.tree / "drivers/scsi/Makefile").write_text(
            "obj-$(CONFIG_BLK_DEV_SD) += sd_mod.o\nsd_mod-objs := sd.o\nobj-$(CONFIG_TEST_HBA) += test_hba.o\n"
        )
        (self.tree / "drivers/scsi/testraid/Makefile").write_text("obj-$(CONFIG_TEST_RAID) += test_raid.o\n")
        self.set_baseline_symbols(
            MODULES="y", BLOCK="y", PCI="y", SCSI="y", BLK_DEV_SD="n", SCSI_LOWLEVEL="n", TEST_HBA="n", TEST_RAID="n"
        )
        env = self.make_host_root()
        host = Path(env["KC_HOST_ROOT"])

        def bound(device, driver, module):
            (host / device).mkdir(parents=True)
            (host / f"sys/bus/{driver}").mkdir(parents=True, exist_ok=True)
            (host / f"sys/bus/{driver}/module").symlink_to(f"/sys/module/{module}")
            (host / device / "driver").symlink_to(f"/sys/bus/{driver}")
            return host / device

        # A disk behind AHCI or USB storage: sd only.
        disk = bound("sys/bus/scsi/devices/0:0:0:0", "scsi/drivers/sd", "sd_mod")
        (disk / "type").write_text("0\n")
        self.assert_success(self.run_script("--strict", "--native-arch", env=env))
        self.assert_symbol("BLK_DEV_SD", "y")
        self.assert_symbol("SCSI_LOWLEVEL", "n")
        for bdf, driver, module, sym in (
            ("0000:01:00.0", "test_hba", "test_hba", "TEST_HBA"),
            ("0000:02:00.0", "test_raid", "test_raid", "TEST_RAID"),
        ):
            with self.subTest(driver=driver):
                self.config.write_text(self.baseline)
                adapter = bound(f"sys/bus/pci/devices/{bdf}", f"pci/drivers/{driver}", module)
                (adapter / "class").write_text("0x010400\n")
                self.assert_success(self.run_script("--strict", "--native-arch", env=env))
                self.assert_symbol(sym, "m")
                self.assert_symbol("SCSI_LOWLEVEL", "y")
                (adapter / "driver").unlink()

    def test_native_arch_driver_modes_select_conflicts_and_rollback(self):
        self.add_symbols("MODULES")
        self.add_kconfig("""
            config TEST_DRIVER
            \ttristate "Driver"
            \tselect TEST_INTERMEDIATE
            config TEST_INTERMEDIATE
            \ttristate "Intermediate"
            \tselect TEST_REQUIRED
            config TEST_REQUIRED
            \ttristate "Required"
        """)
        with (self.tree / "Makefile").open("a") as stream:
            stream.write("obj-$(CONFIG_TEST_DRIVER) += test-driver.o\n")
        self.set_baseline_symbols(MODULES="y", BLK_DEV_INITRD="n", TEST_DRIVER="n", TEST_REQUIRED="n")
        env = self.make_host_root()
        host = Path(env["KC_HOST_ROOT"])
        device = host / "sys/bus/platform/devices/test/driver"
        device.mkdir(parents=True)
        (device / "module").symlink_to("/sys/module/test_driver")
        for override in (
            "--disable-symbols=TEST_REQUIRED",
            "--protected-config-symbols=TEST_REQUIRED",
            "--module-symbols=TEST_REQUIRED",
        ):
            self.config.write_text(self.baseline)
            self.assert_success(self.run_script("--strict", "--native-arch", override, env=env))
            self.assert_symbol("TEST_DRIVER", "n")
        self.config.write_text(self.baseline)
        self.assert_success(self.run_script("--strict", "--native-arch", env=env))
        self.assert_symbol("TEST_DRIVER", "y")
        self.set_baseline_symbols(TEST_DRIVER="m")
        self.assert_success(self.run_script("--strict", "--native-arch", env=env))
        self.assert_symbol("TEST_DRIVER", "m")
        before = self.config.read_bytes()
        backups = set(self.tree.glob(".config.bak.*"))
        result = self.run_script("--native-arch", env=env | {"FAIL_MAKE": "1"})
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.config.read_bytes(), before)
        self.assertEqual(set(self.tree.glob(".config.bak.*")), backups)

    def test_native_arch_reuses_detectors_without_pruning_absent_hardware(self):
        self.add_symbols("EFI", "EFI_STUB", "EFI_PARTITION", "EFIVAR_FS", "DMADEVICES", "NUMA", "TCG_TPM")
        self.set_baseline_symbols(EFI="y", DMADEVICES="y", NUMA="y", TCG_TPM="y")
        env = self.make_host_root()
        self.assert_success(self.run_script("--strict", "--native-arch", env=env))
        for sym in ("EFI", "DMADEVICES", "NUMA", "TCG_TPM"):
            self.assert_symbol(sym, "y")
        self.set_baseline_symbols(EFI="n", DMADEVICES="n", NUMA="n", TCG_TPM="n")
        env = self.make_host_root(efi=True, nodes=("node0", "node1"), dma=("dma0",))
        tpm = Path(env["KC_HOST_ROOT"]) / "sys/class/tpm/tpm0"
        tpm.mkdir(parents=True)
        (tpm / "tpm_version_major").write_text("2\n")
        self.assert_success(self.run_script("--strict", "--native-arch", env=env))
        for sym in ("EFI", "DMADEVICES", "NUMA", "TCG_TPM"):
            self.assert_symbol(sym, "y")
        self.config.write_text(self.baseline)
        result = self.run_script("--strict", "--native-arch", env=env | {"DROP_SYMBOLS": "NUMA"})
        self.assert_success(result)
        self.assert_symbol("NUMA", "n")
        self.assertIn("CONFIG_NUMA unavailable with current dependencies", result.stdout)
        self.config.write_text(self.baseline)
        self.assert_success(
            self.run_script(
                "--strict",
                "--uefi-support=none",
                "--native-arch",
                "--tpm-support=none",
                env=env | {"DMA_ENGINE_SUPPORT": "none", "NUMA_SUPPORT": "none"},
            )
        )
        for sym in ("EFI", "DMADEVICES", "NUMA", "TCG_TPM"):
            self.assert_symbol(sym, "n")

    def test_native_cpu_features_require_cpu_and_driver_evidence(self):
        self.add_symbols(
            "X86",
            "X86_64",
            "X86_LOCAL_APIC",
            "HYPERVISOR_GUEST",
            "IOMMU_SUPPORT",
            "IRQ_REMAP",
            "X86_MCE",
            "X86_MCE_INTEL",
            "X86_FRED",
            "CPU_FREQ",
            "CPU_IDLE",
            "INTEL_IDLE",
            "X86_INTEL_PSTATE",
            "X86_AMD_PSTATE",
            "X86_ACPI_CPUFREQ",
        )
        self.add_kconfig("""
            config X86_X2APIC
            \tbool "x2APIC"
            \tdepends on X86_64 && X86_LOCAL_APIC && (IRQ_REMAP || HYPERVISOR_GUEST)
            config INTEL_HFI_THERMAL
            \tbool "Intel Hardware Feedback Interface"
            \tdepends on NET && CPU_SUP_INTEL && X86_THERMAL_VECTOR
        """)
        self.add_symbols("THERMAL", "NET", "CPU_SUP_INTEL", "X86_THERMAL_VECTOR")
        env = self.make_host_root(cpuinfo="processor : 0\nvendor_id : GenuineIntel\nflags : x2apic fred hfi mce mca\n")
        freq = self.root / "host/sys/devices/system/cpu/cpufreq/policy0"
        freq.mkdir(parents=True)
        (freq / "scaling_driver").write_text("intel_pstate\n")
        idle = self.root / "host/sys/devices/system/cpu/cpuidle"
        idle.mkdir()
        (idle / "current_driver").write_text("intel_idle\n")
        self.set_baseline_symbols(
            X86="y",
            X86_64="y",
            X86_LOCAL_APIC="y",
            IRQ_REMAP="y",
            IOMMU_SUPPORT="y",
            HYPERVISOR_GUEST="n",
            X86_X2APIC="n",
            X86_FRED="n",
            THERMAL="y",
            NET="y",
            CPU_SUP_INTEL="y",
            X86_THERMAL_VECTOR="y",
            INTEL_HFI_THERMAL="n",
            X86_MCE="n",
            X86_MCE_INTEL="n",
            CPU_FREQ="n",
            CPU_IDLE="n",
            INTEL_IDLE="n",
            X86_INTEL_PSTATE="n",
        )
        original = self.config.read_bytes()
        args = ("--strict", "--native-cpu=auto")
        self.assert_success(self.run_script(*args, env=env))
        for sym in (
            "X86_X2APIC",
            "X86_FRED",
            "INTEL_HFI_THERMAL",
            "X86_MCE",
            "X86_MCE_INTEL",
            "CPU_FREQ",
            "CPU_IDLE",
            "INTEL_IDLE",
            "X86_INTEL_PSTATE",
        ):
            self.assert_symbol(sym, "y")
        # Without EXPERT the AMD filter cannot turn CPU_SUP_INTEL off.
        self.config.write_bytes(original)
        self.assert_success(self.run_script(*args, "--cpu-vendor-filter=amd", env=env))
        self.assert_symbol("CPU_SUP_INTEL", "y")
        self.assert_symbol("INTEL_HFI_THERMAL", "n")
        self.config.write_bytes(original)
        self.assert_success(
            self.run_script(
                *args, "--disable-symbols=X86_X2APIC,X86_FRED,INTEL_HFI_THERMAL,CPU_FREQ,CPU_IDLE,X86_MCE", env=env
            )
        )
        for sym in (
            "X86_X2APIC",
            "X86_FRED",
            "INTEL_HFI_THERMAL",
            "CPU_FREQ",
            "CPU_IDLE",
            "X86_MCE",
            "X86_MCE_INTEL",
            "INTEL_IDLE",
            "X86_INTEL_PSTATE",
        ):
            self.assert_symbol(sym, "n")
        self.config.write_bytes(original)
        (self.root / "host/proc/cpuinfo").write_text("processor : 0\nflags : aes\n")
        (freq / "scaling_driver").unlink()
        (idle / "current_driver").unlink()
        self.assert_success(self.run_script(*args, "--optimization-profile=server", env=env))
        for sym in ("X86_X2APIC", "X86_FRED", "INTEL_HFI_THERMAL", "X86_MCE", "INTEL_IDLE", "X86_INTEL_PSTATE"):
            self.assert_symbol(sym, "n")

    def test_platform_drivers_detects_amd_3d_vcache(self):
        self.add_symbols("X86", "X86_64", "ACPI", "MODULES", "X86_PLATFORM_DEVICES", "HWMON")
        self.add_symbols("SENSORS_K10TEMP", kind="tristate")
        env = self.make_host_root(
            cpuinfo="processor : 0\nvendor_id : AuthenticAMD\ncpu family : 25\nmodel : 97\n",
            acpi=("AMDI0101:00",),
        )
        self.set_baseline_symbols(
            X86="y",
            X86_64="y",
            ACPI="y",
            MODULES="y",
            X86_PLATFORM_DEVICES="n",
            HWMON="y",
            SENSORS_K10TEMP="n",
        )
        args = ("--strict", "--platform-drivers=auto")
        self.assert_success(self.run_script(*args, env=env))
        self.assert_symbol("X86_PLATFORM_DEVICES", "n")
        self.assertNotIn("AMD_3D_VCACHE", self.config.read_text())
        self.add_symbols("AMD_3D_VCACHE", kind="tristate")
        self.set_baseline_symbols(AMD_3D_VCACHE="n")
        for option in (
            "--disable-symbols=AMD_3D_VCACHE",
            "--protected-config-symbols=AMD_3D_VCACHE",
            "--disable-symbols=X86_PLATFORM_DEVICES",
            "--protected-config-symbols=X86_PLATFORM_DEVICES",
            "--disable-symbols=ACPI",
        ):
            with self.subTest(option=option):
                self.config.write_text(self.baseline)
                self.assert_success(self.run_script(*args, option, env=env))
                self.assert_symbol("X86_PLATFORM_DEVICES", "n")
                self.assert_symbol("AMD_3D_VCACHE", "n")
        self.config.write_text(self.baseline)
        self.assert_success(self.run_script(*args, env=env))
        self.assert_symbol("X86_PLATFORM_DEVICES", "y")
        self.assert_symbol("AMD_3D_VCACHE", "m")

    def test_native_compile_mode_keeps_toolchain_validation(self):
        self.add_symbols("X86", "CC_HAS_MARCH_NATIVE")
        self.add_kconfig("""
            config X86_NATIVE_CPU
            \tbool "Build for the local CPU"
            \tdepends on CC_HAS_MARCH_NATIVE
        """)
        env = self.make_host_root()
        self.set_baseline_symbols(X86="y", CC_HAS_MARCH_NATIVE="n", X86_NATIVE_CPU="n")
        result = self.run_script("--strict", "--native-cpu=on", env=env | {"DROP_SYMBOLS": "X86_NATIVE_CPU"})
        self.assertNotEqual(result.returncode, 0)
        self.assert_untouched()
        self.set_baseline_symbols(CC_HAS_MARCH_NATIVE="y")
        result = self.run_script("--strict", "--native-cpu=on", env=env | {"CROSS_COMPILE": "x86_64-linux-gnu-"})
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("cannot infer the target CPU", result.stderr)
        self.assert_untouched()

    def test_uclamp_groups_follow_profile_dependencies_and_overrides(self):
        self.add_symbols("CPU_FREQ", "CPU_FREQ_GOV_SCHEDUTIL", "CGROUP_SCHED")
        self.add_kconfig("""
            config UCLAMP_TASK
            \tbool "Utilization clamping"
            \tdepends on CPU_FREQ_GOV_SCHEDUTIL
            config UCLAMP_TASK_GROUP
            \tbool "Utilization clamping per group of tasks"
            \tdepends on CGROUP_SCHED && UCLAMP_TASK
        """)
        cases: tuple[tuple[tuple[str, ...], dict[str, str], str], ...] = (
            (("--optimization-profile=desktop",), {}, "y"),
            (("--uclamp=on",), {}, "y"),
            (("--uclamp=keep",), {}, "n"),
            (("--optimization-profile=server",), {}, "n"),
            (("--optimization-profile=desktop", "--uclamp=off"), {}, "n"),
            (("--optimization-profile=desktop", "--disable-symbols=UCLAMP_TASK_GROUP"), {}, "n"),
            (("--optimization-profile=desktop", "--protected-config-symbols=UCLAMP_TASK_GROUP"), {}, "n"),
            (("--optimization-profile=desktop", "--disable-symbols=CGROUP_SCHED"), {}, "n"),
            (("--uclamp=on",), {"CGROUPS": "n"}, "n"),
            (("--uclamp=on",), {"CGROUP_SCHED": "n"}, "n"),
        )
        for args, overrides, expected in cases:
            with self.subTest(args=args, overrides=overrides):
                self.set_baseline_symbols(
                    **dict(CGROUPS="y", CGROUP_SCHED="y", CPU_FREQ="y", UCLAMP_TASK="n", UCLAMP_TASK_GROUP="n")
                    | overrides
                )
                self.assert_success(self.run_script("--strict", *args))
                self.assert_symbol("UCLAMP_TASK_GROUP", expected)

    def test_desktop_defaults_to_thp_madvise(self):
        self.add_symbols("TRANSPARENT_HUGEPAGE")
        self.add_choice("TRANSPARENT_HUGEPAGE_ALWAYS", "TRANSPARENT_HUGEPAGE_MADVISE", "TRANSPARENT_HUGEPAGE_NEVER")
        self.assert_success(self.run_script("--strict", "--optimization-profile=desktop"))
        self.assert_symbol("TRANSPARENT_HUGEPAGE_MADVISE", "y")
        self.assert_symbol("TRANSPARENT_HUGEPAGE_ALWAYS", "n")

    def test_profiles_default_shmem_thp_to_advise(self):
        prefix = "TRANSPARENT_HUGEPAGE_SHMEM_HUGE_"
        self.add_symbols("TRANSPARENT_HUGEPAGE")
        self.add_choice("TRANSPARENT_HUGEPAGE_ALWAYS", "TRANSPARENT_HUGEPAGE_MADVISE")
        self.add_choice(*(prefix + mode for mode in ("NEVER", "ALWAYS", "WITHIN_SIZE", "ADVISE")))
        cases = [
            (("--optimization-profile=server",), "ADVISE"),
            (("--optimization-profile=desktop",), "ADVISE"),
            (("--optimization-profile=server", "--thp=always"), "ADVISE"),
            (("--optimization-profile=server", "--thp-shmem=within_size"), "WITHIN_SIZE"),
            (("--optimization-profile=server", f"--protected-config-symbols={prefix}ADVISE"), "NEVER"),
            (("--optimization-profile=realtime",), "NEVER"),
        ]
        for args, expected in cases:
            with self.subTest(args=args):
                self.set_baseline_symbols(TRANSPARENT_HUGEPAGE="y", **{prefix + "NEVER": "y", prefix + "ADVISE": "n"})
                self.assert_success(self.run_script("--strict", *args))
                for mode in {"NEVER", "ADVISE", expected}:
                    self.assert_symbol(prefix + mode, "y" if mode == expected else "n")

    def test_profiles_use_teo_instead_of_menu(self):
        # With both governors built in, the kernel registers menu (rating 20) ahead of TEO (rating 19).
        self.add_symbols("CPU_IDLE", "CPU_IDLE_GOV_MENU", "CPU_IDLE_GOV_TEO")
        cases = [
            ((), "y", "n"),
            (("--enable-symbols=CPU_IDLE_GOV_MENU",), "y", "y"),
            (("--protected-config-symbols=CPU_IDLE_GOV_MENU",), "y", "y"),
            (("--disable-symbols=CPU_IDLE_GOV_TEO",), "n", "y"),
            (("--protected-config-symbols=CPU_IDLE_GOV_TEO",), "n", "y"),
        ]
        for profile in ("server", "desktop", "realtime"):
            for args, teo, menu in cases:
                with self.subTest(profile=profile, args=args):
                    self.set_baseline_symbols(CPU_IDLE="y", CPU_IDLE_GOV_MENU="y", CPU_IDLE_GOV_TEO="n")
                    self.assert_success(self.run_script("--strict", f"--optimization-profile={profile}", *args))
                    self.assert_symbol("CPU_IDLE_GOV_TEO", teo)
                    self.assert_symbol("CPU_IDLE_GOV_MENU", menu)

    def test_desktop_numa_balancing_requires_numa_and_migration(self):
        self.add_symbols("NUMA", "NUMA_BALANCING", "NUMA_BALANCING_DEFAULT_ENABLED", "MIGRATION", "NUMA_MIGRATION")
        self.set_baseline_symbols(NUMA="n", NUMA_BALANCING="n")
        self.assert_success(self.run_script("--strict", "--optimization-profile=desktop"))
        self.assert_symbol("NUMA", "n")
        self.assert_symbol("NUMA_BALANCING", "n")
        self.set_baseline_symbols(NUMA="y")
        self.assert_success(self.run_script("--strict", "--optimization-profile=desktop"))
        self.assert_symbol("NUMA_BALANCING", "y")
        self.assert_symbol("NUMA_MIGRATION", "y")

    def test_initramfs_check_rejects_missing_decoder_without_make(self):
        image = self.root / "image with spaces.img"
        image.write_bytes(lzma.compress(cpio(), check=lzma.CHECK_CRC32))
        self.set_baseline_symbols(RD_XZ="n")
        result = self.run_script("--check", "--strict", "--initramfs-image", image.name)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("CONFIG_RD_XZ must be built in", result.stdout)
        self.assert_untouched()
        self.assertFalse((self.root / "make.log").exists())

    def test_initramfs_auto_dry_run_and_commit_preserve_other_decoders(self):
        image = self.root / "initramfs"
        image.write_bytes(cpio(b"early microcode") + lzma.compress(cpio(), check=lzma.CHECK_CRC32))
        self.set_baseline_symbols(RD_XZ="n")
        args = ("--strict", "--initramfs-image", str(image), "--initrd-compression=auto")
        self.assert_success(self.run_script("--dry-run", *args))
        self.assert_untouched()
        self.assert_success(self.run_script(*args))
        self.assert_symbol("RD_XZ", "y")
        self.assert_symbol("RD_GZIP", "y")
        before = self.config.read_bytes()
        self.assert_success(self.run_script(*args))
        self.assertEqual(self.config.read_bytes(), before)

    def test_initrd_support_auto_reads_the_boot_parameters(self):
        env = self.make_host_root()
        data = Path(env["KC_HOST_ROOT"]) / "sys/kernel/boot_params/data"
        data.parent.mkdir(parents=True)
        # Offsets of the low and high halves of ramdisk_image and ramdisk_size.
        for fields, expected in (
            ({0x218: 0x2000000, 0x21C: 5000}, "y"),
            ({0x0C0: 1, 0x21C: 5000}, "y"),
            ({0x218: 0x2000000, 0x0C4: 1}, "y"),
            ({0x218: 0x2000000}, "n"),
            ({}, "n"),
        ):
            with self.subTest(fields=fields):
                content = bytearray(4096)
                for offset, value in fields.items():
                    content[offset : offset + 4] = value.to_bytes(4, "little")
                data.write_bytes(content)
                self.set_baseline_symbols(BLK_DEV_INITRD="y")
                self.assert_success(self.run_script("--initrd-support=auto", env=env))
                self.assert_symbol("BLK_DEV_INITRD", expected)

    def test_initrd_auto_reads_the_images_grub_loads(self):
        # GRUB passes the early microcode images to every kernel; without a
        # generator, auto takes the decoders from them.
        host = self.root / "grub-host"
        (host / "proc/sys/kernel").mkdir(parents=True)
        (host / "boot/grub").mkdir(parents=True)
        (host / "proc/cmdline").write_text("BOOT_IMAGE=/boot/kernel-6.6.74-gentoo root=/dev/md0 ro\n")
        (host / "proc/sys/kernel/osrelease").write_text("6.6.74-gentoo\n")
        (host / "boot/grub/grub.cfg").write_text(
            "menuentry 'Gentoo' {\n\tlinux\t/boot/kernel-6.6.74-gentoo root=/dev/md0 ro\n"
            "\tinitrd\t/boot/intel-uc.img /boot/amd-uc.img\n}\n"
        )
        (host / "boot/intel-uc.img").write_bytes(cpio(b"intel microcode"))
        (host / "boot/amd-uc.img").write_bytes(cpio(b"amd microcode"))
        env = {"KC_HOST_ROOT": str(host)}
        args = ("--strict", "--initrd-compression=auto")

        # Without auto the kernel stays as it was, and the run says what it ignores.
        self.set_baseline_symbols(BLK_DEV_INITRD="n", RD_GZIP="y", RD_XZ="y", RD_ZSTD="y")
        result = self.run_script("--dry-run", env=env)
        self.assert_success(result)
        self.assertIn("intel-uc.img", result.stderr)
        self.assertIn("CONFIG_BLK_DEV_INITRD is off: this kernel ignores them", result.stderr)

        # Initrd support was off: the decoders Kconfig would add stay off, since
        # uncompressed early images need none.
        self.set_baseline_symbols(BLK_DEV_INITRD="n", RD_GZIP="y", RD_XZ="y", RD_ZSTD="y")
        result = self.run_script(*args, env=env)
        self.assert_success(result)
        self.assertIn("loaded by GRUB with the running kernel", result.stdout)
        self.assert_symbol("BLK_DEV_INITRD", "y")
        self.assertNotIn("this kernel ignores them", result.stderr)
        for symbol in ("RD_GZIP", "RD_XZ", "RD_ZSTD"):
            self.assert_symbol(symbol, "n")
        # The fake scripts/config appends what it writes; olddefconfig sorts.
        before = sorted(self.config.read_text().splitlines())
        self.assert_success(self.run_script(*args, env=env))
        self.assertEqual(sorted(self.config.read_text().splitlines()), before)

        # A compressed image brings its decoder; an explicit request is kept.
        (host / "boot/amd-uc.img").write_bytes(gzip.compress(cpio(b"amd microcode")))
        self.set_baseline_symbols(BLK_DEV_INITRD="n", RD_GZIP="y", RD_XZ="y", RD_ZSTD="y")
        self.assert_success(self.run_script(*args, "--enable-symbols=RD_ZSTD", env=env))
        self.assert_symbol("RD_GZIP", "y")
        self.assert_symbol("RD_XZ", "n")
        self.assert_symbol("RD_ZSTD", "y")

        # A baseline that already had initrd support keeps its decoders.
        self.set_baseline_symbols(BLK_DEV_INITRD="y", RD_GZIP="y", RD_XZ="y", RD_ZSTD="n")
        self.assert_success(self.run_script(*args, env=env))
        self.assert_symbol("RD_GZIP", "y")
        self.assert_symbol("RD_XZ", "y")

        # Nothing to inspect: no generator, no image and no GRUB entry.
        (host / "boot/grub/grub.cfg").unlink()
        result = self.run_script(*args, env=env)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("initrd files that the bootloader loads", result.stderr)

    def test_final_initramfs_validation_catches_explicit_decoder_removal(self):
        image = self.root / "initramfs"
        image.write_bytes(lzma.compress(cpio(), check=lzma.CHECK_CRC32))
        result = self.run_script("--strict", "--initramfs-image", str(image), "--disable-symbols=RD_XZ")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Strict initramfs validation failed", result.stderr)
        self.assert_untouched()

    def test_unknown_image_strict_rejects_nonstrict_warns(self):
        image = self.root / "initramfs"
        image.write_bytes(b"unknown format")
        result = self.run_script("--strict", "--initramfs-image", str(image), "--sched-cache=on")
        self.assertNotEqual(result.returncode, 0)
        self.assert_untouched()
        result = self.run_script("--initramfs-image", str(image), "--sched-cache=on")
        self.assert_success(result)
        self.assertIn("compatibility is not established", result.stderr)

    def test_new_option_errors_do_not_change_config(self):
        for args in [
            ("--uclamp=bad",),
            ("--autogroup=bad",),
            ("--initramfs-generator=bad",),
            ("--initramfs-compression=bad",),
            ("--initrd-compression=auto",),
            ("--initrd-compression=none", "--initrd-support=off"),
        ]:
            # An empty host root: auto must not find the test machine's bootloader.
            result = self.run_script(*args, env={"KC_HOST_ROOT": str(self.root / "empty-host")})
            self.assertNotEqual(result.returncode, 0)
            self.assert_untouched()

    def test_validation_mode_strict_rolls_back_new_control_requests(self):
        result = self.run_script("--validation-mode=strict", "--sched-cache=on", env={"DROP_SYMBOLS": "SCHED_CACHE"})
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("CONFIG_SCHED_CACHE requested=y final=n", result.stderr)
        self.assert_untouched()

    def test_check_validates_legacy_controls_without_running_make(self):
        result = self.run_script("--check", "--timer-hz=500")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Invalid TIMER_HZ", result.stderr)
        self.assertFalse((self.root / "make.log").exists())
        self.assert_untouched()

    def test_new_explicit_controls_override_legacy_control_requests(self):
        self.add_symbols("LRU_GEN", "LRU_GEN_ENABLED", "LRU_GEN_STATS")
        self.set_baseline_symbols(LRU_GEN="y", LRU_GEN_ENABLED="y", LRU_GEN_STATS="n")
        self.assert_success(
            self.run_script(
                "--validation-mode=strict",
                "--sched-cache-mode=off",
                "--sched-cache=on",
                "--mglru-mode=on",
                "--lru-gen=off",
            )
        )
        self.assert_symbol("SCHED_CACHE", "y")
        self.assert_symbol("LRU_GEN", "n")

    def test_profile_modules_are_preserved_until_explicit_builtin_request(self):
        with (self.tree / "Kconfig").open("a") as stream:
            stream.write('\nconfig DRM_AMDGPU\n tristate "AMD GPU"\n')
        self.set_baseline_symbols(DRM_AMDGPU="m")
        self.assert_success(self.run_script("--strict", "--video-support=amd"))
        self.assert_symbol("DRM_AMDGPU", "m")
        self.assert_success(self.run_script("--strict", "--video-support=amd", "--enable-symbols=DRM_AMDGPU"))
        self.assert_symbol("DRM_AMDGPU", "y")

    def test_legacy_pruning_preserves_framebuffer_console(self):
        with (self.tree / "Kconfig").open("a") as stream:
            stream.write('\nconfig DRM_FBDEV_EMULATION\n bool "Legacy fbdev support"\n')
        self.set_baseline_symbols(DRM_FBDEV_EMULATION="y")
        self.assert_success(self.run_script("--strict", "--prune-legacy"))
        self.assert_symbol("DRM_FBDEV_EMULATION", "y")

    def test_modern_preemption_skips_unavailable_legacy_request(self):
        self.add_symbols("PREEMPT")
        self.assert_success(self.run_script("--strict", "--preempt-mode=rt", "--preemption=full"))
        self.assert_symbol("PREEMPT", "y")

    def test_modern_numa_override_skips_legacy_dependency_requests(self):
        self.add_symbols("NUMA_BALANCING", "NUMA_BALANCING_DEFAULT_ENABLED", "NUMA_MIGRATION")
        result = self.run_script(
            "--strict",
            "--numa-balancing-mode=on",
            "--numa-balancing=off",
            env={"DROP_SYMBOLS": "NUMA_MIGRATION NUMA_BALANCING_DEFAULT_ENABLED"},
        )
        self.assert_success(result)
        self.assert_symbol("NUMA_BALANCING", "n")

    def test_legacy_rt_and_numa_conflicts_are_checked_before_make(self):
        cases = [
            ("--preempt-mode=rt", "--thp=madvise"),
            ("--preempt-mode=rt", "--thp-shmem=advise"),
            ("--preempt-mode=rt", "--numa-balancing=on"),
            ("--preempt-mode=rt", "--numa-balancing-mode=on"),
            ("--numa-support=off", "--numa-balancing-mode=on"),
        ]
        for args in cases:
            with self.subTest(args=args):
                result = self.run_script("--check", *args)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("conflicts", result.stderr)
                self.assertFalse((self.root / "make.log").exists())
                self.assert_untouched()

    def test_profile_thp_dependents_are_superseded_by_off_or_rt(self):
        self.add_symbols(
            "PREEMPT",
            "PREEMPT_RT",
            "TRANSPARENT_HUGEPAGE",
            "TRANSPARENT_HUGEPAGE_MADVISE",
            "TRANSPARENT_HUGEPAGE_SHMEM_HUGE_ADVISE",
            "TRANSPARENT_HUGEPAGE_TMPFS_HUGE_ADVISE",
            "PERSISTENT_HUGE_ZERO_FOLIO",
        )
        for option in ("--thp=off", "--preemption=rt", "--preempt-mode=rt"):
            with self.subTest(option=option):
                self.config.write_text(self.baseline)
                result = self.run_script(
                    "--strict",
                    "--optimization-profile=server",
                    option,
                    env={
                        "DROP_SYMBOLS": "PERSISTENT_HUGE_ZERO_FOLIO TRANSPARENT_HUGEPAGE_MADVISE "
                        "TRANSPARENT_HUGEPAGE_SHMEM_HUGE_ADVISE TRANSPARENT_HUGEPAGE_TMPFS_HUGE_ADVISE"
                    },
                )
                self.assert_success(result)
                self.assert_symbol("TRANSPARENT_HUGEPAGE", "n")

    def test_tick_override_supersedes_profile_rcu_offload_requests(self):
        self.add_symbols(
            "NO_HZ_FULL",
            "NO_HZ_IDLE",
            "HZ_PERIODIC",
            "RCU_NOCB_CPU",
            "RCU_NOCB_CPU_DEFAULT_ALL",
            "RCU_NOCB_CPU_CB_BOOST",
        )
        self.set_baseline_symbols(HAVE_CONTEXT_TRACKING_USER="y", HAVE_VIRT_CPU_ACCOUNTING_GEN="y", RCU_EXPERT="n")
        dropped = {"DROP_SYMBOLS": "RCU_NOCB_CPU RCU_NOCB_CPU_DEFAULT_ALL RCU_NOCB_CPU_CB_BOOST"}
        for mode in ("idle", "periodic"):
            with self.subTest(mode=mode):
                self.config.write_text(self.baseline)
                self.assert_success(
                    self.run_script("--strict", "--optimization-profile=server", f"--tick-mode={mode}", env=dropped)
                )
        self.config.write_text(self.baseline)
        result = self.run_script(
            "--strict",
            "--optimization-profile=server",
            "--tick-mode=idle",
            "--enable-symbols=RCU_NOCB_CPU",
            env=dropped,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("CONFIG_RCU_NOCB_CPU requested=y final=n", result.stderr)
        self.assertEqual(self.config.read_text(), self.baseline)

    # --- host-root injection and detector regressions ---

    INTEL_CPUINFO = "processor\t: 0\nvendor_id\t: GenuineIntel\ncpu family\t: 6\nmodel\t\t: 58\n\n"
    AMD_CPUINFO = "processor\t: 0\nvendor_id\t: AuthenticAMD\ncpu family\t: 25\nmodel\t\t: 33\n\n"

    def test_host_root_redirects_auto_detectors(self):
        self.add_symbols("EFI", "EFI_STUB", "EFI_PARTITION", "DMADEVICES", "NUMA")
        self.set_baseline_symbols(EFI="n", DMADEVICES="y", NUMA="n")
        env = self.make_host_root(efi=True, nodes=("node0", "node1"))
        result = self.run_script("--uefi-support=auto", "--dma-engine-support=auto", "--numa-support=auto", env=env)
        self.assert_success(result)
        self.assert_symbol("EFI", "y")
        self.assert_symbol("DMADEVICES", "n")
        self.assert_symbol("NUMA", "y")
        # A second synthetic host without those devices prunes them again, whatever the real host has.
        shutil.rmtree(self.root / "host")
        env = self.make_host_root(dma=("dma0chan0",))
        self.assert_success(
            self.run_script("--uefi-support=auto", "--dma-engine-support=auto", "--numa-support=auto", env=env)
        )
        self.assert_symbol("EFI", "n")
        self.assert_symbol("DMADEVICES", "y")
        self.assert_symbol("NUMA", "n")

    def test_iommu_auto_follows_host_iommu_evidence(self):
        self.add_symbols("X86", "IOMMU_SUPPORT", "IOMMUFD", "IOMMU_DMA", "INTEL_IOMMU", "AMD_IOMMU")
        self.set_baseline_symbols(X86="y", IOMMU_SUPPORT="y", INTEL_IOMMU="y", AMD_IOMMU="n")
        # A Celeron without VT-d: no /sys/class/iommu entries and no ACPI DMAR table.
        env = self.make_host_root(cpuinfo=self.INTEL_CPUINFO)
        result = self.run_script("--strict", "--iommu-support=auto", env=env)
        self.assert_success(result)
        self.assertIn("Applying IOMMU support profile: off", result.stdout)
        self.assert_symbol("IOMMU_SUPPORT", "n")
        self.assert_symbol("INTEL_IOMMU", "n")
        # Firmware advertises VT-d even though the running kernel has no IOMMU driver.
        self.set_baseline_symbols(IOMMU_SUPPORT="n", INTEL_IOMMU="n")
        env = self.make_host_root(cpuinfo=self.INTEL_CPUINFO, acpi_tables=("DMAR",))
        self.assert_success(self.run_script("--strict", "--iommu-support=auto", env=env))
        self.assert_symbol("IOMMU_SUPPORT", "y")
        self.assert_symbol("INTEL_IOMMU", "y")
        self.assert_symbol("AMD_IOMMU", "n")
        # An active AMD IOMMU unit.
        shutil.rmtree(self.root / "host")
        self.set_baseline_symbols(IOMMU_SUPPORT="n", INTEL_IOMMU="n")
        env = self.make_host_root(cpuinfo=self.AMD_CPUINFO, iommu=("ivhd0",))
        self.assert_success(self.run_script("--strict", "--iommu-support=auto", env=env))
        self.assert_symbol("AMD_IOMMU", "y")
        # Without a known vendor neither driver is the wrong one: the host may be another machine.
        shutil.rmtree(self.root / "host")
        self.set_baseline_symbols(INTEL_IOMMU="y", AMD_IOMMU="y")
        env = self.make_host_root()
        self.assert_success(self.run_script("--strict", "--iommu-support=on", env=env))
        self.assert_symbol("INTEL_IOMMU", "y")
        self.assert_symbol("AMD_IOMMU", "y")
        self.assert_success(self.run_script("--strict", "--iommu-support=on", "--cpu-vendor-filter=amd", env=env))
        self.assert_symbol("INTEL_IOMMU", "n")
        self.assert_symbol("AMD_IOMMU", "y")
        self.assert_symbol("INTEL_IOMMU", "n")
        # Explicit on still wins without any evidence.
        shutil.rmtree(self.root / "host")
        self.set_baseline_symbols(IOMMU_SUPPORT="n", INTEL_IOMMU="n", AMD_IOMMU="n")
        env = self.make_host_root(cpuinfo=self.INTEL_CPUINFO)
        self.assert_success(self.run_script("--strict", "--iommu-support=on", env=env))
        self.assert_symbol("INTEL_IOMMU", "y")

    def test_generic_arch_kconfig_symbols_are_toggles(self):
        self.add_kconfig(
            """
            config ARCH_SUPPORTS_SCHED_MC
            \tbool

            config SCHED_MC
            \tbool "Multi-Core Cache (MC) scheduler support"
            \tdepends on ARCH_SUPPORTS_SCHED_MC
        """,
            path="arch/Kconfig",
        )
        self.add_kconfig(
            """
            config SCHED_MC_PRIO
            \tbool "CPU core priorities scheduler support"
            \tdepends on SCHED_MC
        """,
            path="arch/x86/Kconfig",
        )
        self.add_kconfig(
            """
            config ARM64_ONLY
            \tbool "Only visible on arm64"
        """,
            path="arch/arm64/Kconfig",
        )
        self.set_baseline_symbols(ARCH_SUPPORTS_SCHED_MC="y", SCHED_MC="n", SCHED_MC_PRIO="n")
        result = self.run_script("--strict", "--optimization-profile=server", env={"ARCH": "x86"})
        self.assert_success(result)
        self.assertNotIn("Skipping non-toggle symbol: CONFIG_SCHED_MC", result.stdout)
        self.assert_symbol("SCHED_MC", "y")
        self.assert_symbol("SCHED_MC_PRIO", "y")
        # Other architectures stay excluded from the metadata.
        result = self.run_script("--disable-symbols=ARM64_ONLY", env={"ARCH": "x86"})
        self.assert_success(result)
        self.assertIn("CONFIG_ARM64_ONLY is not a bool/tristate symbol", result.stderr)

    def test_protected_disabled_symbol_may_lose_its_prompt(self):
        self.set_baseline_symbols(KASAN="n")
        result = self.run_script(
            "--strict", "--sched-cache=on", "--protected-config-symbols=KASAN", env={"REMOVE_SYMBOLS": "KASAN"}
        )
        self.assert_success(result)
        self.assertNotIn("Protected symbol changed", result.stderr)
        self.assertNotIn("CONFIG_KASAN", self.config.read_text())

    def test_protected_absent_symbol_may_gain_disabled_entry(self):
        # CGROUP_PIDS is defined in Kconfig but absent from the baseline config.
        result = self.run_script(
            "--strict",
            "--sched-cache=on",
            "--protected-config-symbols=CGROUP_PIDS",
            env={"DROP_SYMBOLS": "CGROUP_PIDS"},
        )
        self.assert_success(result)
        self.assertNotIn("Protected symbol changed", result.stderr)

    def test_unmet_request_lists_failed_dependencies(self):
        self.add_symbols("HAS_IOMEM", "EDAC_SUPPORT", "RAS")
        self.add_kconfig("""
            config EDAC
            \ttristate "EDAC (Error Detection And Correction) reporting"
            \tdepends on HAS_IOMEM && EDAC_SUPPORT && RAS
        """)
        self.set_baseline_symbols(HAS_IOMEM="y", EDAC_SUPPORT="y", RAS="n")
        result = self.run_script("--strict", "--enable-symbols=EDAC", env={"DROP_SYMBOLS": "EDAC"})
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("CONFIG_EDAC requested=y final=n", result.stderr)
        self.assertIn("depends on HAS_IOMEM && EDAC_SUPPORT && RAS; unmet: RAS=n", result.stderr)
        self.assertNotIn("HAS_IOMEM=", result.stderr)
        self.assert_untouched()

    def test_unmet_dependency_hint_handles_alternatives_negation_and_comparisons(self):
        self.add_symbols("A", "B", "C", "FOO", "BAR")
        self.add_kconfig("""
            config ALT
            \tbool "alternatives"
            \tdepends on (A || B) && !C

            config CMP
            \tbool "comparison"
            \tdepends on FOO=y && BAR
        """)
        self.set_baseline_symbols(A="n", B="n", C="y", FOO="n", BAR="n")
        result = self.run_script("--enable-symbols=ALT,CMP", env={"DROP_SYMBOLS": "ALT CMP"})
        self.assert_success(result)
        self.assertIn("unmet: A=n, B=n, C=y", result.stderr)
        # The comparison FOO=y is not evaluated; only the bare symbol term is reported.
        self.assertIn("depends on FOO=y && BAR; unmet: BAR=n)", result.stderr)
        # A satisfied alternative removes the hint for that line.
        self.set_baseline_symbols(B="y", C="n")
        result = self.run_script("--enable-symbols=ALT", env={"DROP_SYMBOLS": "ALT"})
        self.assert_success(result)
        self.assertIn("CONFIG_ALT requested=y final=n", result.stderr)
        self.assertNotIn("unmet:", result.stderr)

    def test_apply_prints_changes_before_backup(self):
        result = self.run_script("--sched-cache=on")
        self.assert_success(result)
        self.assertIn("CONFIG_SCHED_CACHE: n -> y", result.stdout)
        self.assertLess(result.stdout.index("CONFIG_SCHED_CACHE: n -> y"), result.stdout.index("Backup:"))
        result = self.run_script("--sched-cache=on")
        self.assert_success(result)
        self.assertEqual(result.stdout.count("No changes."), 1)

    # --- platform drivers (PLATFORM_DRIVERS=auto) ---

    def test_platform_drivers_ipmi_power_meter_and_hpe_as_modules(self):
        self.add_symbols(
            "IPMI_HANDLER",
            "IPMI_DEVICE_INTERFACE",
            "IPMI_SI",
            "ACPI_IPMI",
            "SENSORS_ACPI_POWER",
            "HP_ILO",
            "HP_WATCHDOG",
            "HWMON",
            kind="tristate",
        )
        self.add_symbols("MODULES", "WATCHDOG", "PCI")
        self.set_baseline_symbols(MODULES="y", PCI="y", HWMON="y")
        env = self.make_host_root(
            sys_vendor="HPE", acpi=("IPI0001:00", "ACPI000D:00"), pci=[("0000:01:00.2", "0x103c", "0x3306", "0x088000")]
        )
        result = self.run_script("--dry-run", "--strict", "--platform-drivers=auto", env=env)
        self.assert_success(result)
        self.assertIn("IPI0001:00 -> CONFIG_IPMI_SI=m", result.stdout)
        self.assertIn("ACPI000D:00 -> CONFIG_SENSORS_ACPI_POWER=m", result.stdout)
        self.assertIn("sys_vendor=HPE (PCI 0000:01:00.2 103c:3306) -> CONFIG_HP_WATCHDOG=m", result.stdout)
        self.assertIn("CONFIG_ACPI_IPMI: n -> m", result.stdout)
        self.assertIn("CONFIG_WATCHDOG: n -> y", result.stdout)
        self.assertIn("Validation passed", result.stdout)
        self.assert_untouched()
        result = self.run_script("--dry-run", "--strict", "--native-arch", "--disable-symbols=IPMI_SI", env=env)
        self.assert_success(result)
        self.assertIn("CONFIG_ACPI_IPMI: n -> m", result.stdout)
        self.assertIn("CONFIG_HP_WATCHDOG: n -> m", result.stdout)
        self.assertNotIn("CONFIG_IPMI_SI: n -> m", result.stdout)
        self.assert_untouched()
        result = self.run_script("--platform-drivers=auto", "--protected-config-symbols=IPMI_SI", env=env)
        self.assert_success(result)
        self.assertIn("Skipping protected symbol: CONFIG_IPMI_SI", result.stdout)
        # Parents are enabled first (built in unless the baseline already had them as modules).
        self.assert_symbol("IPMI_HANDLER", "y")
        self.assert_symbol("HP_ILO", "m")
        self.assertNotIn("CONFIG_IPMI_SI=", self.config.read_text())

    def test_platform_drivers_intel_edac_pch_and_missing_symbols(self):
        self.add_symbols(
            "RAS", "EDAC", "X86_MCE", "X86_MCE_INTEL", "X86", "X86_64", "I2C", "HWMON", "WATCHDOG", "MODULES"
        )
        self.add_symbols("I2C_I801", "SENSORS_CORETEMP", "ITCO_WDT", kind="tristate")
        self.set_baseline_symbols(X86="y", X86_64="y", MODULES="y")
        env = self.make_host_root(
            cpuinfo=self.INTEL_CPUINFO,
            memory=memory_table(),
            pci=[
                ("0000:00:00.0", "0x8086", "0x1918", "0x060000"),
                ("0000:00:1f.3", "0x8086", "0xa123", "0x0c0500"),
                ("0000:00:1f.0", "0x8086", "0xa145", "0x060100"),
            ],
        )
        result = self.run_script("--strict", "--platform-drivers=auto", env=env)
        self.assert_success(result)
        self.assertIn(
            "PCI 0000:00:00.0 8086:1918 (host bridge) -> CONFIG_EDAC_IE31200 not available in this tree", result.stdout
        )
        self.assert_symbol("RAS", "y")
        self.assert_symbol("EDAC", "y")
        self.assert_symbol("X86_MCE", "y")
        self.assert_symbol("I2C_I801", "m")
        self.assert_symbol("SENSORS_CORETEMP", "m")
        self.assert_symbol("ITCO_WDT", "m")
        # Two olddefconfig passes: the parent refresh and the final one.
        calls = (self.root / "make.log").read_text().splitlines()
        self.assertEqual(len(calls), 2)
        self.set_baseline_symbols(MODULES="n")
        self.assert_success(self.run_script("--strict", "--platform-drivers=auto", env=env))
        self.assert_symbol("I2C_I801", "y")
        self.assert_symbol("ITCO_WDT", "y")

    def test_platform_drivers_amd_dell_vendor_filter_default_and_invalid_value(self):
        self.add_symbols("RAS", "EDAC", "X86_MCE", "X86_MCE_AMD", "X86", "HWMON", "MODULES")
        self.add_symbols("EDAC_AMD64", "EDAC_DECODE_MCE", "SENSORS_K10TEMP", "DCDBAS", "DELL_SMBIOS", kind="tristate")
        self.set_baseline_symbols(X86="y", MODULES="y")
        env = self.make_host_root(
            cpuinfo=self.AMD_CPUINFO, sys_vendor="Dell Inc.", acpi=("IPI0001:00",), memory=memory_table()
        )
        result = self.run_script("--strict", "--platform-drivers=auto", env=env)
        self.assert_success(result)
        self.assertIn("SMBIOS types 16/17 report ECC and DIMM check bits -> CONFIG_EDAC_AMD64=m", result.stdout)
        self.assertIn("IPI0001:00 -> CONFIG_IPMI_SI not available in this tree", result.stdout)
        for sym in ("EDAC_AMD64", "EDAC_DECODE_MCE", "SENSORS_K10TEMP", "DCDBAS", "DELL_SMBIOS"):
            self.assert_symbol(sym, "m")
        # The CPU vendor follows an explicit --cpu-vendor-filter, so the phases never contradict.
        self.set_baseline_symbols(EDAC_AMD64="n", EDAC_DECODE_MCE="n", SENSORS_K10TEMP="n")
        result = self.run_script("--platform-drivers=auto", "--cpu-vendor-filter=intel", env=env)
        self.assert_success(result)
        self.assertNotIn("CONFIG_EDAC_AMD64=m", result.stdout)
        self.assert_symbol("EDAC_AMD64", "n")
        # Default none is inert; an invalid value is rejected before anything runs.
        self.set_baseline_symbols()
        result = self.run_script("--dry-run", env=env)
        self.assert_success(result)
        self.assertNotIn("platform drivers profile", result.stdout)
        backups = sorted(self.tree.glob(".config.bak.*"))
        result = self.run_script("--platform-drivers=maybe", env=env)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Invalid PLATFORM_DRIVERS", result.stderr)
        self.assertEqual(self.config.read_text(), self.baseline)
        self.assertEqual(sorted(self.tree.glob(".config.bak.*")), backups)

    def test_platform_drivers_without_evidence_is_inert(self):
        env = self.make_host_root(cpuinfo=self.INTEL_CPUINFO)
        result = self.run_script("--dry-run", "--strict", "--platform-drivers=auto", env=env)
        self.assert_success(result)
        self.assertIn("no platform driver evidence found on this host", result.stdout)
        self.assertIn("No changes.", result.stdout)

    def test_non_ecc_memory_prunes_dram_drivers_but_keeps_amd_mce(self):
        self.add_symbols("RAS", "EDAC", "X86_MCE", "X86_MCE_AMD", "X86", "MODULES", "RAS_CEC")
        self.add_symbols("EDAC_AMD64", "EDAC_DECODE_MCE", "AMD_ATL", kind="tristate")
        self.set_baseline_symbols(X86="y", MODULES="y", EDAC_AMD64="m", AMD_ATL="m", RAS_CEC="y")
        env = self.make_host_root(cpuinfo=self.AMD_CPUINFO, memory=memory_table(correction=3, total=64))
        for mode in ("--platform-drivers=auto", "--native-arch"):
            with self.subTest(mode=mode):
                result = self.run_script("--dry-run", "--strict", mode, env=env)
                self.assert_success(result)
                self.assertIn("DRAM ECC: off", result.stdout)
                for sym in ("EDAC_AMD64", "AMD_ATL", "RAS_CEC"):
                    self.assertRegex(result.stdout, rf"CONFIG_{sym}: [ym] -> n")
                self.assert_untouched()
        self.assert_success(self.run_script("--strict", "--platform-drivers=auto", env=env))
        for sym in ("EDAC_AMD64", "AMD_ATL", "RAS_CEC"):
            self.assert_symbol(sym, "n")
        self.assert_symbol("EDAC_DECODE_MCE", "m")
        for sym in ("RAS", "EDAC", "X86_MCE_AMD"):
            self.assert_symbol(sym, "y")

    def test_ecc_memory_requests_amd_translation_and_unknown_preserves_baseline(self):
        self.add_symbols("RAS", "EDAC", "X86_MCE", "X86_MCE_AMD", "X86", "MODULES", "MEMORY_FAILURE")
        self.add_symbols("EDAC_AMD64", "EDAC_DECODE_MCE", "AMD_ATL", kind="tristate")
        self.set_baseline_symbols(X86="y", MODULES="y")
        env = self.make_host_root(cpuinfo=self.AMD_CPUINFO)
        self.assert_success(self.run_script("--strict", "--platform-drivers=auto", env=env))
        self.assertNotIn("CONFIG_EDAC_AMD64=", self.config.read_text())
        self.set_baseline_symbols(EDAC_AMD64="m", AMD_ATL="m")
        result = self.run_script("--strict", "--platform-drivers=auto", env=env)
        self.assert_success(result)
        self.assertIn("DRAM ECC: unknown", result.stdout)
        self.assert_symbol("EDAC_AMD64", "m")
        self.assert_symbol("AMD_ATL", "m")
        env = self.make_host_root(memory=memory_table())
        self.set_baseline_symbols(EDAC_AMD64="n", AMD_ATL="n")
        self.assert_success(self.run_script("--strict", "--platform-drivers=auto", env=env))
        self.assert_symbol("EDAC_AMD64", "m")
        self.assert_symbol("AMD_ATL", "m")
        self.assert_symbol("MEMORY_FAILURE", "y")

    def test_memory_ecc_policy_respects_explicit_and_protected_symbols(self):
        self.add_symbols("RAS", "EDAC", "X86_MCE", "X86_MCE_AMD", "X86", "MODULES")
        self.add_symbols("EDAC_AMD64", "EDAC_DECODE_MCE", "AMD_ATL", kind="tristate")
        self.set_baseline_symbols(X86="y", MODULES="y", EDAC_AMD64="m")
        env = self.make_host_root(cpuinfo=self.AMD_CPUINFO, memory=memory_table(correction=3, total=64))
        for override in ("--module-symbols=EDAC_AMD64", "--protected-config-symbols=EDAC_AMD64"):
            with self.subTest(override=override):
                self.assert_success(self.run_script("--strict", "--platform-drivers=auto", override, env=env))
                self.assert_symbol("EDAC_AMD64", "m")
        env = self.make_host_root(memory=memory_table())
        self.assert_success(
            self.run_script("--strict", "--platform-drivers=auto", "--disable-symbols=EDAC_AMD64,AMD_ATL", env=env)
        )
        self.assert_symbol("EDAC_AMD64", "n")
        self.assert_symbol("AMD_ATL", "n")

    def test_native_cpu_alias_cannot_enable_edac_without_ecc_evidence(self):
        self.add_symbols("X86", "MODULES", "BLK_DEV_INITRD")
        self.add_symbols("EDAC_AMD64", kind="tristate")
        self.set_baseline_symbols(X86="y", MODULES="y", BLK_DEV_INITRD="y", EDAC_AMD64="n")
        source = self.tree / "drivers/edac"
        source.mkdir(parents=True)
        (source / "Makefile").write_text("obj-$(CONFIG_EDAC_AMD64) += amd64_edac.o\n")
        env = self.make_host_root()
        host = Path(env["KC_HOST_ROOT"])
        for name, value in {
            "proc/sys/kernel/osrelease": "fixture\n",
            "lib/modules/fixture/modules.alias": "alias cpu:test amd64_edac\n",
            "sys/bus/cpu/devices/cpu0/modalias": "cpu:test\n",
        }.items():
            path = host / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(value)
        self.assert_success(self.run_script("--strict", "--native-arch", env=env))
        self.assert_symbol("EDAC_AMD64", "n")
        env = self.make_host_root(memory=memory_table(correction=3, total=64))
        self.assert_success(self.run_script("--strict", "--native-arch", env=env))
        self.assert_symbol("EDAC_AMD64", "n")
        self.set_baseline_symbols(EDAC_AMD64="m")
        self.assert_success(self.run_script("--strict", "--native-arch", "--platform-drivers=none", env=env))
        self.assert_symbol("EDAC_AMD64", "m")
        env = self.make_host_root(memory=memory_table())
        self.set_baseline_symbols(EDAC_AMD64="n")
        self.assert_success(self.run_script("--strict", "--native-arch", env=env))
        self.assert_symbol("EDAC_AMD64", "m")

    def test_host_type_auto_detects_baremetal_hypervisors_and_unknown(self):
        self.add_symbols(
            "X86",
            "X86_64",
            "HYPERVISOR_GUEST",
            "PARAVIRT",
            "PARAVIRT_SPINLOCKS",
            "PARAVIRT_TIME_ACCOUNTING",
            "KVM_GUEST",
            "VIRTIO_MENU",
            "VIRTIO_PCI",
            "VMWARE_VMCI",
            "VMXNET3",
            "HYPERV",
            "HYPERV_VMBUS",
            "VIRT_DRIVERS",
            "VBOXGUEST",
            "VBOXSF_FS",
        )
        self.set_baseline_symbols(
            X86="y", X86_64="y", HYPERVISOR_GUEST="y", KVM_GUEST="y", VMWARE_VMCI="n", HYPERV="n", VBOXGUEST="n"
        )
        env = self.make_host_root(cpuinfo="processor : 0\nvendor_id : AuthenticAMD\nflags : sse2\n", sys_vendor="ASUS")
        self.assert_success(self.run_script("--strict", "--host-type=auto", env=env))
        self.assert_symbol("HYPERVISOR_GUEST", "n")
        self.assert_symbol("KVM_GUEST", "n")
        shutil.rmtree(self.root / "host")
        self.set_baseline_symbols(HYPERVISOR_GUEST="n", KVM_GUEST="n", VMWARE_VMCI="y")
        env = self.make_host_root(cpuinfo="processor : 0\nflags : sse2 hypervisor\n", sys_vendor="QEMU")
        self.assert_success(self.run_script("--strict", "--host-type=auto", env=env))
        self.assert_symbol("KVM_GUEST", "y")
        self.assert_symbol("VMWARE_VMCI", "n")
        shutil.rmtree(self.root / "host")
        self.set_baseline_symbols(HYPERVISOR_GUEST="n", KVM_GUEST="y", VMWARE_VMCI="n")
        env = self.make_host_root(
            cpuinfo="processor : 0\nflags : hypervisor\n", pci=[("0000:00:07.7", "0x15ad", "0x0740", "0x088000")]
        )
        self.assert_success(self.run_script("--strict", "--host-type=auto", env=env))
        self.assert_symbol("VMWARE_VMCI", "y")
        self.assert_symbol("KVM_GUEST", "n")
        shutil.rmtree(self.root / "host")
        self.set_baseline_symbols(HYPERVISOR_GUEST="n", HYPERV="n", KVM_GUEST="y")
        env = self.make_host_root(cpuinfo="processor : 0\nflags : hypervisor\n")
        (Path(env["KC_HOST_ROOT"]) / "sys/bus/vmbus/devices/vmbus0").mkdir(parents=True)
        self.assert_success(self.run_script("--strict", "--host-type=auto", env=env))
        self.assert_symbol("HYPERV", "y")
        self.assert_symbol("KVM_GUEST", "n")
        shutil.rmtree(self.root / "host")
        self.set_baseline_symbols(HYPERVISOR_GUEST="n", VBOXGUEST="n", KVM_GUEST="y")
        env = self.make_host_root(cpuinfo="processor : 0\nflags : hypervisor\n", sys_vendor="innotek GmbH")
        self.assert_success(self.run_script("--strict", "--host-type=auto", env=env))
        self.assert_symbol("VBOXGUEST", "y")
        self.assert_symbol("KVM_GUEST", "n")
        # VirtualBox gives Linux guests the VMware graphics adapter, and QEMU emulates it too.
        vmware_svga = [("0000:00:02.0", "0x15ad", "0x0405", "0x030000")]
        for vendor, guest, other in (("innotek GmbH", "VBOXGUEST", "KVM_GUEST"), ("QEMU", "KVM_GUEST", "VBOXGUEST")):
            with self.subTest(vendor=vendor):
                shutil.rmtree(self.root / "host")
                self.set_baseline_symbols(
                    HYPERVISOR_GUEST="n", VMWARE_VMCI="n", VMXNET3="n", **{guest: "n", other: "y"}
                )
                env = self.make_host_root(
                    cpuinfo="processor : 0\nflags : hypervisor\n", sys_vendor=vendor, pci=vmware_svga
                )
                self.assert_success(self.run_script("--strict", "--host-type=auto", env=env))
                self.assert_symbol(guest, "y")
                for sym in (other, "VMWARE_VMCI", "VMXNET3"):
                    self.assert_symbol(sym, "n")
        for setup in ("empty", "xen"):
            with self.subTest(setup=setup):
                shutil.rmtree(self.root / "host")
                self.set_baseline_symbols(HYPERVISOR_GUEST="y", KVM_GUEST="y")
                env = self.make_host_root()
                if setup == "xen":
                    hyp = Path(env["KC_HOST_ROOT"]) / "sys/hypervisor"
                    hyp.mkdir(parents=True)
                    (hyp / "type").write_text("xen\n")
                result = self.run_script("--strict", "--host-type=auto", env=env)
                self.assert_success(result)
                self.assertIn("Could not detect host type", result.stdout)
                self.assert_symbol("KVM_GUEST", "y")

    def test_hyper_v_without_vmbus_is_told_from_microsoft_hardware(self):
        host = Path(self.make_host_root(sys_vendor="Microsoft Corporation")["KC_HOST_ROOT"])
        for product, flag, expected in (
            ("Virtual Machine", "hypervisor", "hyperv"),
            ("Surface Laptop", "sse2", "baremetal"),
        ):
            with self.subTest(product=product):
                (host / "sys/class/dmi/id/product_name").write_text(product + "\n")
                config = SimpleNamespace(
                    host=kernel_config.Host(host), cpuinfo=f"processor : 0\nflags : {flag}\n", pci=[]
                )
                self.assertEqual(kernel_config.KernelConfig.detect_type(config), expected)

    def test_cpu_count_of_every_form_of_the_sysfs_list(self):
        host = Path(self.make_host_root()["KC_HOST_ROOT"])
        present = host / "sys/devices/system/cpu/present"
        present.parent.mkdir(parents=True, exist_ok=True)
        config = SimpleNamespace(host=kernel_config.Host(host), flags=[])
        for text, count in (("0", "1"), ("0-7", "8"), ("0-3,8,10-11", "7")):
            with self.subTest(text=text):
                present.write_text(text + "\n")
                self.assertEqual(kernel_config.KernelConfig.detect_cpus(config), count)

    def test_host_type_auto_preserves_guest_drivers_when_cross_compiling(self):
        self.add_symbols("HYPERVISOR_GUEST", "KVM_GUEST", "VIRTIO_PCI", "VIRTIO_BLK")
        env = self.make_host_root(cpuinfo="processor : 0\nflags : sse2\n", sys_vendor="Example")
        for cross in ({"CROSS_COMPILE": "aarch64-linux-gnu-"}, {"ARCH": "arm64"}):
            with self.subTest(cross=cross):
                self.set_baseline_symbols(HYPERVISOR_GUEST="y", KVM_GUEST="y", VIRTIO_PCI="y", VIRTIO_BLK="y")
                result = self.run_script("--strict", "--host-type=auto", env=env | cross)
                self.assert_success(result)
                for symbol in ("HYPERVISOR_GUEST", "KVM_GUEST", "VIRTIO_PCI", "VIRTIO_BLK"):
                    self.assert_symbol(symbol, "y")
                self.assertIn("Host type detection skipped", result.stderr)
                result = self.run_script("--strict", "--host-type=baremetal", env=env | cross)
                self.assert_success(result)
                self.assert_symbol("VIRTIO_BLK", "n")

    def test_video_support_auto_supports_bmc_ast_and_mgag200(self):
        self.add_symbols("DRM", "DRM_AMDGPU", "DRM_I915", "DRM_NOUVEAU", "DRM_AST", "DRM_MGAG200", kind="tristate")
        for vendor, expected, pruned in (
            ("0x1a03", "DRM_AST", "DRM_MGAG200"),
            ("0x102b", "DRM_MGAG200", "DRM_AST"),
        ):
            with self.subTest(vendor=vendor):
                shutil.rmtree(self.root / "host", ignore_errors=True)
                self.set_baseline_symbols(
                    DRM="y", DRM_AMDGPU="m", DRM_I915="m", DRM_NOUVEAU="m", DRM_AST="n", DRM_MGAG200="n"
                )
                env = self.make_host_root(pci=[("0000:05:00.0", vendor, "0x2000", "0x030000")])
                self.assert_success(self.run_script("--strict", "--video-support=auto", env=env))
                self.assert_symbol(expected, "y")
                self.assert_symbol(pruned, "n")
                for desktop in ("DRM_AMDGPU", "DRM_I915", "DRM_NOUVEAU"):
                    self.assert_symbol(desktop, "n")
        shutil.rmtree(self.root / "host", ignore_errors=True)
        self.set_baseline_symbols(DRM="y", DRM_AMDGPU="m", DRM_AST="m")
        env = self.make_host_root(
            pci=[("0000:03:00.0", "0x1002", "0x7551", "0x030000"), ("0000:05:00.0", "0x1a03", "0x2000", "0x030000")]
        )
        result = self.run_script("--strict", "--video-support=auto", env=env)
        self.assert_success(result)
        self.assertIn("Multiple local video stacks detected", result.stdout)
        self.assert_symbol("DRM_AMDGPU", "m")
        self.assert_symbol("DRM_AST", "m")

    def test_ipmi_ssif_checks_all_transports_and_preserves_si(self):
        self.add_symbols("X86", "MODULES", "I2C")
        self.add_symbols("IPMI_HANDLER", "IPMI_SI", "IPMI_SSIF", kind="tristate")
        self.set_baseline_symbols(X86="y", MODULES="y", I2C="y", IPMI_HANDLER="m", IPMI_SI="m", IPMI_SSIF="m")
        kcs = bytes((38, 18, 0, 0, 1)) + bytes(15)
        ssif = bytes((38, 18, 1, 0, 4)) + bytes(15)
        env = self.make_host_root(memory=kcs, acpi=("IPI0001:00",))
        root = Path(env["KC_HOST_ROOT"]) / "sys"
        table = root / "firmware/dmi/tables/DMI"
        for bus in ("i2c", "platform"):
            (root / f"bus/{bus}/devices").mkdir(parents=True)
        args = ("--strict", "--ipmi-ssif=auto")
        self.assert_success(self.run_script(*args, env=env))
        self.assert_symbol("IPMI_SSIF", "m")
        device = root / "class/ipmi/ipmi0/device"
        device.mkdir(parents=True)
        (device / "driver").symlink_to("/sys/bus/platform/drivers/ipmi_si")
        for data in (kcs[:-1], kcs + ssif):
            table.write_bytes(data)
            self.assert_success(self.run_script(*args, env=env))
            self.assert_symbol("IPMI_SSIF", "m")
        table.write_bytes(kcs)
        self.assert_success(self.run_script(*args, "--protected-config-symbols=IPMI_SSIF", env=env))
        self.assert_symbol("IPMI_SSIF", "m")
        self.assert_success(self.run_script(*args, env=env))
        self.assert_symbol("IPMI_SSIF", "n")
        self.assert_symbol("IPMI_SI", "m")
        self.assert_symbol("IPMI_HANDLER", "m")
        client = root / "bus/i2c/devices/0-0020"
        client.mkdir()
        (client / "driver").symlink_to("/sys/bus/i2c/drivers/ipmi_ssif")
        self.assert_success(self.run_script(*args, env=env))
        self.assert_symbol("IPMI_SSIF", "m")
        self.assert_success(self.run_script("--strict", "--ipmi-ssif=off", env=env))
        self.assert_symbol("IPMI_SSIF", "n")
        self.assert_success(self.run_script("--strict", "--ipmi-ssif=on", env=env))
        self.assert_symbol("IPMI_SSIF", "m")

    def test_platform_drivers_amd_fch_intel_icx_edac_and_ipmi_ssif(self):
        self.add_symbols(
            "X86",
            "X86_64",
            "MODULES",
            "RAS",
            "EDAC",
            "X86_MCE",
            "X86_MCE_INTEL",
            "X86_MCE_AMD",
            "I2C",
            "WATCHDOG",
            "HWMON",
        )
        self.add_symbols(
            "I2C_PIIX4",
            "SP5100_TCO",
            "SENSORS_K10TEMP",
            "EDAC_I10NM",
            "IPMI_HANDLER",
            "IPMI_DEVICE_INTERFACE",
            "IPMI_SSIF",
            "IPMI_SI",
            "ACPI_IPMI",
            kind="tristate",
        )
        self.set_baseline_symbols(X86="y", X86_64="y", MODULES="y")
        env = self.make_host_root(cpuinfo=self.AMD_CPUINFO, pci=[("0000:00:14.0", "0x1022", "0x790b", "0x0c0500")])
        self.assert_success(self.run_script("--strict", "--platform-drivers=auto", env=env))
        self.assert_symbol("I2C_PIIX4", "m")
        self.assert_symbol("SP5100_TCO", "m")
        for model in (106, 108, 134):
            with self.subTest(model=model):
                shutil.rmtree(self.root / "host", ignore_errors=True)
                self.set_baseline_symbols(X86="y", X86_64="y", MODULES="y", EDAC_I10NM="n")
                cpu = f"processor : 0\nvendor_id : GenuineIntel\ncpu family : 6\nmodel : {model}\n\n"
                env = self.make_host_root(cpuinfo=cpu, memory=memory_table())
                self.assert_success(self.run_script("--strict", "--platform-drivers=auto", env=env))
                self.assert_symbol("EDAC_I10NM", "m")
        shutil.rmtree(self.root / "host", ignore_errors=True)
        env = self.make_host_root()
        entry = Path(env["KC_HOST_ROOT"]) / "sys/firmware/dmi/entries/38-0"
        entry.mkdir(parents=True)
        (entry / "raw").write_bytes(bytes((38, 16, 1, 0, 4)) + b"\0" * 11)
        # ipmi_si and ipmi_ssif both bind IPI0001, so the ACPI device does not name the transport.
        for acpi in ((), ("IPI0001:00",)):
            with self.subTest(acpi=acpi):
                self.make_host_root(acpi=acpi)
                self.set_baseline_symbols(X86="y", X86_64="y", MODULES="y", I2C="n", IPMI_SSIF="n", IPMI_SI="n")
                self.assert_success(self.run_script("--strict", "--platform-drivers=auto", env=env))
                self.assert_symbol("I2C", "y")
                self.assert_symbol("IPMI_SSIF", "m")
                self.assert_symbol("IPMI_SI", "n")

    def test_platform_drivers_intel_pkg_temp_thermal_flag_and_dependencies(self):
        self.add_symbols("X86", "X86_64", "MODULES", "HWMON", "THERMAL", "NET", "X86_THERMAL_VECTOR")
        self.add_symbols("SENSORS_CORETEMP", "SENSORS_K10TEMP", "X86_PKG_TEMP_THERMAL", kind="tristate")
        intel_pts = "processor\t: 0\nvendor_id\t: GenuineIntel\ncpu family\t: 6\nmodel\t\t: 143\nflags\t\t: dts pts\n"
        self.set_baseline_symbols(
            X86="y", X86_64="y", MODULES="y", NET="y", X86_THERMAL_VECTOR="y", THERMAL="n", X86_PKG_TEMP_THERMAL="n"
        )
        env = self.make_host_root(cpuinfo=intel_pts)
        self.assert_success(self.run_script("--strict", "--platform-drivers=auto", env=env))
        self.assert_symbol("THERMAL", "y")
        self.assert_symbol("X86_PKG_TEMP_THERMAL", "m")
        # Without NET, X86_PKG_TEMP_THERMAL dependencies are unmet so it is skipped.
        self.set_baseline_symbols(
            X86="y", X86_64="y", MODULES="y", NET="n", X86_THERMAL_VECTOR="y", THERMAL="n", X86_PKG_TEMP_THERMAL="n"
        )
        self.assert_success(self.run_script("--strict", "--platform-drivers=auto", env=env))
        self.assert_symbol("X86_PKG_TEMP_THERMAL", "n")
        # AMD CPUs do not request Intel X86_PKG_TEMP_THERMAL.
        shutil.rmtree(self.root / "host")
        env = self.make_host_root(cpuinfo=self.AMD_CPUINFO)
        self.set_baseline_symbols(
            X86="y", X86_64="y", MODULES="y", NET="y", X86_THERMAL_VECTOR="y", THERMAL="n", X86_PKG_TEMP_THERMAL="n"
        )
        self.assert_success(self.run_script("--strict", "--platform-drivers=auto", env=env))
        self.assert_symbol("X86_PKG_TEMP_THERMAL", "n")

    def test_native_cpu_deduplicates_scaling_driver_crypto_accel_and_hardening(self):
        self.add_symbols(
            "X86",
            "X86_64",
            "MODULES",
            "KMSAN",
            "CPU_FREQ",
            "CPU_IDLE",
            "X86_AMD_PSTATE",
            "HALTPOLL_CPUIDLE",
            "CRYPTO",
            "CRYPTO_GHASH",
            "CRYPTO_SHA256",
            "CRYPTO_CRC32C",
            "CRYPTO_CRC32",
            "X86_UMIP",
            "X86_INTEL_MEMORY_PROTECTION_KEYS",
            "X86_USER_SHADOW_STACK",
        )
        drivers = (
            "CRYPTO_GHASH_CLMUL_NI_INTEL",
            "CRYPTO_SHA256_SSSE3",
            "CRYPTO_CRC32C_INTEL",
            "CRYPTO_CRC32_PCLMUL",
        )
        self.add_symbols(*drivers, kind="tristate")
        self.add_kconfig("""
            config X86_INTEL_MEMORY_PROTECTION_KEYS
            \tbool "Memory Protection Keys"
            config X86_USER_SHADOW_STACK
            \tbool "X86 userspace shadow stack"
        """)
        env = self.make_host_root(
            cpuinfo="processor : 0\nvendor_id : AuthenticAMD\nflags : umip pku user_shstk pclmulqdq ssse3 sse4_2\n"
        )
        host = Path(env["KC_HOST_ROOT"])
        for idx in range(4):
            policy = host / f"sys/devices/system/cpu/cpufreq/policy{idx}"
            policy.mkdir(parents=True)
            (policy / "scaling_driver").write_text("amd-pstate-epp\n")
        idle = host / "sys/devices/system/cpu/cpuidle"
        idle.mkdir(parents=True)
        (idle / "current_driver").write_text("haltpoll\n")
        base = dict(
            X86="y",
            X86_64="y",
            MODULES="y",
            KMSAN="n",
            CPU_FREQ="n",
            CPU_IDLE="n",
            X86_AMD_PSTATE="n",
            HALTPOLL_CPUIDLE="n",
            CRYPTO="y",
            CRYPTO_GHASH="y",
            CRYPTO_SHA256="y",
            CRYPTO_CRC32C="y",
            CRYPTO_CRC32="y",
            X86_UMIP="n",
            X86_INTEL_MEMORY_PROTECTION_KEYS="n",
            X86_USER_SHADOW_STACK="n",
            **dict.fromkeys(drivers, "n"),
        )
        self.set_baseline_symbols(**base)
        result = self.run_script("--strict", "--native-cpu=auto", env=env)
        self.assert_success(result)
        self.assertEqual(result.stdout.count("active CPU frequency driver: amd-pstate-epp"), 1)
        for sym in (
            "X86_AMD_PSTATE",
            "HALTPOLL_CPUIDLE",
            "X86_UMIP",
            "X86_INTEL_MEMORY_PROTECTION_KEYS",
            "X86_USER_SHADOW_STACK",
        ):
            self.assert_symbol(sym, "y")
        for sym in drivers:
            self.assert_symbol(sym, "m")
        # The driver only speeds up the crypto API algorithm, so it is not requested without it.
        self.set_baseline_symbols(**base | {"CRYPTO_CRC32": "n"})
        self.assert_success(self.run_script("--strict", "--native-cpu=auto", env=env))
        self.assert_symbol("CRYPTO_CRC32_PCLMUL", "n")
        self.set_baseline_symbols(**base)
        self.assert_success(self.run_script("--strict", "--prune-hardening", "--native-cpu=auto", env=env))
        self.assert_symbol("X86_INTEL_MEMORY_PROTECTION_KEYS", "n")
        self.assert_symbol("X86_USER_SHADOW_STACK", "n")
        self.assert_symbol("X86_UMIP", "n")

    def test_native_arch_kbuild_continuations_relative_objects_and_modsymbols(self):
        self.add_symbols("MODULES", "BLK_DEV_INITRD", "I2C", "HWMON", "NLS", "FAT_FS", "VFAT_FS")
        self.add_symbols("TEST_CONT", "SENSORS_SPD5118", "NLS_CODEPAGE_850", kind="tristate")
        source = self.tree / "drivers/ras"
        source.mkdir(parents=True)
        (source / "Makefile").write_text("obj-$(CONFIG_TEST_CONT) += \\\n\tamd/test-cont.o\n")
        self.set_baseline_symbols(
            MODULES="y",
            BLK_DEV_INITRD="y",
            I2C="n",
            HWMON="n",
            TEST_CONT="n",
            SENSORS_SPD5118="n",
            VFAT_FS="n",
            NLS_CODEPAGE_850="n",
        )
        env = self.make_host_root()
        host = Path(env["KC_HOST_ROOT"])
        dev = host / "sys/bus/platform/devices/cont/driver"
        dev.mkdir(parents=True)
        (dev / "module").symlink_to("/sys/module/test_cont")
        i2c = host / "sys/bus/i2c/devices/0-0050"
        i2c.mkdir(parents=True)
        (i2c / "name").write_text("spd5118\n")
        (host / "proc/self").mkdir(parents=True)
        (host / "proc/self/mountinfo").write_text("26 2 8:2 / /efi rw - vfat /dev/sda2 rw,codepage=850\n")
        self.assert_success(
            self.run_script("--strict", "--native-arch", "--native-cpu=none", "--platform-drivers=none", env=env)
        )
        self.assert_symbol("TEST_CONT", "m")
        self.assert_symbol("SENSORS_SPD5118", "m")
        self.assert_symbol("VFAT_FS", "y")
        self.assert_symbol("NLS_CODEPAGE_850", "m")
        self.set_baseline_symbols(MODULES="y", BLK_DEV_INITRD="y", SENSORS_SPD5118="n")
        self.assert_success(
            self.run_script(
                "--strict",
                "--native-arch",
                "--native-cpu=none",
                "--platform-drivers=none",
                "--disable-symbols=SENSORS_SPD5118",
                env=env,
            )
        )
        self.assert_symbol("SENSORS_SPD5118", "n")

    def test_native_arch_kbuild_subdirectory_delegated_modules(self):
        self.add_symbols("MODULES", "BLK_DEV_INITRD")
        self.add_symbols(
            "TEST_SUBDIR_MOD",
            "TEST_COMP_MOD",
            "TEST_DIRECT_MOD",
            "TEST_MULTI_PARENT",
            "TEST_CHILD_A",
            "TEST_CHILD_B",
            kind="tristate",
        )
        # Pure single-module subdir delegation: obj-$(CONFIG_TEST_SUBDIR_MOD) += sub/
        parent = self.tree / "drivers/misc"
        (parent / "sub").mkdir(parents=True)
        (parent / "comp").mkdir(parents=True)
        (parent / "multi").mkdir(parents=True)
        (parent / "colliding").mkdir(parents=True)
        (parent / "Makefile").write_text(
            "obj-$(CONFIG_TEST_SUBDIR_MOD) += sub/\n"
            "obj-$(CONFIG_TEST_COMP_MOD) += comp/\n"
            "obj-$(CONFIG_TEST_MULTI_PARENT) += multi/ colliding/\n"
            "obj-$(CONFIG_TEST_DIRECT_MOD) += shared-mod.o\n"
        )
        (parent / "sub/Makefile").write_text("obj-y += deleg-mod.o\n")
        # Composite single module in subdir with an optional kunit rule still maps to TEST_COMP_MOD.
        (parent / "comp/Makefile").write_text(
            "obj-y += comp-mod.o\ncomp-mod-y := a.o b.o\nobj-$(CONFIG_TEST_CHILD_A) += comp-test.o\n"
        )
        # Multi-driver subsystem directory must NOT collapse its children onto TEST_MULTI_PARENT.
        (parent / "multi/Makefile").write_text(
            "obj-$(CONFIG_TEST_CHILD_A) += child-a.o\nobj-$(CONFIG_TEST_CHILD_B) += child-b.o\n"
        )
        # Delegated object whose name collides with a direct mapping must not hijack it.
        (parent / "colliding/Makefile").write_text("obj-y += shared-mod.o\n")
        self.set_baseline_symbols(
            MODULES="y",
            BLK_DEV_INITRD="y",
            TEST_SUBDIR_MOD="n",
            TEST_COMP_MOD="n",
            TEST_DIRECT_MOD="n",
            TEST_MULTI_PARENT="n",
            TEST_CHILD_A="n",
            TEST_CHILD_B="n",
        )
        env = self.make_host_root()
        host = Path(env["KC_HOST_ROOT"])
        for dev, mod in (("d1", "deleg_mod"), ("d2", "comp_mod"), ("d3", "shared_mod")):
            drv = host / f"sys/bus/platform/devices/{dev}/driver"
            drv.mkdir(parents=True)
            (drv / "module").symlink_to(f"/sys/module/{mod}")
        self.assert_success(
            self.run_script("--strict", "--native-arch", "--native-cpu=none", "--platform-drivers=none", env=env)
        )
        self.assert_symbol("TEST_SUBDIR_MOD", "m")
        self.assert_symbol("TEST_COMP_MOD", "m")
        self.assert_symbol("TEST_DIRECT_MOD", "m")
        self.assert_symbol("TEST_MULTI_PARENT", "n")

    def test_native_arch_resolves_unbound_devices_from_kernel_sources(self):
        self.add_symbols("MODULES", "BLK_DEV_INITRD", "I2C", "HWMON", "ACPI", "ACPI_WMI", "X86_PLATFORM_DEVICES")
        self.add_symbols("I2C_DESIGNWARE_PLATFORM", "SENSORS_NCT6775", "DELL_WMI_DDV", "WMI_BMOF", kind="tristate")
        i2c_dir = self.tree / "drivers/i2c/busses"
        i2c_dir.mkdir(parents=True)
        (i2c_dir / "Makefile").write_text(
            "obj-$(CONFIG_I2C_DESIGNWARE_PLATFORM) += i2c-designware-platform.o\n"
            "i2c-designware-platform-y := i2c-designware-platdrv.o\n"
        )
        (i2c_dir / "i2c-designware-platdrv.c").write_text(
            'static const struct acpi_device_id match[] = { { "AMDI0010", 0 }, {} };\n'
            "MODULE_DEVICE_TABLE(acpi, match);\n"
        )
        hwmon_dir = self.tree / "drivers/hwmon"
        hwmon_dir.mkdir(parents=True)
        (hwmon_dir / "Makefile").write_text(
            "nct6775-objs := nct6775-platform.o\nobj-$(CONFIG_SENSORS_NCT6775) += nct6775.o\n"
        )
        (hwmon_dir / "nct6775-platform.c").write_text(
            'static const char *const boards[] = { "EXAMPLE X670 BOARD" }; /* DMI_BOARD_NAME */\n'
        )
        wmi_dir = self.tree / "drivers/platform/x86"
        wmi_dir.mkdir(parents=True)
        (wmi_dir / "Makefile").write_text(
            "obj-$(CONFIG_DELL_WMI_DDV) += dell-wmi-ddv.o\nobj-$(CONFIG_WMI_BMOF) += wmi-bmof.o\n"
        )
        (wmi_dir / "dell-wmi-ddv.c").write_text(
            'static const struct wmi_device_id id[] = { { "8A42EA14-4F2A-FD45-6422-0087F7A7E608" }, {} };\n'
        )
        (wmi_dir / "wmi-bmof.c").write_text(
            'static const struct wmi_device_id id[] = { { "05901221-D566-11D1-B2F0-00A0C9062910" }, {} };\n'
        )
        self.set_baseline_symbols(
            MODULES="y",
            BLK_DEV_INITRD="y",
            I2C="n",
            HWMON="n",
            ACPI="y",
            ACPI_WMI="n",
            X86_PLATFORM_DEVICES="n",
            I2C_DESIGNWARE_PLATFORM="n",
            SENSORS_NCT6775="n",
            DELL_WMI_DDV="n",
            WMI_BMOF="n",
        )
        env = self.make_host_root()
        host = Path(env["KC_HOST_ROOT"])
        for path, text in (
            ("sys/bus/acpi/devices/AMDI0010:00/status", "15\n"),
            ("sys/bus/acpi/devices/AMDI0010:00/modalias", "acpi:AMDI0010:\n"),
            ("sys/bus/wmi/devices/05901221/modalias", "wmi:05901221-D566-11D1-B2F0-00A0C9062910\n"),
            ("sys/bus/wmi/devices/8A42EA14/modalias", "wmi:8A42EA14-4F2A-FD45-6422-0087F7A7E608\n"),
            ("sys/class/dmi/id/board_name", "EXAMPLE X670 BOARD\n"),
        ):
            target = host / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text)
        self.assert_success(
            self.run_script("--strict", "--native-arch", "--native-cpu=none", "--platform-drivers=none", env=env)
        )
        self.assert_symbol("I2C", "y")
        self.assert_symbol("HWMON", "y")
        self.assert_symbol("X86_PLATFORM_DEVICES", "y")
        self.assert_symbol("I2C_DESIGNWARE_PLATFORM", "m")
        self.assert_symbol("SENSORS_NCT6775", "m")
        self.assert_symbol("DELL_WMI_DDV", "m")
        # Binary MOF is firmware metadata, not hardware.
        self.assert_symbol("WMI_BMOF", "n")

    def test_cpu_model_name_does_not_replace_numeric_model(self):
        self.add_symbols("X86", "MODULES", "RAS", "EDAC", "X86_MCE", "X86_MCE_AMD")
        self.add_symbols("EDAC_DECODE_MCE", "EDAC_AMD64", kind="tristate")
        self.set_baseline_symbols(X86="y", MODULES="y")
        env = self.make_host_root(
            cpuinfo="vendor_id : AuthenticAMD\ncpu family : 25\nmodel : 97\nmodel name : Example CPU\n",
            memory=memory_table(),
        )
        self.assert_success(self.run_script("--strict", "--platform-drivers=auto", env=env))
        self.assert_symbol("EDAC_DECODE_MCE", "m")
        self.assert_symbol("EDAC_AMD64", "m")


class SaveTests(unittest.TestCase):
    def test_a_config_of_another_owner_is_refused_without_leaving_a_backup(self):
        with tempfile.TemporaryDirectory(prefix="kernel-config-tests-") as directory:
            original, work = Path(directory, ".config"), Path(directory, "work")
            original.write_text("CONFIG_A=y\n")
            work.write_text("CONFIG_A=m\n")
            # chown(2) fails like this for a user that can write the file but does not own it.
            denied = PermissionError(1, "Operation not permitted")
            with (
                patch.object(kernel_config.os, "chown", side_effect=denied),
                contextlib.redirect_stdout(io.StringIO()),
                self.assertRaisesRegex(ValueError, "owner"),
            ):
                kernel_config.commit_config(original, work, original.read_bytes())
            self.assertEqual(original.read_text(), "CONFIG_A=y\n")
            self.assertEqual([path.name for path in Path(directory).glob("*.bak.*")], [])


class ModuleRestorationTests(unittest.TestCase):
    def setUp(self):
        self.probe = kernel_config.probe_module

    def probe_modules(self, lsmod, **requested):
        """The symbols that a run whose probes all fail turns off."""
        config = object.__new__(kernel_config.KernelConfig)
        config.tree, config.work = Path("/linux"), Path("/linux/config")
        config.values = {"DRIVER_A": "m", "DRIVER_B": "m"}
        config.module_map = {"DRIVER_A": {"driver_a"}, "DRIVER_B": {"driver_b"}}
        config.protected, config.overrides = set(), requested
        results = {"make": subprocess.CompletedProcess([], 0, kernel_config.platform.release()), "lsmod": lsmod}

        def command(args, check=False, **kwargs):
            result = results.get(args[0], subprocess.CompletedProcess(args, int(args[0] == "modprobe")))
            if check:
                result.check_returncode()
            return result

        with (
            patch("subprocess.run", side_effect=command),
            patch("shutil.which", return_value="/bin/true"),
            patch("os.geteuid", return_value=0),
            patch.object(config, "disable") as disable,
            contextlib.redirect_stdout(io.StringIO()) as output,
        ):
            config.probe_modules()
        return [call.args[0] for call in disable.call_args_list], output.getvalue()

    def test_failed_probe_keeps_an_explicitly_requested_module(self):
        lsmod = subprocess.CompletedProcess([], 0, "Module Size Used by\n")
        self.assertEqual(self.probe_modules(lsmod)[0], ["DRIVER_A", "DRIVER_B"])
        self.assertEqual(self.probe_modules(lsmod, DRIVER_A="m")[0], ["DRIVER_B"])

    def test_unreadable_module_list_skips_the_probes(self):
        # lsmod exits 1 when the running kernel has no /proc/modules.
        for lsmod in (subprocess.CompletedProcess([], 1, ""), subprocess.CompletedProcess([], 0, "")):
            with self.subTest(lsmod=lsmod):
                disabled, output = self.probe_modules(lsmod)
                self.assertEqual(disabled, [])
                self.assertIn("could not read the loaded modules; skipping", output)

    def test_failed_module_listing_does_not_unload_anything(self):
        with (
            patch(
                "subprocess.run",
                side_effect=[subprocess.CompletedProcess([], 1), subprocess.CalledProcessError(1, ["lsmod"])],
            ) as run,
            self.assertRaises(subprocess.CalledProcessError),
        ):
            self.probe("candidate", ["initial"])
        self.assertEqual([call.args[0] for call in run.call_args_list], [["modprobe", "candidate"], ["lsmod"]])

    def test_failed_load_restores_dependencies_or_stops(self):
        for restored in (True, False):
            with self.subTest(restored=restored):

                def command(args, restored=restored, **kwargs):
                    if args == ["lsmod"]:
                        extra = "" if restored and run.call_count > 2 else "dep 1 0\n"
                        return subprocess.CompletedProcess(args, 0, "Module Size Used by\ninitial 1 0\n" + extra)
                    return subprocess.CompletedProcess(args, int(args == ["modprobe", "candidate"]))

                with patch("subprocess.run", side_effect=command) as run:
                    if restored:
                        self.assertFalse(self.probe("candidate", ["initial"]))
                    else:
                        with self.assertRaisesRegex(ValueError, "could not restore"):
                            self.probe("candidate", ["initial"])
                self.assertIn(["modprobe", "-r", "dep"], [call.args[0] for call in run.call_args_list])


if __name__ == "__main__":
    unittest.main()
