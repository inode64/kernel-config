"""Hardware discovery from isolated sysfs captures, without probing the host."""

import tempfile
import unittest
from pathlib import Path

from script import kernel_config

Host = kernel_config.Host
discover = kernel_config.discover
memory_ecc = kernel_config.memory_ecc
serial_ports = kernel_config.serial_ports


def serial_host(root):
    """Complete native ACPI inventory with no UART and a USB ACM peripheral."""
    for directory in (
        "sys/class/tty/tty0",
        "sys/class/tty/ttyACM0",
        "sys/bus/pci/devices",
        "sys/bus/pnp/devices",
        "sys/firmware/acpi/tables",
    ):
        (root / directory).mkdir(parents=True, exist_ok=True)
    for path, value in {
        "proc/cmdline": "root=/dev/test console=tty0\n",
        "proc/consoles": "tty0 -WU (EC p) 4:1\n",
        "proc/cpuinfo": "vendor_id : AuthenticAMD\nflags : sse2\n",
        "sys/class/dmi/id/sys_vendor": "Example\n",
        "sys/class/dmi/id/product_name": "Laptop\n",
        "sys/firmware/acpi/tables/DSDT": "fixture",
        "sys/bus/acpi/devices/PNP0500:00/status": "0\n",
    }.items():
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(value)


def memory_table(correction=6, total=72, data=64, sizes=(0x4000, 0), handle=1, slots=None):
    """SMBIOS memory records, including empty sockets and a string area."""
    array = bytearray(0x17)
    array[:2] = bytes((16, len(array)))
    array[2:4] = handle.to_bytes(2, "little")
    array[5:7] = bytes((3, correction))
    array[13:15] = (len(sizes) if slots is None else slots).to_bytes(2, "little")
    records = bytes(array) + b"\0\0"
    for index, size in enumerate(sizes):
        dimm = bytearray(0x15)
        dimm[:2] = bytes((17, len(dimm)))
        dimm[2:4] = (handle + index + 1).to_bytes(2, "little")
        dimm[4:6] = handle.to_bytes(2, "little")
        dimm[8:10] = (total if size else 0xFFFF).to_bytes(2, "little")
        dimm[10:12] = (data if size else 0xFFFF).to_bytes(2, "little")
        dimm[12:14] = size.to_bytes(2, "little")
        records += bytes(dimm) + b"fixture DIMM\0\0"
    return records


class HardwareTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="hardware-capture-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.host = Host(self.root)
        # A kernel tree without sources: a test that needs them writes its own.
        self.srcdir = self.root / "linux"

    def write(self, path, value):
        target = self.root / path.lstrip("/")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(value)

    def link(self, path, target):
        destination = self.root / path.lstrip("/")
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.symlink_to(target)

    def facts(self):
        return {(kind, name) for kind, name, _ in discover(self.host, self.srcdir)}

    def test_serio_bus_requests_the_serial_input_parent(self):
        self.link("sys/bus/serio/devices/serio0/driver", "/sys/bus/serio/drivers/serio_raw")
        facts = self.facts()
        self.assertIn(("symbol", "SERIO"), facts)
        self.assertIn(("module", "serio_raw"), facts)
        self.assertNotIn(("symbol", "INPUT_SERIO"), facts)

    def serial_fixture(self):
        serial_host(self.root)
        self.write("kernel/drivers/tty/serial/8250/pnp.c", '"PNP0500" "PNP0501" "AMDI0020"')
        return self.root / "kernel"

    def test_serial_absent_preserves_usb_and_ignores_empty_8250_slots(self):
        source = self.serial_fixture()
        self.write("sys/class/tty/ttyS0/type", "0\n")
        self.write("proc/tty/driver/serial", "0: uart:unknown port:00000000 irq:0\n")
        self.assertEqual(serial_ports(self.host, source)[0], "off")
        self.write("sys/class/tty/ttyS0/type", "4\n")
        self.assertEqual(serial_ports(self.host, source)[0], "on")

    def test_serial_positive_evidence_survives_missing_driver(self):
        source = self.serial_fixture()
        for path, value in {
            "proc/cmdline": "console=ttyS0,115200\n",
            "proc/tty/driver/serial": "0: uart:16550A port:000003F8 irq:4\n",
            "sys/bus/pci/devices/0000:01:00.0/class": "0x070002\n",
            "sys/bus/pnp/devices/00:01/id": "PNP0501\n",
            "sys/bus/acpi/devices/AMDI0020:00/status": "15\n",
            "sys/firmware/acpi/tables/SPCR": "fixture",
            "sys/firmware/acpi/tables/DBG2": "fixture",
        }.items():
            with self.subTest(path=path):
                serial_host(self.root)
                self.write(path, value)
                self.assertEqual(serial_ports(self.host, source)[0], "on")
                target = self.root / path
                target.unlink()
                if path.startswith("sys/bus/"):
                    target.parent.rmdir()

    def test_serial_other_communication_controller_needs_a_serial_driver(self):
        source = self.serial_fixture()
        device = "sys/bus/pci/devices/0000:00:16.0"
        self.write(device + "/class", "0x078000\n")
        self.write(device + "/device", "0x8d3a\n")
        # Without pci_ids.h the macros a UART driver may use cannot be resolved.
        self.assertEqual(serial_ports(self.host, source), ("unknown", "target UART source identifiers unavailable"))
        self.write("kernel/include/linux/pci_ids.h", "#define PCI_DEVICE_ID_EXAMPLE_UART\t0x1234\n")
        # Intel MEI is class 0x0780, and no UART driver lists its id.
        self.assertEqual(serial_ports(self.host, source)[0], "off")
        for pci_class in ("0x070002", "0x070200", "0x070300"):
            with self.subTest(pci_class=pci_class):
                self.write(device + "/class", pci_class + "\n")
                self.assertEqual(serial_ports(self.host, source)[0], "on")
        self.write(device + "/class", "0x078000\n")
        self.write("kernel/include/linux/pci_ids.h", "#define PCI_DEVICE_ID_EXAMPLE_UART\t0x8D3A\n")
        uart = "kernel/drivers/tty/serial/8250/8250_example.c"
        for reference in ("0x8D3A", "PCI_DEVICE_ID_EXAMPLE_UART"):
            with self.subTest(reference=reference):
                self.write(uart, f"{{ PCI_VDEVICE(INTEL, {reference}) }},\n")
                self.assertEqual(serial_ports(self.host, source)[0], "on")
        self.write(uart, "{ PCI_VDEVICE(INTEL, PCI_DEVICE_ID_EXAMPLE_UART_2), 0x8d3ab },\n")
        self.assertEqual(serial_ports(self.host, source)[0], "off")

    def test_serial_console_debug_arguments_and_serdev_keep_support(self):
        source = self.serial_fixture()
        for cmdline in (
            "earlycon",
            "earlycon=uart8250,io,0x3f8",
            "earlyprintk=serial",
            "kgdboc=ttyS0",
            "console=hvc0",
            "console=ttyUSB0",
        ):
            self.write("proc/cmdline", cmdline)
            self.assertEqual(serial_ports(self.host, source)[0], "on", cmdline)
        for cmdline in ("console=tty0", "console=null", "console=ttynull"):
            self.write("proc/cmdline", cmdline)
            self.assertEqual(serial_ports(self.host, source)[0], "off", cmdline)
        serial_host(self.root)
        (self.root / "sys/bus/serial/devices/serial0-0").mkdir(parents=True)
        self.assertEqual(serial_ports(self.host, source)[0], "on")

    def test_serial_incomplete_inventory_and_guests_never_prune(self):
        source = self.serial_fixture()
        for path in (
            "proc/consoles",
            "proc/cmdline",
            "sys/class/dmi/id/product_name",
            "sys/bus/pnp/devices",
            "sys/bus/pci/devices",
            "sys/class/tty",
        ):
            with self.subTest(path=path):
                target = self.root / path
                backup = target.with_name(target.name + ".saved")
                target.rename(backup)
                self.assertEqual(serial_ports(self.host, source)[0], "unknown")
                backup.rename(target)
        self.write("proc/cpuinfo", "flags : hypervisor\n")
        self.assertEqual(serial_ports(self.host, source)[0], "unknown")
        serial_host(self.root)
        self.write("sys/class/dmi/id/product_name", "KVM\n")
        self.assertEqual(serial_ports(self.host, source)[0], "unknown")

    def test_serial_unknown_acpi_status_and_partial_sources_keep_support(self):
        source = self.serial_fixture()
        (self.root / "sys/bus/acpi/devices/PNP0500:00/status").unlink()
        self.assertEqual(serial_ports(self.host, source)[0], "on")
        serial_host(self.root)
        self.assertEqual(serial_ports(self.host, self.root / "missing")[0], "unknown")
        self.write("sys/bus/acpi/devices/EXAMPLE0:00/modalias", "acpi:EXAMPLE0:PNP0501:\n")
        self.write("sys/bus/acpi/devices/EXAMPLE0:00/status", "15\n")
        self.assertEqual(serial_ports(self.host, source)[0], "on")

    def set_memory(self, table):
        path = self.root / "sys/firmware/dmi/tables/DMI"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(table)

    def test_memory_ecc_requires_correction_type_and_dimm_check_bits(self):
        for correction in (5, 6):
            for total in (72, 80):
                with self.subTest(correction=correction, total=total):
                    self.set_memory(memory_table(correction=correction, total=total))
                    self.assertEqual(memory_ecc(self.host)[0], "on")
        self.set_memory(memory_table(correction=3, total=64))
        self.assertEqual(memory_ecc(self.host)[0], "off")

    def test_memory_missing_unknown_conflicting_and_empty_are_not_non_ecc(self):
        self.assertEqual(memory_ecc(self.host)[0], "unknown")
        for kwargs in (
            {"correction": 3},
            {"total": 64},
            {"total": 0xFFFF},
            {"data": 0},
            {"correction": 4},
            {"correction": 2},
            {"sizes": (0, 0)},
            {"sizes": (0xFFFF,)},
            {"correction": 3, "total": 64, "slots": 3},
        ):
            with self.subTest(kwargs=kwargs):
                self.set_memory(memory_table(**kwargs))
                self.assertEqual(memory_ecc(self.host)[0], "unknown")

    def test_memory_corrupt_and_partial_tables_do_not_prune(self):
        valid = memory_table(correction=3, total=64)
        for table in (valid[:-1], valid[:10], b"\x10\x02\0\0", valid + b"\x11", valid + valid, valid[0x19:]):
            with self.subTest(table=table[:8]):
                self.set_memory(table)
                self.assertEqual(memory_ecc(self.host)[0], "unknown")

    def test_memory_arrays_require_all_non_ecc_but_any_ecc_keeps_support(self):
        non_ecc = memory_table(correction=3, total=64)
        self.set_memory(non_ecc + memory_table(handle=10))
        self.assertEqual(memory_ecc(self.host)[0], "on")
        self.set_memory(non_ecc + memory_table(handle=10, correction=2))
        self.assertEqual(memory_ecc(self.host)[0], "unknown")
        self.set_memory(non_ecc + memory_table(handle=10, correction=3, total=64))
        self.assertEqual(memory_ecc(self.host)[0], "off")

    def test_active_edac_takes_precedence_over_firmware_and_missing_data(self):
        self.set_memory(memory_table(correction=3, total=64))
        path = "sys/devices/system/edac/mc/mc0/dimm0/dimm_edac_mode"
        self.write(path, "SECDED\n")
        state, evidence = memory_ecc(self.host)
        self.assertEqual(state, "on")
        self.assertIn("active EDAC", evidence)
        self.write(path, "Unknown\n")
        self.assertEqual(memory_ecc(self.host)[0], "unknown")
        self.write("sys/devices/system/edac/mc/mc0/csrow0/edac_mode", "S4ECD4ED\n")
        self.assertEqual(memory_ecc(self.host)[0], "on")

    def test_standard_controllers_disks_usb_and_allocated_msi(self):
        self.write("sys/bus/pci/devices/0000:01:00.0/class", "0x010802\n")
        self.write("sys/bus/pci/devices/0000:01:00.0/msi_irqs/32", "msix\n")
        self.write("sys/bus/pci/devices/0000:02:00.0/class", "0x0c0330\n")
        self.write("sys/bus/scsi/devices/0:0:0:0/type", "0\n")
        self.write("sys/bus/usb/devices/1-1:1.0/bInterfaceClass", "08\n")
        self.write("sys/bus/usb/devices/1-1:1.0/bInterfaceProtocol", "62\n")
        facts = self.facts()
        for name in ("PCI", "PCI_MSI", "BLK_DEV_NVME", "USB_XHCI_PCI", "SCSI", "BLK_DEV_SD", "USB_UAS"):
            self.assertIn(("symbol", name), facts)
        (self.root / "sys/bus/pci/devices/0000:01:00.0/msi_irqs/32").unlink()
        self.assertNotIn(("symbol", "PCI_MSI"), self.facts())

    def test_aliases_builtin_bound_drivers_and_ambiguity(self):
        self.write("proc/sys/kernel/osrelease", "test-kernel\n")
        self.write(
            "lib/modules/test-kernel/modules.alias",
            "alias pci:v1234* first\nalias pci:v1234* second\nalias usb:xyz* usb_net\n",
        )
        self.write(
            "lib/modules/test-kernel/modules.builtin.modinfo", "tpm_crb.alias=acpi*:MSFT0101:*\0tpm_crb.license=GPL\0"
        )
        self.write("sys/bus/pci/devices/one/modalias", "pci:v1234d5678\n")
        self.write("sys/bus/usb/devices/two/modalias", "usb:xyz0001\n")
        self.write("sys/bus/acpi/devices/three/uevent", "MODALIAS=acpi:MSFT0101:\n")
        self.link("sys/bus/pci/devices/four/driver", "/sys/bus/pci/drivers/bound")
        self.link("sys/bus/pci/drivers/bound/module", "/sys/module/real_module")
        facts = self.facts()
        for fact in (
            ("notice", "ambiguous-alias"),
            ("module", "usb_net"),
            ("builtin", "tpm_crb"),
            ("module", "real_module"),
        ):
            self.assertIn(fact, facts)
        self.assertNotIn(("module", "first"), facts)
        self.assertNotIn(("module", "second"), facts)
        # A built-in driver has no module link when the module has no parameters, but its name settles the alias.
        self.link("sys/bus/pci/devices/one/driver", "/sys/bus/pci/drivers/second")
        facts = self.facts()
        self.assertIn(("module", "second"), facts)
        self.assertNotIn(("module", "first"), facts)
        self.assertNotIn(("notice", "ambiguous-alias"), facts)

    def test_captured_absolute_links_deduplicate_devices_and_never_escape(self):
        self.link("sys/bus/pci/devices/nic", "/sys/devices/nic")
        self.link("sys/class/net/eth0", "../../devices/nic")
        self.write("sys/devices/nic/class", "0x020000\n")
        self.link("sys/devices/nic/driver", "/sys/bus/pci/drivers/test_net")
        self.link("sys/bus/pci/drivers/test_net/module", "/sys/module/test_net")
        facts = discover(self.host, self.srcdir)
        self.assertEqual(sum(kind == "module" and name == "test_net" for kind, name, _ in facts), 1)
        self.assertIn(("symbol", "NETDEVICES"), self.facts())
        self.assertEqual(self.host.path("/../../etc/passwd"), self.root / "etc/passwd")
        self.link("sys/loop", "/sys/loop")
        self.assertEqual(self.host.read("/sys/loop"), "")

    def test_block_layers_reuse_root_coverage_symbols(self):
        self.write("sys/class/block/md0/md/level", "raid6\n")
        self.write("sys/class/block/dm-0/dm/uuid", "CRYPT-LUKS2-test\n")
        self.write("sys/class/block/dm-1/dm/uuid", "LVM-test\n")
        facts = self.facts()
        for name in ("MD", "BLK_DEV_MD", "MD_RAID456", "BLK_DEV_DM", "DM_CRYPT"):
            self.assertIn(("symbol", name), facts)

    def test_empty_capture_does_not_read_live_host(self):
        self.assertEqual(discover(self.host, self.srcdir), [])
        self.write("sys/class/drm/version", "drm 1.1.0\n")
        self.assertEqual(discover(self.host, self.srcdir), [])

    def ahci(self, name="0000:00:17.0", *, bound=True):
        path = f"/sys/devices/pci0000:00/{name}"
        self.link(f"/sys/bus/pci/devices/{name}", path)
        self.write(path + "/class", "0x010601\n")
        self.write(path + "/modalias", "pci:ahci\n")
        if bound:
            self.link(path + "/driver", "/sys/bus/pci/drivers/ahci")
            if not (self.root / "sys/bus/pci/drivers/ahci/module").is_symlink():
                self.link("/sys/bus/pci/drivers/ahci/module", "/sys/module/ahci")
        return path

    def test_ahci_without_devices_is_not_added_by_class_driver_or_alias(self):
        self.write("proc/sys/kernel/osrelease", "test-kernel\n")
        self.write("lib/modules/test-kernel/modules.alias", "alias pci:ahci ahci\n")
        self.write("lib/modules/test-kernel/modules.builtin", "kernel/drivers/ata/ahci.ko\n")
        for bound in (False, True):
            with self.subTest(bound=bound):
                path = self.ahci(f"0000:00:{17 + int(bound)}.0", bound=bound)
                self.write(path + "/msi_irqs/32", "msi\n")
                for port, value in enumerate(("none", "unknown")):
                    device = path + f"/ata{port}/link{port}/dev{port}.0"
                    self.write(device + "/class", value)
                    self.link(f"/sys/class/ata_device/{int(bound)}-dev{port}.0", device)
                facts = self.facts()
                self.assertIn(("symbol", "PCI"), facts)
                self.assertIn(("symbol", "PCI_MSI"), facts)
                self.assertIn(("notice", "ahci-no-attached-device"), facts)
                for kind, name in (("symbol", "SATA_AHCI"), ("module", "ahci"), ("builtin", "ahci"), ("symbol", "ATA")):
                    self.assertNotIn((kind, name), facts)

    def test_ahci_with_unmounted_block_device_is_required(self):
        path = self.ahci()
        device = path + "/ata1/host0/target0:0:0/0:0:0:0/block/sda"
        self.write(device + "/dev", "8:0\n")
        self.link("/sys/class/block/sda", device)
        self.link("/sys/block/sda", device)
        for symbol in ("SATA_AHCI", "ATA", "SCSI", "BLOCK"):
            self.assertIn(("symbol", symbol), self.facts())
        self.assertIn(("module", "ahci"), self.facts())

    def test_ahci_with_scsi_device_does_not_require_a_block_driver(self):
        path = self.ahci()
        device = path + "/ata1/host0/target0:0:0/0:0:0:0"
        self.link("/sys/bus/scsi/devices/0:0:0:0", device)
        for scsi_type in ("0", "5"):
            with self.subTest(scsi_type=scsi_type):
                self.write(device + "/type", scsi_type)
                self.assertIn(("symbol", "SATA_AHCI"), self.facts())

    def test_ahci_with_identified_ata_device_does_not_require_scsi(self):
        path = self.ahci()
        device = path + "/ata1/link1/dev1.0"
        self.link("/sys/class/ata_device/dev1.0", device)
        for ata_class in ("ata", "atapi", "pmp", "semb", "zac"):
            with self.subTest(ata_class=ata_class):
                self.write(device + "/class", ata_class)
                self.assertIn(("symbol", "SATA_AHCI"), self.facts())

    def test_devices_on_other_controllers_do_not_enable_empty_ahci(self):
        path = self.ahci()
        device = path + "1/host0/target0:0:0/0:0:0:0/block/sda"
        self.write(device + "/dev", "8:0\n")
        self.link("/sys/class/block/sda", device)
        self.assertNotIn(("symbol", "SATA_AHCI"), self.facts())

    def test_multiple_ahci_controllers_keep_the_required_driver(self):
        empty = self.ahci()
        used = self.ahci("0000:01:00.0")
        device = used + "/ata1/host0/target0:0:0/0:0:0:0/block/sda"
        self.write(device + "/dev", "8:0\n")
        self.link("/sys/class/block/sda", device)
        facts = discover(self.host, self.srcdir)
        evidence = [e for kind, name, e in facts if name in ("SATA_AHCI", "ahci")]
        self.assertTrue(evidence)
        self.assertTrue(all(used in e and empty not in e for e in evidence))

    def test_extended_pci_usb_scsi_and_dm_targets(self):
        self.write("sys/bus/pci/devices/0000:01:00.0/class", "0x0c0340\n")
        self.write("sys/bus/pci/devices/0000:02:00.0/class", "0x080501\n")
        self.write("sys/bus/pci/devices/0000:03:00.0/class", "0x040300\n")
        self.write("sys/bus/pci/devices/0000:04:00.0/class", "0x0c0010\n")
        for idx, (cls, sub, proto) in enumerate(
            (
                ("01", "01", "00"),
                ("0e", "01", "00"),
                ("02", "02", "01"),
                ("02", "06", "00"),
                ("02", "0d", "00"),
                ("e0", "01", "01"),
            )
        ):
            self.write(f"sys/bus/usb/devices/1-{idx}:1.0/bInterfaceClass", cls + "\n")
            self.write(f"sys/bus/usb/devices/1-{idx}:1.0/bInterfaceSubClass", sub + "\n")
            self.write(f"sys/bus/usb/devices/1-{idx}:1.0/bInterfaceProtocol", proto + "\n")
        self.write("sys/bus/scsi/devices/1:0:0:0/type", "1\n")
        self.write("sys/class/block/dm-0/dm/uuid", "mpath-36001405test\n")
        facts = self.facts()
        for name in ("USB4", "MMC_SDHCI_PCI", "MMC_BLOCK", "SND_HDA_INTEL", "FIREWIRE_OHCI"):
            self.assertIn(("symbol", name), facts)
        for name in (
            "SND_USB_AUDIO",
            "USB_VIDEO_CLASS",
            "USB_ACM",
            "USB_NET_CDCETHER",
            "USB_NET_CDC_NCM",
            "BT_HCIBTUSB",
            "CHR_DEV_ST",
            "DM_MULTIPATH",
        ):
            self.assertIn(("modsymbol", name), facts)

    def test_device_mapper_targets_come_from_the_tool_that_made_them(self):
        # The names and uuids that LVM and cryptsetup give: -real alone marks a snapshot origin, a cache origin
        # and, in newer LVM, a RAID image.
        for uuid, name, target in (
            ("LVM-id", "vg-root", None),
            ("LVM-id", "vg-cow", None),
            ("LVM-id-real", "vg-root-real", None),
            ("LVM-id-cow", "vg-snap-cow", "DM_SNAPSHOT"),
            ("LVM-id-real", "vg-root_corig", "DM_CACHE"),
            ("LVM-id-real", "vg-root_wcorig", "DM_WRITECACHE"),
            ("LVM-id", "vg-root_rimage_0", "DM_RAID"),
            ("LVM-id-real", "vg-root_rmeta_1", "DM_RAID"),
            ("LVM-id", "vg-root_rimage_0_imeta", "DM_INTEGRITY"),
            ("LVM-id", "vg-root_mimage_0", "DM_MIRROR"),
            ("LVM-id-tdata", "vg-pool_tdata", "DM_THIN_PROVISIONING"),
            ("LVM-id-vdata", "vg-vpool0_vdata", "DM_VDO"),
            ("CRYPT-LUKS2-id-home", "home", "DM_CRYPT"),
            ("CRYPT-PLAIN-swap", "swap", "DM_CRYPT"),
            ("CRYPT-VERITY-id-usr", "usr", "DM_VERITY"),
            ("CRYPT-INTEGRITY-id-data", "data", "DM_INTEGRITY"),
            ("CRYPT-SUBDEV-id-home_dif", "home_dif", "DM_INTEGRITY"),
            ("CRYPT-SUBDEV-id-volume_1", "volume_1", "DM_CRYPT"),
        ):
            with self.subTest(uuid=uuid, name=name):
                self.write("sys/class/block/dm-0/dm/uuid", uuid + "\n")
                self.write("sys/class/block/dm-0/dm/name", name + "\n")
                found = {symbol for _, symbol in self.facts() if symbol.startswith("DM_")}
                self.assertEqual(found, {target} - {None})

    def test_hwmon_i2c_mdio_pcie_services_and_core_drivers(self):
        self.write("proc/sys/kernel/osrelease", "test-kernel\n")
        self.write("lib/modules/test-kernel/modules.alias", "alias mdio:0000000000011100110010000100???? realtek\n")
        self.write("sys/class/hwmon/hwmon0/name", "drivetemp\n")
        self.write("sys/class/hwmon/hwmon1/name", "nvme\n")
        self.write("sys/bus/i2c/devices/0-0050/name", "spd5118\n")
        self.write("sys/bus/i2c/devices/0-0050/modalias", "i2c:spd5118\n")
        self.write("sys/bus/i2c/devices/0-0018/name", "jc42\n")
        self.write("sys/bus/i2c/devices/0-0051/name", "ee1004\n")
        self.write("sys/bus/mdio_bus/devices/phy0/phy_id", "0x001cc840\n")
        self.link("sys/bus/mdio_bus/devices/phy0/driver", "/sys/bus/mdio_bus/drivers/Realtek Internal NBASE-T PHY")
        for idx, drv in enumerate(("pcie_pme", "aer", "dpc", "pciehp", "pcie_bwctrl")):
            self.link(
                f"sys/bus/pci_express/devices/0000:00:01.0:pcie00{idx}/driver", f"/sys/bus/pci_express/drivers/{drv}"
            )
        self.link("sys/bus/platform/devices/alarmtimer.0.auto/driver", "/sys/bus/platform/drivers/alarmtimer")
        # The second address of a DDR4 SPD, which ee1004 reserves with the dummy driver of the I2C core.
        self.write("sys/bus/i2c/devices/0-0036/name", "dummy\n")
        self.link("sys/bus/i2c/devices/0-0036/driver", "/sys/bus/i2c/drivers/dummy")
        self.link("sys/bus/faux/devices/microcode/driver", "/sys/bus/faux/drivers/faux_driver")
        facts = self.facts()
        for fact in (
            ("modsymbol", "SENSORS_DRIVETEMP"),
            ("symbol", "NVME_HWMON"),
            ("modsymbol", "SENSORS_SPD5118"),
            ("modsymbol", "SENSORS_JC42"),
            ("modsymbol", "EEPROM_EE1004"),
            ("symbol", "PHYLIB"),
            ("module", "realtek"),
            ("symbol", "PCIEPORTBUS"),
            ("symbol", "PCIE_PME"),
            ("symbol", "PCIEAER"),
            ("symbol", "PCIE_DPC"),
            ("symbol", "HOTPLUG_PCI_PCIE"),
        ):
            self.assertIn(fact, facts)
        for skipped in ("alarmtimer", "dummy", "faux_driver", "pcie_pme", "pcie_bwctrl"):
            self.assertNotIn(("module", skipped), facts)
            self.assertNotIn(("builtin", skipped), facts)
        self.assertNotIn(("notice", "unresolved-alias"), facts)

    def test_acpi_filtering_input_multicast_hid_fallback_and_deduplication(self):
        self.write("proc/sys/kernel/osrelease", "test-kernel\n")
        self.write(
            "lib/modules/test-kernel/modules.alias",
            "\n".join(
                (
                    "alias acpi*:MSFT0101:* tpm_crb",
                    "alias acpi*:MSFT0101:* tpm_tis",
                    "alias input:* evdev",
                    "alias input:* input_leds",
                    "alias input:* keyboard",
                    "alias hid:* hid_generic",
                    "alias hid:b0003g*v0000046Dp0000C52B hid_logitech_dj",
                    "alias cpu:x86* kvm_amd",
                    "alias cpu:x86* rapl",
                )
            )
            + "\n",
        )
        # Disabled ACPI device is ignored.
        self.write("sys/bus/acpi/devices/DISABLED:00/status", "0\n")
        self.write("sys/bus/acpi/devices/DISABLED:00/modalias", "acpi:DISABLED:\n")
        # ACPI companion whose physical_node is already bound emits no bogus ambiguity.
        self.write("sys/bus/acpi/devices/MSFT0101:00/status", "15\n")
        self.write("sys/bus/acpi/devices/MSFT0101:00/modalias", "acpi:MSFT0101:\n")
        self.link("sys/devices/platform/MSFT0101:00/driver", "/sys/bus/platform/drivers/tpm_crb_acpi")
        self.link("sys/bus/platform/drivers/tpm_crb_acpi/module", "/sys/module/tpm_crb")
        self.link("sys/bus/acpi/devices/MSFT0101:00/physical_node", "/sys/devices/platform/MSFT0101:00")
        self.link("sys/bus/platform/devices/MSFT0101:00", "/sys/devices/platform/MSFT0101:00")
        # Structural ACPI resources and unbound PCI host/IOMMU bridges do not spam unresolved-alias.
        self.write("sys/bus/acpi/devices/PNP0C02:00/modalias", "acpi:PNP0C02:\n")
        self.write("sys/bus/platform/devices/PNP0103:00/modalias", "acpi:PNP0103:\n")
        self.write("sys/bus/pci/devices/0000:00:00.0/class", "0x060000\n")
        self.write("sys/bus/pci/devices/0000:00:00.0/modalias", "pci:v00001022d000014DA\n")
        self.write("sys/bus/pci/devices/0000:00:00.2/class", "0x080600\n")
        self.write("sys/bus/pci/devices/0000:00:00.2/modalias", "pci:v00001022d000014D9\n")
        # Input multicast resolves evdev + input_leds without ambiguous-alias.
        self.write("sys/class/input/input0/modalias", "input:b0003v046DpC548\n")
        # HID specific driver beats hid_generic fallback.
        self.write("sys/bus/hid/devices/0003:046D:C52B.0001/modalias", "hid:b0003g0001v0000046Dp0000C52B\n")
        # Repeated CPU ambiguous notices collapse to a single entry.
        for cpu in range(4):
            self.write(f"sys/bus/cpu/devices/cpu{cpu}/modalias", "cpu:x86test\n")
        facts = discover(self.host, self.srcdir)
        pairs = {(k, v) for k, v, _ in facts}
        for fact in (
            ("module", "tpm_crb"),
            ("module", "evdev"),
            ("module", "input_leds"),
            ("module", "hid_logitech_dj"),
        ):
            self.assertIn(fact, pairs)
        self.assertNotIn(("notice", "unresolved-alias"), pairs)
        # Processor and generic containers stay structural even when the
        # modalias pairs ACPI0010 with PNP0A05/PNP0A06.
        self.write("sys/bus/acpi/devices/ACPI0010:00/modalias", "acpi:ACPI0010:PNP0A05:\n")
        self.write("sys/bus/acpi/devices/PNP0A06:00/modalias", "acpi:PNP0A06:\n")
        facts = discover(self.host, self.srcdir)
        pairs = {(k, v) for k, v, _ in facts}
        self.assertNotIn(("notice", "unresolved-alias"), pairs)
        ambiguous = [e for k, v, e in facts if (k, v) == ("notice", "ambiguous-alias")]
        self.assertEqual(len(ambiguous), 1)
        self.assertIn("kvm_amd rapl", ambiguous[0])

    def test_mounts_served_by_a_driver_of_another_name(self):
        # ext4 also registers ext3, and ext2 with an option; FUSE mounts of a block device are fuseblk.
        self.write(
            "proc/self/mountinfo",
            "26 2 8:1 / / rw - ext3 /dev/sda1 rw\n27 26 8:17 / /mnt rw - fuseblk /dev/sdb1 rw\n",
        )
        self.assertEqual(self.facts(), {("symbol", "EXT4_FS"), ("modsymbol", "FUSE_FS")})
        self.write("proc/self/mountinfo", "26 2 8:1 / /boot rw - ext2 /dev/sda1 rw\n")
        self.assertEqual(self.facts(), {("symbol", "EXT4_FS"), ("symbol", "EXT4_USE_FOR_EXT2")})

    def test_mounted_filesystems_and_vfat_nls_from_mountinfo(self):
        self.write(
            "proc/self/mountinfo",
            "\n".join(
                (
                    "26 2 8:1 / / rw,noatime - ext4 /dev/sda1 rw",
                    "27 26 8:2 / /efi rw - vfat /dev/sda2 rw,codepage=850,iocharset=iso8859-15,utf8",
                    "28 26 8:3 / /home rw - btrfs /dev/sda3 rw",
                    "29 26 0:40 / /srv rw - nfs4 192.0.2.1:/srv rw,vers=4.2",
                    "30 26 0:41 / /run/user/1000/doc rw - fuse.portal portal rw",
                )
            )
            + "\n",
        )
        facts = self.facts()
        for fact in (
            ("symbol", "EXT4_FS"),
            ("symbol", "VFAT_FS"),
            ("symbol", "NLS"),
            ("modsymbol", "NLS_CODEPAGE_850"),
            ("modsymbol", "NLS_ISO8859_15"),
            ("modsymbol", "NLS_UTF8"),
            ("modsymbol", "BTRFS_FS"),
            ("symbol", "NETWORK_FILESYSTEMS"),
            ("modsymbol", "NFS_FS"),
            ("modsymbol", "NFS_V4"),
            ("symbol", "NFS_V4_2"),
            ("modsymbol", "FUSE_FS"),
        ):
            self.assertIn(fact, facts)

    def test_nfs4_mounts_request_minor_version_dependencies(self):
        for version, required in (("4.0", set()), ("4.1", {"NFS_V4_1"}), ("4.2", {"NFS_V4_1", "NFS_V4_2"})):
            with self.subTest(version=version):
                self.write("proc/self/mountinfo", f"29 26 0:40 / /srv rw - nfs4 192.0.2.1:/srv rw,vers={version}\n")
                facts = self.facts()
                for symbol in ("NFS_V4_1", "NFS_V4_2"):
                    self.assertEqual(("symbol", symbol) in facts, symbol in required)

    def test_powercap_rapl_and_acpi_power_thermal_button_devices(self):
        # MSR RAPL package domain + subdomain (subdomain does not duplicate).
        (self.root / "sys/class/powercap/intel-rapl:0").mkdir(parents=True)
        (self.root / "sys/class/powercap/intel-rapl:0:0").mkdir(parents=True)
        # TPMI RAPL domain.
        self.link("sys/class/powercap/intel-rapl:1/device", "/sys/bus/auxiliary/devices/intel_vsec.tpmi-rapl.0")
        # MMIO RAPL domain.
        (self.root / "sys/class/powercap/intel-rapl-mmio:0").mkdir(parents=True)
        # Active ACPI AC, battery, fan, power button, and thermal zone.
        for dev in ("ACPI0003:00", "PNP0C0A:00", "PNP0C0B:00", "PNP0C0C:00", "LNXTHERM:00"):
            self.write(f"sys/bus/acpi/devices/{dev}/status", "15\n")
            self.write(f"sys/bus/acpi/devices/{dev}/modalias", f"acpi:{dev.split(':')[0]}:\n")
        # Disabled ACPI battery (status=0) must be skipped.
        self.write("sys/bus/acpi/devices/PNP0C0A:01/status", "0\n")
        self.write("sys/bus/acpi/devices/PNP0C0A:01/modalias", "acpi:PNP0C0A:\n")
        raw = discover(Host(self.root), self.srcdir)
        facts = {(kind, value) for kind, value, _ in raw}
        for sym in ("POWERCAP", "PCI", "THERMAL", "ACPI", "ACPI_PROCESSOR", "INPUT"):
            self.assertIn(("symbol", sym), facts)
        for mod in (
            "INTEL_RAPL",
            "INTEL_RAPL_TPMI",
            "PROC_THERMAL_MMIO_RAPL",
            "ACPI_AC",
            "ACPI_BATTERY",
            "ACPI_FAN",
            "ACPI_BUTTON",
            "ACPI_THERMAL",
        ):
            self.assertIn(("modsymbol", mod), facts)
        self.assertFalse(any(kind == "notice" and value == "unresolved-alias" for kind, value, _ in raw))
        self.assertEqual(sum(1 for kind, value, _ in raw if (kind, value) == ("modsymbol", "INTEL_RAPL")), 1)
        self.assertEqual(sum(1 for kind, value, _ in raw if (kind, value) == ("modsymbol", "ACPI_BATTERY")), 1)

    def test_kernel_source_fallback_resolves_unbound_acpi_i2c_wmi_and_dmi_hwmon(self):
        # Composite ACPI driver (i2c-designware-platdrv.o -> i2c-designware-platform.o)
        i2c_dir = self.srcdir / "drivers/i2c/busses"
        i2c_dir.mkdir(parents=True)
        (i2c_dir / "Makefile").write_text(
            "obj-$(CONFIG_I2C_DESIGNWARE_PLATFORM) += i2c-designware-platform.o\n"
            "i2c-designware-platform-y := i2c-designware-platdrv.o\n"
        )
        (i2c_dir / "i2c-designware-platdrv.c").write_text(
            'static const struct acpi_device_id dw_i2c_acpi_match[] = { { "AMDI0010", 0 }, {} };\n'
            "MODULE_DEVICE_TABLE(acpi, dw_i2c_acpi_match);\n"
        )
        # Direct ACPI GPIO driver
        gpio_dir = self.srcdir / "drivers/gpio"
        gpio_dir.mkdir(parents=True)
        (gpio_dir / "Makefile").write_text("obj-$(CONFIG_GPIO_AMDPT) += gpio-amdpt.o\n")
        (gpio_dir / "gpio-amdpt.c").write_text(
            'static const struct acpi_device_id pt_gpio_acpi_match[] = { { "AMDIF031", 0 }, {} };\n'
            "MODULE_DEVICE_TABLE(acpi, pt_gpio_acpi_match);\n"
        )
        # Unbound I2C sensor + DMI board hwmon table
        hwmon_dir = self.srcdir / "drivers/hwmon"
        hwmon_dir.mkdir(parents=True)
        (hwmon_dir / "Makefile").write_text(
            "obj-$(CONFIG_SENSORS_LM75) += lm75.o\n"
            "nct6775-objs := nct6775-platform.o\n"
            "obj-$(CONFIG_SENSORS_NCT6775) += nct6775.o\n"
            "obj-$(CONFIG_SENSORS_HP_WMI) += hp-wmi-sensors.o\n"
        )
        (hwmon_dir / "hp-wmi-sensors.c").write_text(
            '#define HP_WMI_NUMERIC_SENSOR_GUID "8F1F6435-9F42-42C8-BADC-0E9424F20C9A"\n'
            "static const struct wmi_device_id hp_wmi_sensors_id_table[] = {\n"
            "\t{ HP_WMI_NUMERIC_SENSOR_GUID, NULL }, {} };\n"
        )
        (hwmon_dir / "lm75.c").write_text(
            'static const struct i2c_device_id lm75_ids[] = { { "lm75", 0 }, {} };\n'
            "MODULE_DEVICE_TABLE(i2c, lm75_ids);\n"
        )
        (hwmon_dir / "nct6775-platform.c").write_text(
            'static const char *const boards[] = { "PRIME X670-P WIFI" };\n/* checked via DMI_BOARD_NAME */\n'
        )
        # WMI single match + WMI ambiguous match
        wmi_dir = self.srcdir / "drivers/platform/x86"
        wmi_dir.mkdir(parents=True)
        (wmi_dir / "Makefile").write_text(
            "obj-$(CONFIG_WMI_BMOF) += wmi-bmof.o\n"
            "obj-$(CONFIG_ASUS_NB_WMI) += asus-nb-wmi.o\n"
            "obj-$(CONFIG_ASUS_ARMOURY) += asus-armoury.o\n"
        )
        (wmi_dir / "wmi-bmof.c").write_text(
            'static const struct wmi_device_id bmof_id[] = { { "05901221-D566-11D1-B2F0-00A0C9062910" }, {} };\n'
        )
        for fname in ("asus-nb-wmi.c", "asus-armoury.c"):
            (wmi_dir / fname).write_text(
                '#define ASUS_GUID "0B3CBB35-E3C2-45ED-91C2-4C5A6D195D1C"\nMODULE_ALIAS("wmi:" ASUS_GUID);\n'
            )

        self.write("sys/bus/acpi/devices/AMDI0010:00/status", "15\n")
        self.write("sys/bus/acpi/devices/AMDI0010:00/modalias", "acpi:AMDI0010:\n")
        self.write("sys/bus/acpi/devices/AMDIF031:00/status", "15\n")
        self.write("sys/bus/acpi/devices/AMDIF031:00/modalias", "acpi:AMDIF031:\n")
        self.write("sys/bus/i2c/devices/0-0048/modalias", "i2c:lm75\n")
        self.write("sys/bus/wmi/devices/8F1F6435/modalias", "wmi:8F1F6435-9F42-42C8-BADC-0E9424F20C9A\n")
        # The Binary MOF describes the firmware's WMI interfaces; it is not a device.
        self.write("sys/bus/wmi/devices/05901221/modalias", "wmi:05901221-d566-11d1-b2f0-00a0c9062910\n")
        self.write("sys/bus/wmi/devices/0B3CBB35/modalias", "wmi:0B3CBB35-E3C2-45ED-91C2-4C5A6D195D1C\n")
        # OpenFirmware aliases are outside the source scan and stay unresolved.
        self.write("sys/bus/platform/devices/no-such/modalias", "of:Nno-suchTno-such\n")
        self.write("sys/class/dmi/id/board_name", "PRIME X670-P WIFI\n")

        raw = discover(Host(self.root), self.srcdir)
        facts = {(kind, value) for kind, value, _ in raw}
        for mod in ("i2c_designware_platform", "gpio_amdpt", "lm75", "hp_wmi_sensors", "nct6775"):
            self.assertIn(("module", mod), facts)
        self.assertNotIn(("module", "wmi_bmof"), facts)
        firmware = [ev for kind, value, ev in raw if (kind, value) == ("notice", "firmware-data")]
        self.assertEqual(len(firmware), 1)
        self.assertIn("05901221", firmware[0])
        ambiguous = [ev for kind, value, ev in raw if (kind, value) == ("notice", "ambiguous-source-match")]
        self.assertEqual(len(ambiguous), 1)
        self.assertIn("asus_armoury asus_nb_wmi", ambiguous[0])
        unresolved = [ev for kind, value, ev in raw if (kind, value) == ("notice", "unresolved-alias")]
        self.assertEqual(len(unresolved), 1)
        self.assertIn("of:Nno-suchTno-such", unresolved[0])

    def test_wmi_driver_gated_by_a_dmi_table_needs_a_listed_board(self):
        hwmon = self.srcdir / "drivers/hwmon"
        hwmon.mkdir(parents=True)
        (hwmon / "Makefile").write_text("obj-$(CONFIG_SENSORS_ASUS_WMI) += asus_wmi_sensors.o\n")
        # Reduced from drivers/hwmon/asus_wmi_sensors.c: the vendor string lives in
        # the macro, so each entry only names a board.
        (hwmon / "asus_wmi_sensors.c").write_text(
            '#define ASUSWMI_MONITORING_GUID "466747A0-70EC-11DE-8A39-0800200C9A66"\n'
            "#define DMI_EXACT_MATCH_ASUS_BOARD_NAME(name) {\t\\\n"
            '\t.matches = { DMI_EXACT_MATCH(DMI_BOARD_VENDOR, "ASUSTeK COMPUTER INC."),\t\\\n'
            "\t\tDMI_EXACT_MATCH(DMI_BOARD_NAME, name), }, }\n"
            "static const struct dmi_system_id asus_wmi_dmi_table[] = {\n"
            '\tDMI_EXACT_MATCH_ASUS_BOARD_NAME("PRIME X399-A"),\n'
            "#if 0\n"
            '\tDMI_EXACT_MATCH_ASUS_BOARD_NAME("ROG ZENITH EXTREME"), /* comment, */\n'
            "#endif\n"
            "\t{}\n"
            "};\n"
            "static int asus_wmi_probe(struct wmi_device *wdev, const void *context)\n{\n"
            "\tif (!dmi_check_system(asus_wmi_dmi_table))\n\t\treturn -ENODEV;\n"
            "\treturn 0;\n}\n"
            "static const struct wmi_device_id asus_wmi_id_table[] = {\n"
            "\t{ ASUSWMI_MONITORING_GUID, NULL }, { }\n};\n"
        )
        modalias = "wmi:466747A0-70EC-11DE-8A39-0800200C9A66"
        self.write("sys/bus/wmi/devices/466747A0-70EC-11DE-8A39-0800200C9A66-3/modalias", modalias + "\n")
        self.write("sys/class/dmi/id/board_vendor", "ASUSTeK COMPUTER INC.\n")
        self.write("sys/class/dmi/id/sys_vendor", "ASUS\n")

        def discovered():
            raw = discover(Host(self.root), self.srcdir)
            notices = [ev for kind, value, ev in raw if (kind, value) == ("notice", "dmi-gated")]
            return {(kind, value) for kind, value, _ in raw}, notices

        # The probe returns -ENODEV on this board; nct6775 reads its sensors instead.
        self.write("sys/class/dmi/id/board_name", "PRIME B550M-K\n")
        facts, notices = discovered()
        self.assertNotIn(("module", "asus_wmi_sensors"), facts)
        self.assertEqual(len(notices), 1)
        self.assertIn("asus_wmi_dmi_table", notices[0])
        # The same answer when the running kernel's modules.alias names the driver.
        self.write("proc/sys/kernel/osrelease", "test-kernel\n")
        self.write(
            "lib/modules/test-kernel/modules.alias",
            "alias wmi:466747A0-70EC-11DE-8A39-0800200C9A66* asus_wmi_sensors\n",
        )
        facts, notices = discovered()
        self.assertNotIn(("module", "asus_wmi_sensors"), facts)
        self.assertEqual(len(notices), 1)

        # The .ident of an entry is a label for people, not something to match.
        source = hwmon / "asus_wmi_sensors.c"
        source.write_text(
            source.read_text().replace(
                "\t{}\n};\nstatic int",
                '\t{ .ident = "Prime Z690", .matches = { DMI_MATCH(DMI_BOARD_NAME, "PRIME Z690-P") } },\n'
                "\t{}\n};\nstatic int",
            )
        )
        for board in ("PRIME X399-A", "ROG ZENITH EXTREME", "PRIME Z690-P"):
            with self.subTest(board=board):
                self.write("sys/class/dmi/id/board_name", board + "\n")
                facts, notices = discovered()
                self.assertIn(("module", "asus_wmi_sensors"), facts)
                self.assertEqual(notices, [])
        # Without DMI identity the table cannot be checked, so the match stands.
        for field in ("board_name", "board_vendor", "sys_vendor"):
            (self.root / "sys/class/dmi/id" / field).unlink()
        facts, notices = discovered()
        self.assertIn(("module", "asus_wmi_sensors"), facts)

    def test_i2c_tables_match_in_every_initializer_style(self):
        hwmon = self.srcdir / "drivers/hwmon"
        hwmon.mkdir(parents=True)
        entries = {
            "lm75": '{ "lm75", 0 }',
            "max1619": '{ "max1619" }',
            "ina238": '{ .name = "ina238", .driver_data = ina238 }',
        }
        (hwmon / "Makefile").write_text("".join(f"obj-$(CONFIG_{name.upper()}) += {name}.o\n" for name in entries))
        for name, entry in entries.items():
            (hwmon / f"{name}.c").write_text(
                f"static const struct i2c_device_id ids[] = {{ {entry}, {{ }} }};\nMODULE_DEVICE_TABLE(i2c, ids);\n"
            )
        # at24 and ee1004 moved out of drivers/misc/eeprom in Linux 7.3.
        nvmem = self.srcdir / "drivers/nvmem"
        nvmem.mkdir(parents=True)
        (nvmem / "Makefile").write_text("obj-$(CONFIG_EEPROM_EE1004) += ee1004.o\n")
        (nvmem / "ee1004.c").write_text(
            'static const struct i2c_device_id ids[] = { { .name = "ee1004" }, { } };\nMODULE_DEVICE_TABLE(i2c, ids);\n'
        )
        resolver = kernel_config.SourceResolver(self.srcdir)
        for name in [*entries, "ee1004"]:
            with self.subTest(name=name):
                self.assertEqual(resolver.match_modalias(f"i2c:{name}"), [name])

    def test_bus_ids_are_found_in_a_tree_below_a_tests_directory(self):
        tree = self.root / "tests/linux"
        for directory in ("drivers/net", "drivers/net/tests"):
            (tree / directory).mkdir(parents=True)
            (tree / directory / "Makefile").write_text("obj-$(CONFIG_CARD) += card.o\n")
        table = "static const struct pci_device_id ids[] = { { PCI_DEVICE(0x1234, 0x%s) }, { } };\n"
        (tree / "drivers/net/card.c").write_text(table % "5678")
        (tree / "drivers/net/tests/card.c").write_text(table % "9abc")
        driver, only_test = "pci:v00001234d00005678sv0", "pci:v00001234d00009ABCsv0"
        self.assertEqual(
            kernel_config.SourceResolver(tree).match_bus_ids([driver, only_test]),
            {driver: ("matched", ["card"]), only_test: ("unsupported", [])},
        )

    def test_help_text_does_not_block_a_platform_driver(self):
        source = self.srcdir / "drivers/platform/card.c"
        source.parent.mkdir(parents=True)
        source.with_name("Makefile").write_text("obj-$(CONFIG_CARD) += card.o\n")
        kconfig = source.with_name("Kconfig")
        resolver = kernel_config.SourceResolver(self.srcdir)
        for depends, expected in (("ACPI", ""), ("ACPI && DEBUG_FS", "debug-only")):
            with self.subTest(depends=depends):
                kconfig.write_text(
                    f'config CARD\n\ttristate "card"\n\tdepends on {depends}\n'
                    "\thelp\n\t  Its registers can be seen if you\n\t  select DEBUG_FS as well.\n"
                )
                self.assertEqual(resolver.autoload_block(source, "card"), expected)

    def test_acpi_gpio_controllers_need_a_firmware_connection(self):
        pinctrl = self.srcdir / "drivers/pinctrl"
        pinctrl.mkdir(parents=True)
        (pinctrl / "Makefile").write_text("obj-$(CONFIG_PINCTRL_AMD) += pinctrl-amd.o\n")
        (pinctrl / "pinctrl-amd.c").write_text(
            'static const struct acpi_device_id amd_gpio_acpi_match[] = { { "AMDI0030", 0 }, {} };\n'
            "MODULE_DEVICE_TABLE(acpi, amd_gpio_acpi_match);\n"
        )
        gpio = self.srcdir / "drivers/gpio"
        gpio.mkdir(parents=True)
        (gpio / "Makefile").write_text("obj-$(CONFIG_GPIO_AMDPT) += gpio-amdpt.o\n")
        (gpio / "gpio-amdpt.c").write_text(
            'static const struct acpi_device_id pt_gpio_acpi_match[] = { { "AMDIF030", 0 }, {} };\n'
            "MODULE_DEVICE_TABLE(acpi, pt_gpio_acpi_match);\n"
        )
        for device, acpi_path in (("AMDI0030:00", "\\_SB_.GPIO"), ("AMDIF030:00", "\\_SB_.PTIO")):
            self.write(f"sys/bus/acpi/devices/{device}/status", "15\n")
            self.write(f"sys/bus/acpi/devices/{device}/path", acpi_path + "\n")
            self.write(f"sys/bus/acpi/devices/{device}/modalias", f"acpi:{device[:8]}:\n")

        def gpio_resource(source, kind=0):
            # Revision 1, flags, pin table at byte 23, then the controller name.
            name = source.encode() + b"\0"
            header = (
                bytes((1, kind))
                + bytes(9)
                + (23).to_bytes(2, "little")
                + b"\0"
                + (25).to_bytes(2, "little")
                + (25 + len(name)).to_bytes(2, "little")
                + bytes(2)
            )
            body = header + (5).to_bytes(2, "little") + name
            return b"\x8c" + len(body).to_bytes(2, "little") + body

        tables = self.root / "sys/firmware/acpi/tables"
        tables.mkdir(parents=True)
        (tables / "DSDT").write_bytes(b"DSDT" + bytes(32) + gpio_resource("\\_SB.GPIO") + b"\x79\0")
        (tables / "SSDT1").write_bytes(b"SSDT" + bytes(32) + gpio_resource("^GPIO", kind=1))

        def discovered():
            raw = discover(Host(self.root), self.srcdir)
            notices = [ev for kind, value, ev in raw if (kind, value) == ("notice", "gpio-unconnected")]
            return {(kind, value) for kind, value, _ in raw}, notices

        facts, notices = discovered()
        self.assertIn(("module", "pinctrl_amd"), facts)
        self.assertNotIn(("module", "gpio_amdpt"), facts)
        self.assertEqual(len(notices), 1)
        self.assertIn("\\_SB_.PTIO", notices[0])
        # A platform node finds its controller through the firmware node.
        (self.root / "sys/bus/acpi/devices/AMDIF030:00/modalias").unlink()
        self.write("sys/bus/platform/devices/AMDIF030:00/modalias", "acpi:AMDIF030:AMDIF030:\n")
        self.link("sys/bus/platform/devices/AMDIF030:00/firmware_node", "/sys/bus/acpi/devices/AMDIF030:00")
        facts, notices = discovered()
        self.assertNotIn(("module", "gpio_amdpt"), facts)
        self.assertEqual(len(notices), 1)
        # _AEI events are not attributed to a controller, so every one stays.
        (tables / "dynamic").mkdir()
        (tables / "dynamic/SSDT9").write_bytes(b"SSDT" + bytes(32) + b"\x14\x08_AEI\0")
        facts, notices = discovered()
        self.assertIn(("module", "gpio_amdpt"), facts)
        self.assertEqual(notices, [])
        # Unreadable tables (they are root-only) keep the driver too.
        for table in ("DSDT", "SSDT1", "dynamic/SSDT9"):
            (tables / table).unlink()
        facts, notices = discovered()
        self.assertIn(("module", "pinctrl_amd"), facts)
        self.assertIn(("module", "gpio_amdpt"), facts)

    def test_platform_devices_enable_real_drivers_and_skip_synthetic_ones(self):
        gpio = self.srcdir / "drivers/gpio"
        gpio.mkdir(parents=True)
        (gpio / "Makefile").write_text("obj-$(CONFIG_GPIO_CROS_EC) += gpio-cros-ec.o\n")
        (gpio / "Kconfig").write_text(
            'config GPIO_CROS_EC\n\ttristate "ChromeOS EC GPIO"\n\tdepends on CROS_EC\n\thelp\n\t  GPIO.\n'
        )
        (gpio / "gpio-cros-ec.c").write_text(
            "static const struct platform_device_id cros_ec_gpio_id[] = {\n"
            '    { .name = "cros-ec-gpio" }, {} };\n'
            "MODULE_DEVICE_TABLE(platform, cros_ec_gpio_id);\n"
        )
        power = self.srcdir / "drivers/power/supply"
        power.mkdir(parents=True)
        (power / "Makefile").write_text("obj-$(CONFIG_CHARGER_CROS_CONTROL) += cros_charge-control.o\n")
        (power / "Kconfig").write_text(
            'config CHARGER_CROS_CONTROL\n\ttristate "charge"\n'
            "\tdepends on MFD_CROS_EC_DEV\n\tdepends on ACPI_BATTERY\n"
        )
        (power / "cros_charge-control.c").write_text(
            "static const struct platform_device_id cros_chctl_id[] = {\n"
            '    { .name = "cros-charge-control" }, {} };\n'
            "MODULE_DEVICE_TABLE(platform, cros_chctl_id);\n"
        )
        debug = self.srcdir / "drivers/platform/chrome"
        debug.mkdir(parents=True)
        (debug / "Makefile").write_text("obj-$(CONFIG_CROS_EC_DEBUGFS) += cros_ec_debugfs.o\n")
        (debug / "Kconfig").write_text(
            'config CROS_EC_DEBUGFS\n\ttristate "debugfs"\n'
            "\tdepends on MFD_CROS_EC_DEV && DEBUG_FS\n\thelp\n\t  Logs.\n"
        )
        (debug / "cros_ec_debugfs.c").write_text(
            '#define DRV_NAME "cros-ec-debugfs"\n'
            "static const struct platform_device_id cros_ec_debugfs_id[] = {\n"
            "    { .name = DRV_NAME }, {} };\n"
            "MODULE_DEVICE_TABLE(platform, cros_ec_debugfs_id);\n"
        )
        rtc = self.srcdir / "drivers/rtc"
        rtc.mkdir(parents=True)
        (rtc / "Makefile").write_text("obj-$(CONFIG_RTC_DRV_EFI) += rtc-efi.o\n")
        (rtc / "Kconfig").write_text(
            'config RTC_DRV_EFI\n\ttristate "EFI RTC"\n\tdepends on EFI && !X86\n\thelp\n\t  RTC.\n'
        )
        (rtc / "rtc-efi.c").write_text('MODULE_ALIAS("platform:rtc-efi");\n')
        speaker = self.srcdir / "drivers/input/misc"
        speaker.mkdir(parents=True)
        (speaker / "Makefile").write_text(
            "obj-$(CONFIG_INPUT_PCSPKR) += pcspkr.o\nobj-$(CONFIG_INPUT_OTHER) += other.o\n"
        )
        (speaker / "pcspkr.c").write_text('MODULE_ALIAS("platform:pcspkr");\n')
        (self.srcdir / "sound/drivers/pcsp").mkdir(parents=True)
        # The ALSA driver is outside the platform scan; the synthetic device
        # must not be matched even when the input alias is present.

        self.write("proc/cpuinfo", "vendor_id : AuthenticAMD\n")
        self.write("sys/bus/acpi/devices/PNP0800:00/modalias", "acpi:PNP0800:\n")
        self.write("sys/bus/platform/devices/pcspkr/modalias", "platform:pcspkr\n")
        self.write("sys/bus/platform/devices/cros-ec-gpio.3.auto/modalias", "platform:cros-ec-gpio\n")
        self.write("sys/bus/platform/devices/cros-charge-control.5.auto/modalias", "platform:cros-charge-control\n")
        self.write("sys/bus/platform/devices/cros-ec-debugfs.7.auto/modalias", "platform:cros-ec-debugfs\n")
        self.write("sys/bus/platform/devices/rtc-efi.0/modalias", "platform:rtc-efi\n")
        self.write("sys/bus/platform/devices/amd_hfi/modalias", "platform:amd_hfi\n")
        self.write("sys/bus/platform/devices/AMDI0104:00/modalias", "acpi:AMDI0104:\n")
        self.link("sys/bus/platform/devices/AMDI0104:00/driver/module", "/sys/module/amd_hfi")

        raw = discover(Host(self.root), self.srcdir)
        facts = {(kind, value) for kind, value, _ in raw}
        self.assertIn(("modsymbol", "INPUT_PCSPKR"), facts)
        self.assertIn(("symbol", "INPUT"), facts)
        self.assertIn(("module", "gpio_cros_ec"), facts)
        self.assertIn(("module", "cros_charge_control"), facts)
        self.assertIn(("module", "amd_hfi"), facts)
        self.assertNotIn(("module", "pcspkr"), facts)
        self.assertNotIn(("module", "rtc_efi"), facts)
        self.assertNotIn(("module", "cros_ec_debugfs"), facts)
        notices = {(value, ev) for kind, value, ev in raw if kind == "notice"}
        self.assertTrue(any(value == "debug-only" and "cros_ec_debugfs" in ev for value, ev in notices))
        self.assertTrue(any(value == "unsupported" and "rtc_efi" in ev and "!X86" in ev for value, ev in notices))
        self.assertFalse(any("pcspkr" in ev or "amd_hfi" in ev for _, ev in notices))

    def test_acpi_buttons_and_designware_uarts_resolve_from_sources(self):
        input_dir = self.srcdir / "drivers/input/misc"
        input_dir.mkdir(parents=True)
        (input_dir / "Makefile").write_text("obj-$(CONFIG_INPUT_SOC_BUTTON_ARRAY) += soc_button_array.o\n")
        (input_dir / "soc_button_array.c").write_text(
            'static const struct acpi_device_id soc_button_acpi_match[] = { { "ACPI0011", 0 }, {} };\n'
            "MODULE_DEVICE_TABLE(acpi, soc_button_acpi_match);\n"
        )
        # Generated alias next to a built object must not become a second match.
        (input_dir / "soc_button_array.mod.c").write_text(
            'MODULE_ALIAS("acpi*:ACPI0011:*");\nMODULE_DEVICE_TABLE(acpi, soc_button_acpi_match);\n'
        )
        serial_dir = self.srcdir / "drivers/tty/serial/8250"
        serial_dir.mkdir(parents=True)
        (serial_dir / "Makefile").write_text("obj-$(CONFIG_SERIAL_8250_DW) += 8250_dw.o\n")
        (serial_dir / "8250_dw.c").write_text(
            "static const struct acpi_device_id dw8250_acpi_match[] = {\n"
            '    { "AMDI0020", 0 }, { "AMDI0022", 0 }, {} };\n'
            "MODULE_DEVICE_TABLE(acpi, dw8250_acpi_match);\n"
        )
        apd = self.srcdir / "drivers/acpi/acpi_apd.c"
        apd.parent.mkdir(parents=True)
        apd.write_text(
            "#if defined(CONFIG_X86_AMD_PLATFORM_DEVICE) || defined(CONFIG_ARM64)\n"
            "#ifdef CONFIG_X86_AMD_PLATFORM_DEVICE\n"
            "static int fch_misc_setup(void) { return 0; }\n"
            "#endif\n"
            "static const struct acpi_device_id acpi_apd_device_ids[] = {\n"
            "#ifdef CONFIG_X86_AMD_PLATFORM_DEVICE\n"
            '    { "AMDI0020", APD_ADDR(cz_uart_desc) },\n'
            '    { "AMDI0010", APD_ADDR(wt_i2c_desc) },\n'
            "#endif\n"
            "#ifdef CONFIG_ARM64\n"
            '    { "APMC0D0F", APD_ADDR(xgene_i2c_desc) },\n'
            "#endif\n"
            "};\n"
            "#endif\n"
        )
        self.write("sys/bus/acpi/devices/ACPI0011:00/status", "11\n")
        self.write("sys/bus/acpi/devices/ACPI0011:00/modalias", "acpi:ACPI0011:\n")
        self.write("sys/bus/acpi/devices/AMDI0020:00/status", "15\n")
        self.write("sys/bus/acpi/devices/AMDI0020:00/modalias", "acpi:AMDI0020:\n")
        self.write("sys/bus/acpi/devices/AMDI0022:00/status", "15\n")
        self.write("sys/bus/acpi/devices/AMDI0022:00/modalias", "acpi:AMDI0022:\n")
        self.write("sys/bus/acpi/devices/APMC0D0F:00/status", "15\n")
        self.write("sys/bus/acpi/devices/APMC0D0F:00/modalias", "acpi:APMC0D0F:\n")

        raw = discover(Host(self.root), self.srcdir)
        facts = {(kind, value) for kind, value, _ in raw}
        self.assertIn(("module", "soc_button_array"), facts)
        self.assertIn(("module", "8250_dw"), facts)
        self.assertIn(("symbol", "X86_AMD_PLATFORM_DEVICE"), facts)
        uart_symbols = [ev for kind, value, ev in raw if (kind, value) == ("symbol", "X86_AMD_PLATFORM_DEVICE")]
        self.assertEqual(len(uart_symbols), 1)
        self.assertIn("AMDI0020", uart_symbols[0])
        self.assertNotIn("APMC0D0F", uart_symbols[0])
        self.assertNotIn(("module", "soc_button_array_mod"), facts)

    def test_missing_target_drivers_are_unsupported_and_present_ones_match(self):
        pci = self.srcdir / "drivers/pci"
        pci.mkdir(parents=True)
        (pci / "Makefile").write_text("obj-$(CONFIG_LPC_ICH) += lpc_ich.o\n")
        (pci / "lpc_ich.c").write_text(
            "static const struct pci_device_id lpc_ich_ids[] = {\n"
            "    { 0x8086, 0x1e55, PCI_ANY_ID, PCI_ANY_ID, 0, 0, 0 }, {} };\n"
        )
        usb = self.srcdir / "drivers/usb/misc"
        usb.mkdir(parents=True)
        (usb / "Makefile").write_text("obj-$(CONFIG_USB_BILLBOARD) += billboard.o\n")
        (usb / "billboard.c").write_text(
            "static const struct usb_device_id billboard_ids[] = {\n"
            "    { USB_INTERFACE_INFO(USB_CLASS_BILLBOARD, 0, 0) }, {} };\n"
        )
        self.write("sys/bus/acpi/devices/MSFT0201:00/modalias", "acpi:MSFT0201:\n")
        # Same HID published only as a platform node under a PCI bridge.
        self.write("sys/bus/platform/devices/PNP0800:00/modalias", "acpi:PNP0800:\n")
        self.write("sys/bus/acpi/devices/PNP0C04:00/modalias", "acpi:PNP0C04:\n")
        self.write("sys/bus/wmi/devices/71D6E256/modalias", "wmi:71D6E256-7B68-4B09-A45E-349B39505F05\n")
        self.write("sys/bus/platform/devices/no-widget/modalias", "platform:no-widget\n")
        self.write("sys/bus/platform/devices/of-node/modalias", "of:Nno-suchTno-such\n")
        self.write(
            "sys/bus/pci/devices/0000:00:1f.0/modalias", "pci:v00008086d00001E55sv00000000sd00000000bc06sc01i00\n"
        )
        self.write(
            "sys/bus/pci/devices/0000:00:14.3/modalias", "pci:v00001022d0000790Esv0000F111sd0000000Dbc06sc01i00\n"
        )
        self.write("sys/bus/usb/devices/3-4.1:1.0/modalias", "usb:v27C6p609Cd0100dcEFdsc00dp00icFFisc00ip00in00\n")
        self.write("sys/bus/usb/devices/3-1:1.0/modalias", "usb:v32ACp0003d0000dc00dsc00dp00ic11isc00ip00in00\n")

        raw = discover(Host(self.root), self.srcdir)
        modules = {value for kind, value, _ in raw if kind == "module"}
        unsupported = [ev for kind, value, ev in raw if (kind, value) == ("notice", "unsupported")]
        unresolved = [ev for kind, value, ev in raw if (kind, value) == ("notice", "unresolved-alias")]
        self.assertIn("lpc_ich", modules)
        self.assertIn("billboard", modules)
        self.assertIn("INPUT_PCSPKR", {value for kind, value, _ in raw if kind == "modsymbol"})
        self.assertFalse(any("PNP0800" in ev for ev in unsupported))
        for ident in ("MSFT0201", "PNP0C04", "71D6E256", "platform:no-widget", "790E", "27C6"):
            self.assertTrue(any(ident in ev for ev in unsupported), ident)
        self.assertEqual(len(unresolved), 1)
        self.assertIn("of:Nno-suchTno-such", unresolved[0])

    def test_ids_named_outside_the_scanned_tables_are_not_unsupported(self):
        # Ids reached through header macros, enums or drivers outside the
        # scanned directories: i915's INTEL_*_IDS, mei's MEI_DEV_ID_*,
        # intel_pch_thermal's enum, coretemp's DRVNAME and acpi_video's HID.
        for rel, text in (
            ("include/drm/intel/pciids.h", "#define INTEL_SKL_GT2_IDS(MACRO__, ...) MACRO__(0x191D, ## __VA_ARGS__)\n"),
            ("drivers/misc/mei/hw-me-regs.h", "#define MEI_DEV_ID_SPT_H 0xA13A\n"),
            (
                "drivers/thermal/intel/intel_pch_thermal.c",
                (
                    "enum { PCH_THERMAL_DID_SKL = 0xA131 };\nstatic const struct pci_device_id ids[] = {\n"
                    "    { PCI_VDEVICE(INTEL, PCH_THERMAL_DID_SKL) }, {} };\n"
                ),
            ),
            ("drivers/hwmon/coretemp.c", '#define DRVNAME "coretemp"\n'),
            ("drivers/acpi/acpi_video.c", '#define ACPI_VIDEO_HID "LNXVIDEO"\n'),
        ):
            (self.srcdir / rel).parent.mkdir(parents=True, exist_ok=True)
            (self.srcdir / rel).write_text(text)
        self.write(
            "sys/bus/pci/devices/0000:00:02.0/modalias", "pci:v00008086d0000191Dsv000015D9sd00000884bc03sc80i00\n"
        )
        self.write(
            "sys/bus/pci/devices/0000:00:16.0/modalias", "pci:v00008086d0000A13Asv000015D9sd00000884bc07sc80i00\n"
        )
        self.write(
            "sys/bus/pci/devices/0000:00:14.2/modalias", "pci:v00008086d0000A131sv000015D9sd00000884bc11sc80i00\n"
        )
        self.write("sys/bus/platform/devices/coretemp.0/modalias", "platform:coretemp\n")
        self.write("sys/bus/acpi/devices/LNXVIDEO:00/modalias", "acpi:LNXVIDEO:\n")
        # Ids that no source names stay unsupported.
        self.write(
            "sys/bus/pci/devices/0000:00:1f.2/modalias", "pci:v00008086d0000A121sv000015D9sd00000884bc05sc80i00\n"
        )
        self.write("sys/bus/acpi/devices/PNP0C04:00/modalias", "acpi:PNP0C04:\n")
        self.write("sys/bus/platform/devices/no-widget/modalias", "platform:no-widget\n")

        raw = discover(Host(self.root), self.srcdir)
        unsupported = [ev for kind, value, ev in raw if (kind, value) == ("notice", "unsupported")]
        unresolved = [ev for kind, value, ev in raw if (kind, value) == ("notice", "unresolved-alias")]
        for ident in ("191D", "A13A", "A131", "platform:coretemp", "LNXVIDEO"):
            self.assertFalse(any(ident in ev for ev in unsupported), ident)
            self.assertTrue(any(ident in ev and "appears in the target sources" in ev for ev in unresolved), ident)
        for ident in ("A121", "PNP0C04", "platform:no-widget"):
            self.assertTrue(any(ident in ev for ev in unsupported), ident)


if __name__ == "__main__":
    unittest.main()
