#!/usr/bin/env python3
"""Tune a Linux kernel configuration against a target tree and verify olddefconfig."""

import bz2
import contextlib
import json
import lzma
import os
import platform
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import tomllib
import zlib
from collections import defaultdict, deque
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any, Literal, NotRequired, TypedDict, get_args, get_origin, get_type_hints

# Initramfs compression, boot images and root device coverage

FORMATS = ("gzip", "bzip2", "lzma", "xz", "lzo", "lz4", "zstd")
MAX_IMAGE = 128 * 1024 * 1024
MAX_EXPANDED = 256 * 1024 * 1024
MAX_MEMBERS = 256

# Root device coverage: generator module that assembles/opens each block layer
# of the root device, and the kernel symbols the layer needs (y or m is enough,
# the initramfs loads modules). Levels follow md/level in sysfs.
ROOT_LAYER_MODULES = {
    "md": "ugrd.fs.mdraid",
    "lvm": "ugrd.fs.lvm",
    "crypt": "ugrd.crypto.cryptsetup",
}
ROOT_LAYER_AUTODETECT = {
    "md": "autodetect_raid",
    "lvm": "autodetect_lvm",
    "crypt": "autodetect_luks",
}
ROOT_LAYER_KCONFIG = {
    "md": ("BLK_DEV_MD",),
    "lvm": ("BLK_DEV_DM",),
    "crypt": ("BLK_DEV_DM", "DM_CRYPT"),
    "verity": ("BLK_DEV_DM", "DM_VERITY"),
    "integrity": ("BLK_DEV_DM", "DM_INTEGRITY"),
    "dm": ("BLK_DEV_DM",),
}
RAID_LEVEL_KCONFIG = {
    "raid0": "MD_RAID0",
    "raid1": "MD_RAID1",
    "raid10": "MD_RAID10",
    "raid4": "MD_RAID456",
    "raid5": "MD_RAID456",
    "raid6": "MD_RAID456",
    "linear": "MD_LINEAR",
}
MAX_LAYER_DEPTH = 8


def dm_layer(uuid):
    """Key of ROOT_LAYER_KCONFIG for a dm/uuid: its prefix names the tool that made the target."""
    if uuid.startswith("CRYPT-VERITY-"):
        return "verity"
    # An authenticated LUKS2 volume lies on an integrity device of its own, NAME_dif.
    if uuid.startswith("CRYPT-INTEGRITY-") or (uuid.startswith("CRYPT-SUBDEV-") and uuid.endswith("_dif")):
        return "integrity"
    return "lvm" if uuid.startswith("LVM-") else "crypt" if uuid.startswith("CRYPT-") else "dm"


# grub-mkconfig writes one of these for every kernel; the initrd line of the
# running kernel's entry tells which files GRUB loads.
GRUB_CONFIGS = ("boot/grub/grub.cfg", "boot/grub2/grub.cfg")
GRUB_LINUX = ("linux", "linux16", "linuxefi")
GRUB_INITRD = ("initrd", "initrd16", "initrdefi")
# The early loader looks for these paths in the initrd (arch/x86/kernel/cpu/microcode).
MICROCODE_FILES = {
    "kernel/x86/microcode/GenuineIntel.bin": "intel-ucode/",
    "kernel/x86/microcode/AuthenticAMD.bin": "amd-ucode/",
}


class Unknown(ValueError):
    """Insufficient evidence, distinct from a known incompatible image."""


def issue(status, message, *, root=False):
    """A problem of the initramfs. `root` marks one about reaching the root device, not about its compression."""
    return {"status": status, "message": message, "root": root}


def shell_literals(path, keys):
    """Accept literal assignments only. Shell expressions are never evaluated."""
    result = {}
    for number, line in enumerate(Path(path).read_text(errors="replace").splitlines(), 1):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if re.match(r"(?:source|\.)\s", stripped):
            raise Unknown(f"{path}:{number}: sourced configuration cannot be resolved safely")
        match = re.match(r"(?:export\s+)?([A-Za-z_][A-Za-z_0-9]*)=(.*)$", stripped)
        if not match:
            raise Unknown(f"{path}:{number}: shell commands/control flow cannot be resolved safely")
        if match[1] not in keys:
            if any(re.search(r"\b" + re.escape(key) + r"\s*=", stripped) for key in keys):
                raise Unknown(f"{path}:{number}: nonliteral assignment")
            continue
        raw = match[2]
        if match[1] == "GK_SHARE" and raw.strip() == '"${GK_SHARE:-/usr/share/genkernel}"':
            result[match[1]] = os.environ.get("GK_SHARE") or "/usr/share/genkernel"
            continue
        if any(char in raw for char in ("$", "`", ";", "\\")):
            raise Unknown(f"{path}:{number}: dynamic assignment for {match[1]}")
        words = shlex.split(raw, comments=True)
        if len(words) != 1:
            raise Unknown(f"{path}:{number}: ambiguous assignment for {match[1]}")
        result[match[1]] = words[0]
    return result


def normalize_format(value):
    if value is False or str(value).lower() in ("false", "no", "none"):
        return "none"
    if value is True or str(value).lower() == "true":
        return "xz"
    value = str(value).lower()
    return {"lzop": "lzo", "gz": "gzip", "bz2": "bzip2", "zst": "zstd"}.get(value, value)


def scan_cpio(data, offset, names):
    """Skip a newc/crc archive using lengths, never search for magic in contents.

    The member names are appended to ``names``.
    """
    start = offset
    for _ in range(1_000_000):
        header = data[offset : offset + 110]
        if len(header) != 110 or header[:6] not in (b"070701", b"070702"):
            raise ValueError("invalid/truncated CPIO header")
        try:
            fields = [int(header[i : i + 8], 16) for i in range(6, 110, 8)]
        except ValueError as exc:
            raise ValueError("invalid CPIO length") from exc
        size, namesize = fields[6], fields[11]
        if not 1 <= namesize <= 4096:
            raise ValueError("invalid CPIO filename size")
        name_end = offset + 110 + namesize
        name = data[offset + 110 : name_end]
        if len(name) != namesize or not name.endswith(b"\0"):
            raise ValueError("truncated CPIO filename")
        payload = start + ((name_end - start + 3) & ~3)
        if payload + size > len(data):
            raise ValueError("truncated CPIO payload")
        offset = start + ((payload + size - start + 3) & ~3)
        if name == b"TRAILER!!!\0":
            if size:
                raise ValueError("invalid CPIO trailer")
            return offset
        names.append(name[:-1].decode(errors="replace").removeprefix("./"))
        if offset == len(data):  # A trailer is optional in the kernel format.
            return offset
    raise Unknown("CPIO entry limit exceeded")


def zstd_frame_end(data, start):
    """Locate a standard ZSTD frame without allocating its expanded contents."""
    pos = start + 4
    if pos >= len(data):
        raise ValueError("truncated ZSTD header")
    descriptor = data[pos]
    pos += 1
    if descriptor & 0x18:
        raise ValueError("reserved ZSTD frame bits")
    single = bool(descriptor & 0x20)
    pos += 0 if single else 1  # window descriptor
    dictionary_bytes = (0, 1, 2, 4)[descriptor & 3]
    if pos + dictionary_bytes > len(data):
        raise ValueError("truncated ZSTD dictionary ID")
    if int.from_bytes(data[pos : pos + dictionary_bytes], "little"):
        raise ValueError("ZSTD external dictionaries are not supported for initramfs")
    pos += dictionary_bytes
    flag = descriptor >> 6
    pos += (1 if single else 0) if flag == 0 else (2, 4, 8)[flag - 1]
    while True:
        if pos + 3 > len(data):
            raise ValueError("truncated ZSTD block header")
        block = int.from_bytes(data[pos : pos + 3], "little")
        pos += 3
        kind, size = (block >> 1) & 3, block >> 3
        if kind == 3 or size > 128 * 1024:
            raise ValueError("invalid ZSTD block")
        pos += 1 if kind == 1 else size
        if pos > len(data):
            raise ValueError("truncated ZSTD block")
        if block & 1:
            pos += 4 if descriptor & 4 else 0
            if pos > len(data):
                raise ValueError("truncated ZSTD checksum")
            return pos


def lz4_frame_end(data, start):
    """Kernel legacy framing: size-prefixed blocks, EOF or zero terminator."""
    pos, blocks = start + 4, 0
    limit = (8 << 20) + (8 << 20) // 255 + 16
    while pos < len(data):
        if len(data) - pos < 4:
            if not any(data[pos:]):
                break
            raise ValueError("truncated legacy LZ4 block size")
        size = int.from_bytes(data[pos : pos + 4], "little")
        if not size:
            break
        pos += 4
        if size == 0x184C2102:  # concatenated legacy frame, accepted by Linux
            continue
        if size > limit or pos + size > len(data):
            raise ValueError("invalid/truncated legacy LZ4 block")
        blocks += 1
        pos += size
    if not blocks:
        raise ValueError("legacy LZ4 image has no blocks")
    return pos


def lzo_frame_end(data, start):
    """Parse the lzop framing/checksum layout accepted by decompress_unlzo.c."""
    pos = start + 9

    def take(count):
        nonlocal pos
        if pos + count > len(data):
            raise ValueError("truncated LZO frame")
        value = data[pos : pos + count]
        pos += count
        return value

    version = int.from_bytes(take(2), "big")
    take(4)  # library / extraction versions
    if take(1)[0] not in (1, 2, 3):
        raise ValueError("unsupported LZO method")
    if version >= 0x0940:
        take(1)  # level
    flags = int.from_bytes(take(4), "big")
    if flags & (0x800 | 0x40 | 0x2 | 0x200) or (flags & 0x101) not in (1, 0x100):
        raise ValueError("LZO flags/checksum layout unsupported by the kernel initramfs decoder")
    take(8 + (4 if version >= 0x0940 else 0))  # mode, mtime
    take(take(1)[0] + 4)  # filename and header checksum
    while True:
        expanded = int.from_bytes(take(4), "big")
        if expanded == 0:
            return pos
        size = int.from_bytes(take(4), "big")
        if expanded > 256 * 1024 or not 0 < size <= expanded:
            raise ValueError("invalid LZO block size")
        take(4)  # exactly one decompressed block checksum, as in Linux
        take(size)


def padding_end(data, start):
    match = re.compile(rb"[^\x00]").search(data, start)
    return match.start() if match else len(data)


def inspect_image(path):
    path = Path(path)
    if not path.is_file():
        raise Unknown(f"image is not a regular file: {path}")
    with path.open("rb") as stream:
        data = stream.read(MAX_IMAGE + 1)
    if len(data) > MAX_IMAGE:
        raise Unknown("image exceeds 128 MiB inspection limit")
    offset, expanded = 0, 0
    members: list[dict[str, Any]] = []
    names: list[str] = []
    while offset < len(data):
        if len(members) >= MAX_MEMBERS:
            raise Unknown("image member limit exceeded")
        if data[offset] == 0:
            offset = padding_end(data, offset)
            continue
        start = offset
        head = data[offset : offset + 16]
        member: dict[str, Any] = {"offset": offset}
        if head.startswith((b"070701", b"070702")):
            member["format"] = "none"
            offset = scan_cpio(data, offset, names)
        elif head.startswith(b"\x28\xb5\x2f\xfd"):
            member.update(format="zstd", validation="framing only; payload/checksum not verified")
            offset = zstd_frame_end(data, offset)
        elif head.startswith(b"\x04\x22\x4d\x18"):
            raise ValueError("modern LZ4 frame: the kernel initramfs decoder requires legacy LZ4")
        elif head.startswith(b"\x02\x21\x4c\x18"):
            member.update(format="lz4", validation="legacy framing only; payload not verified")
            offset = lz4_frame_end(data, offset)
        elif head.startswith(b"\x89LZO\x00\x0d\x0a\x1a\x0a"):
            member.update(format="lzo", validation="framing only; payload/checksums not verified")
            offset = lzo_frame_end(data, offset)
        else:
            # The lzma, zlib and bz2 decompressors share decompress(), eof and
            # unused_data, but no base class.
            decoder: Any
            if head.startswith(b"\xfd7zXZ\x00"):
                if len(head) < 12 or head[6] != 0 or head[7] not in (0, 1):
                    raise ValueError("XZ requires CRC32 or no integrity check; CRC64/SHA256 are unsupported")
                kind, decoder = (
                    "xz",
                    lzma.LZMADecompressor(format=lzma.FORMAT_XZ, memlimit=MAX_EXPANDED),
                )
                member["check"] = "CRC32" if head[7] == 1 else "none"
            elif head.startswith(b"\x1f\x8b"):
                kind, decoder = "gzip", zlib.decompressobj(31)
            elif head.startswith(b"BZh"):
                kind, decoder = "bzip2", bz2.BZ2Decompressor()
            elif len(head) >= 13 and head[0] == 0x5D:
                kind, decoder = (
                    "lzma",
                    lzma.LZMADecompressor(format=lzma.FORMAT_ALONE, memlimit=MAX_EXPANDED),
                )
            else:
                raise Unknown(f"unrecognized image member at offset {offset} (UKI/wrappers are not supported)")
            member["format"] = kind
            try:
                output = decoder.decompress(data[offset:], MAX_EXPANDED - expanded + 1)
            except (lzma.LZMAError, zlib.error, OSError, EOFError) as exc:
                raise ValueError(f"invalid {kind} stream: {exc}") from exc
            expanded += len(output)
            if expanded > MAX_EXPANDED:
                raise Unknown("image exceeds 256 MiB expanded inspection limit")
            if not decoder.eof:
                raise ValueError(f"truncated {kind} stream")
            offset = len(data) - len(decoder.unused_data)
            # A compressed member may contain several uncompressed CPIO archives.
            pos = 0
            while pos < len(output):
                pos = padding_end(output, pos) if output[pos] == 0 else scan_cpio(output, pos, names)
            member["validation"] = "decompression and CPIO framing"
        if offset <= start:
            raise ValueError("invalid image boundary")
        members.append(member)
    if not members:
        raise ValueError("empty initramfs image")
    microcode = sorted(MICROCODE_FILES[name] for name in set(names) if name in MICROCODE_FILES)
    return {"path": str(path), "members": members, "microcode": microcode}


def cpu_microcode_name(root):
    """The firmware file the early loader looks up for the boot CPU, if known."""
    try:
        text = (Path(root) / "proc/cpuinfo").read_text(errors="replace")
    except OSError:
        return None
    fields: dict[str, str] = {}
    for line in text.splitlines():
        key, sep, value = line.partition(":")
        if not sep:
            if fields:
                break
            continue
        fields.setdefault(key.strip(), value.strip())
    try:
        family, model, stepping = (int(fields[key]) for key in ("cpu family", "model", "stepping"))
    except (KeyError, ValueError):
        return None
    vendor = fields.get("vendor_id")
    if vendor == "GenuineIntel":
        return f"intel-ucode/{family:02x}-{model:02x}-{stepping:02x}"
    if vendor == "AuthenticAMD":
        return "amd-ucode/microcode_amd.bin" if family < 0x15 else f"amd-ucode/microcode_amd_fam{family:02x}h.bin"
    return None


def _grub_path(word):
    """Drop a GRUB device prefix such as (hd0,msdos1)."""
    return re.sub(r"^\([^)]*\)", "", word)


def bootloader_images(root):
    """Initrd files GRUB loads with the running kernel, except that kernel's own.

    grub-mkconfig puts the early images it finds next to the kernels
    (intel-uc.img, amd-uc.img, early_ucode.cpio...) on the initrd line of every
    entry, so the next kernel receives them too. An image named after the running
    release is that kernel's initramfs, which the generator checks cover.
    Returns (paths on the host, notes).
    """
    root = Path(root)
    try:
        words = (root / "proc/cmdline").read_text(errors="replace").split()
        release = (root / "proc/sys/kernel/osrelease").read_text().strip()
    except OSError:
        return [], []
    kernel = next(
        (_grub_path(w.split("=", 1)[1]) for w in words if w.startswith("BOOT_IMAGE=")),
        "",
    )
    if not kernel:
        return [], []
    for name in GRUB_CONFIGS:
        try:
            lines = (root / name).read_text(errors="replace").splitlines()
        except OSError:
            continue
        files: list[str] | None = None
        for line in lines:
            parts = line.split()
            if not parts:
                continue
            if parts[0] in GRUB_LINUX:
                if files is not None:
                    break
                if len(parts) > 1 and _grub_path(parts[1]) == kernel:
                    files = []
            elif files is not None and parts[0] in GRUB_INITRD:
                files.extend(_grub_path(part) for part in parts[1:])
            elif files is not None and parts[0] == "}":
                break
        if files is None:
            continue
        paths, notes = [], []
        for file in files:
            if release and release in Path(file).name:
                notes.append(f"{file} is the initramfs of {release}; the new kernel gets its own")
                continue
            # GRUB paths start at the root of the partition that holds /boot.
            candidates = (root / file.lstrip("/"), root / "boot" / file.lstrip("/"))
            host = next((path for path in candidates if path.is_file()), None)
            if host is None:
                notes.append(f"{file}, listed in /{name}, was not found")
            else:
                paths.append(host)
        return paths, notes
    return [], []


