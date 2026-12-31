"""The option definitions agree with each other, with the help text and with README.md."""

import os
import re
import runpy
import shlex
import subprocess
import tempfile
import unittest
from contextlib import chdir
from pathlib import Path
from typing import get_type_hints
from unittest.mock import patch

from script import SCRIPT, kernel_config

README = (SCRIPT.parent / "README.md").read_text()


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


def complete(line):
    """What bash offers for the last word of a line, as it runs the function of the completion script."""
    script = kernel_config.bash_completion() + '\n_kernel_config "" "$1"\nprintf "%s\\n" "${COMPREPLY[@]}"'
    run = subprocess.run(
        ["bash", "--norc", "-c", script, "bash", re.split("[ =]", line)[-1]],
        env=os.environ | {"COMP_LINE": line, "COMP_POINT": str(len(line))},
        capture_output=True,
        text=True,
        check=True,
    )
    return run.stdout.split()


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

    def test_bash_completes_options_and_values(self):
        for line, offered in {
            "--thp-": ["--thp-shmem", "--thp-tmpfs"],
            "--dry-run --bash": ["--bash-completion"],
            "--thp a": ["always"],
            "--thp=": kernel_config.CHOICES["THP"].split(),
            "--thp always ": [],
            "--tpm-support=o": ["on", "off"],
            "--nr-cpus ": ["none", "auto"],
            "--applications docker,firew": ["docker,firewalld"],
            "--applications=docker,wire": ["docker,wireguard"],
            "--enable-symbols=": [],
            "/usr/src/linux": [],
        }.items():
            with self.subTest(line=line):
                self.assertEqual(complete("./kernel-config.py " + line), offered)

    def test_bash_completes_every_setting(self):
        offered = complete("./kernel-config.py -")
        for name in kernel_config.DEFAULTS:
            with self.subTest(setting=name):
                self.assertIn(flag(name), offered)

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


class SourceTreeTests(unittest.TestCase):
    def test_default_tree_is_the_newest_release(self):
        for expected, *others in (
            ("linux-7.3.10", "linux-7.3.9"),
            ("linux-7.4-rc7", "linux-7.3.10", "linux-7.4-rc6"),
            ("linux-7.4", "linux-7.4-rc7", "linux-7.3.10"),
            ("linux-7.4-gentoo", "linux-7.4-rc7-gentoo"),
            ("linux-7.4.1", "linux-7.4", "linux-7.4-rc7"),
        ):
            with self.subTest(expected=expected), tempfile.TemporaryDirectory() as parent:
                for name in (expected, *others):
                    (Path(parent) / name).mkdir()
                    (Path(parent) / name / "Kconfig").touch()
                with chdir(parent):
                    self.assertEqual(kernel_config.default_tree().name, expected)

    def test_a_select_condition_holds_unless_it_is_provably_off(self):
        holds = kernel_config.condition_holds
        self.assertTrue(holds(None, {}))
        self.assertTrue(holds("YES", {"YES": "y"}))
        self.assertTrue(holds("MAYBE", {"MAYBE": "m"}))
        self.assertFalse(holds("NO", {}))
        self.assertFalse(holds("!YES", {"YES": "y"}))
        self.assertTrue(holds("!NO", {"NO": "n"}))
        # !m is m, so the select still applies at module level.
        self.assertTrue(holds("!MAYBE", {"MAYBE": "m"}))
        self.assertFalse(holds("NO && YES", {"NO": "n", "YES": "y"}))
        self.assertTrue(holds("NO || YES", {"NO": "n", "YES": "y"}))
        # A comparison is not decided here, so the select stays potentially active.
        self.assertTrue(holds("BAR = y", {"BAR": "n"}))

    def test_unmet_terms_ignore_a_dependency_whose_condition_may_be_false(self):
        for expr, unmet in (
            ("A && B", ["A=n", "B=n"]),
            ("A || YES", []),
            ("A && B if C", []),
            ("(A && B) if (C || D)", []),
        ):
            with self.subTest(expr=expr):
                self.assertEqual(kernel_config.unmet_terms(expr, {"YES": "y"}), unmet)

    def test_unmet_terms_apply_a_dependency_only_while_its_condition_holds(self):
        held = {"C": "y", "YES": "y"}
        self.assertEqual(kernel_config.unmet_terms("A && B if C", held), ["A=n", "B=n"])
        self.assertEqual(kernel_config.unmet_terms("YES if C", held), [])
        self.assertEqual(kernel_config.unmet_terms("A && B if C", {"C": "n"}), [])
        # !m is m, so the dependency is not off: the symbol can still be a module.
        self.assertEqual(kernel_config.unmet_terms("A && B if C", {"C": "m"}), [])
        self.assertEqual(kernel_config.unmet_terms("(A && B) if (C || D)", {"C": "y"}), ["A=n", "B=n"])
        self.assertEqual(kernel_config.unmet_terms("(A && B) if (C || D)", {}), [])
        # A comparison is not decided here.
        self.assertEqual(kernel_config.unmet_terms("A if BAR = y", {"A": "n", "BAR": "y"}), [])
        # The comparison stays unknown, but a sibling that is off still fails the dependency.
        self.assertEqual(kernel_config.unmet_terms("FOO=y && BAR", {"BAR": "n"}), ["BAR=n"])
        self.assertEqual(kernel_config.unmet_terms("FOO=y && BAR", {"BAR": "y"}), [])
        self.assertEqual(kernel_config.unmet_terms("(A || B) && !C", {"C": "y"}), ["A=n", "B=n", "C=y"])

    def test_a_module_meets_a_dependency_and_its_negation(self):
        for value, met, negated in (("y", [], ["SYM=y"]), ("m", [], []), ("n", ["SYM=n"], [])):
            with self.subTest(value=value):
                self.assertEqual(kernel_config.unmet_terms("SYM", {"SYM": value}), met)
                self.assertEqual(kernel_config.unmet_terms("!SYM", {"SYM": value}), negated)


