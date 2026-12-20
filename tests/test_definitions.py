"""The option definitions agree with each other and with the help text."""

import os
import re
import unittest
from typing import get_type_hints
from unittest.mock import patch

from script import kernel_config


def flag(name):
    return "--" + name.lower().replace("_", "-")


def mentions(line, option):
    # --thp must not match --thp-shmem, nor --zswap match --zswap-compressor.
    return re.search(re.escape(option) + r"(?![\w-])", line) is not None


def validated(*argv):
    with patch.dict(os.environ):
        for name in kernel_config.DEFAULTS:
            os.environ.pop(name, None)
        options = kernel_config.parse_arguments(list(argv))[0]
    kernel_config.validate_options(options)
    return options


class DefinitionTests(unittest.TestCase):
    def test_help_lists_every_setting_as_a_flag(self):
        listed = {line.split()[0] for line in kernel_config.USAGE.splitlines() if line.startswith("  --")}
        for name in kernel_config.DEFAULTS:
            with self.subTest(setting=name):
                self.assertIn(flag(name), listed)

    def test_help_states_every_accepted_value(self):
        lines = [line for line in kernel_config.USAGE.splitlines() if " accept" in line]
        for name, choices in kernel_config.CHOICES.items():
            text = " ".join(line for line in lines if mentions(line, flag(name)))
            with self.subTest(setting=name):
                self.assertTrue(text, f"the help does not say what {flag(name)} accepts")
                self.assertEqual(set(choices.split()) - set(re.findall(r"[\w-]+", text)), set())

    def test_preset_names_settings_with_valid_values(self):
        types = get_type_hints(kernel_config.Options)
        for name, value in kernel_config.PRESET.items():
            with self.subTest(setting=name):
                self.assertIn(name, types)
                if name in kernel_config.CHOICES:
                    self.assertIn(value, kernel_config.CHOICES[name].split())
                else:
                    self.assertIs(types[name], bool)
                    self.assertIs(value, True)

    def test_every_pruning_group_has_a_setting(self):
        for group in kernel_config.PRUNE_PATTERNS:
            with self.subTest(group=group):
                self.assertIs(kernel_config.DEFAULTS.get("PRUNE_" + group), False)

    def test_application_tables_name_known_profiles(self):
        for table in (kernel_config.APP_DRIVERS, kernel_config.APP_OPTIONAL, kernel_config.APP_MODULES):
            self.assertEqual(set(table) - set(kernel_config.APPLICATIONS), set())

    def test_detected_values_are_not_accepted_as_input(self):
        for option in ("--host-type=unknown", "--cpu-vendor-filter=unknown", "--video-support=multiple"):
            with self.subTest(option=option), self.assertRaisesRegex(ValueError, "Invalid"):
                validated(option)

    def test_host_type_aliases_and_empty_value(self):
        for value, expected in (("KVM", "qemu"), ("native", "baremetal"), ("Qemu", "qemu"), ("", "none")):
            with self.subTest(value=value):
                self.assertEqual(validated(f"--host-type={value}").HOST_TYPE, expected)

    def test_validation_derives_applications_and_preemption(self):
        options = validated("--applications=nfs_server,qemu", "--preemption=full")
        self.assertEqual(options.applications, ["nfs-server", "qemu"])
        self.assertEqual(options.APPLICATIONS, "nfs_server,qemu")
        self.assertEqual(options.preempt, "full")


if __name__ == "__main__":
    unittest.main()
