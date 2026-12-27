#!/usr/bin/env python3
"""Download Kconfig/Documentation snapshots of the latest release of each maintained series and of mainline."""

import argparse
import http.client
import json
import lzma
import re
import shutil
import sys
import tarfile
import tempfile
import urllib.error
import urllib.request
import zlib
from pathlib import Path, PurePosixPath

RELEASES_URL = "https://www.kernel.org/releases.json"
# kernel-config.py supports no older series.
OLDEST_SERIES = (6, 12)


def select_releases(releases):
    """The latest release of every series that kernel.org lists as maintained, oldest first.

    No series is named here: a stable one leaves the list a few weeks after the next one is released.
    """
    if sum(release["moniker"] == "mainline" for release in releases) != 1:
        raise ValueError("Expected one mainline release in kernel.org metadata")
    latest: dict[tuple[int, int], tuple[int, dict[str, str]]] = {}
    for release in releases:
        if release["moniker"] not in ("mainline", "stable", "longterm") or release["iseol"]:
            continue
        match = re.fullmatch(r"(\d+)\.(\d+)(?:\.(\d+)|-rc\d+)?", release["version"])
        if not match:
            raise ValueError(f"Invalid kernel version: {release['version']!r}")
        series, patch = (int(match[1]), int(match[2])), int(match[3] or 0)
        if series < OLDEST_SERIES:
            continue
        if not (release.get("source") or "").startswith("https://"):
            raise ValueError(f"Missing HTTPS source URL for {release['version']}")
        # Until the next candidate, mainline is still the release that the first stable one replaces.
        if series not in latest or patch > latest[series][0]:
            latest[series] = patch, release
    return [release for _, (_, release) in sorted(latest.items())]


def keep_member(member, root_name):
    path = PurePosixPath(member.name)
    if path.is_absolute() or ".." in path.parts or not path.parts or path.parts[0] != root_name:
        raise ValueError(f"Unexpected archive path: {member.name!r}")
    relative = path.parts[1:]
    if not relative:
        return False
    # Only Documentation retains explicit directories, including empty ones.
    return relative[0] == "Documentation" or (not member.isdir() and path.name.startswith("Kconfig"))


def check_destination(target):
    if target.exists() or target.is_symlink():
        raise FileExistsError(f"Refusing to overwrite {target}; choose another destination")


def download_snapshot(release, destination):
    root_name = f"linux-{release['version']}"
    target = destination / root_name
    check_destination(target)
    print(f"Downloading {release['version']}: {release['source']}", flush=True)
    # Stage on the destination filesystem so incomplete trees are never published.
    with tempfile.TemporaryDirectory(prefix=".kconfig-download-", dir=destination) as temporary:
        stage = Path(temporary)
        archive_path = stage / "source.tar"
        # git.kernel.org rejects the default Python urllib user agent for snapshots.
        # S310: select_releases() only lets HTTPS sources through.
        request = urllib.request.Request(  # noqa: S310
            release["source"], headers={"User-Agent": "kernel-config-snapshots/1.0"}
        )
        with urllib.request.urlopen(request, timeout=60) as response:  # noqa: S310
            with archive_path.open("wb") as output:
                shutil.copyfileobj(response, output)
            expected = response.headers.get("Content-Length")
            if expected is not None and archive_path.stat().st_size != int(expected):
                raise ValueError(f"Incomplete download for {release['version']}")
        print(f"Extracting Kconfig* and Documentation for {release['version']}...", flush=True)
        with tarfile.open(archive_path, "r:*") as archive:
            members = [member for member in archive if keep_member(member, root_name)]
            # tarfile stops before the end of the stream, where gzip has its only checksum.
            while archive.fileobj.read(1 << 16):
                pass
            archive.extractall(stage / "tree", members=members, filter="data")
        tree = stage / "tree" / root_name
        if not (tree / "Kconfig").is_file() or not (tree / "Documentation").is_dir():
            raise ValueError(f"Archive lacks Kconfig or Documentation for {release['version']}")
        kconfigs = sum(
            not member.isdir() and PurePosixPath(member.name).name.startswith("Kconfig") for member in members
        )
        documents = sum(
            not member.isdir() and PurePosixPath(member.name).parts[1] == "Documentation" for member in members
        )
        check_destination(target)
        tree.rename(target)
    print(f"Created {target}: {kconfigs} Kconfig* files, {documents} Documentation files/links", flush=True)
    return target


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Download Kconfig/Documentation snapshots of the latest release of each series that kernel.org "
        f"maintains, from {OLDEST_SERIES[0]}.{OLDEST_SERIES[1]} on, and of mainline."
    )
    parser.add_argument(
        "destination",
        nargs="?",
        type=Path,
        default=Path.cwd(),
        help="parent directory for linux-VERSION folders (default: current directory)",
    )
    args = parser.parse_args(argv)
    try:
        if not hasattr(tarfile, "data_filter"):
            raise ValueError("Python 3.11.8+ with tarfile extraction filters is required")
        with urllib.request.urlopen(RELEASES_URL, timeout=30) as response:
            releases = select_releases(json.load(response)["releases"])
        destination = args.destination.expanduser().resolve()
        for release in releases:
            check_destination(destination / f"linux-{release['version']}")
        destination.mkdir(parents=True, exist_ok=True)
        for release in releases:
            download_snapshot(release, destination)
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        EOFError,
        tarfile.TarError,
        urllib.error.URLError,
        http.client.HTTPException,
        lzma.LZMAError,
        zlib.error,
    ) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("Interrupted; temporary files removed.", file=sys.stderr)
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