def readme_commands():
    """(command, arguments) of every kernel-config.py or profile run in the README's bash blocks."""
    for _, block in re.findall(r"^( *)```bash\n(.*?)^\1```", README, re.MULTILINE | re.DOTALL):
        for command in block.replace("\\\n", " ").splitlines():
            words = shlex.split(command.partition(" > ")[0], comments=True)
            settings = []
            while words and re.fullmatch(r"[A-Z_]+=.*", words[0]):
                setting = words.pop(0)
                # ARCH belongs to the kernel's build system: it is read, but it is not a setting.
                if not setting.startswith("ARCH="):
                    settings.append(setting)
            if words and words[0] == "python3":
                words.pop(0)
            if not words:
                continue
            script = SCRIPT.parent / words[0]
            if script == SCRIPT:
                yield command, [*settings, *words[1:]]
            elif script.parent.name == "profiles":
                yield command, [*settings, *runpy.run_path(str(script))["OPTIONS"], *words[1:]]


class ReadmeTests(unittest.TestCase):
    def test_every_setting_is_documented(self):
        for name in kernel_config.DEFAULTS:
            with self.subTest(setting=name):
                self.assertTrue(mentions(README, name) or mentions(README, flag(name)))

    def test_documented_values_are_the_accepted_ones(self):
        documented = {
            name: values.split("|") for name, values in re.findall(r"`([A-Z_]+)=([\w-]+(?:\|[\w-]+)+)`", README)
        }
        for option, values in re.findall(r"^\| `(--[\w-]+)` \| (`[\w-]+`(?:, `[\w-]+`)+) \|", README, re.MULTILINE):
            documented[option[2:].replace("-", "_").upper()] = re.findall(r"[\w-]+", values)
        checked = documented.keys() & kernel_config.CHOICES.keys()
        self.assertGreater(len(checked), 20)
        for name in sorted(checked):
            with self.subTest(setting=name):
                self.assertCountEqual(documented[name], kernel_config.CHOICES[name].split())

    def test_application_profiles_are_listed(self):
        [listed] = re.findall(r"Supported profiles:\n(.*)", README)
        self.assertCountEqual(re.findall(r"`([\w-]+)`", listed), kernel_config.APPLICATIONS)

    def test_example_commands_are_accepted(self):
        commands = list(readme_commands())
        self.assertGreater(len(commands), 30)
        for command, argv in commands:
            with self.subTest(command=command):
                validated(*argv)


if __name__ == "__main__":
    unittest.main()