def ugrd_capabilities(command):
    """Inspect the builder's interpreter, without importing/running ugrd."""
    launcher = Path(command).resolve()
    if launcher.name.startswith("python-exec"):
        candidates = list(Path("/usr/lib/python-exec").glob("python*/ugrd"))
        if len(candidates) != 1:
            raise Unknown("cannot resolve ugrd's python-exec interpreter unambiguously")
        launcher = candidates[0]
    with launcher.open("rb") as stream:
        first = stream.readline(512).decode(errors="replace").strip()
    if not first.startswith("#!"):
        raise Unknown("ugrd launcher has no Python shebang")
    args = shlex.split(first[2:])
    if args and Path(args[0]).name == "env":
        args = args[1:]
    if len(args) != 1 or not re.fullmatch(r"python(?:3(?:\.\d+)?)?", Path(args[0]).name):
        raise Unknown("ugrd interpreter could not be determined")
    interpreter = shutil.which(args[0])
    if not interpreter:
        raise Unknown("ugrd Python interpreter is unavailable")
    probe = """import importlib.metadata as m, importlib, json
from pathlib import Path
import tomllib
d=m.distribution("ugrd")
defaults=tomllib.loads(Path(d.locate_file("ugrd/fs/cpio.toml")).read_text())
def usable(name):
    try:
        return callable(getattr(importlib.import_module(name), "compress", None))
    except ImportError:
        return False
print(json.dumps({"version":d.version,"default":defaults.get("cpio_compression"),
                  "xz":usable("lzma"),"zstd":usable("zstandard")}))"""
    result = subprocess.run(
        [interpreter, "-B", "-c", probe],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    if result.returncode:
        raise Unknown("cannot inspect ugrd metadata/dependencies in its interpreter")
    return json.loads(result.stdout)


class InitramfsEvidence(TypedDict):
    generator: str
    source: str
    version: str
    config: NotRequired[str]
    compression: str | None
    required_formats: list[str]
    dynamic_formats: list[str]
    needs_initrd: bool
    issues: list[dict[str, str | bool]]
    notes: list[str]
    images: list[dict[str, Any]]
    root: dict[str, Any] | None
    cpu_microcode: NotRequired[str | None]


class Inspector:
    def __init__(self, root, which=shutil.which, probe=ugrd_capabilities):
        self.root, self.which, self.probe = Path(root), which, probe

    def path(self, name):
        return self.root / name.lstrip("/")

    def generator(self, requested):
        if requested != "auto":
            return requested, "explicit selection"
        # kernel-install's /etc file replaces the vendor file, rather than
        # being overlaid on it. Do not infer usage from leftover builder config.
        for name in ("/etc/kernel/install.conf", "/usr/lib/kernel/install.conf"):
            path = self.path(name)
            if path.exists():
                setting = shell_literals(path, {"initrd_generator"}).get("initrd_generator")
                if setting:
                    return setting, str(path)
                break
        available = [name for name in ("genkernel", "ugrd") if self.which(name)]
        if len(available) == 1:
            return available[0], "only installed supported generator (inferred)"
        raise Unknown("no unambiguous generator; select --initramfs-generator explicitly")

    def discover(
        self,
        generator="auto",
        config="",
        image="",
        compression="auto",
        boot_images=False,
    ) -> InitramfsEvidence:
        result: InitramfsEvidence = {
            "generator": generator,
            "source": "",
            "version": "unknown",
            "compression": None,
            "required_formats": [],
            "dynamic_formats": [],
            "needs_initrd": bool(image),
            "issues": [],
            "notes": [],
            "images": [],
            "root": None,
        }
        try:
            selected, source = self.generator(generator)
            result["generator"] = selected
            result["source"] = source
            if selected == "none":
                if config or compression != "auto":
                    raise Unknown("producer config/compression requires a generator")
            elif selected not in ("genkernel", "ugrd"):
                raise Unknown(f"unsupported configured generator: {selected}")
            else:
                result["needs_initrd"] = True
                command = self.which(selected)
                if not command:
                    raise Unknown(f"configured generator is not installed: {selected}")
                if selected == "ugrd":
                    self.ugrd(result, command, config, compression)
                else:
                    self.genkernel(result, config, compression)
        except (Unknown, OSError, ValueError, subprocess.SubprocessError) as exc:
            result["issues"].append(issue("unknown", str(exc)))
        detected = result["compression"]
        if detected is not None and detected in FORMATS:
            result["required_formats"].append(detected)
        images = [(image, "supplied image")] if image else []
        if boot_images:
            # The bootloader passes these to every kernel, alongside any initramfs.
            paths, notes = bootloader_images(self.root)
            images += [(path, "loaded by GRUB with the running kernel") for path in paths]
            result["notes"].extend(notes)
            if paths:
                result["needs_initrd"] = True
                result["cpu_microcode"] = cpu_microcode_name(self.root)
        for path, origin in images:
            try:
                inspected = inspect_image(path)
                inspected["origin"] = origin
                result["images"].append(inspected)
                result["required_formats"].extend(m["format"] for m in inspected["members"] if m["format"] != "none")
            except Unknown as exc:
                result["issues"].append(issue("unknown", f"{path}: {exc}"))
            except (OSError, ValueError) as exc:
                result["issues"].append(issue("incompatible", f"{path}: {exc}"))
        result["required_formats"] = sorted(set(result["required_formats"]))
        return result

    def ugrd(self, result, command, config, compression):
        caps = self.probe(command)
        result["version"] = caps["version"]
        # Capabilities below are verified for ugrd 2.x/PyCPIO's xz/zstd writer.
        if not caps["version"].startswith("2."):
            raise Unknown(f"ugrd {caps['version']}: compression adapter supports 2.x; inspect image explicitly")
        path = Path(config) if config else self.path("/etc/ugrd/config.toml")
        settings = {}
        if path.exists():
            settings = tomllib.loads(path.read_text())
        elif config:
            raise Unknown(f"missing ugrd configuration: {path}")
        if any(key in settings for key in ("imports", "custom_parameters", "module_path")):
            raise Unknown("custom ugrd build hooks/parameters require manual compression verification")
        result["config"] = str(path)
        self.root_coverage(result, "ugrd", settings)
        value = settings.get("cpio_compression", caps["default"])
        if compression != "auto":
            value = compression
            result["notes"].append("Producer CLI compression override supplied; builder configuration was not edited")
        value = normalize_format(value)
        if value not in ("none", "xz", "zstd"):
            result["issues"].append(issue("incompatible", f"ugrd/PyCPIO does not support {value}"))
            return
        result["compression"] = value
        if value != "none" and not caps[value]:
            library = "zstandard" if value == "zstd" else "lzma"
            result["issues"].append(
                issue("incompatible", f"ugrd Python lacks {library}; a compressor executable is not sufficient")
            )

    def genkernel(self, result, config, compression):
        share = self.path("/usr/share/genkernel")
        keys = {
            "COMPRESS_INITRD",
            "COMPRESS_INITRD_TYPE",
            "INTEGRATED_INITRAMFS",
            "GK_SHARE",
        }
        table = share / "defaults/compression_methods.sh"
        if not table.is_file():
            raise Unknown("genkernel compression capability table is unavailable")
        table_text = table.read_text()
        table_keys = set(re.findall(r"^(GKICM_\w+)\s*=", table_text, re.MULTILINE))
        methods = shell_literals(table, table_keys)
        defaults_path = share / "defaults/config.sh"
        defaults = shell_literals(defaults_path, {"DEFAULT_COMPRESS_INITRD", "DEFAULT_COMPRESS_INITRD_TYPE"})
        path = Path(config) if config else self.path("/etc/genkernel.conf")
        settings = shell_literals(path, keys | table_keys) if path.exists() else {}
        if config and not path.exists():
            raise Unknown(f"missing genkernel configuration: {path}")
        if "GK_SHARE" in settings and settings["GK_SHARE"] != "/usr/share/genkernel":
            raise Unknown("custom GK_SHARE requires explicit capability verification")
        methods.update({k: v for k, v in settings.items() if k in table_keys})
        result["config"] = str(path)
        self.root_coverage(result, "genkernel", settings)
        # Version is informational; actual capabilities come from installed tables.
        for version_file in (share / "genkernel.sh", share / "genkernel"):
            if version_file.is_file():
                match = re.search(
                    r'^GK_V=[\'"]?([0-9][\w.+-]*)',
                    version_file.read_text(),
                    re.MULTILINE,
                )
                if match:
                    result["version"] = match[1]
        if settings.get("INTEGRATED_INITRAMFS", "no").lower() not in (
            "no",
            "false",
            "0",
        ):
            raise Unknown("integrated genkernel initramfs needs CONFIG_INITRAMFS_SOURCE/COMPRESSION review")
        enabled = settings.get("COMPRESS_INITRD", defaults.get("DEFAULT_COMPRESS_INITRD", ""))
        if enabled.lower() not in ("yes", "true", "1", "no", "false", "0"):
            raise Unknown("cannot resolve genkernel COMPRESS_INITRD")
        value = settings.get("COMPRESS_INITRD_TYPE", defaults.get("DEFAULT_COMPRESS_INITRD_TYPE", ""))
        value = normalize_format(value) if enabled.lower() in ("yes", "true", "1") else "none"
        if compression != "auto":
            value = compression
            result["notes"].append("Producer CLI compression override supplied; builder configuration was not edited")
        result["compression"] = value
        if value == "none":
            return
        supported, available = set(), set()
        for key, name in methods.items():
            if not key.endswith("_KOPTNAME"):
                continue
            fmt = normalize_format(name)
            command = shlex.split(methods.get(key.removesuffix("_KOPTNAME") + "_CMD", ""))
            if fmt not in FORMATS or not command:
                continue
            supported.add(fmt)
            if not self.which(command[0]):
                continue
            if fmt == "xz" and not any(
                arg in ("--check=crc32", "--check=none", "-Ccrc32", "-Cnone") for arg in command
            ):
                if value in (fmt, "best", "fastest"):
                    raise Unknown("genkernel XZ command does not explicitly use CRC32/none")
                continue
            if fmt == "lz4" and "-l" not in command:
                if value in (fmt, "best", "fastest"):
                    raise Unknown("genkernel LZ4 command does not explicitly select legacy framing (-l)")
                continue
            available.add(fmt)
        if value in ("best", "fastest"):
            result["dynamic_formats"] = sorted(available)
            result["notes"].append(
                f"{value}: genkernel selects among installed compressors whose RD_* is enabled in the final config"
            )
            if not available:
                result["issues"].append(issue("incompatible", "no available genkernel compressors"))
        elif value not in supported or value not in available:
            result["issues"].append(issue("incompatible", f"genkernel compressor unsupported or unavailable: {value}"))

    # Root device coverage. Everything is read through self.path() from
    # /proc and /sys; no blkid/mdadm/lvm subprocess is run.

    def read_attr(self, path):
        try:
            return path.read_text().strip()
        except OSError:
            return ""

    def root_source(self, result):
        """Root mount source from mountinfo, or None (with a note) when it is not a block device."""
        mountinfo = self.path("/proc/self/mountinfo")
        if not mountinfo.is_file():
            result["notes"].append("Root coverage not checked: /proc/self/mountinfo is unavailable")
            return None
        source = None
        # A mount point can have any bytes in its name.
        for line in mountinfo.read_text(errors="replace").splitlines():
            fields, separator, tail = line.partition(" - ")
            fields, tail = fields.split(), tail.split()
            if separator and len(fields) >= 5 and fields[4] == "/" and len(tail) >= 2:
                source = tail[1]  # last record wins, like the kernel's view of /
        if source is None:
            result["notes"].append("Root coverage not checked: no / mount in /proc/self/mountinfo")
            return None
        if not source.startswith("/dev/"):
            result["notes"].append(
                f"Root coverage not checked: root source {source} is not a single block device (btrfs multi-device, zfs, nfs, rootfs)"
            )
            return None
        return source

    def block_name(self, source):
        """sysfs block name for a /dev path, or None when it cannot be mapped (e.g. /dev/root)."""
        relative = source.removeprefix("/dev/")
        if relative.startswith("mapper/"):
            wanted = relative.removeprefix("mapper/")
            for entry in sorted(self.path("/sys/class/block").glob("dm-*/dm/name")):
                if self.read_attr(entry) == wanted:
                    return entry.parent.parent.name
            return None
        node = self.path(source)
        if node.is_symlink():  # /dev/md/NAME, /dev/disk/by-*/...
            return os.path.basename(os.readlink(node)) or None
        if "/" in relative or relative == "root":
            # /dev/root cannot be mapped without the device number; documented limitation.
            return None
        return relative

    def block_layers(self, name, depth=0, visited=None):
        """Ordered layers of a block device, top-down, following sysfs slaves/ and partition parents."""
        visited = set() if visited is None else visited
        if depth > MAX_LAYER_DEPTH or name in visited:
            return []
        visited.add(name)
        device = self.path("/sys/class/block") / name
        if not device.is_dir():
            return []
        layers = []
        if (device / "md").is_dir():
            layers.append(
                {
                    "type": "md",
                    "name": name,
                    "level": self.read_attr(device / "md/level"),
                    "metadata": self.read_attr(device / "md/metadata_version"),
                    "uuid": self.read_attr(device / "md/uuid"),
                }
            )
        elif (device / "dm/uuid").is_file():
            kind = dm_layer(self.read_attr(device / "dm/uuid"))
            layers.append({"type": kind, "name": self.read_attr(device / "dm/name") or name})
        elif (device / "partition").is_file():
            parent = device.resolve().parent.name
            return layers + self.block_layers(parent, depth + 1, visited)
        slaves = device / "slaves"
        if slaves.is_dir():
            for slave in sorted(slaves.iterdir()):
                layers.extend(self.block_layers(slave.name, depth + 1, visited))
        return layers

    def other_md_arrays(self, exclude):
        """Active md arrays (md/level set) that are not part of the root device chain."""
        return [
            device.name
            for device in sorted(self.path("/sys/class/block").glob("md*"))
            if device.name not in exclude and (device / "md").is_dir() and self.read_attr(device / "md/level")
        ]

    def mdadm_conf_lists(self, uuid, settings):
        """Whether the initramfs mdadm.conf will name the root array (ugrd copies the host file)."""
        for copy in settings.get("copies", {}).values():
            if isinstance(copy, dict) and copy.get("destination") == "/etc/mdadm.conf":
                return True
        wanted = re.sub(r"[^0-9a-f]", "", uuid.lower())  # sysfs prints %pU (dashes), mdadm uses colons
        if not wanted:
            return False
        conf = self.path("/etc/mdadm.conf")
        if not conf.is_file():
            return False
        for line in conf.read_text(errors="replace").splitlines():
            if re.match(r"\s*ARRAY\b", line):
                for match in re.finditer(r"\bUUID=([0-9a-fA-F:-]+)", line):
                    if re.sub(r"[^0-9a-f]", "", match[1].lower()) == wanted:
                        return True
        return False

    def root_coverage(self, result, generator, settings):
        source = self.root_source(result)
        if source is None:
            return
        name = self.block_name(source)
        if name is None:
            result["notes"].append(f"Root coverage not checked: {source} could not be mapped to a sysfs block device")
            return
        layers = self.block_layers(name)
        md_layers = [layer for layer in layers if layer["type"] == "md"]
        root = {
            "source": source,
            "layers": layers,
            "modules": {},
            "mdadm_conf": "n/a",
            "other_md": self.other_md_arrays({layer["name"] for layer in md_layers}) if md_layers else [],
        }
        result["root"] = root
        if generator != "ugrd":
            if layers:
                result["notes"].append(
                    f"Root coverage is informational for genkernel: root {source} is {describe_layers(layers)}; "
                    "make sure the matching --mdadm/--lvm/--luks options are used"
                )
            return
        modules = settings.get("modules", [])
        modules = [modules] if isinstance(modules, str) else list(modules)
        config = result.get("config", "/etc/ugrd/config.toml")
        reason = (
            "ugrd 2.x's virtual-block autodetection is written for device-mapper nodes; a root "
            "mounted directly from /dev/mdN stops at 'No device mapper name found' and never reaches "
            "the check that would enable the module, so the initramfs ships without its tools"
            if layers and layers[0]["type"] == "md"
            else "ugrd only adds it through device-mapper autodetection of the root, which this configuration turns off"
        )
        # On a device-mapper root, ugrd 2.x's _autodetect_dm follows the slaves
        # recursively and enables the module of every LVM2_member, linux_raid_member
        # and crypto_LUKS layer it meets (an LV on md gets ugrd.fs.lvm and
        # ugrd.fs.mdraid). hostonly, autodetect_dm or the layer's switch set to
        # false turns that off; a root mounted from /dev/mdN is not covered (above).
        dm_root = (
            bool(layers)
            and layers[0]["type"] != "md"
            and all(settings.get(key, True) is not False for key in ("hostonly", "autodetect_dm"))
        )
        for layer in layers:
            module = ROOT_LAYER_MODULES.get(layer["type"])
            if not module:
                continue
            switch = ROOT_LAYER_AUTODETECT[layer["type"]]
            if module in modules:
                root["modules"][module] = "listed"
            elif dm_root and settings.get(switch, True) is not False:
                root["modules"][module] = "autodetected"
                result["issues"].append(
                    issue(
                        "warning",
                        f"ugrd root coverage: {module} is not listed in modules of {config}; ugrd 2.x adds it through device-mapper autodetection of the root ({switch}), listing it keeps the image independent of that detection",
                    )
                )
            else:
                root["modules"][module] = "missing"
                result["issues"].append(
                    issue(
                        "incompatible",
                        f"ugrd root coverage: {module} is not listed in modules of {config}; {reason}",
                        root=True,
                    )
                )
        if md_layers and root["other_md"]:
            covered = self.mdadm_conf_lists(md_layers[0]["uuid"], settings)
            root["mdadm_conf"] = "covered" if covered else "not covered"
            if not covered:
                result["issues"].append(
                    issue(
                        "warning",
                        f"other md arrays present ({', '.join(root['other_md'])}); /etc/mdadm.conf (copied by ugrd.fs.mdraid) has no ARRAY entry for the root array, so mdadm --assemble --scan depends on scanning every member at boot (a slow USB member can leave another array half assembled)",
                    )
                )


def describe_layers(layers):
    """`lvm vg-root on crypt cryptroot on md raid1`; `plain partition` when there is no layer."""
    parts = []
    for layer in layers:
        if layer["type"] == "md":
            text = f"md {layer['level'] or 'unknown level'}"
            if layer.get("metadata"):
                text += f", metadata {layer['metadata']}"
            parts.append(text)
        else:
            parts.append(f"{layer['type']} {layer['name']}")
    return " on ".join(parts) or "plain partition"


def evaluate(evidence, values):
    issues = list(evidence["issues"])
    if evidence["needs_initrd"] and values.get("BLK_DEV_INITRD") != "y":
        issues.append(issue("incompatible", "CONFIG_BLK_DEV_INITRD must be y"))
    issues.extend(
        issue("incompatible", f"CONFIG_RD_{fmt.upper()} must be built in (=y)")
        for fmt in evidence["required_formats"]
        if values.get("RD_" + fmt.upper()) != "y"
    )
    # Built-in microcode wins: the early loader reads the initrd only when
    # EXTRA_FIRMWARE has no blob for the CPU (get_microcode_blob, find_blobs_in_containers).
    blob = evidence.get("cpu_microcode")
    if blob and blob in values.get("EXTRA_FIRMWARE", "").strip('"').split():
        issues.extend(
            issue(
                "warning",
                f"CONFIG_EXTRA_FIRMWARE builds in {blob}: the kernel uses it and ignores the microcode in "
                f"{image['path']}, so a microcode update needs a kernel rebuild",
            )
            for image in evidence["images"]
            if any(blob.startswith(prefix) for prefix in image.get("microcode", ()))
        )
    candidates = [fmt for fmt in evidence["dynamic_formats"] if values.get("RD_" + fmt.upper()) == "y"]
    if evidence["dynamic_formats"] and not candidates:
        issues.append(
            issue(
                "incompatible",
                "genkernel best/fastest has no compressor with a built-in decoder; choose a format explicitly",
            )
        )
    root = evidence.get("root") or {}
    for layer in root.get("layers", []):
        symbols = list(ROOT_LAYER_KCONFIG.get(layer["type"], ()))
        if layer["type"] == "md" and layer.get("level") in RAID_LEVEL_KCONFIG:
            symbols.append(RAID_LEVEL_KCONFIG[layer["level"]])
        detail = layer.get("level") or layer.get("name") or layer["type"]
        issues.extend(
            issue("incompatible", f"CONFIG_{symbol} must be y or m for the root device ({root['source']} {detail})")
            for symbol in symbols
            if values.get(symbol) not in ("y", "m")
        )
    status = "compatible" if evidence["needs_initrd"] else "not checked"
    blocking = blocking_issues(issues)
    if blocking:
        status = "incompatible" if any(i["status"] == "incompatible" for i in blocking) else "unknown"
    return {
        **evidence,
        "status": status,
        "issues": issues,
        "eligible_formats": candidates,
    }


def blocking_issues(issues):
    """Warnings are reported but never fail validation or strict mode."""
    return [found for found in issues if found["status"] != "warning"]


def render(result, values):
    print(f"Initramfs compression: {result['status']}")
    print(f"  Generator: {result['generator']} {result['version']} ({result['source']})")
    print(f"  Producer format: {result['compression'] or 'unknown'}")
    root = result.get("root")
    if root:
        print(f"  Root device: {root['source']} ({describe_layers(root['layers'])})")
        for module, state in root["modules"].items():
            print(f"    {module}: {state}")
        if root["other_md"]:
            print(f"    Other md arrays: {', '.join(root['other_md'])} (mdadm.conf: {root['mdadm_conf']})")
    for image in result["images"]:
        extra = (
            f"; early microcode: {', '.join(p.rstrip('/') for p in image['microcode'])}"
            if image.get("microcode")
            else ""
        )
        print(f"  Image: {image['path']} ({image.get('origin', 'supplied image')}{extra})")
        for member in image["members"]:
            print(
                f"    offset={member['offset']} format={member['format']} {member.get('check', '')} {member.get('validation', '')}"
            )
    if result["eligible_formats"]:
        print("  Eligible genkernel formats: " + ", ".join(result["eligible_formats"]))
    for prefix, title in (
        ("KERNEL_", "Kernel image"),
        ("RD_", "Initramfs decoders"),
        ("MODULE_COMPRESS_", "Modules"),
        ("FW_LOADER_COMPRESS_", "Firmware decoders"),
    ):
        formats = [fmt for fmt in FORMATS if values.get(prefix + fmt.upper()) == "y"]
        print(f"  {title}: {', '.join(formats) or 'none selected'}")
    for found in result["issues"]:
        print(f"  {found['status']}: {found['message']}")
    for note in result["notes"]:
        print("  Note: " + note)
    print("  Scope: compression compatibility; no builder was run and bootability is not certified.")


# Host inventory and driver resolution


class Host:
    def __init__(self, root):
        self.root = Path(root).resolve()

    def path(self, name):
        # Captured sysfs can contain absolute /sys links. Resolve them inside
        # the capture, never against the build host's live /sys.
        pending = deque(Path(name).parts)
        parts: list[str] = []
        links = 0
        while pending:
            part = pending.popleft()
            if part in ("/", ".", ""):
                continue
            if part == "..":
                if parts:
                    parts.pop()
                continue
            candidate = self.root.joinpath(*parts, part)
            if candidate.is_symlink():
                links += 1
                if links > 40:
                    raise OSError("sysfs symlink loop")
                target = Path(os.readlink(candidate))
                if target.is_absolute():
                    parts = []
                    if target.is_relative_to(self.root):
                        target = target.relative_to(self.root)
                pending.extendleft(reversed(target.parts))
            else:
                parts.append(part)
        return self.root.joinpath(*parts)

    def read(self, name):
        try:
            return self.path(name).read_text(errors="replace").strip()
        except OSError:
            return ""

    def children(self, name):
        try:
            return sorted(p.name for p in self.path(name).iterdir())
        except OSError:
            return []

    def link_name(self, name):
        try:
            # A driver/module link itself is evidence even in a partial capture.
            parent, base = name.rsplit("/", 1)
            return Path(os.readlink(self.path(parent) / base)).name
        except OSError:
            return ""


class Aliases:
    def __init__(self, host):
        self.patterns = defaultdict(list)
        self.builtin = set()
        release = host.read("/proc/sys/kernel/osrelease")
        if not release and host.root == Path("/"):
            release = os.uname().release
        if not re.fullmatch(r"[A-Za-z0-9_.+~-]+", release):
            return
        directory = f"/lib/modules/{release}"
        for line in host.read(directory + "/modules.alias").splitlines():
            fields = line.split()
            if len(fields) == 3 and fields[0] == "alias":
                self.add(fields[1], fields[2])
        for entry in host.read(directory + "/modules.builtin").splitlines():
            self.builtin.add(Path(entry).name.removesuffix(".ko").replace("-", "_"))
        # modules.builtin.modinfo uses NUL-separated module.field=value records.
        for entry in host.read(directory + "/modules.builtin.modinfo").split("\0"):
            if ".alias=" in entry:
                module, pattern = entry.split(".alias=", 1)
                self.builtin.add(module.replace("-", "_"))
                self.add(pattern, module)

    def add(self, pattern, module):
        if re.fullmatch(r"[A-Za-z0-9_-]+", module):
            prefix = pattern.split(":", 1)[0]
            key = prefix if re.fullmatch(r"[A-Za-z0-9_]+", prefix) else "*"
            self.patterns[key].append((pattern, module.replace("-", "_")))

    def match(self, modalias):
        patterns = self.patterns[modalias.split(":", 1)[0]] + self.patterns["*"]
        return {module for pattern, module in patterns if fnmatchcase(modalias, pattern)}


BUS_PARENTS = {
    "pci": ("PCI",),
    "pci_express": ("PCI", "PCIEPORTBUS"),
    "usb": ("USB_SUPPORT", "USB"),
    # A SCSI device needs no host adapter menu: AHCI, USB storage and NVMe are
    # outside SCSI_LOWLEVEL. driver_parents() adds it for drivers inside that menu.
    "scsi": ("BLOCK", "SCSI"),
    "ata": ("BLOCK", "SCSI", "ATA"),
    "nvme": ("BLOCK",),
    "i2c": ("I2C",),
    "i3c": ("I3C",),
    "spi": ("SPI",),
    "hid": ("INPUT", "HID"),
    "serio": ("INPUT", "SERIO"),
    "hdaudio": ("SOUND", "SND", "SND_HDA"),
    "mdio_bus": ("NET", "NETDEVICES", "PHYLIB"),
    "wmi": ("ACPI", "ACPI_WMI"),
    "vmbus": ("HYPERV",),
    "virtio": ("VIRTIO_MENU",),
    "mmc": ("MMC",),
    "thunderbolt": ("USB4",),
    "firewire": ("FIREWIRE",),
}
CLASS_PARENTS = {
    "block": ("BLOCK",),
    "net": ("NET", "NETDEVICES"),
    "input": ("INPUT",),
    "sound": ("SOUND", "SND"),
    "drm": ("DRM",),
    "hwmon": ("HWMON",),
    "watchdog": ("WATCHDOG",),
    "rtc": ("RTC_CLASS",),
    "tpm": ("TCG_TPM",),
    "gpio": ("GPIOLIB",),
    "pwm": ("PWM",),
    "bluetooth": ("BT",),
    "ieee80211": ("WIRELESS", "WLAN", "CFG80211"),
    "infiniband": ("INFINIBAND",),
    "dma": ("DMADEVICES",),
    "powercap": ("POWERCAP",),
    "thermal": ("THERMAL",),
    "video4linux": ("MEDIA_SUPPORT", "VIDEO_DEV"),
    "leds": ("NEW_LEDS", "LEDS_CLASS"),
    "nvme": ("BLOCK",),
    "ptp": ("PTP_1588_CLOCK",),
}

PCI_CLASS_AHCI = "0x010601"
PCI_DRIVERS = {
    "0x010802": ("BLOCK", "BLK_DEV_NVME"),
    PCI_CLASS_AHCI: ("BLOCK", "SCSI", "ATA", "SATA_AHCI"),
    "0x040300": ("SOUND", "SND", "SND_HDA_INTEL"),
    "0x040380": ("SOUND", "SND", "SND_HDA_INTEL"),
    "0x080500": ("MMC", "MMC_SDHCI", "MMC_SDHCI_PCI", "MMC_BLOCK"),
    "0x080501": ("MMC", "MMC_SDHCI", "MMC_SDHCI_PCI", "MMC_BLOCK"),
    "0x0c0010": ("FIREWIRE", "FIREWIRE_OHCI"),
    "0x0c0300": ("USB_SUPPORT", "USB", "USB_UHCI_HCD"),
    "0x0c0310": ("USB_SUPPORT", "USB", "USB_OHCI_HCD", "USB_OHCI_HCD_PCI"),
    "0x0c0320": ("USB_SUPPORT", "USB", "USB_EHCI_HCD", "USB_EHCI_PCI"),
    "0x0c0330": ("USB_SUPPORT", "USB", "USB_XHCI_HCD", "USB_XHCI_PCI"),
    "0x0c0340": ("USB4",),
}

# PCI Express port service drivers live in drivers/pci/pcie/ under object names
# (pme.o, bwctrl.o, aer.o, dpc.o) that do not match their runtime driver names.
PCIE_SERVICE_DRIVERS = {
    "pcie_pme": ("PCIEPORTBUS", "PCIE_PME"),
    "aer": ("PCIEPORTBUS", "PCIEAER"),
    "dpc": ("PCIEPORTBUS", "PCIE_DPC"),
    "pciehp": ("PCIEPORTBUS", "HOTPLUG_PCI", "HOTPLUG_PCI_PCIE"),
    "pcie_bwctrl": ("PCIEPORTBUS",),
}

# Always-built framework drivers with no standalone module Kconfig option. "dummy" is the one of the I2C core, which
# reserves the extra addresses of a chip; the module of that name is a network driver.
CORE_BUILTIN_DRIVERS = frozenset({"alarmtimer", "dummy", "faux_driver"})

# Structural ACPI firmware containers/resources that never bind a standalone driver.
STRUCTURAL_ACPI_IDS = frozenset(
    {
        "ACPI0010",
        "LNXSYSTM",
        "LNXSYBUS",
        "LNXPOWER",
        "PNP0000",
        "PNP0100",
        "PNP0103",
        "PNP0200",
        "PNP0A03",
        "PNP0A05",
        "PNP0A06",
        "PNP0A08",
        "PNP0C01",
        "PNP0C02",
        "PNP0C0F",
    }
)

# Well-known I2C memory/SPD sensors instantiated by i2c-smbus even when their
# driver is absent from the running kernel.
I2C_KNOWN_DRIVERS = {
    "spd5118": (("I2C", "HWMON"), ("SENSORS_SPD5118",)),
    "jc42": (("I2C", "HWMON"), ("SENSORS_JC42",)),
    "ee1004": (("I2C",), ("EEPROM_EE1004",)),
}

# Standard ACPI platform devices that may remain unbound or map to short
# generic module names (ac, battery, button, fan, thermal).
ACPI_KNOWN_DRIVERS = {
    "ACPI0003": (("ACPI",), ("ACPI_AC",)),
    "PNP0C0A": (("ACPI",), ("ACPI_BATTERY",)),
    "PNP0C0B": (("ACPI", "THERMAL"), ("ACPI_FAN",)),
    "PNP0C0C": (("ACPI", "INPUT"), ("ACPI_BUTTON",)),
    "PNP0C0D": (("ACPI", "INPUT"), ("ACPI_BUTTON",)),
    "PNP0C0E": (("ACPI", "INPUT"), ("ACPI_BUTTON",)),
    "LNXPWRBN": (("ACPI", "INPUT"), ("ACPI_BUTTON",)),
    "LNXSLPBN": (("ACPI", "INPUT"), ("ACPI_BUTTON",)),
    "LNXTHERM": (("ACPI", "ACPI_PROCESSOR", "THERMAL"), ("ACPI_THERMAL",)),
    # arch/x86 registers a "pcspkr" platform device on every boot. PNP0800 is
    # the firmware node that actually describes a PC speaker.
    "PNP0800": (("INPUT",), ("INPUT_PCSPKR",)),
}

# Platform devices created on every boot, independent of the hardware.
SYNTHETIC_PLATFORM_DEVICES = frozenset({"pcspkr"})

# WMI objects that describe the firmware, not a device: wmi-bmof exports the
# Binary MOF, the description of the WMI interfaces, for writing drivers.
FIRMWARE_DATA_WMI_GUIDS = frozenset({"05901221-D566-11D1-B2F0-00A0C9062910"})

# Local and network filesystems detected from /proc/self/mountinfo.
LOCAL_FS_KCONFIG = {
    "ext2": ("EXT4_FS", "EXT4_USE_FOR_EXT2"),
    "ext3": ("EXT4_FS",),
    "ext4": ("EXT4_FS",),
    "xfs": ("XFS_FS",),
    "btrfs": ("BTRFS_FS",),
    "f2fs": ("F2FS_FS",),
    "vfat": ("VFAT_FS",),
    "jfs": ("JFS_FS",),
}
SECONDARY_FS_KCONFIG = {
    "exfat": ((), ("EXFAT_FS",)),
    "ntfs3": ((), ("NTFS3_FS",)),
    "iso9660": ((), ("ISO9660_FS",)),
    "udf": ((), ("UDF_FS",)),
    "squashfs": ((), ("SQUASHFS",)),
    "erofs": ((), ("EROFS_FS",)),
    "overlay": ((), ("OVERLAY_FS",)),
    "fuse": ((), ("FUSE_FS",)),
    "fuseblk": ((), ("FUSE_FS",)),
    "nfs": (("NETWORK_FILESYSTEMS",), ("NFS_FS",)),
    "nfs4": (("NETWORK_FILESYSTEMS",), ("NFS_FS", "NFS_V4")),
    "cifs": (("NETWORK_FILESYSTEMS",), ("CIFS",)),
    "smb3": (("NETWORK_FILESYSTEMS",), ("CIFS",)),
    "ceph": (("NETWORK_FILESYSTEMS",), ("CEPH_FS",)),
}
# How the dm/name of an internal LVM volume ends; LVM reserves these parts. The dm/uuid does not tell them apart: it ends
# in -real for the origin of a cache or a snapshot and for an image of a RAID volume.
LVM_ROLE_KCONFIG = (
    (r"_(?:tdata|tmeta)", "DM_THIN_PROVISIONING", "thin"),
    (r"_corig", "DM_CACHE", "cache"),
    (r"_wcorig", "DM_WRITECACHE", "writecache"),
    (r"_vdata", "DM_VDO", "VDO"),
    (r"_(?:rimage|rmeta)_\d+", "DM_RAID", "RAID"),
    (r"_(?:iorig|imeta)", "DM_INTEGRITY", "integrity"),
    (r"_(?:mimage_\d+|mlog)", "DM_MIRROR", "mirror"),
)
BOOT_MOUNTPOINTS = frozenset({"/", "/boot", "/efi", "/boot/efi"})

# The /sys/class/dmi/id fields that DMI_MATCH() tables compare.
DMI_ID_FIELDS = (
    "sys_vendor",
    "product_name",
    "product_version",
    "product_family",
    "product_sku",
    "board_vendor",
    "board_name",
    "board_version",
    "bios_vendor",
    "bios_version",
    "chassis_vendor",
    "chassis_type",
)

GENERIC_DMI_BOARDS = frozenset(
    {
        "default string",
        "to be filled by o.e.m.",
        "system product name",
        "base board product name",
        "none",
        "n/a",
        "not applicable",
        "not specified",
        "unknown",
        "standard pc",
    }
)

PCI_MODALIAS = re.compile(r"pci:v([0-9A-Fa-f]{8})d([0-9A-Fa-f]{8}).*")
USB_MODALIAS = re.compile(r"usb:v([0-9A-Fa-f]{4})p([0-9A-Fa-f]{4}).*")
I2C_NAME = re.compile(r"[A-Za-z0-9_.-]{2,32}")
WMI_GUID = re.compile(r"[0-9A-Fa-f]{8}-(?:[0-9A-Fa-f]{4}-){3}[0-9A-Fa-f]{12}")


def acpi_ids(modalias):
    """The hardware ids of an acpi: modalias that a driver's table could name."""
    return [
        part
        for part in modalias.removeprefix("acpi:").split(":")
        if part not in STRUCTURAL_ACPI_IDS and re.fullmatch(r"[A-Za-z0-9_]{4,16}", part)
    ]


# Object list of an obj-$(CONFIG_SYMBOL) rule, once its line is joined and without comments.
KBUILD_OBJECTS = re.compile(r"^obj-\$\(CONFIG_([A-Za-z0-9_]+)\)\s*[-+?:]?=\s*(.+)$")


def kbuild_lines(file):
    """Rules of a Kbuild file, without comments or continuations."""
    for raw in file.read_text(errors="replace").replace("\\\n", " ").splitlines():
        line = raw.split("#", 1)[0].strip()
        if line:
            yield line


def directory_rules(directory):
    """Rules of the Kbuild and the Makefile of a directory that may lack either."""
    for name in ("Kbuild", "Makefile"):
        with contextlib.suppress(OSError):
            yield from kbuild_lines(directory / name)


def local_objects(items):
    """The .o files of a rule that are built in its own directory."""
    return [item for item in items.split() if item.endswith(".o") and "/" not in item]


SOURCE_SCAN_DIRS = {
    "acpi": (
        "drivers/i2c",
        "drivers/gpio",
        "drivers/hwmon",
        "drivers/pinctrl",
        "drivers/platform/x86",
        "drivers/thermal",
        "drivers/hid",
        "drivers/char/tpm",
        "drivers/spi",
        "drivers/input",
        "drivers/tty",
    ),
    "i2c": (
        "drivers/hwmon",
        "drivers/i2c",
        "drivers/rtc",
        "drivers/misc/eeprom",
        "drivers/nvmem",  # The I2C EEPROM drivers moved here in Linux 7.3.
        "drivers/char/tpm",
        "drivers/input",
    ),
    "wmi": (
        "drivers/platform/x86",
        "drivers/hwmon",
    ),
    "dmi_hwmon": ("drivers/hwmon",),
    "platform": (
        "drivers/gpio",
        "drivers/input",
        "drivers/platform",
        "drivers/power",
        "drivers/rtc",
    ),
}


class SourceResolver:
    """Resolve unbound ACPI/I2C/WMI/DMI hardware against target kernel sources."""

    def __init__(self, kernel_srcdir):
        self.root = Path(kernel_srcdir)
        self._dir_files = {}
        self._kbuild_cache = {}
        self._wmi_sources = {}

    def _iter_c_files(self, rel_dirs):
        for rel_dir in rel_dirs:
            cached = self._dir_files.get(rel_dir)
            if cached is None:
                directory = self.root / rel_dir
                cached = []
                if directory.is_dir():
                    for cfile in sorted(directory.rglob("*.c")):
                        # A built tree leaves *.mod.c next to the sources. Those
                        # generated aliases are not part of the target Kbuild map.
                        if cfile.name.endswith(".mod.c"):
                            continue
                        try:
                            cached.append((cfile, cfile.read_text(errors="replace")))
                        except OSError:
                            continue
                self._dir_files[rel_dir] = cached
            yield from cached

    def _kbuild_map(self, directory):
        cached = self._kbuild_cache.get(directory)
        if cached is not None:
            return cached
        direct_objs = set()
        comp_sources = defaultdict(set)
        for line in directory_rules(directory):
            if m := KBUILD_OBJECTS.match(line):
                direct_objs.update(local_objects(m[2]))
            elif m := re.match(r"^([A-Za-z0-9_-]+)-(?:y|objs|\$\(CONFIG_[A-Za-z0-9_]+\))\s*[-+?:]?=\s*(.+)$", line):
                for item in local_objects(m[2]):
                    comp_sources[item].add(m[1])
        comp_map = {src: {t for t in targets if f"{t}.o" in direct_objs} for src, targets in comp_sources.items()}
        cached = (direct_objs, comp_map)
        self._kbuild_cache[directory] = cached
        return cached

    def _modules_for_source(self, cfile):
        direct_objs, comp_map = self._kbuild_map(cfile.parent)
        obj = f"{cfile.stem}.o"
        if obj in direct_objs:
            return {cfile.stem.replace("-", "_")}
        return {t.replace("-", "_") for t in comp_map.get(obj, ())}

    def match_modalias(self, modalias):
        if modalias.startswith("acpi:"):
            for ident in acpi_ids(modalias):
                needle = f'"{ident}"'
                modules = set()
                for cfile, text in self._iter_c_files(SOURCE_SCAN_DIRS["acpi"]):
                    if needle in text and "acpi_device_id" in text and "MODULE_DEVICE_TABLE" in text:
                        modules.update(self._modules_for_source(cfile))
                if modules:
                    return sorted(modules)
            return []
        if modalias.startswith("i2c:"):
            ident = modalias[4:]
            if not I2C_NAME.fullmatch(ident):
                return []
            pattern = re.compile(rf'\{{\s*(?:\.name\s*=\s*)?"{re.escape(ident)}"\s*[,}}]')
            modules = set()
            for cfile, text in self._iter_c_files(SOURCE_SCAN_DIRS["i2c"]):
                if "i2c_device_id" in text and "MODULE_DEVICE_TABLE" in text and pattern.search(text):
                    modules.update(self._modules_for_source(cfile))
            return sorted(modules)
        if modalias.startswith("wmi:"):
            guid = modalias[4:]
            if not WMI_GUID.fullmatch(guid):
                return []
            pattern = re.compile(rf'"{re.escape(guid)}"', re.IGNORECASE)
            modules = set()
            for cfile, text in self._iter_c_files(SOURCE_SCAN_DIRS["wmi"]):
                if any(marker in text for marker in ("wmi_device_id", "wmi_driver", "MODULE_ALIAS")) and pattern.search(
                    text
                ):
                    for module in self._modules_for_source(cfile):
                        modules.add(module)
                        self._wmi_sources.setdefault(module, text)
            return sorted(modules)
        return []

    def wmi_dmi_rejection(self, module, identity):
        """Name the DMI table that makes a matched WMI driver reject this host.

        A vendor publishes the same WMI GUID on every board, and some drivers
        bound to it return -ENODEV unless the board is in their DMI table
        (asus_wmi_sensors). An entry counts as matching when each of its
        strings occurs in some DMI field, as DMI_MATCH compares substrings.
        Anything that cannot be read that way keeps the driver.
        """
        text = self._wmi_sources.get(module, "")
        gate = re.search(
            r"if\s*\(\s*!\s*dmi_(?:check_system|first_match)\s*\(\s*(\w+)\s*\)\s*\)\s*"
            r"return\s+-ENODEV\b",
            text,
        )
        values = [value for value in identity if value]
        if not gate or not values:
            return ""
        table = re.search(
            rf"\bdmi_system_id\s+{re.escape(gate.group(1))}\s*\[\s*\]\s*=\s*\{{(.*?)\n\}};",
            text,
            re.DOTALL,
        )
        if not table:
            return ""
        # .ident is a label for the log messages; dmi_check_system does not compare it.
        body = re.sub(
            r"/\*.*?\*/|//[^\n]*|^\s*#[^\n]*|\.ident\s*=\s*\"[^\"]*\"",
            "",
            table.group(1),
            flags=re.DOTALL | re.MULTILINE,
        )
        for entry in _top_level_items(body):
            strings = re.findall(r'"((?:[^"\\]|\\.)*)"', entry)
            if not strings:
                if re.sub(r"[{}\s]", "", entry):
                    return ""
                continue
            if all(any(string in value for value in values) for string in strings):
                return ""
        return gate.group(1)

    def match_platform(self, name):
        """Return (module, source) pairs for a platform: modalias name."""
        if not re.fullmatch(r"[A-Za-z0-9_.-]{2,64}", name):
            return []
        alias = f'MODULE_ALIAS("platform:{name}")'
        id_pattern = re.compile(rf'\.name\s*=\s*"{re.escape(name)}"')
        found: dict[str, Path] = {}
        for cfile, text in self._iter_c_files(SOURCE_SCAN_DIRS["platform"]):
            if "MODULE_DEVICE_TABLE" not in text and "MODULE_ALIAS" not in text:
                continue
            matched = alias in text
            if not matched and "platform_device_id" in text and "MODULE_DEVICE_TABLE" in text:
                matched = id_pattern.search(text) is not None
                if not matched:
                    # { .name = DRV_NAME } with #define DRV_NAME "cros-ec-debugfs".
                    for macro, value in re.findall(r'#define\s+([A-Za-z0-9_]+)\s+"([^"]*)"', text):
                        if value == name and re.search(rf"\.name\s*=\s*{re.escape(macro)}\b", text):
                            matched = True
                            break
            if not matched:
                continue
            for module in self._modules_for_source(cfile):
                found.setdefault(module, cfile)
        return sorted(found.items())

    def autoload_block(self, cfile, module):
        """Return why a matched module must not be enabled automatically.

        ``debug-only`` drivers depend on DEBUG_FS. ``not-x86`` drivers depend
        on !X86, so an x86 host cannot bind them even when firmware publishes
        the device.
        """
        symbol = ""
        for line in directory_rules(cfile.parent):
            match = KBUILD_OBJECTS.match(line)
            if match and any(Path(item).stem.replace("-", "_") == module for item in local_objects(match[2])):
                symbol = match[1]
        if not symbol:
            return ""
        for directory in (cfile.parent, cfile.parent.parent):
            kconfig = directory / "Kconfig"
            try:
                text = kconfig.read_text(errors="replace")
            except OSError:
                continue
            match = re.search(
                rf"^config {re.escape(symbol)}\b\n(.*?)(?=^config |\Z)",
                text,
                re.MULTILINE | re.DOTALL,
            )
            if not match:
                continue
            head = re.split(r"\n\s*help\b", match.group(1), maxsplit=1)[0]
            depends = "\n".join(line for line in head.splitlines() if re.match(r"\s*(depends on|select)\b", line))
            if re.search(r"\bDEBUG_FS\b", depends):
                return "debug-only"
            if re.search(r"!X86\b", depends):
                return "not-x86"
        return ""

    def apd_x86_ids(self):
        """ACPI IDs turned into platform devices by CONFIG_X86_AMD_PLATFORM_DEVICE."""
        path = self.root / "drivers/acpi/acpi_apd.c"
        try:
            text = path.read_text(errors="replace")
        except OSError:
            return set()
        # The x86 ids are not in the first ifdef: clock helpers and the device
        # table are separate CONFIG_X86_AMD_PLATFORM_DEVICE blocks, and an
        # outer `#if defined(... || ARM64)` must not pull in the ARM ids.
        ids = set()
        depth = 0
        capture = None
        chunk: list[str] = []
        for line in text.splitlines():
            stripped = line.strip()
            if stripped.startswith("#if"):
                depth += 1
                if capture is None and re.fullmatch(r"#ifdef CONFIG_X86_AMD_PLATFORM_DEVICE", stripped):
                    capture = depth
                    chunk = []
                continue
            if stripped.startswith("#endif"):
                if capture == depth:
                    ids.update(re.findall(r'"([A-Z0-9]{4,16})"', "\n".join(chunk)))
                    capture = None
                depth = max(0, depth - 1)
                continue
            if capture is not None:
                chunk.append(line)
        return ids

    def match_bus_ids(self, modaliases):
        """Classify PCI and USB ids against drivers/ and sound/.

        Returns modalias -> ("matched", [modules]), ("unsupported", []) when
        no table contains the id, or ("unmapped", []) when a table mentions it
        but Kbuild does not name a module.
        """
        queries = []
        for modalias in modaliases:
            if match := PCI_MODALIAS.fullmatch(modalias):
                vendor, device = int(match[1], 16), int(match[2], 16)
                pattern = re.compile(rf"0x{vendor:04x}\s*,\s*0x{device:04x}\b", re.IGNORECASE)
                queries.append((modalias, "pci", pattern, False))
            elif match := USB_MODALIAS.fullmatch(modalias):
                vendor, product = int(match[1], 16), int(match[2], 16)
                pattern = re.compile(rf"0x{vendor:04x}\s*,\s*0x{product:04x}\b", re.IGNORECASE)
                interface = re.search(r"ic([0-9A-Fa-f]{2})", modalias)
                billboard = bool(interface and int(interface.group(1), 16) == 0x11)
                queries.append((modalias, "usb", pattern, billboard))
        found: dict[str, set[str]] = {modalias: set() for modalias, *_rest in queries}
        saw = {modalias: False for modalias, *_rest in queries}
        if queries:
            for top in ("drivers", "sound"):
                root = self.root / top
                if not root.is_dir():
                    continue
                for cfile in root.rglob("*.c"):
                    if cfile.name.endswith(".mod.c") or "tests" in cfile.relative_to(root).parts:
                        continue
                    try:
                        text = cfile.read_text(errors="replace")
                    except OSError:
                        continue
                    has_pci = "pci_device_id" in text
                    has_usb = "usb_device_id" in text
                    if not has_pci and not has_usb:
                        continue
                    modules = None
                    for modalias, kind, pattern, billboard in queries:
                        if kind == "pci" and not has_pci:
                            continue
                        if kind == "usb" and not has_usb:
                            continue
                        hit = pattern.search(text) is not None
                        if kind == "usb" and billboard and "USB_CLASS_BILLBOARD" in text:
                            hit = True
                        if not hit:
                            continue
                        saw[modalias] = True
                        if modules is None:
                            modules = self._modules_for_source(cfile)
                        found[modalias].update(modules)
        classified = {}
        for modalias, *_rest in queries:
            if found[modalias]:
                classified[modalias] = ("matched", sorted(found[modalias]))
            elif saw[modalias]:
                classified[modalias] = ("unmapped", [])
            else:
                classified[modalias] = ("unsupported", [])
        return classified

    def mentioned_ids(self, modaliases):
        """Return the modaliases whose id occurs anywhere in the target sources.

        Device tables often name their ids through header macros, enums or
        PCI_VDEVICE(VENDOR, id), or sit outside the directories scanned above,
        so a missing table entry does not prove the kernel lacks a driver.
        Firmware and platform ids are searched as quoted strings and PCI or USB
        ids as their 16-bit device or product number. When grep fails, every id
        it searched counts as mentioned.
        """
        exact, folded = defaultdict(set), defaultdict(set)
        numbers = defaultdict(set)
        for modalias in modaliases:
            kind, _, rest = modalias.partition(":")
            if kind == "acpi":
                for ident in acpi_ids(modalias):
                    exact[f'"{ident}"'].add(modalias)
            elif kind in {"i2c", "platform"}:
                exact[f'"{rest}"'].add(modalias)
            elif kind == "wmi":
                folded[f'"{rest.lower()}"'].add(modalias)
            else:
                match = PCI_MODALIAS.fullmatch(modalias) or USB_MODALIAS.fullmatch(modalias)
                if match:
                    numbers[f"0x{int(match[2], 16):04x}"].add(modalias)
        searches = []
        if exact:
            searches.append((["-F", *(arg for needle in exact for arg in ("-e", needle))], exact))
        if folded:
            searches.append(
                (
                    ["-i", "-F", *(arg for needle in folded for arg in ("-e", needle))],
                    folded,
                )
            )
        if numbers:
            alternatives = "|".join(number[2:] for number in numbers)
            searches.append((["-i", "-E", "-e", rf"\b0x({alternatives})\b"], numbers))
        dirs = [name for name in ("arch", "drivers", "include", "net", "sound") if (self.root / name).is_dir()]
        found: set[str] = set()
        if not dirs:
            return found
        for args, needles in searches:
            try:
                result = subprocess.run(
                    [
                        "grep",
                        "-r",
                        "-h",
                        "-o",
                        "--include=*.c",
                        "--include=*.h",
                        *args,
                        "--",
                        *dirs,
                    ],
                    cwd=self.root,
                    capture_output=True,
                    text=True,
                    errors="replace",
                    check=False,
                )
            except OSError:
                result = None
            if result is None or result.returncode not in (0, 1):
                found.update(modalias for owners in needles.values() for modalias in owners)
                continue
            lower = needles is not exact
            for hit in set(result.stdout.splitlines()):
                found.update(needles.get(hit.lower() if lower else hit, ()))
        return found

    def match_dmi_hwmon(self, board_name):
        board_name = board_name.strip()
        if len(board_name) < 4 or board_name.lower() in GENERIC_DMI_BOARDS:
            return []
        needle = f'"{board_name}"'
        modules = set()
        for cfile, text in self._iter_c_files(SOURCE_SCAN_DIRS["dmi_hwmon"]):
            if "DMI_BOARD_NAME" in text and needle in text:
                modules.update(self._modules_for_source(cfile))
        return sorted(modules)


def _serial_driver_names_pci_id(kernel_srcdir, device_id):
    """Whether a UART driver names this PCI device id, literally or by a pci_ids.h
    macro; None when the target sources cannot answer."""
    root = Path(kernel_srcdir)
    serial = root / "drivers/tty/serial"
    try:
        ids = (root / "include/linux/pci_ids.h").read_text(errors="replace")
        sources = [
            path for path in serial.rglob("*") if path.suffix in (".c", ".h") and not path.name.endswith(".mod.c")
        ]
    except OSError:
        return None
    if not sources:
        return None
    number = rf"0x0*{device_id:x}\b"
    names = re.findall(rf"^#define[ \t]+(\w+)[ \t]+{number}", ids, re.MULTILINE | re.IGNORECASE)
    alternatives = [number] + [rf"{name}\b" for name in names]
    pattern = re.compile(rf"\b(?:{'|'.join(alternatives)})", re.IGNORECASE)
    try:
        return any(pattern.search(path.read_text(errors="replace")) for path in sources)
    except OSError:
        return None


def serial_ports(host, kernel_srcdir):
    """Detect native UARTs; USB serial and virtual terminals are separate stacks."""
    try:
        cmdline = host.path("/proc/cmdline").read_text(errors="replace")
        consoles = host.path("/proc/consoles").read_text().splitlines()
        for arg in cmdline.split():
            key, _, value = arg.partition("=")
            if key in {"earlycon", "earlyprintk", "kgdboc", "kgdboc_earlycon"}:
                return "on", f"kernel command line: {arg}"
            if key == "console" and value and not re.fullmatch(r"tty\d+(?:,.*)?|(?:tty)?null", value):
                return "on", f"kernel command line: {arg}"
        if not consoles:
            return "unknown", "active console inventory unavailable"
        for line in consoles:
            fields = line.split()
            if not fields:
                return "unknown", "incomplete active console inventory"
            if not re.fullmatch(r"tty\d+|ttynull", fields[0]):
                return "on", f"active console: {fields[0]}"

        ttys = list(host.path("/sys/class/tty").iterdir())
        if not ttys:
            return "unknown", "TTY inventory unavailable"
        for tty in ttys:
            name = tty.name
            if re.fullmatch(r"tty\d+|tty|console|ptmx|ttynull|tty(?:USB|ACM)\d+", name):
                continue
            # 8250 registers empty slots too; PORT_UNKNOWN (0) is not a UART.
            if re.fullmatch(r"ttyS\d+", name) and host.read(f"/sys/class/tty/{name}/type") == "0":
                continue
            return "on", f"registered non-USB tty: {name}"
        serial = host.read("/proc/tty/driver/serial")
        if re.search(r"\buart:(?!unknown\b)\S+", serial):
            return "on", "UART in /proc/tty/driver/serial"
        if host.children("/sys/bus/serial/devices"):
            return "on", "registered serdev device"

        tables = {p.name for p in host.path("/sys/firmware/acpi/tables").iterdir()}
        if tables & {"SPCR", "DBG2"}:
            return "on", "ACPI serial console/debug table"
        if "DSDT" not in tables or host.path("/sys/firmware/devicetree/base").exists():
            return "unknown", "native UART pruning requires an ACPI platform"
        cpuinfo = host.path("/proc/cpuinfo").read_text()
        identity = " ".join(
            host.path(f"/sys/class/dmi/id/{name}").read_text() for name in ("sys_vendor", "product_name")
        )
        if (
            not cpuinfo.strip()
            or not identity.strip()
            or re.search(r"\bhypervisor\b", cpuinfo)
            or re.search(r"QEMU|KVM|VMware|Virtual|Xen|Bochs|bhyve", identity, re.IGNORECASE)
            or host.read("/sys/hypervisor/type")
        ):
            return "unknown", "virtual machine or incomplete platform identity"

        for device in host.path("/sys/bus/pci/devices").iterdir():
            pci_class = host.path(f"/sys/bus/pci/devices/{device.name}/class").read_text().strip()
            if not re.fullmatch(r"0x[0-9a-fA-F]{6}", pci_class):
                return "unknown", "incomplete PCI class inventory"
            base, subclass = int(pci_class[2:4], 16), int(pci_class[4:6], 16)
            if base != 0x07:
                continue
            # 8250_pci binds serial, multiport serial and modem controllers by class
            # alone. The other subclasses (Intel MEI is 0x0780) are UARTs only when
            # a serial driver lists their device id.
            if subclass in (0x00, 0x02, 0x03):
                return "on", f"PCI serial controller: {device.name}"
            device_id = host.path(f"/sys/bus/pci/devices/{device.name}/device").read_text().strip()
            if not re.fullmatch(r"0x[0-9a-fA-F]{4}", device_id):
                return "unknown", "incomplete PCI device inventory"
            named = _serial_driver_names_pci_id(kernel_srcdir, int(device_id, 16))
            if named is None:
                return "unknown", "target UART source identifiers unavailable"
            if named:
                return (
                    "on",
                    f"PCI communication controller named by a serial driver: {device.name}",
                )

        # Use the target kernel's identifiers, including unbound PNP/ACPI UARTs.
        # Looking only at loaded modules would miss hardware disabled in .config.
        sources = list((Path(kernel_srcdir) / "drivers/tty/serial").rglob("*.c"))
        ids = {identifier for source in sources for identifier in re.findall(r'"([A-Z0-9]{7,8})"', source.read_text())}
        if not {"PNP0500", "PNP0501"} <= ids:
            return "unknown", "target UART source identifiers unavailable"
        for device in host.path("/sys/bus/pnp/devices").iterdir():
            identifiers = host.path(f"/sys/bus/pnp/devices/{device.name}/id").read_text().split()
            if not identifiers:
                return "unknown", "incomplete PNP inventory"
            if ids.intersection(identifiers):
                return "on", f"PNP UART: {device.name}"
        acpi = list(host.path("/sys/bus/acpi/devices").iterdir())
        if not acpi:
            return "unknown", "ACPI device inventory unavailable"
        for device in acpi:
            identifiers = {
                device.name.split(":")[0],
                *host.read(f"/sys/bus/acpi/devices/{device.name}/modalias").split(":"),
            }
            if not ids.intersection(identifiers):
                continue
            status = host.read(f"/sys/bus/acpi/devices/{device.name}/status")
            # Only _STA=0 establishes that the firmware has disabled this UART.
            if status != "0":
                return "on", f"ACPI UART: {device.name} (status={status or 'unknown'})"
        return (
            "off",
            "no native UART in tty, PCI, PNP or ACPI; USB serial support retained",
        )
    except (OSError, ValueError) as error:
        return "unknown", f"incomplete UART inventory: {error}"


# SMBIOS record types, and the values this script compares in them (DSP0134).
SMBIOS_MEMORY_ARRAY = 16
SMBIOS_MEMORY_DEVICE = 17
SMBIOS_IPMI = 38
SMBIOS_END = 127
ARRAY_USE_SYSTEM = 3
ARRAY_ECC_NONE = 3
ARRAY_ECC_SINGLE_OR_MULTI_BIT = (5, 6)
IPMI_SYSTEM_INTERFACES = (1, 2, 3)  # KCS, SMIC, BT
IPMI_INTERFACE_SSIF = 4


def smbios_records(table):
    handles = set()
    offset = 0
    while offset < len(table):
        if len(table) - offset < 4:
            raise ValueError("truncated SMBIOS header")
        kind, length = table[offset : offset + 2]
        end = table.find(b"\0\0", offset + length)
        if length < 4 or offset + length > len(table) or end < 0:
            raise ValueError("incomplete SMBIOS record")
        record = table[offset : offset + length]
        handle = int.from_bytes(record[2:4], "little")
        if handle in handles:
            raise ValueError("duplicate SMBIOS handle")
        handles.add(handle)
        if kind == SMBIOS_END:
            break
        yield record
        offset = end + 2


def ipmi_ssif(host):
    """IPI0001 and a loaded ipmi_ssif module alone do not identify the transport."""
    complete = True
    for bus in ("i2c", "platform"):
        try:
            for dev in host.path(f"/sys/bus/{bus}/devices").iterdir():
                driver = host.path(f"/sys/bus/{bus}/devices/{dev.name}/driver")
                if driver.name == "ipmi_ssif" or dev.name.startswith("dmi-ipmi-ssif"):
                    return "on", f"{bus} device {dev.name}"
        except OSError:
            complete = False
    try:
        try:
            table = host.path("/sys/firmware/dmi/tables/DMI").read_bytes()
            records = [r for r in smbios_records(table) if r[0] == SMBIOS_IPMI]
        except OSError:
            entries = host.path("/sys/firmware/dmi/entries")
            records = [
                host.path(f"/sys/firmware/dmi/entries/{d.name}/raw").read_bytes()
                for d in entries.iterdir()
                if d.name.startswith(f"{SMBIOS_IPMI}-")
            ]
        interfaces = [r[4] if len(r) >= 16 and r[0] == SMBIOS_IPMI and 16 <= r[1] <= len(r) else 0 for r in records]
        if IPMI_INTERFACE_SSIF in interfaces:
            return "on", "SMBIOS type 38 reports SSIF"
        if complete and interfaces and all(i in IPMI_SYSTEM_INTERFACES for i in interfaces):
            devices = list(host.path("/sys/class/ipmi").iterdir())
            if devices and all(host.path(f"/sys/class/ipmi/{d.name}/device/driver").name == "ipmi_si" for d in devices):
                return "off", "only system interfaces in SMBIOS and active ipmi_si"
    except (OSError, ValueError):
        return "unknown", "incomplete IPMI inventory"
    return "unknown", "no confirmed IPMI transport"


def memory_ecc(host):
    """Return on/off/unknown; missing EDAC drivers never prove non-ECC RAM."""
    controllers = [name for name in host.children("/sys/devices/system/edac/mc") if re.fullmatch(r"mc\d+", name)]
    for controller in controllers:
        directory = f"/sys/devices/system/edac/mc/{controller}"
        for device in host.children(directory):
            if not re.fullmatch(r"(?:dimm|rank|csrow)\d+", device):
                continue
            for attr in ("dimm_edac_mode", "edac_mode"):
                path = f"{directory}/{device}/{attr}"
                mode = host.read(path)
                if mode in {
                    "EC",
                    "SECDED",
                    "S2ECD2ED",
                    "S4ECD4ED",
                    "S8ECD8ED",
                    "S16ECD16ED",
                }:
                    return "on", f"{path}={mode} (active EDAC)"

    # SMBIOS types 16/17 describe the array's correction type and each DIMM's
    # total/data widths. Parse the raw table to avoid dmidecode and locale rules.
    try:
        table = host.path("/sys/firmware/dmi/tables/DMI").read_bytes()
    except OSError:
        return "unknown", "SMBIOS memory table unavailable; no active ECC evidence"
    arrays, devices = {}, []
    try:
        records = list(smbios_records(table))
    except ValueError as exc:
        return "unknown", str(exc)
    for record in records:
        kind, length = record[:2]
        handle = int.from_bytes(record[2:4], "little")
        if kind == SMBIOS_MEMORY_ARRAY:
            if length < 0x0F:
                return "unknown", "incomplete SMBIOS memory array"
            arrays[handle] = record
        elif kind == SMBIOS_MEMORY_DEVICE:
            if length < 0x15:
                return "unknown", "incomplete SMBIOS memory device"
            devices.append(record)

    states = []
    slots: defaultdict[int, int] = defaultdict(int)
    for device in devices:
        handle = int.from_bytes(device[4:6], "little")
        array = arrays.get(handle)
        if array is None:
            states.append("unknown")
            continue
        if array[5] != ARRAY_USE_SYSTEM:  # Video/flash arrays do not describe DRAM ECC.
            continue
        slots[handle] += 1
        size = int.from_bytes(device[12:14], "little")
        if size == 0:
            continue
        total = int.from_bytes(device[8:10], "little")
        data = int.from_bytes(device[10:12], "little")
        if size == 0xFFFF or total in (0, 0xFFFF) or data in (0, 0xFFFF):
            states.append("unknown")
        elif array[6] in ARRAY_ECC_SINGLE_OR_MULTI_BIT and total > data:
            states.append("on")
        elif array[6] == ARRAY_ECC_NONE and total == data:
            states.append("off")
        else:
            states.append("unknown")
    for handle, array in arrays.items():
        if array[5] == ARRAY_USE_SYSTEM and slots[handle] != int.from_bytes(array[13:15], "little"):
            states.append("unknown")
    if "on" in states:
        return "on", "SMBIOS types 16/17 report ECC and DIMM check bits"
    if states and set(states) == {"off"} and not controllers:
        return (
            "off",
            "SMBIOS: all populated system DIMMs have no ECC and equal total/data widths",
        )
    return (
        "unknown",
        "ECC data missing, conflicting, or an EDAC controller lacks a readable ECC mode",
    )


def _discover_mounts(host, symbols, modsymbols):
    """Detect active local/network filesystems and VFAT NLS tables from mountinfo."""
    mountinfo = host.read("/proc/self/mountinfo")
    if not mountinfo:
        return
    for line in mountinfo.splitlines():
        left, separator, right = line.partition(" - ")
        if not separator:
            continue
        fields, tail = left.split(), right.split()
        if len(fields) < 5 or len(tail) < 2:
            continue
        mountpoint, fstype = fields[4], tail[0]
        opts = tail[2].split(",") if len(tail) >= 3 else []
        evidence = f"/proc/self/mountinfo {mountpoint} ({fstype})"
        if fstype in LOCAL_FS_KCONFIG:
            emit = symbols if mountpoint in BOOT_MOUNTPOINTS else modsymbols
            emit(LOCAL_FS_KCONFIG[fstype], evidence)
            if fstype == "vfat":
                nls = set()
                for opt in opts:
                    if opt == "utf8" or opt == "iocharset=utf8":
                        nls.add("NLS_UTF8")
                    elif opt == "iocharset=ascii":
                        nls.add("NLS_ASCII")
                    elif m := re.fullmatch(r"codepage=(\d+)", opt):
                        nls.add(f"NLS_CODEPAGE_{m[1]}")
                    elif m := re.fullmatch(r"iocharset=iso8859-(\d+)", opt):
                        nls.add(f"NLS_ISO8859_{m[1]}")
                    elif m := re.fullmatch(r"iocharset=cp(\d+)", opt):
                        nls.add(f"NLS_CODEPAGE_{m[1]}")
                if nls:
                    symbols(("NLS",), evidence)
                    modsymbols(sorted(nls), evidence)
        elif fstype in SECONDARY_FS_KCONFIG or fstype.startswith("fuse."):
            key = "fuse" if fstype.startswith("fuse.") else fstype
            parents, mods = SECONDARY_FS_KCONFIG[key]
            symbols(parents, evidence)
            modsymbols(mods, evidence)
            # LTS kernels require NFS_V4_1 for both 4.1 and 4.2 mounts.
            if fstype == "nfs4" and {"vers=4.1", "vers=4.2"}.intersection(opts):
                symbols(("NFS_V4_1",), evidence)
            if fstype == "nfs4" and "vers=4.2" in opts:
                symbols(("NFS_V4_2",), f"{evidence} vers=4.2")


def acpi_gpio_connections(host):
    """Return the controller names that ACPI GpioInt/GpioIo resources point to.

    None means unknown: the tables are root-only, or an _AEI method turns GPIO
    pins into ACPI events for a controller that is not identified here.
    """
    directory = "/sys/firmware/acpi/tables"
    tables = [f"{directory}/{name}" for name in host.children(directory) if re.fullmatch(r"DSDT|SSDT\d*", name)]
    tables += [
        f"{directory}/dynamic/{name}"
        for name in host.children(f"{directory}/dynamic")
        if re.fullmatch(r"SSDT\d*", name)
    ]
    if f"{directory}/DSDT" not in tables:
        return None
    names = set()
    for table in tables:
        try:
            data = host.path(table).read_bytes()
        except OSError:
            return None
        if b"_AEI" in data:
            return None
        # GPIO connection descriptor (ACPI 6.5, 6.4.3.8.1): 0x8C, length,
        # revision 1, type 0 (interrupt) or 1 (I/O), and at byte 17 the offset
        # of the NUL-terminated name of the controller.
        for match in re.finditer(rb"\x8c", data):
            start = match.start()
            if start + 23 > len(data):
                continue
            length = int.from_bytes(data[start + 1 : start + 3], "little")
            end = start + 3 + length
            if length < 20 or end > len(data) or data[start + 3] != 1 or data[start + 4] > 1:
                continue
            offset = int.from_bytes(data[start + 17 : start + 19], "little")
            if not 23 <= offset < 3 + length:
                continue
            source = data[start + offset : end].split(b"\0", 1)[0]
            if re.fullmatch(rb"[\\^]*[A-Z_][A-Z0-9_]{0,3}(?:\.[A-Z_][A-Z0-9_]{0,3})*", source):
                names.add(_acpi_name_segment(source.decode()))
    return names


def _acpi_name_segment(path):
    """Last segment of an ACPI path without its padding: \\_SB_.GPO0_ -> GPO0."""
    return path.rsplit(".", 1)[-1].lstrip("\\^").rstrip("_")


def _acpi_physical_node_bound(host, path):
    for child in host.children(path):
        if (child == "physical_node" or child.startswith("physical_node")) and host.link_name(f"{path}/{child}/driver"):
            return True
    return False


def host_is_x86(host):
    cpuinfo = host.read("/proc/cpuinfo")
    if re.search(r"vendor_id\s*:\s*(GenuineIntel|AuthenticAMD|HygonGenuine)\b", cpuinfo):
        return True
    if host.root == Path("/"):
        return os.uname().machine in {"x86_64", "i386", "i686", "x86"}
    return False


def _firmware_id_searched(modalias):
    """True when match_modalias looked for this ACPI, I2C or WMI id."""
    if modalias.startswith("acpi:"):
        return bool(acpi_ids(modalias))
    if modalias.startswith("i2c:"):
        return bool(I2C_NAME.fullmatch(modalias[4:]))
    if modalias.startswith("wmi:"):
        return bool(WMI_GUID.fullmatch(modalias[4:]))
    return False


def _top_level_items(body):
    """Split a C initializer list on the commas outside nested braces and strings."""
    items, depth, start, quoted, escaped = [], 0, 0, False, False
    for index, char in enumerate(body):
        if quoted:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                quoted = False
        elif char == '"':
            quoted = True
        elif char in "({[":
            depth += 1
        elif char in ")}]":
            depth -= 1
        elif char == "," and depth == 0:
            items.append(body[start:index])
            start = index + 1
    items.append(body[start:])
    return [item.strip() for item in items if item.strip()]


def _is_structural_acpi_modalias(modalias):
    if not modalias.startswith("acpi:"):
        return False
    ids = [part for part in modalias[5:].split(":") if part]
    return bool(ids) and all(item in STRUCTURAL_ACPI_IDS for item in ids)


def discover(host, kernel_srcdir):
    aliases = Aliases(host)
    source_resolver = SourceResolver(kernel_srcdir)
    facts = set()
    devices = defaultdict(set)
    seen_ambiguous = set()
    seen_unresolved = set()
    emitted_modules = set()
    pending_bus = []
    unsupported = []

    def add(kind, value, evidence):
        facts.add((kind, value, re.sub(r"[\x00-\x1f\x7f]", " ", evidence)))

    def symbols(names, evidence):
        for name in names:
            add("symbol", name, evidence)

    def modsymbols(names, evidence):
        for name in names:
            add("modsymbol", name, evidence)

    def emit_module(name, evidence):
        name = name.replace("-", "_")
        if name in CORE_BUILTIN_DRIVERS:
            return
        if re.fullmatch(r"[A-Za-z0-9_]+", name):
            emitted_modules.add(name)
            add("builtin" if name in aliases.builtin else "module", name, evidence)

    def ambiguous(path, modalias, modules):
        key = (modalias, tuple(modules))
        if key not in seen_ambiguous:
            seen_ambiguous.add(key)
            add("notice", "ambiguous-source-match", f"{path}: {modalias} -> {' '.join(modules)}")

    def unnamed(path, modalias):
        if modalias not in seen_unresolved:
            seen_unresolved.add(modalias)
            unsupported.append((path, modalias))

    dmi_identity = [host.read(f"/sys/class/dmi/id/{field}") for field in DMI_ID_FIELDS]

    def dmi_gated(path, module, modalias):
        """Report an unbound WMI match whose probe would reject this board."""
        if not modalias.startswith("wmi:"):
            return False
        # Records the GUID's sources also when the module came from modules.alias.
        source_resolver.match_modalias(modalias)
        table = source_resolver.wmi_dmi_rejection(module.replace("-", "_"), dmi_identity)
        if table:
            add(
                "notice",
                "dmi-gated",
                f"{path}: {modalias} -> {module} probes only the boards in {table}",
            )
        return bool(table)

    gpio_connections: list[set[str] | None] = []

    def gpio_unconnected(path, module, modalias):
        """Report an unbound ACPI GPIO/pin controller that no firmware device uses.

        Its pins serve the devices whose resources name it; with none of them
        and no _AEI events, the driver would only register an unused chip.
        """
        if not modalias.startswith("acpi:") or not module.startswith(("gpio_", "pinctrl_")):
            return False
        if not gpio_connections:
            gpio_connections.append(acpi_gpio_connections(host))
        acpi_path = host.read(path + "/path") or host.read(path + "/firmware_node/path")
        connected = gpio_connections[0]
        if connected is None or not acpi_path or _acpi_name_segment(acpi_path) in connected:
            return False
        add(
            "notice",
            "gpio-unconnected",
            f"{path}: {acpi_path} -> {module}: no ACPI GpioInt/GpioIo resource or _AEI uses it",
        )
        return True

    for namespace in ("bus", "class", "subsystem"):
        for subsystem in host.children(f"/sys/{namespace}"):
            directory = f"/sys/{namespace}/{subsystem}"
            if namespace != "class":
                directory += "/devices"
            for name in host.children(directory):
                devices[f"{directory}/{name}"].add(subsystem)
    for name in host.children("/sys/block"):
        devices[f"/sys/block/{name}"].add("block")

    resolved = defaultdict(set)
    for path, subsystems in devices.items():
        try:
            device = host.path(path)
            if device.is_dir():
                resolved["/" + str(device.relative_to(host.root))].update(subsystems)
        except OSError:
            add("notice", "unreadable", path)
    # Empty AHCI ports still have a bound driver and matching module aliases.
    # Require a device below this controller, not merely an AHCI PCI function.
    # SCSI/ATA evidence also covers optical drives without media and devices
    # whose block driver is missing. Mount state does not determine necessity.
    storage_paths = {
        path
        for path, subsystems in resolved.items()
        if "block" in subsystems
        or ("scsi" in subsystems and host.read(path + "/type").isdigit())
        or ("ata_device" in subsystems and host.read(path + "/class") in {"ata", "atapi", "pmp", "semb", "zac"})
    }
    ahci_without_devices = {
        path
        for path, subsystems in resolved.items()
        if "pci" in subsystems
        and host.read(path + "/class").lower() == PCI_CLASS_AHCI
        and not any(device.startswith(path + "/") for device in storage_paths)
    }
    for path, subsystems in sorted(resolved.items()):
        if "acpi" in subsystems and host.read(path + "/status") == "0":
            continue
        if any(path == controller or path.startswith(controller + "/") for controller in ahci_without_devices):
            if path in ahci_without_devices:
                symbols(BUS_PARENTS["pci"], path)
                if host.children(path + "/msi_irqs"):
                    symbols(("PCI_MSI",), path + "/msi_irqs (allocated interrupts)")
                add(
                    "notice",
                    "ahci-no-attached-device",
                    f"{path}: no attached block/SCSI/ATA device observed; AHCI not added. "
                    "Unbound or incomplete sysfs cannot prove empty ports; use "
                    "--enable-symbols=SATA_AHCI for hotplug/recovery support",
                )
            continue
        for subsystem in sorted(subsystems):
            symbols(BUS_PARENTS.get(subsystem, ()), path)
            symbols(CLASS_PARENTS.get(subsystem, ()), path)

        handled = False
        pci_class = ""
        if "pci" in subsystems:
            pci_class = host.read(path + "/class").lower()
            symbols(PCI_DRIVERS.get(pci_class, ()), f"{path} class={pci_class}")
            if pci_class.startswith("0x02"):
                symbols(("NET", "NETDEVICES"), path)
            if pci_class.startswith("0x0200"):
                symbols(("ETHERNET",), path)
            if host.children(path + "/msi_irqs"):
                symbols(("PCI_MSI",), path + "/msi_irqs (allocated interrupts)")
        if "usb" in subsystems:
            interface_class = host.read(path + "/bInterfaceClass").lower()
            interface_subclass = host.read(path + "/bInterfaceSubClass").lower()
            interface_proto = host.read(path + "/bInterfaceProtocol").lower()
            if interface_class == "08":
                symbols(("BLOCK", "SCSI", "USB_STORAGE"), path)
                if interface_proto == "62":
                    symbols(("USB_UAS",), path)
            elif interface_class == "03":
                symbols(("INPUT", "HID", "USB_HID"), path)
            elif interface_class == "01":
                symbols(("SOUND", "SND", "SND_USB"), path)
                modsymbols(("SND_USB_AUDIO",), f"{path} usb class=01 (audio)")
            elif interface_class == "0e":
                symbols(
                    (
                        "MEDIA_SUPPORT",
                        "MEDIA_CAMERA_SUPPORT",
                        "MEDIA_USB_SUPPORT",
                        "VIDEO_DEV",
                    ),
                    path,
                )
                modsymbols(("USB_VIDEO_CLASS",), f"{path} usb class=0e (UVC video)")
            elif interface_class == "02":
                if interface_subclass == "02":
                    modsymbols(("USB_ACM",), f"{path} usb class=02/02 (CDC ACM)")
                elif interface_subclass == "06":
                    symbols(("NET", "NETDEVICES", "USB_NET_DRIVERS", "USB_USBNET"), path)
                    modsymbols(("USB_NET_CDCETHER",), f"{path} usb class=02/06 (CDC Ethernet)")
                elif interface_subclass == "0d":
                    symbols(("NET", "NETDEVICES", "USB_NET_DRIVERS", "USB_USBNET"), path)
                    modsymbols(("USB_NET_CDC_NCM",), f"{path} usb class=02/0d (CDC NCM)")
            elif interface_class == "e0" and interface_subclass == "01" and interface_proto == "01":
                symbols(("NET", "BT"), path)
                modsymbols(("BT_HCIBTUSB",), f"{path} usb class=e0/01/01 (Bluetooth HCI)")
        if "scsi" in subsystems:
            scsi_type = host.read(path + "/type")
            symbols(
                {
                    "0": ("BLK_DEV_SD",),
                    "5": ("BLK_DEV_SR",),
                    "14": ("BLK_DEV_SD",),
                    "20": ("BLK_DEV_SD",),
                }.get(scsi_type, ()),
                path,
            )
            if scsi_type == "1":
                modsymbols(("CHR_DEV_ST",), f"{path} scsi type=1 (tape)")
        if "block" in subsystems:
            level = host.read(path + "/md/level")
            uuid = host.read(path + "/dm/uuid")
            if level:
                symbols(("MD", *ROOT_LAYER_KCONFIG["md"]), path)
                if level in RAID_LEVEL_KCONFIG:
                    symbols((RAID_LEVEL_KCONFIG[level],), f"{path} md/level={level}")
                else:
                    add("notice", "unknown-raid-level", f"{path}: {level}")
            if host.children(path + "/dm"):
                symbols(("MD", *ROOT_LAYER_KCONFIG[dm_layer(uuid)]), path)
                if uuid.startswith("mpath-"):
                    modsymbols(("DM_MULTIPATH",), f"{path} dm/uuid=mpath")
                elif uuid.startswith("LVM-"):
                    # A volume can be called "cow", so only the uuid identifies a snapshot.
                    if uuid.endswith("-cow"):
                        modsymbols(("DM_SNAPSHOT",), f"{path} dm/uuid=LVM snapshot")
                    name = host.read(path + "/dm/name")
                    for role, sym, label in LVM_ROLE_KCONFIG:
                        if re.search(rf"{role}$", name):
                            modsymbols((sym,), f"{path} dm/name={name} (LVM {label})")
        if "hwmon" in subsystems:
            hwmon_name = host.read(path + "/name")
            if hwmon_name == "drivetemp":
                symbols(("HWMON", "SCSI", "ATA"), path)
                modsymbols(("SENSORS_DRIVETEMP",), f"{path} hwmon=drivetemp")
            elif hwmon_name == "nvme":
                symbols(("HWMON", "NVME_HWMON"), f"{path} hwmon=nvme")
        if "powercap" in subsystems:
            pc_name = Path(path).name
            if re.fullmatch(r"intel-rapl:\d+", pc_name):
                pc_dev = host.link_name(path + "/device")
                if "tpmi" in pc_dev:
                    symbols(("POWERCAP",), path)
                    modsymbols(("INTEL_RAPL_TPMI",), f"{path} powercap=intel-rapl-tpmi")
                else:
                    symbols(("POWERCAP", "PCI"), path)
                    modsymbols(("INTEL_RAPL",), f"{path} powercap=intel-rapl")
            elif re.fullmatch(r"intel-rapl-mmio:\d+", pc_name):
                symbols(("POWERCAP", "THERMAL"), path)
                modsymbols(("PROC_THERMAL_MMIO_RAPL",), f"{path} powercap=intel-rapl-mmio")

        module = host.link_name(path + "/driver/module")
        driver = host.link_name(path + "/driver")
        modalias = host.read(path + "/modalias")
        if not modalias:
            for line in host.read(path + "/uevent").splitlines():
                if line.startswith("MODALIAS="):
                    modalias = line.partition("=")[2]
        if "pci_express" in subsystems and driver in PCIE_SERVICE_DRIVERS:
            symbols(PCIE_SERVICE_DRIVERS[driver], f"{path} (bound {driver})")
            handled = True
        # A platform node under a PCI bridge can carry an ACPI modalias without
        # also appearing on the ACPI bus. The HID is still the driver key.
        if "acpi" in subsystems or modalias.startswith("acpi:"):
            acpi_hid = host.read(path + "/hid") or Path(path).name.split(":", 1)[0]
            if acpi_hid not in ACPI_KNOWN_DRIVERS and modalias.startswith("acpi:"):
                for part in modalias[5:].split(":"):
                    if part in ACPI_KNOWN_DRIVERS:
                        acpi_hid = part
                        break
            if acpi_hid in ACPI_KNOWN_DRIVERS:
                parents, mods = ACPI_KNOWN_DRIVERS[acpi_hid]
                symbols(parents, path)
                modsymbols(mods, f"{path} acpi:{acpi_hid}")
                handled = True
        if "i2c" in subsystems and not module and not driver:
            i2c_name = host.read(path + "/name").lower()
            if not i2c_name and modalias.startswith("i2c:"):
                i2c_name = modalias[4:].lower()
            if i2c_name in I2C_KNOWN_DRIVERS:
                parents, mods = I2C_KNOWN_DRIVERS[i2c_name]
                symbols(parents, path)
                modsymbols(mods, f"{path} i2c:{i2c_name}")
                handled = True
        if not handled and "mdio_bus" in subsystems and not module:
            phy_id = host.read(path + "/phy_id")
            if re.fullmatch(r"0x[0-9a-fA-F]{1,8}", phy_id) and not modalias:
                modalias = f"mdio:{int(phy_id, 16):032b}"
        if handled:
            continue
        if "acpi" in subsystems and not driver and not module and _acpi_physical_node_bound(host, path):
            continue
        if not driver and modalias.startswith("wmi:") and modalias[4:].upper() in FIRMWARE_DATA_WMI_GUIDS:
            add(
                "notice",
                "firmware-data",
                f"{path}: {modalias} is the firmware's Binary MOF, not a device",
            )
            continue

        candidates = aliases.match(modalias) if modalias else set()
        if not module:
            if len(candidates) == 1:
                module = candidates.pop()
            elif len(candidates) > 1:
                if modalias.startswith("input:"):
                    # Input handlers attach simultaneously rather than exclusively.
                    for handler in ("evdev", "input_leds"):
                        if handler in candidates:
                            emit_module(handler, f"{path} (input handler)")
                    continue
                if modalias.startswith("hid:") and "hid_generic" in candidates:
                    specific = candidates - {"hid_generic"}
                    if len(specific) == 1:
                        module = specific.pop()
                    else:
                        candidates = specific
                bound = driver.replace("-", "_")
                if not module and bound in candidates:
                    # A built-in driver without parameters has no module link, but its name settles the alias.
                    module = bound
                if not module:
                    key = (
                        "cpu" if modalias.startswith("cpu:") else modalias,
                        tuple(sorted(candidates)),
                    )
                    if key not in seen_ambiguous:
                        seen_ambiguous.add(key)
                        add(
                            "notice",
                            "ambiguous-alias",
                            f"{path}: {' '.join(sorted(candidates))}",
                        )
            elif driver:
                module = driver
            elif modalias:
                if _is_structural_acpi_modalias(modalias) or (
                    "pci" in subsystems and pci_class in {"0x060000", "0x080600"}
                ):
                    continue
                if modalias.startswith("platform:"):
                    platform_name = modalias.split(":", 1)[1]
                    if (
                        platform_name in SYNTHETIC_PLATFORM_DEVICES
                        or platform_name.replace("-", "_") in emitted_modules
                    ):
                        continue
                    platform_matches = source_resolver.match_platform(platform_name)
                    if len(platform_matches) == 1:
                        platform_module, platform_source = platform_matches[0]
                        block = source_resolver.autoload_block(platform_source, platform_module)
                        evidence = f"{path} (kernel source match for {modalias})"
                        if block == "debug-only":
                            add(
                                "notice",
                                "debug-only",
                                f"{evidence}: {platform_module} depends on DEBUG_FS",
                            )
                        elif block == "not-x86" and host_is_x86(host):
                            add(
                                "notice",
                                "unsupported",
                                f"{evidence}: {platform_module} depends on !X86",
                            )
                        else:
                            emit_module(platform_module, evidence)
                        continue
                    if len(platform_matches) > 1:
                        ambiguous(path, modalias, [module for module, _ in platform_matches])
                        continue
                    unnamed(path, modalias)
                    continue
                src_matches = source_resolver.match_modalias(modalias)
                if len(src_matches) == 1:
                    if dmi_gated(path, src_matches[0], modalias) or gpio_unconnected(path, src_matches[0], modalias):
                        continue
                    emit_module(
                        src_matches[0],
                        f"{path} (kernel source match for {modalias})",
                    )
                    if modalias.startswith("acpi:"):
                        hid = next((part for part in modalias[5:].split(":") if part), "")
                        if hid in source_resolver.apd_x86_ids():
                            symbols(
                                ("X86_AMD_PLATFORM_DEVICE",),
                                f"{path} acpi:{hid} (AMD ACPI platform device)",
                            )
                    continue
                if len(src_matches) > 1:
                    ambiguous(path, modalias, src_matches)
                    continue
                if _firmware_id_searched(modalias):
                    unnamed(path, modalias)
                    continue
                if PCI_MODALIAS.fullmatch(modalias) or USB_MODALIAS.fullmatch(modalias):
                    pending_bus.append((path, modalias))
                    continue
                if modalias not in seen_unresolved:
                    seen_unresolved.add(modalias)
                    add("notice", "unresolved-alias", f"{path}: {modalias}")
        if module:
            if not driver and (dmi_gated(path, module, modalias) or gpio_unconnected(path, module, modalias)):
                continue
            emit_module(module, f"{path} ({'bound driver' if driver else 'modalias'})")

    if pending_bus:
        first_path: dict[str, str] = {}
        for path, modalias in pending_bus:
            first_path.setdefault(modalias, path)
        for modalias, (status, modules) in source_resolver.match_bus_ids(first_path).items():
            path = first_path[modalias]
            if status == "matched" and len(modules) == 1:
                emit_module(modules[0], f"{path} (kernel source match for {modalias})")
            elif status == "matched":
                ambiguous(path, modalias, modules)
            elif status == "unsupported":
                unsupported.append((path, modalias))
            else:
                add("notice", "unresolved-alias", f"{path}: {modalias}")

    board_name = host.read("/sys/class/dmi/id/board_name")
    if board_name:
        dmi_matches = source_resolver.match_dmi_hwmon(board_name)
        if len(dmi_matches) == 1 and dmi_matches[0] not in emitted_modules:
            emit_module(
                dmi_matches[0],
                f"/sys/class/dmi/id/board_name={board_name} (hwmon DMI table)",
            )
        elif len(dmi_matches) > 1:
            unseen = [m for m in dmi_matches if m not in emitted_modules]
            if unseen:
                add(
                    "notice",
                    "ambiguous-source-match",
                    f"/sys/class/dmi/id/board_name={board_name} -> {' '.join(dmi_matches)}",
                )

    if unsupported:
        # The tables above only cover some directories and literal id forms;
        # an id that appears anywhere else (a header macro, an enum, a driver
        # outside those directories) may still be driven.
        mentioned = source_resolver.mentioned_ids(modalias for _, modalias in unsupported)
        for path, modalias in unsupported:
            if modalias in mentioned:
                add(
                    "notice",
                    "unresolved-alias",
                    f"{path}: {modalias} (the id appears in the target sources)",
                )
            else:
                add(
                    "notice",
                    "unsupported",
                    f"{path}: {modalias} (no driver in the target kernel)",
                )

    _discover_mounts(host, symbols, modsymbols)
    return sorted(facts)


# Kconfig parsing and read-only audit

LABEL = re.compile(r"\b(?:legacy|deprecated|obsolete|dangerous|unsafe|unmaintained)\b", re.IGNORECASE)
HELP = re.compile(
    r"\b(?:deprecated|obsolete|unmaintained|dangerous|unsafe)\b"
    r"|will\s+be\s+removed|not\s+(?:for\s+use\s+in|suitable\s+for|in)\s+production"
    r"|(?:not\s+be\s+enabled|do\s+not\s+(?:use|enable)).{0,70}?production"
    r"|known\s+bugs|data\s+(?:loss|corruption)|filesystem\s+corruption"
    r"|will\s+be\s+overwritten|may\s+crash|really\s+bad\s+idea",
    re.IGNORECASE | re.DOTALL,
)
QUOTED = re.compile(r"""^(?:"((?:[^"\\]|\\.)*)"|'((?:[^'\\]|\\.)*)')(.*)$""", re.DOTALL)
CONFIG = re.compile(r"(?:config|menuconfig)\s+([A-Za-z0-9_]+)\b")
BOUNDARY = re.compile(r"(?:menu|endmenu|choice|endchoice|source|rsource|osource|orsource|if|endif|comment)\b")


def prompt(text):
    match = QUOTED.match(text.lstrip())
    if not match:
        return None
    value = match[1] if match[1] is not None else match[2]
    return re.sub(r"\\(.)", r"\1", value)


def source_arch(value):
    if re.fullmatch(r"x86_64|i[3-6]86", value):
        return "x86"
    if value.startswith("ppc"):
        return "powerpc"
    if value.startswith("riscv"):
        return "riscv"
    return {"aarch64": "arm64", "s390x": "s390"}.get(value, value)


def source_directories(root):
    """Follow linked source subtrees, visiting each directory only once."""
    seen = set()
    for directory, dirs, files in os.walk(root, followlinks=True):
        path = Path(directory)
        info = path.stat()
        key = (info.st_dev, info.st_ino)
        if key in seen:
            dirs.clear()
            continue
        seen.add(key)
        yield path, dirs, files


def kconfig_files(root, arch):
    for path, dirs, files in source_directories(root):
        relative = path.relative_to(root)
        if relative.as_posix() == "scripts/kconfig/tests":
            dirs[:] = []
            continue
        if relative.as_posix() == "arch" and arch != "all":
            dirs[:] = [name for name in dirs if name == arch]
        dirs.sort()
        for name in sorted(files):
            if name == "Kconfig" or name.startswith("Kconfig."):
                yield path / name


def blocks(path):
    current: dict[str, Any] | None = None
    menus = []
    conditions: list[str | None] = []
    last_menu = None
    choice = None
    in_help = False
    help_indent = -1
    continuation = ""
    start_line = 0
    for number, raw in enumerate(path.read_text(errors="replace").splitlines(), 1):
        expanded = raw.expandtabs(8)
        text = expanded.strip()
        indent = len(expanded) - len(expanded.lstrip())
        if in_help and text:
            if help_indent < 0:
                # A line without indentation ends the help, even a blank one.
                help_indent = max(indent, 1)
            if indent < help_indent:
                in_help = False
        if in_help:
            if current:
                current["help"].append((number, raw))
            continue
        if not continuation:
            start_line = number
        if text.endswith("\\"):
            continuation += text[:-1] + " "
            continue
        text = continuation + text
        continuation = ""
        match = CONFIG.match(text)
        if match or BOUNDARY.match(text):
            if current:
                if current["properties"][0][1].split()[0] == "menuconfig":
                    last_menu = (current["symbol"], current["prompt"])
                yield current
            current = None
        keyword = text.split(maxsplit=1)[0] if text else ""
        if keyword == "menu":
            menus.append(prompt(text[4:]))
        elif keyword == "endmenu" and menus:
            menus.pop()
        elif keyword in ("choice", "endchoice"):
            choice = start_line if keyword == "choice" else None
        elif keyword == "if":
            conditions.append(last_menu[1] if last_menu and last_menu[0] in re.findall(r"\w+", text) else None)
        elif keyword == "endif" and conditions:
            conditions.pop()
        if match:
            current = {
                "symbol": match[1],
                "line": start_line,
                "type": None,
                "prompt": None,
                "properties": [],
                "help": [],
                "context": [s for s in menus + conditions if s],
                "choice": choice,
            }
        if current and text and not text.startswith("#"):
            current["properties"].append((start_line, text))
            kind = re.match(r"(bool|tristate|def_bool|def_tristate|int|hex|string)\b(.*)", text)
            if kind:
                current["type"] = kind[1].removeprefix("def_")
                label = None if kind[1].startswith("def_") else prompt(kind[2])
                if label is not None:
                    current["prompt"] = label
            elif keyword == "prompt":
                current["prompt"] = prompt(text[6:])
        if text in ("help", "---help---"):
            in_help = True
            help_indent = -1
    if current:
        yield current


def config_values(path):
    if path is None:
        return {}
    return parse_config(path.read_text())


def parse_config(text):
    values = dict(re.findall(r"^CONFIG_([A-Za-z0-9_]+)=(.*)$", text, re.MULTILINE))
    values.update(dict.fromkeys(re.findall(r"^# CONFIG_([A-Za-z0-9_]+) is not set$", text, re.MULTILINE), "n"))
    return values


def audit(root, config=None, arch=None):
    arch = source_arch(arch or platform.machine())
    values = config_values(config)
    entries = []
    file_count = 0
    for path in kconfig_files(root, arch):
        file_count += 1
        for block in blocks(path):
            evidence = []
            for number, text in block["properties"]:
                if re.match(r"depends\s+on\b", text) and re.search(r"\bBROKEN\b", text.split("#", 1)[0]):
                    evidence.append(
                        {
                            "category": "conditional-broken-reference",
                            "line": number,
                            "text": text,
                        }
                    )
                if re.match(r"(?:bool|tristate|prompt)\s", text):
                    label = prompt(text.split(maxsplit=1)[1])
                    if label and LABEL.search(label):
                        evidence.append({"category": "prompt-label", "line": number, "text": label})
            # Search joined help as warnings can wrap across several lines.
            help_text = "\n".join(text for _, text in block["help"])
            reported_lines = set()
            for match in HELP.finditer(help_text):
                index = help_text[: match.start()].count("\n")
                if index in reported_lines:
                    continue
                reported_lines.add(index)
                end_index = help_text[: match.end()].count("\n")
                number = block["help"][index][0]
                snippet = " ".join(text.strip() for _, text in block["help"][max(0, index - 1) : end_index + 2])
                evidence.append({"category": "help-reference", "line": number, "text": snippet})
            if evidence:
                entries.append(
                    {
                        "symbol": block["symbol"],
                        "type": block["type"],
                        "prompt": block["prompt"],
                        "file": str(path.relative_to(root)),
                        "line": block["line"],
                        "value": values.get(block["symbol"], "absent" if config else "unknown"),
                        "evidence": evidence,
                        "disposition": "review-context",
                    }
                )
    entries.sort(
        key=lambda entry: (
            entry["value"] not in ("y", "m"),
            entry["symbol"],
            entry["file"],
        )
    )
    return {
        "root": str(root),
        "arch": arch,
        "config": str(config) if config else None,
        "scope": "Textual references only; source/depends/select are not evaluated. No automatic removal decisions.",
        "files": file_count,
        "entries": entries,
    }


def run_audit(root, config):
    if not (root / "Kconfig").is_file():
        raise ValueError(f"missing Kconfig in {root}")
    config = root / config if config else None
    if config is not None:
        if not config.is_file():
            raise ValueError(f"config is not a regular file: {config}")
    elif (root / ".config").is_file():
        config = root / ".config"

    report = audit(root, config, os.environ.get("ARCH"))
    print(f"Kconfig audit: {root} (arch={report['arch']}, {report['files']} files)")
    print(report["scope"])
    print(f"Configuration: {config or 'not supplied; activation unknown'}")
    print("Help may describe a replacement or mitigation; BROKEN may apply only to other configurations.")
    print(f"References to review: {len(report['entries'])}")
    for entry in report["entries"]:
        print(f"\nCONFIG_{entry['symbol']}={entry['value']} [{entry['type']}] — {entry['prompt'] or '(no prompt)'}")
        for item in entry["evidence"]:
            print(f"  {entry['file']}:{item['line']} [{item['category']}] {item['text']}")


USAGE = """Usage:
  ./kernel-config.py [OPTIONS] [KERNEL_SRCDIR] [CONFIG_FILE] [VAR=VALUE...]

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
  --thp-shmem VALUE
  --thp-tmpfs VALUE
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
  --iommu-domain MODE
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
  --bash-completion
  -h, --help

Notes:
  Environment variables set defaults.
  CLI flags and VAR=VALUE arguments override environment variables.
  Boolean flags are off unless enabled explicitly with --foo.
  VAR=VALUE and --foo=value accept true/false, yes/no, on/off, enable/disable, and 1/0.
  --all-optimizations is flag-only and does not accept a value.
  --dry-run ends with the list of config symbols that would change and leaves the real file untouched.
  --check validates inputs and prerequisites without running make or probing modules.
  --audit-kconfig reports textual warnings and exits without applying tuning or running make.
  Audit mode accepts Kconfig-only snapshots and an optional .config.
  --strict rejects unmet config requests and changed protected symbols after olddefconfig.
  --sched-cache accepts: none, on, off (default: none).
  --kernel-compression accepts: keep, gzip, bzip2, lzma, xz, lzo, lz4, zstd.
  --initrd-compression accepts: keep, auto (detected requirements), none (uncompressed support), gzip, bzip2, lzma, xz, lzo, lz4, zstd.
  --initrd-compression adds decoders without removing existing decoders or changing the producer.
  --initramfs-generator accepts auto, genkernel, ugrd, none (default: auto).
  --initramfs-config and --initramfs-image are optional read-only inputs.
  --initramfs-compression accepts auto, none, best, fastest, gzip, bzip2, lzma, xz, lzo, lz4, zstd.
  It describes a producer CLI override; no generator/configuration/image is modified.
  Python 3.11+ is required.
  --uclamp and --autogroup accept keep, on, off (default: keep).
  --module-force-load, --module-force-unload, --nfs-udp and --obsolete-crypto accept keep, on, off.
  These controls default to keep. --nfs-udp=off enables NFS_DISABLE_UDP_SUPPORT.
  --firmware-compression accepts: keep, on, off (default: keep).
  --preemption accepts: keep, none, voluntary, full, lazy, rt (default: keep).
  --preempt-dynamic accepts: keep, on, off (default: keep).
  --tick-mode accepts: keep, periodic, idle, full (default: keep).
  --thp accepts: keep, off, always, madvise, never (default: keep).
  --thp-shmem accepts: keep, never, always, within_size, advise (default: keep).
  --thp-tmpfs accepts: keep, never, always, within_size, advise (default: keep).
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
  HUGETLB_PAGE_OPTIMIZE_VMEMMAP_DEFAULT_ON is disabled on trees older than Linux 7.2; requesting or protecting it there is an unmet request. From 7.2 the server profile turns it on when HUGETLBFS is enabled.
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
  --native-arch (alias --nativer-arch) adds detected local device support.
  --cpu-vendor-filter accepts: none, auto, amd, intel.
  --video-support accepts: none, auto, amd, intel, nvidia, nouveau, ast, mgag200.
  --host-type accepts: none, auto, baremetal (alias: native), qemu (alias: kvm), vmware, hyperv, virtualbox.
  --uefi-support accepts: none, auto, on, off.
  --initrd-support accepts: none, auto, on, off.
  --tpm-support accepts: none, auto, on, off.
  --dma-engine-support accepts: none, auto, on, off.
  --iommu-support accepts: none, auto, on, off. auto keeps IOMMU support only with /sys/class/iommu entries or an ACPI DMAR/IVRS table.
  --iommu-domain accepts: keep, strict, lazy, passthrough (default: keep). It selects the DMA domain when IOMMU support stays enabled and leaves it unchanged when support is off.
  --numa-support accepts: none, auto, on, off.
  --platform-drivers accepts: none, auto (default: none). auto requests the platform drivers evidenced by /sys/bus/acpi, /sys/class/dmi, /sys/bus/pci and /proc/cpuinfo on the running host, printing the evidence for each symbol.
  --intel-idxd accepts: none, auto, on, off. auto checks bound IDXD devices and CPU MOVDIR64B support.
  --ipmi-ssif accepts: none, auto, on, off. auto checks SMBIOS and bound IPMI drivers.
  --serial-support accepts: none, auto (default: none). auto prunes unused native UARTs on x86 ACPI hosts, preserving USB serial, PS/2, consoles and uncertain inventories.
  --nr-cpus accepts: none, auto, or a positive integer.
  --protected-config-symbols accepts a comma-separated list such as CONFIG_FOO,CONFIG_BAR.
  --prune-unused-modules requires root, a configured tree matching the running kernelrelease, and only probes direct one-symbol/one-module Kbuild mappings.
  --applications accepts a comma-separated list of app profiles.
  KERNEL_SRCDIR and CONFIG_FILE can be passed as positional arguments or via flags.
  --bash-completion prints a script that makes bash complete these options and their values."""

KeepOnOff = Literal["keep", "on", "off"]
AutoOnOff = Literal["auto", "on", "off"]
NoneAutoOnOff = Literal["none", "auto", "on", "off"]
# Auto-detection can leave these in an option; they are never accepted as input.
DETECTED = ("multiple", "unknown")


@dataclass
class Options:
    """Every setting with its default; a Literal type lists the values the setting accepts.

    mypy checks each option name and value the script compares against these types, and
    CHOICES, which validates the input, is derived from them.
    """

    DRY_RUN: bool = False
    CHECK: bool = False
    AUDIT_KCONFIG: bool = False
    STRICT: bool = False
    SCHED_CACHE: Literal["none", "on", "off"] = "none"
    DISABLE_SYMBOLS: str = "none"
    MODULE_SYMBOLS: str = "none"
    ENABLE_SYMBOLS: str = "none"
    PREEMPTION: Literal["keep", "none", "voluntary", "full", "lazy", "rt"] = "keep"
    PREEMPT_DYNAMIC: KeepOnOff = "keep"
    TICK_MODE: Literal["keep", "periodic", "idle", "full"] = "keep"
    THP: Literal["keep", "off", "always", "madvise", "never"] = "keep"
    THP_SHMEM: Literal["keep", "never", "always", "within_size", "advise"] = "keep"
    THP_TMPFS: Literal["keep", "never", "always", "within_size", "advise"] = "keep"
    LRU_GEN: KeepOnOff = "keep"
    ZSWAP: KeepOnOff = "keep"
    ZSWAP_COMPRESSOR: Literal["keep", "lzo", "lz4", "lz4hc", "zstd", "deflate", "842"] = "keep"
    ZRAM: Literal["keep", "off", "module", "builtin"] = "keep"
    ZRAM_COMPRESSOR: Literal["keep", "lzo-rle", "lzo", "lz4", "lz4hc", "zstd", "deflate", "842"] = "keep"
    NUMA_BALANCING: KeepOnOff = "keep"
    KMALLOC_PARTITION: Literal["keep", "off", "random", "typed"] = "keep"
    TCP_CONGESTION: Literal["keep", "cubic", "bbr", "reno"] = "keep"
    DEFAULT_QDISC: Literal["keep", "pfifo_fast", "fq", "fq_codel", "fq_pie", "codel", "sfq"] = "keep"
    IO_URING: KeepOnOff = "keep"
    PRUNE_RUNTIME_VERIFICATION: bool = False
    KERNEL_COMPRESSION: Literal["keep", "gzip", "bzip2", "lzma", "xz", "lzo", "lz4", "zstd"] = "keep"
    INITRD_COMPRESSION: Literal["keep", "auto", "none", "gzip", "bzip2", "lzma", "xz", "lzo", "lz4", "zstd"] = "keep"
    INITRAMFS_GENERATOR: Literal["auto", "none", "genkernel", "ugrd"] = "auto"
    INITRAMFS_CONFIG: str = ""
    INITRAMFS_IMAGE: str = ""
    INITRAMFS_COMPRESSION: Literal[
        "auto", "none", "best", "fastest", "gzip", "bzip2", "lzma", "xz", "lzo", "lz4", "zstd"
    ] = "auto"
    UCLAMP: KeepOnOff = "keep"
    AUTOGROUP: KeepOnOff = "keep"
    MODULE_FORCE_LOAD: KeepOnOff = "keep"
    MODULE_FORCE_UNLOAD: KeepOnOff = "keep"
    NFS_UDP: KeepOnOff = "keep"
    OBSOLETE_CRYPTO: KeepOnOff = "keep"
    FIRMWARE_COMPRESSION: KeepOnOff = "keep"
    OPTIMIZATION_PROFILE: Literal["none", "auto", "server", "desktop", "realtime"] = "none"
    VALIDATION_MODE: Literal["warn", "strict"] = "warn"
    PREEMPT_MODE: Literal["auto", "none", "voluntary", "lazy", "full", "rt"] = "auto"
    TIMER_HZ: Literal["auto", "100", "250", "300", "1000"] = "auto"
    SCHED_CACHE_MODE: AutoOnOff = "auto"
    MGLRU_MODE: AutoOnOff = "auto"
    NUMA_BALANCING_MODE: AutoOnOff = "auto"
    NATIVE_CPU: NoneAutoOnOff = "none"
    NATIVE_ARCH: bool = False
    PRUNE_OBSERVABILITY: bool = False
    PRUNE_LEGACY: bool = False
    PRUNE_DEBUG_TRACE: bool = False
    PRUNE_HARDENING: bool = False
    PRUNE_SELFTEST: bool = False
    PRUNE_SANITIZERS: bool = False
    PRUNE_COVERAGE: bool = False
    PRUNE_FAULT_INJECTION: bool = False
    PRUNE_DANGEROUS: bool = False
    PRUNE_UNUSED_MODULES: bool = False
    CPU_VENDOR_FILTER: Literal["none", "auto", "amd", "intel", "unknown"] = "none"
    VIDEO_SUPPORT: Literal[
        "none", "auto", "amd", "intel", "nvidia", "nouveau", "ast", "mgag200", "multiple", "unknown"
    ] = "none"
    UEFI_SUPPORT: str = "none"
    INITRD_SUPPORT: str = "none"
    TPM_SUPPORT: str = "none"
    DMA_ENGINE_SUPPORT: str = "none"
    INTEL_IDXD: NoneAutoOnOff = "none"
    IPMI_SSIF: NoneAutoOnOff = "none"
    SERIAL_SUPPORT: Literal["none", "auto"] = "none"
    IOMMU_SUPPORT: str = "none"
    IOMMU_DOMAIN: Literal["keep", "strict", "lazy", "passthrough"] = "keep"
    NUMA_SUPPORT: str = "none"
    NR_CPUS: str = "none"
    PROTECTED_CONFIG_SYMBOLS: str = "CONFIG_ARCH_PKEY_BITS"
    APPLICATIONS: str = "none"
    HOST_TYPE: Literal["none", "auto", "baremetal", "qemu", "vmware", "hyperv", "virtualbox", "unknown"] = "none"
    PLATFORM_DRIVERS: Literal["none", "auto"] = "none"
    PRUNE_BPF: bool = False
    PRUNE_COMPAT32: bool = False
    PRUNE_UNUSED_NET: bool = False
    PRUNE_OLD_HW: bool = False
    PRUNE_X86_OLD_PLATFORMS: bool = False
    PRUNE_LEGACY_ATA: bool = False
    PRUNE_INSECURE: bool = False
    PRUNE_RADIOS: bool = False
    PRUNE_DMA_ATTACK_SURFACE: bool = False
    ALL_OPTIMIZATIONS: bool = False
    # Derived by validate_options.
    applications: list[str] = field(default_factory=list)
    preempt: str = ""
    balancing: str = ""


# ALL_OPTIMIZATIONS is set only by --all-optimizations, through PRESET, never as NAME=value.
DEFAULTS = {name: value for name, value in vars(Options()).items() if name.isupper() and name != "ALL_OPTIMIZATIONS"}
PRESET = {
    "ALL_OPTIMIZATIONS": True,
    "OPTIMIZATION_PROFILE": "server",
    "KERNEL_COMPRESSION": "zstd",
    "PRUNE_OBSERVABILITY": True,
    "PRUNE_LEGACY": True,
    "PRUNE_DEBUG_TRACE": True,
    "PRUNE_SELFTEST": True,
    "PRUNE_SANITIZERS": True,
    "PRUNE_COVERAGE": True,
    "PRUNE_FAULT_INJECTION": True,
    "PRUNE_DANGEROUS": True,
    "PRUNE_BPF": True,
    "PRUNE_COMPAT32": True,
    "PRUNE_UNUSED_NET": True,
    "PRUNE_OLD_HW": True,
    "PRUNE_X86_OLD_PLATFORMS": True,
    "PRUNE_LEGACY_ATA": True,
    "PRUNE_INSECURE": True,
    "PRUNE_RADIOS": True,
    "PRUNE_DMA_ATTACK_SURFACE": True,
}
CHOICES = {
    name: " ".join(value for value in get_args(hint) if value not in DETECTED)
    for name, hint in get_type_hints(Options).items()
    if get_origin(hint) is Literal
}


APPLICATIONS = [
    "desktop",
    "multimedia",
    "rocm",
    "nebula",
    "warp",
    "samba",
    "firehol",
    "firewalld",
    "iptables-legacy",
    "openvswitch",
    "ceph",
    "nfs-client",
    "nfs-server",
    "openvpn",
    "wireguard",
    "docker",
    "qemu",
    "atop",
    "bmon",
    "btop",
    "htop",
    "iotop-c",
    "cryptsetup",
    "multipath",
    "python",
    "rasdaemon",
]
# The settings that take none, auto, on or off, each with the other names of on.
SUPPORT_ALIASES = {
    "UEFI_SUPPORT": {"uefi"},
    "INITRD_SUPPORT": {"initrd", "initramfs"},
    "TPM_SUPPORT": {"tpm"},
    "DMA_ENGINE_SUPPORT": {"dma", "dmaengine"},
    "IOMMU_SUPPORT": {"iommu"},
    "NUMA_SUPPORT": {"numa"},
}
GUESTS = {"qemu", "vmware", "hyperv", "virtualbox"}
# SMBIOS type 3 chassis: desktops, portables, tablets and small PCs; racks, blades and multi-system chassis.
DESKTOP_CHASSIS = {"3", "4", "6", "7", "8", "9", "10", "13", "14", "15", "16", "24", "30", "31", "32", "35", "36"}
SERVER_CHASSIS = {"17", "23", "25", "28", "29"}
CPU_VENDORS: dict[str, Literal["intel", "amd"]] = {
    "GenuineIntel": "intel",
    "AuthenticAMD": "amd",
    "HygonGenuine": "amd",
}
YES = {"1", "true", "yes", "on", "enable", "enabled"}
NO = {"0", "false", "no", "off", "disable", "disabled"}


def warn(message):
    print(message, file=sys.stderr)


def default_tree():
    cwd = Path.cwd()
    if not (cwd / "Kconfig").is_file():

        def key(path):
            version, candidate, number = path.name.partition("-rc")
            return [
                [int(part) if part.isdigit() else part for part in re.split(r"(\d+)", text)]
                for text in (version, "" if candidate else "release", number)
            ]

        candidates = [p for p in cwd.glob("linux-*") if p.is_dir()]
        latest = max(candidates, key=key, default=cwd)
        if (latest / "Kconfig").is_file():
            return latest
    return cwd


BASH_COMPLETION = r"""# bash completion for kernel-config.py: source <(./kernel-config.py --bash-completion)
_kernel_config() {
    local line=${COMP_LINE:0:COMP_POINT} words
    read -ra words <<<"$line"
    [[ $line == *[[:space:]] ]] && words+=("")
    local typed=${words[-1]} option=${words[-2]}
    local value=$typed
    if [[ $typed == --*=* ]]; then
        option=${typed%%=*} value=${typed#*=}
    fi
    local -A values=(
@VALUES@
    )
    local candidates=${values[$option]}
    if [[ -z $candidates ]]; then
        [[ $typed == -* && $typed != *=* ]] || return
        candidates="@OPTIONS@"
    fi
    # --applications takes several values, with commas between them.
    local given=
    [[ $value == *,* ]] && given=${value%,*},
    mapfile -t COMPREPLY < <(compgen -P "${typed%"$value"}$given" -W "$candidates" -- "${value#"$given"}")
    # Bash also splits words at "=", and replaces only the last part, $2: what comes before it is taken off.
    COMPREPLY=("${COMPREPLY[@]#"${typed%"$2"}"}")
}
complete -o default -F _kernel_config kernel-config.py"""


def bash_completion():
    values = CHOICES | dict.fromkeys(SUPPORT_ALIASES, " ".join(get_args(NoneAutoOnOff)))
    values |= {"NR_CPUS": "none auto", "APPLICATIONS": " ".join(APPLICATIONS)}
    listed = "\n".join(
        f'        [--{name.lower().replace("_", "-")}]="{accepted}"' for name, accepted in values.items()
    )
    options = re.findall(r"(?<![\w-])--?[a-z][a-z0-9-]*", USAGE.partition("Options:")[2].partition("Notes:")[0])
    return BASH_COMPLETION.replace("@VALUES@", listed).replace("@OPTIONS@", " ".join(options))


def parse_arguments(argv: list[str]) -> tuple[Options, set[str], Path, str]:
    options: dict[str, Any] = dict(DEFAULTS, ALL_OPTIMIZATIONS=False)
    paths = {"KSRCDIR": "", "CONFIG_FILE": ""}
    supplied: set[str] = set()
    positional: list[str] = []

    def assign(name, value):
        if name == "ALL_OPTIMIZATIONS":
            raise ValueError("ALL_OPTIMIZATIONS does not accept values. Use --all-optimizations without true/false.")
        if name not in DEFAULTS:
            raise ValueError(f"Unknown setting: {name}")
        if DEFAULTS[name] is False:
            if value.lower() not in YES | NO:
                raise ValueError(f"Invalid boolean for {name}: {value}")
            value = value.lower() in YES
        options[name] = value
        supplied.add(name)

    for name in options:
        if os.getenv(name):
            assign(name, os.environ[name])
    args = iter(argv)
    for arg in args:
        if arg in ("-h", "--help"):
            print(USAGE)
            raise SystemExit(0)
        if arg == "--bash-completion":
            print(bash_completion())
            raise SystemExit(0)
        if arg == "--":
            positional.extend(args)
            break
        if arg.startswith("--"):
            flag, eq, value = arg[2:].partition("=")
            if not flag:
                raise ValueError(f"Invalid option: {arg}")
            if flag == "all-optimizations":
                if eq:
                    raise ValueError("--all-optimizations is a flag and does not accept true/false values")
                options.update(PRESET)
                continue
            name = flag.replace("-", "_").upper()
            if name == "NATIVER_ARCH":
                name = "NATIVE_ARCH"
            if not eq:
                following = "true" if DEFAULTS.get(name) is False else next(args, None)
                if following is None:
                    raise ValueError(f"Missing value for --{flag}")
                value = following
            if flag in ("kernel-srcdir", "config-file"):
                paths["KSRCDIR" if flag == "kernel-srcdir" else "CONFIG_FILE"] = value
            else:
                assign(name, value)
        elif "=" in arg:
            assign(*arg.split("=", 1))
        else:
            positional.append(arg)
    if len(positional) > 2:
        raise ValueError("Too many positional arguments: " + " ".join(positional))
    positional += ["", ""]
    tree = Path(paths["KSRCDIR"] or positional[0] or os.getenv("KSRCDIR") or default_tree()).resolve()
    config = paths["CONFIG_FILE"] or positional[1] or os.getenv("CONFIG_FILE", "")
    return Options(**options), supplied, tree, config


def validate_options(o: Options) -> None:
    for name in (
        "CPU_VENDOR_FILTER",
        "VIDEO_SUPPORT",
        "OPTIMIZATION_PROFILE",
        "PLATFORM_DRIVERS",
    ):
        if getattr(o, name).lower() in ("off", "0", ""):
            setattr(o, name, "none")
    for name, choices in CHOICES.items():
        value = getattr(o, name).lower()
        if name == "HOST_TYPE":
            value = {"kvm": "qemu", "native": "baremetal"}.get(value, value)
        if not value and name in (
            "HOST_TYPE",
            "PREEMPT_MODE",
            "TIMER_HZ",
            "SCHED_CACHE_MODE",
            "MGLRU_MODE",
            "NUMA_BALANCING_MODE",
            "NATIVE_CPU",
        ):
            value = DEFAULTS[name]
        if value not in choices.split():
            raise ValueError(f"Invalid {name}: {value} (use {', '.join(choices.split())})")
        setattr(o, name, value)
    for name, aliases in SUPPORT_ALIASES.items():
        value = getattr(o, name).lower()
        if value in YES | aliases:
            value = "on"
        elif value in NO or (name == "UEFI_SUPPORT" and value in ("bios", "legacy")):
            value = "off"
        elif value not in ("", "none", "auto"):
            raise ValueError(f"Invalid {name}: {value} (use none, auto, on, or off)")
        setattr(o, name, value or "none")
    o.NR_CPUS = o.NR_CPUS.lower()
    if o.NR_CPUS in ("off", "keep", ""):
        o.NR_CPUS = "none"
    if not re.fullmatch("none|auto|[1-9][0-9]*", o.NR_CPUS):
        raise ValueError(f"Invalid NR_CPUS: {o.NR_CPUS} (use none, auto, or a positive integer)")
    apps = dict.fromkeys(o.APPLICATIONS.lower().replace("_", "-").replace(",", " ").split())
    disabled = {"none", "off", "0"}
    for app in apps:
        if app not in APPLICATIONS and app not in disabled:
            raise ValueError(f"Invalid APPLICATIONS entry: {app}\nUse: {', '.join(APPLICATIONS)}")
    if apps.keys() & disabled and apps.keys() - disabled:
        raise ValueError("Invalid APPLICATIONS: cannot combine 'none' with app profiles")
    o.applications = [a for a in apps if a not in disabled]
    o.STRICT |= o.VALIDATION_MODE == "strict"
    for name in ("ZSWAP", "ZRAM"):
        compressor = getattr(o, name + "_COMPRESSOR")
        if getattr(o, name) == "off" and compressor != "keep":
            raise ValueError(f"{name}=off conflicts with {name}_COMPRESSOR={compressor}")
    if o.THP == "off" and o.THP_SHMEM != "keep":
        raise ValueError(f"THP=off conflicts with THP_SHMEM={o.THP_SHMEM}")
    if o.THP == "off" and o.THP_TMPFS != "keep":
        raise ValueError(f"THP=off conflicts with THP_TMPFS={o.THP_TMPFS}")
    o.preempt = o.PREEMPT_MODE if o.PREEMPTION == "keep" else o.PREEMPTION
    o.balancing = o.NUMA_BALANCING_MODE if o.NUMA_BALANCING == "keep" else o.NUMA_BALANCING
    if o.preempt == "rt":
        if o.THP not in ("keep", "off"):
            raise ValueError(f"PREEMPTION=rt conflicts with THP={o.THP}")
        if o.THP_SHMEM != "keep":
            raise ValueError(f"PREEMPTION=rt conflicts with THP_SHMEM={o.THP_SHMEM}")
        if o.THP_TMPFS != "keep":
            raise ValueError(f"PREEMPTION=rt conflicts with THP_TMPFS={o.THP_TMPFS}")
        if o.balancing == "on":
            raise ValueError("PREEMPTION=rt conflicts with NUMA balancing=on")
    if o.IOMMU_DOMAIN != "keep" and o.IOMMU_SUPPORT == "off":
        raise ValueError(f"IOMMU_DOMAIN={o.IOMMU_DOMAIN} conflicts with IOMMU_SUPPORT=off")


def symbol_list(raw, setting):
    for token in raw.split(","):
        sym = "".join(token.split()).removeprefix("CONFIG_")
        if not sym and setting == "PROTECTED_CONFIG_SYMBOLS":
            continue
        if not re.fullmatch("[a-zA-Z0-9_]+", sym):
            if setting == "PROTECTED_CONFIG_SYMBOLS":
                raise ValueError(f"Invalid protected symbol: {token}")
            raise ValueError(f"Invalid symbol in {setting}: {sym}")
        yield sym


def split_expression(expr, operator):
    level = start = 0
    for i, char in enumerate(expr):
        if char == "(":
            level += 1
        elif char == ")":
            level -= 1
        elif not level and expr.startswith(operator, i):
            yield expr[start:i].strip()
            start = i + len(operator)
    yield expr[start:].strip()


def wrapped(expr):
    """Whether one pair of parentheses encloses the whole expression."""
    if not (expr.startswith("(") and expr.endswith(")")):
        return False
    depth = 0
    for index, char in enumerate(expr):
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth == 0:
                return index == len(expr) - 1
            if depth < 0:
                return False
    return False


def negate(value):
    return {"y": "n", "n": "y", "m": "m"}[value]


def meet(left, right, operator):
    rank = {"n": 0, "m": 1, "y": 2}
    if operator == "||":
        return left if rank[left] >= rank[right] else right
    return left if rank[left] <= rank[right] else right


def combine(operator, parts):
    """Join tristate values. 'n' wins an AND and 'y' wins an OR, even beside an unknown term."""
    if operator == "&&" and any(part == "n" for part in parts):
        return "n"
    if operator == "||" and any(part == "y" for part in parts):
        return "y"
    if any(part is None for part in parts):
        return None
    result = parts[0]
    for part in parts[1:]:
        result = meet(result, part, operator)
    return result


def conditional_value(left, cond):
    """Value of 'EXPR if COND', which is EXPR || !COND. None means the side is unknown."""
    if cond == "n" or left == "y":
        return "y"
    if cond == "y":
        return left
    if cond == "m" and left in ("n", "m"):
        # !m is m, so the dependency stays at module level.
        return "m"
    return None


def split_conditional(expr):
    """Split 'EXPR if COND' at the top-level if. None when there is none."""
    depth = 0
    for index, char in enumerate(expr):
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
        elif depth == 0 and expr.startswith(" if ", index):
            left, cond = expr[:index].strip(), expr[index + 4 :].strip()
            if left and cond:
                return left, cond
    return None


def expr_value(expr, values, depth=0):
    """'y', 'm' or 'n' of a Kconfig expression, or None when it cannot be decided.

    A symbol missing from the config counts as 'n'. Comparisons, macros and the
    other forms are left to olddefconfig. 'depends on EXPR if COND' constrains
    the symbol only while COND is set, which is EXPR || !COND.
    """
    if depth > 12:
        return None
    expr = expr.strip()
    if not expr:
        return None
    conditional = split_conditional(expr)
    if conditional:
        left, cond = conditional
        return conditional_value(expr_value(left, values, depth + 1), expr_value(cond, values, depth + 1))
    for operator in ("||", "&&"):
        terms = list(split_expression(expr, operator))
        if len(terms) > 1:
            return combine(operator, [expr_value(term, values, depth + 1) for term in terms])
    if wrapped(expr):
        return expr_value(expr[1:-1], values, depth + 1)
    if expr.startswith("!"):
        value = expr_value(expr[1:], values, depth + 1)
        return None if value is None else negate(value)
    # A comparison or a macro is one leaf. Split it off above so a sibling term can still be decided.
    if any(token in expr for token in ("=", "<", ">", "$", '"', "'")):
        return None
    if expr in ("y", "m", "n"):
        return expr
    if re.fullmatch(r"\w+", expr):
        value = values.get(expr, "n")
        return value if value in ("y", "m", "n") else None
    return None


def condition_holds(expr, values):
    """False only when a select condition is provably off.

    An expression that cannot be decided stays active, so a prune does not turn
    off a symbol that olddefconfig may force back on.
    """
    return not expr or expr_value(expr, values) != "n"


def reverse_dependency(prop, keyword):
    """(symbol, condition or None) of a select or imply line, or None when it is not one."""
    body = prop.split("#", 1)[0].strip()
    match = re.fullmatch(rf"{keyword}\s+(\w+)(?:\s+if\s+(\S(?:.*\S)?))?", body)
    if not match:
        return None
    return match[1], match[2].strip() if match[2] else None


def failing_terms(expr, values, depth=0):
    """The symbols that make an expression already known to be 'n'."""
    expr = expr.strip()
    conditional = split_conditional(expr)
    if conditional:
        return failing_terms(conditional[0], values, depth + 1)
    for operator in ("||", "&&"):
        terms = list(split_expression(expr, operator))
        if len(terms) > 1:
            failed = [
                term
                for piece in terms
                if expr_value(piece, values, depth + 1) == "n"
                for term in failing_terms(piece, values, depth + 1)
            ]
            return failed or [expr]
    if wrapped(expr):
        return failing_terms(expr[1:-1], values, depth + 1)
    if expr.startswith("!") and re.fullmatch(r"\w+", expr[1:].strip()):
        sym = expr[1:].strip()
        return [f"{sym}={values.get(sym, 'n')}"]
    if re.fullmatch(r"\w+", expr) and expr not in ("y", "m", "n"):
        return [f"{expr}={values.get(expr, 'n')}"]
    return [expr]


def unmet_terms(expr, values, depth=0):
    """Symbols that provably make expr 'n'. Unknown or satisfied expressions yield nothing.

    Kconfig itself resolves comparisons and macros. 'depends on EXPR if COND'
    (Linux 7.0) fails only when COND is 'y' and EXPR is 'n'.
    """
    if depth > 12 or expr_value(expr, values, depth) != "n":
        return []
    return failing_terms(expr, values, depth)


def show_changes(before, after):
    ignored = {
        "CC_VERSION_TEXT",
        "AS_VERSION",
        "RUSTC_LLVM_VERSION",
        "RUSTC_VERSION",
        "LD_VERSION",
        "PAHOLE_VERSION",
    }
    count = 0
    for sym in sorted((before.keys() | after.keys()) - ignored):
        old, new = before.get(sym, "n"), after.get(sym, "n")
        if old != new:
            print(f"  CONFIG_{sym}: {old} -> {new}")
            count += 1
    if not count:
        print("No changes.")


# Room for the files that a compiler test makes, or for a new and an old copy of a large .config.
KCONFIG_SPACE = 1 << 20


def build_directory(tree):
    """Where make runs, and with it the compiler tests of Kconfig."""
    return tree / os.getenv("KBUILD_OUTPUT", "")


def commit_config(original, work, baseline):
    if original.read_bytes() != baseline:
        raise ValueError("Original config changed during execution; refusing to overwrite it")
    if work.read_bytes() == baseline:
        print("No changes.")
        return
    print(f"==> Changes for {original}")
    show_changes(config_values(original), config_values(work))
    stamp = time.strftime("%Y%m%d-%H%M%S")
    stat = original.stat()
    try:
        os.chown(work, stat.st_uid, stat.st_gid)
    except PermissionError:
        raise ValueError(f"Cannot keep the owner and group of {original}: run as its owner or as root") from None
    shutil.copymode(original, work)
    with tempfile.NamedTemporaryFile(
        dir=original.parent, prefix=f"{original.name}.bak.{stamp}.", delete=False
    ) as backup:
        backup.write(baseline)
    os.chown(backup.name, stat.st_uid, stat.st_gid)
    shutil.copystat(original, backup.name)
    if original.read_bytes() != baseline:
        raise ValueError("Original config changed during execution; refusing to overwrite it")
    work.replace(original)
    print(
        f"Backup: {backup.name}\nDone. Review changes with:\n  diff -u {shlex.quote(backup.name)} {shlex.quote(str(original))}"
    )


PRUNE_PATTERNS = {
    "LEGACY": (
        re.compile(
            r"(legacy|deprecated|obsolete|backwards?[\s-]?compat|compatibility layer|(^|[^a-z])old([^a-z]|$))",
            re.IGNORECASE,
        ),
        (
            "DRM_FBDEV_EMULATION",
            "DRM_AMD_DC_DCE",
            "SYSFB_SIMPLEFB",
            "CEPH_FS_INLINE_DATA",
        ),
    ),
    "DEBUG_TRACE": (
        re.compile(
            r"(debug|tracing|trace|kgdb|kdb|kprobe|uprobe|sanitizer|gcov|coverage|fault[- ]?injection|runtime testing|developer use only|only be enabled for testing|intended for testing|testing purposes|test only|not suitable for production|not for use in production|not be enabled in production|do not use (it )?on production|do not enable on production|production (systems?|kernels?|builds?))",
            re.IGNORECASE,
        ),
        (
            "PROC_MEM_FORCE_PTRACE",
            "IPV6_IOAM6_LWTUNNEL",
            "IP_NF_RAW",
            "IP6_NF_RAW",
            "DEBUG_INFO_NONE",
            "DEBUG_INFO_COMPRESSED_NONE",
            "BRANCH_PROFILE_NONE",
            # Who can open debugfs: without one of them Kconfig goes back to everyone.
            "DEBUG_FS_ALLOW_ALL",
            "DEBUG_FS_ALLOW_NONE",
            "DEBUG_FS_DISALLOW_MOUNT",
            # Calculates the versions of module symbols.
            "GENDWARFKSYMS",
        ),
    ),
    "HARDENING": (
        re.compile(
            r"(hardening|hardened|mitigations? for cpu vulnerabilities|stack protector|shadow stack|fortify|control flow integrity|kcfi|strict kernel rwx|strict module rwx|memory protection keys|remove the kernel mapping in user mode|reset memory attack mitigation)",
            re.IGNORECASE,
        ),
        ("QCOM_RPMH", "INIT_STACK_NONE", "RANDSTRUCT_NONE"),
    ),
    "SELFTEST": (
        re.compile(
            r"(self[- ]?tests?|selftest|kunit tests?|boot[- ]time self[- ]tests?|unit tests?|test for )",
            re.IGNORECASE,
        ),
        (),
    ),
    "DANGEROUS": (re.compile(r"(dangerous|unsafe)", re.IGNORECASE), ()),
    "COVERAGE": (
        re.compile(
            r"(gcov|coverage|kernel profiling|code profiling|function profiler|branch profil|profile guided optimi[sz]ation|profile all if conditionals|likely/unlikely profiler)",
            re.IGNORECASE,
        ),
        ("BRANCH_PROFILE_NONE",),
    ),
    "FAULT_INJECTION": (
        re.compile(
            r"(fault[- ]?injection|fault injector|inject faults?|simulate io errors|failure injection|error[- ]?inj)",
            re.IGNORECASE,
        ),
        (),
    ),
}
VENDOR_FILES = {
    "arch/x86/Kconfig",
    "arch/x86/Kconfig.cpu",
    "arch/x86/events/Kconfig",
    "arch/x86/kvm/Kconfig",
    "drivers/cpufreq/Kconfig.x86",
    "drivers/dma/Kconfig",
    "drivers/dma/amd/Kconfig",
    "drivers/edac/Kconfig",
    "drivers/idle/Kconfig",
    "drivers/iommu/amd/Kconfig",
    "drivers/iommu/intel/Kconfig",
    "drivers/pinctrl/intel/Kconfig",
    "drivers/platform/x86/amd/Kconfig",
    "drivers/platform/x86/amd/hfi/Kconfig",
    "drivers/platform/x86/amd/hsmp/Kconfig",
    "drivers/platform/x86/amd/pmc/Kconfig",
    "drivers/platform/x86/amd/pmf/Kconfig",
    "drivers/platform/x86/intel/Kconfig",
    "drivers/platform/x86/intel/atomisp2/Kconfig",
    "drivers/platform/x86/intel/ifs/Kconfig",
    "drivers/platform/x86/intel/int1092/Kconfig",
    "drivers/platform/x86/intel/int3472/Kconfig",
    "drivers/platform/x86/intel/pmc/Kconfig",
    "drivers/platform/x86/intel/pmt/Kconfig",
    "drivers/platform/x86/intel/speed_select_if/Kconfig",
    "drivers/platform/x86/intel/telemetry/Kconfig",
    "drivers/platform/x86/intel/uncore-frequency/Kconfig",
    "drivers/platform/x86/intel/wmi/Kconfig",
    "drivers/thermal/intel/Kconfig",
    "drivers/virt/coco/tdx-guest/Kconfig",
    "drivers/virt/coco/sev-guest/Kconfig",
}
DEPRECATED = {
    "HID_THINGM": "HID_LED",
    "AK09911": "AK8975",
    "USB_EHCI_TEGRA": "USB_CHIPIDEA_TEGRA",
    "USB_OHCI_HCD_OMAP3": "USB_OHCI_HCD_PLATFORM",
    "SND_SOC_INTEL_GLK_DA7219_MAX98357A_MACH": "SND_SOC_INTEL_SOF_DA7219_MACH",
    "SND_SOC_INTEL_GLK_RT5682_MAX98357A_MACH": "SND_SOC_INTEL_SOF_RT5682_MACH",
    "SND_SOC_INTEL_CML_LP_DA7219_MAX98357A_MACH": "SND_SOC_INTEL_SOF_DA7219_MACH",
    "SND_SOC_INTEL_SOF_CML_RT1011_RT5682_MACH": "SND_SOC_INTEL_SOF_RT5682_MACH",
}

APP_DRIVERS = {
    "desktop": (
        "NET UNIX INET NAMESPACES USER_NS PID_NS IPC_NS UTS_NS NET_NS SECCOMP SECCOMP_FILTER "
        "CGROUPS MEMCG CGROUP_PIDS CGROUP_SCHED FAIR_GROUP_SCHED CFS_BANDWIDTH FUTEX EPOLL "
        "EVENTFD SIGNALFD TIMERFD INOTIFY_USER FANOTIFY UNIX98_PTYS INPUT INPUT_EVDEV "
        "INPUT_UINPUT HID HIDRAW USB_SUPPORT USB USB_HID DRM SYNC_FILE"
    ),
    "multimedia": (
        "SOUND SND SND_PCM SND_TIMER SND_HRTIMER HIGH_RES_TIMERS USB_SUPPORT USB SND_USB "
        "MEDIA_SUPPORT MEDIA_CAMERA_SUPPORT MEDIA_USB_SUPPORT VIDEO_DEV INPUT HID HIDRAW USB_HID"
    ),
    "rocm": "PCI DRM HSA_AMD DRM_AMDGPU_USERPTR MEMORY_HOTPLUG MEMORY_HOTREMOVE ZONE_DEVICE DEVICE_PRIVATE HSA_AMD_SVM",
    "nebula": "NET INET TUN",
    "warp": (
        "NET INET IPV6 TUN IP_ADVANCED_ROUTER IP_MULTIPLE_TABLES IPV6_MULTIPLE_TABLES NETFILTER "
        "NF_TABLES NF_TABLES_INET NF_TABLES_IPV4 NF_TABLES_IPV6 NFT_REJECT NFT_REJECT_INET"
    ),
    "samba": (
        "CIFS CIFS_XATTR CIFS_UPCALL CIFS_DFS_UPCALL DNS_RESOLVER KEYS KEY_DH_OPERATIONS "
        "CRYPTO_MD4 CRYPTO_MD5 CRYPTO_HMAC CRYPTO_SHA256 CRYPTO_SHA512 CRYPTO_AES CRYPTO_CMAC "
        "CRYPTO_DES"
    ),
    "firehol": "NF_TABLES NF_TABLES_IPV4 NF_TABLES_IPV6 IP_SET",
    "firewalld": (
        "NETFILTER NETFILTER_ADVANCED NETFILTER_XTABLES NF_CONNTRACK NF_NAT NF_TABLES "
        "NF_TABLES_INET NF_TABLES_IPV4 NF_TABLES_IPV6 NF_TABLES_ARP IP_SET NFT_CT NFT_NAT NFT_MASQ NFT_REDIR NFT_REJECT "
        "NFT_REJECT_INET NFT_FIB NFT_FIB_INET NFT_FIB_IPV4 NFT_FIB_IPV6 IP_NF_IPTABLES "
        "IP6_NF_IPTABLES"
    ),
    "openvswitch": "MPLS NF_CONNTRACK NETFILTER",
    "ceph": "CEPH_LIB CEPH_FS CRYPTO LIBCRC32C",
    "nfs-client": "NFS_FS NFS_V3 NFS_V4 NFS_V4_1 NFS_V4_2 SUNRPC SUNRPC_GSS LOCKD LOCKD_V4 GRACE_PERIOD DNS_RESOLVER",
    "nfs-server": (
        "NFSD NFSD_V3_ACL NFSD_V4 NFSD_PNFS NFSD_BLOCKLAYOUT NFSD_SCSILAYOUT SUNRPC SUNRPC_GSS "
        "LOCKD LOCKD_V4 GRACE_PERIOD EXPORTFS FSNOTIFY"
    ),
    "openvpn": (
        "TUN CRYPTO_USER_API CRYPTO_USER_API_AEAD CRYPTO_USER_API_SKCIPHER CRYPTO_USER_API_HASH "
        "CRYPTO_AES CRYPTO_GCM CRYPTO_SHA256"
    ),
    "wireguard": "WIREGUARD CRYPTO_CHACHA20POLY1305 CRYPTO_CURVE25519 CRYPTO_LIB_CHACHA20POLY1305",
    "docker": (
        "NAMESPACES UTS_NS IPC_NS USER_NS PID_NS NET_NS CGROUPS BPF_SYSCALL CGROUP_BPF CGROUP_CPUACCT "
        "CGROUP_DEVICE CGROUP_FREEZER CGROUP_PIDS CGROUP_SCHED CFS_BANDWIDTH FAIR_GROUP_SCHED "
        "MEMCG BLK_CGROUP POSIX_MQUEUE VETH BRIDGE NETFILTER NETFILTER_ADVANCED BRIDGE_NETFILTER OVERLAY_FS NF_CONNTRACK "
        "NF_NAT NF_TABLES NF_TABLES_IPV4 NF_TABLES_IPV6 NFT_CT NFT_NAT NFT_MASQ NETFILTER_XTABLES "
        "IP_NF_IPTABLES IP6_NF_IPTABLES VXLAN"
    ),
    "qemu": "KVM KVM_X86 KVM_VFIO TUN BRIDGE HUGETLBFS VHOST_MENU VSOCKETS",
    "atop": "TASKSTATS TASK_DELAY_ACCT PSI SCHEDSTATS PROC_EVENTS",
    "bmon": "PACKET PACKET_DIAG NETLINK_DIAG INET_DIAG UNIX_DIAG",
    "btop": "TASKSTATS TASK_DELAY_ACCT PSI",
    "htop": "TASKSTATS TASK_DELAY_ACCT PSI",
    "iotop-c": "TASKSTATS TASK_DELAY_ACCT TASK_IO_ACCOUNTING PSI",
    "cryptsetup": (
        "BLK_DEV_DM DM_CRYPT CRYPTO CRYPTO_USER_API CRYPTO_USER_API_AEAD CRYPTO_USER_API_SKCIPHER "
        "CRYPTO_USER_API_HASH CRYPTO_AES CRYPTO_XTS CRYPTO_SHA256"
    ),
    "multipath": "BLOCK MD",
    "rasdaemon": "RAS PCIEPORTBUS PCIEAER FTRACE ENABLE_DEFAULT_TRACERS TRACING TRACEPOINTS EVENT_TRACING BRANCH_PROFILE_NONE",
    "python": "CROSS_MEMORY_ATTACH DNOTIFY",
}

APP_OPTIONAL = {
    "desktop": "FUSE_FS",
    "multimedia": "SND_USB_AUDIO USB_VIDEO_CLASS",
    "rocm": "DRM_AMDGPU",
}

IPTABLES_LEGACY = (
    "NETFILTER NETFILTER_ADVANCED NETFILTER_XTABLES NETFILTER_XTABLES_LEGACY NF_CONNTRACK "
    "NF_NAT IP_NF_IPTABLES IP6_NF_IPTABLES IP_NF_IPTABLES_LEGACY IP6_NF_IPTABLES_LEGACY "
    "IP_NF_FILTER IP6_NF_FILTER IP_NF_MANGLE IP6_NF_MANGLE IP_NF_RAW IP6_NF_RAW IP_NF_NAT "
    "IP6_NF_NAT NETFILTER_XT_TARGET_MASQUERADE NETFILTER_XT_TARGET_HL"
)
APP_MODULES = {
    "iptables-legacy": IPTABLES_LEGACY,
    "firehol": IPTABLES_LEGACY
    + (
        " NFT_CT NFT_NAT NFT_MASQ NFT_REDIR NETFILTER_XT_MATCH_CONNTRACK NETFILTER_XT_MATCH_COMMENT "
        "NETFILTER_XT_MATCH_ADDRTYPE NETFILTER_XT_SET "
        "NETFILTER_XT_TARGET_REDIRECT NETFILTER_XT_TARGET_LOG NETFILTER_XT_TARGET_CT "
        "NETFILTER_XT_TARGET_TCPMSS NETFILTER_XT_TARGET_DSCP NETFILTER_XT_TARGET_NETMAP "
        "NETFILTER_XT_TARGET_NFLOG NETFILTER_XT_MARK NETFILTER_XT_CONNMARK "
        "NETFILTER_XT_MATCH_MULTIPORT NETFILTER_XT_MATCH_LIMIT NETFILTER_XT_MATCH_STATE "
        "NETFILTER_XT_MATCH_OWNER NETFILTER_XT_MATCH_MAC "
        "NETFILTER_XT_MATCH_IPRANGE NETFILTER_XT_MATCH_RECENT NETFILTER_XT_MATCH_HASHLIMIT "
        "NETFILTER_XT_MATCH_CONNLIMIT NETFILTER_XT_MATCH_HELPER NETFILTER_XT_MATCH_PKTTYPE "
        "NF_CONNTRACK_FTP NF_NAT_FTP IP_NF_TARGET_NETMAP IP_NF_TARGET_REDIRECT IP_NF_TARGET_TTL "
        "IP6_NF_TARGET_HL"
    ),
    "openvswitch": "OPENVSWITCH VXLAN GENEVE NET_IPGRE_DEMUX",
    "docker": (
        "NFT_COMPAT NETFILTER_XT_MATCH_ADDRTYPE NETFILTER_XT_MATCH_CONNTRACK NETFILTER_XT_NAT "
        "NETFILTER_XT_TARGET_MASQUERADE"
    ),
    "qemu": "VFIO VHOST_NET VHOST_VSOCK",
    "multipath": "BLK_DEV_DM DM_MULTIPATH DM_MULTIPATH_QL DM_MULTIPATH_ST DM_MULTIPATH_HST DM_MULTIPATH_IOA DM_UEVENT",
}
MEMORY_DRIVERS = {
    "EDAC_AMD64",
    "EDAC_IE31200",
    "EDAC_SBRIDGE",
    "EDAC_SKX",
    "EDAC_I10NM",
    "AMD_ATL",
}
IE31200_BRIDGES = {
    "0108",
    "010c",
    "0150",
    "0158",
    "015c",
    "0c04",
    "0c08",
    "190f",
    "1918",
    "191f",
    "3e00",
    "3e0f",
    "3e18",
    "3e1f",
    "3e30",
    "3e31",
    "3e32",
    "3e33",
    "3ec2",
    "3ec6",
    "3eca",
    "4630",
    "4639",
    "463c",
    "4640",
    "4642",
    "4643",
    "4648",
    "4660",
    "4668",
    "590f",
    "5918",
    "a700",
    "a702",
    "a703",
    "a704",
    "a731",
    "a732",
    "a733",
    "a740",
    "a741",
    "a744",
    "a745",
}

# Intel VT-d capability registers, as cap_pi_support() and ecap_ir_support() read them.
VTD_CAP_POSTED_INTERRUPTS = 1 << 59
VTD_ECAP_INTERRUPT_REMAPPING = 1 << 3

DRIVER_PARENTS = {
    "drivers/net/ethernet/": "NET NETDEVICES ETHERNET",
    "drivers/net/wireless/": "NET NETDEVICES WIRELESS WLAN CFG80211 MAC80211",
    "drivers/net/usb/": "NET NETDEVICES USB_SUPPORT USB USB_NET_DRIVERS",
    "drivers/net/phy/": "NET NETDEVICES PHYLIB",
    "drivers/usb/": "USB_SUPPORT USB",
    "drivers/ata/": "BLOCK SCSI ATA",
    "drivers/nvme/": "BLOCK",
    "drivers/mmc/": "MMC",
    "drivers/md/": "BLOCK MD",
    "drivers/input/": "INPUT",
    "drivers/tty/serial/8250/": "TTY SERIAL_8250",
    "drivers/tty/": "TTY",
    "drivers/hid/": "INPUT HID",
    "drivers/char/tpm/": "TCG_TPM",
    "drivers/i2c/": "I2C",
    "drivers/spi/": "SPI",
    "drivers/gpio/": "GPIOLIB",
    "drivers/pinctrl/": "PINCTRL",
    "drivers/hwmon/": "HWMON",
    "drivers/power/": "POWER_SUPPLY",
    "drivers/powercap/": "POWERCAP",
    "drivers/thermal/": "THERMAL",
    "drivers/watchdog/": "WATCHDOG",
    "drivers/bluetooth/": "NET BT",
    "drivers/rtc/": "RTC_CLASS",
    "drivers/gpu/drm/": "DRM",
    "drivers/dma/": "DMADEVICES",
    "drivers/crypto/": "CRYPTO CRYPTO_HW",
    "drivers/media/": "MEDIA_SUPPORT",
    "drivers/thunderbolt/": "USB4",
    "drivers/infiniband/": "INFINIBAND",
    "drivers/platform/x86/": "X86_PLATFORM_DEVICES",
    "drivers/acpi/": "ACPI",
    "sound/": "SOUND SND",
    "drivers/scsi/": "BLOCK SCSI",
}


class KernelConfig:
    def __init__(self, tree: Path, original: Path, options: Options, supplied: set[str]) -> None:
        self.tree = tree
        self.original = original
        self.options = options
        self.supplied = supplied
        self.host = Host(os.getenv("KC_HOST_ROOT") or "/")
        self.arch = source_arch(os.getenv("ARCH") or platform.machine())
        self.native = not os.getenv("CROSS_COMPILE") and self.arch == source_arch(platform.machine())
        self.types: dict[str, str] = {}
        self.prompts: defaultdict[str, list[str]] = defaultdict(list)
        self.depends: defaultdict[str, list[str]] = defaultdict(list)
        # Each symbol maps to (origin, condition or None). imply is weaker than
        # select: a prompt can still turn the symbol off, so it is not a reason to keep it.
        self.selectors: defaultdict[str, list[tuple[str, str | None]]] = defaultdict(list)
        self.implies: defaultdict[str, list[tuple[str, str | None]]] = defaultdict(list)
        self.prune_groups: defaultdict[str, set[str]] = defaultdict(set)
        self.patterns = {name: rule for name, rule in PRUNE_PATTERNS.items() if getattr(options, "PRUNE_" + name)}
        self.vendor_symbols: defaultdict[str, set[str]] = defaultdict(set)
        self.defined: set[str] = set()
        # The members of its Kconfig choice, itself included, for each symbol in one.
        self.choices: dict[str, set[str]] = {}
        self.requests: dict[str, str] = {}
        self.kept: set[str] = set()
        self.exact: set[str] = set()
        self.issues: list[str] = []
        self.overrides: dict[str, str] = {}
        self.required_initrd: list[str] = []
        self.evidence: InitramfsEvidence | None = None
        self.module_map: defaultdict[str, set[str]] | None = None
        self.ecc: str | None = None

    def load_metadata(self):
        # Track definitions on all architectures for diagnostics, but only use
        # properties from the target architecture when changing the config.
        for path in kconfig_files(self.tree, "all"):
            rel = path.relative_to(self.tree)
            if rel.parts[0] == "arch" and len(rel.parts) > 2 and rel.parts[1] != self.arch:
                self.defined.update(
                    re.findall(
                        r"^\s*(?:menuconfig|config)\s+(\w+)",
                        path.read_text(errors="replace"),
                        re.MULTILINE,
                    )
                )
                continue
            choices: defaultdict[int, set[str]] = defaultdict(set)
            for block in blocks(path):
                sym = block["symbol"]
                self.defined.add(sym)
                if block["choice"]:
                    self.choices[sym] = choices[block["choice"]]
                    self.choices[sym].add(sym)
                if block["type"]:
                    self.types[sym] = block["type"]
                for _, prop in block["properties"]:
                    selected = reverse_dependency(prop, "select")
                    implied = reverse_dependency(prop, "imply")
                    if selected:
                        self.selectors[selected[0]].append((sym, selected[1]))
                    elif implied:
                        self.implies[implied[0]].append((sym, implied[1]))
                    elif prop.startswith("depends on "):
                        self.depends[sym].append(prop[11:].split("#")[0].strip())
                    elif re.match(r"(bool|tristate|string|int|hex|prompt)\s", prop):
                        match = QUOTED.match(prop.split(maxsplit=1)[1])
                        if match:
                            guard = match[3].partition("#")[0].strip()
                            self.prompts[sym].append(guard.removeprefix("if ").strip() or "y")
                self.classify(rel.as_posix(), block)

    def verify(self):
        failures = [f"Unmet request: {issue}" for issue in self.issues]
        for sym, wanted in self.requests.items():
            actual = self.value(sym)
            # Built-in or module: either one gives a profile the support it asked for.
            if actual == wanted or (sym not in self.exact and {actual, wanted} == {"y", "m"}):
                continue
            # Kconfig hides it once any other tracer turns tracing on.
            if sym == "ENABLE_DEFAULT_TRACERS" and sym not in self.exact and self.enabled("GENERIC_TRACER"):
                continue
            hint = ""
            if wanted == "n":
                parts = []
                active = [f"{s}={self.value(s)}" for s in self.selectors_of(sym, enabled=True)]
                implied = [f"{s}={self.value(s)}" for s in self.selectors_of(sym, enabled=True, table=self.implies)]
                if active:
                    parts.append("selected by: " + ", ".join(active))
                if implied:
                    parts.append("implied by: " + ", ".join(implied))
                if parts:
                    hint = "; " + "; ".join(parts)
            else:
                for expr in self.depends[sym]:
                    unmet = unmet_terms(expr, self.values)
                    if unmet:
                        hint = f"; depends on {expr}; unmet: {', '.join(unmet)}"
                        break
            failures.append(
                f"Unmet request: CONFIG_{sym} requested={wanted} final={actual} (check Kconfig dependencies/choices{hint})"
            )
        failures.extend(
            f"Protected symbol changed: CONFIG_{sym} before={self.before.get(sym, '__absent__')} final={self.values.get(sym, '__absent__')}"
            for sym in self.protected
            if self.before.get(sym, "n") != self.value(sym)
        )
        for issue in failures:
            warn(issue)
        if failures:
            if self.options.STRICT:
                raise ValueError(f"Strict validation failed ({len(failures)} issues); original config was not modified")
            warn(f"Validation: {len(failures)} unmet requests/protected changes; use --strict to reject them.")
        else:
            print(f"==> Validation passed: {len(self.requests)} requested CONFIG values are effective")

    def inspect_initramfs(self):
        o = self.options
        auto = o.INITRD_COMPRESSION == "auto"
        disabled = o.INITRAMFS_GENERATOR == "none" and not o.INITRAMFS_IMAGE
        if disabled:
            if o.INITRAMFS_CONFIG or o.INITRAMFS_COMPRESSION != "auto":
                raise ValueError("Producer config/compression requires an initramfs generator")
            if not auto:
                return
        self.evidence = Inspector(self.host.root).discover(
            o.INITRAMFS_GENERATOR,
            o.INITRAMFS_CONFIG,
            o.INITRAMFS_IMAGE,
            o.INITRAMFS_COMPRESSION,
            auto,
        )
        if auto:
            # An image that cannot reach the root still needs its decoder, and has its own message in the report.
            unknown = [found for found in blocking_issues(self.evidence["issues"]) if not found["root"]]
            if self.evidence["needs_initrd"] and not unknown:
                self.required_initrd = ["BLK_DEV_INITRD"] + [
                    "RD_" + fmt.upper() for fmt in self.evidence["required_formats"]
                ]
            elif disabled:
                raise ValueError(
                    "INITRD_COMPRESSION=auto requires a generator, an initramfs image or initrd files that the bootloader loads"
                )
            else:
                self.issues.append("Cannot infer initramfs decoder requirements")

    def verify_initramfs(self):
        if self.evidence is None:
            print("Initramfs compression: not checked (--initramfs-generator=none)")
            return
        result = evaluate(self.evidence, self.values)
        render(result, self.values)
        if blocking_issues(result["issues"]):
            if self.options.STRICT:
                raise ValueError("Strict initramfs validation failed; original config was not modified")
            warn("Warning: initramfs compatibility is not established; use --strict to reject this result.")

    def run(self):
        o = self.options
        if self.native and o.NATIVE_ARCH:
            if "NATIVE_CPU" not in self.supplied:
                o.NATIVE_CPU = "auto"
            if "PLATFORM_DRIVERS" not in self.supplied:
                o.PLATFORM_DRIVERS = "auto"
        elif o.NATIVE_ARCH:
            print("==> Native hardware detection skipped for cross compilation or a different target architecture")
        baseline = self.original.read_bytes()
        self.before = parse_config(baseline.decode())
        self.values = self.before.copy()
        validate_options(o)
        self.native_allowed = {name for name in self.supplied if getattr(o, name) in ("on", "auto")}
        self.resolve_host()
        for setting, value in (
            ("DISABLE_SYMBOLS", "n"),
            ("MODULE_SYMBOLS", "m"),
            ("ENABLE_SYMBOLS", "y"),
        ):
            raw = getattr(o, setting)
            if raw and raw != "none":
                for sym in symbol_list(raw, setting):
                    if self.overrides.setdefault(sym, value) != value:
                        raise ValueError(f"Conflicting explicit values for CONFIG_{sym}")
        self.protected = set(symbol_list(o.PROTECTED_CONFIG_SYMBOLS, "PROTECTED_CONFIG_SYMBOLS"))
        self.inspect_initramfs()
        if o.CHECK:
            self.verify_initramfs()
            print("Check passed: inputs and kernel tree prerequisites are valid. No files were modified.")
            return
        self.load_metadata()
        with tempfile.TemporaryDirectory(
            prefix=".kernel-config.", dir=None if o.DRY_RUN else self.original.parent
        ) as tmp:
            self.work = Path(tmp) / "config"
            self.work.write_bytes(baseline)
            print(f"Working on temporary config: {self.work}")
            self.configure()
            print("==> Running olddefconfig to normalize dependencies")
            self.refresh()
            self.verify()
            self.verify_initramfs()
            if self.native and not self.enabled("BLK_DEV_INITRD"):
                images = bootloader_images(self.host.root)[0]
                if images:
                    warn(
                        f"Warning: the bootloader passes {', '.join(map(str, images))} to every kernel, but CONFIG_BLK_DEV_INITRD is off: this kernel ignores them. --initrd-compression=auto adds initrd support and the decoders they need."
                    )
            caps = ("UCLAMP_TASK", "UCLAMP_TASK_GROUP", "SCHED_AUTOGROUP")
            print("Scheduler capabilities for the next build: " + ", ".join(f"{s}={self.value(s)}" for s in caps))
            print("These capabilities do not establish a measured performance improvement.")
            if o.DRY_RUN:
                print(f"==> Dry-run changes for {self.original}")
                show_changes(self.before, self.values)
                print("Dry-run complete. Original config was not modified; active module probes were skipped.")
            else:
                commit_config(self.original, self.work, baseline)

    def refresh(self):
        # Kconfig reads a compiler test that finds the disk full as "not supported", and does not check its own output.
        for folder in (build_directory(self.tree), self.work.parent):
            try:
                with tempfile.TemporaryFile(dir=folder) as probe:
                    probe.write(bytes(KCONFIG_SPACE))
            except OSError as exc:
                raise ValueError(f"Cannot write in {folder}: {exc.strerror}") from None
        subprocess.run(
            ["make", f"KCONFIG_CONFIG={self.work}", "olddefconfig"],
            cwd=self.tree,
            stdout=subprocess.DEVNULL,
            check=True,
        )
        if not self.work.is_file():
            raise ValueError(f"Cannot read config: {self.work}")
        self.values = config_values(self.work)

    def value(self, sym):
        return self.values.get(sym, "n")

    def enabled(self, sym):
        return self.value(sym) == "y"

    def available(self, sym):
        return sym in self.defined and not any(unmet_terms(expr, self.values) for expr in self.depends[sym])

    def set_value(self, sym, value, *, explicit=False):
        """Preserve existing modules for profile requests. Explicit requests require an exact match."""
        if explicit:
            self.exact.add(sym)
        if sym not in self.defined:
            if explicit:
                self.issues.append(f"CONFIG_{sym} is not defined in this kernel tree")
            return
        if value in ("y", "m", "n") and self.types.get(sym) not in ("bool", "tristate"):
            if explicit:
                self.issues.append(f"CONFIG_{sym} is not a bool/tristate symbol")
            else:
                print(f"Skipping non-toggle symbol: CONFIG_{sym}")
            return
        if value == "m" and self.types[sym] != "tristate":
            self.issues.append(f"CONFIG_{sym} cannot be built as a module")
            return
        if sym in self.protected:
            if explicit:
                self.requests[sym] = value
            print(f"Skipping protected symbol: CONFIG_{sym}")
            return
        if value == "y" and not explicit and self.before.get(sym) == "m":
            print(f"Enabling: CONFIG_{sym} (kept as module)")
            value = "m"
        op, label = {
            "y": ("--enable", "Enabling"),
            "m": ("--module", "Modularizing"),
            "n": ("--disable", "Disabling"),
        }.get(value, ("--set-val", "Setting"))
        args = [op, sym]
        if op == "--set-val":
            args.append(value)
        print(f"{label}: CONFIG_{sym}" + (f"={value}" if len(args) == 3 else ""))
        # A request already satisfied can still be undone by olddefconfig.
        # Avoid a redundant scripts/config invocation but always validate it.
        if self.values.get(sym) != value:
            # The first 6.12 releases only accept --file as the first argument.
            cmd = [self.tree / "scripts/config", "--file", self.work, "--keep-case", *args]
            if subprocess.run(cmd, cwd=self.tree, check=False).returncode:
                raise ValueError("scripts/config failed: " + " ".join(args))
        self.values[sym] = self.requests[sym] = value

    def enable(self, names):
        for sym in sorted(set(names.split())):
            self.set_value(sym, "y")

    def disable(self, names):
        for sym in sorted(set(names.split())):
            self.set_value(sym, "n")

    def parents(self, names):
        refresh = any(s in self.defined and s not in self.protected and not self.enabled(s) for s in names.split())
        self.enable(names)
        if refresh:
            self.refresh()

    def if_unset(self, names):
        self.enable(" ".join(s for s in names.split() if self.value(s) == "n"))

    def request(self, sym, value="y"):
        self.set_value(sym, value, explicit=True)

    def refused(self, sym):
        """Whether the user turns it off with --disable-symbols."""
        return self.overrides.get(sym) == "n"

    def require(self, names):
        missing = [s for s in names.split() if s not in self.defined]
        self.issues.extend(f"CONFIG_{s} is not defined in this kernel tree" for s in missing)
        return not missing

    def others(self, sym):
        """The other members of its Kconfig choice, as this tree declares it."""
        return sorted(self.choices.get(sym, set()) - {sym})

    def choice(self, selected, keep=()):
        """Request a member of a Kconfig choice and turn off the others, except those to keep."""
        if not self.require(selected):
            return
        others = [s for s in self.others(selected) if s not in keep]
        for s in [selected, *others]:
            if s in self.protected and self.value(s) != ("y" if s == selected else "n"):
                self.issues.append(f"choice CONFIG_{selected} conflicts with protected CONFIG_{s}")
                return
        for s in others:
            self.request(s, "n")
        self.request(selected)

    def protected_choice(self, sym):
        """Whether the user protects the enabled member of this one's choice."""
        return any(s in self.protected and self.enabled(s) for s in (sym, *self.others(sym)))

    def select(self, selected):
        """Like choice(), for a profile: it gives way to the user's own choice and tells whether it applied."""
        if (
            selected not in self.defined
            or selected in self.protected
            or self.refused(selected)
            or self.protected_choice(selected)
        ):
            return False
        self.disable(" ".join(self.others(selected)))
        self.enable(selected)
        return True

    def forget(self, *prefixes):
        for sym in list(self.requests):
            if sym.startswith(prefixes):
                del self.requests[sym]

    def reassert(self, wanted):
        for sym, value in self.requests.items():
            if value == "n" and sym not in wanted and self.value(sym) != "n":
                self.disable(sym)

    def toggle(self, sym, mode):
        if mode in ("on", "off"):
            self.request(sym, "y" if mode == "on" else "n")

    def preemption(self, mode, choose=None):
        """``choose`` is choice(), for an option of the user, unless a profile passes select()."""
        if mode == "keep":
            return
        selected = "PREEMPT" if mode in ("full", "rt") else "PREEMPT_" + mode.upper()
        if not self.require(selected):
            return
        rt = mode == "rt"
        if rt and not self.require("PREEMPT_RT"):
            return
        if "PREEMPT_RT" in self.choices:
            # Linux 6.12 offers it as one more model; since 6.13 it is an option next to the model.
            if rt:
                selected = "PREEMPT_RT"
        elif "PREEMPT_RT" in self.defined:
            self.request("PREEMPT_RT", "y" if rt else "n")
            # Before Linux 7.0 the default model, PREEMPT_NONE, does not exist with PREEMPT_RT, and Kconfig goes back
            # to the model that the user refuses.
            if rt and self.refused(selected) and self.available("PREEMPT_LAZY"):
                selected = "PREEMPT_LAZY"
        (choose or self.choice)(selected)

    def tick(self, mode, choose=None):
        if mode == "keep":
            return
        if mode == "full":
            self.forget("TICK_CPU_ACCOUNTING", "VIRT_CPU_ACCOUNTING")
        (choose or self.choice)({"full": "NO_HZ_FULL", "idle": "NO_HZ_IDLE", "periodic": "HZ_PERIODIC"}[mode])
        if mode != "full" and not self.enabled("RCU_EXPERT"):
            self.forget("RCU_NOCB_CPU")

    def scheduler(self, profile):
        full = (
            profile == "realtime"
            and not self.refused("NO_HZ_FULL")
            and all(
                self.enabled(s)
                for s in (
                    "SMP",
                    "HAVE_CONTEXT_TRACKING_USER",
                    "HAVE_VIRT_CPU_ACCOUNTING_GEN",
                )
            )
        )
        if "NO_HZ_IDLE" in self.defined and not self.protected_choice("NO_HZ_IDLE"):
            self.tick("full" if full else "idle", self.select)
        model = "keep"
        if profile == "server":
            for sym, mode in (
                ("PREEMPT_NONE", "none"),
                ("PREEMPT_LAZY", "lazy"),
                ("PREEMPT_VOLUNTARY", "voluntary"),
                ("PREEMPT", "full"),
            ):
                if not self.refused(sym) and self.available(sym):
                    model = mode
                    break
            self.disable("PREEMPT_DYNAMIC")
        else:
            if (
                profile == "realtime"
                and "PREEMPT_RT" in self.defined
                and not self.refused("PREEMPT_RT")
                and self.enabled("EXPERT")
                and self.enabled("ARCH_SUPPORTS_RT")
                and not self.enabled("COMPILE_TEST")
            ):
                model = "rt"
            elif "PREEMPT" in self.defined and not self.enabled("ARCH_NO_PREEMPT"):
                if profile == "realtime":
                    print("    (PREEMPT_RT is disabled or lacks its prerequisites; using full preemption)")
                model = "full"
            elif "PREEMPT_NONE" in self.values:
                model = "none"
            if profile == "realtime":
                self.disable("PREEMPT_DYNAMIC")
            elif (
                "PREEMPT_DYNAMIC" in self.values
                or self.enabled("HAVE_PREEMPT_DYNAMIC")
                or self.enabled("ARCH_HAS_PREEMPT_LAZY")
            ):
                self.enable("PREEMPT_DYNAMIC")
        if not (self.protected_choice("PREEMPT") or self.protected_choice("PREEMPT_RT")):
            self.preemption(model, self.select)

    def balancing(self, mode):
        if mode == "keep" or not self.require("NUMA_BALANCING"):
            return
        self.forget("NUMA_BALANCING")
        if mode == "off":
            self.request("NUMA_BALANCING", "n")
            return
        self.request("NUMA")
        self.request("NUMA_MIGRATION" if "NUMA_MIGRATION" in self.defined else "MIGRATION")
        self.request("NUMA_BALANCING")
        self.request("NUMA_BALANCING_DEFAULT_ENABLED")

    def memory_controls(self):
        o = self.options
        if o.THP != "keep" and self.require("TRANSPARENT_HUGEPAGE"):
            self.forget("TRANSPARENT_HUGEPAGE")
            selected = "TRANSPARENT_HUGEPAGE_" + o.THP.upper()
            if o.THP == "off":
                self.forget("PERSISTENT_HUGE_ZERO_FOLIO")
                self.request("TRANSPARENT_HUGEPAGE", "n")
            elif self.require(selected):
                self.request("TRANSPARENT_HUGEPAGE")
                self.choice(selected)
        for setting, prefix in (
            (o.THP_SHMEM, "TRANSPARENT_HUGEPAGE_SHMEM_HUGE_"),
            (o.THP_TMPFS, "TRANSPARENT_HUGEPAGE_TMPFS_HUGE_"),
        ):
            if setting != "keep":
                selected = prefix + setting.upper()
                if self.require("TRANSPARENT_HUGEPAGE " + selected):
                    self.forget(prefix)
                    self.request("TRANSPARENT_HUGEPAGE")
                    self.choice(selected)
        self.toggle("LRU_GEN", o.LRU_GEN)
        self.toggle("LRU_GEN_ENABLED", o.LRU_GEN)
        if (o.ZSWAP != "keep" or o.ZSWAP_COMPRESSOR != "keep") and self.require("ZSWAP"):
            if o.ZSWAP == "off":
                self.forget("ZSWAP")
                self.request("ZSWAP", "n")
            else:
                self.request("SWAP")
                self.request("ZSWAP")
                if o.ZSWAP == "on":
                    self.request("ZSWAP_DEFAULT_ON")
                if o.ZSWAP_COMPRESSOR != "keep":
                    self.choice("ZSWAP_COMPRESSOR_DEFAULT_" + o.ZSWAP_COMPRESSOR.upper())
        if (o.ZRAM != "keep" or o.ZRAM_COMPRESSOR != "keep") and self.require("ZRAM"):
            mode = o.ZRAM
            if mode == "keep":
                mode = "module" if self.value("ZRAM") == "m" else "builtin"
            if mode == "module" and not self.enabled("MODULES"):
                self.issues.append("ZRAM=module requires CONFIG_MODULES=y; module support was not changed")
            else:
                self.request("ZRAM", {"off": "n", "module": "m", "builtin": "y"}[mode])
                if o.ZRAM_COMPRESSOR != "keep":
                    suffix = o.ZRAM_COMPRESSOR.upper().replace("-", "")
                    backend = "ZRAM_BACKEND_" + ("LZO" if suffix == "LZORLE" else suffix)
                    selected = "ZRAM_DEF_COMP_" + suffix
                    if self.require(f"{backend} {selected}"):
                        self.request(backend)
                        self.choice(selected)
        self.balancing(o.NUMA_BALANCING)
        partition = o.KMALLOC_PARTITION
        if partition == "keep":
            return
        if "KMALLOC_PARTITION_CACHES" in self.defined:
            selected = "KMALLOC_PARTITION_" + partition.upper()
            if partition == "off":
                self.request("KMALLOC_PARTITION_CACHES", "n")
            elif self.require(selected):
                self.request("KMALLOC_PARTITION_CACHES")
                self.choice(selected)
        elif partition == "typed":
            self.issues.append("typed kmalloc partitioning is not supported by this kernel")
        else:
            self.request("RANDOM_KMALLOC_CACHES", "y" if partition == "random" else "n")

    def network_controls(self):
        tcp = self.options.TCP_CONGESTION
        selected = "DEFAULT_" + tcp.upper()
        if tcp != "keep" and self.require(selected):
            for sym in ("NET", "INET", "TCP_CONG_ADVANCED"):
                self.request(sym)
            if tcp != "reno":
                self.request("TCP_CONG_" + tcp.upper())
            if tcp == "bbr":
                self.request("NET_SCHED")
                self.request("NET_SCH_FQ")
            self.choice(selected)
        qdisc = self.options.DEFAULT_QDISC
        selected = "DEFAULT_" + qdisc.upper()
        if qdisc == "keep" or not self.require(f"NET_SCH_DEFAULT {selected}"):
            return
        required = []
        if qdisc == "fq_pie":
            required.append("NET_SCH_PIE")
        if qdisc != "pfifo_fast":
            required.append("NET_SCH_" + qdisc.upper())
        if self.require(" ".join(required)):
            for sym in ("NET", "NET_SCHED", *required, "NET_SCH_DEFAULT"):
                self.request(sym)
            self.choice(selected)

    def explicit_controls(self):
        o = self.options
        self.toggle("SCHED_CACHE", o.SCHED_CACHE)
        if o.KERNEL_COMPRESSION != "keep":
            self.choice("KERNEL_" + o.KERNEL_COMPRESSION.upper())
        if o.INITRD_COMPRESSION == "auto":
            for sym in self.required_initrd:
                self.request(sym)
            if self.before.get("BLK_DEV_INITRD") != "y":
                for fmt in FORMATS:
                    sym = "RD_" + fmt.upper()
                    if sym not in self.required_initrd and sym not in self.overrides:
                        self.disable(sym)
        elif o.INITRD_COMPRESSION != "keep":
            self.request("BLK_DEV_INITRD")
            if o.INITRD_COMPRESSION != "none":
                self.request("RD_" + o.INITRD_COMPRESSION.upper())
        self.toggle("FW_LOADER_COMPRESS", o.FIRMWARE_COMPRESSION)
        if o.FIRMWARE_COMPRESSION == "on":
            self.request("FW_LOADER_COMPRESS_XZ")
            self.request("FW_LOADER_COMPRESS_ZSTD")
        for sym in ("MODULE_FORCE_LOAD", "MODULE_FORCE_UNLOAD"):
            mode = getattr(o, sym)
            if mode == "on" and not self.enabled("MODULES"):
                self.issues.append(f"{sym}=on requires CONFIG_MODULES=y; module support was not changed")
            elif mode == "on" and sym == "MODULE_FORCE_UNLOAD" and not self.enabled("MODULE_UNLOAD"):
                self.issues.append("MODULE_FORCE_UNLOAD=on requires CONFIG_MODULE_UNLOAD=y")
            else:
                self.toggle(sym, mode)
        self.toggle("CRYPTO_USER_API_ENABLE_OBSOLETE", o.OBSOLETE_CRYPTO)
        if o.NFS_UDP != "keep":
            if self.value("NFS_FS") == "n":
                self.issues.append(
                    f"NFS_UDP={o.NFS_UDP} requires enabled CONFIG_NFS_FS; NFS was not enabled implicitly"
                )
            else:
                self.request("NFS_DISABLE_UDP_SUPPORT", "y" if o.NFS_UDP == "off" else "n")
        if o.UCLAMP == "on":
            self.request("CPU_FREQ")
            self.request("CPU_FREQ_GOV_SCHEDUTIL")
        elif o.UCLAMP == "off":
            self.forget("UCLAMP_TASK")
        self.toggle("UCLAMP_TASK", o.UCLAMP)
        self.toggle("SCHED_AUTOGROUP", o.AUTOGROUP)
        self.preemption(o.PREEMPTION)
        if o.preempt == "rt":
            self.forget(
                "TRANSPARENT_HUGEPAGE",
                "PERSISTENT_HUGE_ZERO_FOLIO",
                "NUMA_BALANCING",
                "DETECT_HUNG_TASK_BLOCKER",
            )
            self.disable("TRANSPARENT_HUGEPAGE NUMA_BALANCING")
        self.toggle("PREEMPT_DYNAMIC", o.PREEMPT_DYNAMIC)
        self.tick(o.TICK_MODE)
        self.memory_controls()
        self.network_controls()
        if o.IO_URING == "off" and not self.enabled("EXPERT"):
            self.issues.append("IO_URING=off requires CONFIG_EXPERT=y; EXPERT was not changed")
        else:
            self.toggle("IO_URING", o.IO_URING)

    def apply_overrides(self):
        restored = False
        for sym in sorted(self.overrides, key=lambda s: "ymn".index(self.overrides[s])):
            value = self.overrides[sym]
            if value == "m" and not self.enabled("MODULES"):
                self.issues.append(f"CONFIG_{sym}=m requires CONFIG_MODULES=y")
                continue
            restored |= value != "n" and self.value(sym) == "n"
            if value == "y" and sym in self.choices:
                # With two members on, olddefconfig keeps the last one of the file, whichever was requested.
                self.choice(sym, keep=self.overrides)
            else:
                self.request(sym, value)
        if restored:
            self.refresh()
            self.reassert(self.overrides)
        sym = "HUGETLB_PAGE_OPTIMIZE_VMEMMAP_DEFAULT_ON"
        if sym in self.defined and self.version < (7, 2):
            version = ".".join(map(str, self.version)) or "unknown"
            reason = f"is only allowed from Linux 7.2 (tree: {version}); freeing HugeTLB pages with HVO corrupts struct pages"
            if self.overrides.get(sym) == "y":
                self.issues.append(f"CONFIG_{sym}=y {reason}")
            if self.enabled(sym):
                if sym in self.protected:
                    if self.overrides.get(sym) != "y":
                        self.issues.append(f"protected CONFIG_{sym}=y {reason}")
                else:
                    print(f"==> Disabling HVO by default on Linux {version} (allowed from 7.2)")
                    self.disable(sym)

    def classify(self, path, block):
        if block["type"] not in ("bool", "tristate") or not block["prompt"]:
            return
        sym = block["symbol"]
        for name, (pattern, excluded) in self.patterns.items():
            if sym in excluded:
                continue
            if name == "LEGACY" and (sym == "CRYPTO_USER_API" or sym.startswith("CRYPTO_USER_API_")):
                continue
            if any(pattern.search(text) for text in [block["prompt"], *block["context"]]):
                self.prune_groups[name].add(sym)
        if path not in VENDOR_FILES:
            return

        def positive(expr, regex):
            m = re.search(regex, expr)
            return m and not expr[: m.start()].rstrip(" (").endswith("!")

        intel = "CPU_SUP_INTEL|KVM_INTEL|INTEL_TDX|X86_INTEL_|INTEL_IDLE|INTEL_IFS|X86_SGX"
        amd = "CPU_SUP_AMD|CPU_SUP_HYGON|KVM_AMD|AMD_MEM_ENCRYPT|SEV|X86_AMD_|AMD_HFI"
        for vendor, include, exclude in (
            ("intel", intel, amd + "|X86_INTEL_TSX_MODE_OFF"),
            ("amd", amd, intel),
        ):
            if re.search(exclude, sym) or any(positive(expr, exclude) for expr in self.depends[sym]):
                continue
            if re.search(include, sym) or any(
                all(positive(part, include) for part in split_expression(expr, "||")) for expr in self.depends[sym]
            ):
                self.vendor_symbols[vendor].add(sym)

    def prunable(self, sym):
        if sym.startswith(("ARCH_", "HAVE_")) or self.types.get(sym) not in (
            "tristate",
            "bool",
        ):
            return False
        for guard in self.prompts[sym]:
            if guard == "y":
                return True
            if (
                guard not in ("n", "!y")
                and re.fullmatch(r"!?\w+", guard)
                and self.enabled(guard.removeprefix("!")) != guard.startswith("!")
            ):
                return True
        return False

    def selectors_of(self, sym, *, enabled, table=None):
        """Symbols that select sym. `enabled` keeps only those that are not off.

        A select whose condition is provably off does not count. One that cannot
        be evaluated still does. `table` is the imply list when naming an unmet
        disable; imply does not keep a prune, because a prompt can still turn
        the symbol off.
        """
        seen = set()
        for name, cond in (self.selectors if table is None else table)[sym]:
            if name in seen or (enabled and self.value(name) == "n") or not condition_holds(cond, self.values):
                continue
            seen.add(name)
            yield name

    def block_selectors(self, blocked):
        """Also block drivers that would select a forbidden symbol, even indirectly."""
        pending = list(blocked)
        while pending:
            for selector in self.selectors_of(pending.pop(), enabled=False):
                if selector not in blocked:
                    blocked.add(selector)
                    pending.append(selector)

    def unselected(self, targets):
        planned = set(targets) - self.protected
        # Keeping an enabled selector can in turn keep the symbols it selects.
        while True:
            retained = set()
            for sym in sorted(planned):
                for selector in self.selectors_of(sym, enabled=True):
                    if selector not in planned:
                        if sym not in self.kept:
                            print(f"Retaining CONFIG_{sym}: selected by enabled CONFIG_{selector}")
                        retained.add(sym)
                        break
            if not retained:
                return planned
            planned -= retained

    def drop(self, names):
        """Turn off the symbols of a pruning list, except those that an enabled feature selects."""
        targets = set(names.split())
        free = self.unselected(targets)
        self.kept |= targets - free - self.protected
        self.disable(" ".join(free))

    def release(self):
        """Turn off what a prune kept for a feature that has gone away since."""
        while self.kept:
            # Only Kconfig knows which selectors left with the options they depend on.
            self.refresh()
            free = self.unselected(self.kept)
            self.kept -= free
            free = {s for s in free - self.requests.keys() if self.value(s) != "n"}
            if not free:
                return
            self.disable(" ".join(free))

    def prune(self, group, fixed):
        targets, inverse = set(), set()
        for sym in self.prune_groups[group] | set(fixed.split()):
            if not self.prunable(sym):
                continue
            if (
                sym != "MTD_SPI_NOR_SWP_DISABLE"
                and not sym.endswith("_RUNTIME_DISABLE")
                and re.search(r"_DISABLED?(_|$)", sym)
            ):
                if sym in self.values:
                    inverse.add(sym)
            else:
                targets.add(sym)
        self.drop(" ".join(targets))
        self.enable(" ".join(inverse))

    def migrate_legacy(self):
        for alias, replacement in DEPRECATED.items():
            desired = self.value(alias)
            if not self.prunable(alias) or desired == "n" or not self.unselected([alias]):
                continue
            current = self.value(replacement)
            if current == "y":
                desired = "y"
            if replacement not in self.defined:
                print(f"Retaining CONFIG_{alias}: replacement CONFIG_{replacement} is unavailable")
            elif replacement in self.protected and current != desired:
                print(f"Retaining CONFIG_{alias}: replacement CONFIG_{replacement} is protected at {current}")
            else:
                print(f"Migrating CONFIG_{alias} to CONFIG_{replacement}={desired}")
                self.request(replacement, desired)
                self.disable(alias)
        if self.enabled("SGETMASK_SYSCALL") and not self.enabled("EXPERT"):
            print("Retaining CONFIG_SGETMASK_SYSCALL: its prompt requires CONFIG_EXPERT=y; EXPERT was not changed")
        if self.version < (7, 3) or not self.prunable("SYSFB_SIMPLEFB") or not self.enabled("SYSFB_SIMPLEFB"):
            return
        level = self.value("DRM_SIMPLEDRM")
        if level == "n":
            if self.value("FB_SIMPLE") != "n":
                print("Retaining CONFIG_SYSFB_SIMPLEFB: the fbdev simplefb console uses it")
                return
        else:
            replacements = [
                sym
                for sym, use in (
                    ("DRM_EFIDRM", self.enabled("EFI")),
                    ("DRM_VESADRM", self.x86),
                )
                if use and sym in self.defined
            ]
            if not replacements:
                print("Retaining CONFIG_SYSFB_SIMPLEFB: neither efidrm nor vesadrm is available")
                return
            print(f"Migrating CONFIG_SYSFB_SIMPLEFB to CONFIG_{' CONFIG_'.join(replacements)}={level}")
            for sym in replacements:
                self.request(sym, level)
        self.disable("SYSFB_SIMPLEFB")

    def carry_check_wx(self):
        """Keep the W+X check a baseline chose before Linux 7.4 renamed it.

        DEBUG_WX had no default. CHECK_WX defaults to STRICT_KERNEL_RWX, so
        olddefconfig would enable the check for a config that had it off and
        drop it when strict RWX is off but the check was on. A value already
        set for CHECK_WX is a choice made on 7.4 and wins.
        """
        new = "CHECK_WX"
        if new not in self.defined or new in self.before or "DEBUG_WX" not in self.before:
            return
        wanted = self.before["DEBUG_WX"]
        if wanted not in ("y", "n") or self.refused(new):
            return
        if wanted == "y" and not self.available(new):
            return
        # An absent symbol reads as n, but only a written line stops the new default.
        if self.values.get(new) != wanted:
            self.set_value(new, wanted)

    def carry_pnfs_block_layout(self):
        """Keep pNFS block volumes across the Linux 7.4 split.

        Through 7.3 PNFS_BLOCK had no prompt and defaulted to NFS_V4, so an
        enabled client built the block layout. 7.4 adds PNFS_BLOCK_LAYOUT
        with default n and leaves PNFS_BLOCK for the SCSI layout to select.
        A value already set for the new option wins.
        """
        new = "PNFS_BLOCK_LAYOUT"
        if new not in self.defined or new in self.before or self.before.get("PNFS_BLOCK", "n") == "n":
            return
        if self.refused(new):
            return
        self.prefer(new)

    def prune_options(self):
        o = self.options
        if o.ALL_OPTIMIZATIONS:
            self.enable("SWAP")
            if o.ZSWAP != "off":
                self.enable("ZSWAP ZSWAP_DEFAULT_ON")
                self.select("ZSWAP_COMPRESSOR_DEFAULT_LZO")
        if o.PRUNE_SANITIZERS:
            self.disable(
                "KASAN KASAN_GENERIC KASAN_HW_TAGS KASAN_SW_TAGS KCOV KCSAN DEBUG_KMEMLEAK MEMTEST UBSAN "
                "UBSAN_BOUNDS UBSAN_LOCAL_BOUNDS UBSAN_TRAP"
            )
        for group, fixed in (
            ("COVERAGE", "GCOV_KERNEL GCOV_PROFILE_ALL"),
            (
                "FAULT_INJECTION",
                (
                    "FAILSLAB FAIL_FUTEX FAIL_IO_TIMEOUT FAIL_MAKE_REQUEST FAIL_PAGE_ALLOC FAULT_INJECTION "
                    "FAULT_INJECTION_DEBUG_FS"
                ),
            ),
            (
                "DANGEROUS",
                (
                    "ADFS_FS_RW CXL_MEM_RAW_COMMANDS DRM_FBDEV_LEAK_PHYS_SMEM FB_VIA_DIRECT_PROCFS "
                    "MEMSTICK_UNSAFE_RESUME MICROCODE_LATE_LOADING MODULE_FORCE_LOAD MODULE_FORCE_UNLOAD "
                    "MMC_TEST IOMMUFD_TEST I2C_AT91_SLAVE_EXPERIMENTAL MTD_TESTS NFSD_FLEXFILELAYOUT "
                    "SPI_INTEL_PLATFORM UFS_FS_WRITE USB4_DEBUGFS_MARGINING USB4_DEBUGFS_WRITE"
                ),
            ),
            (
                "SELFTEST",
                (
                    "CORESIGHT CRYPTO_BENCHMARK HVC_UDBG IOMMUFD_TEST MMC_TEST NFSD_FLEXFILELAYOUT KGDB "
                    "KGDB_KDB KGDB_TESTS KUNIT KUNIT_ALL_TESTS KUNIT_TEST IO_URING_MOCK_FILE LKDTM "
                    "RUNTIME_TESTING_MENU TEST_KSTRTOX TEST_LIST_SORT"
                ),
            ),
        ):
            if getattr(o, "PRUNE_" + group):
                self.prune(group, fixed)
        if o.PRUNE_OBSERVABILITY:
            print("==> Aggressive mode: disabling tracing/observability")
            self.drop(
                "DYNAMIC_FTRACE BLK_DEV_IO_TRACE DEBUG_FS FTRACE FUNCTION_GRAPH_TRACER FUNCTION_TRACER "
                "HIST_TRIGGERS IRQSOFF_TRACER KPROBE_EVENTS MAGIC_SYSRQ PREEMPT_TRACER "
                "PROFILE_ALL_BRANCHES SCHED_TRACER STACK_TRACER TRACEPOINTS TRACING UPROBE_EVENTS"
            )
        if o.PRUNE_LEGACY:
            self.prune(
                "LEGACY",
                (
                    "BLK_DEV_FD COMPAT_BRK FAST_SYSCALL_XTENSA FAST_SYSCALL_SPILL_REGISTERS GPIO_SYSFS "
                    "GPIO_CDEV_V1 LEGACY_PTYS NF_CT_PROTO_UDPLITE NO_HZ PARPORT PROVE_RCU S390_HYPFS_FS "
                    "SGETMASK_SYSCALL SND_HDA_CTL_DEV_ID SYSFS_SYSCALL UID16 USELIB"
                ),
            )
            self.migrate_legacy()
        if o.PRUNE_BPF:
            self.drop("DEBUG_INFO_BTF KPROBES")
        if o.PRUNE_COMPAT32:
            self.drop("IA32_EMULATION")
        if o.PRUNE_DEBUG_TRACE:
            self.prune(
                "DEBUG_TRACE",
                (
                    "BOOTPARAM_HARDLOCKUP_PANIC BOOTPARAM_HUNG_TASK_PANIC BOOTPARAM_SOFTLOCKUP_PANIC "
                    "BTRFS_ASSERT CONTEXT_TRACKING_USER_FORCE DAMON_DEBUG_SANITY DEBUG_ATOMIC_SLEEP "
                    "DEBUG_INFO_DWARF_TOOLCHAIN_DEFAULT DEBUG_INFO_REDUCED DEBUG_IRQFLAGS DEBUG_KERNEL "
                    "DEBUG_LIST DEBUG_LOCK_ALLOC DEBUG_MEMORY_INIT DEBUG_MUTEXES DEBUG_NOTIFIERS "
                    "DEBUG_OBJECTS DEBUG_OBJECTS_FREE DEBUG_OBJECTS_RCU_HEAD DEBUG_OBJECTS_SELFTEST "
                    "DEBUG_OBJECTS_TIMERS DEBUG_OBJECTS_WORK DEBUG_PAGEALLOC DEBUG_PER_CPU_MAPS DEBUG_PLIST "
                    "DEBUG_PREEMPT DEBUG_RT_MUTEXES DEBUG_RWSEMS DEBUG_SG DEBUG_SPINLOCK DEBUG_VIRTUAL "
                    "DEBUG_VM DEBUG_VM_PGFLAGS DEBUG_WW_MUTEX_SLOWPATH DETECT_HUNG_TASK "
                    "DM_DEBUG_BLOCK_MANAGER_LOCKING DYNAMIC_DEBUG GDB_SCRIPTS HARDLOCKUP_DETECTOR "
                    "IP_FIB_TRIE_STATS KFENCE LATENCYTOP LOCKDEP LOCKUP_DETECTOR LOCK_STAT PAGE_EXTENSION "
                    "PAGE_OWNER PAGE_POISONING PROVE_LOCKING RSEQ_STATS SCHEDSTATS SCHED_DEBUG SLUB_DEBUG "
                    "SLUB_DEBUG_ON SLUB_STATS ZRAM_MEMORY_TRACKING SOFTLOCKUP_DETECTOR XFRM_STATISTICS "
                    "ZSMALLOC_STAT"
                ),
            )

        if (o.PRUNE_DEBUG_TRACE or o.PRUNE_COVERAGE) and self.enabled("DEBUG_KERNEL"):
            self.select("DEBUG_INFO_NONE")
        if (
            (o.PRUNE_COVERAGE or o.PRUNE_OBSERVABILITY or o.PRUNE_DEBUG_TRACE)
            and self.enabled("FTRACE")
            and not self.refused("FTRACE")
        ):
            self.select("BRANCH_PROFILE_NONE")
        if o.PRUNE_RUNTIME_VERIFICATION or o.PRUNE_OBSERVABILITY or o.PRUNE_DEBUG_TRACE:
            self.disable("RV")
        if o.PRUNE_HARDENING:
            print("==> Disabling hardening options (this reduces kernel security hardening)")
            self.prune(
                "HARDENING",
                (
                    "KMALLOC_PARTITION_CACHES KMALLOC_PARTITION_RANDOM KMALLOC_PARTITION_TYPED "
                    "PAGE_TABLE_CHECK PAGE_TABLE_CHECK_ENFORCED RANDOMIZE_KSTACK_OFFSET_DEFAULT "
                    "RANDOM_KMALLOC_CACHES SHUFFLE_PAGE_ALLOCATOR SLAB_FREELIST_HARDENED SLAB_FREELIST_RANDOM"
                ),
            )
            self.select("INIT_STACK_NONE")
            self.select("RANDSTRUCT_NONE")

    def prefer(self, sym):
        if not self.refused(sym) and self.available(sym):
            self.enable(sym)

    def aspm(self):
        """Server profile: OS control of PCIe ASPM, with the performance policy.

        L0s and L1 add latency on NVMe and fast NICs. The policy applies only
        while PCIEASPM is on. A baseline that turned it off gets it back when
        the option can be enabled. An explicit disable or a protected choice wins.
        """
        selected = "PCIEASPM_PERFORMANCE"
        if (
            selected not in self.defined
            or self.refused("PCIEASPM")
            or self.refused(selected)
            or self.protected_choice(selected)
        ):
            return
        if not self.enabled("PCIEASPM"):
            if not self.available("PCIEASPM"):
                return
            self.enable("PCIEASPM")
        if self.available(selected):
            self.select(selected)

    def hvo(self):
        """Server profile: default HVO on from Linux 7.2 when HugeTLB is on.

        Each 2 MB hugepage then drops about 28 KiB of struct page memory.
        Before 7.2, freeing those pages corrupts struct page, and
        apply_overrides keeps this default off. The profile does not enable
        HUGETLBFS to get the saving, and an explicit disable wins.
        """
        sym = "HUGETLB_PAGE_OPTIMIZE_VMEMMAP_DEFAULT_ON"
        if self.version < (7, 2) or not self.enabled("HUGETLBFS") or self.refused(sym):
            return
        self.prefer(sym)

    def amd_pstate_mode(self):
        """Passive mode, so the profile's cpufreq governor writes the target.

        Active mode (3, the Kconfig default) ignores the desired-performance
        register and follows the energy-performance preference. Guided mode
        only clamps minimum and maximum. Passive (2) is the mode those
        governors drive. The integer stays untouched when the driver is off:
        an Intel vendor filter or an explicit disable would otherwise leave
        a request that strict validation cannot satisfy.
        """
        mode = "X86_AMD_PSTATE_DEFAULT_MODE"
        if not self.enabled("X86_AMD_PSTATE") or mode not in self.defined:
            return
        self.set_value(mode, "2")

    def x2apic(self):
        if "X86_X2APIC" not in self.defined or self.refused("X86_X2APIC") or "X86_X2APIC" in self.protected:
            return
        if not self.enabled("HYPERVISOR_GUEST"):
            if (
                ("IOMMU_SUPPORT" in self.defined and not self.enabled("IOMMU_SUPPORT"))
                or self.refused("IRQ_REMAP")
                or not self.available("IRQ_REMAP")
            ):
                return
            if not self.enabled("IRQ_REMAP"):
                if "IRQ_REMAP" in self.protected:
                    return
                if any(unmet_terms(expr, self.values | {"IRQ_REMAP": "y"}) for expr in self.depends["X86_X2APIC"]):
                    return
                self.enable("IRQ_REMAP")
        self.prefer("X86_X2APIC")

    def fast_defaults(self):
        locked = self.protected | self.overrides.keys()
        if (
            self.enabled("UNWINDER_FRAME_POINTER")
            and not locked.intersection(["UNWINDER_ORC", *self.others("UNWINDER_ORC")])
            and self.available("UNWINDER_ORC")
        ):
            self.choice("UNWINDER_ORC")
        if self.available("CRC_OPTIMIZATIONS"):
            self.enable("CRC_OPTIMIZATIONS")
        if not self.refused("RAID6_PQ"):
            self.prefer("RAID6_PQ_BENCHMARK")
        slower = self.others("CRC32_SLICEBY8")
        if (
            self.values.get("CRC32", "y") != "n"
            and not locked.intersection(["CRC32_SLICEBY8", *slower])
            and any(self.enabled(s) for s in slower)
        ):
            self.select("CRC32_SLICEBY8")
        if not self.refused("BPF_JIT"):
            self.prefer("BPF_JIT")
        if "NET" not in self.defined or self.enabled("NET"):
            for sym in ("PCPU_DEV_REFCNT", "BQL", "RPS"):
                self.prefer(sym)
            if not self.refused("RPS"):
                self.prefer("RFS_ACCEL")

    def timer(self, hz, profile):
        choices = [s for s in self.values if re.match("HZ_[0-9]", s)]
        if any(self.overrides.get(s) == "y" for s in choices):
            return  # The explicit lists apply later, and Kconfig derives HZ from the member.
        explicit = hz != "auto"
        if not explicit:
            if not choices or profile == "none":
                return
            order = ("100", "250", "300", "1000")
            for candidate in order if profile == "server" else reversed(order):
                if "HZ_" + candidate in self.defined:
                    hz = candidate
                    break
            else:
                return
        selected = "HZ_" + hz
        if selected in self.defined:
            if explicit:
                self.choice(selected)
            elif not self.select(selected):
                return
        elif choices or "HZ" not in self.defined:
            self.issues.append(f"TIMER_HZ={hz} is unavailable in this kernel configuration")
            return
        self.set_value("HZ", hz)

    def profile(self, name):
        o = self.options
        print(f"==> Applying optimization profile: {name}")
        self.enable(
            "CC_OPTIMIZE_FOR_PERFORMANCE CGROUPS CPU_IDLE CPU_IDLE_GOV_TEO CPU_ISOLATION JUMP_LABEL "
            "RSEQ SCHED_CLUSTER SCHED_MC SCHED_MC_PRIO SCHED_SMT"
        )
        self.disable("CC_OPTIMIZE_FOR_SIZE CGROUP_FAVOR_DYNMODS SLUB_TINY")
        # With both built in the kernel picks menu (rating 20) over TEO (rating 19).
        if (
            self.enabled("CPU_IDLE_GOV_TEO")
            and not self.refused("CPU_IDLE_GOV_TEO")
            and self.overrides.get("CPU_IDLE_GOV_MENU") != "y"
        ):
            self.disable("CPU_IDLE_GOV_MENU")
        if self.enabled("EXPERT") and self.enabled("BASE_SMALL") and self.overrides.get("BASE_SMALL") != "y":
            self.disable("BASE_SMALL")
        if self.enabled("SCHED_ALT") and "SCHED_ALT" not in self.protected:
            self.disable("SCHED_ALT")
            self.refresh()
        self.fast_defaults()
        self.scheduler(name)
        suffix = "SCHEDUTIL" if name == "desktop" else "PERFORMANCE"
        governor = f"CPU_FREQ_GOV_{suffix}"
        self.select(f"CPU_FREQ_DEFAULT_GOV_{suffix}")
        if name == "realtime":
            self.forget("ZSWAP")
            self.disable("KSM PSI PSI_DEFAULT_DISABLED SCHED_AUTOGROUP WQ_POWER_EFFICIENT_DEFAULT ZSWAP")
            self.enable(f"{governor} BLK_WBT BLK_WBT_MQ CGROUP_SCHED FAIR_GROUP_SCHED HIGH_RES_TIMERS")
            if self.overrides.get("SLUB_CPU_PARTIAL") != "y":
                self.disable("SLUB_CPU_PARTIAL")
            if o.NUMA_BALANCING_MODE == "auto":
                self.disable("NUMA_BALANCING_DEFAULT_ENABLED NUMA_BALANCING")
            return
        parents = "BLK_CGROUP CGROUP_SCHED SWAP TRANSPARENT_HUGEPAGE"
        zswap = ""
        if o.ZSWAP != "off":
            parents += " ZSWAP"
            zswap = " ZSWAP ZSWAP_DEFAULT_ON"
        if name == "server":
            self.disable("NO_PAGE_MAPCOUNT RT_GROUP_SCHED SCHED_AUTOGROUP WQ_POWER_EFFICIENT_DEFAULT")
            extra = "MQ_IOSCHED_DEADLINE MQ_IOSCHED_KYBER"
            basic = False
            if "NET" not in self.defined or self.enabled("NET"):
                basic = "TCP_CONG_ADVANCED" in self.defined and not self.enabled("TCP_CONG_ADVANCED")
                parents += " NET_SCHED TCP_CONG_ADVANCED"
                extra += " NET_SCH_FQ NET_SCH_FQ_CODEL TCP_CONG_ADVANCED TCP_CONG_BBR"
            self.parents(parents)
            self.enable(
                f"{governor} BLK_CGROUP BLK_CGROUP_IOCOST BLK_DEV_THROTTLING BLK_WBT BLK_WBT_MQ CFS_BANDWIDTH "
                f"CGROUP_SCHED FAIR_GROUP_SCHED KSM MEMCG TRANSPARENT_HUGEPAGE{zswap}"
            )
            self.disable("RCU_NOCB_CPU_DEFAULT_ALL")
            self.if_unset(extra)
            if basic:
                self.disable("TCP_CONG_BIC TCP_CONG_WESTWOOD TCP_CONG_HTCP")
        else:
            self.disable("PREEMPT_RT")
            self.parents(parents)
            self.if_unset("BFQ_GROUP_IOSCHED IOSCHED_BFQ MQ_IOSCHED_DEADLINE")
            self.enable(
                f"{governor} BLK_WBT BLK_WBT_MQ CGROUP_SCHED ENERGY_MODEL FAIR_GROUP_SCHED HIGH_RES_TIMERS KSM "
                f"MEMCG SCHED_AUTOGROUP TRANSPARENT_HUGEPAGE UCLAMP_TASK{zswap}"
            )
            # It depends on PM, which a machine that never suspends can leave off.
            if self.available("WQ_POWER_EFFICIENT_DEFAULT"):
                self.enable("WQ_POWER_EFFICIENT_DEFAULT")
        self.prefer("SLUB_CPU_PARTIAL")
        self.select("TRANSPARENT_HUGEPAGE_MADVISE")
        # The madvise policy only reaches memfd, shmem and tmpfs mounts when both defaults follow the hint too.
        self.select("TRANSPARENT_HUGEPAGE_SHMEM_HUGE_ADVISE")
        self.select("TRANSPARENT_HUGEPAGE_TMPFS_HUGE_ADVISE")
        self.enable("PERSISTENT_HUGE_ZERO_FOLIO RSEQ_SLICE_EXTENSION")
        if o.ZSWAP != "off":
            self.enable("ZSWAP_SHRINKER_DEFAULT_ON")
            for fmt in ("ZSTD", "LZ4") if name == "server" else ("LZ4", "ZSTD"):
                selected = "ZSWAP_COMPRESSOR_DEFAULT_" + fmt
                if selected in self.defined:
                    self.select(selected)
                    break
        if not self.enabled("NO_HZ_FULL"):
            self.select("TICK_CPU_ACCOUNTING")
        if name == "server":
            self.aspm()
            if self.value("FW_LOADER") != "n":
                self.enable("FW_LOADER_COMPRESS FW_LOADER_COMPRESS_XZ FW_LOADER_COMPRESS_ZSTD")
            if self.enabled("ARCH_SUPPORTS_MEMORY_FAILURE"):
                self.enable("MEMORY_FAILURE")
            if "SOFTLOCKUP_DETECTOR" in self.defined:
                lockup = "DEBUG_KERNEL LOCKUP_DETECTOR SOFTLOCKUP_DETECTOR DETECT_HUNG_TASK DETECT_HUNG_TASK_BLOCKER"
                debug = self.enabled("DEBUG_KERNEL")
                if not debug:
                    lockup += " DEBUG_INFO_NONE"
                self.parents(lockup)
                self.reassert(lockup.split())
                if not debug:
                    self.disable("DEBUG_MISC X86_DEBUG_FPU RCU_TRACE")
        if not (o.PRUNE_OBSERVABILITY or o.PRUNE_DEBUG_TRACE):
            self.enable("CPU_FREQ_STAT IRQ_TIME_ACCOUNTING PSI" if name == "server" else "PSI")
            self.disable("PSI_DEFAULT_DISABLED")
        has_numa = o.NUMA_SUPPORT != "off" and (o.NUMA_SUPPORT == "on" or self.enabled("NUMA"))
        if has_numa and (o.NUMA_BALANCING == "on" or (o.NUMA_BALANCING == "keep" and o.NUMA_BALANCING_MODE != "off")):
            self.balancing("on")

    def profile_controls(self):
        o = self.options
        name = o.OPTIMIZATION_PROFILE
        if name != "none":
            self.profile(name)
        if o.PREEMPTION == "keep" and o.PREEMPT_MODE != "auto":
            model = o.PREEMPT_MODE
            selected = "PREEMPT" if model == "full" else "PREEMPT_" + model.upper()
            if selected not in self.defined:
                self.issues.append(f"PREEMPT_MODE={model} requires unavailable CONFIG_{selected}")
            else:
                self.preemption(model)
                self.set_value("PREEMPT_DYNAMIC", "y" if model in ("full", "lazy") else "n")
        self.timer(o.TIMER_HZ, name)
        for setting, sym, skip in (
            ("SCHED_CACHE_MODE", "SCHED_CACHE", o.SCHED_CACHE != "none"),
            ("MGLRU_MODE", "LRU_GEN", o.LRU_GEN != "keep"),
            ("NUMA_BALANCING_MODE", "NUMA_BALANCING", o.NUMA_BALANCING != "keep"),
        ):
            mode = getattr(o, setting)
            if skip:
                continue
            if mode == "auto":
                if sym == "NUMA_BALANCING" or name not in ("server", "desktop"):
                    continue
                mode = "on"
            elif sym not in self.defined and not (sym == "NUMA_BALANCING" and mode == "off"):
                self.issues.append(f"{setting}={mode} requires unavailable CONFIG_{sym}")
                continue
            if sym == "LRU_GEN":
                if mode == "on":
                    self.parents("LRU_GEN")
                    self.enable("LRU_GEN_ENABLED")
                    self.disable("LRU_GEN_STATS")
                else:
                    self.disable("LRU_GEN_STATS LRU_GEN_ENABLED LRU_GEN")
            elif sym == "SCHED_CACHE":
                self.set_value(sym, "y" if mode == "on" else "n")
            elif mode == "on":
                self.enable("NUMA_MIGRATION MIGRATION NUMA_BALANCING NUMA_BALANCING_DEFAULT_ENABLED")
            else:
                self.disable("NUMA_BALANCING_DEFAULT_ENABLED NUMA_BALANCING")

    @property
    def x86(self):
        return any(self.enabled(s) for s in ("X86", "X86_32", "X86_64"))

    def detect_type(self):
        h = self.host
        if h.read("sys/hypervisor/type") or h.children("sys/bus/xen/devices"):
            return "unknown"
        dmi = [
            h.read("sys/class/dmi/id/" + key).lower()
            for key in (
                "sys_vendor",
                "product_name",
                "board_vendor",
                "bios_vendor",
                "chassis_vendor",
            )
        ]
        text = " ".join(dmi)
        hypervisor = re.search(r"^flags.*\bhypervisor\b", self.cpuinfo, re.MULTILINE)
        if h.children("sys/bus/vmbus/devices") or (
            hypervisor and "microsoft corporation" in dmi[0] and "virtual machine" in dmi[1]
        ):
            return "hyperv"
        if "vmware" in text:
            return "vmware"
        if (
            "virtualbox" in text
            or "innotek gmbh" in text
            or any(v == "80ee" and d in ("cafe", "beef") for _, v, d, _ in self.pci)
        ):
            return "virtualbox"
        virtio = h.children("sys/bus/virtio/devices")
        if h.path("sys/firmware/qemu_fw_cfg").is_dir() or (
            hypervisor and (virtio or re.search("qemu|kvm|bochs|seabios|ovirt|rhev|openstack|proxmox", text))
        ):
            return "qemu"
        # VMware can show the DMI strings of its host. VirtualBox and QEMU emulate its devices, so they are ruled out first.
        if any(v == "15ad" for _, v, _, _ in self.pci):
            return "vmware"
        if (
            hypervisor
            or virtio
            or re.search(
                r"qemu|kvm|bochs|virtual|xen|bhyve|parallels|amazon\s+ec2|google\s+compute\s+engine|hvm\s+domu",
                text,
            )
        ):
            return "unknown"
        return (
            "baremetal"
            if any(dmi[:2]) and re.search(r"^(processor|vendor_id)", self.cpuinfo, re.MULTILINE)
            else "unknown"
        )

    def bmc(self):
        """Evidence of a baseboard management controller, or an empty string."""
        h = self.host
        for evidence, path, prefix in (
            ("SMBIOS type 38", "sys/firmware/dmi/entries", f"{SMBIOS_IPMI}-"),
            ("ACPI IPI0001", "sys/bus/acpi/devices", "IPI0001:"),
            ("IPMI device", "sys/class/ipmi", "ipmi"),
        ):
            if any(name.startswith(prefix) for name in h.children(path)):
                return evidence
        return ""

    def auto_profile(self, explicit_guest):
        apps = self.options.applications
        for profile, roles, label in (
            ("desktop", ("desktop", "multimedia"), "interactive"),
            (
                "server",
                ("qemu", "docker", "ceph", "nfs-server", "samba", "openvswitch"),
                "server",
            ),
        ):
            for app in reversed(apps):
                if app in roles:
                    return profile, f"declared {label} application: {app}"
        if explicit_guest:
            return (
                "server",
                f"explicit guest target: {self.options.HOST_TYPE}; use desktop for an interactive guest",
            )
        if not self.native:
            return (
                "none",
                "cross compilation or different target architecture; local role detection skipped",
            )
        local = self.detect_type()
        if self.options.HOST_TYPE == "baremetal" and local != "baremetal":
            return (
                "none",
                "bare-metal target differs from the local host; local role detection skipped",
            )
        if local in GUESTS:
            return (
                "server",
                f"detected guest: {local}; use desktop for an interactive guest",
            )
        if local == "baremetal":
            chassis = self.host.read("sys/class/dmi/id/chassis_type")
            if chassis in DESKTOP_CHASSIS:
                bmc = self.bmc()
                if bmc:
                    # Tower servers report the same chassis types as desktops.
                    return (
                        "none",
                        f"SMBIOS chassis type {chassis} is a desktop one, but the machine has a BMC ({bmc}); "
                        "select server or desktop explicitly",
                    )
                return (
                    "desktop",
                    f"local desktop/portable chassis: SMBIOS type {chassis}",
                )
            if chassis in SERVER_CHASSIS:
                return "server", f"local server chassis: SMBIOS type {chassis}"
        return (
            "none",
            "insufficient target role evidence; select server or desktop explicitly",
        )

    def detect_video(self):
        h = self.host
        drivers = {
            "amdgpu": "amd",
            "radeon": "amd",
            "i915": "intel",
            "xe": "intel",
            "nouveau": "nouveau",
            "ast": "ast",
            "mgag200": "mgag200",
            "nvidia": "nvidia",
            "nvidia_drm": "nvidia",
            "nvidia_modeset": "nvidia",
            "nvidia_uvm": "nvidia",
        }
        profiles = set()
        for card in h.children("sys/class/drm"):
            if re.match("card[0-9]", card):
                path = f"sys/class/drm/{card}/device/driver"
                driver = h.link_name(path + "/module") or h.link_name(path)
                if driver in drivers:
                    profiles.add(drivers[driver])
        if not profiles:
            vendors = {
                "1002": "amd",
                "8086": "intel",
                "10de": "nvidia",
                "1a03": "ast",
                "102b": "mgag200",
            }
            profiles = {
                vendors[v] for _, v, _, c in self.pci if v in vendors and c.startswith(("0300", "0301", "0302", "0380"))
            }
        return "multiple" if len(profiles) > 1 else next(iter(profiles), "unknown")

    def detect_initrd(self):
        try:
            data = self.host.path("sys/kernel/boot_params/data").read_bytes()
            if len(data) >= 0x220:
                # hdr.ramdisk_image and hdr.ramdisk_size, and the ext_* fields with their
                # high 32 bits (Documentation/arch/x86/zero-page.rst).
                image = data[0x218:0x21C] + data[0x0C0:0x0C4]
                size = data[0x21C:0x220] + data[0x0C4:0x0C8]
                return "on" if any(image) and any(size) else "off"
        except OSError:
            pass
        return "on" if re.search(r"(?:^|\s)initrd=", self.host.read("proc/cmdline")) else "unknown"

    def detect_cpus(self):
        for name in ("present", "possible", "online"):
            ranges = self.host.read("sys/devices/system/cpu/" + name).split(",")
            count = 0
            for item in ranges:
                m = re.fullmatch(r"(\d+)(?:-(\d+))?", item)
                if not m or (m[2] and int(m[2]) < int(m[1])):
                    break
                count += int(m[2] or m[1]) - int(m[1]) + 1
            else:
                return str(count)
        return str(os.cpu_count() or len(self.flags) or "unknown")

    def multiple_nodes(self):
        nodes = "sys/devices/system/node"
        return any(re.match("node[1-9]", n) for n in self.host.children(nodes)) or self.host.read(
            nodes + "/online"
        ) not in ("", "0")

    def resolve_host(self):
        o, h = self.options, self.host
        version = dict(
            re.findall(
                r"^(VERSION|PATCHLEVEL)\s*=\s*(\d+)\s*$",
                (self.tree / "Makefile").read_text(errors="replace"),
                re.MULTILINE,
            )
        )
        self.version = tuple(int(version[k]) for k in ("VERSION", "PATCHLEVEL")) if len(version) == 2 else ()
        self.cpuinfo = h.read("proc/cpuinfo")
        self.flags = []
        for cpu in re.split(r"\n\s*\n", self.cpuinfo):
            if re.search(r"^processor\s*:", cpu, re.MULTILINE):
                lines = re.findall(r"^flags\s*:(.*)", cpu, re.MULTILINE)
                self.flags.append(set(lines[0].split()) if len(lines) == 1 else set())
        # Match complete keys so "model name" cannot replace the numeric "model".
        self.cpu = dict(
            re.findall(
                r"^([\w ]+?)\s*:\s*([^\n]+)",
                self.cpuinfo.split("\n\n")[0],
                re.MULTILINE,
            )
        )
        self.vendor: Literal["intel", "amd", "unknown"] = CPU_VENDORS.get(self.cpu.get("vendor_id", ""), "unknown")
        self.pci = []
        if (
            "auto"
            in (
                o.HOST_TYPE,
                o.OPTIMIZATION_PROFILE,
                o.PLATFORM_DRIVERS,
                o.VIDEO_SUPPORT,
            )
            or o.NATIVE_ARCH
            or "rasdaemon" in o.applications
        ):
            for dev in h.children("sys/bus/pci/devices"):
                ids = [
                    h.read(f"sys/bus/pci/devices/{dev}/{key}").lower().removeprefix("0x")
                    for key in ("vendor", "device", "class")
                ]
                self.pci.append((dev, *ids))
        explicit_guest = o.HOST_TYPE in GUESTS
        if o.HOST_TYPE == "auto":
            if self.native:
                o.HOST_TYPE = self.detect_type()
            else:
                warn("Host type detection skipped for cross compilation or a different target architecture")
                o.HOST_TYPE = "unknown"
        if o.OPTIMIZATION_PROFILE == "auto":
            o.OPTIMIZATION_PROFILE, reason = self.auto_profile(explicit_guest)
            warn(f"==> Auto optimization profile: {o.OPTIMIZATION_PROFILE} ({reason})")
        if o.CPU_VENDOR_FILTER == "auto":
            o.CPU_VENDOR_FILTER = self.vendor
        if o.VIDEO_SUPPORT == "auto":
            o.VIDEO_SUPPORT = self.detect_video()
        if o.INITRD_SUPPORT == "auto":
            o.INITRD_SUPPORT = self.detect_initrd()
        if o.UEFI_SUPPORT == "auto":
            o.UEFI_SUPPORT = "on" if h.path("sys/firmware/efi").is_dir() else "off"
        if o.DMA_ENGINE_SUPPORT == "auto":
            o.DMA_ENGINE_SUPPORT = "on" if h.children("sys/class/dma") else "off"
        if o.IOMMU_SUPPORT == "auto":
            o.IOMMU_SUPPORT = "on" if self.has_iommu() else "off"
        if o.NUMA_SUPPORT == "auto":
            o.NUMA_SUPPORT = "on" if self.multiple_nodes() else "off"
        if o.NR_CPUS == "auto":
            o.NR_CPUS = self.detect_cpus()
        if o.INITRD_COMPRESSION != "keep" and o.INITRD_SUPPORT == "off":
            raise ValueError("INITRD_COMPRESSION conflicts with INITRD_SUPPORT=off")
        if o.balancing == "on" and o.NUMA_SUPPORT == "off":
            raise ValueError("NUMA balancing=on conflicts with NUMA_SUPPORT=off")

    def has_iommu(self):
        tables = self.host.children("sys/firmware/acpi/tables")
        return bool(self.host.children("sys/class/iommu") or {"DMAR", "IVRS"}.intersection(tables))

    def has_flag(self, flag, absent=False):
        return bool(self.flags) and all(flags and (flag in flags) != absent for flags in self.flags)

    def visible(self, names):
        hidden = {s for s in names.split() if self.types.get(s) in ("bool", "tristate") and not self.prompts[s]}
        if hidden:
            print("    (no prompt, left to the options that select them: " + " ".join(sorted(hidden)) + ")")
            for s in hidden:
                self.requests.pop(s, None)
        return " ".join(s for s in names.split() if s not in hidden)

    def guest(self, target):
        common = "HYPERVISOR_GUEST PARAVIRT PARAVIRT_XXL PARAVIRT_SPINLOCKS PARAVIRT_TIME_ACCOUNTING"
        drivers = {
            "qemu": (
                "KVM_GUEST PARAVIRT_CLOCK VIRTIO_MENU VIRTIO VIRTIO_PCI VIRTIO_PCI_LIB "
                "VIRTIO_PCI_LIB_LEGACY VIRTIO_MMIO VIRTIO_MMIO_CMDLINE_DEVICES VIRTIO_BLK VIRTIO_NET "
                "VIRTIO_CONSOLE VIRTIO_BALLOON SCSI_VIRTIO HW_RANDOM_VIRTIO VSOCKETS VSOCKETS_LOOPBACK "
                "VIRTIO_VSOCKETS PVPANIC PVPANIC_MMIO PVPANIC_PCI FW_CFG_SYSFS FW_CFG_SYSFS_CMDLINE"
            ),
            "vmware": "VMWARE_VMCI VMWARE_BALLOON VMWARE_PVSCSI VMXNET3 VSOCKETS VSOCKETS_LOOPBACK VMWARE_VMCI_VSOCKETS",
            "hyperv": (
                "HYPERV HYPERV_TIMER HYPERV_BALLOON HYPERV_VMBUS HYPERV_NET HYPERV_STORAGE PCI_HYPERV "
                "PCI_HYPERV_INTERFACE HYPERV_IOMMU VSOCKETS VSOCKETS_LOOPBACK HYPERV_VSOCKETS "
                "HYPERV_KEYBOARD HID_HYPERV_MOUSE"
            ),
            "virtualbox": "VBOXGUEST VBOXSF_FS",
        }
        optional = {
            "qemu": "CPU_IDLE_GOV_HALTPOLL HALTPOLL_CPUIDLE VIRTIO_FS",
            "hyperv": "HYPERV_UTILS",
        }
        all_guest = set(" ".join([common, *drivers.values(), *optional.values(), "DRM_HYPERV FB_HYPERV"]).split())
        if target == "baremetal":
            self.disable(self.visible(" ".join(all_guest)))
            return
        if target not in drivers:
            print("==> Could not detect host type; use HOST_TYPE=baremetal, qemu, vmware, hyperv, or virtualbox")
            return
        keep = set((common + " " + drivers[target] + " " + optional.get(target, "")).split())
        parents = {
            "hyperv": "SCSI SCSI_LOWLEVEL SERIO",
            "virtualbox": "VIRT_DRIVERS",
        }.get(target, "SCSI SCSI_LOWLEVEL")
        self.parents(self.visible(f"{parents} {common} {drivers[target]}"))
        self.enable(self.visible(drivers[target]))
        self.disable(self.visible(" ".join(all_guest - keep)))

        def follow(sym, parent):
            if parent not in self.defined or self.enabled(parent):
                self.enable(sym)
            elif self.value(parent) == "m":
                self.set_value(sym, "m")

        if target == "qemu":
            follow("VIRTIO_FS", "FUSE_FS")
            if self.x86 and ("CPU_IDLE" not in self.defined or self.enabled("CPU_IDLE")):
                self.prefer("HALTPOLL_CPUIDLE")
        if target == "hyperv":
            follow("HYPERV_UTILS", "CONNECTOR")
            if self.value("DRM") != "n" and "DRM_HYPERV" in self.defined:
                follow("DRM_HYPERV", "DRM")
            else:
                self.enable("FB_HYPERV")

    def video(self, mode):
        if mode in ("unknown", "multiple"):
            print(
                "==> Multiple local video stacks detected"
                if mode == "multiple"
                else "==> Could not detect local video stack"
            )
            return
        stacks = {
            "amd": "DRM_AMDGPU",
            "intel": "DRM_I915 DRM_XE",
            "nouveau": "DRM_NOUVEAU",
            "ast": "DRM_AST",
            "mgag200": "DRM_MGAG200",
        }
        if mode in stacks:
            self.parents("DRM")
            self.enable(stacks[mode])
        disabled = [stacks[k] for k in ("amd", "intel", "nouveau") if k != mode]
        # The older drivers of a stack are never added, only left as they are for its own mode.
        if mode != "amd":
            disabled.append("DRM_RADEON FB_RADEON")
        if mode != "nouveau":
            disabled.append("FB_NVIDIA")
        if mode in ("ast", "mgag200"):
            disabled.append(stacks["ast" if mode == "mgag200" else "mgag200"])
        self.disable(" ".join(disabled))

    def tpm(self, mode):
        h = self.host
        devices = h.children("sys/class/tpm")
        if mode == "off" or (mode == "auto" and not devices):
            self.disable(
                "HW_RANDOM_TPM TCG_TPM2_HMAC TCG_TIS TCG_TIS_CORE TCG_TIS_SPI TCG_TIS_SPI_CR50 "
                "TCG_TIS_I2C TCG_TIS_I2C_CR50 TCG_TIS_I2C_ATMEL TCG_TIS_I2C_INFINEON TCG_TIS_I2C_NUVOTON "
                "TCG_NSC TCG_ATMEL TCG_INFINEON TCG_CRB TCG_VTPM_PROXY TCG_TIS_ST33ZP24 "
                "TCG_TIS_ST33ZP24_I2C TCG_IBMVTPM TCG_XEN TCG_TPM"
            )
            return
        if mode == "on":
            self.enable("TCG_TPM TCG_TIS_CORE TCG_TIS TCG_CRB TCG_VTPM_PROXY")
        else:
            transports, versions = self.tpm_transports(devices)
            if not transports:
                transports.update(("TCG_TIS_CORE", "TCG_TIS"))
                if versions - {"1"}:
                    transports.add("TCG_CRB")
            self.enable("TCG_TPM " + " ".join(transports))
        # The TPM as a source of HW_RANDOM, which cannot be a module when TCG_TPM is built in.
        chip = self.value("TCG_TPM")
        if chip != "n" and self.value("HW_RANDOM") in ("y", chip):
            self.enable("HW_RANDOM_TPM")

    def tpm_transports(self, devices):
        h = self.host
        # Module names, and the driver names that differ from them: a built-in driver
        # may have no module link.
        drivers = {
            "tpm_crb": "TCG_CRB",
            "tpm_crb_acpi": "TCG_CRB",
            "tpm_crb_ffa": "TCG_CRB TCG_ARM_CRB_FFA",
            "ffa_crb": "TCG_CRB TCG_ARM_CRB_FFA",
            "tpm_tis": "TCG_TIS_CORE TCG_TIS",
            "tpm_tis_spi": "SPI TCG_TIS_CORE TCG_TIS_SPI",
            "tpm_tis_i2c": "I2C TCG_TIS_CORE TCG_TIS_I2C",
            "tpm_tis_i2c_cr50": "I2C TCG_TIS_I2C_CR50",
            "cr50_i2c": "I2C TCG_TIS_I2C_CR50",
            "tpm_i2c_atmel": "I2C TCG_TIS_I2C_ATMEL",
            "tpm_i2c_infineon": "I2C TCG_TIS_I2C_INFINEON",
            "tpm_i2c_nuvoton": "I2C TCG_TIS_I2C_NUVOTON",
            "tpm_st33zp24_i2c": "I2C TCG_TIS_ST33ZP24 TCG_TIS_ST33ZP24_I2C",
            "st33zp24_i2c": "I2C TCG_TIS_ST33ZP24 TCG_TIS_ST33ZP24_I2C",
            "tpm_st33zp24_spi": "SPI TCG_TIS_ST33ZP24 TCG_TIS_ST33ZP24_SPI",
            "st33zp24_spi": "SPI TCG_TIS_ST33ZP24 TCG_TIS_ST33ZP24_SPI",
            "tpm_tis_synquacer": "TCG_TIS_CORE TCG_TIS_SYNQUACER",
            "tpm_nsc": "TCG_NSC",
            "tpm_atmel": "TCG_ATMEL",
            "tpm_infineon": "TCG_INFINEON",
            "tpm_inf_pnp": "TCG_INFINEON",
            "tpm_ibmvtpm": "TCG_IBMVTPM",
            "tpm_loongson": "TCG_LOONGSON",
            "xen_tpmfront": "TCG_XEN",
            "tpm_vtpm_proxy": "TCG_VTPM_PROXY",
            "tpm_ftpm_tee": "TCG_FTPM_TEE",
            "ftpm_tee": "TCG_FTPM_TEE",
            "optee_ftpm": "TCG_FTPM_TEE",
            "tpm_svsm": "TCG_SVSM",
        }
        transports = set()
        versions = set()
        for name in devices:
            base = f"sys/class/tpm/{name}"
            dev = base + "/device"
            desc = h.read(dev + "/description") or h.read(base + "/description")
            version = h.read(base + "/tpm_version_major")
            versions.add(version or ("1" if "1.2" in desc else "unknown"))
            for link in ("/driver/module", "/driver"):
                driver = h.link_name(dev + link).replace("-", "_")
                if driver in drivers:
                    transports.update(drivers[driver].split())
                    break
            else:
                hid = (
                    h.read(dev + "/hid")
                    or h.link_name(dev).partition(":")[0]
                    or h.read(dev + "/modalias").removeprefix("acpi:").partition(":")[0]
                )
                if hid in [
                    "PNP0C31",
                    "ATM1200",
                    "IFX0102",
                    "BCM0101",
                    "BCM0102",
                    "NSC1200",
                    "ICO0102",
                    "SMO0768",
                ]:
                    transports.update(("TCG_TIS_CORE", "TCG_TIS"))
                elif hid == "GOOG0005":
                    transports.update(("I2C", "TCG_TIS_I2C_CR50"))
        return transports, versions

    def xfs(self):
        # xfs_info can only inspect the filesystems of the running host.
        if not self.native or self.host.root != Path("/"):
            return
        if not self.defined.intersection({"XFS_SUPPORT_V4", "XFS_SUPPORT_ASCII_CI"}) or not shutil.which("xfs_info"):
            return
        if shutil.which("findmnt"):
            mounts = subprocess.run(
                ["findmnt", "-rn", "-t", "xfs", "-o", "TARGET"],
                capture_output=True,
                text=True,
                check=False,
            ).stdout.splitlines()
        else:
            mounts = [
                row.split()[1] for row in self.host.read("proc/self/mounts").splitlines() if row.split()[2] == "xfs"
            ]
        if not mounts:
            return
        features = []
        for mount in mounts:
            result = subprocess.run(["xfs_info", mount], capture_output=True, text=True, check=False)
            if not result.stdout:
                print("    (could not inspect one or more mounted XFS filesystems; leaving settings unchanged)")
                return
            features.append(result.stdout)
        for sym, flag in (
            ("XFS_SUPPORT_V4", "crc=0"),
            ("XFS_SUPPORT_ASCII_CI", "ascii-ci=1"),
        ):
            self.set_value(sym, "y" if any(flag in text for text in features) else "n")

    def iommu_domain(self):
        """Select the DMA domain while IOMMU support stays on.

        Passthrough identity-maps trusted devices. Kconfig keeps untrusted
        devices strict. When support is off the choice is hidden, so the
        request is skipped rather than recorded as unmet.
        """
        mode = self.options.IOMMU_DOMAIN
        if mode == "keep" or self.options.IOMMU_SUPPORT == "off":
            return
        if not self.enabled("IOMMU_SUPPORT"):
            print(f"    (IOMMU_DOMAIN={mode} left unchanged: CONFIG_IOMMU_SUPPORT is off)")
            return
        selected = {
            "strict": "IOMMU_DEFAULT_DMA_STRICT",
            "lazy": "IOMMU_DEFAULT_DMA_LAZY",
            "passthrough": "IOMMU_DEFAULT_PASSTHROUGH",
        }[mode]
        if self.refused(selected):
            return
        self.choice(selected)

    def hardware(self):
        o = self.options
        vendor = o.CPU_VENDOR_FILTER
        if vendor in ("intel", "amd") and self.x86:
            other = "intel" if vendor == "amd" else "amd"
            targets = self.vendor_symbols[other]
            if self.enabled("EXPERT") and "PROCESSOR_SELECT" in self.defined:
                self.enable("PROCESSOR_SELECT")
            else:
                print(
                    f"    (CONFIG_EXPERT is off: CPU_SUP_* vendor support and the {other.upper()} pstate driver stay as-is)"
                )
                targets = {
                    s
                    for s in targets
                    if not s.startswith("CPU_SUP_") and s not in ("X86_INTEL_PSTATE", "X86_AMD_PSTATE")
                }
            self.disable(" ".join(targets))
            self.enable(f"X86_{vendor.upper()}_PSTATE X86_ACPI_CPUFREQ")
            if vendor == "intel":
                self.prefer("INTEL_IDLE")
        if o.NATIVE_CPU == "on" and os.getenv("CROSS_COMPILE"):
            self.issues.append("NATIVE_CPU=on cannot infer the target CPU with CROSS_COMPILE set")
        elif self.x86 and o.NATIVE_CPU in ("on", "off"):
            if o.NATIVE_CPU == "on" and "X86_NATIVE_CPU" not in self.defined:
                self.issues.append(
                    "NATIVE_CPU=on requires unavailable CONFIG_X86_NATIVE_CPU (kernel 6.16+ with -march=native support)"
                )
            else:
                self.set_value("X86_NATIVE_CPU", "y" if o.NATIVE_CPU == "on" else "n")
        if o.VIDEO_SUPPORT != "none":
            self.video(o.VIDEO_SUPPORT)
        self.xfs()
        if o.UEFI_SUPPORT == "on":
            self.enable("EFI EFI_STUB EFI_PARTITION EFIVAR_FS")
            self.prefer("EFI_VARS_PSTORE")
        elif o.UEFI_SUPPORT == "off":
            self.disable(
                "EFI EFI_STUB EFI_HANDOVER_PROTOCOL EFI_MIXED EFI_ESRT EFI_VARS_PSTORE "
                "EFI_VARS_PSTORE_DEFAULT_DISABLE EFI_SOFT_RESERVE EFI_DXE_MEM_ATTRIBUTES "
                "EFI_BOOTLOADER_CONTROL EFI_CAPSULE_LOADER EFI_TEST EFI_DISABLE_PCI_DMA EFI_EARLYCON "
                "EFI_CUSTOM_SSDT_OVERLAYS EFI_DISABLE_RUNTIME EFI_EMBEDDED_FIRMWARE EFIVAR_FS"
            )
        if o.TPM_SUPPORT != "none":
            self.tpm(o.TPM_SUPPORT)
        for sym, mode in (
            ("BLK_DEV_INITRD", o.INITRD_SUPPORT),
            ("DMADEVICES", o.DMA_ENGINE_SUPPORT),
            ("NUMA", o.NUMA_SUPPORT),
        ):
            if mode in ("on", "off"):
                self.set_value(sym, "y" if mode == "on" else "n")
        if o.IOMMU_SUPPORT != "none" and self.x86:
            print(f"==> Applying IOMMU support profile: {o.IOMMU_SUPPORT}")
            if o.IOMMU_SUPPORT == "off":
                self.disable("AMD_IOMMU INTEL_IOMMU IOMMUFD IOMMU_SUPPORT")
            else:
                self.enable("IOMMU_SUPPORT IOMMUFD IOMMU_DMA")
                if self.target_vendor != "unknown":
                    for name in ("intel", "amd"):
                        self.set_value(
                            name.upper() + "_IOMMU",
                            "y" if name == self.target_vendor else "n",
                        )
        self.iommu_domain()
        if o.NR_CPUS.isdigit() and "NR_CPUS" in self.defined:
            n = int(o.NR_CPUS)
            # MAXSMP fixes the value at 8192. Without it, and without CPUMASK_OFFSTACK that it selects, the most is 512.
            if n <= 512 and self.enabled("MAXSMP"):
                self.disable("MAXSMP")
                self.refresh()
            for sym, clamp in (
                ("NR_CPUS_RANGE_BEGIN", max),
                ("NR_CPUS_RANGE_END", min),
            ):
                if re.fullmatch("[1-9][0-9]*", self.value(sym)):
                    n = clamp(n, int(self.value(sym)))
            self.set_value("NR_CPUS", str(n))
        if o.HOST_TYPE != "none":
            self.guest(o.HOST_TYPE)
        if o.PLATFORM_DRIVERS == "auto" and (not o.NATIVE_ARCH or "PLATFORM_DRIVERS" in self.supplied):
            self.platform_drivers()

    @property
    def target_vendor(self):
        return self.options.CPU_VENDOR_FILTER if self.options.CPU_VENDOR_FILTER in ("intel", "amd") else self.vendor

    def loadable(self, sym, evidence):
        if sym not in self.defined:
            print(f"    {evidence} -> CONFIG_{sym} not available in this tree")
            return
        module = not self.enabled(sym) and self.enabled("MODULES") and self.types.get(sym) == "tristate"
        value = "m" if module else "y"
        print(f"    {evidence} -> CONFIG_{sym}={value}")
        if sym in self.protected:
            print(f"Skipping protected symbol: CONFIG_{sym}")
        else:
            self.request(sym, value)

    def detect_ecc(self):
        if self.ecc is None:
            self.ecc, self.ecc_reason = memory_ecc(self.host)
            print(f"    DRAM ECC: {self.ecc} ({self.ecc_reason})")
        return self.ecc

    def platform_requests(self):
        parents: set[str] = set()
        drivers: dict[str, str] = {}
        h = self.host

        def add(names, reason, requires=""):
            parents.update(requires.split())
            for sym in names.split():
                drivers.setdefault(sym, reason)

        def acpi(hid):
            return " ".join(n for n in h.children("sys/bus/acpi/devices") if n.startswith(hid + ":"))

        reason = acpi("IPI0001")
        power = acpi("ACPI000D")
        # Both ipmi_si and ipmi_ssif bind IPI0001: only SMBIOS tells the transport.
        ssif = False
        entries = [e for e in h.children("sys/firmware/dmi/entries") if e.startswith(f"{SMBIOS_IPMI}-")]
        for entry in entries:
            try:
                data = h.path(f"sys/firmware/dmi/entries/{entry}/raw").read_bytes()
            except OSError:
                continue
            if len(data) > 4:
                ssif = data[4] == IPMI_INTERFACE_SSIF
                break
        if ssif:
            reason = "DMI type 38 (IPMI SSIF device)"
        elif not reason and entries:
            reason = "DMI type 38 (IPMI device)"
        elif not reason and power:
            reason = f"{power} (ACPI power meter _PMM uses an IPMI OperationRegion)"
        if reason:
            add("IPMI_HANDLER IPMI_DEVICE_INTERFACE ACPI_IPMI", reason, "IPMI_HANDLER")
            add("IPMI_SSIF" if ssif else "IPMI_SI", reason, "I2C" if ssif else "")
        if power:
            add("SENSORS_ACPI_POWER", power, "HWMON")
        vendor = h.read("sys/class/dmi/id/sys_vendor")
        if vendor in ("HP", "HPE", "Hewlett-Packard", "Hewlett Packard Enterprise"):
            hint = next(
                (f"PCI {bdf} 103c:{dev}" for bdf, v, dev, _ in self.pci if v == "103c" and dev in ("3306", "3307")),
                "DMI only",
            )
            add("HP_ILO HP_WATCHDOG", f"sys_vendor={vendor} ({hint})", "PCI WATCHDOG")
        if vendor == "Dell Inc.":
            add("DCDBAS DELL_SMBIOS", f"sys_vendor={vendor}")
        if not self.x86:
            return parents, drivers

        self.detect_ecc()
        intel = self.target_vendor == "intel"
        edac = "RAS EDAC X86_MCE " + ("X86_MCE_INTEL" if intel else "X86_MCE_AMD")
        for bdf, v, d, cls in self.pci:
            pci = f"PCI {bdf} {v}:{d}"
            if v == "8086":
                if cls == "060000" and d in IE31200_BRIDGES and intel and self.ecc == "on":
                    add("EDAC_IE31200", f"{pci} (host bridge)", edac)
                if cls == "0c0500":
                    add("I2C_I801", f"{pci} (SMBus)", "I2C")
                if cls.startswith("0601"):
                    add("ITCO_WDT", f"{pci} (LPC/eSPI bridge)", "WATCHDOG")
                    if self.enabled("EXPERT"):
                        add("LPC_ICH", f"{pci} (LPC/eSPI bridge, EXPERT=y)")
            elif v + ":" + d in ("1022:790b", "1022:780b", "1d94:790b", "1002:4385"):
                add("I2C_PIIX4", f"{pci} (FCH SMBus)", "I2C")
                add("SP5100_TCO", f"{pci} (FCH TCO watchdog)", "WATCHDOG")
        family = self.cpu.get("cpu family", "")
        model = self.cpu.get("model", "")
        if intel:
            if self.ecc == "on" and family == "6" and model.isdigit():
                for driver, models in (
                    ("EDAC_SBRIDGE", (45, 62, 63, 79, 86, 87, 133)),
                    ("EDAC_SKX", (85,)),
                    ("EDAC_I10NM", (106, 108, 134, 143, 207, 173, 174, 175, 182, 221)),
                ):
                    if int(model) in models:
                        add(driver, f"cpuinfo family 6 model 0x{int(model):x}", edac)
            add("SENSORS_CORETEMP", "cpuinfo vendor GenuineIntel", "HWMON")
            if (
                self.has_flag("pts")
                and self.enabled("NET")
                and "X86_PKG_TEMP_THERMAL" in self.defined
                and ("X86_THERMAL_VECTOR" not in self.defined or self.enabled("X86_THERMAL_VECTOR"))
            ):
                add(
                    "X86_PKG_TEMP_THERMAL",
                    "cpuinfo flag pts (Intel package thermal sensor)",
                    "THERMAL",
                )
        elif self.target_vendor == "amd":
            if family.isdigit() and model.isdigit() and int(family) >= 15:
                add("EDAC_DECODE_MCE", f"cpuinfo family 0x{int(family):x} (AMD)", edac)
                if self.ecc == "on":
                    add("EDAC_AMD64", self.ecc_reason)
                    if int(family) >= 23 and "AMD_ATL" in self.defined:
                        add(
                            "AMD_ATL",
                            self.ecc_reason + " (Zen address translation)",
                            "MEMORY_FAILURE",
                        )
            add("SENSORS_K10TEMP", "cpuinfo vendor AuthenticAMD", "HWMON")
            if (
                self.enabled("X86_64")
                and self.enabled("ACPI")
                and self.available("AMD_3D_VCACHE")
                and not any(
                    self.refused(sym) or (sym in self.protected and self.value(sym) == "n")
                    for sym in ("ACPI", "X86_PLATFORM_DEVICES", "AMD_3D_VCACHE")
                )
                and (vcache := acpi("AMDI0101"))
            ):
                add("AMD_3D_VCACHE", f"{vcache} (AMD 3D V-Cache performance optimizer)", "X86_PLATFORM_DEVICES")
        return parents, drivers

    def platform_drivers(self):
        print("==> Applying platform drivers profile: auto")
        parents, requests = self.platform_requests()
        if not requests:
            print("    (no platform driver evidence found on this host)")
            return
        self.parents(" ".join(parents))
        for sym, reason in requests.items():
            self.loadable(sym, reason)
        if "HP_WATCHDOG" in requests and "ITCO_WDT" in requests:
            print("    Both iLO and Intel TCO watchdogs are available. Check which watchdog the service uses.")

    def extra_devices(self):
        o = self.options
        local = self.native and o.HOST_TYPE in ("none", "baremetal")
        if "INTEL_IDXD" not in self.overrides:
            mode = o.INTEL_IDXD
            if mode == "auto" and local and self.x86:
                if any(fnmatchcase(n, "????:??:??.?") for n in self.host.children("sys/bus/pci/drivers/idxd")):
                    mode = "on"
                elif self.has_flag("movdir64b", True) and self.has_flag("hypervisor", True):
                    mode = "off"
            if mode == "on":
                self.parents("DMADEVICES")
                self.loadable("INTEL_IDXD", "Intel IDXD")
            elif mode == "off":
                self.disable("INTEL_IDXD")
        if "IPMI_SSIF" not in self.overrides:
            mode = o.IPMI_SSIF
            if mode == "auto" and local:
                mode, evidence = ipmi_ssif(self.host)
                print(f"    IPMI SSIF: {mode} ({evidence})")
            if mode == "on":
                if not self.enabled("I2C") or not self.enabled("IPMI_HANDLER"):
                    self.if_unset("I2C IPMI_HANDLER")
                    self.refresh()
                self.loadable("IPMI_SSIF", "IPMI SSIF")
            elif mode == "off":
                self.disable("IPMI_SSIF")

    def serial(self):
        if not self.native or not self.x86 or self.options.HOST_TYPE in GUESTS:
            print("    Native UART pruning skipped for a different target or virtual machine")
            return
        state, reason = serial_ports(self.host, self.tree)
        print(f"    Native UART: {state} ({reason})")
        if state != "off":
            return
        prune = set()
        for path in (self.tree / "drivers/tty/serial").rglob("Kconfig*"):
            for block in blocks(path):
                sym = block["symbol"]
                if self.enabled(sym) and (sym in self.protected or sym in self.overrides):
                    print(f"    Retaining UART stack: explicit/protected CONFIG_{sym}")
                    return
                if self.prunable(sym):
                    prune.add(sym)
        self.disable(" ".join(self.unselected(prune)))

    def rasdaemon(self):
        result = ["X86_MCE"] if self.x86 else []
        legacy = extlog = apei = ghes = ecc = memory = True
        reason = "ACPI EXTLOG needs an Intel CPU"
        version = os.getenv("KC_RASDAEMON_VERSION", "")
        if self.options.PLATFORM_DRIVERS == "auto":
            if not version and self.host.root == Path("/") and shutil.which("rasdaemon"):
                version = subprocess.run(
                    ["rasdaemon", "--version"],
                    text=True,
                    capture_output=True,
                    check=False,
                ).stdout.strip()
            version = version.removeprefix("rasdaemon ")
            legacy = not re.match(r"[1-9]\d*\.", version)
            extlog = self.x86 and self.target_vendor != "amd"
            tables = self.host.path("sys/firmware/acpi/tables")
            if extlog:
                files = [
                    tables / "DSDT",
                    *tables.glob("SSDT*"),
                    *tables.glob("dynamic/SSDT*"),
                ]
                try:
                    emca = bytes.fromhex("af353e6610cca44188ea5470af055295")
                    if not any(emca in file.read_bytes() for file in files):
                        extlog = False
                        reason = "the ACPI tables have no eMCA _DSM for ACPI EXTLOG"
                except OSError:
                    pass
            if extlog and self.overrides.get("ACPI_EXTLOG", self.value("ACPI_EXTLOG")) == "n":
                extlog = False
                reason = "ACPI_EXTLOG is off in this config"
            if tables.is_dir():
                ghes = (tables / "HEST").exists()
                apei = ghes or (tables / "ERST").exists()
            ecc = self.detect_ecc() != "off"
            memory = ecc or any(cls.startswith("0502") for _, _, _, cls in self.pci)
        for enabled, names, why in (
            (ecc, "EDAC", "DRAM ECC is off"),
            (apei, "ACPI_APEI", "no HEST or ERST ACPI table"),
            (ghes, "ACPI_APEI_GHES ACPI_APEI_PCIEAER", "no HEST ACPI table"),
            (
                legacy or extlog,
                "DEBUG_FS DEBUG_FS_ALLOW_ALL",
                f"rasdaemon {version} reads tracefs and {reason}",
            ),
            (
                legacy,
                "TRACEFS_AUTOMOUNT_DEPRECATED",
                f"rasdaemon {version} reads /sys/kernel/tracing",
            ),
            (
                memory,
                "MEMORY_FAILURE MEMORY_HOTPLUG",
                "DRAM ECC is off and no CXL memory device is present",
            ),
        ):
            if names.startswith("MEMORY_FAILURE") and not self.enabled("ARCH_SUPPORTS_MEMORY_FAILURE"):
                continue
            if enabled:
                result.extend(names.split())
            else:
                print(f"    (rasdaemon does not request {', '.join(names.split())}: {why})")
        return result

    def applications(self, profiles):
        drivers, optional, modules = set(), set(), {}
        for app in profiles:
            drivers.update(APP_DRIVERS.get(app, "").split())
            optional.update(APP_OPTIONAL.get(app, "").split())
            modules.update(dict.fromkeys(APP_MODULES.get(app, "").split(), app))
            if app in ("docker", "firewalld"):
                if "NETFILTER_XTABLES_LEGACY" not in self.defined:
                    drivers.update(("IP_NF_NAT", "IP6_NF_NAT"))
                elif app == "docker" and not {
                    "iptables-legacy",
                    "firehol",
                }.intersection(profiles):
                    print(
                        "    (docker: if iptables -V says legacy, add the iptables-legacy profile; iptables-nft needs nothing else)"
                    )
            elif app == "qemu" and self.target_vendor in ("intel", "amd"):
                drivers.add("KVM_" + self.target_vendor.upper())
            elif app == "atop" and "CONNECTOR" in self.defined:
                self.request("CONNECTOR")
            elif app == "rasdaemon":
                drivers.update(self.rasdaemon())
            elif app == "ceph" and "CEPH_FS_INLINE_DATA" in self.defined and not self.enabled("CEPH_FS_INLINE_DATA"):
                print(
                    "    (CephFS: CEPH_FS_INLINE_DATA is off; check inline_data and uninline old files with an MDS scrub, or pass --enable-symbols=CEPH_FS_INLINE_DATA)"
                )
            elif (
                app == "nfs-server"
                and "NFSD_LEGACY_CLIENT_TRACKING" in self.defined
                and not self.enabled("NFSD_LEGACY_CLIENT_TRACKING")
            ):
                print(
                    "    (NFSv4 client tracking: run nfsdcld from nfs-utils before nfsd, or pass --enable-symbols=NFSD_LEGACY_CLIENT_TRACKING)"
                )
        if "BRIDGE" in drivers or self.overrides.get("BRIDGE", self.value("BRIDGE")) != "n":
            if "firehol" in profiles:
                modules.update(dict.fromkeys(("BRIDGE_NETFILTER", "NETFILTER_XT_MATCH_PHYSDEV"), "firehol"))
            if "firewalld" in profiles:
                drivers.update(("BRIDGE_NETFILTER", "NF_TABLES_BRIDGE", "NF_CONNTRACK_BRIDGE"))
        else:
            for app in sorted({"firehol", "firewalld"}.intersection(profiles)):
                print(f"    ({app}: BRIDGE is off, so the filters for bridged traffic are not requested)")
        names = self.visible(" ".join(drivers))
        loadable = self.visible(" ".join(modules)).split()
        if names:
            self.parents(names)
            self.reassert(set(names.split()).union(loadable))
            if optional:
                self.if_unset(" ".join(optional))
                self.refresh()
            self.enable(names)
        opened = any(self.types.get(sym) == "bool" and not self.enabled(sym) for sym in loadable)
        for sym in sorted(loadable):
            self.loadable(sym, modules[sym])
            # Like any other profile request, a module is enough where a dependency is one.
            self.exact.discard(sym)
        if opened:
            # A parent turned on here gives its pruned children their defaults back.
            self.refresh()
            self.reassert(set(names.split()).union(loadable))

    def configure(self):
        """Restore application requirements after pruning, then honor explicit overrides."""
        o = self.options
        self.prune_options()
        self.profile_controls()
        self.hardware()
        for flag, names in (
            (
                o.PRUNE_UNUSED_NET,
                "6LOWPAN AF_RXRPC ATALK ATM BATMAN_ADV CAIF IEEE802154 IP_DCCP L2TP LAPB MAC802154 MPLS PHONET RDS TIPC X25",
            ),
            (
                o.PRUNE_OLD_HW,
                "BLK_DEV_FD FIREWIRE GAMEPORT GAMEPORT_NS558 PARPORT PCCARD PCMCIA PNPBIOS PPDEV SND_FIREWIRE",
            ),
            (
                o.PRUNE_X86_OLD_PLATFORMS,
                (
                    "X86_EXTENDED_PLATFORM X86_GOLDFISH X86_INTEL_CE X86_INTEL_MID X86_INTEL_QUARK "
                    "X86_NUMACHIP X86_RDC321X X86_UV X86_VSMP"
                ),
            ),
            (o.PRUNE_LEGACY_ATA, "ATA_SFF"),
            (o.PRUNE_INSECURE, "CIFS_ALLOW_INSECURE_LEGACY NFS_V2 NFSD_V2"),
            (o.PRUNE_RADIOS, "NFC IEEE802154 6LOWPAN HAMRADIO"),
            (
                o.PRUNE_DMA_ATTACK_SURFACE,
                (
                    "FIREWIRE FIREWIRE_OHCI FIREWIRE_SBP2 FIREWIRE_NET USB4_DEBUGFS_WRITE "
                    "USB4_DEBUGFS_MARGINING USB4_DMA_TEST USB_GADGETFS"
                ),
            ),
        ):
            if flag:
                self.drop(names)
        self.release()
        if o.applications:
            self.applications(o.applications)
        self.explicit_controls()
        self.extra_devices()
        self.carry_check_wx()
        self.carry_pnfs_block_layout()
        self.apply_overrides()
        if o.NATIVE_ARCH and self.native:
            self.native_arch()
        if o.NATIVE_CPU in ("on", "auto"):
            self.acceleration()
        elif o.OPTIMIZATION_PROFILE != "none" or o.HOST_TYPE in GUESTS:
            # Explicit overrides can remove IOMMU support or a prerequisite of IRQ_REMAP.
            self.x2apic()
        if o.OPTIMIZATION_PROFILE != "none":
            # It needs BPF_SYSCALL, which an application can enable after the profile.
            self.prefer("BPF_JIT_ALWAYS_ON")
            if self.enabled("KEYS"):
                self.prefer("KEYS_REQUEST_CACHE")
            if self.value("FUSE_FS") != "n" and self.enabled("IO_URING"):
                self.prefer("FUSE_IO_URING")
        if o.OPTIMIZATION_PROFILE == "server":
            # qemu can enable HUGETLBFS after the profile; HVO follows that result.
            self.hvo()
            if self.enabled("PCI"):
                self.prefer("PCIE_TPH")
        if o.OPTIMIZATION_PROFILE in ("server", "desktop", "realtime"):
            # The vendor filter and an explicit driver disable have already run.
            self.amd_pstate_mode()
        if o.OPTIMIZATION_PROFILE == "server" and self.enabled("MEMORY_FAILURE"):
            self.prefer("ACPI_APEI_MEMORY_FAILURE")
            if self.enabled("X86_MCE") and "RAS_CEC" in self.defined:
                if not self.enabled("DEBUG_FS"):
                    print("    RAS_CEC needs DEBUG_FS")
                elif not (self.refused("RAS") or self.refused("RAS_CEC")):
                    # drivers/ras/Kconfig defines it inside "if RAS".
                    self.enable("RAS RAS_CEC")
        if o.PLATFORM_DRIVERS == "auto" and self.ecc == "off":
            self.disable(" ".join((MEMORY_DRIVERS | {"RAS_CEC"}) - self.overrides.keys()))
        if o.SERIAL_SUPPORT == "auto":
            self.serial()
        if (
            (o.OPTIMIZATION_PROFILE == "desktop" or o.UCLAMP == "on")
            and self.enabled("CGROUPS")
            and self.available("UCLAMP_TASK")
        ):
            self.prefer("UCLAMP_TASK_GROUP")
        if o.OPTIMIZATION_PROFILE == "realtime":
            self.refresh()
            for sym in ("RCU_NOCB_CPU", "RCU_BOOST", "RCU_NOCB_CPU_CB_BOOST"):
                self.prefer(sym)
        if o.PRUNE_UNUSED_MODULES:
            if o.DRY_RUN:
                print("    (dry-run: active module probing is skipped)")
            else:
                self.probe_modules()

    def posted_msi_blocker(self):
        if not (
            self.enabled("IOMMU_SUPPORT")
            and self.enabled("INTEL_IOMMU")
            and self.available("IRQ_REMAP")
            and self.available("X86_POSTED_MSI")
        ):
            return "Intel IOMMU/interrupt-remapping dependencies are not enabled"
        if not self.has_flag("cx16"):
            return "CPU flag cx16 is not confirmed on every visible CPU"
        h = self.host
        if not os.access(h.path("proc/cmdline"), os.R_OK):
            return "boot parameters are unavailable"
        disabled = {
            "intremap:off",
            "intremap:nopost",
            "intel_iommu:off",
            "iommu:off",
            "iommu:soft",
            "pci:nomsi",
        }
        for arg in h.read("proc/cmdline").split():
            key, _, value = arg.partition("=")
            if arg == "nointremap" or any(key + ":" + v in disabled for v in value.split(",")):
                return f"boot parameter {arg} disables interrupt posting"
        units = h.children("sys/class/iommu")
        if not units:
            return "no Intel VT-d capability registers are available; a DMAR table alone is insufficient"
        for unit in units:
            registers = [h.read(f"sys/class/iommu/{unit}/intel-iommu/{reg}") for reg in ("cap", "ecap")]
            if not all(re.fullmatch("[a-fA-F0-9]{1,16}", v) for v in registers):
                return f"{unit} lacks readable Intel VT-d capability registers"
            cap, ecap = [int(r, 16) for r in registers]
            if not (cap & VTD_CAP_POSTED_INTERRUPTS and ecap & VTD_ECAP_INTERRUPT_REMAPPING):
                return f"{unit} lacks interrupt remapping or posted-interrupt support"
        return ""

    def acceleration(self):
        print("==> Detecting local hardware acceleration")
        if os.getenv("CROSS_COMPILE") or not self.x86:
            print("    (local x86 detection skipped for cross compilation or a non-x86 target)")
            return
        blocked = {s for s, value in self.overrides.items() if value == "n"}
        blocked.update(s for s in self.protected if self.value(s) == "n")
        self.block_selectors(blocked)
        if self.has_flag("x2apic"):
            self.x2apic()
        if self.has_flag("fred"):
            self.prefer("X86_FRED")
        if (
            self.has_flag("hfi")
            and self.vendor == self.target_vendor == "intel"
            and self.enabled("THERMAL")
            and "INTEL_HFI_THERMAL" not in blocked
        ):
            self.prefer("INTEL_HFI_THERMAL")
        if not self.options.PRUNE_HARDENING:
            if self.has_flag("umip") and self.prompts["X86_UMIP"]:
                self.prefer("X86_UMIP")
            if self.has_flag("pku"):
                self.prefer("X86_INTEL_MEMORY_PROTECTION_KEYS")
            if self.has_flag("user_shstk"):
                self.prefer("X86_USER_SHADOW_STACK")
        if self.has_flag("mce") and self.has_flag("mca") and not self.refused("X86_MCE") and self.available("X86_MCE"):
            self.enable("X86_MCE")
            if self.vendor in ("intel", "amd"):
                self.prefer("X86_MCE_" + self.vendor.upper())

        def active(parent, sym, driver, description):
            if not sym or self.refused(parent) or self.refused(sym) or not self.available(parent):
                return
            self.parents(parent)
            if (parent != "CPU_FREQ" or self.enabled(parent)) and self.available(sym):
                print(f"    (active CPU {description} driver: {driver})")
                self.enable(sym)

        base = "sys/devices/system/cpu/"
        drivers = {
            self.host.read(f"{base}cpufreq/{p}/scaling_driver")
            for p in self.host.children(base + "cpufreq")
            if p.startswith("policy")
        }
        for driver in sorted(drivers):
            sym = {
                "intel_pstate": "X86_INTEL_PSTATE",
                "intel_cpufreq": "X86_INTEL_PSTATE",
                "amd-pstate": "X86_AMD_PSTATE",
                "amd-pstate-epp": "X86_AMD_PSTATE",
                "amd_pstate": "X86_AMD_PSTATE",
                "acpi-cpufreq": "X86_ACPI_CPUFREQ",
            }.get(driver)
            active("CPU_FREQ", sym, driver, "frequency")
        idle = self.host.read(base + "cpuidle/current_driver")
        active(
            "CPU_IDLE",
            {"intel_idle": "INTEL_IDLE", "haltpoll": "HALTPOLL_CPUIDLE"}.get(idle),
            idle,
            "idle",
        )
        for sym, flag, requires in (
            ("CRYPTO_AES_NI_INTEL", "aes", "CRYPTO_AES"),
            ("CRYPTO_GHASH_CLMUL_NI_INTEL", "pclmulqdq", "CRYPTO_GHASH"),
            ("CRYPTO_POLYVAL_CLMUL_NI", "pclmulqdq", "CRYPTO_POLYVAL"),
            ("CRYPTO_SHA1_SSSE3", "ssse3", "CRYPTO_SHA1"),
            ("CRYPTO_SHA256_SSSE3", "ssse3", "CRYPTO_SHA256"),
            ("CRYPTO_SHA512_SSSE3", "ssse3", "CRYPTO_SHA512"),
            ("CRYPTO_CRC32C_INTEL", "sse4_2", "CRYPTO_CRC32C"),
            ("CRYPTO_CRC32_PCLMUL", "pclmulqdq", "CRYPTO_CRC32"),
            ("CRYPTO_CRCT10DIF_PCLMUL", "pclmulqdq", "CRC_T10DIF"),
        ):
            if sym in self.protected or sym in blocked or sym not in self.defined:
                continue
            # From Linux 7.4 ECB/CBC/CTR/XCTR/XTS moved to libaes and aesni-intel selects CRYPTO_XTS
            # for backwards compatibility while still providing VAES/AES-NI acceleration for AES-GCM.
            gcm_only = sym == "CRYPTO_AES_NI_INTEL" and any(
                name == "CRYPTO_AES_NI_INTEL" for name, _ in self.selectors["CRYPTO_XTS"]
            )
            needed = (requires, "CRYPTO_GCM") if gcm_only else (requires,)
            if (
                self.enabled("KMSAN")
                or self.value("CRYPTO") == "n"
                or any(self.value(dep) == "n" for dep in needed)
                or not self.available(sym)
            ):
                missing = "/".join(needed)
                print(f"    ({sym} skipped: {missing}/crypto dependencies are disabled or KMSAN is enabled)")
            elif self.has_flag(flag):
                self.loadable(sym, f"CPU flag {flag} on every visible CPU")
            else:
                print(f"    ({sym} skipped: CPU flag {flag} is not confirmed on every visible CPU)")
        if (
            "X86_POSTED_MSI" in self.defined
            and not self.refused("X86_POSTED_MSI")
            and "X86_POSTED_MSI" not in self.protected
        ):
            reason = self.posted_msi_blocker()
            if reason:
                print(f"    (posted MSI skipped: {reason})")
            else:
                self.enable("X86_POSTED_MSI")
                print("    (runtime use still requires intremap=posted_msi; boot parameters are not modified)")

    def build_module_map(self):
        if self.module_map is not None:
            return self.module_map
        direct, delegated = set(), set()

        def submodule(directory, sym):
            file = directory / "Kbuild"
            if not file.is_file():
                file = directory / "Makefile"
            if not file.is_file():
                return
            lines = list(kbuild_lines(file))
            items = [
                item
                for line in lines
                if re.match(r"obj-[ym]\s*[-+?:]?=", line)
                for item in line.partition("=")[2].split()
            ]
            objects = [Path(i).stem for i in items if i.endswith(".o")]
            if len(objects) != 1 or any(i.endswith("/") for i in items):
                return
            module = objects[0]
            guards = {match[1] for line in lines if (match := KBUILD_OBJECTS.match(line))}
            composite = any(re.match(rf"{re.escape(module)}-(?:y|objs)\s*[-+?:]?=", line) for line in lines)
            if sym not in guards and (not guards or composite):
                delegated.add((sym, module, file))

        for path, _, files in source_directories(self.tree):
            for name in ("Makefile", "Kbuild"):
                if name not in files:
                    continue
                file = path / name
                for match in filter(None, map(KBUILD_OBJECTS.match, kbuild_lines(file))):
                    sym = match[1]
                    for item in match[2].split():
                        if item.endswith(".o"):
                            direct.add((sym, Path(item).stem, file))
                        elif item.endswith("/") and "$" not in item:
                            submodule(path / item, sym)
        # A direct mapping wins over a Makefile delegating a whole subsystem.
        mapped = {mod.replace("-", "_") for _, mod, _ in direct}
        self.module_map = defaultdict(set)
        self.sources = {}
        direct.update(row for row in delegated if row[1].replace("-", "_") not in mapped)
        for sym, module, file in sorted(direct):
            self.module_map[sym].add(module)
            self.sources[sym] = file
        return self.module_map

    def scsi_lowlevel(self, sym):
        path = self.tree / "drivers/scsi/Kconfig"
        if not path.is_file():
            return True
        _, found, body = path.read_text(errors="replace").partition("if SCSI_LOWLEVEL")
        if not found:
            return True
        body = body.partition("endif # SCSI_LOWLEVEL")[0]
        pattern = rf"^\s*(?:menu)?config\s+{re.escape(sym)}\b"
        if re.search(pattern, body, re.MULTILINE):
            return True
        for filename in re.findall(r'^\s*source\s+"([^"]+)"', body, re.MULTILINE):
            child = self.tree / filename
            if child.is_file() and re.search(pattern, child.read_text(errors="replace"), re.MULTILINE):
                return True
        return False

    def driver_parents(self, sym):
        source = self.sources[sym]
        rel = source.relative_to(self.tree).as_posix()
        for prefix, names in DRIVER_PARENTS.items():
            if rel.startswith(prefix):
                yield from names.split()
                if prefix == "drivers/scsi/" and self.scsi_lowlevel(sym):
                    yield "SCSI_LOWLEVEL"
                break
        for folder in source.parents:
            if folder == self.tree:
                break
            file = folder / "Kconfig"
            if file.is_file():
                yield from re.findall(
                    r"^\s*(?:menu)?config\s+((?:NET_VENDOR_|WLAN_VENDOR_)\w+)",
                    file.read_text(errors="replace"),
                    re.MULTILINE,
                )

    def native_arch(self):
        h, o = self.host, self.options
        if o.PLATFORM_DRIVERS == "auto" and self.x86:
            self.detect_ecc()
        blocked = {s for s, v in self.overrides.items() if v != "y"}
        blocked.update(s for s in self.protected if not self.enabled(s))
        for control, prefixes in (
            ("UEFI_SUPPORT", ("EFI",)),
            ("TPM_SUPPORT", ("TCG_", "HW_RANDOM_TPM")),
            ("IOMMU_SUPPORT", ("IOMMU", "INTEL_IOMMU", "AMD_IOMMU")),
            ("DMA_ENGINE_SUPPORT", ("DMADEVICES",)),
            ("INITRD_SUPPORT", ("BLK_DEV_INITRD",)),
            ("NUMA_SUPPORT", ("NUMA",)),
            ("VIDEO_SUPPORT", ("DRM",)),
        ):
            if control in self.supplied and control not in self.native_allowed:
                blocked.update(s for s in self.types if s.startswith(prefixes))
        self.block_selectors(blocked)
        candidates: dict[str, tuple[str, str]] = {}

        def add(sym, evidence, kind="symbol"):
            if sym in blocked or sym in self.protected or sym in self.overrides or not self.prompts[sym]:
                return
            if o.PLATFORM_DRIVERS == "auto" and self.ecc != "on" and sym in MEMORY_DRIVERS:
                return
            if self.types.get(sym) not in ("bool", "tristate"):
                return
            module = self.before.get(sym) == "m" or (
                kind == "module"
                and not self.enabled(sym)
                and self.types[sym] == "tristate"
                and self.enabled("MODULES")
                and self.enabled("BLK_DEV_INITRD")
            )
            if sym not in candidates or candidates[sym][0] != "y":
                candidates[sym] = ("m" if module else "y", evidence)

        if o.PLATFORM_DRIVERS == "auto" and "PLATFORM_DRIVERS" not in self.supplied:
            parents, drivers = self.platform_requests()
            for sym in parents:
                add(sym, "detected platform driver parent")
            for sym, reason in drivers.items():
                add(sym, reason, "module")
        module_map = self.build_module_map()
        mapping, hidden, reported = defaultdict(set), set(), set()
        for sym, modules in module_map.items():
            if self.types.get(sym) in ("bool", "tristate"):
                for module in modules:
                    name = module.replace("-", "_")
                    if self.prompts[sym]:
                        mapping[name].add(sym)
                    else:
                        hidden.add(name)
        for kind, name, evidence in discover(h, kernel_srcdir=self.tree):
            if kind == "notice":
                print(f"    ({name}: {evidence})")
            elif kind in ("symbol", "modsymbol"):
                add(name, evidence, "module" if kind == "modsymbol" else "symbol")
            elif kind in ("module", "builtin"):
                matches = mapping[name]
                if len(matches) == 1:
                    sym = next(iter(matches))
                    add(sym, evidence, kind)
                    if sym in candidates:
                        for parent in self.driver_parents(sym):
                            add(parent, f"parent for CONFIG_{sym}")
                elif name not in reported:
                    reported.add(name)
                    if not matches and name in hidden:
                        print(f"    ({name}: hidden Kconfig support, left to its parent/selector options)")
                    else:
                        print(f"    ({name}: no unique visible Kbuild mapping; review manually: {evidence})")
        if self.detect_initrd() == "on":
            add("BLK_DEV_INITRD", "current boot uses initrd")
        if self.multiple_nodes():
            add("NUMA", "multiple online NUMA nodes")
        if h.children("sys/class/dma"):
            add("DMADEVICES", "DMA channels present")
        if h.path("sys/firmware/efi").is_dir():
            for sym in ("EFI", "EFI_STUB", "EFI_PARTITION", "EFIVAR_FS"):
                add(sym, "EFI firmware present")
        devices = h.children("sys/class/tpm")
        if devices:
            add("TCG_TPM", "TPM class device present")
            for sym in self.tpm_transports(devices)[0]:
                add(sym, "detected TPM transport")
        tables = h.children("sys/firmware/acpi/tables")
        units = h.children("sys/class/iommu")
        if self.has_iommu():
            add("IOMMU_SUPPORT", "IOMMU detected")
        if "DMAR" in tables or any(h.path(f"sys/class/iommu/{u}/intel-iommu").exists() for u in units):
            add("INTEL_IOMMU", "Intel VT-d unit or DMAR table")
        if "IVRS" in tables:
            add("AMD_IOMMU", "AMD IVRS table")
        if not candidates:
            print("    (no eligible hardware candidates)")
            return
        # Let olddefconfig resolve the trial before recording any strict requests.
        work, values, requests = self.work, self.values, self.requests
        self.work = work.with_name("native.config")
        shutil.copyfile(work, self.work)
        self.values, self.requests = values.copy(), {}
        try:
            for sym in sorted(candidates):
                self.request(sym, candidates[sym][0])
            self.refresh()
            actual = self.values
        finally:
            self.work, self.values, self.requests = work, values, requests
        changed = False
        for sym in sorted(candidates):
            evidence = candidates[sym][1]
            value = actual.get(sym, "n")
            if value in ("m", "y"):
                changed |= self.value(sym) != value
                print(f"    {evidence} -> CONFIG_{sym}={value} (Kconfig accepted)")
                self.request(sym, value)
            else:
                print(f"    (CONFIG_{sym} unavailable with current dependencies; review manually: {evidence})")
        if changed:
            self.refresh()
            self.reassert(())

    def probe_modules(self):
        if os.geteuid() != 0:
            print("    (requires root to load/unload modules safely; skipping)")
            return
        if not all(shutil.which(tool) for tool in ("modprobe", "lsmod", "modinfo")):
            print("    (lsmod/modprobe/modinfo are required; skipping)")
            return
        release = platform.release()
        result = subprocess.run(
            ["make", "-s", f"KCONFIG_CONFIG={self.work}", "kernelrelease"],
            cwd=self.tree,
            text=True,
            capture_output=True,
            check=False,
        )
        if result.returncode or result.stdout.strip() != release:
            print(f"    (target kernelrelease does not match running kernel {release}; skipping)")
            return
        module_map = self.build_module_map()
        try:
            initial = loaded_modules()
        except (ValueError, subprocess.CalledProcessError):
            print("    (could not read the loaded modules; skipping)")
            return
        for sym, modules in module_map.items():
            if self.value(sym) != "m" or len(modules) != 1 or sym in self.protected or sym in self.overrides:
                continue
            module = next(iter(modules)).replace("-", "_")
            if module in initial or not re.fullmatch(r"[a-zA-Z0-9_]+", module):
                continue
            if subprocess.run(["modinfo", "-k", release, module], capture_output=True, check=False).returncode:
                continue
            print(f"    Probing module: {module}")
            if not probe_module(module, initial):
                self.disable(sym)


def loaded_modules():
    result = subprocess.run(["lsmod"], text=True, capture_output=True, check=True)
    lines = result.stdout.splitlines()
    if not lines or not lines[0].startswith("Module"):
        raise ValueError("Could not read the loaded module set")
    return [line.split()[0].replace("-", "_") for line in lines[1:] if line.strip()]


def probe_module(module, initial):
    try:
        result = subprocess.run(["modprobe", module], capture_output=True, check=False)
        return not result.returncode and Path("/sys/module", module, "initstate").is_file()
    finally:
        # Even a failed modprobe can have loaded dependencies.
        for attempt in range(4):
            current = loaded_modules()
            if set(current) == set(initial):
                break
            if attempt == 3:
                raise ValueError("Module probe could not restore the original module set; config was not committed")
            for name in reversed(current):
                if name not in initial:
                    subprocess.run(["modprobe", "-r", name], capture_output=True, check=False)
            for name in initial:
                if name not in current:
                    subprocess.run(["modprobe", name], capture_output=True, check=False)


def main(argv):
    options, supplied, tree, config = parse_arguments(argv)
    if options.AUDIT_KCONFIG:
        run_audit(tree, config)
        return
    if not shutil.which("make"):
        raise ValueError("Required tool not found: make")
    if not tree.is_dir():
        raise ValueError(f"Invalid kernel source directory: {tree}")
    for required in (
        "Kconfig",
        "Makefile",
        "scripts/config",
        "scripts/Kconfig.include",
        "kernel/Kconfig.preempt",
    ):
        if not (tree / required).is_file() or not os.access(tree / required, os.R_OK):
            raise ValueError(f"Incomplete kernel tree: missing {required} in {tree}")
    if not os.access(tree / "scripts/config", os.X_OK):
        raise ValueError("scripts/config must be executable (it is supplied with kernel sources)")
    original = (tree / (config or ".config")).resolve()
    if not original.is_file() or not os.access(original, os.R_OK):
        raise ValueError(f"Config is not a readable regular file: {original}")
    # Kconfig tests the compiler in a directory it creates where make runs, and reads a failure as "not supported":
    # without write access the result loses the stack protector and the CPU mitigations.
    build = build_directory(tree)
    if not os.access(build, os.W_OK | os.X_OK):
        raise ValueError(
            f"Kernel build directory must be writable, even for a dry run: {build} "
            "(Kconfig tests the compiler there; use root or a writable copy of the tree)"
        )
    if not options.DRY_RUN and not (os.access(original, os.W_OK) and os.access(original.parent, os.W_OK)):
        raise ValueError(f"Config and its parent directory must be writable: {original}")
    for name in ("INITRAMFS_CONFIG", "INITRAMFS_IMAGE"):
        value = getattr(options, name)
        if value:
            setattr(options, name, str(Path(value).resolve()))
    KernelConfig(tree, original, options, supplied).run()


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, lambda sig, frame: sys.exit(128 + sig))
    try:
        main(sys.argv[1:])
    except KeyboardInterrupt:
        sys.exit(130)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        sys.exit(f"Error: {error}")
