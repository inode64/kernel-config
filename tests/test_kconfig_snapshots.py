"""Optional discovery regressions against local Kconfig reference snapshots."""

import ast
import functools
import os
import re
import unittest
from unittest.mock import patch

from script import SCRIPT, kernel_config


def release(snapshot):
    """(7, 4) for linux-7.4-rc7: download-kconfig.py moves on to newer releases of each series."""
    return tuple(int(number) for number in re.findall(r"\d+", snapshot.name)[:2])


# Oldest first. A release comes after its candidates, which may still be next to it.
SNAPSHOTS = sorted(
    (path for path in SCRIPT.parent.glob("linux-*") if (path / "Kconfig").is_file()),
    key=lambda path: (release(path), "-rc" not in path.name, path),
)


@functools.cache
def metadata(snapshot, arch):
    """What the script learns from the Kconfig files alone, with every pruning group on."""
    options = kernel_config.Options(**{"PRUNE_" + name: True for name in kernel_config.PRUNE_PATTERNS})
    with patch.dict(os.environ, {"ARCH": arch}):
        config = kernel_config.KernelConfig(snapshot, snapshot / ".config", options, set())
    config.load_metadata()
    return config


@unittest.skipUnless(SNAPSHOTS, "no local Kconfig snapshots")
class SnapshotTests(unittest.TestCase):
    def discover(self, snapshot, category, arch="x86"):
        return metadata(snapshot, arch).prune_groups[category.upper()]

    def test_an_imply_is_not_stored_as_a_select(self):
        for snapshot in SNAPSHOTS:
            with self.subTest(version=snapshot.name):
                config = metadata(snapshot, "x86")
                self.assertIn(("HARDLOCKUP_DETECTOR", None), config.implies["HARDLOCKUP_DETECTOR_PERF"])
                names = {name for name, _ in config.selectors["HARDLOCKUP_DETECTOR_PERF"]}
                self.assertNotIn("HARDLOCKUP_DETECTOR", names)
                self.assertIn(("HARDLOCKUP_DETECTOR", None), config.selectors["LOCKUP_DETECTOR"])

    def test_a_conditional_select_keeps_its_condition(self):
        for snapshot in SNAPSHOTS:
            with self.subTest(version=snapshot.name):
                selectors = metadata(snapshot, "x86").selectors
                self.assertIn(("PROVE_LOCKING", "!PREEMPT_RT"), selectors["DEBUG_MUTEXES"])
                self.assertIn(("PROVE_LOCKING", None), selectors["LOCKDEP"])

    def test_control_symbol_inventory_across_reference_versions(self):
        for snapshot in SNAPSHOTS:
            with self.subTest(version=snapshot.name):
                symbols = metadata(snapshot, "x86").defined
                self.assertTrue(
                    {
                        "TRANSPARENT_HUGEPAGE_NEVER",
                        "LRU_GEN_ENABLED",
                        "ZSWAP_COMPRESSOR_DEFAULT_ZSTD",
                        "ZRAM_BACKEND_LZO",
                        "ZRAM_DEF_COMP_LZORLE",
                        "NUMA_BALANCING_DEFAULT_ENABLED",
                        "TCP_CONG_BBR",
                        "DEFAULT_RENO",
                        "NET_SCH_DEFAULT",
                        "DEFAULT_FQ",
                        "DEFAULT_FQ_CODEL",
                        "DEFAULT_PFIFO_FAST",
                        "IO_URING",
                        "RV",
                    }
                    <= symbols
                )
                if release(snapshot) >= (7, 2):
                    self.assertTrue(
                        {
                            "KMALLOC_PARTITION_CACHES",
                            "KMALLOC_PARTITION_RANDOM",
                            "KMALLOC_PARTITION_TYPED",
                            "NUMA_MIGRATION",
                            "IO_URING_MOCK_FILE",
                        }
                        <= symbols
                    )
                elif release(snapshot) <= (7, 0):
                    self.assertIn("RANDOM_KMALLOC_CACHES", symbols)
                    self.assertNotIn("KMALLOC_PARTITION_CACHES", symbols)
                    self.assertNotIn("NUMA_MIGRATION", symbols)

    def test_selftests_across_reference_versions(self):
        for snapshot in SNAPSHOTS:
            with self.subTest(version=snapshot.name):
                self.assertIn("DAMON_KUNIT_TEST", self.discover(snapshot, "selftest"))

    def test_quoted_deprecated_prompts_and_false_positives(self):
        for snapshot in SNAPSHOTS:
            with self.subTest(version=snapshot.name):
                legacy = self.discover(snapshot, "legacy")
                self.assertIn("NETFILTER_XT_TARGET_NOTRACK", legacy)
                # The 6.12 snapshot still supports DCCP without a deprecation
                # annotation; only the newer reference prompts mark it legacy.
                if release(snapshot) == (6, 12):
                    self.assertNotIn("NETFILTER_XT_MATCH_DCCP", legacy)
                else:
                    self.assertIn("NETFILTER_XT_MATCH_DCCP", legacy)
                self.assertFalse(
                    {
                        "NETFILTER_XT_TARGET_NFQUEUE",
                        "NETFILTER_NETLINK_LOG",
                        "TCM_USER2",
                        "DRM_AMD_DC",
                        "DRM_AMD_DC_DCE",
                        "SYSFB_SIMPLEFB",
                        "CEPH_FS_INLINE_DATA",
                        "SND_SOC_SOF_BAYTRAIL",
                        "CRYPTO_USER_API_HASH",
                        "CRYPTO_USER_API_ENABLE_OBSOLETE",
                        "COMPAT_VDSO",
                    }
                    & legacy
                )

    def test_debug_trace_keeps_the_iptables_raw_tables(self):
        for snapshot in SNAPSHOTS:
            with self.subTest(version=snapshot.name):
                debug = self.discover(snapshot, "debug_trace")
                self.assertFalse(
                    {
                        "IP_NF_RAW",
                        "IP6_NF_RAW",
                        "EARLY_PRINTK",
                        "DEBUG_INFO_NONE",
                        "DEBUG_INFO_COMPRESSED_NONE",
                        "BRANCH_PROFILE_NONE",
                        "DEBUG_FS_ALLOW_ALL",
                        "DEBUG_FS_ALLOW_NONE",
                        "DEBUG_FS_DISALLOW_MOUNT",
                        "GENDWARFKSYMS",
                    }
                    & debug
                )
                # The TRACE target itself is still a packet-tracing debug aid.
                self.assertIn("NETFILTER_XT_TARGET_TRACE", debug)
                coverage = self.discover(snapshot, "coverage")
                self.assertNotIn("BRANCH_PROFILE_NONE", coverage)

    def test_discovery_ignores_other_architecture_prompts(self):
        for snapshot in SNAPSHOTS:
            with self.subTest(version=snapshot.name):
                self.assertNotIn("EARLY_PRINTK", self.discover(snapshot, "debug_trace", arch="x86"))
                self.assertNotIn("CPU_BIG_ENDIAN", self.discover(snapshot, "legacy", arch="powerpc"))
                hardening = self.discover(snapshot, "hardening", arch="x86")
                self.assertFalse({"INIT_STACK_NONE", "RANDSTRUCT_NONE"} & hardening)
                self.assertTrue({"INIT_STACK_ALL_ZERO", "RANDSTRUCT_FULL"} <= hardening)

    def test_readme_lists_the_symbols_removed_after_the_oldest_release(self):
        oldest, *_, newest = [metadata(snapshot, "x86").defined for snapshot in SNAPSHOTS]
        # A string made only of names is a list of symbols, not a message.
        used = {
            name
            for node in ast.walk(ast.parse(SCRIPT.read_text()))
            if isinstance(node, ast.Constant) and isinstance(node.value, str)
            if re.fullmatch(r"[A-Z0-9_]+(\s+[A-Z0-9_]+)*", node.value.strip())
            for name in node.value.split()
        }
        table = (SCRIPT.parent / "README.md").read_text().partition("| Symbol | Last version |")[2].partition("\n\n")[0]
        listed = {name for row in table.splitlines() for name in re.findall(r"`(\w+)`", row[2:].partition("|")[0])}
        self.assertEqual((used & oldest) - newest - listed, set())

    def test_new_72_controls_are_discovered(self):
        snapshots = [snapshot for snapshot in SNAPSHOTS if release(snapshot) >= (7, 2)]
        if not snapshots:
            self.skipTest("no reference snapshot of Linux 7.2 or newer is installed")
        for snapshot in snapshots:
            for category, expected in [
                ("debug_trace", "TRUSTED_KEYS_DEBUG"),
                ("selftest", "AF_RXRPC_KUNIT_TEST"),
                ("coverage", "GCOV_PROFILE_NETFILTER"),
                ("fault_injection", "BLK_ERROR_INJECTION"),
            ]:
                with self.subTest(version=snapshot.name, category=category):
                    self.assertIn(expected, self.discover(snapshot, category))


if __name__ == "__main__":
    unittest.main()
