#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""
Reusable direct-kernel QEMU test harness.

Fetches individual kernel/header packages from Debian, Ubuntu, Fedora,
AlmaLinux, RockyLinux and optionally configured RHEL repositories (not cloud
images), builds recipe-declared kernel modules against those headers on the
host, and boots the kernel with a tiny initramfs in QEMU. Canonical
architectures: amd64, arm64, riscv64, ppc64le, s390x, armhf and i386 (aliases
such as x86_64, aarch64, riscv/rv64, ppc64el/powerpc64le, arm32/armv7l and
x86/i686 are accepted where each distro publishes that architecture).

Recipes are drop-in directories under recipes/<name>/ with a recipe.json
manifest defining project-specific build, module, userland and test details.
Select one with --recipe NAME, KERNEL_HARNESS_RECIPE, or default_recipe in
harness.local.json.

Runtime data (downloads, extracted kernels, builds, logs) lives under this
repository's data/ directory by default and can be overridden with
KERNEL_HARNESS_DIR or --data-dir.

An optional external guest test payload (C source) is configured with
--test-payload PATH, KERNEL_HARNESS_TEST_PAYLOAD, or a "test_payload" key in
harness.local.json next to this script. Recipes with a payload test section
require it; shell/run use it when configured.
"""

import argparse
import base64
import bz2
import contextlib
import datetime
import errno
import fcntl
import fnmatch
import functools
import gzip
import hashlib
import io
import json
import lzma
import os
import re
import shlex
import shutil
import socket
import stat
import struct
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from collections import namedtuple
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
RECIPES_DIR = SCRIPT_DIR / "recipes"
LOCAL_CONFIG_PATH = SCRIPT_DIR / "harness.local.json"
DEFAULT_DATA = Path(os.environ.get(
    "KERNEL_HARNESS_DIR", SCRIPT_DIR / "data")).expanduser()
# Pre-consolidation runtime data lived directly in the repo root.
LEGACY_DATA_ROOT = SCRIPT_DIR
LEGACY_DATA_DIRS = (
    "cache", "kernels", "build", "logs", "run", "share", "userland", "zts",
)

REPOS = {
    "bookworm": "https://deb.debian.org/debian",
    "bookworm-backports": "https://deb.debian.org/debian",
    "trixie": "https://deb.debian.org/debian",
    "trixie-backports": "https://deb.debian.org/debian",
    "forky": "https://deb.debian.org/debian",
    "sid": "https://deb.debian.org/debian",
    "experimental": "https://deb.debian.org/debian",
    "bullseye": "https://archive.debian.org/debian",
    "bullseye-backports": "https://archive.debian.org/debian",
}
DEFAULT_SUITES = [
    "trixie", "trixie-backports", "forky", "sid", "experimental",
    "bookworm", "bullseye",
]
PKG_PREFIXES = (
    "linux-image-", "linux-binary-", "linux-headers-", "linux-kbuild-",
    "linux-base-", "linux-compiler-", "linux-modules-",
)
EXTRA_PKGS = (
    "libc6", "libelf1t64", "busybox-static", "dropbear-bin",
    "qemu-guest-agent",
)
UA = "kernel-harness/2"

DROPBEAR_VERSION = "2022.83"
DROPBEAR_URL = (
    "https://deb.debian.org/debian/pool/main/d/dropbear/"
    f"dropbear_{DROPBEAR_VERSION}.orig.tar.bz2")
GUEST_MODULES = (
    "virtio_net", "virtio_pci", "9p", "9pnet", "9pnet_virtio",
    "virtio_console",
)
GUEST_MODULES_S390X = (
    "virtio_net", "9p", "9pnet", "9pnet_virtio", "virtio_console",
)
GUEST_DEVICES = (
    ("dev/console", stat.S_IFCHR | 0o600, 5, 1),
    ("dev/null", stat.S_IFCHR | 0o666, 1, 3),
    ("dev/ptmx", stat.S_IFCHR | 0o666, 5, 2),
    ("dev/ttyS0", stat.S_IFCHR | 0o600, 4, 64),
)

# ---------------------------------------------------------------------------
# Core model: architectures, identities, version ordering, cache/staging,
# package extraction and manifest normalization.  Shared by all adapters.
# ---------------------------------------------------------------------------

CANONICAL_ARCHES = (
    "amd64", "arm64", "riscv64", "ppc64le", "s390x", "armhf", "i386",
)
ARCH_ALIASES = {
    "amd64": "amd64",
    "x86_64": "amd64",
    "x86-64": "amd64",
    "x64": "amd64",
    "arm64": "arm64",
    "aarch64": "arm64",
    "riscv64": "riscv64",
    "riscv": "riscv64",
    "rv64": "riscv64",
    "ppc64le": "ppc64le",
    "ppc64el": "ppc64le",
    "powerpc64le": "ppc64le",
    "s390x": "s390x",
    "armhf": "armhf",
    "arm32": "armhf",
    "armv7l": "armhf",
    "armv7": "armhf",
    "i386": "i386",
    "x86": "i386",
    "i686": "i386",
    "ia32": "i386",
}
DEBIAN_REPO_ARCHES = {
    "amd64": "amd64", "arm64": "arm64", "riscv64": "riscv64",
    "ppc64le": "ppc64el", "s390x": "s390x", "armhf": "armhf",
    "i386": "i386",
}
DEBIAN_ARCH_PROFILES = {
    "amd64": {"repo_arch": "amd64", "package_arch": "amd64",
              "style": "legacy"},
    "arm64": {"repo_arch": "arm64", "package_arch": "arm64",
              "style": "legacy"},
    "riscv64": {"repo_arch": "riscv64", "package_arch": "riscv64",
                "style": "simple"},
    "ppc64le": {"repo_arch": "ppc64el", "package_arch": "powerpc64le",
                "style": "ppc64le"},
    "s390x": {"repo_arch": "s390x", "package_arch": "s390x",
              "style": "simple"},
    "armhf": {"repo_arch": "armhf", "package_arch": "armmp",
              "style": "armhf"},
    "i386": {"repo_arch": "i386", "package_arch": "686",
             "style": "i386"},
}
DEBIAN_RELEASE_ARCHES = {
    "trixie": ("amd64", "arm64", "riscv64", "ppc64le", "s390x",
               "armhf"),
    "forky": ("amd64", "arm64", "riscv64", "ppc64le", "s390x",
              "armhf"),
    "sid": ("amd64", "arm64", "riscv64", "ppc64le", "s390x",
            "armhf"),
    "experimental": ("amd64", "arm64", "ppc64le", "s390x", "armhf"),
    "bookworm": ("amd64", "arm64", "ppc64le", "s390x", "armhf",
                 "i386"),
    "bullseye": ("amd64", "arm64", "ppc64le", "s390x", "armhf",
                 "i386"),
}
INDEX_TTL = 24 * 3600
PRUNE_STALE_AGE = 6 * 3600
MANIFEST_SCHEMA = 2
PIN_MARKER = ".pinned"
DEBIAN_ABS_PATH_PREFIXES = (
    b"/usr/src/linux-headers-",
    b"/usr/src/linux-kbuild-",
    b"/usr/src/linux-compiler-",
    b"/usr/lib/linux-kbuild-",
)
UBUNTU_REPO_BASES = {
    "amd64": "https://archive.ubuntu.com/ubuntu",
    "arm64": "https://ports.ubuntu.com/ubuntu-ports",
    "riscv64": "https://ports.ubuntu.com/ubuntu-ports",
    "ppc64le": "https://ports.ubuntu.com/ubuntu-ports",
    "s390x": "https://ports.ubuntu.com/ubuntu-ports",
    "armhf": "https://ports.ubuntu.com/ubuntu-ports",
}
UBUNTU_REPO_ARCHES = {
    "amd64": "amd64", "arm64": "arm64", "riscv64": "riscv64",
    "ppc64le": "ppc64el", "s390x": "s390x", "armhf": "armhf",
}
UBUNTU_ARCHES = ("amd64", "arm64", "riscv64", "ppc64le", "s390x",
                 "armhf")
UBUNTU_POCKETS = (
    ("release", ""),
    ("updates", "-updates"),
    ("security", "-security"),
    ("backports", "-backports"),
)
UBUNTU_STREAMS = ("ga", "hwe", "backports")
UBUNTU_ACTIVE_STATUSES = (
    "Active Development", "Current Stable Release", "Supported",
)
UBUNTU_LAUNCHPAD_SERIES_URL = "https://api.launchpad.net/1.0/ubuntu/series"
UBUNTU_PKG_PREFIXES = (
    "linux-image-", "linux-headers-", "linux-modules-", "linux-hwe-",
    "linux-kbuild-", "linux-base-",
)
UBUNTU_EXTRA_PKGS = ("linux-base",)
UBUNTU_VENDOR_HEADERS_RE = re.compile(
    r"^linux-(?:[a-z0-9.]+-)*headers-")
UBUNTU_ABS_PATH_PREFIXES = (
    b"/usr/src/linux-headers-",
    b"/usr/src/linux-hwe-",
    b"/usr/src/linux-kbuild-",
    b"/usr/lib/linux-kbuild-",
)
FEDORA_BODHI_RELEASES_URL = (
    "https://bodhi.fedoraproject.org/releases?state=current")
FEDORA_REPO_ROOT = "https://dl.fedoraproject.org/pub/fedora/linux"
FEDORA_REPO_ARCHES = {"amd64": "x86_64", "arm64": "aarch64"}
FEDORA_ARCHES = ("amd64", "arm64")
FEDORA_STREAMS = ("default",)
FEDORA_RELEASE_RE = re.compile(r"^F(\d+)$")
FEDORA_ABS_PATH_PREFIXES = (b"/usr/src/kernels/",)
FEDORA_PKG_CORE = "kernel-core"
FEDORA_PKG_DEVEL = "kernel-devel"
FEDORA_PKG_DEVEL_MATCHED = "kernel-devel-matched"
FEDORA_PKG_HEADERS = "kernel-headers"
FEDORA_PKG_MODULES_CORE = "kernel-modules-core"
FEDORA_PKG_MODULES = "kernel-modules"
FEDORA_PKG_MODULES_EXTRA = "kernel-modules-extra"
RHEL_FAMILY_NAMES = ("almalinux", "rocky", "rhel")
RHEL_FAMILY_REPO_ARCHES = {
    "amd64": "x86_64", "arm64": "aarch64",
    "ppc64le": "ppc64le", "s390x": "s390x",
}
RHEL_FAMILY_ARCHES = ("amd64", "arm64", "ppc64le", "s390x")
RHEL_FAMILY_STREAMS = ("default",)
RHEL_FAMILY_MAJORS = ("8", "9", "10")
RHEL_FAMILY_ABS_PATH_PREFIXES = (b"/usr/src/kernels/",)
RHEL_PKG_CORE = "kernel-core"
RHEL_PKG_DEVEL = "kernel-devel"
RHEL_PKG_DEVEL_MATCHED = "kernel-devel-matched"
RHEL_PKG_HEADERS = "kernel-headers"
RHEL_PKG_MODULES_CORE = "kernel-modules-core"
RHEL_PKG_MODULES = "kernel-modules"
RHEL_PKG_MODULES_EXTRA = "kernel-modules-extra"
ALMALINUX_REPO_ROOT = "https://repo.almalinux.org/almalinux"
ROCKY_REPO_ROOT = "https://dl.rockylinux.org/pub/rocky"
RHEL_FAMILY_REPO_ROOTS = {
    "almalinux": ALMALINUX_REPO_ROOT,
    "rocky": ROCKY_REPO_ROOT,
}
RHEL_FAMILY_LABELS = {
    "almalinux": "AlmaLinux",
    "rocky": "RockyLinux",
    "rhel": "RHEL",
}
RHEL_FAMILY_KEYRING_ENVS = {
    "almalinux": "ALMALINUX_GPG_KEYRING",
    "rocky": "ROCKY_GPG_KEYRING",
    "rhel": "RHEL_GPG_KEYRING",
}
RHEL_UNCONFIGURED_MSG = (
    "RHEL repository is subscription-gated or not configured; set "
    "RHEL_REPO_URL (base layout <base>/<major>/{BaseOS,AppStream}/<arch>/os) "
    "or RHEL_REPOS (explicit repository base list), with optional "
    "RHEL_USER/RHEL_PASSWORD for HTTP Basic authentication, or use "
    "--distro almalinux or --distro rocky")


class HarnessError(Exception):
    pass


Identity = namedtuple("Identity", "distro release stream flavor arch")
KernelRef = namedtuple(
    "KernelRef", "id dir manifest identity canonical_id legacy_ids arg")

DEFAULT_FLAVOR = "generic"


def normalize_flavor(value):
    if value is None:
        return DEFAULT_FLAVOR
    text = str(value).strip().lower()
    return text or DEFAULT_FLAVOR


def normalize_identity(values):
    """Return a five-field Identity from old four-field or new records."""
    if isinstance(values, Identity):
        return Identity(values.distro, values.release, values.stream,
                        normalize_flavor(values.flavor), values.arch)
    if isinstance(values, dict):
        if values.get("identity"):
            return normalize_identity(values["identity"])
        return Identity(values.get("distro"), values.get("release"),
                        values.get("stream"),
                        normalize_flavor(values.get("flavor")),
                        values.get("arch"))
    items = list(values or ())
    if len(items) == 4:
        distro, release, stream, arch = items
        return Identity(distro, release, stream, DEFAULT_FLAVOR, arch)
    if len(items) == 5:
        distro, release, stream, flavor, arch = items
        return Identity(distro, release, stream,
                        normalize_flavor(flavor), arch)
    fail(f"invalid kernel identity {values!r}; expected 4 or 5 fields")


def die(msg):
    print(f"error: {msg}", file=sys.stderr)
    raise SystemExit(1)


def fail(msg):
    raise HarnessError(msg)


def canonical_arch(value):
    if value is None:
        fail("architecture is required")
    key = str(value).strip().lower()
    arch = ARCH_ALIASES.get(key)
    if arch is None:
        fail(f"unsupported architecture '{value}'; supported: "
             f"{', '.join(CANONICAL_ARCHES)}")
    return arch


def parse_arch_args(values):
    arches = []
    for value in values or []:
        for part in str(value).split(","):
            part = part.strip()
            if not part:
                continue
            arch = canonical_arch(part)
            if arch not in arches:
                arches.append(arch)
    return arches


def canonical_kernel_id(distro, release, stream, flavor, arch, token):
    def clean(value):
        return re.sub(r"[\s/]+", "_", str(value))

    return "-".join([
        clean(distro), clean(release), clean(stream),
        clean(normalize_flavor(flavor)), clean(arch), clean(token),
    ])


def legacy_canonical_kernel_id(distro, release, stream, arch, token):
    """Pre-flavor canonical ID; kept only as a compatibility alias."""
    def clean(value):
        return re.sub(r"[\s/]+", "_", str(value))

    return "-".join([
        clean(distro), clean(release), clean(stream), clean(arch),
        clean(token),
    ])


def iso_time(ts=None):
    if ts is None:
        ts = int(time.time())
    return datetime.datetime.fromtimestamp(
        int(ts), datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def int_size(value):
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


# Debian package version ordering (dpkg --compare-versions semantics).

def validate_dpkg_version(version):
    if not isinstance(version, str) or not version:
        raise ValueError("empty Debian version")
    if "^" in version:
        raise ValueError(
            f"invalid Debian version '{version}': '^' is not allowed")
    if any(ch.isspace() for ch in version):
        raise ValueError(
            f"invalid Debian version '{version}': whitespace not allowed")


def _dpkg_parse_version(version):
    validate_dpkg_version(version)
    epoch = 0
    rest = version
    if ":" in version:
        epoch_s, rest = version.split(":", 1)
        if not epoch_s.isdigit():
            raise ValueError(
                f"invalid Debian epoch in version '{version}'")
        epoch = int(epoch_s)
    if "-" in rest:
        upstream, revision = rest.rsplit("-", 1)
    else:
        upstream, revision = rest, ""
    return epoch, upstream, revision


def _dpkg_order(ch):
    if ch == "~":
        return -1
    if ch == "":
        return 0
    if ch.isdigit():
        return 0
    if ("A" <= ch <= "Z") or ("a" <= ch <= "z"):
        return ord(ch)
    return ord(ch) + 256


def _dpkg_verrevcmp(a, b):
    i = j = 0
    while i < len(a) or j < len(b):
        while ((i < len(a) and not a[i].isdigit()) or
               (j < len(b) and not b[j].isdigit())):
            ac = _dpkg_order(a[i] if i < len(a) else "")
            bc = _dpkg_order(b[j] if j < len(b) else "")
            if ac != bc:
                return -1 if ac < bc else 1
            if i < len(a):
                i += 1
            if j < len(b):
                j += 1
        while i < len(a) and a[i] == "0":
            i += 1
        while j < len(b) and b[j] == "0":
            j += 1
        first_diff = 0
        while (i < len(a) and a[i].isdigit() and
               j < len(b) and b[j].isdigit()):
            if first_diff == 0 and a[i] != b[j]:
                first_diff = -1 if a[i] < b[j] else 1
            i += 1
            j += 1
        if i < len(a) and a[i].isdigit():
            return 1
        if j < len(b) and b[j].isdigit():
            return -1
        if first_diff:
            return first_diff
    return 0


def dpkg_version_compare(a, b):
    ea, ua, ra = _dpkg_parse_version(a)
    eb, ub, rb = _dpkg_parse_version(b)
    if ea != eb:
        return -1 if ea < eb else 1
    c = _dpkg_verrevcmp(ua, ub)
    if c:
        return c
    return _dpkg_verrevcmp(ra, rb)


# RPM EVR ordering (rpmvercmp semantics, including ~ and ^).

def rpmvercmp(a, b):
    i = j = 0
    n, m = len(a), len(b)
    while i < n or j < m:
        while i < n and not a[i].isalnum() and a[i] not in "~^":
            i += 1
        while j < m and not b[j].isalnum() and b[j] not in "~^":
            j += 1
        if (i < n and a[i] == "~") or (j < m and b[j] == "~"):
            if not (i < n and a[i] == "~"):
                return 1
            if not (j < m and b[j] == "~"):
                return -1
            i += 1
            j += 1
            continue
        if (i < n and a[i] == "^") or (j < m and b[j] == "^"):
            if i >= n:
                return -1
            if j >= m:
                return 1
            if a[i] != "^":
                return 1
            if b[j] != "^":
                return -1
            i += 1
            j += 1
            continue
        if i >= n or j >= m:
            break
        if a[i].isdigit():
            if not b[j].isdigit():
                return 1
            while i < n and a[i] == "0":
                i += 1
            while j < m and b[j] == "0":
                j += 1
            si, sj = i, j
            while i < n and a[i].isdigit():
                i += 1
            while j < m and b[j].isdigit():
                j += 1
            sa, sb = a[si:i], b[sj:j]
            if len(sa) != len(sb):
                return 1 if len(sa) > len(sb) else -1
            if sa != sb:
                return 1 if sa > sb else -1
        else:
            if b[j].isdigit():
                return -1
            si, sj = i, j
            while i < n and a[i].isalpha():
                i += 1
            while j < m and b[j].isalpha():
                j += 1
            sa, sb = a[si:i], b[sj:j]
            if sa != sb:
                return 1 if sa > sb else -1
    if i >= n and j >= m:
        return 0
    return -1 if i >= n else 1


def rpm_parse_evr(evr):
    if isinstance(evr, tuple):
        if len(evr) == 3:
            return int(evr[0]), str(evr[1]), str(evr[2])
        if len(evr) == 2:
            return int(evr[0]), str(evr[1]), ""
    epoch = 0
    rest = str(evr)
    if ":" in rest:
        epoch_s, rest = rest.split(":", 1)
        if not epoch_s.isdigit():
            raise ValueError(f"invalid RPM epoch in '{evr}'")
        epoch = int(epoch_s)
    if "-" in rest:
        version, release = rest.rsplit("-", 1)
    else:
        version, release = rest, ""
    return epoch, version, release


def rpm_evr_compare(a, b):
    ea, va, ra = rpm_parse_evr(a)
    eb, vb, rb = rpm_parse_evr(b)
    if ea != eb:
        return -1 if ea < eb else 1
    c = rpmvercmp(va, vb)
    if c:
        return c
    return rpmvercmp(ra, rb)


# Cache layout, TTL, locking and atomic directory replacement helpers.

def atomic_write_bytes(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}")
    try:
        tmp.write_bytes(data)
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def atomic_write_json(path, obj):
    atomic_write_bytes(path, json.dumps(obj, indent=2).encode())


def cache_index_path(data_dir, distro, release, arch, stream):
    return (Path(data_dir) / "cache" / "index" / distro / release / arch /
            f"{stream}.json")


def cache_meta_dir(data_dir, distro, release, arch, stream):
    return (Path(data_dir) / "cache" / "meta" / distro / release / arch /
            stream)


def cache_pkg_dir(data_dir, distro, release, arch):
    return Path(data_dir) / "cache" / "pkgs" / distro / release / arch


def file_is_fresh(path, ttl=INDEX_TTL):
    try:
        return time.time() - Path(path).stat().st_mtime < ttl
    except OSError:
        return False


def join_url(base, rel):
    return f"{base.rstrip('/')}/{rel.lstrip('/')}"


def lock_timeout_default():
    raw = os.environ.get("KERNEL_HARNESS_LOCK_TIMEOUT", "600")
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return 600.0
    return value if value >= 0 else 600.0


_REFRESH_SESSION = None


class refresh_session:
    """Deduplicate --refresh metadata fetches within one command."""

    def __enter__(self):
        global _REFRESH_SESSION
        self._previous = _REFRESH_SESSION
        _REFRESH_SESSION = {"memos": {}}
        return self

    def __exit__(self, exc_type, exc, tb):
        global _REFRESH_SESSION
        _REFRESH_SESSION = self._previous
        return False


def refresh_memo_get(name, key):
    if _REFRESH_SESSION is None:
        return None
    return _REFRESH_SESSION["memos"].get((name, key))


def refresh_memo_set(name, key, value):
    if _REFRESH_SESSION is not None:
        _REFRESH_SESSION["memos"][(name, key)] = value
    return value


class FileLock:
    def __init__(self, data_dir, name, timeout=None):
        safe = re.sub(r"[^A-Za-z0-9_.+-]+", "_", name)
        self.path = Path(data_dir) / "cache" / "locks" / f"{safe}.lock"
        self.timeout = (lock_timeout_default() if timeout is None
                        else float(timeout))

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._fh = open(self.path, "a+")
        deadline = time.time() + self.timeout
        waited = False
        while True:
            try:
                fcntl.flock(self._fh.fileno(),
                            fcntl.LOCK_EX | fcntl.LOCK_NB)
                return self
            except BlockingIOError:
                if not waited:
                    print(f"waiting for lock {self.path.name} ...",
                          file=sys.stderr)
                    waited = True
                if time.time() >= deadline:
                    self._fh.close()
                    fail(f"timed out waiting for lock {self.path} after "
                         f"{self.timeout:g}s; another harness process holds "
                         f"it")
                time.sleep(0.1)
            except OSError as e:
                self._fh.close()
                fail(f"cannot lock {self.path}: {e}")

    def __exit__(self, exc_type, exc, tb):
        try:
            fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
        finally:
            self._fh.close()
        return False


def make_staging_dir(data_dir, prefix):
    tmp_root = Path(data_dir) / "cache" / "tmp"
    tmp_root.mkdir(parents=True, exist_ok=True)
    return Path(tempfile.mkdtemp(prefix=f"{prefix}{os.getpid()}-",
                               dir=tmp_root))


def package_cache_lock(data_dir, cache_path):
    """Serialize access to one shared package-cache file across fetches."""
    digest = hashlib.sha256(str(Path(cache_path)).encode()).hexdigest()[:24]
    stem = re.sub(r"[^A-Za-z0-9_.+-]+", "_", Path(cache_path).name)[:48]
    return FileLock(data_dir, f"pkg-{stem}-{digest}")


def _move_dir(src, dst):
    try:
        os.replace(str(src), str(dst))
    except OSError as e:
        if e.errno == errno.EXDEV:
            shutil.move(str(src), str(dst))
        else:
            raise


def atomic_install_dir(staging, target, data_dir):
    staging = Path(staging)
    target = Path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    backup = None
    pinned_bytes = None
    if target.is_dir() and not target.is_symlink():
        marker = target / PIN_MARKER
        if marker.is_file() and not marker.is_symlink():
            try:
                pinned_bytes = marker.read_bytes()
            except OSError as e:
                fail(f"cannot read pin marker {marker}: {e}")
    if pinned_bytes is not None and \
            not (staging / PIN_MARKER).exists() and \
            not (staging / PIN_MARKER).is_symlink():
        try:
            atomic_write_bytes(staging / PIN_MARKER, pinned_bytes)
        except OSError as e:
            fail(f"cannot preserve pin marker for {target}: {e}")
    try:
        if target.exists() or target.is_symlink():
            tmp_root = Path(data_dir) / "cache" / "tmp"
            tmp_root.mkdir(parents=True, exist_ok=True)
            backup = tmp_root / f"backup-{target.name}-{time.time_ns()}"
            _move_dir(target, backup)
        _move_dir(staging, target)
    except Exception as e:
        if backup is not None and backup.exists() and not target.exists():
            try:
                _move_dir(backup, target)
            except OSError:
                pass
        if isinstance(e, HarnessError):
            raise
        fail(f"failed to install directory {target}: {e}")
    if backup is not None:
        if backup.is_dir() and not backup.is_symlink():
            shutil.rmtree(backup, ignore_errors=True)
        else:
            backup.unlink(missing_ok=True)


# Download and checksum verification helpers.

def http_get_bytes(url, timeout=180, auth=None):
    try:
        with http_open(url, timeout=timeout, auth=auth) as r:
            return r.read()
    except urllib.error.HTTPError as e:
        fail(f"cannot fetch {url}: HTTP {e.code}")
    except urllib.error.URLError as e:
        fail(f"cannot fetch {url}: {e.reason}")
    except Exception as e:
        fail(f"cannot fetch {url}: {e}")


def _is_file_url(url):
    return str(url).lower().startswith("file://")


def _file_url_path(url):
    parts = urllib.parse.urlsplit(str(url))
    return Path(urllib.request.url2pathname(parts.path))


def _file_url_missing(error):
    reason = getattr(error, "reason", error)
    if isinstance(reason, OSError) and reason.errno == errno.ENOENT:
        return True
    return isinstance(reason, FileNotFoundError) or \
        "No such file or directory" in str(reason)


def http_get_optional(url, timeout=180, auth=None):
    try:
        with http_open(url, timeout=timeout, auth=auth) as r:
            return r.read(), None
    except urllib.error.HTTPError as e:
        if e.code in (404, 410):
            return None, e.code
        fail(f"cannot fetch {url}: HTTP {e.code}")
    except urllib.error.URLError as e:
        if _is_file_url(url) and _file_url_missing(e):
            return None, 404
        fail(f"cannot fetch {url}: {e.reason}")
    except Exception as e:
        fail(f"cannot fetch {url}: {e}")


def apt_package_checksum(pkg):
    sha256 = (pkg.get("SHA256") or "").strip().lower()
    if sha256:
        return "sha256", sha256
    sha512 = (pkg.get("SHA512") or "").strip().lower()
    if sha512:
        return "sha512", sha512
    ctype = (pkg.get("ChecksumType") or pkg.get("checksum_type") or
             "").strip().lower()
    cval = (pkg.get("Checksum") or pkg.get("checksum") or
            "").strip().lower()
    if ctype and cval:
        return ctype, cval
    return None, None


def verify_file_checksum(path, pkg, url=None):
    ctype, expected = apt_package_checksum(pkg)
    if ctype is None:
        fail(f"missing SHA256/SHA512 checksum for "
             f"{pkg.get('Package') or pkg.get('name') or path}"
             f"{' (' + url + ')' if url else ''}")
    if ctype not in ("sha256", "sha512"):
        fail(f"unsupported checksum type '{ctype}' for "
             f"{pkg.get('Package') or pkg.get('name') or path}"
             f"{' (' + url + ')' if url else ''}")
    h256 = hashlib.sha256()
    h512 = hashlib.sha512() if ctype == "sha512" else None
    with open(path, "rb") as f:
        while True:
            chunk = f.read(1 << 20)
            if not chunk:
                break
            h256.update(chunk)
            if h512 is not None:
                h512.update(chunk)
    sha256 = h256.hexdigest()
    actual = sha256 if ctype == "sha256" else h512.hexdigest()
    if actual != expected:
        fail(f"{ctype.upper()} mismatch for {url or path}: "
             f"expected {expected} got {actual}")
    return {"sha256": sha256, "checksum_type": ctype, "checksum": expected}


def parse_apt_release_checksums(text):
    sections = {}
    current = None
    for line in text.splitlines():
        if not line.strip():
            current = None
            continue
        key = line.split(":", 1)[0].strip()
        if key in ("MD5Sum", "SHA1", "SHA256", "SHA512"):
            current = key.lower()
            sections.setdefault(current, {})
            continue
        if current and line[0] in " \t":
            parts = line.split()
            if len(parts) >= 3:
                digest, size, path = parts[0], parts[1], parts[2]
                sections[current][path] = (
                    digest.lower(), int(size) if size.isdigit() else None)
    return sections


def verify_apt_index_bytes(raw, checksums, rel_path, url):
    ctype = expected = expected_size = None
    for candidate_type in ("sha256", "sha512"):
        entry = checksums.get(candidate_type, {}).get(rel_path)
        if entry is not None:
            ctype = candidate_type
            expected, expected_size = entry
            break
    if ctype is None:
        fail(f"no SHA256/SHA512 checksum for {rel_path} in Release for {url}")
    if expected_size is not None and len(raw) != expected_size:
        fail(f"size mismatch for {url}: expected {expected_size} "
             f"got {len(raw)}")
    sha256 = hashlib.sha256(raw).hexdigest()
    if ctype == "sha256":
        if sha256 != expected:
            fail(f"SHA256 mismatch for {url}: expected {expected} "
                 f"got {sha256}")
    else:
        sha512 = hashlib.sha512(raw).hexdigest()
        if sha512 != expected:
            fail(f"SHA512 mismatch for {url}: expected {expected} "
                 f"got {sha512}")
    return ctype, expected, sha256


# Generic package extraction interface and archive path safety.

def validate_archive_member(member):
    if not member:
        fail("archive contains an empty member path")
    path = member
    while path.startswith("./"):
        path = path[2:]
    if not path:
        fail(f"invalid archive member path '{member}'")
    if path.startswith("/") or re.match(r"^[A-Za-z]:", path):
        fail(f"unsafe absolute archive member path '{member}'")
    if any(part == ".." for part in Path(path).parts):
        fail(f"unsafe archive member path '{member}'")
    return path


def validate_archive_members(members):
    for member in members:
        validate_archive_member(member)


class PackageExtractor:
    format = None

    def list_members(self, package):
        raise NotImplementedError

    def extract(self, package, dst):
        raise NotImplementedError

    def extract_members(self, package, members, dst):
        raise NotImplementedError


class DebExtractor(PackageExtractor):
    format = "deb"

    def list_members(self, package):
        return list_deb_members(package)

    def extract(self, package, dst):
        members = self.list_members(package)
        validate_archive_members(members)
        Path(dst).mkdir(parents=True, exist_ok=True)
        try:
            subprocess.run(
                ["dpkg-deb", "-x", str(package), str(dst)], check=True)
        except (OSError, subprocess.CalledProcessError) as e:
            fail(f"DEB extraction failed for {package}: {e}")

    def extract_members(self, package, members, dst):
        validate_archive_members(members)
        extract_deb_members(package, members, dst)


class RpmExtractor(PackageExtractor):
    format = "rpm"

    def list_members(self, package):
        try:
            p1 = subprocess.Popen(
                ["rpm2cpio", str(package)], stdout=subprocess.PIPE,
                stderr=subprocess.PIPE)
            p2 = subprocess.run(
                ["cpio", "-it", "--quiet"], stdin=p1.stdout,
                capture_output=True, text=True)
            p1.stdout.close()
            err = p1.stderr.read() if p1.stderr else b""
            rc1 = p1.wait()
        except OSError as e:
            fail(f"cannot list RPM {package}: {e}")
        if rc1 != 0 or p2.returncode != 0:
            fail(f"cannot list RPM {package}: "
                 f"{err.decode(errors='replace')} {p2.stderr}")
        return [line.strip() for line in p2.stdout.splitlines()
                if line.strip()]

    def extract(self, package, dst):
        members = self.list_members(package)
        validate_archive_members(members)
        Path(dst).mkdir(parents=True, exist_ok=True)
        try:
            p1 = subprocess.Popen(
                ["rpm2cpio", str(package)], stdout=subprocess.PIPE,
                stderr=subprocess.PIPE)
            p2 = subprocess.run(
                ["cpio", "-idm", "--quiet", "--no-absolute-filenames"],
                stdin=p1.stdout, cwd=str(dst), capture_output=True)
            p1.stdout.close()
            err = p1.stderr.read() if p1.stderr else b""
            rc1 = p1.wait()
        except OSError as e:
            fail(f"RPM extraction failed for {package}: {e}")
        if rc1 != 0 or p2.returncode != 0:
            fail(f"RPM extraction failed for {package}: "
                 f"{err.decode(errors='replace')} "
                 f"{p2.stderr.decode(errors='replace')}")

    def extract_members(self, package, members, dst):
        extract_rpm_members(package, members, dst)


def _cpio_newc_field(hdr, index):
    start = 6 + index * 8
    try:
        return int(hdr[start:start + 8], 16)
    except ValueError:
        fail(f"invalid cpio newc header field at offset {start}")


def _cpio_read_exact(stream, count):
    data = bytearray()
    while len(data) < count:
        chunk = stream.read(count - len(data))
        if not chunk:
            fail("truncated cpio archive")
        data += chunk
    return bytes(data)


def extract_rpm_members(package, members, dst):
    """Extract only selected members from an RPM cpio payload."""
    wanted = {}
    for member in members:
        safe = validate_archive_member(member)
        wanted[safe] = member
    dst = Path(dst)
    dst.mkdir(parents=True, exist_ok=True)
    try:
        proc = subprocess.Popen(
            ["rpm2cpio", str(package)], stdout=subprocess.PIPE,
            stderr=subprocess.PIPE)
    except OSError as e:
        fail(f"RPM extraction failed for {package}: {e}")
    try:
        while True:
            hdr = proc.stdout.read(110)
            if not hdr:
                break
            if len(hdr) < 110:
                fail(f"truncated cpio header in RPM {package}")
            if hdr[:6] not in (b"070701", b"070702"):
                fail(f"unsupported cpio magic {hdr[:6]!r} in RPM "
                     f"{package}")
            mode = _cpio_newc_field(hdr, 1)
            size = _cpio_newc_field(hdr, 6)
            namesize = _cpio_newc_field(hdr, 11)
            name_raw = _cpio_read_exact(proc.stdout, namesize)
            pad = (4 - ((110 + namesize) % 4)) % 4
            if pad:
                _cpio_read_exact(proc.stdout, pad)
            name = name_raw.rstrip(b"\0").decode("utf-8", "replace")
            data_pad = (4 - (size % 4)) % 4
            if name == "TRAILER!!!":
                if size:
                    _cpio_read_exact(proc.stdout, size)
                if data_pad:
                    _cpio_read_exact(proc.stdout, data_pad)
                break
            try:
                safe = validate_archive_member(name)
            except HarnessError:
                # Do not extract unsafe names; consume its data safely.
                if size:
                    remaining = size
                    while remaining:
                        chunk = proc.stdout.read(
                            min(remaining, 1 << 20))
                        if not chunk:
                            fail(f"truncated cpio member data in RPM "
                                 f"{package}")
                        remaining -= len(chunk)
                if data_pad:
                    _cpio_read_exact(proc.stdout, data_pad)
                continue
            selected = safe in wanted
            if not selected:
                remaining = size
                while remaining:
                    chunk = proc.stdout.read(min(remaining, 1 << 20))
                    if not chunk:
                        fail(f"truncated cpio member data in RPM "
                             f"{package}")
                    remaining -= len(chunk)
                if data_pad:
                    _cpio_read_exact(proc.stdout, data_pad)
                continue
            target = dst / safe
            if not _is_within_root(target, dst):
                fail(f"unsafe RPM member path {name!r} in {package}")
            if stat.S_ISDIR(mode):
                target.mkdir(parents=True, exist_ok=True)
                data = b""
                if size:
                    remaining = size
                    while remaining:
                        chunk = proc.stdout.read(
                            min(remaining, 1 << 20))
                        if not chunk:
                            fail(f"truncated cpio member data in RPM "
                                 f"{package}")
                        remaining -= len(chunk)
                if data_pad:
                    _cpio_read_exact(proc.stdout, data_pad)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.exists() or target.is_symlink():
                target.unlink()
            remaining = size
            if stat.S_IFLNK == stat.S_IFMT(mode):
                data = _cpio_read_exact(proc.stdout, size)
                link_target = data.decode("utf-8", "replace")
                target.symlink_to(link_target)
            else:
                with open(target, "wb") as out:
                    while remaining:
                        chunk = proc.stdout.read(
                            min(remaining, 1 << 20))
                        if not chunk:
                            fail(f"truncated cpio member data in RPM "
                                 f"{package}")
                        out.write(chunk)
                        remaining -= len(chunk)
                target.chmod(stat.S_IMODE(mode) or 0o644)
            if data_pad:
                _cpio_read_exact(proc.stdout, data_pad)
        err = proc.stderr.read() if proc.stderr else b""
        rc = proc.wait()
    finally:
        if proc.stdout:
            proc.stdout.close()
        if proc.stderr:
            proc.stderr.close()
    if rc != 0:
        fail(f"failed to extract members from RPM {package}: "
             f"{err.decode(errors='replace')}")


def get_extractor(package):
    suffix = Path(package).suffix.lower()
    if suffix == ".deb":
        return DebExtractor()
    if suffix == ".rpm":
        return RpmExtractor()
    fail(f"unsupported package format for {package}")


# Symlink and absolute-text-path normalization.

def _is_within_root(path, root):
    try:
        Path(path).resolve().relative_to(Path(root).resolve())
        return True
    except ValueError:
        return False


def normalize_symlinks(root, notes=None):
    root = Path(root)
    fixed = []
    unresolved = []
    for path in sorted(root.rglob("*")):
        if not path.is_symlink():
            continue
        target = os.readlink(path)
        rel = path.relative_to(root).as_posix()
        if os.path.isabs(target):
            candidate = root / target.lstrip("/")
            if candidate.exists() or candidate.is_symlink():
                new_target = os.path.relpath(candidate, path.parent)
                if new_target != target:
                    path.unlink()
                    path.symlink_to(new_target)
                    fixed.append({"path": rel, "old": target,
                                  "new": new_target})
            else:
                unresolved.append({"path": rel, "target": target,
                                   "reason": "absolute target not found"})
            continue
        resolved = (path.parent / target).resolve(strict=False)
        if not _is_within_root(resolved, root):
            candidate = root / target.lstrip("/")
            if candidate.exists() or candidate.is_symlink():
                new_target = os.path.relpath(candidate, path.parent)
                path.unlink()
                path.symlink_to(new_target)
                fixed.append({"path": rel, "old": target,
                              "new": new_target})
            else:
                unresolved.append({"path": rel, "target": target,
                                   "reason": "escapes extraction root"})
    if notes is not None:
        notes.extend([f"unresolved symlink {u['path']} -> {u['target']} "
                      f"({u['reason']})" for u in unresolved])
    return {"fixed": fixed, "unresolved": unresolved}


def normalize_absolute_text_paths(root, prefixes, scope_dirs=("usr/src",
                                                             "usr/lib"),
                                  max_size=4 * 1024 * 1024,
                                  target_root=None):
    root = Path(root)
    replacement_root = Path(target_root) if target_root is not None else root
    pairs = []
    for prefix in prefixes:
        if isinstance(prefix, str):
            prefix = prefix.encode()
        pairs.append((prefix, str(replacement_root).encode() + prefix))
    fixed_files = []
    for scope in scope_dirs:
        base = root / scope
        if not base.exists():
            continue
        for path in base.rglob("*"):
            if path.is_symlink() or not path.is_file():
                continue
            try:
                if path.stat().st_size > max_size:
                    continue
                data = path.read_bytes()
            except OSError:
                continue
            if b"\0" in data:
                continue
            new = data
            for old, replacement in pairs:
                new = new.replace(old, replacement)
            if new != data:
                path.write_bytes(new)
                fixed_files.append(path.relative_to(root).as_posix())
    return {"count": len(fixed_files), "files": fixed_files}


def ensure_module_links(root, linux_src, linux_obj):
    root = Path(root)
    created = []
    for base in (root / "lib/modules", root / "usr/lib/modules"):
        if not base.is_dir():
            continue
        for moddir in sorted(base.iterdir()):
            if not moddir.is_dir():
                continue
            for name, target in (("build", linux_obj), ("source", linux_src)):
                if target is None or not Path(target).is_dir():
                    continue
                link = moddir / name
                if link.is_symlink():
                    if link.exists():
                        continue
                    link.unlink()
                    new_target = os.path.relpath(target, moddir)
                    link.symlink_to(new_target)
                    created.append({
                        "path": link.relative_to(root).as_posix(),
                        "target": new_target,
                        "reason": "repaired broken module link",
                    })
                elif not link.exists():
                    new_target = os.path.relpath(target, moddir)
                    link.symlink_to(new_target)
                    created.append({
                        "path": link.relative_to(root).as_posix(),
                        "target": new_target,
                        "reason": "created module link",
                    })
    return created


def _rebase_legacy_path(path, data_dir=None):
    """Map an absolute path recorded under the old data root onto data_dir.

    Only known runtime directories (and a legacy data/ prefix) are rebased so
    unrelated absolute paths are left untouched.
    """
    path = Path(path)
    if not path.is_absolute():
        return path
    target = Path(data_dir) if data_dir is not None else DEFAULT_DATA
    target = target.expanduser()
    if not target.is_absolute():
        target = Path.cwd() / target
    target = Path(os.path.normpath(str(target)))
    normalized = Path(os.path.normpath(str(path)))
    try:
        normalized.relative_to(target)
        return path
    except ValueError:
        pass
    try:
        rel = normalized.relative_to(LEGACY_DATA_ROOT)
    except ValueError:
        return path
    parts = rel.parts
    if not parts:
        return path
    if parts[0] in LEGACY_DATA_DIRS:
        return target / rel
    if parts[0] == "data" and len(parts) > 1:
        return target.joinpath(*parts[1:])
    return path


def _rebase_legacy_metadata(value, data_dir=None):
    """Recursively rebase legacy absolute paths in manifest/metadata JSON."""
    if isinstance(value, str):
        if value.startswith("/"):
            return str(_rebase_legacy_path(value, data_dir))
        return value
    if isinstance(value, list):
        return [_rebase_legacy_metadata(v, data_dir) for v in value]
    if isinstance(value, dict):
        return {k: _rebase_legacy_metadata(v, data_dir)
                for k, v in value.items()}
    return value


def manifest_path(km, key, fallback=()):
    base = Path(km["_kernel_dir"]) if km.get("_kernel_dir") else None
    keys = (key,) + tuple(fallback)
    artifacts = km.get("artifacts")
    if isinstance(artifacts, dict):
        for name in keys:
            value = artifacts.get(name)
            if value:
                path = Path(value)
                if not path.is_absolute() and base is not None:
                    path = base / path
                return path
    for name in keys:
        value = km.get(name)
        if value:
            path = Path(value)
            if not path.is_absolute() and base is not None:
                path = base / path
            return path
    return None


def kernel_manifest_complete(km):
    for key in ("vmlinuz", "root", "linux_src", "linux_obj"):
        path = manifest_path(km, key)
        if path is None or not path.exists():
            return False
    artifacts = km.get("artifacts")
    base = Path(km["_kernel_dir"]) if km.get("_kernel_dir") else None
    if isinstance(artifacts, dict):
        for key in ("vmlinuz", "vmlinuz_link", "root", "linux_src",
                    "linux_obj", "config", "module_symvers"):
            value = artifacts.get(key)
            if not isinstance(value, str) or not value:
                continue
            path = Path(value)
            if not path.is_absolute() and base is not None:
                path = base / path
            if key == "vmlinuz_link" and path.is_symlink():
                if not path.exists():
                    return False
                continue
            if not path.exists():
                return False
    return True


def package_record_matches(rec, pkg):
    """Match an extracted package record against index metadata."""
    if not isinstance(rec, dict) or not isinstance(pkg, dict):
        return False
    if pkg.get("Version"):
        if rec.get("version") != pkg.get("Version"):
            return False
    ctype, expected = apt_package_checksum(pkg)
    if ctype is None:
        return True
    ctype = ctype.lower()
    expected = str(expected or "").lower()
    rec_type = str(rec.get("checksum_type") or "").lower()
    rec_val = str(rec.get("checksum") or "").lower()
    if rec_type and rec_val:
        return rec_type == ctype and rec_val == expected
    if ctype == "sha256":
        got = str(rec.get("sha256") or "").lower()
        return bool(got) and got == expected
    if ctype == "sha512":
        got = str(rec.get("sha512") or "").lower()
        return bool(got) and got == expected
    return False


def module_records_match(old_records, wanted_records):
    existing = {}
    for rec in old_records or []:
        if isinstance(rec, dict) and rec.get("name"):
            existing[rec["name"]] = rec
    for rec in wanted_records or []:
        name = rec.get("name")
        old = existing.get(name)
        if old is None:
            return False
        if rec.get("version") and old.get("version") != rec.get("version"):
            return False
        if rec.get("checksum_type") and rec.get("checksum"):
            if str(old.get("checksum_type") or "").lower() != \
                    str(rec.get("checksum_type")).lower() or \
                    str(old.get("checksum") or "").lower() != \
                    str(rec.get("checksum")).lower():
                return False
    return True


def find_matching_extraction(data_dir, identity, match_fn, preferred_ids=()):
    """Find any extracted kernel for identity matching manifest checks."""
    matches = []
    for kernel_dir in iter_kernel_dirs(data_dir):
        try:
            km = _load_manifest_file(kernel_dir)
        except HarnessError:
            continue
        if normalize_identity(km["identity"]) != identity:
            continue
        try:
            if not match_fn(km):
                continue
        except HarnessError:
            continue
        matches.append((kernel_dir, km))
    if not matches:
        return None
    order = {str(name): index
             for index, name in enumerate(preferred_ids or ()) if name}
    matches.sort(key=lambda item: (
        order.get(item[0].name, len(order)), item[0].name))
    return matches[0][0]


def list_identity_extractions(data_dir, identity):
    found = []
    for kernel_dir in iter_kernel_dirs(data_dir):
        if kernel_dir.is_symlink():
            continue
        try:
            km = _load_manifest_file(kernel_dir)
        except HarnessError:
            continue
        if normalize_identity(km["identity"]) == identity:
            found.append((kernel_dir, km))
    return found


def remove_kernel_extraction(data_dir, kernel_dir):
    """Move an extraction to cache/tmp, then delete it."""
    data_dir = Path(data_dir)
    kernel_dir = Path(kernel_dir)
    tmp_root = data_dir / "cache" / "tmp"
    tmp_root.mkdir(parents=True, exist_ok=True)
    trash = tmp_root / f"removed-{kernel_dir.name}-{time.time_ns()}"
    _move_dir(kernel_dir, trash)
    try:
        if trash.is_dir() and not trash.is_symlink():
            shutil.rmtree(trash)
        else:
            trash.unlink(missing_ok=True)
    except OSError as e:
        print(f"warning: could not delete old extraction {trash}: {e}; "
              f"it will be cleaned by prune", file=sys.stderr)
    return trash


def pin_marker_path(kernel_dir):
    return Path(kernel_dir) / PIN_MARKER


def is_pinned_kernel(kernel_dir):
    marker = pin_marker_path(kernel_dir)
    return marker.is_file() or marker.is_symlink()


def read_pin_marker(kernel_dir):
    marker = pin_marker_path(kernel_dir)
    if not (marker.is_file() or marker.is_symlink()):
        return None
    if marker.is_symlink():
        return {"schema": 1, "pinned": True,
                "error": "pin marker is a symlink"}
    try:
        obj = json.loads(marker.read_text())
    except (OSError, ValueError) as e:
        return {"schema": 1, "pinned": True, "error": str(e)}
    if not isinstance(obj, dict):
        return {"schema": 1, "pinned": True,
                "error": "pin marker is not a JSON object"}
    return obj


def pin_kernel_dir(kernel_dir, reason=None, update=False):
    """Write or update the sidecar .pinned marker without touching manifest."""
    kernel_dir = Path(kernel_dir)
    marker = pin_marker_path(kernel_dir)
    existing = None
    if is_pinned_kernel(kernel_dir):
        existing = read_pin_marker(kernel_dir) or {}
        if not update and reason is None:
            return existing, False
    now = int(time.time())
    pinned_at = now
    pinned_at_iso = iso_time(now)
    if isinstance(existing, dict) and existing.get("pinned_at") is not None:
        try:
            pinned_at = int(existing["pinned_at"])
            pinned_at_iso = existing.get("pinned_at_iso") or iso_time(
                pinned_at)
        except (TypeError, ValueError):
            pass
    payload = {
        "schema": 1,
        "pinned": True,
        "pinned_at": pinned_at,
        "pinned_at_iso": pinned_at_iso,
    }
    if reason is not None:
        payload["reason"] = str(reason)
    elif isinstance(existing, dict) and existing.get("reason") is not None:
        payload["reason"] = existing["reason"]
    if isinstance(existing, dict) and existing.get("error"):
        payload["previous_error"] = existing["error"]
    atomic_write_json(marker, payload)
    return payload, True


def unpin_kernel_dir(kernel_dir):
    marker = pin_marker_path(kernel_dir)
    if marker.is_file() or marker.is_symlink():
        marker.unlink(missing_ok=True)
        return True
    return False


def cleanup_previous_identity_extractions(data_dir, identity, keep_id,
                                          verbose=True, include_pinned=False):
    """Remove superseded extractions for the same identity after install."""
    removed = []
    for kernel_dir, _km in list_identity_extractions(data_dir, identity):
        if kernel_dir.name == keep_id:
            continue
        if is_pinned_kernel(kernel_dir) and not include_pinned:
            if verbose:
                print(f"keeping pinned previous extraction: {kernel_dir}",
                      file=sys.stderr)
            continue
        try:
            remove_kernel_extraction(data_dir, kernel_dir)
        except OSError as e:
            print(f"warning: could not remove previous extraction "
                  f"{kernel_dir}: {e}", file=sys.stderr)
            continue
        removed.append(kernel_dir)
        if verbose:
            print(f"removed previous extraction: {kernel_dir}",
                  file=sys.stderr)
    return removed


def debian_split_suite(suite):
    suite = str(suite or "")
    if suite.endswith("-backports"):
        return suite[:-len("-backports")], "backports"
    return suite, "default"


def normalize_manifest(manifest, kernel_dir=None, data_dir=None):
    kernel_dir = Path(kernel_dir) if kernel_dir is not None else None
    if data_dir is None and kernel_dir is not None and \
            kernel_dir.parent.name == "kernels":
        data_dir = kernel_dir.parent.parent
    if data_dir is None:
        data_dir = DEFAULT_DATA
    m = _rebase_legacy_metadata(dict(manifest), data_dir)
    physical_id = kernel_dir.name if kernel_dir else m.get("id")
    if kernel_dir is not None:
        m["_kernel_dir"] = str(kernel_dir)
    if m.get("schema") is None:
        m["schema"] = 1
    raw_identity = m.get("identity")
    identity_flavor = None
    if isinstance(raw_identity, (list, tuple)) and len(raw_identity) == 5:
        identity_flavor = normalize_flavor(raw_identity[3])
    flavor = identity_flavor or DEFAULT_FLAVOR
    m["flavor"] = flavor
    suite = m.get("suite")
    distro = m.get("distro")
    if not distro:
        if suite == "custom" or (not suite and not m.get("vmlinuz")):
            distro = "custom"
        elif suite:
            distro = "debian"
        else:
            distro = "custom"
    distro = str(distro)
    m["distro"] = distro
    arch_raw = m.get("arch") or m.get("distro_arch") or "amd64"
    try:
        arch = canonical_arch(arch_raw)
    except HarnessError:
        if distro == "custom":
            arch = "amd64"
        else:
            raise
    m["arch"] = arch
    m["distro_arch"] = m.get("distro_arch") or arch
    legacy_ids = [str(name) for name in (m.get("legacy_ids") or [])
                  if name]
    old_canonical = m.get("canonical_id")
    canonical_id = None

    def add_legacy(name):
        if name and str(name) not in legacy_ids:
            legacy_ids.append(str(name))

    if distro == "debian":
        if m.get("release") is not None and m.get("stream") is not None:
            release = str(m["release"])
            stream = str(m["stream"])
        elif suite:
            release, stream = debian_split_suite(suite)
        else:
            release = str(m.get("release") or "unknown")
            stream = str(m.get("stream") or "default")
        suffix = m.get("suffix")
        if not suffix and suite and m.get("id"):
            prefix = f"{suite}-"
            if str(m["id"]).startswith(prefix):
                suffix = str(m["id"])[len(prefix):]
        if suffix is not None:
            m["suffix"] = suffix
        if flavor == DEFAULT_FLAVOR and not legacy_ids and \
                arch == "amd64" and suite and suffix:
            add_legacy(f"{suite}-{suffix}")
        if suffix:
            canonical_id = canonical_kernel_id(
                "debian", release, stream, flavor, arch, suffix)
        elif old_canonical:
            canonical_id = old_canonical
        if old_canonical and canonical_id and \
                old_canonical != canonical_id:
            add_legacy(old_canonical)
        m["release"] = release
        m["stream"] = stream
    elif distro == "custom":
        release = str(m.get("release") or m.get("suffix") or
                      physical_id or "custom")
        stream = str(m.get("stream") or "default")
        if physical_id:
            add_legacy(physical_id)
        if old_canonical:
            add_legacy(old_canonical)
        m["release"] = release
        m["stream"] = stream
        canonical_id = None
    else:
        release = str(m.get("release") or m.get("suite") or "unknown")
        stream = str(m.get("stream") or "default")
        suffix = m.get("suffix")
        if suffix:
            canonical_id = canonical_kernel_id(
                distro, release, stream, flavor, arch, suffix)
        elif old_canonical:
            canonical_id = old_canonical
        if old_canonical and canonical_id and \
                old_canonical != canonical_id:
            add_legacy(old_canonical)
        m["release"] = release
        m["stream"] = stream
    if physical_id and canonical_id and physical_id != canonical_id:
        add_legacy(physical_id)
    suffix = m.get("suffix")
    if canonical_id and flavor == DEFAULT_FLAVOR and suffix:
        old_alias = legacy_canonical_kernel_id(
            distro, release, stream, arch, suffix)
        if old_alias != canonical_id:
            add_legacy(old_alias)
    if physical_id:
        m["id"] = physical_id
    m["legacy_ids"] = sorted(dict.fromkeys(legacy_ids))
    m["canonical_id"] = canonical_id
    identity = Identity(distro, release, stream, flavor, arch)
    m["identity"] = list(identity)
    for key in ("vmlinuz", "root", "linux_src", "linux_obj"):
        path = manifest_path(m, key)
        if path is not None:
            m[key] = str(path)
    return m

def _load_manifest_file(kernel_dir):
    kernel_dir = Path(kernel_dir)
    try:
        raw = json.loads((kernel_dir / "manifest.json").read_text())
    except (OSError, ValueError) as e:
        fail(f"cannot read manifest for {kernel_dir.name}: {e}")
    return normalize_manifest(raw, kernel_dir)


def iter_kernel_dirs(data_dir):
    kroot = Path(data_dir) / "kernels"
    if not kroot.is_dir():
        return
    for d in sorted(kroot.iterdir()):
        if d.is_dir() and (d / "manifest.json").is_file():
            yield d


def collect_kernel_aliases(data_dir):
    aliases = {}
    manifests = {}
    for d in iter_kernel_dirs(data_dir):
        km = _load_manifest_file(d)
        manifests[d.name] = km
        names = {d.name, km.get("id")}
        if km.get("canonical_id"):
            names.add(km["canonical_id"])
        names.update(km.get("legacy_ids") or [])
        for name in names:
            if name:
                aliases.setdefault(name, set()).add(d.name)
    return aliases, manifests


def _make_kernel_ref(data_dir, kernel_dir, km, arg):
    return KernelRef(
        id=kernel_dir.name,
        dir=Path(kernel_dir),
        manifest=km,
        identity=normalize_identity(km["identity"]),
        canonical_id=km.get("canonical_id"),
        legacy_ids=list(km.get("legacy_ids") or []),
        arg=arg,
    )


def resolve_kernel(data_dir, kernel_arg):
    data_dir = Path(data_dir)
    exact = data_dir / "kernels" / kernel_arg / "manifest.json"
    if exact.is_file():
        kernel_dir = exact.parent
        km = _load_manifest_file(kernel_dir)
        return _make_kernel_ref(data_dir, kernel_dir, km, kernel_arg)
    aliases, manifests = collect_kernel_aliases(data_dir)
    matches = sorted(aliases.get(kernel_arg, set()))
    if not matches:
        fail(f"kernel '{kernel_arg}' not fetched; run fetch first")
    if len(matches) > 1:
        fail(f"kernel id '{kernel_arg}' is ambiguous; matches: "
             f"{', '.join(matches)}")
    name = matches[0]
    kernel_dir = data_dir / "kernels" / name
    km = manifests.get(name) or _load_manifest_file(kernel_dir)
    return _make_kernel_ref(data_dir, kernel_dir, km, kernel_arg)


def load_kernel_manifest(data_dir, kernel_arg):
    return resolve_kernel(data_dir, kernel_arg).manifest


def kernel_alias_ids(ref):
    out = []
    for name in (ref.arg, ref.id, ref.canonical_id,
                 *(ref.legacy_ids or [])):
        if name and name not in out:
            out.append(name)
    return out


def resolve_build_dir(data_dir, ref, label, recipe=None):
    base = Path(data_dir) / "build"
    legacy = recipe is None or bool(recipe.get("legacy_build_path"))
    recipe_name = None if legacy else recipe["name"]
    for cid in kernel_alias_ids(ref):
        path = base / cid
        if recipe_name:
            path = path / recipe_name
        path = path / label
        if path.exists():
            return path
    base_path = base / ref.id
    if recipe_name:
        base_path = base_path / recipe_name
    return base_path / label


def resolve_userland_dir(data_dir, recipe, label):
    base = Path(data_dir) / "userland"
    if recipe is not None and not recipe.get("legacy_userland_path"):
        return base / recipe["name"] / label
    return base / label


def resolve_state_file(data_dir, ref, arg=None):
    for name in [arg] + kernel_alias_ids(ref):
        if not name:
            continue
        path = state_path(data_dir, name)
        if path.exists():
            return path, name
    return state_path(data_dir, ref.id), ref.id


def load_state_any(data_dir, kernel_arg):
    try:
        ref = resolve_kernel(data_dir, kernel_arg)
    except HarnessError:
        ref = None
    if ref is not None:
        path, _name = resolve_state_file(data_dir, ref, arg=kernel_arg)
        if path.exists():
            return json.loads(path.read_text())
    return load_state(data_dir, kernel_arg)


def read_kconfig(km):
    path = None
    if isinstance(km.get("artifacts"), dict) and km["artifacts"].get("config"):
        path = manifest_path(km, "config")
    if path is None or not Path(path).exists():
        path = Path(km["linux_obj"]) / ".config"
    vals = {}
    if not path.exists():
        return vals
    for line in path.read_text().splitlines():
        if line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        vals[k] = v
    return vals


# Adapter contract and registry.

class DistroAdapter:
    name = None
    arches = CANONICAL_ARCHES
    streams = ()
    flavors = ()
    flavor_aliases = {}
    flavor_notes = {}
    default_flavor = DEFAULT_FLAVOR

    def repo_arch(self, arch):
        return canonical_arch(arch)

    def validate_arch(self, arch, release=None):
        arch = canonical_arch(arch)
        if arch not in self.arches:
            fail(f"architecture '{arch}' is not supported for "
                 f"{self.name}; supported: {', '.join(self.arches)}")
        return arch

    def split_suite(self, suite):
        raise NotImplementedError

    def load_index(self, data_dir, release, stream, arch, refresh=False):
        raise NotImplementedError

    def canonical_flavor(self, value, allow_default=False):
        if value is None:
            if allow_default:
                return self.default_flavor
            fail(f"flavor is required for {self.name}")
        raw = str(value).strip().lower()
        if not raw:
            if allow_default:
                return self.default_flavor
            fail(f"flavor is required for {self.name}")
        if raw in self.flavor_aliases:
            raw = self.flavor_aliases[raw]
        known = set(self.flavors) | set(self.flavor_aliases.values())
        if raw not in known:
            extra = ""
            notes = self.flavor_notes
            if notes:
                extra = "; " + "; ".join(
                    f"{k}: {v}" for k, v in sorted(notes.items()))
            fail(f"unsupported flavor '{value}' for {self.name}; "
                 f"supported: {', '.join(self.flavors)}{extra}")
        return raw

    def canonical_flavors(self, values, allow_default=False):
        if values is None:
            return None
        if isinstance(values, str):
            values = [values]
        out = []
        for value in values:
            if value is None or not str(value).strip():
                continue
            flavor = self.canonical_flavor(value, allow_default=allow_default)
            if flavor not in out:
                out.append(flavor)
        return out or None

    def flavor_unavailable_message(self, flavor, release, stream, arch,
                                  packages=None, reason=None):
        label = f"{self.name} {release} {stream} {arch}"
        note = self.flavor_notes.get(flavor)
        if reason:
            return (f"flavor '{flavor}' is not available for {label}: "
                    f"{reason}")
        if note:
            return f"flavor '{flavor}' is not available for {label}: {note}"
        return f"flavor '{flavor}' is not published for {label}"

    def candidates_for_suite(self, suite, packages, arch="amd64", meta=None,
                             flavors=None):
        raise NotImplementedError

    def compare_candidate_versions(self, va, vb):
        raise NotImplementedError

    def list_suites(self, args, suite_args, release_args, stream_args):
        raise NotImplementedError

    def fetch_suites(self, args, suite_args, release_args, stream_args):
        raise NotImplementedError

    def resolve_packages(self, cand, packages):
        raise NotImplementedError

    def module_package_lookup(self, data_dir, km):
        return None

    def fetch(self, args, data_dir, cand, packages, meta=None):
        raise NotImplementedError

    def resolve_pinned_candidate(self, suite, packages, arch, meta, query_id):
        return None


ADAPTERS = {}


def register_adapter(adapter):
    ADAPTERS[adapter.name] = adapter
    return adapter


def get_adapter(name):
    adapter = ADAPTERS.get(str(name).lower())
    if adapter is None:
        fail(f"unknown distro '{name}'; known: "
             f"{', '.join(sorted(ADAPTERS))}")
    return adapter


def version_key(v):
    out = []
    for tok in re.findall(r"\d+|[A-Za-z]+", v):
        if tok.isdigit():
            out.append((0, int(tok)))
        else:
            out.append((1, tok.lower()))
    return out


def parse_depends(s):
    for item in s.split(","):
        alt = item.split("|")[0].strip()
        m = re.match(r"^([A-Za-z0-9.+_-]+)(?:\s*\((.*?)\))?", alt)
        if m:
            yield m.group(1), (m.group(2) or "").strip()


def parse_cpulist(s):
    cpus = set()
    for part in s.split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            a, b = part.split("-", 1)
            cpus.update(range(int(a), int(b) + 1))
        else:
            cpus.add(int(part))
    return cpus


def format_cpulist(cpus):
    cpus = sorted(cpus)
    if not cpus:
        return ""
    parts = []
    start = prev = cpus[0]
    for c in cpus[1:]:
        if c == prev + 1:
            prev = c
            continue
        parts.append(str(start) if start == prev else f"{start}-{prev}")
        start = prev = c
    parts.append(str(start) if start == prev else f"{start}-{prev}")
    return ",".join(parts)


def http_request_headers(url, auth=None):
    headers = {"User-Agent": UA}
    if auth and str(url).lower().startswith(("http://", "https://")):
        user, password = auth
        token = base64.b64encode(
            f"{user}:{password}".encode("utf-8")).decode("ascii")
        headers["Authorization"] = f"Basic {token}"
    return headers


def http_open(url, timeout=180, auth=None):
    req = urllib.request.Request(
        url, headers=http_request_headers(url, auth=auth))
    return urllib.request.urlopen(req, timeout=timeout)


def download(url, dst, expected_sha=None, expected_sha512=None, auth=None):
    dst = Path(dst)
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(f"{dst.name}.part.{os.getpid()}")
    h256 = hashlib.sha256()
    h512 = hashlib.sha512() if expected_sha512 else None
    try:
        with http_open(url, auth=auth) as r, open(tmp, "wb") as f:
            while True:
                chunk = r.read(1 << 20)
                if not chunk:
                    break
                h256.update(chunk)
                if h512 is not None:
                    h512.update(chunk)
                f.write(chunk)
        sha256 = h256.hexdigest()
        if expected_sha and sha256 != expected_sha.lower():
            fail(f"SHA256 mismatch for {url}: expected "
                 f"{expected_sha.lower()} got {sha256}")
        if expected_sha512 and h512.hexdigest() != expected_sha512.lower():
            fail(f"SHA512 mismatch for {url}: expected "
                 f"{expected_sha512.lower()} got {h512.hexdigest()}")
        tmp.replace(dst)
        return sha256
    except HarnessError:
        tmp.unlink(missing_ok=True)
        raise
    except urllib.error.HTTPError as e:
        tmp.unlink(missing_ok=True)
        fail(f"cannot download {url}: HTTP {e.code}")
    except urllib.error.URLError as e:
        tmp.unlink(missing_ok=True)
        fail(f"cannot download {url}: {e.reason}")
    except Exception as e:
        tmp.unlink(missing_ok=True)
        fail(f"cannot download {url}: {e}")


def parse_packages_text(text, prefixes=PKG_PREFIXES, extra=EXTRA_PKGS,
                        include_pattern=None, all_packages=None):
    wanted = (
        "Package", "Version", "Architecture", "Depends", "Pre-Depends",
        "Provides", "Filename", "Size", "SHA256", "SHA512",
        "Description",
    )
    packages = {}
    fields = {}

    def flush():
        name = fields.get("Package")
        if name and (name.startswith(prefixes) or name in extra or
                     (include_pattern is not None and
                      include_pattern.match(name))):
            entry = {k: fields[k] for k in wanted if k in fields}
            if all_packages is not None:
                bucket = all_packages.setdefault(name, [])
                version = str(entry.get("Version", ""))
                if not any(str(old.get("Version", "")) == version
                           for old in bucket):
                    bucket.append(entry)
            old = packages.get(name)
            if old is not None:
                try:
                    cmp = dpkg_version_compare(
                        entry.get("Version", ""), old.get("Version", ""))
                except ValueError:
                    cmp = 0
                if cmp <= 0:
                    return
            packages[name] = entry

    for line in text.splitlines():
        if not line:
            flush()
            fields = {}
        elif line[0] in " \t":
            continue
        elif ":" in line:
            k, v = line.split(":", 1)
            fields[k.strip()] = v.strip()
    flush()
    if all_packages is not None:
        for recs in all_packages.values():
            try:
                recs.sort(key=functools.cmp_to_key(
                    lambda a, b: -dpkg_version_compare(
                        a.get("Version", ""), b.get("Version", ""))))
            except (ValueError, HarnessError):
                recs.sort(key=lambda r: str(r.get("Version", "")),
                          reverse=True)
    return packages


def apt_package_version_candidates(packages, package_versions, name):
    if isinstance(package_versions, dict):
        recs = package_versions.get(name)
        if isinstance(recs, list):
            out = [r for r in recs if isinstance(r, dict)]
            if out:
                return out
    pkg = (packages or {}).get(name)
    return [pkg] if isinstance(pkg, dict) else []


def module_package_version_error(kernel_id, release, pkg_name, expected,
                                 available):
    versions = sorted({str(v) for v in available if v})
    listed = ", ".join(versions) if versions else "none"
    rel = release or "unknown"
    return (f"no matching module package for kernel '{kernel_id}' "
            f"(release '{rel}'): expected '{pkg_name}' version "
            f"'{expected}', available: {listed}")


def debian_is_excluded_suffix(suffix, arch):
    if not suffix:
        return True
    if suffix in ("cloud", "rt", "unsigned", "dbg", "16k"):
        return True
    if suffix.endswith(("-dbg", "-rt", "-unsigned", "-cloud", "-16k")):
        return True
    if "-16k" in suffix:
        return True
    if suffix.endswith((f"-{arch}", "-amd64", "-arm64")):
        return True
    return False


def make_package_record(name, pkg, role, repo_base=None, downloaded=False,
                        cache_filename=None, checksum_info=None):
    pkg = pkg or {}
    filename = pkg.get("Filename") or pkg.get("filename")
    url = (join_url(repo_base, filename)
           if repo_base and filename else pkg.get("url"))
    ctype, cval = apt_package_checksum(pkg)
    sha256 = pkg.get("SHA256") or pkg.get("sha256")
    if checksum_info:
        if checksum_info.get("sha256"):
            sha256 = checksum_info["sha256"]
        if checksum_info.get("checksum_type"):
            ctype = checksum_info["checksum_type"]
        if checksum_info.get("checksum"):
            cval = checksum_info["checksum"]
    rec = {
        "name": name,
        "version": pkg.get("Version") or pkg.get("version"),
        "architecture": pkg.get("Architecture") or pkg.get("architecture"),
        "role": role,
        "filename": filename,
        "url": url,
        "size": int_size(pkg.get("Size") or pkg.get("size")),
        "sha256": sha256,
        "checksum_type": ctype,
        "checksum": cval,
        "downloaded": bool(downloaded),
    }
    if cache_filename:
        rec["cache_filename"] = cache_filename
    return rec


def resolve_pkg_for(name, constraint, packages, default_version=None):
    pkg = packages.get(name)
    if pkg is None:
        return None
    cons = (constraint or "").strip()
    if cons.startswith("="):
        want = cons[1:].strip()
        if pkg.get("Version") != want:
            return None
    if default_version and cons.startswith("="):
        if pkg.get("Version") != default_version:
            return None
    return pkg


def _choose_kernel_file(paths, hint):
    if not paths:
        return None
    if hint:
        for path in paths:
            if hint in path.name or path.parent.name == hint:
                return path
    return paths[0]


def discover_debian_artifacts(root, staging, arch, suffix,
                              kernel_release_hint=None,
                              headers_arch_names=None,
                              headers_common_names=None,
                              label=None):
    root = Path(root)
    staging = Path(staging)
    arch = canonical_arch(arch)
    notes = []
    desc = label or f"{suffix}-{arch}"

    def rel_of(path):
        if path is None:
            return None
        try:
            return Path(path).relative_to(staging).as_posix()
        except ValueError:
            return str(path)

    vmlinuz_paths = []
    boot = root / "boot"
    if boot.is_dir():
        for pattern in ("vmlinuz-*", "vmlinux-*", "Image-*"):
            vmlinuz_paths.extend(sorted(
                p for p in boot.glob(pattern)
                if p.is_file() or p.is_symlink()))
    for base in (root / "usr/lib/modules", root / "lib/modules"):
        if not base.is_dir():
            continue
        for moddir in sorted(base.iterdir()):
            if not moddir.is_dir():
                continue
            for name in ("vmlinuz", "vmlinux", "Image"):
                path = moddir / name
                if path.is_file() or path.is_symlink():
                    vmlinuz_paths.append(path)
    if not vmlinuz_paths:
        fail(f"no kernel image (vmlinuz/vmlinux) found in extracted "
             f"packages for {desc}")
    hint = kernel_release_hint or f"{suffix}-{arch}"
    vmlinuz = _choose_kernel_file(vmlinuz_paths, hint)
    kernel_release = None
    for prefix in ("vmlinuz-", "vmlinux-", "Image-"):
        if vmlinuz.name.startswith(prefix):
            kernel_release = vmlinuz.name[len(prefix):]
            break
    if kernel_release is None and vmlinuz.name in (
            "vmlinuz", "vmlinux", "Image"):
        kernel_release = vmlinuz.parent.name
    if not kernel_release:
        kernel_release = hint

    staging_link = staging / "vmlinuz"
    if staging_link.exists() or staging_link.is_symlink():
        staging_link.unlink()
    staging_link.symlink_to(os.path.relpath(vmlinuz, staging))

    usr_src = root / "usr/src"
    common_dirs = []
    arch_dirs = []
    other_header_dirs = []

    def pick_dir(dirs, wanted):
        for d in dirs:
            if d.name == wanted:
                return d
        return dirs[0] if dirs else None

    if headers_arch_names or headers_common_names:
        arch_names = list(headers_arch_names or [])
        common_names = list(headers_common_names or [])

        def named_dir(names):
            for name in names:
                path = usr_src / name
                if path.is_dir():
                    return path
            return None

        headers_arch = named_dir(arch_names)
        headers_common = named_dir(common_names)
        src_dirs = []
        if usr_src.is_dir():
            src_dirs = [d for d in sorted(usr_src.iterdir()) if d.is_dir()]
        if headers_arch is None:
            suspects = []
            for d in src_dirs:
                if d.name in common_names:
                    continue
                score = ((d / ".config").exists() +
                         (d / "Module.symvers").exists() +
                         (d / "Makefile").exists())
                if score and (d.name.endswith("-generic") or
                              d.name not in arch_names):
                    suspects.append((score, d))
            suspects.sort(key=lambda item: (-item[0], item[1].name))
            if suspects:
                headers_arch = suspects[0][1]
        if headers_common is None and headers_arch is not None:
            # Prefer the common tree referenced by arch-header symlinks.
            referenced = []
            for path in headers_arch.rglob("*"):
                if not path.is_symlink():
                    continue
                target = os.readlink(path)
                candidate = (root / target.lstrip("/") if
                             os.path.isabs(target) else path.parent / target)
                try:
                    candidate = candidate.resolve(strict=False)
                except OSError:
                    continue
                if not _is_within_root(candidate, root):
                    continue
                try:
                    rel = candidate.relative_to(root.resolve())
                except ValueError:
                    rel = candidate.relative_to(root)
                if rel.parts[:2] == ("usr", "src") and len(rel.parts) >= 3:
                    d = root / rel.parts[0] / rel.parts[1] / rel.parts[2]
                    if d.is_dir() and d != headers_arch and \
                            d.name.startswith(("linux-headers-",
                                               "linux-hwe-")):
                        if d not in referenced:
                            referenced.append(d)
            if referenced:
                headers_common = referenced[0]
            else:
                for d in src_dirs:
                    if d == headers_arch or d.name in arch_names:
                        continue
                    if d.name.startswith(("linux-headers-", "linux-hwe-")) \
                            and ((d / "Makefile").exists() or
                                 (d / "include").is_dir()):
                        headers_common = d
                        break
        if headers_arch is None or headers_common is None:
            found = sorted(d.name for d in src_dirs)
            fail(f"could not locate extracted linux-headers common/arch "
                 f"for {desc} (found: {', '.join(found) or 'none'}; "
                 f"expected arch={', '.join(arch_names) or '-'} "
                 f"common={', '.join(common_names) or '-'})")
    else:
        if usr_src.is_dir():
            for d in sorted(usr_src.iterdir()):
                if not d.is_dir() or not d.name.startswith("linux-headers-"):
                    continue
                if d.name.endswith("-common") or "-common-" in d.name:
                    common_dirs.append(d)
                elif d.name.endswith(f"-{arch}") or \
                        f"-{arch}-" in d.name:
                    arch_dirs.append(d)
                else:
                    other_header_dirs.append(d)

        headers_common = pick_dir(common_dirs,
                                  f"linux-headers-{suffix}-common")
        headers_arch = pick_dir(arch_dirs,
                                f"linux-headers-{suffix}-{arch}")
        if headers_arch is None:
            candidates = [
                d for d in other_header_dirs
                if (d / ".config").exists() or
                (d / "Module.symvers").exists() or
                (d / "Makefile").exists()
            ]
            headers_arch = pick_dir(candidates,
                                    f"linux-headers-{suffix}-{arch}")
        if headers_common is None or headers_arch is None:
            found = sorted(d.name for d in usr_src.iterdir()) \
                if usr_src.is_dir() else []
            fail(f"could not locate extracted linux-headers common/arch for "
                 f"{desc} (found: {', '.join(found) or 'none'})")

    kbuild = None
    for base in (root / "usr/lib", root / "usr/src"):
        if not base.is_dir():
            continue
        dirs = sorted(d for d in base.glob("linux-kbuild-*")
                      if d.is_dir() or d.is_symlink())
        kbuild = pick_dir(dirs, f"linux-kbuild-{suffix}")
        if kbuild is not None:
            break
    compiler = None
    if usr_src.is_dir():
        dirs = sorted(d for d in usr_src.glob("linux-compiler-*")
                      if d.is_dir() or d.is_symlink())
        compiler = dirs[0] if dirs else None

    module_tree = None
    for base in (root / "usr/lib/modules", root / "lib/modules"):
        if not base.is_dir():
            continue
        exact = base / kernel_release
        if exact.is_dir():
            module_tree = exact
            break
    if module_tree is None:
        for base in (root / "usr/lib/modules", root / "lib/modules"):
            if not base.is_dir():
                continue
            for d in sorted(base.iterdir()):
                if d.is_dir() and dir_has_modules(d):
                    module_tree = d
                    break
            if module_tree is not None:
                break

    def first_existing(paths):
        for path in paths:
            if path is not None and (path.exists() or path.is_symlink()):
                return path
        return None

    module_symvers = first_existing([
        headers_arch / "Module.symvers",
        headers_common / "Module.symvers",
    ])
    if module_symvers is None:
        for base in (usr_src, headers_arch, headers_common):
            if base is not None and base.is_dir():
                found = sorted(base.rglob("Module.symvers"))
                if found:
                    module_symvers = found[0]
                    break

    config = first_existing([
        headers_arch / ".config",
        headers_common / ".config",
    ])
    config_source = config
    obj_config = headers_arch / ".config"
    if config is None:
        boot_cfgs = []
        for base in (root / "boot", module_tree):
            if base is not None and base.is_dir():
                boot_cfgs.extend(sorted(
                    p for p in base.glob("config*")
                    if p.is_file() or p.is_symlink()))
        if boot_cfgs:
            hinted = [p for p in boot_cfgs if kernel_release in p.name]
            cfg_src = hinted[0] if hinted else boot_cfgs[0]
            config_source = cfg_src
            data = cfg_src.read_bytes()
            if cfg_src.name.endswith(".gz"):
                try:
                    data = gzip.decompress(data)
                except OSError as e:
                    fail(f"cannot decompress config {cfg_src}: {e}")
            obj_config.write_bytes(data)
            config = obj_config
            notes.append(f"generated .config from {cfg_src.relative_to(root)}")
    elif config != obj_config and not obj_config.exists():
        shutil.copy2(config, obj_config)
        notes.append(f"copied .config to {obj_config.relative_to(root)}")
        config = obj_config

    system_map = None
    for base in (root / "boot", module_tree, headers_arch, headers_common):
        if base is None or not base.is_dir():
            continue
        cands = sorted(p for p in base.glob("System.map*")
                       if p.is_file() or p.is_symlink())
        if cands:
            hinted = [p for p in cands if kernel_release in p.name]
            system_map = hinted[0] if hinted else cands[0]
            break
    system_map_placeholder = False
    if system_map is not None:
        try:
            if system_map.stat().st_size < 1024:
                data = system_map.read_bytes()
                system_map_placeholder = (
                    b"System.map" in data or b"-dbg" in data or
                    b"linux-image" in data)
        except OSError:
            pass

    vmlinux = first_existing([
        headers_arch / "vmlinux",
        headers_arch / "vmlinux.no-btf",
    ])
    if vmlinux is None:
        for base in (headers_arch, headers_common):
            for name in ("vmlinux", "vmlinux.no-btf"):
                path = base / name
                if path.exists() or path.is_symlink():
                    vmlinux = path
                    break
            if vmlinux is not None:
                break
    btf_present = False
    if vmlinux is not None:
        try:
            btf_present = b".BTF" in vmlinux.read_bytes()
        except OSError:
            pass

    links_created = ensure_module_links(root, headers_common, headers_arch)
    if config is None:
        fail(f"missing .config for {desc} in extracted packages")
    if module_symvers is None:
        fail(f"missing Module.symvers for {desc} in extracted packages")
    return {
        "kernel_release": kernel_release,
        "vmlinuz_path": vmlinuz,
        "vmlinuz_rel": rel_of(vmlinuz),
        "root_path": root,
        "root_rel": "root",
        "linux_src_path": headers_common,
        "linux_obj_path": headers_arch,
        "headers_common_path": headers_common,
        "headers_arch_path": headers_arch,
        "linux_src_rel": rel_of(headers_common),
        "linux_obj_rel": rel_of(headers_arch),
        "kbuild_path": kbuild,
        "kbuild_rel": rel_of(kbuild),
        "compiler_path": compiler,
        "compiler_rel": rel_of(compiler),
        "module_tree_path": module_tree,
        "module_tree_rel": rel_of(module_tree),
        "config_path": config,
        "config_rel": rel_of(config),
        "config_source_path": config_source,
        "config_source_rel": rel_of(config_source),
        "module_symvers_path": module_symvers,
        "module_symvers_rel": rel_of(module_symvers),
        "system_map_path": system_map,
        "system_map_rel": rel_of(system_map),
        "system_map_placeholder": system_map_placeholder,
        "vmlinux_path": vmlinux,
        "vmlinux_rel": rel_of(vmlinux),
        "btf_present": btf_present,
        "links_created": links_created,
        "notes": notes,
    }


def compute_artifact_hashes(disc):
    hashes = {}
    for key in ("vmlinuz", "config", "module_symvers", "system_map"):
        path = disc.get(f"{key}_path")
        if path is not None and Path(path).is_file():
            hashes[key] = sha256_file(Path(path))
    for key in ("headers_common", "headers_arch"):
        path = disc.get(f"{key}_path")
        if path is not None and Path(path).is_dir():
            hashes[f"{key}_digest"] = tree_digest(Path(path))
    return hashes


def build_debian_manifest(cand, target_id, final_dir, staging, records,
                          fixed_info, sym_notes, disc, artifact_hashes,
                          module_info, meta, fetched=None, extracted_at=None):
    final_dir = Path(final_dir)
    fetched = int(fetched if fetched is not None else time.time())
    if extracted_at is None:
        extracted_at = fetched
    extracted_at = int(extracted_at)
    distro_name = str(cand.get("distro") or "debian")
    artifacts = {
        "vmlinuz": disc["vmlinuz_rel"],
        "vmlinuz_link": "vmlinuz",
        "root": "root",
        "linux_src": disc["linux_src_rel"],
        "linux_obj": disc["linux_obj_rel"],
        "headers_common": disc["linux_src_rel"],
        "headers_arch": disc["linux_obj_rel"],
        "btf": bool(disc.get("btf_present")),
        "system_map_placeholder": bool(disc.get("system_map_placeholder")),
    }
    for key, rel_key in (
            ("kbuild", "kbuild_rel"),
            ("compiler", "compiler_rel"),
            ("module_tree", "module_tree_rel"),
            ("config", "config_rel"),
            ("config_source", "config_source_rel"),
            ("module_symvers", "module_symvers_rel"),
            ("system_map", "system_map_rel"),
            ("vmlinux", "vmlinux_rel")):
        if disc.get(rel_key):
            artifacts[key] = disc[rel_key]
    source_meta = {}
    if isinstance(meta, dict) and isinstance(meta.get("source"), dict):
        source_meta = meta["source"]
    module_record = None
    if isinstance(module_info, dict):
        module_record = dict(module_info)
        module_record.setdefault("suite", cand.get("suite"))
        module_record.setdefault("distro", cand.get("distro") or "debian")
        module_record.setdefault("release", cand.get("release"))
        module_record.setdefault("stream", cand.get("stream"))
        module_record.setdefault("arch", cand.get("arch"))
        module_record.setdefault(
            "repository",
            source_meta.get("repository") or REPOS.get(cand.get("suite")))
    source = {
        "type": "apt",
        "repository": (source_meta.get("repository") or
                       REPOS.get(cand.get("suite"))),
        "suite": cand.get("suite"),
        "release": cand.get("release"),
        "stream": cand.get("stream"),
        "arch": cand.get("arch"),
        "index_url": source_meta.get("index_url"),
        "index_checksum_type": source_meta.get("index_checksum_type"),
        "index_checksum": source_meta.get("index_checksum"),
        "index_sha256": source_meta.get("index_sha256"),
        "metadata_fetched": (source_meta.get("metadata_fetched") or
                             (meta or {}).get("fetched")),
        "metadata_fetched_at": source_meta.get("metadata_fetched_at"),
        "legacy_cache": bool(source_meta.get("legacy_cache")),
        "signature": source_meta.get("signature") or "unverified",
        "packages": records,
        "module_package": module_record,
    }
    fixed_count = (fixed_info.get("count", 0)
                   if isinstance(fixed_info, dict)
                   else int(fixed_info or 0))
    rewritten = (fixed_info.get("files", [])
                 if isinstance(fixed_info, dict) else [])
    sym_fixed = (sym_notes.get("fixed", [])
                 if isinstance(sym_notes, dict) else [])
    sym_unresolved = (sym_notes.get("unresolved", [])
                      if isinstance(sym_notes, dict) else [])
    manifest = {
        "schema": MANIFEST_SCHEMA,
        "id": target_id,
        "canonical_id": cand.get("id"),
        "legacy_ids": list(cand.get("legacy_ids") or []),
        "distro": cand.get("distro") or "debian",
        "release": cand.get("release"),
        "stream": cand.get("stream"),
        "arch": cand.get("arch"),
        "distro_arch": cand.get("distro_arch") or cand.get("arch"),
        "repo_arch": cand.get("repo_arch") or cand.get("arch"),
        "identity": [
            cand.get("distro") or "debian", cand.get("release"),
            cand.get("stream"),
            cand.get("flavor") or "generic",
            cand.get("arch"),
        ],
        "suite": cand.get("suite"),
        "suffix": cand.get("suffix"),
        "version": cand.get("version"),
        "meta_version": cand.get("meta_version"),
        "kernel_release": disc.get("kernel_release"),
        "flavor": cand.get("flavor") or "generic",
        "vmlinuz": str(final_dir / "vmlinuz"),
        "root": str(final_dir / "root"),
        "linux_src": str(final_dir / artifacts["linux_src"]),
        "linux_obj": str(final_dir / artifacts["linux_obj"]),
        "packages": records,
        "fixed_files": fixed_count,
        "fetched": fetched,
        "source": source,
        "artifacts": artifacts,
        "artifact_hashes": artifact_hashes,
        "normalization": {
            "fixed_files": fixed_count,
            "rewritten_files": rewritten,
            "symlinks_normalized": sym_fixed,
            "symlinks_created": disc.get("links_created", []),
            "unresolved_symlinks": sym_unresolved,
            "notes": list(disc.get("notes") or []),
        },
        "timestamps": {
            "fetched_at": fetched,
            "extracted_at": extracted_at,
            "fetched_at_iso": iso_time(fetched),
            "extracted_at_iso": iso_time(extracted_at),
        },
        "fetched_at": fetched,
        "extracted_at": extracted_at,
    }
    if module_record is not None:
        manifest["module_package"] = module_record
    return manifest


DEBIAN_FLAVORS = (
    "generic", "cloud", "rt", "unsigned", "16k", "cloud-unsigned",
    "rt-unsigned", "16k-unsigned", "debug", "64k", "lpae", "pae",
    "pae-unsigned",
)
DEBIAN_FLAVOR_ALIASES = {"dbg": "debug"}
DEBIAN_FLAVOR_NOTES = {
    "debug": "Debian publishes debug-symbol packages (linux-image-*-dbg), "
             "not a bootable debug kernel",
}


class DebianAdapter(DistroAdapter):
    name = "debian"
    arches = CANONICAL_ARCHES
    streams = ("default", "backports")
    flavors = DEBIAN_FLAVORS
    flavor_aliases = DEBIAN_FLAVOR_ALIASES
    flavor_notes = DEBIAN_FLAVOR_NOTES

    def validate_arch(self, arch, release=None):
        arch = canonical_arch(arch)
        if release is None:
            return arch
        base, _stream = debian_split_suite(str(release))
        allowed = DEBIAN_RELEASE_ARCHES.get(base, CANONICAL_ARCHES)
        if arch not in allowed:
            fail(f"architecture '{arch}' is not supported for Debian "
                 f"release '{base}': no linux-image packages are "
                 f"published for {arch} (supported for {base}: "
                 f"{', '.join(allowed)})")
        return arch

    def repo_arch(self, arch):
        return DEBIAN_REPO_ARCHES[canonical_arch(arch)]

    def package_arch(self, arch):
        return DEBIAN_ARCH_PROFILES[canonical_arch(arch)][
            "package_arch"]

    def split_suite(self, suite):
        return debian_split_suite(suite)

    def compare_candidate_versions(self, va, vb):
        try:
            return dpkg_version_compare(va, vb)
        except ValueError as e:
            fail(str(e))

    def known_releases(self):
        bases = []
        for suite in REPOS:
            base, _stream = debian_split_suite(suite)
            if base not in bases:
                bases.append(base)
        return bases

    def validate_stream(self, stream):
        if stream not in self.streams:
            fail(f"stream '{stream}' is not published for debian; "
                 f"supported: {', '.join(self.streams)}")
        return stream

    def suite_for_release_stream(self, release, stream=None):
        if release in REPOS and release.endswith("-backports"):
            base, default_stream = debian_split_suite(release)
            chosen = stream or default_stream
            if chosen != default_stream:
                fail(f"release '{release}' is a backports suite; "
                     f"stream '{chosen}' is not published")
            return release
        chosen = stream or "default"
        self.validate_stream(chosen)
        suite = release if chosen == "default" else f"{release}-{chosen}"
        if suite not in REPOS:
            fail(f"release '{release}' stream '{chosen}' is not published "
                 f"for debian (known releases: "
                 f"{', '.join(self.known_releases())})")
        return suite

    def list_suites(self, args, suite_args, release_args, stream_args):
        suite_args = list(suite_args or [])
        release_args = list(release_args or [])
        stream_args = list(stream_args or [])
        for st in stream_args:
            self.validate_stream(st)
        if suite_args:
            suites = []
            for suite in suite_args:
                if suite not in REPOS:
                    fail(f"unknown Debian suite '{suite}' "
                         f"(known: {', '.join(REPOS)})")
                suites.append(suite)
            if stream_args:
                suites = [s for s in suites
                          if debian_split_suite(s)[1] in stream_args]
            if release_args:
                allowed = set()
                for rel in release_args:
                    if rel in REPOS and rel.endswith("-backports"):
                        allowed.add(debian_split_suite(rel)[0])
                        allowed.add(rel)
                    else:
                        if rel not in self.known_releases():
                            fail(f"release '{rel}' is not published for "
                                 f"debian (known releases: "
                                 f"{', '.join(self.known_releases())})")
                        allowed.add(rel)
                        allowed.add(f"{rel}-backports")
                suites = [s for s in suites
                          if debian_split_suite(s)[0] in allowed
                          or s in allowed]
            return suites
        if release_args:
            suites = []
            for rel in release_args:
                if rel in REPOS and rel.endswith("-backports"):
                    if stream_args and "backports" not in stream_args:
                        continue
                    if rel not in suites:
                        suites.append(rel)
                    continue
                if rel not in self.known_releases():
                    fail(f"release '{rel}' is not published for debian "
                         f"(known releases: "
                         f"{', '.join(self.known_releases())})")
                if stream_args:
                    for st in stream_args:
                        suite = rel if st == "default" else f"{rel}-{st}"
                        if suite not in REPOS:
                            fail(f"release '{rel}' stream '{st}' is not "
                                 f"published for debian")
                        if suite not in suites:
                            suites.append(suite)
                else:
                    if rel in REPOS and rel not in suites:
                        suites.append(rel)
                    backports = f"{rel}-backports"
                    if backports in REPOS and backports not in suites:
                        suites.append(backports)
            return suites
        suites = list(DEFAULT_SUITES)
        if stream_args:
            suites = [s for s in suites
                      if debian_split_suite(s)[1] in stream_args]
        return suites

    def fetch_suites(self, args, suite_args, release_args, stream_args):
        suite_args = list(suite_args or [])
        release_args = list(release_args or [])
        stream_args = list(stream_args or [])
        for st in stream_args:
            self.validate_stream(st)
        query_id = getattr(args, "id", None)
        if query_id and not suite_args and not release_args and not stream_args:
            parsed = parse_canonical_kernel_id(
                "debian", query_id, arches=self.arches)
            if parsed is not None:
                q_release, q_stream = parsed[0], parsed[1]
                suite = (q_release if q_stream == "default"
                         else f"{q_release}-{q_stream}")
                if suite in REPOS:
                    return [suite]
        if suite_args:
            for suite in suite_args:
                if suite not in REPOS:
                    fail(f"unknown Debian suite '{suite}' "
                         f"(known: {', '.join(REPOS)})")
            return suite_args
        if release_args:
            if len(release_args) > 1 or len(stream_args) > 1:
                fail("fetch accepts a single --release and --stream")
            stream = stream_args[0] if stream_args else None
            return [self.suite_for_release_stream(release_args[0], stream)]
        if stream_args:
            if len(stream_args) > 1:
                fail("fetch accepts a single --stream")
            suites = [s for s in DEFAULT_SUITES
                      if debian_split_suite(s)[1] == stream_args[0]]
            if not suites:
                fail(f"stream '{stream_args[0]}' is not published for "
                     f"debian")
            return suites
        return list(DEFAULT_SUITES)

    def _read_index_file(self, path, release, stream, arch, suite):
        try:
            obj = json.loads(Path(path).read_text())
        except (OSError, ValueError) as e:
            fail(f"cannot read cached index {path}: {e}")
        packages = obj.get("packages")
        if not isinstance(packages, dict):
            fail(f"cached index {path} has no package map")
        pv = obj.get("package_versions")
        if not isinstance(pv, dict) or not pv:
            pv = {name: [pkg] for name, pkg in packages.items()
                  if isinstance(pkg, dict)}
        meta = {
            "distro": "debian",
            "release": release,
            "stream": stream,
            "arch": arch,
            "suite": suite,
            "fetched": obj.get("fetched"),
            "source": obj.get("source") or {
                "type": "apt",
                "repository": REPOS.get(suite),
                "suite": suite,
                "release": release,
                "stream": stream,
                "arch": arch,
                "legacy_cache": True,
            },
            "package_versions": pv,
        }
        return packages, meta

    def load_index(self, data_dir, release, stream, arch, refresh=False):
        data_dir = Path(data_dir)
        arch = canonical_arch(arch)
        if (release in REPOS and release.endswith("-backports") and
                stream == "default"):
            release, stream = debian_split_suite(release)
        self.validate_stream(stream)
        arch = self.validate_arch(arch, release)
        repo_arch = self.repo_arch(arch)
        suite = release if stream == "default" else f"{release}-{stream}"
        if suite not in REPOS:
            fail(f"release '{release}' stream '{stream}' is not published "
                 f"for debian (known releases: "
                 f"{', '.join(self.known_releases())})")
        new_file = cache_index_path(data_dir, "debian", release, arch, stream)
        legacy_file = data_dir / "cache" / "index" / f"{suite}.json"

        def try_cached():
            if new_file.is_file() and file_is_fresh(new_file):
                try:
                    pkgs, meta = self._read_index_file(
                        new_file, release, stream, arch, suite)
                    return pkgs, meta
                except HarnessError:
                    pass
            if arch == "amd64" and legacy_file.is_file() and \
                    file_is_fresh(legacy_file):
                try:
                    return self._read_index_file(
                        legacy_file, release, stream, arch, suite)
                except HarnessError:
                    pass
            return None

        if not refresh:
            cached = try_cached()
            if cached is not None:
                return cached

        with FileLock(data_dir,
                      f"index-debian-{release}-{arch}-{stream}"):
            if not refresh:
                cached = try_cached()
                if cached is not None:
                    return cached
            repo = REPOS[suite]
            release_url = join_url(repo, f"dists/{suite}/Release")
            index_url = join_url(
                repo, f"dists/{suite}/main/binary-{repo_arch}/Packages.xz")
            print(f"fetching {index_url} ...", file=sys.stderr)
            release_bytes = http_get_bytes(release_url)
            raw = http_get_bytes(index_url)
            rel_path = f"main/binary-{repo_arch}/Packages.xz"
            checksums = parse_apt_release_checksums(
                release_bytes.decode("utf-8", "replace"))
            ctype, expected, sha256 = verify_apt_index_bytes(
                raw, checksums, rel_path, index_url)
            try:
                text = lzma.decompress(raw).decode("utf-8", "replace")
            except Exception as e:
                fail(f"cannot decompress {index_url}: {e}")
            package_versions = {}
            packages = parse_packages_text(
                text, all_packages=package_versions)
            fetched = int(time.time())
            source = {
                "type": "apt",
                "repository": repo,
                "suite": suite,
                "release": release,
                "stream": stream,
                "arch": arch,
                "repo_arch": repo_arch,
                "release_url": release_url,
                "index_url": index_url,
                "index_checksum_type": ctype,
                "index_checksum": expected,
                "index_sha256": sha256,
                "metadata_fetched": fetched,
                "metadata_fetched_at": iso_time(fetched),
                "signature": "unverified",
            }
            meta = {
                "distro": "debian",
                "release": release,
                "stream": stream,
                "arch": arch,
                "repo_arch": repo_arch,
                "suite": suite,
                "fetched": fetched,
                "source": source,
                "package_versions": package_versions,
            }
            meta_dir = cache_meta_dir(
                data_dir, "debian", release, arch, stream)
            atomic_write_bytes(meta_dir / "Release", release_bytes)
            atomic_write_bytes(meta_dir / "Packages.xz", raw)
            obj = {"schema": 1, **meta, "packages": packages}
            atomic_write_json(new_file, obj)
            if arch == "amd64":
                atomic_write_json(legacy_file, {
                    "suite": suite,
                    "fetched": fetched,
                    "packages": packages,
                })
            return packages, meta

    @staticmethod
    def _parse_image_package(name, arch):
        arch = canonical_arch(arch)
        prof = DEBIAN_ARCH_PROFILES[arch]
        if not name.startswith("linux-image-"):
            return None
        rest = name[len("linux-image-"):]
        if not rest or rest.endswith(("-dbg", "-signed-template")):
            return None
        if prof["style"] == "legacy":
            unsigned = rest.endswith("-unsigned")
            if unsigned:
                rest = rest[:-len("-unsigned")]
            build = "generic"
            if rest.endswith(f"-{arch}-16k"):
                build = "16k"
                base = rest[:-len(f"-{arch}-16k")]
            elif rest.endswith(f"-{arch}"):
                base = rest[:-len(f"-{arch}")]
                if base.endswith("-cloud"):
                    build = "cloud"
                    base = base[:-len("-cloud")]
                elif base.endswith("-rt"):
                    build = "rt"
                    base = base[:-len("-rt")]
            else:
                return None
            if not base or not re.match(r"^\d", base):
                return None
            flavor = build if build != "generic" else "generic"
            if unsigned:
                flavor = ("unsigned" if build == "generic"
                          else f"{build}-unsigned")
            return {
                "base_version": base,
                "build": build,
                "unsigned": unsigned,
                "flavor": flavor,
            }
        unsigned = rest.endswith("-unsigned")
        if unsigned:
            rest = rest[:-len("-unsigned")]
        style = prof["style"]
        base = None
        build = None
        if style == "simple":
            suffix = f"-{prof['package_arch']}"
            if rest.endswith(suffix):
                base = rest[:-len(suffix)]
                build = "generic"
        elif style == "ppc64le":
            if rest.endswith("-powerpc64le-64k"):
                base = rest[:-len("-powerpc64le-64k")]
                build = "64k"
            elif rest.endswith("-powerpc64le"):
                base = rest[:-len("-powerpc64le")]
                build = "generic"
        elif style == "armhf":
            if rest.endswith("-rt-armmp"):
                base = rest[:-len("-rt-armmp")]
                build = "rt"
            elif rest.endswith("-armmp-lpae"):
                base = rest[:-len("-armmp-lpae")]
                build = "lpae"
            elif rest.endswith("-armmp"):
                base = rest[:-len("-armmp")]
                build = "generic"
        elif style == "i386":
            if rest.endswith("-rt-686-pae"):
                base = rest[:-len("-rt-686-pae")]
                build = "rt"
            elif rest.endswith("-686-pae"):
                base = rest[:-len("-686-pae")]
                build = "pae"
            elif rest.endswith("-686"):
                base = rest[:-len("-686")]
                build = "generic"
        if not base or build is None or not re.match(r"^\d", base):
            return None
        flavor = build if build != "generic" else "generic"
        if unsigned:
            flavor = ("unsigned" if build == "generic"
                      else f"{build}-unsigned")
        return {
            "base_version": base,
            "build": build,
            "unsigned": unsigned,
            "flavor": flavor,
        }

    @staticmethod
    def _flavor_package_names(base, build, arch):
        arch = canonical_arch(arch)
        prof = DEBIAN_ARCH_PROFILES[arch]
        if prof["style"] == "legacy":
            if build == "16k":
                token = f"{base}-16k"
                headers = f"linux-headers-{base}-{arch}-16k"
                modules = f"linux-modules-{base}-{arch}-16k"
                kernel_release = f"{base}-{arch}-16k"
            elif build == "cloud":
                token = f"{base}-cloud"
                headers = f"linux-headers-{base}-cloud-{arch}"
                modules = f"linux-modules-{base}-cloud-{arch}"
                kernel_release = f"{base}-cloud-{arch}"
            elif build == "rt":
                token = f"{base}-rt"
                headers = f"linux-headers-{base}-rt-{arch}"
                modules = f"linux-modules-{base}-rt-{arch}"
                kernel_release = f"{base}-rt-{arch}"
            else:
                token = base
                headers = f"linux-headers-{base}-{arch}"
                modules = f"linux-modules-{base}-{arch}"
                kernel_release = f"{base}-{arch}"
            return token, headers, modules, kernel_release
        style = prof["style"]
        if style == "simple":
            pkg_suffix, token_suffix = prof["package_arch"], ""
        elif style == "ppc64le":
            pkg_suffix, token_suffix = {
                "generic": ("powerpc64le", ""),
                "64k": ("powerpc64le-64k", "-64k"),
            }[build]
        elif style == "armhf":
            pkg_suffix, token_suffix = {
                "generic": ("armmp", ""),
                "lpae": ("armmp-lpae", "-lpae"),
                "rt": ("rt-armmp", "-rt"),
            }[build]
        elif style == "i386":
            pkg_suffix, token_suffix = {
                "generic": ("686", ""),
                "pae": ("686-pae", "-pae"),
                "rt": ("rt-686-pae", "-rt"),
            }[build]
        else:
            fail(f"unsupported Debian package style for {arch}")
        token = f"{base}{token_suffix}"
        headers = f"linux-headers-{base}-{pkg_suffix}"
        modules = f"linux-modules-{base}-{pkg_suffix}"
        kernel_release = f"{base}-{pkg_suffix}"
        return token, headers, modules, kernel_release

    def _candidate_from_image(self, name, parsed, packages, release, stream,
                              arch, meta=None, image_override=None):
        base = parsed["base_version"]
        build = parsed["build"]
        flavor = parsed["flavor"]
        token, headers_name, modules_name, kernel_release = \
            self._flavor_package_names(base, build, arch)
        pkg = packages[name]
        image_pkg_name = image_override or name
        if image_override is None:
            for dep, _cons in parse_depends(pkg.get("Depends", "")):
                if dep.startswith("linux-binary-") and dep in packages:
                    image_pkg_name = dep
                    break
        img_pkg = packages.get(image_pkg_name, pkg)
        version = img_pkg.get("Version") or pkg.get("Version", "")
        meta_version = pkg.get("Version", "")
        modules_pkg = None
        if modules_name in packages:
            modules_pkg = modules_name
        else:
            for src in (pkg, img_pkg):
                for dep, _cons in parse_depends(src.get("Depends", "")):
                    if not dep.startswith("linux-modules-"):
                        continue
                    if dep in packages:
                        modules_pkg = dep
                        break
                if modules_pkg:
                    break
        headers_pkg = packages.get(headers_name)
        common_name = (f"linux-headers-{base}-common-rt"
                       if build == "rt" else
                       f"linux-headers-{base}-common")
        legacy_ids = []
        if flavor == "generic":
            old_cid = legacy_canonical_kernel_id(
                "debian", release, stream, arch, token)
            if old_cid:
                legacy_ids.append(old_cid)
            if arch == "amd64":
                suite = (release if stream == "default"
                         else f"{release}-{stream}")
                legacy_ids.append(f"{suite}-{token}")
        cid = canonical_kernel_id(
            "debian", release, stream, flavor, arch, token)
        legacy_ids = sorted(dict.fromkeys(legacy_ids))
        return {
            "id": cid,
            "canonical_id": cid,
            "legacy_id": legacy_ids[0] if legacy_ids else None,
            "legacy_ids": legacy_ids,
            "distro": "debian",
            "release": release,
            "stream": stream,
            "flavor": flavor,
            "signing": "unsigned" if parsed["unsigned"] else "signed",
            "arch": arch,
            "distro_arch": DEBIAN_ARCH_PROFILES[arch]["repo_arch"],
            "repo_arch": DEBIAN_ARCH_PROFILES[arch]["repo_arch"],
            "package_arch": DEBIAN_ARCH_PROFILES[arch]["package_arch"],
            "suite": (release if stream == "default"
                      else f"{release}-{stream}"),
            "suffix": token,
            "base_version": base,
            "version": version,
            "meta_version": meta_version,
            "kernel_release_hint": kernel_release,
            "image_meta_pkg": name,
            "image_pkg": image_pkg_name,
            "headers_pkg": headers_name,
            "headers_common_pkg": (
                common_name if common_name in packages else None),
            "modules_pkg": modules_pkg,
            "image_size": int_size(img_pkg.get("Size")),
            "meta_size": int_size(pkg.get("Size")),
            "headers_size": int_size(
                (headers_pkg or {}).get("Size")),
            "packaging": ("split" if image_pkg_name != name else "old"),
        }

    def candidates_for_suite(self, suite, packages, arch="amd64", meta=None,
                             flavors=None):
        arch = canonical_arch(arch)
        release, stream = self.split_suite(suite)
        requested = self.canonical_flavors(flavors)
        cands = []
        seen = set()
        for name in sorted(packages):
            parsed = self._parse_image_package(name, arch)
            if parsed is None:
                continue
            if requested and parsed["flavor"] not in requested:
                continue
            cand = self._candidate_from_image(
                name, parsed, packages, release, stream, arch, meta)
            key = (cand["flavor"], cand["image_pkg"], cand["version"])
            if key not in seen:
                seen.add(key)
                cands.append(cand)
        # Split packaging publishes linux-binary-unsigned-* without a
        # matching linux-image-*-unsigned meta: derive unsigned selectors.
        if not requested or any(f.endswith("-unsigned") or f == "unsigned"
                                for f in requested):
            for cand in list(cands):
                if cand["signing"] != "signed":
                    continue
                image_name = cand["image_pkg"]
                if not image_name.startswith("linux-binary-"):
                    continue
                rest = image_name[len("linux-binary-"):]
                unsigned_name = f"linux-binary-unsigned-{rest}"
                if unsigned_name not in packages:
                    continue
                flavor = cand["flavor"]
                unsigned_flavor = ("unsigned" if flavor == "generic"
                                   else f"{flavor}-unsigned")
                if requested and unsigned_flavor not in requested:
                    continue
                clone = self._candidate_from_image(
                    cand["image_meta_pkg"], {
                        "base_version": cand["base_version"],
                        "build": (cand["flavor"].replace("-unsigned", "")
                                  if cand["flavor"] != "generic"
                                  else "generic"),
                        "unsigned": True,
                        "flavor": unsigned_flavor,
                    }, packages, release, stream, arch, meta,
                    image_override=unsigned_name)
                clone["headers_pkg"] = cand["headers_pkg"]
                clone["headers_common_pkg"] = cand["headers_common_pkg"]
                clone["headers_size"] = cand["headers_size"]
                clone["modules_pkg"] = cand["modules_pkg"]
                key = (clone["flavor"], clone["image_pkg"], clone["version"])
                if key not in seen:
                    seen.add(key)
                    cands.append(clone)
        cands.sort(key=functools.cmp_to_key(
            lambda a, b: self.compare_candidate_versions(
                a["version"], b["version"])))
        pv = (meta or {}).get("package_versions") if isinstance(
            meta, dict) else None
        if isinstance(pv, dict) and pv:
            for cand in cands:
                cand["_package_versions"] = pv
        if requested:
            missing = [f for f in requested
                       if not any(c["flavor"] == f for c in cands)]
            if missing:
                flavor = missing[0]
                if flavor == "debug":
                    has_dbg = any(
                        n.startswith("linux-image-") and
                        n.endswith(("-dbg", "-dbg-unsigned"))
                        for n in packages)
                    reason = (
                        "only debug-symbol packages (linux-image-*-dbg) "
                        "are published; debuginfo is not a bootable kernel"
                        if has_dbg else None)
                    fail(self.flavor_unavailable_message(
                        flavor, release, stream, arch,
                        packages=packages, reason=reason))
                if flavor.endswith("16k") or flavor == "16k" or \
                        flavor == "16k-unsigned":
                    if arch != "arm64":
                        fail(self.flavor_unavailable_message(
                            flavor, release, stream, arch,
                            reason="16k-page kernels are arm64-only"))
                if flavor in ("pae", "pae-unsigned") and arch != "i386":
                    fail(self.flavor_unavailable_message(
                        flavor, release, stream, arch,
                        reason="pae kernels are i386-only"))
                if flavor == "lpae" and arch != "armhf":
                    fail(self.flavor_unavailable_message(
                        flavor, release, stream, arch,
                        reason="lpae kernels are armhf-only"))
                if flavor == "64k" and arch != "ppc64le":
                    fail(self.flavor_unavailable_message(
                        flavor, release, stream, arch,
                        reason="64k-page kernels are ppc64le-only"))
                available = sorted({c["flavor"] for c in cands})
                fail(self.flavor_unavailable_message(
                    flavor, release, stream, arch,
                    reason=("not published"
                            + (f"; available: {', '.join(available)}"
                               if available else ""))))
        return cands

    def resolve_packages(self, cand, packages):
        selected = {}
        roles = {}

        def add(name, pkg, role):
            if name is None or pkg is None or name in selected:
                return pkg
            selected[name] = pkg
            roles[name] = role
            return pkg

        meta_name = cand["image_meta_pkg"]
        image_name = cand["image_pkg"]
        headers_name = cand["headers_pkg"]
        meta_pkg = packages.get(meta_name)
        image_pkg = packages.get(image_name)
        headers_pkg = packages.get(headers_name)
        if image_pkg is None:
            fail(f"missing image package '{image_name}' for {cand['id']}")
        if headers_pkg is None:
            fail(f"missing headers package '{headers_name}' for "
                 f"{cand['id']}")
        image_role = ("binary" if image_name.startswith("linux-binary-")
                      else "image")
        add(image_name, image_pkg, image_role)
        dep_sources = []
        if meta_pkg is not None and meta_name != image_name:
            dep_sources.append((meta_name, meta_pkg))
        dep_sources.append((image_name, image_pkg))
        for _src_name, src_pkg in dep_sources:
            for dep, cons in parse_depends(src_pkg.get("Depends", "")):
                if not dep.startswith("linux-base-"):
                    continue
                pkg = (resolve_pkg_for(dep, cons, packages,
                                       src_pkg.get("Version")) or
                       packages.get(dep))
                add(dep, pkg, "base")
        add(headers_name, headers_pkg, "headers_arch")
        hver = headers_pkg.get("Version")
        for dep, cons in parse_depends(headers_pkg.get("Depends", "")):
            if not dep.startswith(("linux-headers-", "linux-kbuild-",
                                   "linux-base-", "linux-compiler-")):
                continue
            pkg = (resolve_pkg_for(dep, cons, packages, hver) or
                   packages.get(dep))
            if pkg is None:
                continue
            if dep.startswith("linux-headers-"):
                role = ("headers_common"
                        if dep.endswith("-common") or "-common-" in dep
                        else "headers_arch")
            elif dep.startswith("linux-kbuild-"):
                role = "kbuild"
            elif dep.startswith("linux-compiler-"):
                role = "compiler"
            else:
                role = "base"
            add(dep, pkg, role)
        base_version = cand.get("base_version") or cand["suffix"]
        common_name = cand.get("headers_common_pkg")
        if not common_name:
            common_name = (f"linux-headers-{base_version}-common-rt"
                           if cand.get("flavor") in ("rt", "rt-unsigned")
                           else f"linux-headers-{base_version}-common")
        if common_name in packages and common_name not in selected:
            add(common_name, packages[common_name], "headers_common")
        if not any(role == "kbuild" for role in roles.values()):
            for kname in (f"linux-kbuild-{base_version}",
                          f"linux-kbuild-{base_version.split('.')[0]}"):
                if kname in packages:
                    add(kname, packages[kname], "kbuild")
                    break
        module_name = cand.get("modules_pkg")
        if module_name is None:
            for _src_name, src_pkg in dep_sources:
                for dep, _cons in parse_depends(src_pkg.get("Depends", "")):
                    if dep.startswith("linux-modules-") and \
                            dep in packages:
                        module_name = dep
                        break
                if module_name:
                    break
        module_info = None
        if module_name:
            available = apt_package_version_candidates(
                packages, cand.get("_package_versions"), module_name)
            expected_version = (cand.get("version") or
                                cand.get("meta_version"))
            module_pkg = None
            if expected_version:
                for candidate_pkg in available:
                    if str(candidate_pkg.get("Version") or "") == \
                            str(expected_version):
                        module_pkg = candidate_pkg
                        break
                if module_pkg is None:
                    fail(module_package_version_error(
                        cand.get("id"),
                        cand.get("kernel_release_hint") or
                        cand.get("suffix"),
                        module_name, expected_version,
                        [p.get("Version") for p in available]))
            else:
                module_pkg = packages.get(module_name)
                if module_pkg is None and available:
                    module_pkg = available[0]
            if module_pkg is not None:
                module_info = make_package_record(
                    module_name, module_pkg, "modules",
                    REPOS.get(cand["suite"]), downloaded=False)
        return selected, roles, module_info

    def module_package_lookup(self, data_dir, km):
        module_meta = None
        source = km.get("source")
        if isinstance(source, dict):
            module_meta = source.get("module_package")
        if not isinstance(module_meta, dict):
            module_meta = km.get("module_package")
        if isinstance(module_meta, dict) and module_meta.get("filename"):
            suite = module_meta.get("suite") or km.get("suite")
            pkg = {
                "Package": module_meta.get("name") or "linux-modules",
                "Version": module_meta.get("version"),
                "Architecture": module_meta.get("architecture"),
                "Filename": module_meta.get("filename"),
                "Size": module_meta.get("size"),
            }
            ctype = module_meta.get("checksum_type")
            cval = module_meta.get("checksum")
            sha256 = module_meta.get("sha256")
            if ctype == "sha256" and cval:
                pkg["SHA256"] = cval
            elif sha256:
                pkg["SHA256"] = sha256
            if ctype == "sha512" and cval:
                pkg["SHA512"] = cval
            if suite:
                pkg["Package"] = pkg.get("Package") or "linux-modules"
            repo_base = module_meta.get("repository") or REPOS.get(suite)
            if repo_base is None:
                return None
            return suite, pkg, repo_base
        suite = km.get("suite")
        suffix = km.get("suffix")
        arch = canonical_arch(km.get("arch") or "amd64")
        if not suite or suite not in REPOS or not suffix:
            return None
        flavor = normalize_flavor(km.get("flavor"))
        prof = DEBIAN_ARCH_PROFILES[arch]
        if prof["style"] == "legacy":
            name = f"linux-modules-{suffix}-{arch}"
        else:
            build = {
                "generic": "generic", "unsigned": "generic",
                "rt": "rt", "rt-unsigned": "rt",
                "lpae": "lpae", "lpae-unsigned": "lpae",
                "pae": "pae", "pae-unsigned": "pae",
                "64k": "64k", "64k-unsigned": "64k",
                "cloud": "cloud", "cloud-unsigned": "cloud",
                "16k": "16k", "16k-unsigned": "16k",
            }.get(flavor, "generic")
            try:
                token, _headers, modules, _kr = \
                    self._flavor_package_names(suffix, "generic", arch) \
                    if build == "generic" else (None, None, None, None)
            except (KeyError, HarnessError):
                token = _headers = modules = None
            if build != "generic":
                try:
                    # km.suffix is the candidate version token, not the
                    # package base; strip the variant suffix if present.
                    token_suffix = {
                        "rt": "-rt", "lpae": "-lpae", "pae": "-pae",
                        "64k": "-64k",
                    }.get(build, "")
                    base = suffix
                    if token_suffix and base.endswith(token_suffix):
                        base = base[:-len(token_suffix)]
                    _t, _h, modules, _kr = self._flavor_package_names(
                        base, build, arch)
                except (KeyError, HarnessError):
                    modules = None
            if modules is None:
                return None
            name = modules
        release, stream = self.split_suite(suite)
        packages, meta = self.load_index(data_dir, release, stream, arch)
        available = apt_package_version_candidates(
            packages, meta.get("package_versions"), name)
        expected_version = km.get("version") or km.get("meta_version")
        pkg = None
        if expected_version:
            for candidate_pkg in available:
                if str(candidate_pkg.get("Version") or "") == \
                        str(expected_version):
                    pkg = candidate_pkg
                    break
            if pkg is None:
                fail(module_package_version_error(
                    km.get("id"),
                    km.get("kernel_release") or km.get("suffix"),
                    name, expected_version,
                    [p.get("Version") for p in available]))
        else:
            pkg = packages.get(name)
            if pkg is None and available:
                pkg = available[0]
        if pkg is None:
            return None
        return suite, pkg, REPOS[suite]

    def _manifest_matches(self, km, cand, selected, module_info=None):
        want = Identity(cand["distro"], cand["release"], cand["stream"],
                        cand.get("flavor") or DEFAULT_FLAVOR,
                        cand["arch"])
        have = normalize_identity(km)
        if have != want:
            return False
        versions = {cand.get("version"), cand.get("meta_version")}
        if km.get("version") not in versions:
            return False
        if km.get("kernel_release") and cand.get("kernel_release_hint") and \
                km["kernel_release"] != cand["kernel_release_hint"]:
            return False
        if not kernel_manifest_complete(km):
            return False
        existing = {}
        for rec in km.get("packages") or []:
            if isinstance(rec, dict) and rec.get("name"):
                existing[rec["name"]] = rec
        for name, pkg in selected.items():
            if not package_record_matches(existing.get(name), pkg):
                return False
        if isinstance(module_info, dict) and module_info.get("name"):
            source = km.get("source") if isinstance(km.get("source"),
                                                     dict) else {}
            old_module = source.get("module_package") or \
                km.get("module_package")
            if not isinstance(old_module, dict) or \
                    not module_records_match([old_module], [module_info]):
                return False
        return True

    def _find_existing(self, data_dir, cand, selected, module_info=None):
        preferred = [cand["id"]] + list(cand.get("legacy_ids") or [])
        return find_matching_extraction(
            Path(data_dir),
            Identity(cand["distro"], cand["release"], cand["stream"],
                     cand.get("flavor") or DEFAULT_FLAVOR, cand["arch"]),
            lambda km: self._manifest_matches(
                km, cand, selected, module_info),
            preferred)

    def fetch(self, args, data_dir, cand, packages, meta=None):
        data_dir = Path(data_dir)
        selected, roles, module_info = self.resolve_packages(cand, packages)
        repo_base = REPOS[cand["suite"]]
        candidate_identity = Identity(
            cand["distro"], cand["release"], cand["stream"],
            cand.get("flavor") or DEFAULT_FLAVOR, cand["arch"])
        lock_name = (f"fetch-{candidate_identity.distro}-"
                     f"{candidate_identity.release}-"
                     f"{candidate_identity.stream}-"
                     f"{candidate_identity.flavor}-"
                     f"{candidate_identity.arch}")
        with FileLock(data_dir, lock_name):
            existing = self._find_existing(
                data_dir, cand, selected, module_info)
            if existing is not None and not getattr(args, "force", False):
                print(f"already fetched: {existing}")
                return existing
            target_id = cand["id"]
            target_dir = data_dir / "kernels" / target_id
            if getattr(args, "force", False) and getattr(args, "id", None):
                try:
                    ref = resolve_kernel(data_dir, args.id)
                    if normalize_identity(ref.identity) == \
                            candidate_identity and \
                            (args.id == ref.id or
                             args.id in ref.legacy_ids or
                             args.id == ref.canonical_id):
                        target_id = ref.id
                        target_dir = ref.dir
                except HarnessError:
                    pass
            staging = make_staging_dir(data_dir, f"kernel-{target_id}-")
            installed = False
            try:
                root = staging / "root"
                root.mkdir(parents=True)
                pkg_cache = cache_pkg_dir(
                    data_dir, "debian", cand["release"], cand["arch"])
                pkg_cache.mkdir(parents=True, exist_ok=True)
                records = []
                total = 0
                for name, pkg in sorted(selected.items()):
                    filename_rel = pkg.get("Filename")
                    if not filename_rel:
                        fail(f"package {name} has no Filename in metadata")
                    filename = Path(filename_rel).name
                    url = join_url(repo_base, filename_rel)
                    cache_local = pkg_cache / filename
                    with package_cache_lock(data_dir, cache_local):
                        checksum_info = None
                        local = cache_local
                        if local.exists():
                            try:
                                checksum_info = verify_file_checksum(
                                    local, pkg, url)
                            except HarnessError:
                                local.unlink(missing_ok=True)
                                checksum_info = None
                        if not local.exists():
                            legacy_local = (data_dir / "cache" / "debs" /
                                            cand["suite"] / filename)
                            if legacy_local.is_file():
                                try:
                                    checksum_info = verify_file_checksum(
                                        legacy_local, pkg, url)
                                    local = legacy_local
                                except HarnessError:
                                    local = cache_local
                                    checksum_info = None
                        if not local.exists():
                            print(f"downloading {name} "
                                  f"{pkg.get('Version')} "
                                  f"({int_size(pkg.get('Size')) // 1024} "
                                  f"KiB)...", file=sys.stderr)
                            ctype, expected = apt_package_checksum(pkg)
                            if ctype is None:
                                fail(f"package {name} "
                                     f"{pkg.get('Version')} has "
                                     f"no SHA256/SHA512 checksum; "
                                     f"refusing to download {url}")
                            if ctype not in ("sha256", "sha512"):
                                fail(f"unsupported checksum type '{ctype}' "
                                     f"for package {name} ({url})")
                            sha256 = download(
                                url, cache_local,
                                expected_sha=(expected
                                              if ctype == "sha256"
                                              else None),
                                expected_sha512=(expected
                                                 if ctype == "sha512"
                                                 else None))
                            local = cache_local
                            checksum_info = {
                                "sha256": sha256,
                                "checksum_type": ctype,
                                "checksum": expected,
                            }
                        size = local.stat().st_size
                        get_extractor(local).extract(local, root)
                        total += size
                        rec = make_package_record(
                            name, pkg, roles.get(name, "other"),
                            repo_base, downloaded=True,
                            cache_filename=(local.name
                                            if local.parent == pkg_cache
                                            else None),
                            checksum_info=checksum_info)
                        try:
                            rec["cache_path"] = str(
                                local.relative_to(data_dir))
                        except ValueError:
                            rec["cache_path"] = str(local)
                        records.append(rec)
                        if not getattr(args, "keep_debs", False) and \
                                local.parent == pkg_cache:
                            local.unlink(missing_ok=True)
                sym_notes = normalize_symlinks(root)
                fixed_info = normalize_absolute_text_paths(
                    root, DEBIAN_ABS_PATH_PREFIXES,
                    target_root=target_dir / "root")
                common_names = []
                if cand.get("headers_common_pkg"):
                    common_names.append(cand["headers_common_pkg"])
                elif cand.get("base_version"):
                    common_names.append(
                        f"linux-headers-{cand['base_version']}-common")
                disc = discover_debian_artifacts(
                    root, staging, cand["arch"], cand["suffix"],
                    kernel_release_hint=cand.get("kernel_release_hint"),
                    headers_arch_names=[cand["headers_pkg"]],
                    headers_common_names=common_names)
                hashes = compute_artifact_hashes(disc)
                fetched = int(time.time())
                manifest = build_debian_manifest(
                    cand, target_id, data_dir / "kernels" / target_id,
                    staging, records, fixed_info, sym_notes, disc, hashes,
                    module_info, meta, fetched=fetched,
                    extracted_at=int(time.time()))
                try:
                    atomic_write_json(staging / "manifest.json", manifest)
                except OSError as e:
                    fail(f"cannot write kernel manifest for {target_id}: "
                         f"{e}")
                atomic_install_dir(staging, target_dir, data_dir)
                installed = True
                cleanup_previous_identity_extractions(
                    data_dir, candidate_identity, target_id)
                fixed = fixed_info["count"]
                print(f"fetched {target_id} ({cand['version']})")
                print(f"  vmlinuz:   "
                      f"{disc['vmlinuz_rel'].removeprefix('root/')}")
                print(f"  linux:     {manifest['linux_src']}")
                print(f"  linux-obj: {manifest['linux_obj']}")
                print(f"  debs:      {len(records)}, "
                      f"{total // (1024 * 1024)} MiB, "
                      f"{fixed} path-fixed files")
                return target_dir
            finally:
                if not installed and staging.exists():
                    shutil.rmtree(staging, ignore_errors=True)


register_adapter(DebianAdapter())


# Ubuntu adapter: Launchpad series discovery, apt pocket aggregation and
# meta-package resolution.  Kept after the Debian adapter so shared adapter
# primitives stay untouched.



def parse_depends_groups(s):
    groups = []
    for item in (s or "").split(","):
        item = item.strip()
        if not item:
            continue
        alts = []
        for alt in item.split("|"):
            alt = alt.strip()
            m = re.match(
                r"^([A-Za-z0-9.+_-]+)(?::[A-Za-z0-9-]+)?(?:\s*\((.*?)\))?",
                alt)
            if m:
                alts.append((m.group(1), (m.group(2) or "").strip()))
        if alts:
            groups.append(alts)
    return groups


def _ubuntu_series_sort_key(entry):
    try:
        return tuple(int(x) for x in entry["version"].split("."))
    except ValueError:
        return (0,)


def load_ubuntu_series(data_dir, refresh=False):
    data_dir = Path(data_dir)
    memo_key = str(data_dir)
    if refresh:
        cached = refresh_memo_get("ubuntu-series", memo_key)
        if cached is not None:
            return cached
    meta_path = data_dir / "cache" / "meta" / "ubuntu" / "series.json"

    def read_cached():
        try:
            obj = json.loads(meta_path.read_text())
        except (OSError, ValueError):
            return None
        series = obj.get("series")
        if not isinstance(series, list) or not series:
            return None
        return series

    if not refresh and file_is_fresh(meta_path):
        cached = read_cached()
        if cached is not None:
            return cached
    with FileLock(data_dir, "meta-ubuntu-launchpad-series"):
        if not refresh and file_is_fresh(meta_path):
            cached = read_cached()
            if cached is not None:
                return cached
        print(f"fetching {UBUNTU_LAUNCHPAD_SERIES_URL} ...",
              file=sys.stderr)
        raw = http_get_bytes(UBUNTU_LAUNCHPAD_SERIES_URL)
        try:
            doc = json.loads(raw.decode("utf-8"))
        except ValueError as e:
            fail(f"invalid Launchpad series JSON from "
                 f"{UBUNTU_LAUNCHPAD_SERIES_URL}: {e}")
        entries = doc.get("entries")
        if not isinstance(entries, list):
            fail(f"Launchpad series response from "
                 f"{UBUNTU_LAUNCHPAD_SERIES_URL} has no entries list")
        series = []
        for e in entries:
            if not isinstance(e, dict):
                continue
            name = e.get("name")
            version = e.get("version")
            if not name or version is None:
                continue
            series.append({
                "name": str(name),
                "version": str(version),
                "status": e.get("status") or "",
                "supported": bool(e.get("supported")),
                "self_link": e.get("self_link"),
            })
        if not series:
            fail(f"Launchpad series response from "
                 f"{UBUNTU_LAUNCHPAD_SERIES_URL} contains no usable series")
        series.sort(key=_ubuntu_series_sort_key, reverse=True)
        fetched = int(time.time())
        atomic_write_json(meta_path, {
            "schema": 1,
            "url": UBUNTU_LAUNCHPAD_SERIES_URL,
            "fetched": fetched,
            "fetched_at": iso_time(fetched),
            "series": series,
        })
    if refresh:
        refresh_memo_set("ubuntu-series", memo_key, series)
    return series


def _ubuntu_series_lookup(series, value):
    val = str(value or "").strip().lower()
    if not val:
        return None
    for entry in series:
        if val in (entry["version"].lower(), entry["name"].lower()):
            return entry
    return None


def _ubuntu_keyring_path():
    env = os.environ.get("UBUNTU_ARCHIVE_KEYRING")
    candidates = []
    if env:
        candidates.append(Path(env))
    candidates.extend([
        Path("/usr/share/keyrings/ubuntu-archive-keyring.gpg"),
        Path("/usr/share/keyrings/ubuntu-archive-keyring.pgp"),
        Path("/usr/share/keyrings/ubuntu-archive-removed-keys.gpg"),
    ])
    for path in candidates:
        if path.is_file():
            return path
    return None


def _verify_ubuntu_release_signature(inrelease_bytes, release_bytes,
                                     release_gpg_bytes):
    keyring = _ubuntu_keyring_path()
    base = {
        "inrelease": inrelease_bytes is not None,
        "release_gpg": release_gpg_bytes is not None,
        "keyring": str(keyring) if keyring else None,
    }
    if keyring is None:
        return {
            **base, "status": "unverified", "method": None,
            "reason": "no Ubuntu archive keyring installed",
        }
    gpgv = shutil.which("gpgv")
    if not gpgv:
        return {
            **base, "status": "unverified", "method": "gpgv",
            "reason": "gpgv not found",
        }
    with tempfile.TemporaryDirectory(prefix="ubuntu-gpg-") as td:
        td = Path(td)
        if inrelease_bytes is not None:
            data_path = td / "InRelease"
            data_path.write_bytes(inrelease_bytes)
            cmd = [gpgv, "--keyring", str(keyring), str(data_path)]
        elif release_bytes is not None and release_gpg_bytes is not None:
            data_path = td / "Release"
            sig_path = td / "Release.gpg"
            data_path.write_bytes(release_bytes)
            sig_path.write_bytes(release_gpg_bytes)
            cmd = [gpgv, "--keyring", str(keyring), str(sig_path),
                   str(data_path)]
        else:
            return {
                **base, "status": "unverified", "method": "gpgv",
                "reason": "no InRelease or Release.gpg signature file",
            }
        try:
            p = subprocess.run(cmd, capture_output=True, text=True)
        except OSError as e:
            return {
                **base, "status": "unverified", "method": "gpgv",
                "reason": f"gpgv failed to run: {e}",
            }
        if p.returncode == 0:
            return {
                **base, "status": "verified", "method": "gpgv",
                "reason": "gpgv verified release metadata",
            }
        lines = (p.stderr or p.stdout or "").strip().splitlines()
        reason = lines[-1] if lines else f"gpgv exit {p.returncode}"
        return {
            **base, "status": "failed", "method": "gpgv",
            "reason": reason,
        }


def build_ubuntu_manifest(cand, target_id, final_dir, staging, records,
                          fixed_info, sym_notes, disc, artifact_hashes,
                          module_records, meta, fetched=None,
                          extracted_at=None):
    primary_module = module_records[0] if module_records else None
    manifest = build_debian_manifest(
        cand, target_id, final_dir, staging, records, fixed_info, sym_notes,
        disc, artifact_hashes, primary_module, meta, fetched=fetched,
        extracted_at=extracted_at)
    source_meta = {}
    if isinstance(meta, dict) and isinstance(meta.get("source"), dict):
        source_meta = meta["source"]
    source = manifest["source"]
    source["type"] = "apt"
    source["repository"] = source_meta.get("repository")
    source["release"] = cand.get("release")
    source["series"] = cand.get("series")
    source["stream"] = cand.get("stream")
    source["arch"] = cand.get("arch")
    source["suite"] = cand.get("suite")
    source["pockets"] = source_meta.get("pockets")
    source["pocket_dirs"] = source_meta.get("pocket_dirs")
    source["indexes"] = source_meta.get("indexes")
    source["index_urls"] = [
        idx.get("packages_url") for idx in (source_meta.get("indexes") or [])
        if isinstance(idx, dict) and idx.get("packages_url")]
    source["index_checksum_type"] = None
    source["index_checksum"] = None
    source["index_sha256"] = None
    source["signature"] = source_meta.get("signature") or "unverified"
    source["signature_details"] = source_meta.get("signature_details")
    source["module_packages"] = module_records
    if primary_module is not None:
        source["module_package"] = primary_module
    manifest["flavor"] = cand.get("flavor") or "generic"
    manifest["signing"] = cand.get("signing")
    manifest["series"] = cand.get("series")
    manifest["module_packages"] = module_records
    manifest["kernel_release"] = (disc.get("kernel_release") or
                                  cand.get("kernel_release_hint"))
    artifacts = manifest["artifacts"]
    module_tree = disc.get("module_tree_path")
    if module_tree is not None and not dir_has_modules(Path(module_tree)):
        artifacts.pop("module_tree", None)
        artifacts["module_tree_links"] = disc.get("module_tree_rel")
        artifacts["module_tree_present"] = False
    else:
        artifacts["module_tree_present"] = bool(disc.get("module_tree_rel"))
    artifacts["system_map_present"] = bool(disc.get("system_map_rel"))
    artifacts["kernel_release"] = disc.get("kernel_release")
    if not disc.get("system_map_rel"):
        artifacts["system_map"] = None
        if primary_module is not None:
            manifest["normalization"]["notes"].append(
                f"System.map not extracted: shipped by "
                f"{primary_module.get('name')} (not downloaded; metadata "
                f"recorded in source.module_package)")
    return manifest


UBUNTU_FLAVOR_SPECS = {
    "generic": {"token": "generic"},
    "lowlatency": {"token": "lowlatency"},
    "realtime": {"token": "realtime"},
    "unsigned": {"token": "generic", "unsigned": True},
    "virtual": {"token": "virtual", "accept": ("generic",)},
    "kvm": {"token": "kvm", "accept": ("generic",)},
    "edge": {"token": "generic", "accept": ("generic",), "edge": True},
    "aws": {"token": "aws"},
    "azure": {"token": "azure"},
    "gcp": {"token": "gcp"},
    "oem": {"token": "oem", "series_meta": True},
    "gke": {"token": "gke"},
    "ibm": {"token": "ibm"},
    "oracle": {"token": "oracle"},
    "nvidia": {"token": "nvidia"},
    "intel-iotg": {"token": "intel-iotg",
                   "accept": ("intel-iotg", "generic")},
    "generic-64k": {"token": "generic-64k"},
    "lowlatency-64k": {"token": "lowlatency-64k"},
    "realtime-64k": {"token": "realtime-64k"},
    "aws-64k": {"token": "aws-64k"},
    "azure-64k": {"token": "azure-64k"},
    "azure-fde": {"token": "azure-fde"},
    "azure-nvidia": {"token": "azure-nvidia"},
    "gcp-64k": {"token": "gcp-64k"},
    "gke-64k": {"token": "gke-64k"},
    "gkeop": {"token": "gkeop"},
    "vmware": {"token": "vmware"},
    "raspi": {"token": "raspi"},
    "raspi-realtime": {"token": "raspi-realtime"},
    "oracle-64k": {"token": "oracle-64k"},
    "nvidia-64k": {"token": "nvidia-64k"},
    "nvidia-lowlatency": {"token": "nvidia-lowlatency"},
    "nvidia-lowlatency-64k": {"token": "nvidia-lowlatency-64k"},
    "nvidia-bos": {"token": "nvidia-bos"},
    "nvidia-bos-64k": {"token": "nvidia-bos-64k"},
    "bluefield": {"token": "bluefield"},
    "xilinx-zynqmp": {"token": "xilinx-zynqmp"},
}
UBUNTU_FLAVORS = tuple(UBUNTU_FLAVOR_SPECS)
UBUNTU_FLAVOR_ALIASES = {
    "rt": "realtime",
    "rt-64k": "realtime-64k",
    "cloud": "virtual",
    "intel": "intel-iotg",
    "64k": "generic-64k",
    "generic-64k": "generic-64k",
}
UBUNTU_FLAVOR_NOTES = {}


class UbuntuAdapter(DistroAdapter):
    name = "ubuntu"
    arches = UBUNTU_ARCHES
    streams = UBUNTU_STREAMS
    flavors = UBUNTU_FLAVORS
    flavor_aliases = UBUNTU_FLAVOR_ALIASES
    flavor_notes = UBUNTU_FLAVOR_NOTES

    def repo_arch(self, arch):
        arch = self.validate_arch(arch)
        return UBUNTU_REPO_ARCHES[arch]

    def repo_base(self, arch):
        arch = self.validate_arch(arch)
        return UBUNTU_REPO_BASES[arch]

    def split_suite(self, suite):
        m = re.match(r"^([^-]+)-(ga|hwe|backports)$", str(suite or ""))
        if not m:
            fail(f"invalid Ubuntu suite '{suite}'")
        return m.group(1), m.group(2)

    def validate_stream(self, stream):
        if stream not in self.streams:
            fail(f"stream '{stream}' is not published for ubuntu; "
                 f"supported: {', '.join(self.streams)}")
        return stream

    def compare_candidate_versions(self, va, vb):
        try:
            return dpkg_version_compare(va, vb)
        except ValueError as e:
            fail(str(e))

    def _resolve_release(self, data_dir, value, refresh=False, strict=True,
                         allow_obsolete=True, warn_obsolete=True):
        series = load_ubuntu_series(data_dir, refresh=refresh)
        entry = _ubuntu_series_lookup(series, value)
        if entry is None:
            if strict:
                active = [f"{s['version']}/{s['name']}" for s in series
                          if s["status"] in UBUNTU_ACTIVE_STATUSES]
                fail(f"unknown Ubuntu release '{value}' "
                     f"(known active: {', '.join(active)})")
            return None
        if entry["status"] not in UBUNTU_ACTIVE_STATUSES:
            if not allow_obsolete:
                if strict:
                    fail(f"Ubuntu release '{value}' ({entry['version']} "
                         f"{entry['name']}) is {entry['status']} and not "
                         f"supported")
                return None
            if warn_obsolete:
                print(f"warning: Ubuntu release '{entry['version']}' "
                      f"({entry['name']}) status is {entry['status']}; "
                      f"explicit --release override requested",
                      file=sys.stderr)
        return entry

    def list_suites(self, args, suite_args, release_args, stream_args):
        suite_args = list(suite_args or [])
        release_args = list(release_args or [])
        stream_args = list(stream_args or [])
        data_dir = Path(getattr(args, "data_dir", DEFAULT_DATA))
        refresh = bool(getattr(args, "refresh", False))
        explicit = any(str(d).lower() == "ubuntu"
                       for d in (getattr(args, "distro", None) or []))
        if suite_args:
            if explicit:
                fail("--suite is Debian-specific; use --release and "
                     "--stream for ubuntu")
            return []
        if stream_args:
            valid_streams = [s for s in stream_args if s in self.streams]
            invalid = [s for s in stream_args if s not in self.streams]
            if invalid and explicit:
                fail(f"stream '{invalid[0]}' is not published for ubuntu; "
                     f"supported: {', '.join(self.streams)}")
            if not valid_streams:
                return []
        else:
            valid_streams = list(self.streams)
        series = load_ubuntu_series(data_dir, refresh=refresh)
        if release_args:
            entries = []
            for value in release_args:
                entry = self._resolve_release(
                    data_dir, value, refresh=refresh, strict=explicit,
                    allow_obsolete=True, warn_obsolete=True)
                if entry is None:
                    continue
                if entry not in entries:
                    entries.append(entry)
        else:
            entries = [s for s in series
                       if s["status"] in UBUNTU_ACTIVE_STATUSES]
        if not entries:
            if explicit:
                fail("no Ubuntu releases matched the requested filter")
            return []
        suites = []
        for entry in entries:
            for stream in valid_streams:
                suites.append(f"{entry['version']}-{stream}")
        return suites

    def fetch_suites(self, args, suite_args, release_args, stream_args):
        suite_args = list(suite_args or [])
        release_args = list(release_args or [])
        stream_args = list(stream_args or [])
        data_dir = Path(getattr(args, "data_dir", DEFAULT_DATA))
        refresh = bool(getattr(args, "refresh", False))
        if suite_args:
            fail("--suite is Debian-specific; use --release and --stream "
                 "for ubuntu")
        if len(release_args) > 1 or len(stream_args) > 1:
            fail("fetch accepts a single --release and --stream")
        if stream_args:
            self.validate_stream(stream_args[0])
        query_id = getattr(args, "id", None)
        if query_id:
            parsed_id = parse_canonical_kernel_id(
                "ubuntu", query_id, arches=CANONICAL_ARCHES)
            if parsed_id is None:
                fail(f"invalid Ubuntu kernel id '{query_id}'; expected "
                     f"ubuntu-<release>-<stream>-<flavor>-<arch>-"
                     f"<kernel-release> (legacy IDs omit flavor)")
            id_release, id_stream, _id_flavor, id_arch, _id_token = \
                parsed_id
            self.validate_arch(id_arch)
            arch_args = parse_arch_args(getattr(args, "arch", None))
            if arch_args and arch_args[0] != id_arch:
                fail(f"kernel id '{query_id}' is for arch {id_arch}, "
                     f"not {arch_args[0]}")
            if not release_args:
                release_args = [id_release]
            else:
                requested = self._resolve_release(
                    data_dir, release_args[0], refresh=refresh, strict=True,
                    allow_obsolete=True, warn_obsolete=False)
                id_entry = self._resolve_release(
                    data_dir, id_release, refresh=refresh, strict=True,
                    allow_obsolete=True, warn_obsolete=False)
                if requested["version"] != id_entry["version"]:
                    fail(f"kernel id '{query_id}' does not match "
                         f"--release '{release_args[0]}'")
            if not stream_args:
                stream_args = [id_stream]
            elif stream_args[0] != id_stream:
                fail(f"kernel id '{query_id}' does not match "
                     f"--stream '{stream_args[0]}'")
        if not release_args:
            fail("fetch for ubuntu requires --release (or --id)")
        entry = self._resolve_release(
            data_dir, release_args[0], refresh=refresh, strict=True,
            allow_obsolete=True, warn_obsolete=True)
        stream = stream_args[0] if stream_args else "ga"
        self.validate_stream(stream)
        return [f"{entry['version']}-{stream}"]

    def _load_pocket(self, data_dir, release, series_entry, arch,
                     pocket_label, pocket_suffix, refresh=False,
                     required=False):
        data_dir = Path(data_dir)
        key = (str(data_dir), release, arch, pocket_label)
        if refresh:
            cached = refresh_memo_get("ubuntu-pocket", key)
            if cached is not None:
                return cached
        cache_dir = (data_dir / "cache" / "meta" / "ubuntu" /
                     release / arch / pocket_label)
        index_file = cache_dir / "index.json"

        def remember(result):
            if refresh:
                refresh_memo_set("ubuntu-pocket", key, result)
            return result

        def read_cached():
            try:
                obj = json.loads(index_file.read_text())
            except (OSError, ValueError):
                return None
            pkgs = obj.get("packages")
            src = obj.get("source")
            if not isinstance(pkgs, dict) or not isinstance(src, dict):
                return None
            pv = obj.get("package_versions")
            if not isinstance(pv, dict) or not pv:
                pv = {name: [pkg] for name, pkg in pkgs.items()
                      if isinstance(pkg, dict)}
            return {
                "available": bool(src.get("available", True)),
                "packages": pkgs,
                "package_versions": pv,
                "source": src,
            }

        if not refresh and file_is_fresh(index_file):
            cached = read_cached()
            if cached is not None:
                return cached
        repo_arch = self.repo_arch(arch)
        repo_base = self.repo_base(arch)
        codename = series_entry["name"]
        pocket_dir = codename + pocket_suffix
        dists_base = join_url(repo_base, f"dists/{pocket_dir}")
        release_url = join_url(dists_base, "Release")
        inrelease_url = join_url(dists_base, "InRelease")
        release_gpg_url = join_url(dists_base, "Release.gpg")
        print(f"fetching Ubuntu {pocket_dir}/{repo_arch} metadata ...",
              file=sys.stderr)
        inrelease_bytes, _code = http_get_optional(inrelease_url)
        release_bytes = None
        release_gpg_bytes = None
        if inrelease_bytes is not None:
            metadata_bytes = inrelease_bytes
            metadata_kind = "InRelease"
            metadata_url = inrelease_url
        else:
            release_bytes, release_code = http_get_optional(release_url)
            if release_bytes is None:
                if required:
                    fail(f"Ubuntu series {release} ({codename}) pocket "
                         f"'{pocket_dir}' is not available for {arch}: "
                         f"cannot fetch {release_url}: HTTP {release_code}")
                fetched = int(time.time())
                source = {
                    "available": False,
                    "repository": repo_base,
                    "arch": arch,
                    "repo_arch": repo_arch,
                    "pocket": pocket_label,
                    "pocket_suffix": pocket_suffix,
                    "pocket_dir": pocket_dir,
                    "release_url": release_url,
                    "inrelease_url": inrelease_url,
                    "error": f"cannot fetch {release_url}: "
                             f"HTTP {release_code}",
                    "fetched": fetched,
                    "fetched_at": iso_time(fetched),
                }
                atomic_write_json(index_file, {
                    "schema": 1, "distro": "ubuntu",
                    "release": release, "series": codename,
                    "arch": arch, "pocket": pocket_label,
                    "pocket_suffix": pocket_suffix,
                    "pocket_dir": pocket_dir, "fetched": fetched,
                    "source": source, "packages": {},
                    "package_versions": {},
                })
                result = {"available": False, "packages": {},
                          "package_versions": {}, "source": source}
                return remember(result)
            metadata_bytes = release_bytes
            metadata_kind = "Release"
            metadata_url = release_url
            release_gpg_bytes, _gpg_code = http_get_optional(release_gpg_url)
        checksums = parse_apt_release_checksums(
            metadata_bytes.decode("utf-8", "replace"))
        rel_path = None
        packages_ext = None
        for ext in (".xz", ".gz", ".bz2"):
            cand_rel = f"main/binary-{repo_arch}/Packages{ext}"
            if any(cand_rel in checksums.get(t, {})
                   for t in ("sha256", "sha512")):
                rel_path = cand_rel
                packages_ext = ext
                break
        if rel_path is None:
            fail(f"Ubuntu {metadata_kind} for {pocket_dir}/{repo_arch} "
                 f"lists no SHA256/SHA512-checksummed "
                 f"Packages.xz/.gz/.bz2 ({metadata_url})")
        packages_url = join_url(dists_base, rel_path)
        raw, raw_code = http_get_optional(packages_url)
        fetched = int(time.time())
        if raw is None:
            if required:
                fail(f"Ubuntu series {release} ({codename}) pocket "
                     f"'{pocket_dir}' has no {repo_arch} Packages index: "
                     f"cannot fetch {packages_url}: HTTP {raw_code}")
            source = {
                "available": False,
                "repository": repo_base,
                "arch": arch,
                "repo_arch": repo_arch,
                "pocket": pocket_label,
                "pocket_suffix": pocket_suffix,
                "pocket_dir": pocket_dir,
                "release_url": release_url,
                "inrelease_url": (inrelease_url
                                  if inrelease_bytes is not None else None),
                "packages_url": packages_url,
                "error": f"cannot fetch {packages_url}: HTTP {raw_code}",
                "fetched": fetched,
                "fetched_at": iso_time(fetched),
            }
            atomic_write_json(index_file, {
                "schema": 1, "distro": "ubuntu",
                "release": release, "series": codename,
                "arch": arch, "pocket": pocket_label,
                "pocket_suffix": pocket_suffix,
                "pocket_dir": pocket_dir, "fetched": fetched,
                "source": source, "packages": {},
                "package_versions": {},
            })
            result = {"available": False, "packages": {},
                      "package_versions": {}, "source": source}
            return remember(result)
        ctype, expected, sha256 = verify_apt_index_bytes(
            raw, checksums, rel_path, packages_url)
        try:
            if packages_ext == ".xz":
                text = lzma.decompress(raw).decode("utf-8", "replace")
            elif packages_ext == ".gz":
                text = gzip.decompress(raw).decode("utf-8", "replace")
            else:
                text = bz2.decompress(raw).decode("utf-8", "replace")
        except Exception as e:
            fail(f"cannot decompress {packages_url}: {e}")
        package_versions = {}
        packages = parse_packages_text(
            text, prefixes=UBUNTU_PKG_PREFIXES, extra=UBUNTU_EXTRA_PKGS,
            include_pattern=UBUNTU_VENDOR_HEADERS_RE,
            all_packages=package_versions)
        sig = _verify_ubuntu_release_signature(
            inrelease_bytes, release_bytes, release_gpg_bytes)
        source = {
            "available": True,
            "repository": repo_base,
            "arch": arch,
            "repo_arch": repo_arch,
            "pocket": pocket_label,
            "pocket_suffix": pocket_suffix,
            "pocket_dir": pocket_dir,
            "release_url": release_url,
            "inrelease_url": (inrelease_url
                              if inrelease_bytes is not None else None),
            "release_gpg_url": (release_gpg_url
                                if release_gpg_bytes is not None else None),
            "metadata_kind": metadata_kind,
            "metadata_url": metadata_url,
            "metadata_sha256": hashlib.sha256(metadata_bytes).hexdigest(),
            "packages_url": packages_url,
            "packages_path": rel_path,
            "packages_format": packages_ext.lstrip("."),
            "index_checksum_type": ctype,
            "index_checksum": expected,
            "index_sha256": sha256,
            "index_size": len(raw),
            "metadata_fetched": fetched,
            "metadata_fetched_at": iso_time(fetched),
            "signature": sig,
        }
        atomic_write_bytes(
            cache_dir / ("InRelease" if inrelease_bytes is not None
                         else "Release"), metadata_bytes)
        if release_gpg_bytes is not None:
            atomic_write_bytes(cache_dir / "Release.gpg", release_gpg_bytes)
        atomic_write_bytes(cache_dir / f"Packages{packages_ext}", raw)
        atomic_write_json(index_file, {
            "schema": 1, "distro": "ubuntu",
            "release": release, "series": codename,
            "arch": arch, "pocket": pocket_label,
            "pocket_suffix": pocket_suffix,
            "pocket_dir": pocket_dir, "fetched": fetched,
            "source": source, "packages": packages,
            "package_versions": package_versions,
        })
        result = {"available": True, "packages": packages,
                  "package_versions": package_versions,
                  "source": source}
        return remember(result)

    def _aggregate_pockets(self, pocket_results):
        merged = {}
        for pocket_label, result in pocket_results:
            if not result or not result.get("available"):
                continue
            for name, pkg in (result.get("packages") or {}).items():
                entry = dict(pkg)
                entry["_pockets"] = [pocket_label]
                old = merged.get(name)
                if old is None:
                    merged[name] = entry
                    continue
                oldv = old.get("Version") or ""
                newv = entry.get("Version") or ""
                try:
                    cmp = dpkg_version_compare(newv, oldv)
                except ValueError as e:
                    fail(f"cannot compare Ubuntu package versions for "
                         f"{name}: {e}")
                if cmp > 0:
                    merged[name] = entry
                elif cmp == 0:
                    pockets = list(old.get("_pockets") or [])
                    if pocket_label not in pockets:
                        pockets.append(pocket_label)
                    old["_pockets"] = pockets
                    for k, v in entry.items():
                        if k == "_pockets":
                            continue
                        if not old.get(k):
                            old[k] = v
        return merged

    @staticmethod
    def _result_package_versions(result):
        pv = (result or {}).get("package_versions")
        if isinstance(pv, dict) and pv:
            return pv
        packages = (result or {}).get("packages") or {}
        return {name: [pkg] for name, pkg in packages.items()
                if isinstance(pkg, dict)}

    def _aggregate_pocket_versions(self, pocket_results):
        merged = {}
        for pocket_label, result in pocket_results:
            if not result or not result.get("available"):
                continue
            for name, recs in self._result_package_versions(result).items():
                bucket = merged.setdefault(name, [])
                for rec in recs or []:
                    if not isinstance(rec, dict):
                        continue
                    entry = dict(rec)
                    pockets = list(entry.get("_pockets") or [pocket_label])
                    if pocket_label not in pockets:
                        pockets.append(pocket_label)
                    entry["_pockets"] = pockets
                    existing = None
                    for old in bucket:
                        if str(old.get("Version") or "") == \
                                str(entry.get("Version") or ""):
                            existing = old
                            break
                    if existing is None:
                        bucket.append(entry)
                        continue
                    old_pockets = list(existing.get("_pockets") or [])
                    for pocket in pockets:
                        if pocket not in old_pockets:
                            old_pockets.append(pocket)
                    existing["_pockets"] = old_pockets
                    for key, value in entry.items():
                        if key == "_pockets":
                            continue
                        if not existing.get(key):
                            existing[key] = value
        for recs in merged.values():
            try:
                recs.sort(key=functools.cmp_to_key(
                    lambda a, b: -dpkg_version_compare(
                        a.get("Version", ""), b.get("Version", ""))))
            except (ValueError, HarnessError):
                recs.sort(key=lambda r: str(r.get("Version", "")),
                          reverse=True)
        return merged

    def load_index(self, data_dir, release, stream, arch, refresh=False):
        data_dir = Path(data_dir)
        arch = self.validate_arch(arch)
        repo_arch = self.repo_arch(arch)
        self.validate_stream(stream)
        series_entry = self._resolve_release(
            data_dir, release, refresh=refresh, strict=True,
            allow_obsolete=True, warn_obsolete=False)
        release = series_entry["version"]
        suite = f"{release}-{stream}"
        new_file = cache_index_path(
            data_dir, "ubuntu", release, arch, stream)

        def try_cached():
            if not new_file.is_file() or not file_is_fresh(new_file):
                return None
            try:
                obj = json.loads(new_file.read_text())
            except (OSError, ValueError) as e:
                print(f"warning: ignoring corrupt cached Ubuntu index "
                      f"{new_file}: {e}", file=sys.stderr)
                return None
            packages = obj.get("packages")
            if not isinstance(packages, dict):
                print(f"warning: ignoring cached Ubuntu index {new_file} "
                      f"without package map", file=sys.stderr)
                return None
            src = obj.get("source")
            pv = obj.get("package_versions")
            if not isinstance(pv, dict) or not pv:
                pv = {name: [pkg] for name, pkg in packages.items()
                      if isinstance(pkg, dict)}
            meta = {
                "distro": "ubuntu",
                "release": release,
                "series": series_entry["name"],
                "stream": stream,
                "arch": arch,
                "repo_arch": repo_arch,
                "suite": suite,
                "fetched": obj.get("fetched"),
                "source": src if isinstance(src, dict) else {},
                "package_versions": pv,
            }
            return packages, meta

        if not refresh:
            cached = try_cached()
            if cached is not None:
                return cached
        with FileLock(data_dir, f"index-ubuntu-{release}-{arch}"):
            if not refresh:
                cached = try_cached()
                if cached is not None:
                    return cached
            repo_base = self.repo_base(arch)
            pocket_results = []
            for pocket_label, suffix in UBUNTU_POCKETS:
                res = self._load_pocket(
                    data_dir, release, series_entry, arch, pocket_label,
                    suffix, refresh=refresh,
                    required=(pocket_label == "release"))
                pocket_results.append((pocket_label, res))
            packages = self._aggregate_pockets(pocket_results)
            package_versions = self._aggregate_pocket_versions(
                pocket_results)
            indexes = []
            for _pocket_label, res in pocket_results:
                src = res.get("source") if res else None
                if isinstance(src, dict):
                    indexes.append(src)
            sig_statuses = []
            for src in indexes:
                sig = src.get("signature")
                if isinstance(sig, dict) and sig.get("status"):
                    sig_statuses.append(sig["status"])
            if not sig_statuses:
                overall_sig = "unverified"
            elif any(s == "failed" for s in sig_statuses):
                overall_sig = "failed"
            elif all(s == "verified" for s in sig_statuses):
                overall_sig = "verified"
            else:
                overall_sig = "unverified"
            fetched = int(time.time())
            source = {
                "type": "apt",
                "repository": repo_base,
                "release": release,
                "series": series_entry["name"],
                "stream": stream,
                "arch": arch,
                "repo_arch": repo_arch,
                "suite": suite,
                "pockets": [p[0] for p in UBUNTU_POCKETS],
                "pocket_dirs": [s["pocket_dir"] for s in indexes
                                if s.get("pocket_dir")],
                "indexes": indexes,
                "metadata_fetched": fetched,
                "metadata_fetched_at": iso_time(fetched),
                "signature": overall_sig,
                "signature_details": [
                    {"pocket": s.get("pocket"),
                     "pocket_dir": s.get("pocket_dir"),
                     "status": (s.get("signature") or {}).get("status")
                     if isinstance(s.get("signature"), dict) else None,
                     "reason": (s.get("signature") or {}).get("reason")
                     if isinstance(s.get("signature"), dict) else None,
                     "available": s.get("available", True)}
                    for s in indexes],
            }
            meta = {
                "distro": "ubuntu",
                "release": release,
                "series": series_entry["name"],
                "stream": stream,
                "arch": arch,
                "repo_arch": repo_arch,
                "suite": suite,
                "fetched": fetched,
                "source": source,
                "package_versions": package_versions,
            }
            atomic_write_json(new_file, {
                "schema": 1, **meta, "packages": packages})
            return packages, meta

    @staticmethod
    def _image_info(name):
        m = re.match(
            r"^linux-image-(unsigned-)?(\d+\.\d+\.\d+-\d+)-(.+)$",
            name)
        if not m:
            return None
        return ("unsigned" if m.group(1) else "signed",
                m.group(2) + "-" + m.group(3), m.group(3))

    @staticmethod
    def _pocket_ok(pkg, stream):
        if stream != "backports":
            return True
        return "backports" in (pkg.get("_pockets") or [])

    def _resolve_image_meta(self, meta_name, packages, release, stream,
                            accept=None):
        meta_pkg = packages.get(meta_name)
        if meta_pkg is None:
            return None
        if not self._pocket_ok(meta_pkg, stream):
            return None
        if accept is not None and isinstance(accept, str):
            accept = (accept,)
        candidates = []
        visited = set()
        frontier = [(meta_name, meta_pkg, 0)]
        while frontier:
            cur_name, cur_pkg, depth = frontier.pop(0)
            if cur_name in visited or depth > 6:
                continue
            visited.add(cur_name)
            for group in parse_depends_groups(cur_pkg.get("Depends", "")):
                concrete = []
                for dep_name, cons in group:
                    info = self._image_info(dep_name)
                    if info is None:
                        continue
                    pkg = resolve_pkg_for(dep_name, cons, packages)
                    if pkg is None:
                        continue
                    if not self._pocket_ok(pkg, stream):
                        continue
                    if accept is not None and info[2] not in accept:
                        continue
                    concrete.append((dep_name, pkg))
                if concrete:
                    candidates.extend(concrete)
                    continue
                for dep_name, _cons in group:
                    if not dep_name.startswith("linux-image-"):
                        continue
                    if dep_name.startswith("linux-image-uc-"):
                        continue
                    if self._image_info(dep_name) is not None:
                        continue
                    if dep_name in packages and dep_name not in visited:
                        dep_pkg = packages[dep_name]
                        if self._pocket_ok(dep_pkg, stream):
                            frontier.append((dep_name, dep_pkg, depth + 1))
                        break
        if not candidates:
            return None
        seen = set()
        for name, pkg in candidates:
            if name not in seen:
                seen.add(name)
                return meta_pkg, (name, pkg)
        return None

    def _resolve_headers(self, headers_meta_name, image_kernel_release,
                         packages, stream, direct=False):
        headers_meta = None
        if not direct:
            headers_meta = packages.get(headers_meta_name)
            if headers_meta is None:
                fail(f"missing Ubuntu headers meta package "
                     f"'{headers_meta_name}' for kernel "
                     f"{image_kernel_release}")
            if not self._pocket_ok(headers_meta, stream):
                fail(f"Ubuntu headers meta '{headers_meta_name}' is not in "
                     f"the backports pocket")
        expected = f"linux-headers-{image_kernel_release}"
        headers_arch = None
        visited = set()
        queue = []
        if direct:
            queue.append((expected, 0))
        else:
            queue.append((headers_meta_name, 0))
        while queue and headers_arch is None:
            cur_name, depth = queue.pop(0)
            if cur_name in visited or depth > 6:
                continue
            visited.add(cur_name)
            if cur_name.startswith("linux-headers-") and cur_name == expected:
                pkg = packages.get(cur_name)
                if pkg is not None and self._pocket_ok(pkg, stream):
                    headers_arch = (cur_name, pkg)
                    break
            cur_pkg = packages.get(cur_name)
            if cur_pkg is None:
                continue
            if not self._pocket_ok(cur_pkg, stream):
                continue
            for group in parse_depends_groups(cur_pkg.get("Depends", "")):
                for dep_name, cons in group:
                    if dep_name == expected:
                        pkg = resolve_pkg_for(dep_name, cons, packages)
                        if pkg is not None and self._pocket_ok(pkg, stream):
                            headers_arch = (dep_name, pkg)
                            break
                if headers_arch:
                    break
                for dep_name, _cons in group:
                    if dep_name in visited or dep_name not in packages:
                        continue
                    if not (dep_name.startswith("linux-headers-") or
                            (dep_name.startswith("linux-") and
                             "headers-" in dep_name)):
                        continue
                    if re.match(r"^linux-(?:.*-)?headers-\d+\.\d+\.\d+-\d+",
                                dep_name):
                        continue
                    pkg = packages[dep_name]
                    if self._pocket_ok(pkg, stream):
                        queue.append((dep_name, depth + 1))
        if headers_arch is None and direct:
            pkg = packages.get(expected)
            if pkg is not None and self._pocket_ok(pkg, stream):
                headers_arch = (expected, pkg)
        if headers_arch is None:
            if direct or headers_meta is None:
                fail(f"missing Ubuntu headers package '{expected}' for "
                     f"kernel {image_kernel_release}")
            fail(f"cannot resolve concrete headers package for "
                 f"'{headers_meta_name}' (kernel {image_kernel_release}; "
                 f"expected {expected})")
        headers_name, headers_pkg = headers_arch
        if headers_name != expected:
            fail(f"Ubuntu headers meta '{headers_meta_name}' resolves to "
                 f"'{headers_name}', expected '{expected}' for kernel "
                 f"{image_kernel_release}")
        common = None
        for group in parse_depends_groups(headers_pkg.get("Depends", "")):
            for dep_name, cons in group:
                if dep_name == headers_name:
                    continue
                if not (dep_name.startswith("linux-headers-") or
                        (dep_name.startswith("linux-") and
                         "headers-" in dep_name)):
                    continue
                pkg = resolve_pkg_for(dep_name, cons, packages)
                if pkg is None:
                    continue
                if not self._pocket_ok(pkg, stream):
                    continue
                common = (dep_name, pkg)
                break
            if common:
                break
        if common is None:
            base = image_kernel_release
            if "-" in base:
                base = base.rsplit("-", 1)[0]
            minor = ".".join(base.split(".")[:2])
            tail = image_kernel_release
            base_guess = tail
            candidates = [f"linux-headers-{base}",
                          f"linux-hwe-{minor}-headers-{base}",
                          f"linux-{base_guess}-headers-{base}"]
            for name in candidates:
                pkg = packages.get(name)
                if pkg is not None and self._pocket_ok(pkg, stream):
                    common = (name, pkg)
                    break
        if common is None:
            fail(f"cannot resolve common headers dependency for "
                 f"'{headers_name}'")
        return headers_name, headers_pkg, common[0], common[1]

    def _select_module_package(self, name, packages, package_versions,
                               expected_version, stream, kernel_id,
                               kernel_release, required=False):
        versions = apt_package_version_candidates(
            packages, package_versions, name)
        versions = [pkg for pkg in versions
                    if self._pocket_ok(pkg, stream)]
        if not versions:
            if required:
                fail(f"missing Ubuntu modules package '{name}' for "
                     f"{kernel_id}")
            return None
        if expected_version:
            for pkg in versions:
                if str(pkg.get("Version") or "") == \
                        str(expected_version):
                    return pkg
            fail(module_package_version_error(
                kernel_id, kernel_release, name, expected_version,
                [pkg.get("Version") for pkg in versions]))
        return versions[0]

    def _resolve_modules(self, image_name, image_pkg, meta_pkg,
                         kernel_release, packages, stream="ga",
                         package_versions=None):
        modules_name = f"linux-modules-{kernel_release}"
        expected_version = (image_pkg.get("Version") or
                            (meta_pkg or {}).get("Version"))
        modules_pkg = self._select_module_package(
            modules_name, packages, package_versions, expected_version,
            stream, image_name, kernel_release)
        if modules_pkg is None:
            for src_pkg in (image_pkg, meta_pkg):
                if not isinstance(src_pkg, dict):
                    continue
                for group in parse_depends_groups(
                        src_pkg.get("Depends", "")):
                    for dep_name, cons in group:
                        if dep_name.startswith("linux-modules-extra-"):
                            continue
                        if dep_name != modules_name:
                            continue
                        pkg = resolve_pkg_for(dep_name, cons, packages)
                        if pkg is not None and \
                                self._pocket_ok(pkg, stream):
                            modules_pkg = pkg
                            break
                    if modules_pkg:
                        break
                if modules_pkg:
                    break
            if modules_pkg is not None and expected_version and \
                    str(modules_pkg.get("Version") or "") != \
                    str(expected_version):
                fail(module_package_version_error(
                    image_name, kernel_release, modules_name,
                    expected_version, [modules_pkg.get("Version")]))
        if modules_pkg is None:
            fail(f"missing Ubuntu modules package '{modules_name}' for "
                 f"{image_name}")
        extra_name = f"linux-modules-extra-{kernel_release}"
        extra_pkg = self._select_module_package(
            extra_name, packages, package_versions, expected_version,
            stream, image_name, kernel_release)
        return (modules_name, modules_pkg,
                (extra_name, extra_pkg) if extra_pkg is not None else None)

    @staticmethod
    def _resolve_base(image_pkg, meta_pkg, packages):
        for src_pkg in (image_pkg, meta_pkg):
            if not isinstance(src_pkg, dict):
                continue
            for group in parse_depends_groups(src_pkg.get("Depends", "")):
                for dep_name, cons in group:
                    if dep_name != "linux-base":
                        continue
                    pkg = resolve_pkg_for(dep_name, cons, packages)
                    if pkg is not None:
                        return dep_name, pkg
        return None

    def _build_candidate(self, release, stream, arch, series_codename,
                         packages, meta_name, headers_meta_name, flavor,
                         image_name=None, image_pkg=None, meta_pkg=None,
                         direct_headers=False, package_versions=None):
        if image_name is None:
            spec = UBUNTU_FLAVOR_SPECS.get(flavor, {})
            accept = tuple(spec.get("accept") or
                           (spec.get("token", flavor),))
            if flavor == "unsigned":
                accept = ("generic",)
            resolved = self._resolve_image_meta(
                meta_name, packages, release, stream, accept=accept)
            if resolved is None:
                return None
            meta_pkg, (image_name, image_pkg) = resolved
        info = self._image_info(image_name)
        if info is None:
            fail(f"unexpected Ubuntu image package name '{image_name}'")
        signing, kernel_release, concrete_token = info
        if flavor == "unsigned":
            unsigned_name = (f"linux-image-unsigned-{kernel_release}"
                             if not image_name.startswith(
                                 "linux-image-unsigned-")
                             else image_name)
            unsigned_pkg = packages.get(unsigned_name)
            if unsigned_pkg is None or not self._pocket_ok(
                    unsigned_pkg, stream):
                fail(f"flavor 'unsigned' has no unsigned kernel image "
                     f"package '{unsigned_name}' for {kernel_release}")
            image_name, image_pkg = unsigned_name, unsigned_pkg
            signing = "unsigned"
        elif flavor in ("virtual", "kvm", "edge", "intel-iotg") and \
                concrete_token == "generic":
            signing = "unsigned" if image_name.startswith(
                "linux-image-unsigned-") else "signed"
        headers_name, headers_pkg, common_name, common_pkg = \
            self._resolve_headers(headers_meta_name, kernel_release,
                                  packages, stream,
                                  direct=direct_headers)
        modules_name, modules_pkg, modules_extra = self._resolve_modules(
            image_name, image_pkg, meta_pkg, kernel_release, packages,
            stream=stream, package_versions=package_versions)
        base = self._resolve_base(image_pkg, meta_pkg, packages)
        version = image_pkg.get("Version") or \
            (meta_pkg or {}).get("Version") or ""
        meta_version = (meta_pkg or {}).get("Version") or version
        cid = canonical_kernel_id(
            "ubuntu", release, stream, flavor, arch, kernel_release)
        legacy_ids = []
        if flavor == DEFAULT_FLAVOR:
            legacy_ids.append(legacy_canonical_kernel_id(
                "ubuntu", release, stream, arch, kernel_release))
        legacy_ids = sorted(x for x in set(legacy_ids) if x)
        return {
            "id": cid,
            "canonical_id": cid,
            "legacy_id": legacy_ids[0] if legacy_ids else None,
            "legacy_ids": legacy_ids,
            "distro": "ubuntu",
            "release": release,
            "stream": stream,
            "flavor": flavor,
            "signing": signing,
            "arch": arch,
            "distro_arch": self.repo_arch(arch),
            "repo_arch": self.repo_arch(arch),
            "suite": f"{release}-{stream}",
            "series": series_codename,
            "suffix": kernel_release,
            "kernel_release_hint": kernel_release,
            "version": version,
            "meta_version": meta_version,
            "image_meta_pkg": meta_name,
            "image_pkg": image_name,
            "headers_meta_pkg": headers_meta_name,
            "headers_pkg": headers_name,
            "headers_common_pkg": common_name,
            "modules_pkg": modules_name,
            "modules_extra_pkg": (modules_extra[0] if modules_extra
                                  else None),
            "modules_extra_present": modules_extra is not None,
            "base_pkg": base[0] if base else None,
            "image_size": int_size(image_pkg.get("Size")),
            "meta_size": int_size((meta_pkg or {}).get("Size")),
            "headers_size": (int_size(headers_pkg.get("Size")) +
                             int_size(common_pkg.get("Size"))),
            "headers_arch_size": int_size(headers_pkg.get("Size")),
            "headers_common_size": int_size(common_pkg.get("Size")),
            "modules_size": int_size(modules_pkg.get("Size")),
            "modules_extra_size": (int_size(modules_extra[1].get("Size"))
                                   if modules_extra else 0),
        }

    def _flavor_meta_names(self, flavor, packages, release, stream):
        spec = UBUNTU_FLAVOR_SPECS.get(flavor, {"token": flavor})
        token = spec.get("token", flavor)
        names = []
        if flavor == "edge":
            names.extend([
                f"linux-image-{token}-hwe-{release}-edge",
                f"linux-image-{token}-edge",
            ])
        elif stream == "ga":
            names.append(f"linux-image-{token}")
        elif stream == "hwe":
            names.append(f"linux-image-{token}-hwe-{release}")
        elif stream == "backports":
            names.extend([
                f"linux-image-{token}",
                f"linux-image-{token}-hwe-{release}",
            ])
        if spec.get("series_meta") or not any(n in packages for n in names):
            series = []
            pat = re.compile(
                rf"^linux-image-{re.escape(token)}-(\d+\.\d+)$")
            for name in packages:
                if pat.match(name):
                    series.append(name)
            try:
                series.sort(key=functools.cmp_to_key(
                    lambda a, b: self.compare_candidate_versions(
                        packages[a].get("Version", ""),
                        packages[b].get("Version", ""))), reverse=True)
            except (HarnessError, ValueError):
                series.sort(reverse=True)
            names.extend(series)
        seen = []
        for name in names:
            if name and name not in seen:
                seen.append(name)
        return seen

    def _flavor_candidates(self, release, stream, arch, series_codename,
                           packages, flavor, explicit=False,
                           package_versions=None):
        names = self._flavor_meta_names(flavor, packages, release, stream)
        if not names:
            return []
        out = []
        seen = set()
        last_error = None
        for meta_name in names:
            if meta_name not in packages:
                continue
            if not self._pocket_ok(packages[meta_name], stream):
                continue
            headers_meta = "linux-headers-" + meta_name[len("linux-image-"):]
            try:
                cand = self._build_candidate(
                    release, stream, arch, series_codename, packages,
                    meta_name, headers_meta, flavor,
                    package_versions=package_versions)
            except HarnessError as e:
                last_error = e
                if stream == "backports" and flavor == DEFAULT_FLAVOR:
                    # Try the next meta candidate; fail if none resolves.
                    continue
                if not explicit and len(names) > 1:
                    continue
                raise
            if cand is None:
                continue
            key = (cand["kernel_release_hint"], cand["image_pkg"])
            if key not in seen:
                seen.add(key)
                out.append(cand)
            if stream not in ("backports",) and not \
                    UBUNTU_FLAVOR_SPECS.get(flavor, {}).get("series_meta"):
                break
            if UBUNTU_FLAVOR_SPECS.get(flavor, {}).get("series_meta"):
                break
        if not out and last_error is not None and explicit:
            raise last_error
        return out

    def candidates_for_suite(self, suite, packages, arch="amd64", meta=None,
                             flavors=None):
        arch = canonical_arch(arch)
        release, stream = self.split_suite(suite)
        meta = meta or {}
        series_codename = meta.get("series")
        if not series_codename:
            fail(f"missing Ubuntu series metadata for suite '{suite}'")
        requested = self.canonical_flavors(flavors)
        if requested is None:
            flavor_list = list(UBUNTU_FLAVORS)
        else:
            flavor_list = requested
        package_versions = meta.get("package_versions")
        candidates = []
        failures = []
        for flavor in flavor_list:
            try:
                cands = self._flavor_candidates(
                    release, stream, arch, series_codename, packages,
                    flavor, explicit=bool(requested),
                    package_versions=package_versions)
            except HarnessError as e:
                failures.append((flavor, str(e)))
                continue
            if not cands:
                failures.append((flavor, self.flavor_unavailable_message(
                    flavor, release, stream, arch)))
                continue
            candidates.extend(cands)
        if requested and failures:
            fail(failures[0][1])
        if stream == "ga" and not requested:
            generic_fail = [m for f, m in failures if f == "generic"]
            if not any(c["flavor"] == "generic" for c in candidates):
                if generic_fail:
                    fail(generic_fail[0])
                fail(f"Ubuntu GA meta package 'linux-image-generic' is "
                     f"missing from index for {release} ({series_codename})")
        if stream == "hwe" and not requested:
            if not any(c["flavor"] == "generic" for c in candidates):
                image_meta = f"linux-image-generic-hwe-{release}"
                if image_meta not in packages:
                    fail(f"stream 'hwe' is not published for ubuntu "
                         f"{release} ({series_codename}): missing "
                         f"exact-series meta package '{image_meta}' "
                         f"(cross-series HWE metas are ignored)")
                fail(f"stream 'hwe' is not published for ubuntu {release} "
                     f"({series_codename}): exact-series meta package "
                     f"'{image_meta}' does not resolve to a kernel")
        if stream == "backports" and not candidates:
            backports_any = any(
                "backports" in (pkg.get("_pockets") or [])
                for name, pkg in packages.items()
                if name.startswith(("linux-image-", "linux-headers-",
                                    "linux-modules-")))
            if not backports_any:
                fail(f"stream 'backports' is not published for ubuntu "
                     f"{release} ({series_codename}): no kernel packages "
                     f"in {series_codename}-backports")
            fail(f"stream 'backports' is not published for ubuntu "
                 f"{release} ({series_codename}): backports kernel "
                 f"packages are present but no supported GA/HWE meta "
                 f"could be resolved")
        if not candidates:
            if failures:
                fail(failures[0][1])
            fail(f"no supported Ubuntu kernels found for {release} "
                 f"{stream} {arch} ({series_codename})")
        if stream == "backports":
            candidates.sort(key=functools.cmp_to_key(
                lambda a, b: self.compare_candidate_versions(
                    a["version"], b["version"])))
        if isinstance(package_versions, dict) and package_versions:
            for cand in candidates:
                cand["_package_versions"] = package_versions
        return candidates

    def resolve_pinned_candidate(self, suite, packages, arch, meta,
                                 query_id):
        parsed = parse_canonical_kernel_id(
            "ubuntu", query_id, arches=CANONICAL_ARCHES)
        if parsed is None:
            return None
        q_release, q_stream, q_flavor, q_arch, kernel_release = parsed
        release, stream = self.split_suite(suite)
        arch = canonical_arch(arch)
        if (q_release != str(release) or q_stream != stream or
                q_arch != arch):
            return None
        flavor = self.canonical_flavor(q_flavor)
        image_name = None
        image_pkg = None
        candidates = (
            [f"linux-image-unsigned-{kernel_release}"]
            if flavor == "unsigned" else
            [f"linux-image-{kernel_release}",
             f"linux-image-unsigned-{kernel_release}"])
        for candidate in candidates:
            pkg = packages.get(candidate)
            if pkg is not None and self._pocket_ok(pkg, stream):
                image_name, image_pkg = candidate, pkg
                break
        if image_pkg is None:
            return None
        headers_name = f"linux-headers-{kernel_release}"
        headers_pkg = packages.get(headers_name)
        if headers_pkg is None or not self._pocket_ok(headers_pkg, stream):
            return None
        package_versions = (meta or {}).get("package_versions")
        try:
            cand = self._build_candidate(
                release, stream, arch, (meta or {}).get("series"),
                packages, None, None, flavor,
                image_name=image_name, image_pkg=image_pkg,
                meta_pkg=None, direct_headers=True,
                package_versions=package_versions)
        except HarnessError:
            return None
        if isinstance(package_versions, dict) and package_versions:
            cand["_package_versions"] = package_versions
        return cand

    def resolve_packages(self, cand, packages):
        selected = {}
        roles = {}

        def add(name, pkg, role):
            if name is None or pkg is None or name in selected:
                return pkg
            selected[name] = pkg
            roles[name] = role
            return pkg

        image_name = cand["image_pkg"]
        image_pkg = packages.get(image_name)
        if image_pkg is None:
            fail(f"missing Ubuntu image package '{image_name}' for "
                 f"{cand['id']}")
        add(image_name, image_pkg, "image")
        headers_name = cand["headers_pkg"]
        headers_pkg = packages.get(headers_name)
        if headers_pkg is None:
            fail(f"missing Ubuntu headers package '{headers_name}' for "
                 f"{cand['id']}")
        add(headers_name, headers_pkg, "headers_arch")
        common_name = cand.get("headers_common_pkg")
        common_pkg = packages.get(common_name) if common_name else None
        if common_pkg is None:
            fail(f"missing Ubuntu common headers package "
                 f"'{common_name}' for {cand['id']}")
        add(common_name, common_pkg, "headers_common")
        base_name = cand.get("base_pkg")
        if base_name and base_name in packages:
            add(base_name, packages[base_name], "base")
        repo_base = self.repo_base(cand["arch"])
        modules_name = cand["modules_pkg"]
        expected_version = cand.get("version") or cand.get("meta_version")
        package_versions = cand.get("_package_versions")
        stream = cand.get("stream") or "ga"
        kernel_release = (cand.get("kernel_release_hint") or
                          cand.get("suffix"))
        modules_pkg = self._select_module_package(
            modules_name, packages, package_versions, expected_version,
            stream, cand["id"], kernel_release)
        if modules_pkg is None:
            fail(f"missing Ubuntu modules package '{modules_name}' for "
                 f"{cand['id']}")

        def module_record(name, pkg, role):
            rec = make_package_record(
                name, pkg, role, repo_base, downloaded=False)
            rec["pockets"] = list(pkg.get("_pockets") or [])
            rec["suite"] = cand.get("suite")
            rec["distro"] = "ubuntu"
            rec["release"] = cand.get("release")
            rec["stream"] = cand.get("stream")
            rec["arch"] = cand.get("arch")
            rec["repository"] = repo_base
            return rec

        module_records = [module_record(modules_name, modules_pkg, "modules")]
        extra_name = cand.get("modules_extra_pkg")
        if extra_name:
            extra_pkg = self._select_module_package(
                extra_name, packages, package_versions, expected_version,
                stream, cand["id"], kernel_release)
            if extra_pkg is not None:
                module_records.append(module_record(
                    extra_name, extra_pkg, "modules_extra"))
        module_info = {
            "primary": module_records[0],
            "extra": (module_records[1]
                      if len(module_records) > 1 else None),
            "packages": module_records,
        }
        return selected, roles, module_info

    def module_package_lookup(self, data_dir, km):
        source = km.get("source") if isinstance(km.get("source"), dict) \
            else {}
        module_meta = source.get("module_package")
        if not isinstance(module_meta, dict):
            module_meta = km.get("module_package")
        if not isinstance(module_meta, dict):
            pkgs = source.get("module_packages") or \
                km.get("module_packages")
            if isinstance(pkgs, list):
                for rec in pkgs:
                    if isinstance(rec, dict) and \
                            rec.get("role") == "modules":
                        module_meta = rec
                        break
        expected_version = km.get("version") or km.get("meta_version")
        if isinstance(module_meta, dict) and \
                module_meta.get("filename") and \
                (not expected_version or
                 str(module_meta.get("version") or "") ==
                 str(expected_version)):
            pkg = {
                "Package": module_meta.get("name") or "linux-modules",
                "Version": module_meta.get("version"),
                "Architecture": module_meta.get("architecture"),
                "Filename": module_meta.get("filename"),
                "Size": module_meta.get("size"),
            }
            ctype = module_meta.get("checksum_type")
            cval = module_meta.get("checksum")
            sha256 = module_meta.get("sha256")
            if ctype == "sha256" and cval:
                pkg["SHA256"] = cval
            elif sha256:
                pkg["SHA256"] = sha256
            if ctype == "sha512" and cval:
                pkg["SHA512"] = cval
            repo_base = (module_meta.get("repository") or
                         source.get("repository"))
            if not repo_base:
                return None
            suite = (module_meta.get("suite") or km.get("suite") or
                     f"ubuntu-{km.get('release')}")
            return suite, pkg, repo_base
        return self._module_package_index_lookup(data_dir, km)

    def _module_package_index_lookup(self, data_dir, km):
        release = km.get("release")
        stream = km.get("stream") or "ga"
        arch = canonical_arch(km.get("arch") or "amd64")
        kernel_release = km.get("kernel_release") or km.get("suffix")
        if not release or not kernel_release:
            return None
        packages, meta = self.load_index(data_dir, release, stream, arch)
        name = f"linux-modules-{kernel_release}"
        expected_version = km.get("version") or km.get("meta_version")
        versions = apt_package_version_candidates(
            packages, meta.get("package_versions"), name)
        versions = [pkg for pkg in versions
                    if self._pocket_ok(pkg, stream)]
        if not versions:
            if expected_version:
                fail(module_package_version_error(
                    km.get("id"), kernel_release, name,
                    expected_version, []))
            return None
        pkg = None
        if expected_version:
            for candidate_pkg in versions:
                if str(candidate_pkg.get("Version") or "") == \
                        str(expected_version):
                    pkg = candidate_pkg
                    break
            if pkg is None:
                fail(module_package_version_error(
                    km.get("id"), kernel_release, name,
                    expected_version,
                    [p.get("Version") for p in versions]))
        else:
            pkg = versions[0]
        source = meta.get("source") if isinstance(meta, dict) else {}
        repo_base = (source.get("repository")
                     if isinstance(source, dict) else None)
        if not repo_base:
            repo_base = self.repo_base(arch)
        suite = km.get("suite") or f"{release}-{stream}"
        return suite, pkg, repo_base

    @staticmethod
    def _record_checksum_matches(rec, pkg):
        return package_record_matches(rec, pkg)

    def _manifest_matches(self, km, cand, selected, module_records):
        want = Identity(cand["distro"], cand["release"], cand["stream"],
                        cand.get("flavor") or DEFAULT_FLAVOR,
                        cand["arch"])
        have = normalize_identity(km)
        if have != want:
            return False
        versions = {cand.get("version"), cand.get("meta_version")}
        if km.get("version") not in versions:
            return False
        if km.get("kernel_release") and \
                cand.get("kernel_release_hint") and \
                km["kernel_release"] != cand["kernel_release_hint"]:
            return False
        if not kernel_manifest_complete(km):
            return False
        existing = {}
        for rec in km.get("packages") or []:
            if isinstance(rec, dict) and rec.get("name"):
                existing[rec["name"]] = rec
        for name, pkg in selected.items():
            if not package_record_matches(existing.get(name), pkg):
                return False
        source = km.get("source") if isinstance(km.get("source"), dict) \
            else {}
        old_modules = []
        for rec in (source.get("module_packages") or
                    km.get("module_packages") or []):
            if isinstance(rec, dict) and rec.get("name"):
                old_modules.append(rec)
        if not old_modules:
            primary = source.get("module_package") or \
                km.get("module_package")
            if isinstance(primary, dict) and primary.get("name"):
                old_modules.append(primary)
        if not module_records_match(old_modules, module_records):
            return False
        return True

    def _find_existing(self, data_dir, cand, selected, module_records):
        preferred = [cand["id"]] + list(cand.get("legacy_ids") or [])
        return find_matching_extraction(
            Path(data_dir),
            Identity(cand["distro"], cand["release"], cand["stream"],
                     cand.get("flavor") or DEFAULT_FLAVOR, cand["arch"]),
            lambda km: self._manifest_matches(
                km, cand, selected, module_records),
            preferred)

    def fetch(self, args, data_dir, cand, packages, meta=None):
        data_dir = Path(data_dir)
        selected, roles, module_info = self.resolve_packages(cand, packages)
        module_records = module_info["packages"]
        source_meta = {}
        if isinstance(meta, dict) and isinstance(meta.get("source"), dict):
            source_meta = meta["source"]
        repo_base = (source_meta.get("repository") or
                     self.repo_base(cand["arch"]))
        candidate_identity = Identity(
            cand["distro"], cand["release"], cand["stream"],
            cand.get("flavor") or DEFAULT_FLAVOR, cand["arch"])
        lock_name = (f"fetch-{candidate_identity.distro}-"
                     f"{candidate_identity.release}-"
                     f"{candidate_identity.stream}-"
                     f"{candidate_identity.flavor}-"
                     f"{candidate_identity.arch}")
        with FileLock(data_dir, lock_name):
            existing = self._find_existing(
                data_dir, cand, selected, module_records)
            if existing is not None and not getattr(args, "force", False):
                print(f"already fetched: {existing}")
                return existing
            target_id = cand["id"]
            target_dir = data_dir / "kernels" / target_id
            if getattr(args, "force", False) and getattr(args, "id", None):
                try:
                    ref = resolve_kernel(data_dir, args.id)
                    if normalize_identity(ref.identity) == \
                            candidate_identity and \
                            (args.id == ref.id or
                             args.id in ref.legacy_ids or
                             args.id == ref.canonical_id):
                        target_id = ref.id
                        target_dir = ref.dir
                except HarnessError:
                    pass
            staging = make_staging_dir(data_dir, f"kernel-{target_id}-")
            installed = False
            try:
                root = staging / "root"
                root.mkdir(parents=True)
                pkg_cache = cache_pkg_dir(
                    data_dir, "ubuntu", cand["release"], cand["arch"])
                pkg_cache.mkdir(parents=True, exist_ok=True)
                records = []
                total = 0
                for name, pkg in sorted(selected.items()):
                    filename_rel = pkg.get("Filename")
                    if not filename_rel:
                        fail(f"package {name} has no Filename in metadata")
                    filename = Path(filename_rel).name
                    url = join_url(repo_base, filename_rel)
                    local = pkg_cache / filename
                    with package_cache_lock(data_dir, local):
                        checksum_info = None
                        if local.exists():
                            try:
                                checksum_info = verify_file_checksum(
                                    local, pkg, url)
                            except HarnessError:
                                local.unlink(missing_ok=True)
                                checksum_info = None
                        if not local.exists():
                            print(f"downloading {name} "
                                  f"{pkg.get('Version')} "
                                  f"({int_size(pkg.get('Size')) // 1024} "
                                  f"KiB)...", file=sys.stderr)
                            ctype, expected = apt_package_checksum(pkg)
                            if ctype is None:
                                fail(f"package {name} "
                                     f"{pkg.get('Version')} has no "
                                     f"SHA256/SHA512 checksum; refusing to "
                                     f"download {url}")
                            if ctype not in ("sha256", "sha512"):
                                fail(f"unsupported checksum type '{ctype}' "
                                     f"for package {name} ({url})")
                            sha256 = download(
                                url, local,
                                expected_sha=(expected
                                              if ctype == "sha256"
                                              else None),
                                expected_sha512=(expected
                                                 if ctype == "sha512"
                                                 else None))
                            checksum_info = {
                                "sha256": sha256,
                                "checksum_type": ctype,
                                "checksum": expected,
                            }
                        size = local.stat().st_size
                        get_extractor(local).extract(local, root)
                        total += size
                        rec = make_package_record(
                            name, pkg, roles.get(name, "other"),
                            repo_base, downloaded=True,
                            cache_filename=(local.name
                                            if local.parent == pkg_cache
                                            else None),
                            checksum_info=checksum_info)
                        rec["pockets"] = list(pkg.get("_pockets") or [])
                        if name == cand.get("image_pkg"):
                            rec["signing"] = cand.get("signing")
                        try:
                            rec["cache_path"] = str(
                                local.relative_to(data_dir))
                        except ValueError:
                            rec["cache_path"] = str(local)
                        records.append(rec)
                        if not getattr(args, "keep_debs", False):
                            local.unlink(missing_ok=True)
                sym_notes = normalize_symlinks(root)
                fixed_info = normalize_absolute_text_paths(
                    root, UBUNTU_ABS_PATH_PREFIXES,
                    target_root=target_dir / "root")
                disc = discover_debian_artifacts(
                    root, staging, cand["arch"], cand["suffix"],
                    kernel_release_hint=cand.get("kernel_release_hint"),
                    headers_arch_names=[cand["headers_pkg"]],
                    headers_common_names=[cand["headers_common_pkg"]],
                    label=f"Ubuntu {cand['release']} {cand['stream']} "
                          f"{cand['kernel_release_hint']}")
                hashes = compute_artifact_hashes(disc)
                fetched = int(time.time())
                manifest = build_ubuntu_manifest(
                    cand, target_id, target_dir, staging, records,
                    fixed_info, sym_notes, disc, hashes, module_records,
                    meta, fetched=fetched,
                    extracted_at=int(time.time()))
                try:
                    atomic_write_json(staging / "manifest.json", manifest)
                except OSError as e:
                    fail(f"cannot write kernel manifest for {target_id}: "
                         f"{e}")
                atomic_install_dir(staging, target_dir, data_dir)
                installed = True
                cleanup_previous_identity_extractions(
                    data_dir, candidate_identity, target_id)
                fixed = fixed_info["count"]
                print(f"fetched {target_id} ({cand['version']})")
                print(f"  vmlinuz:   "
                      f"{disc['vmlinuz_rel'].removeprefix('root/')}")
                print(f"  linux:     {manifest['linux_src']}")
                print(f"  linux-obj: {manifest['linux_obj']}")
                print(f"  debs:      {len(records)}, "
                      f"{total // (1024 * 1024)} MiB, "
                      f"{fixed} path-fixed files")
                return target_dir
            finally:
                if not installed and staging.exists():
                    shutil.rmtree(staging, ignore_errors=True)


register_adapter(UbuntuAdapter())


# Shared RPM repository metadata (repomd/primary) and Fedora adapter.
# The repomd/primary and RPM-EVR helpers are shared with the RHEL-family
# adapters.



def _pkg_evr(pkg):
    return str(pkg.get("EVR") or pkg.get("Version") or "")


def _pkg_arch(pkg):
    return str(pkg.get("Architecture") or pkg.get("arch") or "")


def rpm_pick_exact(recs, evr, allowed_arches=(None, "noarch")):
    allowed = set(allowed_arches) - {None}
    for rec in recs or []:
        if not isinstance(rec, dict):
            continue
        if allowed and _pkg_arch(rec) not in allowed:
            continue
        try:
            if rpm_evr_compare(_pkg_evr(rec), evr) == 0:
                return rec
        except ValueError:
            continue
    return None


def rpm_pick_newest(recs, allowed_arches=(None, "noarch")):
    allowed = set(allowed_arches) - {None}
    choices = []
    for rec in recs or []:
        if not isinstance(rec, dict):
            continue
        if allowed and _pkg_arch(rec) not in allowed:
            continue
        choices.append(rec)
    if not choices:
        return None
    try:
        choices.sort(key=functools.cmp_to_key(
            lambda a, b: -rpm_evr_compare(_pkg_evr(a), _pkg_evr(b))))
    except ValueError as e:
        fail(f"cannot sort RPM package versions: {e}")
    return choices[0]


def merge_repo_all_versions(repo_results, label):
    merged = {}
    for kind, all_packages, src in repo_results:
        if not src.get("available", True):
            continue
        base = src.get("repository")
        for name, recs in (all_packages or {}).items():
            bucket = merged.setdefault(name, [])
            for rec in recs or []:
                if not isinstance(rec, dict):
                    continue
                entry = dict(rec)
                entry["_repo_kind"] = kind
                entry["_repo_base"] = base
                repos = list(entry.get("_repos") or [])
                if kind not in repos:
                    repos.append(kind)
                entry["_repos"] = repos
                match = None
                for index, old in enumerate(bucket):
                    try:
                        if rpm_evr_compare(
                                _pkg_evr(entry), _pkg_evr(old)) == 0:
                            match = index
                            break
                    except ValueError:
                        continue
                if match is None:
                    bucket.append(entry)
                else:
                    old = bucket[match]
                    old_repos = list(old.get("_repos") or [])
                    for repo_kind in entry.get("_repos") or []:
                        if repo_kind not in old_repos:
                            old_repos.append(repo_kind)
                    old["_repos"] = old_repos
    for name, recs in merged.items():
        try:
            recs.sort(key=functools.cmp_to_key(
                lambda a, b: -rpm_evr_compare(_pkg_evr(a), _pkg_evr(b))))
        except ValueError as e:
            fail(f"cannot sort {label} package versions for {name}: {e}")
    return merged


def _xml_local_name(tag):
    if "}" in tag:
        return tag.rsplit("}", 1)[-1]
    return tag


def http_head_status(url, timeout=60, auth=None):
    if _is_file_url(url):
        path = _file_url_path(url)
        if path.is_file():
            return "ok", 200
        return "missing", 404
    req = urllib.request.Request(
        url, headers=http_request_headers(url, auth=auth), method="HEAD")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return "ok", getattr(r, "status", 200)
    except urllib.error.HTTPError as e:
        if e.code in (404, 410):
            return "missing", e.code
        return "http_error", e.code
    except urllib.error.URLError as e:
        return "error", str(e.reason)
    except Exception as e:
        return "error", str(e)


def parse_repomd_xml(raw):
    try:
        root = ET.fromstring(raw)
    except ET.ParseError as e:
        fail(f"invalid repomd.xml: {e}")
    doc = {"revision": None, "data": {}, "data_list": []}
    for child in root:
        name = _xml_local_name(child.tag)
        if name == "revision":
            doc["revision"] = (child.text or "").strip()
        elif name == "data":
            dtype = (child.get("type") or "").strip()
            entry = {"type": dtype}
            for sub in child:
                sname = _xml_local_name(sub.tag)
                text = (sub.text or "").strip()
                if sname in ("checksum", "open-checksum",
                             "header-checksum"):
                    key = sname.replace("-", "_")
                    entry[f"{key}_type"] = (
                        sub.get("type") or "").lower()
                    entry[key] = text.lower()
                elif sname == "location":
                    entry["href"] = sub.get("href")
                elif sname in ("size", "open-size", "timestamp"):
                    key = sname.replace("-", "_")
                    entry[key] = int(text) if text.isdigit() else text
                elif sname == "database_version":
                    entry["database_version"] = text
            if dtype:
                doc["data"][dtype] = entry
            doc["data_list"].append(entry)
    return doc


def _zstd_path():
    return shutil.which("zstd")


def metadata_compression(filename, raw=None):
    name = str(filename or "").lower()
    if name.endswith(".zst") or name.endswith(".zstd"):
        return "zstd"
    if name.endswith(".gz"):
        return "gzip"
    if name.endswith(".xz"):
        return "xz"
    if name.endswith(".bz2"):
        return "bzip2"
    if raw:
        if raw.startswith(b"\x28\xb5\x2f\xfd"):
            return "zstd"
        if raw.startswith(b"\x1f\x8b"):
            return "gzip"
        if raw.startswith(b"\xfd7zXZ\x00"):
            return "xz"
        if raw.startswith(b"BZh"):
            return "bzip2"
    return None


def _zstd_missing_error(url=None):
    target = url or "metadata"
    return (f"cannot decompress {target}: zstd not found; install the "
            f"'zstd' command-line tool")


def decompress_metadata_bytes(raw, filename, url=None):
    comp = metadata_compression(filename, raw)
    if comp is None:
        return raw
    if comp == "zstd":
        zstd = _zstd_path()
        if not zstd:
            fail(_zstd_missing_error(url or filename))
        try:
            p = subprocess.run(
                [zstd, "-dc"], input=raw, capture_output=True)
        except OSError as e:
            fail(f"cannot run zstd for {url or filename}: {e}")
        if p.returncode != 0:
            fail(f"zstd failed for {url or filename}: "
                 f"{p.stderr.decode(errors='replace').strip()}")
        return p.stdout
    try:
        if comp == "gzip":
            return gzip.decompress(raw)
        if comp == "xz":
            return lzma.decompress(raw)
        if comp == "bzip2":
            return bz2.decompress(raw)
    except Exception as e:
        fail(f"cannot decompress {url or filename}: {e}")
    fail(f"unsupported metadata compression '{comp}' for "
         f"{url or filename}")


def decompress_metadata_file(src, filename, dst, url=None):
    comp = metadata_compression(filename)
    if comp is None:
        try:
            with open(src, "rb") as fh:
                comp = metadata_compression(filename, fh.read(8))
        except OSError:
            comp = None
    h256 = hashlib.sha256()
    h512 = hashlib.sha512()
    total = 0

    def write_chunk(f, chunk):
        nonlocal total
        if not chunk:
            return
        f.write(chunk)
        h256.update(chunk)
        h512.update(chunk)
        total += len(chunk)

    proc = None
    try:
        with open(dst, "wb") as out:
            if comp is None:
                with open(src, "rb") as fh:
                    while True:
                        chunk = fh.read(1 << 20)
                        if not chunk:
                            break
                        write_chunk(out, chunk)
            elif comp == "zstd":
                zstd = _zstd_path()
                if not zstd:
                    fail(_zstd_missing_error(url or filename))
                try:
                    proc = subprocess.Popen(
                        [zstd, "-dc", str(src)],
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE)
                except OSError as e:
                    fail(f"cannot run zstd for {url or filename}: {e}")
                while True:
                    chunk = proc.stdout.read(1 << 20)
                    if not chunk:
                        break
                    write_chunk(out, chunk)
                err = proc.stderr.read()
                rc = proc.wait()
                proc = None
                if rc != 0:
                    fail(f"zstd failed for {url or filename}: "
                         f"{err.decode(errors='replace').strip()}")
            else:
                if comp == "gzip":
                    reader = gzip.open(src, "rb")
                elif comp == "xz":
                    reader = lzma.open(src, "rb")
                elif comp == "bzip2":
                    reader = bz2.open(src, "rb")
                else:
                    fail(f"unsupported metadata compression "
                         f"'{comp}' for {url or filename}")
                with reader:
                    while True:
                        chunk = reader.read(1 << 20)
                        if not chunk:
                            break
                        write_chunk(out, chunk)
    except HarnessError:
        if proc is not None and proc.poll() is None:
            proc.kill()
        Path(dst).unlink(missing_ok=True)
        raise
    except Exception as e:
        if proc is not None and proc.poll() is None:
            proc.kill()
        Path(dst).unlink(missing_ok=True)
        fail(f"cannot decompress {url or filename}: {e}")
    return {
        "compression": comp or "none",
        "sha256": h256.hexdigest(),
        "sha512": h512.hexdigest(),
        "size": total,
    }


def verify_digest_bytes(raw, ctype, expected, label, url=None,
                        expected_size=None):
    if expected_size not in (None, ""):
        try:
            want_size = int(expected_size)
        except (TypeError, ValueError):
            want_size = None
        if want_size is not None and len(raw) != want_size:
            fail(f"size mismatch for {url or label}: expected "
                 f"{want_size} got {len(raw)}")
    ctype = (ctype or "").strip().lower() or "sha256"
    if ctype not in ("sha256", "sha512"):
        fail(f"unsupported checksum type '{ctype}' for {url or label}")
    expected = (expected or "").strip().lower()
    if not expected:
        fail(f"missing {ctype.upper()} checksum for {url or label}")
    digest = hashlib.new(ctype, raw).hexdigest()
    if digest != expected:
        fail(f"{ctype.upper()} mismatch for {url or label}: expected "
             f"{expected} got {digest}")
    return digest


def parse_primary_xml(path, allowed_arches=None, name_filter=None,
                      all_versions=False):
    path = Path(path)
    allowed = set(allowed_arches) if allowed_arches else None
    packages = {}
    all_packages = {}

    def allowed_name(name):
        if name_filter is None:
            return True
        if callable(name_filter):
            return name_filter(name)
        return any(name == prefix or name.startswith(prefix + "-")
                   for prefix in name_filter)

    def parse_entry(el):
        fields = {}
        fmt = None
        for child in el:
            ln = _xml_local_name(child.tag)
            if ln == "name":
                fields["name"] = (child.text or "").strip()
            elif ln == "arch":
                fields["arch"] = (child.text or "").strip()
            elif ln == "version":
                fields["epoch"] = child.get("epoch") or "0"
                fields["ver"] = child.get("ver") or ""
                fields["rel"] = child.get("rel") or ""
            elif ln == "checksum":
                fields["cks_type"] = (
                    child.get("type") or "").lower()
                fields["cks"] = (child.text or "").strip().lower()
            elif ln == "size":
                fields["size_package"] = int_size(
                    child.get("package"))
                fields["size_installed"] = int_size(
                    child.get("installed"))
                fields["size_archive"] = int_size(
                    child.get("archive"))
            elif ln == "location":
                fields["href"] = child.get("href")
            elif ln == "format":
                fmt = child
            elif ln == "summary":
                fields["summary"] = (child.text or "").strip()
        name = fields.get("name")
        arch = fields.get("arch")
        if not name:
            return None
        if not allowed_name(name):
            return None
        if allowed is not None and arch not in allowed:
            return None
        if not fields.get("href") or not fields.get("ver") or \
                not fields.get("rel"):
            fail(f"invalid primary metadata entry for {name}: missing "
                 f"location/version/release")
        epoch_s = fields.get("epoch") or "0"
        if not epoch_s.isdigit():
            fail(f"invalid RPM epoch '{epoch_s}' for {name}")
        epoch_i = int(epoch_s)
        ver, rel = fields["ver"], fields["rel"]
        ctype = fields.get("cks_type") or ""
        cval = fields.get("cks")
        provides = []
        requires = []
        conflicts = []
        obsoletes = []
        provides_symbols = 0
        license_name = None
        if fmt is not None:
            for part in fmt:
                pln = _xml_local_name(part.tag)
                if pln == "license":
                    license_name = (part.text or "").strip()
                elif pln in ("provides", "requires", "conflicts",
                             "obsoletes"):
                    target = {"provides": provides,
                              "requires": requires,
                              "conflicts": conflicts,
                              "obsoletes": obsoletes}[pln]
                    for entry in part:
                        if _xml_local_name(entry.tag) != "entry":
                            continue
                        ename = entry.get("name")
                        if not ename:
                            continue
                        if pln == "provides" and \
                                ename.startswith(("kernel(", "kmod(")):
                            provides_symbols += 1
                            continue
                        item = {"name": ename}
                        for key in ("flags", "epoch", "ver", "rel",
                                    "pre"):
                            val = entry.get(key)
                            if val is not None:
                                item[key] = val
                        target.append(item)
        evr = f"{epoch_i}:{ver}-{rel}"
        display = (f"{ver}-{rel}" if epoch_i == 0
                   else f"{epoch_i}:{ver}-{rel}")
        rec = {
            "Package": name,
            "Version": display,
            "Epoch": epoch_i,
            "Ver": ver,
            "Rel": rel,
            "EVR": evr,
            "Architecture": arch,
            "Filename": fields["href"],
            "Location": fields["href"],
            "Size": fields.get("size_package", 0),
            "InstalledSize": fields.get("size_installed", 0),
            "ArchiveSize": fields.get("size_archive", 0),
            "ChecksumType": ctype,
            "Checksum": cval,
            "Summary": fields.get("summary"),
            "License": license_name,
            "Provides": provides,
            "ProvidesSymbolCount": provides_symbols,
            "Requires": requires,
            "Conflicts": conflicts,
            "Obsoletes": obsoletes,
        }
        if ctype == "sha256" and cval:
            rec["SHA256"] = cval
        return rec

    root = None
    try:
        for event, elem in ET.iterparse(
                str(path), events=("start", "end")):
            if event == "start":
                if root is None:
                    root = elem
                continue
            if _xml_local_name(elem.tag) != "package":
                continue
            try:
                rec = parse_entry(elem)
            finally:
                elem.clear()
                if root is not None:
                    root.clear()
            if rec is None:
                continue
            name = rec["Package"]
            if all_versions:
                all_packages.setdefault(name, []).append(rec)
                continue
            old = packages.get(name)
            if old is None or rpm_evr_compare(
                    rec["EVR"], old["EVR"]) > 0:
                packages[name] = rec
    except ET.ParseError as e:
        fail(f"invalid primary metadata XML {path}: {e}")
    if all_versions:
        for name, recs in all_packages.items():
            try:
                recs.sort(key=functools.cmp_to_key(
                    lambda a, b: -rpm_evr_compare(a["EVR"], b["EVR"])))
            except ValueError as e:
                fail(f"cannot sort RPM versions for {name}: {e}")
        return all_packages
    return packages


def _fedora_keyring_path():
    env = os.environ.get("FEDORA_GPG_KEYRING")
    candidates = []
    if env:
        candidates.append(Path(env))
    candidates.extend([
        Path("/usr/share/keyrings/fedora-archive-keyring.gpg"),
        Path("/usr/share/keyrings/fedora.gpg"),
    ])
    for path in candidates:
        if path.is_file():
            return path
    return None


def _repomd_key_cache_path(key_cache_dir, key_url):
    path = urllib.parse.urlsplit(str(key_url)).path
    name = Path(path).name or "key.asc"
    name = re.sub(r"[^A-Za-z0-9_.+-]+", "_", name)
    return Path(key_cache_dir) / name


def _fetch_repomd_key(key_url, auth=None, key_cache_dir=None):
    if _is_file_url(key_url):
        path = _file_url_path(key_url)
        if path.is_file():
            try:
                return path.read_bytes(), None
            except OSError as e:
                return None, f"cannot read {key_url}: {e}"
        return None, f"cannot fetch {key_url}: file not found"
    cache_path = None
    if key_cache_dir is not None:
        cache_path = _repomd_key_cache_path(key_cache_dir, key_url)
        if cache_path.is_file():
            try:
                return cache_path.read_bytes(), None
            except OSError as e:
                return None, f"cannot read cached key {cache_path}: {e}"
    try:
        raw = http_get_bytes(key_url, auth=auth)
    except HarnessError as e:
        return None, str(e)
    if cache_path is not None:
        try:
            atomic_write_bytes(cache_path, raw)
        except OSError:
            pass
    return raw, None


def _gpgv_verify_repomd(raw_repomd, sig_bytes, key_bytes):
    gpgv = shutil.which("gpgv")
    if not gpgv:
        return None, "gpgv not found"
    with tempfile.TemporaryDirectory(prefix="rpmsig-gpg-") as td:
        td = Path(td)
        data_path = td / "repomd.xml"
        sig_path = td / "repomd.xml.asc"
        keyring_path = td / "keyring.gpg"
        data_path.write_bytes(raw_repomd)
        sig_path.write_bytes(sig_bytes)
        if key_bytes.lstrip().startswith(b"-----BEGIN PGP"):
            gpg = shutil.which("gpg")
            if not gpg:
                return None, "gpg not found for key dearmor"
            key_src = td / "key.asc"
            key_src.write_bytes(key_bytes)
            try:
                r = subprocess.run(
                    [gpg, "--dearmor", "--yes", "-o",
                     str(keyring_path), str(key_src)],
                    capture_output=True, text=True)
            except OSError as e:
                return None, f"gpg dearmor failed: {e}"
            if r.returncode != 0 or not keyring_path.exists():
                detail = (r.stderr or r.stdout or "").strip()
                lines = detail.splitlines()
                return False, (lines[-1] if lines else
                               f"gpg dearmor exit {r.returncode}")
        else:
            keyring_path.write_bytes(key_bytes)
        try:
            p = subprocess.run(
                [gpgv, "--keyring", str(keyring_path), str(sig_path),
                 str(data_path)], capture_output=True, text=True)
        except OSError as e:
            return None, f"gpgv failed to run: {e}"
    if p.returncode == 0:
        return True, "gpgv verified repomd.xml"
    lines = (p.stderr or p.stdout or "").strip().splitlines()
    return False, (lines[-1] if lines else f"gpgv exit {p.returncode}")


def probe_repomd_signature(repomd_url, raw_repomd, keyring=None,
                           key_urls=(), auth=None, key_cache_dir=None,
                           label="Fedora"):
    sig_url = repomd_url + ".asc"
    provided_key_urls = [str(u) for u in (key_urls or ()) if u]

    def result(status, method, reason, asc_present=None):
        out = {
            "asc_url": sig_url, "asc_present": asc_present,
            "status": status, "method": method, "reason": reason,
        }
        if provided_key_urls:
            out["key_urls"] = provided_key_urls
        return out

    try:
        sig_bytes, code = http_get_optional(sig_url, auth=auth)
    except HarnessError as e:
        return result("unverified", "gpgv",
                      f"cannot fetch {sig_url}: {e}")
    if sig_bytes is None:
        return result("unavailable", None,
                      f"repomd.xml.asc not published (HTTP {code})",
                      asc_present=False)
    key_attempts = []
    errors = []
    if keyring is not None:
        kr_path = Path(keyring)
        if kr_path.is_file():
            try:
                key_attempts.append(
                    ("keyring", str(kr_path), kr_path.read_bytes()))
            except OSError as e:
                errors.append(f"cannot read keyring {kr_path}: {e}")
        else:
            errors.append(f"keyring {keyring} not found")
    if keyring is None and not provided_key_urls:
        if label == "Fedora":
            kr = _fedora_keyring_path()
            if kr is not None:
                key_attempts.append(
                    ("keyring", str(kr), kr.read_bytes()))
            else:
                return result("unverified", "gpgv",
                              "no Fedora keyring installed",
                              asc_present=True)
        else:
            return result("unverified", "gpgv",
                          f"no {label} keyring installed",
                          asc_present=True)
    for key_url in provided_key_urls:
        raw_key, err = _fetch_repomd_key(
            key_url, auth=auth, key_cache_dir=key_cache_dir)
        if raw_key is None:
            errors.append(err or f"cannot fetch {key_url}")
        else:
            key_attempts.append(("key_url", key_url, raw_key))
    if not key_attempts:
        reason = "; ".join(errors) if errors else \
            f"no {label} keyring installed"
        return result("unverified", "gpgv", reason, asc_present=True)
    missing_tool = None
    last_failure = None
    for kind, source, key_bytes in key_attempts:
        ok, reason = _gpgv_verify_repomd(
            raw_repomd, sig_bytes, key_bytes)
        if ok:
            out = result("verified", "gpgv",
                         "gpgv verified repomd.xml", asc_present=True)
            if kind == "key_url":
                out["key_url_used"] = source
            else:
                out["keyring_used"] = source
            return out
        if ok is None:
            missing_tool = reason
            continue
        last_failure = reason
    if last_failure is not None:
        return result("failed", "gpgv", last_failure, asc_present=True)
    return result("unverified", "gpgv",
                  missing_tool or "signature verification unavailable",
                  asc_present=True)


def rpm_package_signature(rpm_path):
    info = {
        "status": "unverified",
        "method": "rpm",
        "key_id": None,
        "digests_ok": None,
        "reason": None,
    }
    rpm = shutil.which("rpm")
    if not rpm:
        info["reason"] = "rpm tool not found"
        return info
    try:
        p = subprocess.run(
            [rpm, "-qp", "--qf", "%{RSAHEADER:pgpsig}\\n",
             str(rpm_path)], capture_output=True, text=True)
        text = (p.stdout or "") + "\n" + (p.stderr or "")
        m = re.search(r"[Kk]ey ID ([0-9a-fA-F]+)", text)
        if m:
            info["key_id"] = m.group(1).lower()
        header = (p.stdout or "").strip()
        if header:
            info["signature_header"] = header
    except OSError as e:
        info["reason"] = f"rpm query failed: {e}"
    with tempfile.TemporaryDirectory(prefix="rpm-check-") as td:
        try:
            p = subprocess.run(
                [rpm, "--dbpath", td, "--checksig", "-v",
                 str(rpm_path)], capture_output=True, text=True)
        except OSError as e:
            info["reason"] = f"rpm checksig failed: {e}"
            return info
    out = (p.stdout or "") + "\n" + (p.stderr or "")
    details = [ln.strip() for ln in out.splitlines()
               if ln.strip() and str(rpm_path) not in ln]
    info["detail"] = details
    digests_ok = any("digest:" in ln and " OK" in ln for ln in details)
    info["digests_ok"] = digests_ok
    sig_lines = [ln for ln in details
                 if "signature" in ln.lower()]
    if any(": OK" in ln for ln in sig_lines) and p.returncode == 0:
        info["status"] = "verified"
        info["reason"] = "rpm checksig verified signature and digests"
    elif any("NOKEY" in ln for ln in details):
        info["status"] = "unverified"
        info["reason"] = (
            "RPM signing key not available (NOKEY); digests verified"
            if digests_ok else
            "RPM signing key not available (NOKEY)")
    elif p.returncode != 0:
        info["status"] = "failed"
        info["reason"] = "rpm checksig reported failure"
    else:
        info["status"] = "unverified"
        info["reason"] = "no signature verification result"
    return info


def load_repomd_repository(data_dir, repo_base, cache_dir, repo_arch,
                           lock_name, refresh=False, required=False,
                           name_filter=("kernel",), signature_probe=True,
                           label=None, auth=None,
                           signature_key_urls=(),
                           signature_keyring=None,
                           signature_key_cache_dir=None,
                           signature_label=None,
                           include_all_versions=False):
    data_dir = Path(data_dir)
    cache_dir = Path(cache_dir)
    index_file = cache_dir / "index.json"
    label = label or repo_base

    def read_cached():
        if not file_is_fresh(index_file):
            return None
        try:
            obj = json.loads(index_file.read_text())
        except (OSError, ValueError):
            return None
        packages = obj.get("packages")
        src = obj.get("source")
        if not isinstance(packages, dict) or not isinstance(src, dict):
            return None
        if not include_all_versions:
            return packages, src
        pv = obj.get("package_versions")
        if isinstance(pv, dict) and pv:
            all_packages = {}
            for name, recs in pv.items():
                if not isinstance(recs, list):
                    continue
                clean = [r for r in recs if isinstance(r, dict)]
                if clean:
                    all_packages[name] = clean
            if all_packages:
                return packages, src, all_packages
        return packages, src, {name: [pkg] for name, pkg in packages.items()}

    if not refresh:
        cached = read_cached()
        if cached is not None:
            return cached
    with FileLock(data_dir, lock_name):
        if not refresh:
            cached = read_cached()
            if cached is not None:
                return cached
        repomd_url = join_url(repo_base, "repodata/repomd.xml")
        print(f"fetching {repomd_url} ...", file=sys.stderr)
        raw_repomd, code = http_get_optional(repomd_url, auth=auth)
        fetched = int(time.time())
        if raw_repomd is None:
            if required:
                fail(f"cannot fetch repository metadata {repomd_url}: "
                     f"HTTP {code} ({label})")
            source = {
                "available": False,
                "type": "repomd",
                "repository": repo_base,
                "repomd_url": repomd_url,
                "error": f"cannot fetch {repomd_url}: HTTP {code}",
                "metadata_fetched": fetched,
                "metadata_fetched_at": iso_time(fetched),
            }
            if include_all_versions:
                atomic_write_json(index_file, {
                    "schema": 1, "repo_base": repo_base,
                    "repo_arch": repo_arch, "fetched": fetched,
                    "source": source, "packages": {},
                    "package_versions": {},
                })
                return {}, source, {}
            atomic_write_json(index_file, {
                "schema": 1, "repo_base": repo_base,
                "repo_arch": repo_arch, "fetched": fetched,
                "source": source, "packages": {},
            })
            return {}, source
        doc = parse_repomd_xml(raw_repomd)
        primary = doc.get("data", {}).get("primary")
        if not primary or not primary.get("href"):
            fail(f"{repomd_url} does not advertise primary metadata")
        href = primary["href"]
        primary_url = join_url(repo_base, href)
        filename = Path(href).name
        print(f"fetching {primary_url} ...", file=sys.stderr)
        raw_primary = http_get_bytes(primary_url, auth=auth)
        ctype = primary.get("checksum_type") or ""
        expected = primary.get("checksum")
        if not ctype or not expected:
            fail(f"repomd primary metadata for {repo_base} lacks "
                 f"checksum type/value")
        verify_digest_bytes(
            raw_primary, ctype, expected,
            f"primary metadata {href}", primary_url, primary.get("size"))
        cache_dir.mkdir(parents=True, exist_ok=True)
        raw_primary_path = cache_dir / filename
        raw_tmp = cache_dir / f".{filename}.part.{os.getpid()}"
        tmp_open = cache_dir / f".{filename}.open.{os.getpid()}"
        try:
            raw_tmp.write_bytes(raw_primary)
            hashes = decompress_metadata_file(
                raw_tmp, filename, tmp_open, url=primary_url)
            open_type = primary.get("open_checksum_type") or ""
            open_expected = primary.get("open_checksum")
            open_verified = False
            if open_expected:
                if not open_type:
                    fail(f"repomd primary open-checksum for {repo_base} "
                         f"has no checksum type")
                if open_type not in ("sha256", "sha512"):
                    fail(f"unsupported open-checksum type '{open_type}' "
                         f"for {primary_url}")
                open_size = primary.get("open_size")
                if open_size not in (None, "") and \
                        hashes["size"] != int_size(open_size):
                    fail(f"open-size mismatch for {primary_url}: "
                         f"expected {open_size} got {hashes['size']}")
                actual_open = hashes[open_type]
                if actual_open != str(open_expected).lower():
                    fail(f"{open_type.upper()} open-checksum mismatch for "
                         f"{primary_url}: expected {open_expected} "
                         f"got {actual_open}")
                open_verified = True
            if include_all_versions:
                all_packages = parse_primary_xml(
                    tmp_open, allowed_arches=(repo_arch,),
                    name_filter=name_filter, all_versions=True)
                packages = {}
                for pkg_name, recs in all_packages.items():
                    if recs:
                        packages[pkg_name] = recs[0]
            else:
                all_packages = None
                packages = parse_primary_xml(
                    tmp_open, allowed_arches=(repo_arch,),
                    name_filter=name_filter)
            sig = (probe_repomd_signature(
                repomd_url, raw_repomd, keyring=signature_keyring,
                key_urls=signature_key_urls, auth=auth,
                key_cache_dir=signature_key_cache_dir,
                label=signature_label or "Fedora")
                if signature_probe else None)
            atomic_write_bytes(cache_dir / "repomd.xml", raw_repomd)
            atomic_write_bytes(raw_primary_path, raw_primary)
            for old in list(cache_dir.iterdir()):
                if old.name in (filename, "index.json", "repomd.xml"):
                    continue
                if "-primary.xml." in old.name or old.name.endswith(
                        (".xml.zst", ".xml.gz", ".xml.xz")):
                    old.unlink(missing_ok=True)
            source = {
                "available": True,
                "type": "repomd",
                "repository": repo_base,
                "repomd_url": repomd_url,
                "repomd_sha256": hashlib.sha256(raw_repomd).hexdigest(),
                "repomd_size": len(raw_repomd),
                "revision": doc.get("revision"),
                "primary_url": primary_url,
                "primary_href": href,
                "primary_format": hashes["compression"],
                "primary_checksum_type": ctype,
                "primary_checksum": expected,
                "primary_checksum_verified": True,
                "primary_sha256": hashlib.sha256(raw_primary).hexdigest(),
                "primary_size": len(raw_primary),
                "primary_open_checksum_type": open_type or None,
                "primary_open_checksum": open_expected,
                "primary_open_checksum_verified": open_verified,
                "primary_open_sha256": hashes["sha256"],
                "primary_open_sha512": hashes["sha512"],
                "primary_open_size": hashes["size"],
                "metadata_fetched": fetched,
                "metadata_fetched_at": iso_time(fetched),
                "signature": sig,
            }
            cached_obj = {
                "schema": 1, "repo_base": repo_base,
                "repo_arch": repo_arch, "fetched": fetched,
                "source": source, "packages": packages,
            }
            if include_all_versions:
                cached_obj["package_versions"] = all_packages
            atomic_write_json(index_file, cached_obj)
            if include_all_versions:
                return packages, source, all_packages
            return packages, source
        finally:
            raw_tmp.unlink(missing_ok=True)
            tmp_open.unlink(missing_ok=True)


def _elf_machine_bytes(data):
    if len(data) < 20 or data[:4] != b"\x7fELF":
        return None
    ei_class = data[4]
    ei_data = data[5]
    if ei_data not in (1, 2):
        return None
    endian = "<" if ei_data == 1 else ">"
    machine = struct.unpack_from(endian + "H", data, 18)[0]
    if machine == 62:
        return "x86_64" if ei_data == 1 else "x86_64-be"
    if machine == 183:
        return "aarch64" if ei_data == 1 else "aarch64-be"
    if machine == 3:
        return "i386" if ei_data == 1 else "i386-be"
    if machine == 40:
        if ei_data != 1:
            return "arm-be"
        if len(data) >= 40:
            e_flags = struct.unpack_from(endian + "I", data, 36)[0]
            eabi = e_flags & 0xff000000
            if eabi and eabi < 0x04000000:
                return "arm-eabi-old"
        return "armhf"
    if machine == 243:
        if ei_data != 1:
            return "riscv-be"
        return "riscv64" if ei_class == 2 else "riscv32"
    if machine == 21:
        return "ppc64le" if ei_data == 1 else "ppc64"
    if machine == 22:
        return "s390x" if ei_data == 2 else "s390x-le"
    return f"elf-{machine}"


def _elf_machine(path):
    try:
        with open(path, "rb") as f:
            data = f.read(64)
    except OSError:
        return None
    return _elf_machine_bytes(data)


def _detect_vmlinuz_format_bytes(data):
    fmt = "unknown"
    if data[:4] == b"\x7fELF":
        fmt = "elf-" + (_elf_machine_bytes(data) or "unknown")
    elif len(data) >= 0x206 and data[0x202:0x206] == b"HdrS":
        fmt = "bzImage"
    elif len(data) >= 0x28 and data[0x24:0x28] == b"\x18\x28\x6f\x01":
        fmt = "arm-zImage"
    elif data[:2] == b"MZ":
        if b"zimg" in data[:256]:
            fmt = "efi-zboot"
        elif data[0x38:0x3c] == b"RSC\x05" or \
                data[0x30:0x38].startswith(b"RISCV"):
            fmt = "pe-riscv64"
        else:
            fmt = "efi-pe"
    elif data[:2] == b"\x00\x08":
        fmt = "s390-image"
    elif data[:2] == b"\x1f\x8b":
        fmt = "gzip"
    elif data[:4] == b"\xfd7zXZ\x00":
        fmt = "xz"
    elif data[:4] == b"\x28\xb5\x2f\xfd":
        fmt = "zstd"
    elif len(data) >= 0x3c and data[0x38:0x3c] == b"ARMd":
        fmt = "arm64-image"
    return fmt


def detect_vmlinuz_format(path):
    path = Path(path)
    try:
        data = path.read_bytes()[:1024]
        size = path.stat().st_size
    except OSError:
        return {"format": "unreadable", "magic_hex": None,
                "size": None}
    return {"format": _detect_vmlinuz_format_bytes(data),
            "magic_hex": data[:8].hex(), "size": size}

def discover_rpm_artifacts(root, staging, arch, kernel_release_hint=None,
                           label=None):
    root = Path(root)
    staging = Path(staging)
    arch = canonical_arch(arch)
    notes = []
    desc = label or kernel_release_hint or arch

    def rel_of(path):
        if path is None:
            return None
        try:
            return Path(path).relative_to(staging).as_posix()
        except ValueError:
            return str(path)

    def first_existing(paths):
        for path in paths:
            if path is not None and (path.exists() or path.is_symlink()):
                return path
        return None

    vmlinuz_paths = []
    for base in (root / "lib/modules", root / "usr/lib/modules"):
        if not base.is_dir():
            continue
        for moddir in sorted(base.iterdir()):
            if not moddir.is_dir():
                continue
            for name in ("vmlinuz", "vmlinux", "Image"):
                path = moddir / name
                if path.is_file() or path.is_symlink():
                    vmlinuz_paths.append(path)
    boot = root / "boot"
    if boot.is_dir():
        for pattern in ("vmlinuz-*", "vmlinux-*", "Image-*"):
            vmlinuz_paths.extend(sorted(
                p for p in boot.glob(pattern)
                if p.is_file() or p.is_symlink()))
    if not vmlinuz_paths:
        fail(f"no kernel image (vmlinuz/vmlinux) found in extracted RPM "
             f"payload for {desc} "
             f"(expected /lib/modules/<release>/vmlinuz)")
    hint = kernel_release_hint
    vmlinuz = _choose_kernel_file(vmlinuz_paths, hint)
    kernel_release = None
    for prefix in ("vmlinuz-", "vmlinux-", "Image-"):
        if vmlinuz.name.startswith(prefix):
            kernel_release = vmlinuz.name[len(prefix):]
            break
    if kernel_release is None and vmlinuz.name in (
            "vmlinuz", "vmlinux", "Image"):
        kernel_release = vmlinuz.parent.name
    if not kernel_release:
        kernel_release = hint or desc
    if hint and kernel_release != hint:
        notes.append(f"vmlinuz path implies kernel release "
                     f"{kernel_release}, metadata hint {hint}")
    staging_link = staging / "vmlinuz"
    if staging_link.exists() or staging_link.is_symlink():
        staging_link.unlink()
    staging_link.symlink_to(os.path.relpath(vmlinuz, staging))

    devel_tree = None
    devel_candidates = []
    src_kernels = root / "usr/src/kernels"
    if src_kernels.is_dir():
        devel_candidates.extend(sorted(
            d for d in src_kernels.iterdir()
            if d.is_dir() and not d.is_symlink()))
    usr_src = root / "usr/src"
    if usr_src.is_dir():
        for d in sorted(usr_src.iterdir()):
            if d.is_dir() and d not in devel_candidates:
                devel_candidates.append(d)
    for d in devel_candidates:
        if d.name == kernel_release:
            devel_tree = d
            break
    if devel_tree is None:
        for d in devel_candidates:
            if (d / ".config").exists() or \
                    (d / "Module.symvers").exists() or \
                    (d / "Makefile").exists():
                devel_tree = d
                break
    if devel_tree is None:
        found = [d.name for d in devel_candidates]
        fail(f"missing kernel-devel tree for {desc}: expected "
             f"/usr/src/kernels/{kernel_release} (found: "
             f"{', '.join(found) or 'none'})")
    if devel_tree.name != kernel_release:
        notes.append(f"kernel-devel tree {devel_tree.name} does not match "
                     f"kernel release {kernel_release}")

    module_tree = None
    for base in (root / "lib/modules", root / "usr/lib/modules"):
        exact = base / kernel_release
        if exact.is_dir():
            module_tree = exact
            break
    if module_tree is None:
        for base in (root / "lib/modules", root / "usr/lib/modules"):
            if not base.is_dir():
                continue
            dirs = sorted(d for d in base.iterdir() if d.is_dir())
            if dirs:
                module_tree = dirs[0]
                break

    config = first_existing([
        devel_tree / ".config",
        (module_tree / "config") if module_tree else None,
    ])
    if config is None:
        boot_cfgs = []
        for base in (root / "boot", module_tree):
            if base is not None and base.is_dir():
                boot_cfgs.extend(sorted(
                    p for p in base.glob("config*")
                    if p.is_file() or p.is_symlink()))
        if boot_cfgs:
            hinted = [p for p in boot_cfgs if kernel_release in p.name]
            config = hinted[0] if hinted else boot_cfgs[0]
    if config is None:
        fail(f"missing kernel config for {desc} in extracted packages")
    config_source = config
    obj_config = devel_tree / ".config"
    if config != obj_config:
        data = config.read_bytes()
        if config.name.endswith(".gz"):
            try:
                data = gzip.decompress(data)
            except OSError as e:
                fail(f"cannot decompress config {config}: {e}")
        obj_config.parent.mkdir(parents=True, exist_ok=True)
        obj_config.write_bytes(data)
        notes.append(f"generated .config from "
                     f"{config.relative_to(root)}")
        config = obj_config

    symvers = first_existing([
        devel_tree / "Module.symvers",
        (module_tree / "Module.symvers") if module_tree else None,
    ])
    if symvers is None and module_tree is not None:
        for name in ("symvers.xz", "symvers.gz", "symvers.zst"):
            src = module_tree / name
            if not src.is_file():
                continue
            data = decompress_metadata_bytes(
                src.read_bytes(), name, url=str(src))
            dst = devel_tree / "Module.symvers"
            dst.write_bytes(data)
            notes.append(f"decompressed Module.symvers from "
                         f"{src.relative_to(root)}")
            symvers = dst
            break
    if symvers is None:
        for base in (devel_tree, module_tree):
            if base is not None and base.is_dir():
                found = sorted(base.rglob("Module.symvers"))
                if found:
                    symvers = found[0]
                    break
    if symvers is None:
        fail(f"missing Module.symvers for {desc} in extracted packages")

    system_map = None
    for base in (devel_tree, module_tree, root / "boot"):
        if base is None or not base.is_dir():
            continue
        cands = sorted(p for p in base.glob("System.map*")
                       if p.is_file() or p.is_symlink())
        if cands:
            hinted = [p for p in cands if kernel_release in p.name]
            system_map = hinted[0] if hinted else cands[0]
            break
    system_map_placeholder = False
    if system_map is not None:
        try:
            if system_map.stat().st_size < 1024:
                data = system_map.read_bytes()
                system_map_placeholder = (
                    b"System.map" in data or b"-dbg" in data or
                    b"linux-image" in data)
        except OSError:
            pass

    vmlinux = None
    for name in ("vmlinux", "vmlinux.no-btf"):
        path = devel_tree / name
        if path.exists() or path.is_symlink():
            vmlinux = path
            break
    if vmlinux is None:
        for base in (module_tree, root / "boot"):
            if base is None or not base.is_dir():
                continue
            for name in ("vmlinux", "vmlinux.no-btf"):
                path = base / name
                if path.exists() or path.is_symlink():
                    vmlinux = path
                    break
            if vmlinux is not None:
                break
    btf_present = False
    if vmlinux is not None:
        try:
            btf_present = b".BTF" in vmlinux.read_bytes()
        except OSError:
            pass

    dtb_dir = None
    dtb_count = 0
    if module_tree is not None and (module_tree / "dtb").is_dir():
        dtb_dir = module_tree / "dtb"
        dtb_count = sum(
            1 for p in dtb_dir.rglob("*")
            if p.is_file() and p.name.endswith((".dtb", ".dtbo")))

    tool_rel_paths = (
        "scripts/basic/fixdep",
        "scripts/basic/bin2c",
        "scripts/kconfig/conf",
        "scripts/mod/modpost",
        "scripts/kallsyms",
        "tools/objtool/objtool",
    )
    tools = []
    machines = set()
    for rel in tool_rel_paths:
        path = devel_tree / rel
        if path.is_file():
            machine = _elf_machine(path)
            tools.append({"path": rel, "elf_machine": machine})
            if machine:
                machines.add(machine)
    devel_tools = {
        "tools": tools,
        "elf_machines": sorted(machines),
        "note": "target-arch prebuilt kernel tools recorded; not executed",
    }

    headers_userspace = root / "usr/include"
    links_created = ensure_module_links(root, devel_tree, devel_tree)
    kbuild = devel_tree / "scripts"
    return {
        "kernel_release": kernel_release,
        "vmlinuz_path": vmlinuz,
        "vmlinuz_rel": rel_of(vmlinuz),
        "vmlinuz_format": detect_vmlinuz_format(vmlinuz),
        "root_path": root,
        "root_rel": "root",
        "devel_tree_path": devel_tree,
        "devel_tree_rel": rel_of(devel_tree),
        "linux_src_path": devel_tree,
        "linux_obj_path": devel_tree,
        "linux_src_rel": rel_of(devel_tree),
        "linux_obj_rel": rel_of(devel_tree),
        "headers_common_path": None,
        "headers_common_rel": None,
        "headers_arch_path": devel_tree,
        "headers_arch_rel": rel_of(devel_tree),
        "headers_userspace_path": (headers_userspace
                                   if headers_userspace.is_dir() else None),
        "headers_userspace_rel": (rel_of(headers_userspace)
                                  if headers_userspace.is_dir() else None),
        "kbuild_path": (kbuild if kbuild.is_dir() else None),
        "kbuild_rel": (rel_of(kbuild) if kbuild.is_dir() else None),
        "compiler_path": None,
        "compiler_rel": None,
        "module_tree_path": module_tree,
        "module_tree_rel": rel_of(module_tree),
        "module_tree_present": bool(
            module_tree is not None and dir_has_modules(module_tree)),
        "config_path": config,
        "config_rel": rel_of(config),
        "config_source_path": config_source,
        "config_source_rel": rel_of(config_source),
        "module_symvers_path": symvers,
        "module_symvers_rel": rel_of(symvers),
        "system_map_path": system_map,
        "system_map_rel": rel_of(system_map),
        "system_map_placeholder": system_map_placeholder,
        "vmlinux_path": vmlinux,
        "vmlinux_rel": rel_of(vmlinux),
        "btf_present": btf_present,
        "dtb_path": dtb_dir,
        "dtb_rel": rel_of(dtb_dir),
        "dtb_count": dtb_count,
        "devel_tools": devel_tools,
        "links_created": links_created,
        "notes": notes,
    }


def build_fedora_manifest(cand, target_id, final_dir, staging, records,
                          fixed_info, sym_notes, disc, artifact_hashes,
                          module_info, meta, fetched=None,
                          extracted_at=None, distro="fedora",
                          repository_root=FEDORA_REPO_ROOT,
                          extra_notes=(), extra_fields=None):
    final_dir = Path(final_dir)
    fetched = int(fetched if fetched is not None else time.time())
    if extracted_at is None:
        extracted_at = fetched
    extracted_at = int(extracted_at)
    module_records = list((module_info or {}).get("packages") or [])
    primary_module = ((module_info or {}).get("modules_core") or
                      (module_info or {}).get("primary"))
    source_meta = {}
    if isinstance(meta, dict) and isinstance(meta.get("source"), dict):
        source_meta = meta["source"]
    artifacts = {
        "vmlinuz": disc["vmlinuz_rel"],
        "vmlinuz_link": "vmlinuz",
        "root": "root",
        "linux_src": disc["linux_src_rel"],
        "linux_obj": disc["linux_obj_rel"],
        "headers_kernel_devel": disc["headers_arch_rel"],
        "headers_kbuild_scripts": disc.get("kbuild_rel"),
        "headers_userspace": disc.get("headers_userspace_rel"),
        "module_tree": disc.get("module_tree_rel"),
        "module_tree_present": bool(disc.get("module_tree_present")),
        "modules_metadata_only": True,
        "config": disc.get("config_rel"),
        "config_source": disc.get("config_source_rel"),
        "module_symvers": disc.get("module_symvers_rel"),
        "system_map": disc.get("system_map_rel"),
        "system_map_present": bool(disc.get("system_map_rel")),
        "system_map_placeholder": bool(disc.get("system_map_placeholder")),
        "vmlinux": disc.get("vmlinux_rel"),
        "btf": bool(disc.get("btf_present")),
        "vmlinuz_format": disc.get("vmlinuz_format"),
        "arm64_dtb": disc.get("dtb_rel"),
        "arm64_dtb_count": disc.get("dtb_count", 0),
        "devel_tools": disc.get("devel_tools"),
    }
    hashes = dict(artifact_hashes or {})
    userspace = disc.get("headers_userspace_path")
    if userspace is not None and Path(userspace).is_dir():
        hashes["headers_userspace_digest"] = tree_digest(Path(userspace))
    source = {
        "type": "repomd",
        "repository": source_meta.get("repository") or repository_root,
        "release": cand.get("release"),
        "stream": cand.get("stream"),
        "arch": cand.get("arch"),
        "repo_arch": cand.get("repo_arch"),
        "repos": source_meta.get("repos") or [],
        "index_urls": source_meta.get("index_urls") or [],
        "metadata_fetched": source_meta.get("metadata_fetched"),
        "metadata_fetched_at": source_meta.get("metadata_fetched_at"),
        "signature": source_meta.get("signature") or "unverified",
        "signature_details": source_meta.get("signature_details"),
        "packages": records,
        "module_packages": module_records,
        "module_package": primary_module,
    }
    for key in ("major", "package_variant", "repo_names", "repo_urls",
                "repo_root"):
        if key in source_meta:
            source[key] = source_meta[key]
    pkg_sigs = []
    for rec in records:
        sig = rec.get("signature")
        if isinstance(sig, dict) and sig.get("status"):
            pkg_sigs.append({
                "name": rec.get("name"),
                "status": sig.get("status"),
                "key_id": sig.get("key_id"),
                "reason": sig.get("reason"),
            })
    sig_details = dict(source.get("signature_details") or {})
    sig_details["packages"] = pkg_sigs
    if source.get("signature") == "unverified" and pkg_sigs and \
            all(entry["status"] == "unverified"
                for entry in pkg_sigs):
        sig_details.setdefault(
            "summary",
            "metadata checksums verified; GPG/RPM key verification "
            "unavailable (status recorded as unverified)")
    source["signature_details"] = sig_details
    fixed_count = (fixed_info.get("count", 0)
                   if isinstance(fixed_info, dict)
                   else int(fixed_info or 0))
    rewritten = (fixed_info.get("files", [])
                 if isinstance(fixed_info, dict) else [])
    sym_fixed = (sym_notes.get("fixed", [])
                 if isinstance(sym_notes, dict) else [])
    sym_unresolved = (sym_notes.get("unresolved", [])
                      if isinstance(sym_notes, dict) else [])
    normalization_notes = list(disc.get("notes") or [])
    normalization_notes.extend(extra_notes or ())
    normalization_notes.extend([
        "RPM ghost entries (for example /boot/*) are not payload files "
        "and are not extracted",
        "kernel-devel prebuilt tools are target-arch and were not run",
        "module packages are recorded as metadata only for later boot "
        "closure",
    ])
    if not disc.get("vmlinux_rel"):
        normalization_notes.append(
            "no standalone vmlinux/BTF file shipped in kernel-core or "
            "kernel-devel; vmlinux.h is a BPF C header")
    manifest = {
        "schema": MANIFEST_SCHEMA,
        "id": target_id,
        "canonical_id": cand.get("id"),
        "legacy_ids": list(cand.get("legacy_ids") or []),
        "distro": distro,
        "release": cand.get("release"),
        "stream": cand.get("stream"),
        "arch": cand.get("arch"),
        "distro_arch": cand.get("distro_arch") or cand.get("arch"),
        "repo_arch": cand.get("repo_arch") or cand.get("arch"),
        "identity": [
            distro, cand.get("release"), cand.get("stream"),
            cand.get("flavor") or "generic", cand.get("arch"),
        ],
        "suite": cand.get("suite"),
        "suffix": cand.get("suffix"),
        "version": cand.get("version"),
        "meta_version": cand.get("meta_version"),
        "kernel_release": disc.get("kernel_release"),
        "flavor": cand.get("flavor") or "generic",
        "headers_version": cand.get("headers_evr"),
        "devel_version": cand.get("devel_evr"),
        "devel_matched_version": cand.get("devel_matched_evr"),
        "vmlinuz": str(final_dir / "vmlinuz"),
        "root": str(final_dir / "root"),
        "linux_src": str(final_dir / artifacts["linux_src"]),
        "linux_obj": str(final_dir / artifacts["linux_obj"]),
        "packages": records,
        "fixed_files": fixed_count,
        "fetched": fetched,
        "source": source,
        "artifacts": artifacts,
        "artifact_hashes": hashes,
        "normalization": {
            "fixed_files": fixed_count,
            "rewritten_files": rewritten,
            "symlinks_normalized": sym_fixed,
            "symlinks_created": disc.get("links_created", []),
            "unresolved_symlinks": sym_unresolved,
            "notes": normalization_notes,
        },
        "timestamps": {
            "fetched_at": fetched,
            "extracted_at": extracted_at,
            "fetched_at_iso": iso_time(fetched),
            "extracted_at_iso": iso_time(extracted_at),
        },
        "fetched_at": fetched,
        "extracted_at": extracted_at,
        "module_packages": module_records,
    }
    if primary_module is not None:
        manifest["module_package"] = primary_module
    if extra_fields:
        manifest.update(extra_fields)
    return manifest


def fedora_repo_base(release, kind, repo_arch):
    root = FEDORA_REPO_ROOT.rstrip("/")
    if kind == "ga":
        return f"{root}/releases/{release}/Everything/{repo_arch}/os"
    if kind == "updates":
        return f"{root}/updates/{release}/Everything/{repo_arch}"
    fail(f"unknown Fedora repository kind '{kind}'")


def _fetch_bodhi_fedora_releases():
    url = FEDORA_BODHI_RELEASES_URL
    entries = []
    raw_first = None
    page = 1
    pages = 1
    while page <= pages and page <= 50:
        page_url = url if page == 1 else f"{url}&page={page}"
        print(f"fetching {page_url} ...", file=sys.stderr)
        raw = http_get_bytes(page_url)
        if page == 1:
            raw_first = raw
        try:
            doc = json.loads(raw.decode("utf-8"))
        except ValueError as e:
            fail(f"invalid Bodhi Fedora releases JSON from "
                 f"{page_url}: {e}")
        if isinstance(doc, dict):
            rels = doc.get("releases")
            if isinstance(doc.get("pages"), int):
                pages = doc["pages"]
        else:
            rels = doc
        if not isinstance(rels, list):
            fail(f"Bodhi response from {page_url} has no releases list")
        entries.extend(rels)
        page += 1
    by_release = {}
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        if entry.get("id_prefix") != "FEDORA":
            continue
        name = str(entry.get("name") or "")
        m = FEDORA_RELEASE_RE.match(name)
        if not m:
            continue
        rel = str(int(m.group(1)))
        by_release[rel] = {
            "release": rel,
            "name": name,
            "state": entry.get("state"),
            "arches": [FEDORA_REPO_ARCHES[a] for a in FEDORA_ARCHES],
            "source": "bodhi",
        }
    releases = sorted(by_release.values(),
                      key=lambda r: int(r["release"]), reverse=True)
    return releases, raw_first


def _discover_fedora_releases_directory():
    listing_url = join_url(FEDORA_REPO_ROOT, "releases/")
    print(f"fetching {listing_url} ...", file=sys.stderr)
    html = http_get_bytes(listing_url).decode("utf-8", "replace")
    found = set()
    for href in re.findall(r'href=["\']([^"\']+)["\']', html):
        m = re.search(r"(?:^|/)(\d+)/$", href)
        if m:
            found.add(str(int(m.group(1))))
    releases = []
    for rel in sorted(found, key=int, reverse=True):
        arches = []
        for arch in [FEDORA_REPO_ARCHES[a] for a in FEDORA_ARCHES]:
            url = join_url(
                fedora_repo_base(rel, "ga", arch),
                "repodata/repomd.xml")
            state, detail = http_head_status(url)
            if state == "ok":
                arches.append(arch)
            elif state == "error":
                fail(f"cannot check Fedora release {rel} GA repository "
                     f"{url}: {detail}")
            elif state == "http_error":
                fail(f"cannot check Fedora release {rel} GA repository "
                     f"{url}: HTTP {detail}")
        if arches:
            releases.append({
                "release": rel,
                "name": f"F{rel}",
                "state": "current",
                "arches": arches,
                "source": "directory",
                "ga_checked": True,
            })
    return releases


def load_fedora_releases(data_dir, refresh=False):
    data_dir = Path(data_dir)
    memo_key = str(data_dir)
    if refresh:
        cached = refresh_memo_get("fedora-releases", memo_key)
        if cached is not None:
            return cached
    meta_path = data_dir / "cache" / "meta" / "fedora" / "releases.json"

    def read_cached():
        try:
            obj = json.loads(meta_path.read_text())
        except (OSError, ValueError):
            return None
        rels = obj.get("releases")
        if not isinstance(rels, list) or not rels:
            return None
        out = [r for r in rels
               if isinstance(r, dict) and r.get("release")]
        return out or None

    if not refresh and file_is_fresh(meta_path):
        cached = read_cached()
        if cached is not None:
            return cached
    with FileLock(data_dir, "meta-fedora-bodhi-releases"):
        if not refresh and file_is_fresh(meta_path):
            cached = read_cached()
            if cached is not None:
                return cached
        source = "bodhi"
        raw_bodhi = None
        try:
            releases, raw_bodhi = _fetch_bodhi_fedora_releases()
            if not releases:
                fail("Bodhi returned no numeric Fedora releases")
        except HarnessError as e:
            source = "directory"
            print(f"warning: Bodhi Fedora release discovery failed ({e}); "
                  f"falling back to directory listing", file=sys.stderr)
            releases = _discover_fedora_releases_directory()
            if not releases:
                fail("no Fedora releases discovered from directory "
                     "listing with GA repositories")
        fetched = int(time.time())
        obj = {
            "schema": 1,
            "url": FEDORA_BODHI_RELEASES_URL,
            "source": source,
            "fetched": fetched,
            "fetched_at": iso_time(fetched),
            "releases": releases,
        }
        if raw_bodhi is not None:
            atomic_write_bytes(
                data_dir / "cache" / "meta" / "fedora" / "bodhi.json",
                raw_bodhi)
        atomic_write_json(meta_path, obj)
    if refresh:
        refresh_memo_set("fedora-releases", memo_key, releases)
    return releases


FEDORA_FLAVOR_FAMILIES = {
    "generic": {
        "core": FEDORA_PKG_CORE,
        "devel": FEDORA_PKG_DEVEL,
        "devel_matched": FEDORA_PKG_DEVEL_MATCHED,
        "headers": FEDORA_PKG_HEADERS,
        "modules_core": FEDORA_PKG_MODULES_CORE,
        "modules": FEDORA_PKG_MODULES,
        "modules_extra": FEDORA_PKG_MODULES_EXTRA,
        "headers_fallback_newest": True,
    },
    "debug": {
        "core": "kernel-debug-core",
        "devel": "kernel-debug-devel",
        "devel_matched": "kernel-debug-devel-matched",
        "headers": FEDORA_PKG_HEADERS,
        "modules_core": "kernel-debug-modules-core",
        "modules": "kernel-debug-modules",
        "modules_extra": "kernel-debug-modules-extra",
        "headers_fallback_newest": True,
    },
    "rt": {
        "core": "kernel-rt-core",
        "devel": "kernel-rt-devel",
        "devel_matched": "kernel-rt-devel-matched",
        "headers": FEDORA_PKG_HEADERS,
        "modules_core": "kernel-rt-modules-core",
        "modules": "kernel-rt-modules",
        "modules_extra": "kernel-rt-modules-extra",
        "headers_fallback_newest": True,
    },
    "uki-virt": {
        "core": "kernel-uki-virt",
        "unsupported": (
            "unified kernel image packages (kernel-uki-virt) do not "
            "provide a direct vmlinuz boot path; use core/debug/rt"),
    },
}
FEDORA_FLAVORS = ("generic", "debug", "rt", "uki-virt")
FEDORA_FLAVOR_NOTES = {
    "rt": "not published in current Fedora release metadata "
          "(no kernel-rt-core package)",
    "uki-virt": "unified kernel image packages are not bootable via the "
               "harness direct vmlinuz path",
}


def _rpm_kernel_release_hint(pkg, repo_arch):
    for prov in pkg.get("Provides") or []:
        name = prov.get("name") or ""
        if name == "kernel-uname-r" or name.endswith("-uname-r"):
            ver = prov.get("ver") or pkg.get("Ver")
            rel = prov.get("rel") or pkg.get("Rel")
            if ver and rel:
                return f"{ver}-{rel}"
    ver = pkg.get("Ver")
    rel = pkg.get("Rel")
    if ver and rel:
        return f"{ver}-{rel}.{repo_arch}"
    return pkg.get("Version") or ""


def rpm_family_candidates(adapter, suite, packages, arch, meta, flavors,
                          families, label, headers_strict_default=False):
    arch = canonical_arch(arch)
    release, stream = adapter.split_suite(suite)
    adapter.validate_stream(stream)
    repo_arch = adapter.repo_arch(arch)
    meta = meta or {}
    pv = meta.get("package_versions")
    if not isinstance(pv, dict) or not pv:
        pv = {name: [pkg] for name, pkg in packages.items()}

    def versions(name):
        recs = pv.get(name)
        if isinstance(recs, list) and recs:
            return [r for r in recs if isinstance(r, dict)]
        pkg = packages.get(name)
        return [pkg] if isinstance(pkg, dict) else []

    requested = adapter.canonical_flavors(flavors)
    flavor_names = requested or [f for f in families if f in adapter.flavors]
    candidates = []
    failures = []
    for flavor in flavor_names:
        fam = families.get(flavor)
        if fam is None:
            continue
        if fam.get("unsupported"):
            has_pkg = any(
                n in packages for n in (
                    "kernel-uki-virt", "kernel-debug-uki-virt"))
            if has_pkg or requested:
                msg = adapter.flavor_unavailable_message(
                    flavor, release, stream, arch,
                    reason=fam["unsupported"] if has_pkg else None)
                if requested:
                    fail(msg)
                failures.append((flavor, msg))
            continue
        core_name = fam["core"]
        cores = [p for p in versions(core_name)
                 if _pkg_arch(p) == repo_arch]
        if not cores:
            failures.append((
                flavor,
                adapter.flavor_unavailable_message(
                    flavor, release, stream, arch,
                    reason=f"missing {core_name} package for "
                           f"{repo_arch}")))
            continue
        try:
            cores.sort(key=functools.cmp_to_key(
                lambda a, b: -rpm_evr_compare(_pkg_evr(a), _pkg_evr(b))))
        except ValueError as e:
            fail(f"cannot compare {label} {core_name} EVRs: {e}")
        devel_all = versions(fam.get("devel", ""))
        dm_all = versions(fam.get("devel_matched") or "")
        headers_all = versions(fam.get("headers", ""))
        mod_core_all = versions(fam.get("modules_core") or "")
        mod_all = versions(fam.get("modules") or "")
        mod_extra_all = versions(fam.get("modules_extra") or "")
        flavor_cands = []
        for idx, core in enumerate(cores):
            is_newest = idx == 0
            core_evr = _pkg_evr(core)
            core_ver = core.get("Ver")
            core_rel = core.get("Rel")
            if not core_ver or not core_rel:
                if is_newest and requested:
                    fail(f"{label} {core_name} {core_evr} lacks RPM "
                         f"version/release metadata")
                continue
            kernel_release = _rpm_kernel_release_hint(core, repo_arch)
            devel_name = fam.get("devel")
            devel = (rpm_pick_exact(devel_all, core_evr,
                                    (repo_arch, "noarch"))
                     if devel_name else None)
            if devel is None and devel_name:
                if not is_newest:
                    continue
                allowed_devel = [d for d in devel_all
                                 if _pkg_arch(d) in (repo_arch, "noarch")]
                reason = (f"missing {devel_name} matching {core_name} EVR "
                          f"{core_evr} for {release} {arch}"
                          + (f" (found {_pkg_evr(allowed_devel[0])})"
                             if allowed_devel else ""))
                if requested:
                    fail(f"missing {label} {reason}")
                failures.append((flavor, adapter.flavor_unavailable_message(
                    flavor, release, stream, arch, reason=reason)))
                break
            dm_name = fam.get("devel_matched")
            devel_matched = (rpm_pick_exact(dm_all, core_evr,
                                            (repo_arch, "noarch"))
                             if dm_name else None)
            headers = None
            if headers_all:
                headers = rpm_pick_exact(headers_all, core_evr,
                                         (repo_arch, "noarch"))
                strict_headers = (headers_strict_default and
                                  flavor == DEFAULT_FLAVOR)
                if headers is None and (not strict_headers or
                                        fam.get("headers_fallback_newest")):
                    headers = rpm_pick_newest(headers_all,
                                              (repo_arch, "noarch"))
            if headers is None:
                if is_newest and (requested or flavor == DEFAULT_FLAVOR):
                    fail(f"missing {label} {fam.get('headers')} for "
                         f"{release} {arch} ({repo_arch})")
                continue
            mod_core = (rpm_pick_exact(mod_core_all, core_evr,
                                       (repo_arch, "noarch"))
                        if fam.get("modules_core") else None)
            mod = (rpm_pick_exact(mod_all, core_evr,
                                  (repo_arch, "noarch"))
                   if fam.get("modules") else None)
            mod_extra = (rpm_pick_exact(mod_extra_all, core_evr,
                                        (repo_arch, "noarch"))
                         if fam.get("modules_extra") else None)
            cid = canonical_kernel_id(
                adapter.name, release, stream, flavor, arch,
                kernel_release)
            legacy_ids = []
            if flavor == DEFAULT_FLAVOR:
                legacy_ids.append(legacy_canonical_kernel_id(
                    adapter.name, release, stream, arch, kernel_release))
            legacy_ids = sorted(x for x in set(legacy_ids) if x)
            view = {core_name: core}
            if devel_name and devel is not None:
                view[devel_name] = devel
            if devel_matched is not None:
                view[fam["devel_matched"]] = devel_matched
            view[fam["headers"]] = headers
            if mod_core is not None:
                view[fam["modules_core"]] = mod_core
            if mod is not None:
                view[fam["modules"]] = mod
            if mod_extra is not None:
                view[fam["modules_extra"]] = mod_extra
            image_size = int_size(core.get("Size"))
            devel_size = int_size(devel.get("Size")) if devel else 0
            headers_size = int_size(headers.get("Size"))
            dm_size = int_size(devel_matched.get("Size"))                 if devel_matched else 0
            cand = {
                "id": cid,
                "canonical_id": cid,
                "legacy_id": legacy_ids[0] if legacy_ids else None,
                "legacy_ids": legacy_ids,
                "distro": adapter.name,
                "release": release,
                "stream": stream,
                "flavor": flavor,
                "arch": arch,
                "distro_arch": repo_arch,
                "repo_arch": repo_arch,
                "suite": suite,
                "suffix": kernel_release,
                "kernel_release_hint": kernel_release,
                "kernel_release": kernel_release,
                "version": core.get("Version") or core_evr,
                "meta_version": core.get("Version") or core_evr,
                "core_evr": core_evr,
                "core_evr_tuple": [int(core.get("Epoch") or 0),
                                   core_ver, core_rel],
                "devel_evr": ((devel.get("Version") or _pkg_evr(devel))
                              if devel else None),
                "devel_matched_evr": (
                    (devel_matched.get("Version")
                     if devel_matched else None)),
                "headers_evr": (headers.get("Version") or
                                _pkg_evr(headers)),
                "image_pkg": core_name,
                "devel_pkg": devel_name if devel is not None else None,
                "devel_matched_pkg": (dm_name if devel_matched else None),
                "headers_pkg": fam["headers"],
                "modules_core_pkg": (fam.get("modules_core")
                                     if mod_core else None),
                "modules_pkg": (fam.get("modules") if mod else None),
                "modules_extra_pkg": (fam.get("modules_extra")
                                      if mod_extra else None),
                "modules_core_evr": ((mod_core.get("Version") or
                                       _pkg_evr(mod_core))
                                      if mod_core else None),
                "modules_evr": ((mod.get("Version") or _pkg_evr(mod))
                                if mod else None),
                "modules_extra_evr": ((mod_extra.get("Version") or
                                       _pkg_evr(mod_extra))
                                      if mod_extra else None),
                "image_size": image_size,
                "core_size": image_size,
                "devel_size": devel_size,
                "headers_size": devel_size + headers_size + dm_size,
                "headers_pkg_size": headers_size,
                "devel_matched_size": dm_size,
                "modules_core_size": (int_size(mod_core.get("Size"))
                                      if mod_core else 0),
                "modules_size": int_size(mod.get("Size")) if mod else 0,
                "modules_extra_size": (int_size(mod_extra.get("Size"))
                                       if mod_extra else 0),
                "headers_independent_evr": (
                    (headers.get("Version") or _pkg_evr(headers)) !=
                    (core.get("Version") or core_evr)),
                "_package_map": view,
            }
            flavor_cands.append(cand)
        if not flavor_cands:
            msg = adapter.flavor_unavailable_message(
                flavor, release, stream, arch,
                reason=f"no complete {core_name} family candidate")
            if requested:
                fail(msg)
            failures.append((flavor, msg))
            continue
        candidates.extend(flavor_cands)
    if requested and failures:
        fail(failures[0][1])
    if not candidates:
        if failures:
            fail(failures[0][1])
        fail(f"no supported {label} kernels found for {release} {arch} "
             f"({repo_arch})")
    return candidates


class FedoraAdapter(DistroAdapter):
    name = "fedora"
    arches = FEDORA_ARCHES
    streams = FEDORA_STREAMS
    flavors = FEDORA_FLAVORS
    flavor_notes = FEDORA_FLAVOR_NOTES

    def repo_arch(self, arch):
        arch = self.validate_arch(arch)
        return FEDORA_REPO_ARCHES[arch]

    def split_suite(self, suite):
        m = re.match(r"^(\d+)-(default)$", str(suite or ""))
        if not m:
            fail(f"invalid Fedora suite '{suite}'")
        return m.group(1), m.group(2)

    def validate_stream(self, stream):
        if stream not in self.streams:
            fail(f"stream '{stream}' is not published for fedora; "
                 f"supported: {', '.join(self.streams)}")
        return stream

    def compare_candidate_versions(self, va, vb):
        try:
            return rpm_evr_compare(va, vb)
        except ValueError as e:
            fail(str(e))

    def _resolve_release(self, data_dir, value, refresh=False, strict=True,
                         allow_override=True, warn_override=True,
                         arch=None):
        raw = str(value or "").strip()
        norm = (raw[1:] if raw[:1] in ("F", "f") and raw[1:].isdigit()
                else raw)
        if not norm.isdigit():
            if strict:
                fail(f"unknown Fedora release '{value}'; expected a "
                     f"numeric Fedora release such as 44")
            return None
        release = str(int(norm))
        releases = load_fedora_releases(data_dir, refresh=refresh)
        for entry in releases:
            if str(entry.get("release")) == release:
                entry = dict(entry)
                entry.setdefault("source", "bodhi")
                return entry
        active = ", ".join(str(e.get("release")) for e in releases)
        if not allow_override:
            if strict:
                fail(f"Fedora release '{release}' is not active "
                     f"(active: {active})")
            return None
        if arch is not None:
            check_arches = [self.repo_arch(arch)]
        else:
            check_arches = [FEDORA_REPO_ARCHES[a]
                            for a in FEDORA_ARCHES]
        ga_arch = None
        for repo_arch in check_arches:
            url = join_url(
                fedora_repo_base(release, "ga", repo_arch),
                "repodata/repomd.xml")
            state, detail = http_head_status(url)
            if state == "ok":
                ga_arch = repo_arch
                break
            if state == "error":
                fail(f"cannot check Fedora release {release} GA "
                     f"repository {url}: {detail}")
            if state == "http_error":
                fail(f"cannot check Fedora release {release} GA "
                     f"repository {url}: HTTP {detail}")
        if ga_arch is None:
            if strict:
                fail(f"Fedora release '{release}' is not available "
                     f"(EOL or unpublished): GA repository missing for "
                     f"{'/'.join(check_arches)}; active releases: {active}")
            return None
        if warn_override:
            print(f"warning: Fedora release '{release}' is not listed by "
                  f"Bodhi as current (active: {active}); using explicit "
                  f"--release override with verified GA repository",
                  file=sys.stderr)
        return {
            "release": release,
            "name": f"F{release}",
            "state": "override",
            "arches": [FEDORA_REPO_ARCHES[a] for a in FEDORA_ARCHES],
            "source": "override",
        }

    def list_suites(self, args, suite_args, release_args, stream_args):
        suite_args = list(suite_args or [])
        release_args = list(release_args or [])
        stream_args = list(stream_args or [])
        data_dir = Path(getattr(args, "data_dir", DEFAULT_DATA))
        refresh = bool(getattr(args, "refresh", False))
        explicit = any(str(d).lower() == "fedora"
                       for d in (getattr(args, "distro", None) or []))
        if suite_args:
            if explicit:
                fail("--suite is Debian-specific; use --release and "
                     "--stream for fedora")
            return []
        if stream_args:
            valid_streams = [s for s in stream_args if s in self.streams]
            invalid = [s for s in stream_args if s not in self.streams]
            if invalid and explicit:
                self.validate_stream(invalid[0])
            if not valid_streams:
                return []
        else:
            valid_streams = list(self.streams)
        if release_args:
            entries = []
            for value in release_args:
                entry = self._resolve_release(
                    data_dir, value, refresh=refresh, strict=explicit,
                    allow_override=True, warn_override=True)
                if entry is None:
                    continue
                if entry not in entries:
                    entries.append(entry)
        else:
            entries = load_fedora_releases(data_dir, refresh=refresh)
        if not entries:
            if explicit:
                fail("no Fedora releases matched the requested filter")
            return []
        suites = []
        for entry in entries:
            for stream in valid_streams:
                suites.append(f"{entry['release']}-{stream}")
        return suites

    def fetch_suites(self, args, suite_args, release_args, stream_args):
        suite_args = list(suite_args or [])
        release_args = list(release_args or [])
        stream_args = list(stream_args or [])
        data_dir = Path(getattr(args, "data_dir", DEFAULT_DATA))
        refresh = bool(getattr(args, "refresh", False))
        if suite_args:
            fail("--suite is Debian-specific; use --release and --stream "
                 "for fedora")
        if len(release_args) > 1 or len(stream_args) > 1:
            fail("fetch accepts a single --release and --stream")
        if stream_args:
            self.validate_stream(stream_args[0])
        query_id = getattr(args, "id", None)
        if query_id:
            parsed_id = parse_canonical_kernel_id("fedora", query_id)
            if parsed_id is None:
                fail(f"invalid Fedora kernel id '{query_id}'; expected "
                     f"fedora-<release>-default-<flavor>-<arch>-"
                     f"<kernel-release> (legacy IDs omit flavor)")
            id_release, id_stream, _id_flavor, id_arch, _id_token = \
                parsed_id
            self.validate_arch(id_arch)
            arch_args = parse_arch_args(getattr(args, "arch", None))
            if arch_args and arch_args[0] != id_arch:
                fail(f"kernel id '{query_id}' is for arch {id_arch}, "
                     f"not {arch_args[0]}")
            if not release_args:
                release_args = [id_release]
            else:
                requested = str(release_args[0]).strip()
                if requested[:1] in ("F", "f") and \
                        requested[1:].isdigit():
                    requested = requested[1:]
                if not requested.isdigit() or \
                        str(int(requested)) != id_release:
                    fail(f"kernel id '{query_id}' does not match "
                         f"--release '{release_args[0]}'")
            if not stream_args:
                stream_args = [id_stream]
            elif stream_args[0] != id_stream:
                fail(f"kernel id '{query_id}' does not match "
                     f"--stream '{stream_args[0]}'")
        if not release_args:
            fail("fetch for fedora requires --release (or --id)")
        entry = self._resolve_release(
            data_dir, release_args[0], refresh=refresh, strict=True,
            allow_override=True, warn_override=True)
        stream = stream_args[0] if stream_args else "default"
        self.validate_stream(stream)
        return [f"{entry['release']}-{stream}"]

    @staticmethod
    def _merge_repositories(repo_results):
        merged = {}
        for kind, packages, src in repo_results:
            if not src.get("available", True):
                continue
            base = src.get("repository")
            for name, pkg in (packages or {}).items():
                entry = dict(pkg)
                entry["_repo_kind"] = kind
                entry["_repo_base"] = base
                entry["_repos"] = [kind]
                old = merged.get(name)
                if old is None:
                    merged[name] = entry
                    continue
                try:
                    cmp = rpm_evr_compare(_pkg_evr(entry),
                                          _pkg_evr(old))
                except ValueError as e:
                    fail(f"cannot compare Fedora package EVR for "
                         f"{name}: {e}")
                if cmp > 0:
                    merged[name] = entry
                elif cmp == 0:
                    repos = list(old.get("_repos") or [])
                    if kind not in repos:
                        repos.append(kind)
                    old["_repos"] = repos
        return merged

    def load_index(self, data_dir, release, stream, arch, refresh=False):
        data_dir = Path(data_dir)
        arch = self.validate_arch(arch)
        self.validate_stream(stream)
        entry = self._resolve_release(
            data_dir, release, refresh=refresh, strict=True,
            allow_override=True, warn_override=False, arch=arch)
        release = str(entry["release"])
        repo_arch = self.repo_arch(arch)
        suite = f"{release}-{stream}"
        new_file = cache_index_path(
            data_dir, "fedora", release, arch, stream)

        def try_cached():
            if not new_file.is_file() or not file_is_fresh(new_file):
                return None
            try:
                obj = json.loads(new_file.read_text())
            except (OSError, ValueError) as e:
                print(f"warning: ignoring corrupt cached Fedora index "
                      f"{new_file}: {e}", file=sys.stderr)
                return None
            packages = obj.get("packages")
            if not isinstance(packages, dict):
                print(f"warning: ignoring cached Fedora index {new_file} "
                      f"without package map", file=sys.stderr)
                return None
            src = obj.get("source")
            pv = obj.get("package_versions")
            meta = {
                "distro": "fedora",
                "release": release,
                "stream": stream,
                "arch": arch,
                "repo_arch": repo_arch,
                "suite": suite,
                "fetched": obj.get("fetched"),
                "source": src if isinstance(src, dict) else {},
                "package_versions": (pv if isinstance(pv, dict) and pv
                                     else {name: [pkg]
                                           for name, pkg in packages.items()}),
            }
            return packages, meta

        if not refresh:
            cached = try_cached()
            if cached is not None:
                return cached
        with FileLock(data_dir, f"index-fedora-{release}-{arch}-{stream}"):
            if not refresh:
                cached = try_cached()
                if cached is not None:
                    return cached
            repo_results = []
            all_repo_versions = []
            for kind in ("ga", "updates"):
                base = fedora_repo_base(release, kind, repo_arch)
                cache_dir = (data_dir / "cache" / "meta" / "fedora" /
                             release / arch / kind)
                packages, src, all_packages = load_repomd_repository(
                    data_dir, base, cache_dir, repo_arch,
                    f"repomd-fedora-{release}-{arch}-{kind}",
                    refresh=refresh, required=(kind == "ga"),
                    name_filter=("kernel",),
                    label=f"Fedora {release} {kind} {repo_arch}",
                    include_all_versions=True)
                src = dict(src)
                src["name"] = kind
                repo_results.append((kind, packages, src))
                all_repo_versions.append((kind, all_packages, src))
            packages = self._merge_repositories(repo_results)
            package_versions = merge_repo_all_versions(
                all_repo_versions, "Fedora")
            fetched = int(time.time())
            indexes = [src for _kind, _pkgs, src in repo_results]
            repo_sig_statuses = []
            for src in indexes:
                sig = src.get("signature")
                if isinstance(sig, dict) and sig.get("status"):
                    repo_sig_statuses.append(sig["status"])
            if not repo_sig_statuses:
                overall_sig = "unverified"
            elif any(s == "failed" for s in repo_sig_statuses):
                overall_sig = "failed"
            elif all(s == "verified" for s in repo_sig_statuses):
                overall_sig = "verified"
            else:
                overall_sig = "unverified"
            source = {
                "type": "repomd",
                "repository": FEDORA_REPO_ROOT,
                "release": release,
                "stream": stream,
                "arch": arch,
                "repo_arch": repo_arch,
                "repos": indexes,
                "index_urls": [s.get("primary_url") for s in indexes
                               if s.get("primary_url")],
                "metadata_fetched": fetched,
                "metadata_fetched_at": iso_time(fetched),
                "signature": overall_sig,
                "signature_details": {
                    "reason": "Fedora repomd.xml.asc is not published; "
                              "RPM signatures recorded per package",
                    "repos": [
                        {"name": s.get("name"),
                         "repomd_signature": s.get("signature")}
                        for s in indexes
                    ],
                },
            }
            meta = {
                "distro": "fedora",
                "release": release,
                "stream": stream,
                "arch": arch,
                "repo_arch": repo_arch,
                "suite": suite,
                "fetched": fetched,
                "source": source,
                "package_versions": package_versions,
            }
            atomic_write_json(new_file, {
                "schema": 1, **meta, "packages": packages})
            return packages, meta

    def candidates_for_suite(self, suite, packages, arch="amd64", meta=None,
                             flavors=None):
        return rpm_family_candidates(
            self, suite, packages, arch, meta, flavors,
            FEDORA_FLAVOR_FAMILIES, "Fedora")
    @staticmethod
    def _pkg_base(pkg, cand):
        base = pkg.get("_repo_base")
        if base:
            return base
        kind = pkg.get("_repo_kind") or "updates"
        return fedora_repo_base(cand["release"], kind,
                                cand["repo_arch"])

    def resolve_packages(self, cand, packages):
        if isinstance(cand.get("_package_map"), dict):
            packages = cand["_package_map"]
        selected = {}
        roles = {}
        core_name = cand["image_pkg"]
        core_pkg = packages.get(core_name)
        if core_pkg is None:
            fail(f"missing Fedora {core_name} for {cand['id']}")
        selected[core_name] = core_pkg
        roles[core_name] = "image"
        core_evr = cand.get("core_evr") or _pkg_evr(core_pkg)
        devel_name = cand["devel_pkg"]
        devel_pkg = packages.get(devel_name)
        if devel_pkg is None:
            fail(f"missing Fedora {devel_name} for {cand['id']}")
        if rpm_evr_compare(_pkg_evr(devel_pkg), core_evr) != 0:
            fail(f"Fedora {devel_name} EVR {_pkg_evr(devel_pkg)} does "
                 f"not match kernel-core EVR {core_evr} for {cand['id']}")
        selected[devel_name] = devel_pkg
        roles[devel_name] = "devel"
        dm_name = cand.get("devel_matched_pkg")
        if dm_name:
            dm_pkg = packages.get(dm_name)
            if dm_pkg is not None and rpm_evr_compare(
                    _pkg_evr(dm_pkg), core_evr) == 0:
                selected[dm_name] = dm_pkg
                roles[dm_name] = "devel_matched"
        headers_name = cand["headers_pkg"]
        headers_pkg = packages.get(headers_name)
        if headers_pkg is None:
            fail(f"missing Fedora {headers_name} for {cand['id']}")
        selected[headers_name] = headers_pkg
        roles[headers_name] = "headers"

        module_records = []
        missing = []

        def add_module(name, role, on_demand=False):
            pkg = packages.get(name) if name else None
            if pkg is None or rpm_evr_compare(
                    _pkg_evr(pkg), core_evr) != 0:
                missing.append(name or role)
                return None
            base = self._pkg_base(pkg, cand)
            rec = make_package_record(
                name, pkg, role, base, downloaded=False)
            rec.update({
                "distro": "fedora",
                "release": cand.get("release"),
                "stream": cand.get("stream"),
                "arch": cand.get("arch"),
                "repo_arch": cand.get("repo_arch"),
                "evr": _pkg_evr(pkg),
                "epoch": pkg.get("Epoch"),
                "rpm_version": pkg.get("Ver"),
                "rpm_release": pkg.get("Rel"),
                "repo": pkg.get("_repo_kind"),
                "repos": list(pkg.get("_repos") or []),
                "metadata_only": True,
                "on_demand": bool(on_demand),
                "module_compression": "xz",
                "module_suffix": ".ko.xz",
            })
            module_records.append(rec)
            return rec

        mod_core_rec = add_module(
            cand.get("modules_core_pkg"), "modules_core")
        mod_rec = add_module(cand.get("modules_pkg"), "modules")
        mod_extra_rec = add_module(
            cand.get("modules_extra_pkg"), "modules_extra",
            on_demand=True)
        module_info = {
            "packages": module_records,
            "primary": mod_core_rec or mod_rec or mod_extra_rec,
            "modules_core": mod_core_rec,
            "modules": mod_rec,
            "modules_extra": mod_extra_rec,
            "missing": missing,
            "devel_matched": (selected.get(dm_name)
                              if dm_name and dm_name in selected else None),
        }
        return selected, roles, module_info

    def module_package_lookup(self, data_dir, km):
        # RPM module payloads are extracted during boot-module closure.
        return None

    @staticmethod
    def _record_matches(rec, pkg):
        return package_record_matches(rec, pkg)

    def _manifest_matches(self, km, cand, selected, module_records):
        want = Identity(cand["distro"], cand["release"], cand["stream"],
                        cand.get("flavor") or DEFAULT_FLAVOR,
                        cand["arch"])
        have = normalize_identity(km)
        if have != want:
            return False
        versions = {cand.get("version"), cand.get("meta_version")}
        if km.get("version") not in versions:
            return False
        if km.get("kernel_release") and cand.get("kernel_release") and \
                km["kernel_release"] != cand["kernel_release"]:
            return False
        if not kernel_manifest_complete(km):
            return False
        existing = {}
        for rec in km.get("packages") or []:
            if isinstance(rec, dict) and rec.get("name"):
                existing[rec["name"]] = rec
        for name, pkg in selected.items():
            if not package_record_matches(existing.get(name), pkg):
                return False
        source = km.get("source") if isinstance(km.get("source"), dict) \
            else {}
        old_modules = []
        for rec in (source.get("module_packages") or
                    km.get("module_packages") or []):
            if isinstance(rec, dict) and rec.get("name"):
                old_modules.append(rec)
        if not old_modules:
            primary = (source.get("module_package") or
                       km.get("module_package"))
            if isinstance(primary, dict) and primary.get("name"):
                old_modules.append(primary)
        if not module_records_match(old_modules, module_records):
            return False
        return True

    def _find_existing(self, data_dir, cand, selected, module_records):
        preferred = [cand["id"]] + list(cand.get("legacy_ids") or [])
        return find_matching_extraction(
            Path(data_dir),
            Identity(cand["distro"], cand["release"], cand["stream"],
                     cand.get("flavor") or DEFAULT_FLAVOR, cand["arch"]),
            lambda km: self._manifest_matches(
                km, cand, selected, module_records),
            preferred)

    def fetch(self, args, data_dir, cand, packages, meta=None):
        data_dir = Path(data_dir)
        selected, roles, module_info = self.resolve_packages(cand, packages)
        module_records = module_info["packages"]
        candidate_identity = Identity(
            cand["distro"], cand["release"], cand["stream"],
            cand.get("flavor") or DEFAULT_FLAVOR, cand["arch"])
        lock_name = (f"fetch-{candidate_identity.distro}-"
                     f"{candidate_identity.release}-"
                     f"{candidate_identity.stream}-"
                     f"{candidate_identity.flavor}-"
                     f"{candidate_identity.arch}")
        with FileLock(data_dir, lock_name):
            existing = self._find_existing(
                data_dir, cand, selected, module_records)
            if existing is not None and not getattr(args, "force", False):
                print(f"already fetched: {existing}")
                return existing
            target_id = cand["id"]
            target_dir = data_dir / "kernels" / target_id
            if getattr(args, "force", False) and getattr(args, "id", None):
                try:
                    ref = resolve_kernel(data_dir, args.id)
                    if normalize_identity(ref.identity) == \
                            candidate_identity and \
                            (args.id == ref.id or
                             args.id in ref.legacy_ids or
                             args.id == ref.canonical_id):
                        target_id = ref.id
                        target_dir = ref.dir
                except HarnessError:
                    pass
            staging = make_staging_dir(data_dir, f"kernel-{target_id}-")
            installed = False
            try:
                root = staging / "root"
                root.mkdir(parents=True)
                pkg_cache = cache_pkg_dir(
                    data_dir, "fedora", cand["release"], cand["arch"])
                pkg_cache.mkdir(parents=True, exist_ok=True)
                records = []
                total = 0
                for name, pkg in sorted(selected.items()):
                    href = pkg.get("Filename")
                    if not href:
                        fail(f"package {name} has no location in metadata")
                    filename = Path(href).name
                    repo_base = self._pkg_base(pkg, cand)
                    url = join_url(repo_base, href)
                    cache_local = pkg_cache / filename
                    with package_cache_lock(data_dir, cache_local):
                        local = cache_local
                        checksum_info = None
                        expected_size = int_size(pkg.get("Size"))
                        if local.exists():
                            try:
                                checksum_info = verify_file_checksum(
                                    local, pkg, url)
                                if expected_size and \
                                        local.stat().st_size != expected_size:
                                    fail(f"size mismatch for {url}: expected "
                                         f"{expected_size} got "
                                         f"{local.stat().st_size}")
                            except HarnessError:
                                local.unlink(missing_ok=True)
                                checksum_info = None
                        if not local.exists():
                            print(f"downloading {name} {pkg.get('Version')} "
                                  f"({int_size(pkg.get('Size')) // 1024} "
                                  f"KiB)...", file=sys.stderr)
                            ctype, expected = apt_package_checksum(pkg)
                            if ctype is None:
                                fail(f"package {name} {pkg.get('Version')} "
                                     f"has no checksum; refusing to download "
                                     f"{url}")
                            if ctype not in ("sha256", "sha512"):
                                fail(f"unsupported checksum type '{ctype}' "
                                     f"for package {name} ({url})")
                            sha256 = download(
                                url, local,
                                expected_sha=(expected if ctype == "sha256"
                                              else None),
                                expected_sha512=(expected if ctype == "sha512"
                                                 else None))
                            if expected_size and \
                                    local.stat().st_size != expected_size:
                                local.unlink(missing_ok=True)
                                fail(f"size mismatch for {url}: expected "
                                     f"{expected_size} got "
                                     f"{local.stat().st_size}")
                            checksum_info = {
                                "sha256": sha256,
                                "checksum_type": ctype,
                                "checksum": expected,
                            }
                        size = local.stat().st_size
                        sig = rpm_package_signature(local)
                        get_extractor(local).extract(local, root)
                        total += size
                        rec = make_package_record(
                            name, pkg, roles.get(name, "other"), repo_base,
                            downloaded=True,
                            cache_filename=(local.name
                                            if local.parent == pkg_cache
                                            else None),
                            checksum_info=checksum_info)
                        rec.update({
                            "evr": _pkg_evr(pkg),
                            "epoch": pkg.get("Epoch"),
                            "rpm_version": pkg.get("Ver"),
                            "rpm_release": pkg.get("Rel"),
                            "repo": pkg.get("_repo_kind"),
                            "repos": list(pkg.get("_repos") or []),
                            "signature": sig,
                        })
                        try:
                            rec["cache_path"] = str(
                                local.relative_to(data_dir))
                        except ValueError:
                            rec["cache_path"] = str(local)
                        records.append(rec)
                        if not getattr(args, "keep_debs", False):
                            local.unlink(missing_ok=True)
                sym_notes = normalize_symlinks(root)
                fixed_info = normalize_absolute_text_paths(
                    root, FEDORA_ABS_PATH_PREFIXES,
                    scope_dirs=("usr/src",),
                    target_root=target_dir / "root")
                disc = discover_rpm_artifacts(
                    root, staging, cand["arch"],
                    kernel_release_hint=cand.get("kernel_release_hint"),
                    label=f"Fedora {cand['release']} {cand['stream']} "
                          f"{cand['arch']} "
                          f"{cand['kernel_release_hint']}")
                if not (root / "usr/include/linux").is_dir():
                    fail(f"missing /usr/include/linux from Fedora "
                         f"{cand['headers_pkg']} payload")
                hashes = compute_artifact_hashes(disc)
                fetched = int(time.time())
                manifest = build_fedora_manifest(
                    cand, target_id, target_dir, staging, records,
                    fixed_info, sym_notes, disc, hashes, module_info, meta,
                    fetched=fetched, extracted_at=int(time.time()))
                try:
                    atomic_write_json(staging / "manifest.json", manifest)
                except OSError as e:
                    fail(f"cannot write kernel manifest for {target_id}: "
                         f"{e}")
                atomic_install_dir(staging, target_dir, data_dir)
                installed = True
                cleanup_previous_identity_extractions(
                    data_dir, candidate_identity, target_id)
                fixed = fixed_info["count"]
                print(f"fetched {target_id} ({cand['version']})")
                print(f"  vmlinuz:   "
                      f"{disc['vmlinuz_rel'].removeprefix('root/')}")
                print(f"  linux:     {manifest['linux_src']}")
                print(f"  linux-obj: {manifest['linux_obj']}")
                print(f"  rpms:      {len(records)}, "
                      f"{total // (1024 * 1024)} MiB, "
                      f"{fixed} path-fixed files")
                return target_dir
            finally:
                if not installed and staging.exists():
                    shutil.rmtree(staging, ignore_errors=True)


register_adapter(FedoraAdapter())


# ---------------------------------------------------------------------------
# RHEL-family adapters: AlmaLinux, RockyLinux and configured RHEL.
# ---------------------------------------------------------------------------



def rhel_family_repo_base(distro, major, repo_kind, repo_arch):
    root = RHEL_FAMILY_REPO_ROOTS.get(distro)
    if not root:
        fail(f"no default repository root for {distro}")
    return join_url(root, f"{major}/{repo_kind}/{repo_arch}/os")


def rhel_family_key_urls(distro, major):
    if distro == "almalinux":
        return [
            join_url(ALMALINUX_REPO_ROOT,
                     f"RPM-GPG-KEY-AlmaLinux-{major}"),
            join_url(ALMALINUX_REPO_ROOT, "RPM-GPG-KEY-AlmaLinux"),
        ]
    if distro == "rocky":
        return [join_url(ROCKY_REPO_ROOT,
                         f"RPM-GPG-KEY-Rocky-{major}")]
    raw = (os.environ.get("RHEL_GPG_KEY_URL") or "").strip()
    if not raw:
        return []
    return [_validate_rhel_config_url(raw, "RHEL_GPG_KEY_URL")]


def rhel_family_keyring_path(distro):
    env_name = RHEL_FAMILY_KEYRING_ENVS.get(distro)
    if not env_name:
        return None
    value = (os.environ.get(env_name) or "").strip()
    if not value:
        return None
    return Path(value).expanduser()


def rhel_family_variant(major):
    major = str(major)
    if major == "8":
        return {
            "major": major,
            "name": "8-modules-in-core",
            "modules_in_core": True,
            "has_modules_core": False,
            "module_compression": "xz",
            "module_suffix": ".ko.xz",
        }
    if major in ("9", "10"):
        return {
            "major": major,
            "name": f"{major}-split-modules-core",
            "modules_in_core": False,
            "has_modules_core": True,
            "module_compression": "xz",
            "module_suffix": ".ko.xz",
        }
    fail(f"unsupported RHEL-family major '{major}'; supported: "
         f"{', '.join(RHEL_FAMILY_MAJORS)}")


def _validate_rhel_config_url(url, var):
    if not isinstance(url, str) or not url.strip():
        fail(f"{var} contains an empty repository URL")
    url = url.strip()
    parts = urllib.parse.urlsplit(url)
    if parts.netloc and "@" in parts.netloc:
        fail(f"{var} must not embed credentials in repository URLs; "
             f"use RHEL_USER and RHEL_PASSWORD instead")
    if parts.scheme not in ("http", "https", "file"):
        fail(f"unsupported repository URL scheme '{parts.scheme}' in "
             f"{var}; supported: http, https, file")
    if parts.scheme == "file" and not parts.path:
        fail(f"{var} file:// URL has no path")
    return url


def _parse_rhel_repos_env():
    raw = (os.environ.get("RHEL_REPOS") or "").strip()
    if not raw:
        return []
    if raw.startswith("["):
        try:
            items = json.loads(raw)
        except ValueError as e:
            fail(f"invalid RHEL_REPOS JSON: {e}")
        if not isinstance(items, list) or \
                not all(isinstance(item, str) for item in items):
            fail("RHEL_REPOS JSON must be a list of repository base URLs")
    else:
        items = re.split(r"[\s,]+", raw)
    return [item.strip() for item in items if item.strip()]


def rhel_config():
    base = (os.environ.get("RHEL_REPO_URL") or "").strip()
    repos = _parse_rhel_repos_env()
    if base and repos:
        fail("RHEL repository configuration is ambiguous: set either "
             "RHEL_REPOS or RHEL_REPO_URL, not both")
    if not base and not repos:
        return {"configured": False, "mode": None, "auth": None}
    user = os.environ.get("RHEL_USER") or ""
    password = os.environ.get("RHEL_PASSWORD") or ""
    if password and not user:
        fail("RHEL_PASSWORD is set without RHEL_USER; set both for "
             "HTTP Basic authentication")
    auth = (user, password) if user else None
    if repos:
        clean = [_validate_rhel_config_url(u, "RHEL_REPOS")
                 for u in repos]
        deduped = list(dict.fromkeys(clean))
        return {"configured": True, "mode": "repos", "repos": deduped,
                "auth": auth}
    base = _validate_rhel_config_url(base, "RHEL_REPO_URL")
    return {"configured": True, "mode": "base", "base": base,
            "auth": auth}


def _rhel_repo_label(url, index, seen):
    path = urllib.parse.urlsplit(url).path.rstrip("/")
    parts = [p for p in path.split("/") if p]
    name = ""
    for known in ("BaseOS", "AppStream"):
        if known in parts:
            name = known
            break
    if not name:
        trimmed = list(parts)
        while trimmed and trimmed[-1] in ("os", "x86_64", "aarch64",
                                         "noarch", "src"):
            trimmed.pop()
        if trimmed:
            name = trimmed[-1]
    if not name:
        name = f"repo{index + 1}"
    name = re.sub(r"[^A-Za-z0-9_.+-]+", "_", name) or f"repo{index + 1}"
    base_name = name
    counter = 1
    while name in seen:
        counter += 1
        name = f"{base_name}-{counter}"
    seen.add(name)
    return name


def _rhel_repos_for_major(config, major, arch):
    arch = canonical_arch(arch)
    if arch not in RHEL_FAMILY_ARCHES:
        fail(f"architecture '{arch}' is not supported for RHEL-family "
             f"repositories; supported: {', '.join(RHEL_FAMILY_ARCHES)}")
    repo_arch = RHEL_FAMILY_REPO_ARCHES[arch]
    if config.get("mode") == "repos":
        repos = []
        seen = set()
        for index, url in enumerate(config.get("repos") or []):
            label = _rhel_repo_label(url, index, seen)
            repos.append((label, url.rstrip("/"), True))
        return repos
    base = config.get("base") or ""
    if "{repo}" in base or "{repo_kind}" in base:
        rendered = base
        for token, value in (
                ("{major}", str(major)), ("{arch}", repo_arch),
                ("{repo_arch}", repo_arch)):
            rendered = rendered.replace(token, value)
        out = []
        for kind in ("BaseOS", "AppStream"):
            url = rendered.replace("{repo}", kind)
            url = url.replace("{repo_kind}", kind).rstrip("/")
            out.append((kind, url, kind == "BaseOS"))
        return out
    out = []
    for kind in ("BaseOS", "AppStream"):
        url = join_url(base, f"{major}/{kind}/{repo_arch}/os")
        out.append((kind, url, kind == "BaseOS"))
    return out


def _infer_rhel_major_from_repos(repos):
    found = set()
    for url in repos:
        path = urllib.parse.urlsplit(url).path
        for part in re.split(r"[/_.-]+", path):
            if part in RHEL_FAMILY_MAJORS:
                found.add(part)
                continue
            m = re.match(r"^(?:el|rhel)?(\d+)$", part, re.IGNORECASE)
            if m and m.group(1) in RHEL_FAMILY_MAJORS:
                found.add(m.group(1))
    if len(found) == 1:
        return next(iter(found))
    return None


def _probe_repo_presence(url, auth=None, label=None):
    state, detail = http_head_status(url, auth=auth)
    if state == "ok":
        return True
    if state == "missing":
        return False
    if state == "http_error":
        fail(f"cannot check {label or 'repository'} {url}: HTTP {detail}")
    fail(f"cannot check {label or 'repository'} {url}: {detail}")


def _discover_rhel_family_releases(distro):
    label = RHEL_FAMILY_LABELS.get(distro, distro)
    entries = []
    for major in RHEL_FAMILY_MAJORS:
        arches = []
        for arch in RHEL_FAMILY_ARCHES:
            repo_arch = RHEL_FAMILY_REPO_ARCHES[arch]
            base = rhel_family_repo_base(
                distro, major, "BaseOS", repo_arch)
            url = join_url(base, "repodata/repomd.xml")
            if _probe_repo_presence(
                    url, label=f"{label} {major} {repo_arch} BaseOS"):
                arches.append(repo_arch)
        if arches:
            entries.append({
                "release": major,
                "name": f"el{major}",
                "arches": arches,
                "source": "repository-probe",
            })
    return entries


def load_rhel_family_releases(data_dir, distro, refresh=False):
    data_dir = Path(data_dir)
    memo_key = (str(data_dir), distro)
    if refresh:
        cached = refresh_memo_get("rhel-family-releases", memo_key)
        if cached is not None:
            return cached
    meta_path = data_dir / "cache" / "meta" / distro / "releases.json"

    def read_cached():
        try:
            obj = json.loads(meta_path.read_text())
        except (OSError, ValueError):
            return None
        entries = obj.get("releases")
        if not isinstance(entries, list) or not entries:
            return None
        return [e for e in entries
                if isinstance(e, dict) and e.get("release")]

    if not refresh and file_is_fresh(meta_path):
        cached = read_cached()
        if cached is not None:
            return cached
    with FileLock(data_dir, f"meta-{distro}-releases"):
        if not refresh and file_is_fresh(meta_path):
            cached = read_cached()
            if cached is not None:
                return cached
        entries = _discover_rhel_family_releases(distro)
        fetched = int(time.time())
        atomic_write_json(meta_path, {
            "schema": 1,
            "distro": distro,
            "majors": list(RHEL_FAMILY_MAJORS),
            "fetched": fetched,
            "fetched_at": iso_time(fetched),
            "releases": entries,
        })
    if refresh:
        refresh_memo_set("rhel-family-releases", memo_key, entries)
    return entries


def _discover_rhel_configured_releases(config):
    label = RHEL_FAMILY_LABELS["rhel"]
    if config.get("mode") == "repos":
        major = _infer_rhel_major_from_repos(config.get("repos") or [])
        if major is None:
            fail("RHEL_REPOS requires --release <major> (supported: "
                 f"{', '.join(RHEL_FAMILY_MAJORS)}) or an unambiguous "
                 "major in repository URLs")
        majors = [major]
    else:
        majors = list(RHEL_FAMILY_MAJORS)
    entries = []
    for major in majors:
        arches = []
        for arch in RHEL_FAMILY_ARCHES:
            repos = _rhel_repos_for_major(config, major, arch)
            if not repos:
                continue
            repo_arch = RHEL_FAMILY_REPO_ARCHES[arch]
            first_base = repos[0][1]
            url = join_url(first_base, "repodata/repomd.xml")
            if _probe_repo_presence(
                    url, auth=config.get("auth"),
                    label=f"{label} {major} {repo_arch} {repos[0][0]}"):
                arches.append(repo_arch)
        if arches:
            entries.append({
                "release": major,
                "name": f"rhel{major}",
                "arches": arches,
                "source": "repository-probe",
            })
    return entries


def _rhel_config_signature(config):
    if config.get("mode") == "repos":
        return {"mode": "repos", "repos": config.get("repos")}
    return {"mode": "base", "base": config.get("base")}


def load_rhel_configured_releases(data_dir, config, refresh=False):
    data_dir = Path(data_dir)
    signature = _rhel_config_signature(config)
    memo_key = (str(data_dir), json.dumps(signature, sort_keys=True))
    if refresh:
        cached = refresh_memo_get("rhel-configured-releases", memo_key)
        if cached is not None:
            return cached
    meta_path = data_dir / "cache" / "meta" / "rhel" / "releases.json"

    def read_cached():
        try:
            obj = json.loads(meta_path.read_text())
        except (OSError, ValueError):
            return None
        if obj.get("config") != signature:
            return None
        entries = obj.get("releases")
        if not isinstance(entries, list):
            return None
        return [e for e in entries
                if isinstance(e, dict) and e.get("release")]

    if not refresh and file_is_fresh(meta_path):
        cached = read_cached()
        if cached is not None:
            return cached
    with FileLock(data_dir, "meta-rhel-releases"):
        if not refresh and file_is_fresh(meta_path):
            cached = read_cached()
            if cached is not None:
                return cached
        entries = _discover_rhel_configured_releases(config)
        fetched = int(time.time())
        atomic_write_json(meta_path, {
            "schema": 1,
            "distro": "rhel",
            "config": signature,
            "fetched": fetched,
            "fetched_at": iso_time(fetched),
            "releases": entries,
        })
    if refresh:
        refresh_memo_set("rhel-configured-releases", memo_key, entries)
    return entries


RHEL_FAMILY_FLAVOR_FAMILIES = {
    "generic": {
        "core": RHEL_PKG_CORE,
        "devel": RHEL_PKG_DEVEL,
        "devel_matched": RHEL_PKG_DEVEL_MATCHED,
        "headers": RHEL_PKG_HEADERS,
        "modules_core": RHEL_PKG_MODULES_CORE,
        "modules": RHEL_PKG_MODULES,
        "modules_extra": RHEL_PKG_MODULES_EXTRA,
        "headers_fallback_newest": False,
    },
    "debug": {
        "core": "kernel-debug-core",
        "devel": "kernel-debug-devel",
        "devel_matched": "kernel-debug-devel-matched",
        "headers": RHEL_PKG_HEADERS,
        "modules_core": "kernel-debug-modules-core",
        "modules": "kernel-debug-modules",
        "modules_extra": "kernel-debug-modules-extra",
        "headers_fallback_newest": True,
    },
    "rt": {
        "core": "kernel-rt-core",
        "devel": "kernel-rt-devel",
        "devel_matched": None,
        "headers": RHEL_PKG_HEADERS,
        "modules_core": "kernel-rt-modules-core",
        "modules": "kernel-rt-modules",
        "modules_extra": "kernel-rt-modules-extra",
        "headers_fallback_newest": True,
    },
    "uki-virt": {
        "core": "kernel-uki-virt",
        "unsupported": (
            "unified kernel image packages (kernel-uki-virt) do not "
            "provide a direct vmlinuz boot path; use generic/debug/rt"),
    },
}
RHEL_FAMILY_FLAVORS = ("generic", "debug", "rt", "uki-virt")
RHEL_FAMILY_FLAVOR_NOTES = {
    "rt": "published only in a separate RT repository; AlmaLinux/RockyLinux "
          "RT repos are fetched automatically when present, configured RHEL "
          "repos must include the RT repository URL",
    "uki-virt": "unified kernel image packages are not bootable via the "
               "harness direct vmlinuz path",
}


class RhelFamilyAdapter(DistroAdapter):
    name = None
    arches = RHEL_FAMILY_ARCHES
    streams = RHEL_FAMILY_STREAMS
    flavors = RHEL_FAMILY_FLAVORS
    flavor_notes = RHEL_FAMILY_FLAVOR_NOTES
    label = None
    repo_root = None

    def repo_arch(self, arch):
        arch = self.validate_arch(arch)
        return RHEL_FAMILY_REPO_ARCHES[arch]

    def split_suite(self, suite):
        m = re.match(r"^(\d+)-(default)$", str(suite or ""))
        if not m:
            fail(f"invalid {self.label} suite '{suite}'")
        return m.group(1), m.group(2)

    def validate_stream(self, stream):
        if stream not in self.streams:
            fail(f"stream '{stream}' is not published for {self.name}; "
                 f"supported: {', '.join(self.streams)}")
        return stream

    def compare_candidate_versions(self, va, vb):
        try:
            return rpm_evr_compare(va, vb)
        except ValueError as e:
            fail(str(e))

    def _config(self, require=False):
        if self.name != "rhel":
            return {"configured": True, "mode": "default",
                    "auth": None}
        config = rhel_config()
        if require and not config.get("configured"):
            fail(RHEL_UNCONFIGURED_MSG)
        return config

    def _repo_entries(self, config, major, arch):
        if self.name == "rhel":
            return _rhel_repos_for_major(config, major, arch)
        repo_arch = self.repo_arch(arch)
        entries = [
            (kind,
             rhel_family_repo_base(self.name, major, kind, repo_arch),
             True)
            for kind in ("BaseOS", "AppStream")
        ]
        entries.append((
            "RT",
            rhel_family_repo_base(self.name, major, "RT", repo_arch),
            False,
        ))
        return entries

    def repository_root(self, config=None):
        if self.repo_root:
            return self.repo_root
        if config and config.get("mode") == "base":
            return config.get("base")
        return "configured RHEL repositories"

    def _release_entry(self, config, data_dir, value, refresh=False,
                       strict=True, arch=None):
        text = str(value or "").strip()
        if not text or not text.isdigit():
            if strict:
                fail(f"unknown {self.label} release '{value}'; expected "
                     f"a major such as {', '.join(RHEL_FAMILY_MAJORS)}")
            return None
        major = str(int(text))
        if major not in RHEL_FAMILY_MAJORS:
            if strict:
                fail(f"unsupported {self.label} release '{value}'; "
                     f"supported majors: "
                     f"{', '.join(RHEL_FAMILY_MAJORS)}")
            return None
        if self.name == "rhel":
            config = self._config(require=True)
            if config.get("mode") == "repos":
                return {
                    "release": major,
                    "name": f"rhel{major}",
                    "arches": [RHEL_FAMILY_REPO_ARCHES[a]
                               for a in RHEL_FAMILY_ARCHES],
                    "source": "rhel-repos",
                }
            entries = load_rhel_configured_releases(
                data_dir, config, refresh=refresh)
            for entry in entries:
                if str(entry.get("release")) == major:
                    if arch and self.repo_arch(arch) not in \
                            entry.get("arches", []):
                        fail(f"RHEL release '{major}' is not available "
                             f"for {arch} ({self.repo_arch(arch)}): "
                             f"repository missing")
                    return entry
            if strict:
                available = ", ".join(
                    str(e.get("release")) for e in entries) or "none"
                fail(f"RHEL release '{major}' is not available from "
                     f"the configured repositories (available: "
                     f"{available})")
            return None
        entries = load_rhel_family_releases(
            data_dir, self.name, refresh=refresh)
        for entry in entries:
            if str(entry.get("release")) == major:
                if arch and self.repo_arch(arch) not in \
                        entry.get("arches", []):
                    fail(f"{self.label} release '{major}' is not "
                         f"available for {arch} ({self.repo_arch(arch)}): "
                         f"repository missing")
                return entry
        if strict:
            arches = "/".join(RHEL_FAMILY_REPO_ARCHES[a]
                              for a in RHEL_FAMILY_ARCHES)
            fail(f"{self.label} release '{major}' is not available: "
                 f"BaseOS repository missing for {arches}")
        return None

    def list_suites(self, args, suite_args, release_args, stream_args):
        suite_args = list(suite_args or [])
        release_args = list(release_args or [])
        stream_args = list(stream_args or [])
        data_dir = Path(getattr(args, "data_dir", DEFAULT_DATA))
        refresh = bool(getattr(args, "refresh", False))
        explicit = any(str(d).lower() == self.name
                       for d in (getattr(args, "distro", None) or []))
        if suite_args:
            if explicit:
                fail("--suite is Debian-specific; use --release and "
                     f"--stream for {self.name}")
            return []
        if stream_args:
            valid_streams = [s for s in stream_args if s in self.streams]
            invalid = [s for s in stream_args if s not in self.streams]
            if invalid and explicit:
                self.validate_stream(invalid[0])
            if not valid_streams:
                return []
        else:
            valid_streams = list(self.streams)
        config = self._config(require=explicit or self.name == "rhel")
        if release_args:
            entries = []
            for value in release_args:
                entry = self._release_entry(
                    config, data_dir, value, refresh=refresh,
                    strict=explicit)
                if entry is not None and entry not in entries:
                    entries.append(entry)
        else:
            if self.name == "rhel":
                entries = load_rhel_configured_releases(
                    data_dir, config, refresh=refresh)
                if not entries:
                    fail("no RHEL releases are available from the "
                         "configured repositories")
            else:
                entries = load_rhel_family_releases(
                    data_dir, self.name, refresh=refresh)
        if not entries:
            if explicit:
                fail(f"no {self.label} releases matched the requested "
                     f"filter")
            return []
        return [f"{entry['release']}-{stream}"
                for entry in entries for stream in valid_streams]

    def fetch_suites(self, args, suite_args, release_args, stream_args):
        suite_args = list(suite_args or [])
        release_args = list(release_args or [])
        stream_args = list(stream_args or [])
        data_dir = Path(getattr(args, "data_dir", DEFAULT_DATA))
        refresh = bool(getattr(args, "refresh", False))
        if suite_args:
            fail("--suite is Debian-specific; use --release and --stream "
                 f"for {self.name}")
        if len(release_args) > 1 or len(stream_args) > 1:
            fail("fetch accepts a single --release and --stream")
        if stream_args:
            self.validate_stream(stream_args[0])
        config = self._config(require=True)
        query_id = getattr(args, "id", None)
        if query_id:
            parsed_id = parse_canonical_kernel_id(self.name, query_id)
            if parsed_id is None:
                fail(f"invalid {self.label} kernel id '{query_id}'; "
                     f"expected {self.name}-<major>-default-<flavor>-"
                     f"<arch>-<kernel-release> (legacy IDs omit flavor)")
            id_release, id_stream, _id_flavor, id_arch, _id_token = \
                parsed_id
            self.validate_arch(id_arch)
            arch_args = parse_arch_args(getattr(args, "arch", None))
            if arch_args and arch_args[0] != id_arch:
                fail(f"kernel id '{query_id}' is for arch {id_arch}, "
                     f"not {arch_args[0]}")
            if not release_args:
                release_args = [id_release]
            else:
                requested = str(release_args[0]).strip()
                if not requested.isdigit() or \
                        str(int(requested)) != str(int(id_release)):
                    fail(f"kernel id '{query_id}' does not match "
                         f"--release '{release_args[0]}'")
            if not stream_args:
                stream_args = [id_stream]
            elif stream_args[0] != id_stream:
                fail(f"kernel id '{query_id}' does not match "
                     f"--stream '{stream_args[0]}'")
        if not release_args:
            if self.name == "rhel" and config.get("mode") == "repos":
                major = _infer_rhel_major_from_repos(
                    config.get("repos") or [])
                if major is None:
                    fail("fetch for rhel requires --release <major> "
                         "(or --id) when RHEL_REPOS URLs do not name a "
                         "major")
                release_args = [major]
            else:
                fail(f"fetch for {self.name} requires --release (or --id)")
        entry = self._release_entry(
            config, data_dir, release_args[0], refresh=refresh,
            strict=True)
        stream = stream_args[0] if stream_args else "default"
        self.validate_stream(stream)
        return [f"{entry['release']}-{stream}"]

    @staticmethod
    def _merge_repositories(repo_results, label):
        merged = {}
        for kind, packages, src in repo_results:
            if not src.get("available", True):
                continue
            base = src.get("repository")
            for name, pkg in (packages or {}).items():
                entry = dict(pkg)
                entry["_repo_kind"] = kind
                entry["_repo_base"] = base
                entry["_repos"] = [kind]
                old = merged.get(name)
                if old is None:
                    merged[name] = entry
                    continue
                try:
                    cmp = rpm_evr_compare(_pkg_evr(entry),
                                          _pkg_evr(old))
                except ValueError as e:
                    fail(f"cannot compare {label} package EVR for "
                         f"{name}: {e}")
                if cmp > 0:
                    merged[name] = entry
                elif cmp == 0:
                    repos = list(old.get("_repos") or [])
                    if kind not in repos:
                        repos.append(kind)
                    old["_repos"] = repos
        return merged

    def load_index(self, data_dir, release, stream, arch, refresh=False):
        data_dir = Path(data_dir)
        arch = self.validate_arch(arch)
        self.validate_stream(stream)
        config = self._config(require=self.name == "rhel")
        entry = self._release_entry(
            config, data_dir, release, refresh=refresh, strict=True,
            arch=arch)
        major = str(entry["release"])
        repo_arch = self.repo_arch(arch)
        suite = f"{major}-{stream}"
        new_file = cache_index_path(
            data_dir, self.name, major, arch, stream)

        def try_cached():
            if not new_file.is_file() or not file_is_fresh(new_file):
                return None
            try:
                obj = json.loads(new_file.read_text())
            except (OSError, ValueError) as e:
                print(f"warning: ignoring corrupt cached {self.label} "
                      f"index {new_file}: {e}", file=sys.stderr)
                return None
            packages = obj.get("packages")
            if not isinstance(packages, dict):
                print(f"warning: ignoring cached {self.label} index "
                      f"{new_file} without package map", file=sys.stderr)
                return None
            src = obj.get("source")
            pv = obj.get("package_versions")
            meta = {
                "distro": self.name,
                "release": major,
                "stream": stream,
                "arch": arch,
                "repo_arch": repo_arch,
                "suite": suite,
                "fetched": obj.get("fetched"),
                "source": src if isinstance(src, dict) else {},
                "package_versions": (pv if isinstance(pv, dict) and pv
                                     else {name: [pkg]
                                           for name, pkg in packages.items()}),
            }
            return packages, meta

        if not refresh:
            cached = try_cached()
            if cached is not None:
                return cached
        with FileLock(data_dir,
                      f"index-{self.name}-{major}-{arch}-{stream}"):
            if not refresh:
                cached = try_cached()
                if cached is not None:
                    return cached
            repos = self._repo_entries(config, major, arch)
            key_urls = rhel_family_key_urls(self.name, major)
            keyring = rhel_family_keyring_path(self.name)
            key_cache_dir = (data_dir / "cache" / "meta" / self.name /
                             "keys")
            repo_results = []
            all_repo_versions = []
            for kind, base, required in repos:
                cache_dir = cache_meta_dir(
                    data_dir, self.name, major, arch, kind)
                packages, src, all_packages = load_repomd_repository(
                    data_dir, base, cache_dir, repo_arch,
                    f"repomd-{self.name}-{major}-{arch}-{kind}",
                    refresh=refresh, required=required,
                    name_filter=("kernel",),
                    label=f"{self.label} {major} {kind} {repo_arch}",
                    auth=config.get("auth"),
                    signature_key_urls=key_urls,
                    signature_keyring=keyring,
                    signature_key_cache_dir=key_cache_dir,
                    signature_label=self.label,
                    include_all_versions=True)
                src = dict(src)
                src["name"] = kind
                repo_results.append((kind, packages, src))
                all_repo_versions.append((kind, all_packages, src))
            packages = self._merge_repositories(repo_results, self.name)
            package_versions = merge_repo_all_versions(
                all_repo_versions, self.label)
            variant = rhel_family_variant(major)
            fetched = int(time.time())
            indexes = [src for _kind, _pkgs, src in repo_results]
            sig_statuses = []
            for src in indexes:
                sig = src.get("signature")
                if isinstance(sig, dict) and sig.get("status"):
                    sig_statuses.append(sig["status"])
            if not sig_statuses:
                overall_sig = "unverified"
            elif any(s == "failed" for s in sig_statuses):
                overall_sig = "failed"
            elif all(s == "verified" for s in sig_statuses):
                overall_sig = "verified"
            else:
                overall_sig = "unverified"
            source = {
                "type": "repomd",
                "repository": self.repository_root(config),
                "repo_root": self.repo_root,
                "release": major,
                "stream": stream,
                "arch": arch,
                "repo_arch": repo_arch,
                "major": major,
                "package_variant": variant["name"],
                "repos": indexes,
                "repo_names": [kind for kind, _b, _r in repos],
                "repo_urls": [base for _k, base, _r in repos],
                "index_urls": [s.get("primary_url") for s in indexes
                               if s.get("primary_url")],
                "metadata_fetched": fetched,
                "metadata_fetched_at": iso_time(fetched),
                "signature": overall_sig,
                "signature_details": {
                    "key_urls": key_urls,
                    "repos": [
                        {"name": s.get("name"),
                         "repository": s.get("repository"),
                         "repomd_signature": s.get("signature")}
                        for s in indexes
                    ],
                },
            }
            meta = {
                "distro": self.name,
                "release": major,
                "stream": stream,
                "arch": arch,
                "repo_arch": repo_arch,
                "suite": suite,
                "fetched": fetched,
                "source": source,
                "package_versions": package_versions,
            }
            atomic_write_json(new_file, {
                "schema": 1, **meta, "packages": packages})
            return packages, meta

    def candidates_for_suite(self, suite, packages, arch="amd64", meta=None,
                             flavors=None):
        return rpm_family_candidates(
            self, suite, packages, arch, meta, flavors,
            RHEL_FAMILY_FLAVOR_FAMILIES, self.label,
            headers_strict_default=True)
    def _pkg_base(self, pkg, cand):
        base = pkg.get("_repo_base")
        if base:
            return base
        if self.repo_root:
            kind = pkg.get("_repo_kind") or "BaseOS"
            return rhel_family_repo_base(
                self.name, cand["release"], kind, cand["repo_arch"])
        fail(f"package {pkg.get('Package')} for {cand['id']} has no "
             f"repository base URL")

    def resolve_packages(self, cand, packages):
        if isinstance(cand.get("_package_map"), dict):
            packages = cand["_package_map"]
        selected = {}
        roles = {}
        core_name = cand["image_pkg"]
        core_pkg = packages.get(core_name)
        if core_pkg is None:
            fail(f"missing {self.label} {core_name} for {cand['id']}")
        selected[core_name] = core_pkg
        roles[core_name] = "image"
        core_evr = cand.get("core_evr") or _pkg_evr(core_pkg)
        devel_name = cand["devel_pkg"]
        devel_pkg = packages.get(devel_name)
        if devel_pkg is None:
            fail(f"missing {self.label} {devel_name} for {cand['id']}")
        if rpm_evr_compare(_pkg_evr(devel_pkg), core_evr) != 0:
            fail(f"{self.label} {devel_name} EVR {_pkg_evr(devel_pkg)} "
                 f"does not match kernel-core EVR {core_evr} for "
                 f"{cand['id']}")
        selected[devel_name] = devel_pkg
        roles[devel_name] = "devel"
        dm_name = cand.get("devel_matched_pkg")
        if dm_name:
            dm_pkg = packages.get(dm_name)
            if dm_pkg is not None and rpm_evr_compare(
                    _pkg_evr(dm_pkg), core_evr) == 0:
                selected[dm_name] = dm_pkg
                roles[dm_name] = "devel_matched"
        headers_name = cand["headers_pkg"]
        headers_pkg = packages.get(headers_name)
        if headers_pkg is None:
            fail(f"missing {self.label} {headers_name} for {cand['id']}")
        if (cand.get("flavor") or DEFAULT_FLAVOR) == DEFAULT_FLAVOR and \
                rpm_evr_compare(_pkg_evr(headers_pkg), core_evr) != 0:
            fail(f"{self.label} {headers_name} EVR "
                 f"{_pkg_evr(headers_pkg)} does not match kernel-core "
                 f"EVR {core_evr} for {cand['id']}")
        selected[headers_name] = headers_pkg
        roles[headers_name] = "headers"
        variant = rhel_family_variant(cand["release"])
        module_records = []
        missing = []

        def add_module(name, role, on_demand=False):
            pkg = packages.get(name) if name else None
            if pkg is None or rpm_evr_compare(
                    _pkg_evr(pkg), core_evr) != 0:
                missing.append(name or role)
                return None
            base = self._pkg_base(pkg, cand)
            rec = make_package_record(
                name, pkg, role, base, downloaded=False)
            rec.update({
                "distro": self.name,
                "release": cand.get("release"),
                "stream": cand.get("stream"),
                "arch": cand.get("arch"),
                "repo_arch": cand.get("repo_arch"),
                "evr": _pkg_evr(pkg),
                "epoch": pkg.get("Epoch"),
                "rpm_version": pkg.get("Ver"),
                "rpm_release": pkg.get("Rel"),
                "repo": pkg.get("_repo_kind"),
                "repos": list(pkg.get("_repos") or []),
                "metadata_only": True,
                "on_demand": bool(on_demand),
                "module_compression": variant["module_compression"],
                "module_suffix": variant["module_suffix"],
            })
            module_records.append(rec)
            return rec

        mod_core_rec = (add_module(cand.get("modules_core_pkg"),
                                   "modules_core")
                        if variant["has_modules_core"] else None)
        mod_rec = add_module(cand.get("modules_pkg"), "modules")
        mod_extra_rec = add_module(
            cand.get("modules_extra_pkg"), "modules_extra",
            on_demand=True)
        module_info = {
            "packages": module_records,
            "primary": mod_core_rec or mod_rec or mod_extra_rec,
            "modules_core": mod_core_rec,
            "modules": mod_rec,
            "modules_extra": mod_extra_rec,
            "missing": missing,
            "variant": variant["name"],
            "modules_in_core": variant["modules_in_core"],
            "modules_in_core_package": (cand.get("image_pkg")
                                         if variant["modules_in_core"]
                                         else None),
            "module_compression": variant["module_compression"],
            "module_suffix": variant["module_suffix"],
            "devel_matched": (selected.get(dm_name)
                              if dm_name and dm_name in selected else None),
        }
        return selected, roles, module_info

    def module_package_lookup(self, data_dir, km):
        # RPM module payloads are extracted during boot-module closure.
        return None

    @staticmethod
    def _record_matches(rec, pkg):
        return package_record_matches(rec, pkg)

    def _manifest_matches(self, km, cand, selected, module_records):
        want = Identity(cand["distro"], cand["release"], cand["stream"],
                        cand.get("flavor") or DEFAULT_FLAVOR,
                        cand["arch"])
        have = normalize_identity(km)
        if have != want:
            return False
        versions = {cand.get("version"), cand.get("meta_version")}
        if km.get("version") not in versions:
            return False
        if km.get("kernel_release") and cand.get("kernel_release") and \
                km["kernel_release"] != cand["kernel_release"]:
            return False
        if not kernel_manifest_complete(km):
            return False
        existing = {}
        for rec in km.get("packages") or []:
            if isinstance(rec, dict) and rec.get("name"):
                existing[rec["name"]] = rec
        for name, pkg in selected.items():
            if not package_record_matches(existing.get(name), pkg):
                return False
        source = km.get("source") if isinstance(km.get("source"), dict) \
            else {}
        old_modules = []
        for rec in (source.get("module_packages") or
                    km.get("module_packages") or []):
            if isinstance(rec, dict) and rec.get("name"):
                old_modules.append(rec)
        if not old_modules:
            primary = (source.get("module_package") or
                       km.get("module_package"))
            if isinstance(primary, dict) and primary.get("name"):
                old_modules.append(primary)
        if not module_records_match(old_modules, module_records):
            return False
        return True

    def _find_existing(self, data_dir, cand, selected, module_records):
        preferred = [cand["id"]] + list(cand.get("legacy_ids") or [])
        return find_matching_extraction(
            Path(data_dir),
            Identity(cand["distro"], cand["release"], cand["stream"],
                     cand.get("flavor") or DEFAULT_FLAVOR, cand["arch"]),
            lambda km: self._manifest_matches(
                km, cand, selected, module_records),
            preferred)

    def fetch(self, args, data_dir, cand, packages, meta=None):
        data_dir = Path(data_dir)
        selected, roles, module_info = self.resolve_packages(cand, packages)
        module_records = module_info["packages"]
        config = self._config(require=False)
        auth = config.get("auth") if self.name == "rhel" else None
        candidate_identity = Identity(
            cand["distro"], cand["release"], cand["stream"],
            cand.get("flavor") or DEFAULT_FLAVOR, cand["arch"])
        lock_name = (f"fetch-{candidate_identity.distro}-"
                     f"{candidate_identity.release}-"
                     f"{candidate_identity.stream}-"
                     f"{candidate_identity.flavor}-"
                     f"{candidate_identity.arch}")
        with FileLock(data_dir, lock_name):
            existing = self._find_existing(
                data_dir, cand, selected, module_records)
            if existing is not None and not getattr(args, "force", False):
                print(f"already fetched: {existing}")
                return existing
            target_id = cand["id"]
            target_dir = data_dir / "kernels" / target_id
            if getattr(args, "force", False) and getattr(args, "id", None):
                try:
                    ref = resolve_kernel(data_dir, args.id)
                    if normalize_identity(ref.identity) == \
                            candidate_identity and \
                            (args.id == ref.id or
                             args.id in ref.legacy_ids or
                             args.id == ref.canonical_id):
                        target_id = ref.id
                        target_dir = ref.dir
                except HarnessError:
                    pass
            staging = make_staging_dir(data_dir, f"kernel-{target_id}-")
            installed = False
            try:
                root = staging / "root"
                root.mkdir(parents=True)
                pkg_cache = cache_pkg_dir(
                    data_dir, cand["distro"], cand["release"],
                    cand["arch"])
                pkg_cache.mkdir(parents=True, exist_ok=True)
                records = []
                total = 0
                for name, pkg in sorted(selected.items()):
                    href = pkg.get("Filename")
                    if not href:
                        fail(f"package {name} has no location in "
                             f"metadata")
                    filename = Path(href).name
                    repo_base = self._pkg_base(pkg, cand)
                    url = join_url(repo_base, href)
                    cache_local = pkg_cache / filename
                    with package_cache_lock(data_dir, cache_local):
                        local = cache_local
                        checksum_info = None
                        expected_size = int_size(pkg.get("Size"))
                        if local.exists():
                            try:
                                checksum_info = verify_file_checksum(
                                    local, pkg, url)
                                if expected_size and \
                                        local.stat().st_size != expected_size:
                                    fail(f"size mismatch for {url}: expected "
                                         f"{expected_size} got "
                                         f"{local.stat().st_size}")
                            except HarnessError:
                                local.unlink(missing_ok=True)
                                checksum_info = None
                        if not local.exists():
                            print(f"downloading {name} "
                                  f"{pkg.get('Version')} "
                                  f"({int_size(pkg.get('Size')) // 1024} "
                                  f"KiB)...", file=sys.stderr)
                            ctype, expected = apt_package_checksum(pkg)
                            if ctype is None:
                                fail(f"package {name} {pkg.get('Version')} "
                                     f"has no checksum; refusing to download "
                                     f"{url}")
                            if ctype not in ("sha256", "sha512"):
                                fail(f"unsupported checksum type '{ctype}' "
                                     f"for package {name} ({url})")
                            sha256 = download(
                                url, local,
                                expected_sha=(expected
                                              if ctype == "sha256" else None),
                                expected_sha512=(expected
                                                 if ctype == "sha512"
                                                 else None),
                                auth=auth)
                            if expected_size and \
                                    local.stat().st_size != expected_size:
                                local.unlink(missing_ok=True)
                                fail(f"size mismatch for {url}: expected "
                                     f"{expected_size} got "
                                     f"{local.stat().st_size}")
                            checksum_info = {
                                "sha256": sha256,
                                "checksum_type": ctype,
                                "checksum": expected,
                            }
                        size = local.stat().st_size
                        sig = rpm_package_signature(local)
                        get_extractor(local).extract(local, root)
                        total += size
                        rec = make_package_record(
                            name, pkg, roles.get(name, "other"), repo_base,
                            downloaded=True,
                            cache_filename=(local.name
                                            if local.parent == pkg_cache
                                            else None),
                            checksum_info=checksum_info)
                        rec.update({
                            "evr": _pkg_evr(pkg),
                            "epoch": pkg.get("Epoch"),
                            "rpm_version": pkg.get("Ver"),
                            "rpm_release": pkg.get("Rel"),
                            "repo": pkg.get("_repo_kind"),
                            "repos": list(pkg.get("_repos") or []),
                            "signature": sig,
                        })
                        try:
                            rec["cache_path"] = str(
                                local.relative_to(data_dir))
                        except ValueError:
                            rec["cache_path"] = str(local)
                        records.append(rec)
                        if not getattr(args, "keep_debs", False):
                            local.unlink(missing_ok=True)
                sym_notes = normalize_symlinks(root)
                fixed_info = normalize_absolute_text_paths(
                    root, RHEL_FAMILY_ABS_PATH_PREFIXES,
                    scope_dirs=("usr/src",),
                    target_root=target_dir / "root")
                disc = discover_rpm_artifacts(
                    root, staging, cand["arch"],
                    kernel_release_hint=cand.get("kernel_release_hint"),
                    label=f"{self.label} {cand['release']} "
                          f"{cand['stream']} {cand['arch']} "
                          f"{cand['kernel_release_hint']}")
                if not (root / "usr/include/linux").is_dir():
                    fail(f"missing /usr/include/linux from {self.label} "
                         f"{cand['headers_pkg']} payload")
                hashes = compute_artifact_hashes(disc)
                fetched = int(time.time())
                variant = rhel_family_variant(cand["release"])
                if variant["modules_in_core"]:
                    module_note = (
                        f"{self.label} major {cand['release']} ships "
                        f"kernel modules inside kernel-core; "
                        f"kernel-modules/kernel-modules-extra are "
                        f"metadata only")
                else:
                    module_note = (
                        f"{self.label} major {cand['release']} splits "
                        f"modules into kernel-modules-core/"
                        f"kernel-modules/kernel-modules-extra; payloads "
                        f"are metadata only")
                extra_fields = {
                    "package_variant": variant["name"],
                    "modules_in_core": variant["modules_in_core"],
                    "module_compression": variant["module_compression"],
                    "module_package_roles": [
                        {"name": rec.get("name"),
                         "role": rec.get("role"),
                         "evr": rec.get("evr"),
                         "on_demand": rec.get("on_demand")}
                        for rec in module_records
                    ],
                }
                manifest = build_fedora_manifest(
                    cand, target_id, target_dir, staging, records,
                    fixed_info, sym_notes, disc, hashes, module_info, meta,
                    fetched=fetched, extracted_at=int(time.time()),
                    distro=self.name,
                    repository_root=self.repository_root(config),
                    extra_notes=[module_note],
                    extra_fields=extra_fields)
                try:
                    atomic_write_json(staging / "manifest.json", manifest)
                except OSError as e:
                    fail(f"cannot write kernel manifest for {target_id}: "
                         f"{e}")
                atomic_install_dir(staging, target_dir, data_dir)
                installed = True
                cleanup_previous_identity_extractions(
                    data_dir, candidate_identity, target_id)
                fixed = fixed_info["count"]
                print(f"fetched {target_id} ({cand['version']})")
                print(f"  vmlinuz:   "
                      f"{disc['vmlinuz_rel'].removeprefix('root/')}")
                print(f"  linux:     {manifest['linux_src']}")
                print(f"  linux-obj: {manifest['linux_obj']}")
                print(f"  rpms:      {len(records)}, "
                      f"{total // (1024 * 1024)} MiB, "
                      f"{fixed} path-fixed files")
                return target_dir
            finally:
                if not installed and staging.exists():
                    shutil.rmtree(staging, ignore_errors=True)


class AlmaLinuxAdapter(RhelFamilyAdapter):
    name = "almalinux"
    label = "AlmaLinux"
    repo_root = ALMALINUX_REPO_ROOT


class RockyLinuxAdapter(RhelFamilyAdapter):
    name = "rocky"
    label = "RockyLinux"
    repo_root = ROCKY_REPO_ROOT


class RhelAdapter(RhelFamilyAdapter):
    name = "rhel"
    label = "RHEL"
    repo_root = None


register_adapter(AlmaLinuxAdapter())
register_adapter(RockyLinuxAdapter())
register_adapter(RhelAdapter())


def load_suite_packages(suite, data_dir, refresh=False, arch="amd64"):
    release, stream = debian_split_suite(suite)
    packages, _meta = get_adapter("debian").load_index(
        data_dir, release, stream, arch, refresh=refresh)
    return packages


def suite_candidates(suite, packages, arch="amd64"):
    return get_adapter("debian").candidates_for_suite(
        suite, packages, arch)


def all_candidates(suites, data_dir, refresh=False, arch="amd64"):
    adapter = get_adapter("debian")
    out = []
    package_maps = {}
    for suite in suites:
        release, stream = adapter.split_suite(suite)
        try:
            pkgs, meta = adapter.load_index(
                data_dir, release, stream, arch, refresh=refresh)
        except HarnessError:
            if suite in DEFAULT_SUITES:
                raise
            print(f"warning: skipping suite {suite}", file=sys.stderr)
            continue
        package_maps[suite] = pkgs
        out.extend(adapter.candidates_for_suite(
            suite, pkgs, arch, meta))
    return out, package_maps


def parse_canonical_kernel_id(distro_name, query_id, arches=CANONICAL_ARCHES):
    """Parse a flavor-aware (or legacy) canonical kernel ID."""
    text = str(query_id or "")
    prefix = f"{distro_name}-"
    if not text.startswith(prefix):
        return None
    rest = text[len(prefix):]
    for arch in sorted(arches, key=len, reverse=True):
        marker = f"-{arch}-"
        idx = rest.find(marker)
        if idx <= 0:
            continue
        head = rest[:idx]
        token = rest[idx + len(marker):]
        if not token:
            continue
        parts = head.split("-")
        if len(parts) < 2:
            continue
        release, stream = parts[0], parts[1]
        flavor = "generic" if len(parts) == 2 else "-".join(parts[2:])
        return release, stream, flavor, arch, token
    return None


def _infer_arch_from_id(adapter, query_id):
    if not query_id:
        return None
    arches = list(dict.fromkeys(list(adapter.arches) +
                                list(CANONICAL_ARCHES)))
    for arch in sorted(arches, key=len, reverse=True):
        if f"-{arch}-" in query_id or query_id.endswith(f"-{arch}"):
            return arch
    return None


def _candidate_context(args, data_dir):
    suite_args = getattr(args, "suite", None) or []
    release_args = getattr(args, "release", None) or []
    stream_args = getattr(args, "stream", None) or []
    distro_args = getattr(args, "distro", None) or []
    arch_args = parse_arch_args(getattr(args, "arch", None))
    query_id = getattr(args, "id", None)
    if distro_args:
        if len(distro_args) > 1:
            fail("fetch accepts a single --distro")
        adapter = get_adapter(distro_args[0])
    elif query_id:
        pref = [d for d in ADAPTERS if query_id.startswith(d + "-")]
        adapter = get_adapter(pref[0]) if len(pref) == 1 \
            else get_adapter("debian")
    else:
        adapter = get_adapter("debian")
    if arch_args:
        if len(arch_args) > 1:
            fail("fetch accepts a single --arch")
        arches = arch_args
    elif query_id:
        inferred = _infer_arch_from_id(adapter, query_id)
        arches = [inferred] if inferred else ["amd64"]
    else:
        arches = ["amd64"]
    flavor_args = getattr(args, "flavor", None)
    if isinstance(flavor_args, str):
        flavor_args = [flavor_args]
    flavor_args = [f for f in (flavor_args or []) if str(f).strip()]
    if len(flavor_args) > 1:
        fail("fetch accepts a single --flavor")
    inferred_flavor = None
    if query_id:
        parsed = parse_canonical_kernel_id(
            adapter.name, query_id, arches=adapter.arches)
        if parsed is not None:
            try:
                inferred_flavor = adapter.canonical_flavor(parsed[2])
            except HarnessError:
                inferred_flavor = None
    if flavor_args:
        flavor = adapter.canonical_flavor(flavor_args[0])
    elif inferred_flavor:
        flavor = inferred_flavor
    else:
        flavor = adapter.default_flavor
    suites = adapter.fetch_suites(
        args, suite_args, release_args, stream_args)
    refresh = bool(getattr(args, "refresh", False))
    all_cands = []
    pkg_maps = {}
    meta_maps = {}
    for arch in arches:
        for suite in suites:
            release, stream = adapter.split_suite(suite)
            try:
                pkgs, meta = adapter.load_index(
                    data_dir, release, stream, arch, refresh=refresh)
            except HarnessError as e:
                if query_id and not suite_args and not release_args:
                    print(f"warning: skipping {adapter.name} {suite} "
                          f"{arch} while resolving --id: {e}",
                          file=sys.stderr)
                    continue
                raise
            cands = adapter.candidates_for_suite(
                suite, pkgs, arch, meta, flavors=[flavor])
            if query_id:
                pinned = adapter.resolve_pinned_candidate(
                    suite, pkgs, arch, meta, query_id)
                if pinned is not None and not any(
                        c.get("id") == pinned.get("id") or
                        query_id == c.get("id") or
                        query_id in (c.get("legacy_ids") or [])
                        for c in cands):
                    cands.append(pinned)
            all_cands.extend(cands)
            pkg_maps[(suite, arch)] = pkgs
            meta_maps[(suite, arch)] = meta
    if not all_cands:
        fail(f"no kernel candidates found in "
             f"{', '.join(suites)}")

    def max_by_version(cands):
        return sorted(
            cands,
            key=functools.cmp_to_key(
                lambda a, b: adapter.compare_candidate_versions(
                    a["version"], b["version"])))[-1]

    if query_id:
        matches = [c for c in all_cands
                   if query_id == c["id"] or
                   query_id in (c.get("legacy_ids") or [])]
        if not matches:
            fail(f"kernel id '{query_id}' not found; run 'list'")
        if len(matches) > 1:
            fail(f"kernel id '{query_id}' is ambiguous; matches: "
                 f"{', '.join(c['id'] for c in matches)}")
        cand = matches[0]
    elif getattr(args, "name", None):
        name = args.name
        matches = [
            c for c in all_cands
            if c["suffix"] == name or
            f"{c['suffix']}-{c['arch']}" == name or c["id"] == name
        ]
        if not matches:
            fail(f"kernel suffix '{name}' not found; run 'list'")
        cand = max_by_version(matches)
    elif getattr(args, "latest", False):
        rhel_infer = (bool(distro_args) and
                      str(distro_args[0]).lower() in RHEL_FAMILY_NAMES)
        if not suite_args and not release_args and not rhel_infer:
            fail("--latest requires --suite or --release")
        cand = max_by_version(all_cands)
    else:
        identity_selected = bool(
            suite_args or release_args or
            (bool(distro_args) and
             str(distro_args[0]).lower() in RHEL_FAMILY_NAMES))
        if identity_selected and len(suites) == 1:
            cand = max_by_version(all_cands)
        else:
            fail("fetch needs --id, or --suite/--release (for the newest "
                 "kernel), --name or --latest")
    key = (cand["suite"], cand["arch"])
    return cand, pkg_maps[key], meta_maps[key], adapter, suites, arches

def find_candidate(args, data_dir):
    cand, packages, _meta, _adapter, _suites, _arches = \
        _candidate_context(args, data_dir)
    return cand, packages


def _candidate_search_text(cand):
    parts = [
        cand.get("id"), cand.get("distro"), cand.get("release"),
        cand.get("stream"), cand.get("arch"), cand.get("suite"),
        cand.get("suffix"), cand.get("version"), cand.get("image_pkg"),
        cand.get("headers_pkg"),
    ] + list(cand.get("legacy_ids") or [])
    return " ".join(str(p) for p in parts if p)



# ---------------------------------------------------------------------------
# Prune: stale temp/part files, expired/corrupt caches and duplicate
# extractions for one identity.  Never touches build/, logs/, userland/ or
# custom kernels, and never removes the sole current extraction.
# ---------------------------------------------------------------------------

def _prune_report(args, count, path, reason, detail=None):
    action = "would remove" if getattr(args, "dry_run", False) else "removed"
    msg = f"{action}: {path} ({reason}"
    if detail:
        msg += f"; {detail}"
    msg += ")"
    print(msg)
    return count + 1


def flavor_matches_value(distro, flavor, wanted):
    if not wanted:
        return True
    have = normalize_flavor(flavor)
    adapter = ADAPTERS.get(str(distro or "").lower())
    for raw in wanted:
        if normalize_flavor(raw) == have:
            return True
        if adapter is not None:
            try:
                if adapter.canonical_flavor(raw) == have:
                    return True
            except HarnessError:
                pass
    return False


def validate_flavor_filters(flavors, context):
    known = set()
    for adapter in ADAPTERS.values():
        known.update(adapter.flavors)
        known.update(adapter.flavor_aliases)
    for flavor in sorted(flavors):
        if flavor not in known:
            fail(f"unsupported flavor '{flavor}' for {context}; "
                 f"supported: {', '.join(sorted(known))}")


def _prune_filters(args):
    raw_distros = getattr(args, "distro", None) or []
    distros = {str(d).strip().lower() for d in raw_distros
               if str(d).strip()}
    adapters = []
    for distro in sorted(distros):
        adapters.append(get_adapter(distro))
    releases = {str(r).strip().lower()
                for r in (getattr(args, "release", None) or [])
                if str(r).strip()}
    streams = {str(st).strip().lower()
               for st in (getattr(args, "stream", None) or [])
               if str(st).strip()}
    arches = set(parse_arch_args(getattr(args, "arch", None)))
    raw_flavors = getattr(args, "flavor", None) or []
    flavors = set()
    for value in raw_flavors:
        raw = str(value).strip().lower()
        if not raw:
            continue
        if not adapters:
            known = set()
            for adapter in ADAPTERS.values():
                known.update(adapter.flavors)
                known.update(adapter.flavor_aliases)
            if raw not in known:
                fail(f"unsupported flavor '{value}' for prune; "
                     f"supported: {', '.join(sorted(known))}")
            flavors.add(raw)
        else:
            for adapter in adapters:
                adapter.canonical_flavor(raw)
            flavors.add(raw)
    return distros, releases, streams, arches, flavors


def _prune_identity_matches(filters, identity, extra_releases=()):
    distros, releases, streams, arches, flavors = filters
    if distros and str(identity.distro).lower() not in distros:
        return False
    if releases:
        names = {str(identity.release).lower()}
        names.update(str(name).lower() for name in extra_releases if name)
        if not (names & releases):
            return False
    if streams and str(identity.stream).lower() not in streams:
        return False
    if arches and str(identity.arch).lower() not in arches:
        return False
    if flavors and not flavor_matches_value(
            identity.distro, identity.flavor, flavors):
        return False
    return True


def _prune_temp_pid(name):
    for marker in (".part.", ".tmp.", ".open."):
        if marker in name:
            tail = name.rsplit(marker, 1)[1]
            if tail.isdigit():
                return int(tail)
    match = re.search(r"-(\d+)-[A-Za-z0-9_]+$", name)
    if match:
        pid = int(match.group(1))
        if 0 < pid <= 4194304:
            return pid
    return None


def _prune_age(path):
    try:
        return time.time() - path.lstat().st_mtime
    except OSError:
        return None


def _prune_stale_temp(args, data_dir, filters, stale_age):
    count = 0
    tmp_root = data_dir / "cache" / "tmp"
    if tmp_root.is_dir():
        for entry in sorted(tmp_root.iterdir()):
            pid = _prune_temp_pid(entry.name)
            if pid and pid_alive(pid):
                continue
            age = _prune_age(entry)
            if age is None or age < stale_age:
                continue
            if not getattr(args, "dry_run", False):
                try:
                    if entry.is_dir() and not entry.is_symlink():
                        shutil.rmtree(entry)
                    else:
                        entry.unlink(missing_ok=True)
                except OSError as e:
                    print(f"warning: cannot remove stale temp {entry}: {e}",
                          file=sys.stderr)
                    continue
            count = _prune_report(args, count, entry, "stale-temp")
    for sub in ("pkgs", "meta", "index", "debs"):
        root = data_dir / "cache" / sub
        if not root.is_dir():
            continue
        for dirpath, _dirnames, filenames in os.walk(root):
            for filename in sorted(filenames):
                if not (filename.endswith(".part") or ".part." in filename or
                        ".tmp." in filename or ".open." in filename):
                    continue
                path = Path(dirpath) / filename
                if path.is_symlink():
                    continue
                pid = _prune_temp_pid(filename)
                if pid and pid_alive(pid):
                    continue
                age = _prune_age(path)
                if age is None or age < stale_age:
                    continue
                if not getattr(args, "dry_run", False):
                    try:
                        path.unlink(missing_ok=True)
                    except OSError as e:
                        print(f"warning: cannot remove stale partial "
                              f"{path}: {e}", file=sys.stderr)
                        continue
                reason = ("stale-part" if ".part" in filename else
                          ("stale-open" if ".open." in filename
                           else "stale-tmp"))
                count = _prune_report(args, count, path, reason)
    return count


def _prune_index_lock_name(distro, release, arch, stream):
    if distro == "debian":
        return f"index-debian-{release}-{arch}-{stream}"
    if distro == "ubuntu":
        return f"index-ubuntu-{release}-{arch}"
    if distro == "fedora":
        return f"index-fedora-{release}-{arch}-{stream}"
    if distro in RHEL_FAMILY_NAMES:
        return f"index-{distro}-{release}-{arch}-{stream}"
    return None


def _prune_index_identity(data_dir, path):
    rel = path.relative_to(data_dir / "cache" / "index")
    parts = rel.parts
    if len(parts) == 1 and path.suffix == ".json":
        suite = path.stem
        release, stream = debian_split_suite(suite)
        return "debian", release, stream, "amd64", suite
    if len(parts) == 4 and parts[3].endswith(".json"):
        return (parts[0], parts[1], parts[3][:-len(".json")], parts[2],
                None)
    return None


def _prune_classify_index(path):
    try:
        obj = json.loads(path.read_text())
    except (OSError, ValueError) as e:
        return "corrupt-index", str(e)
    if not isinstance(obj, dict) or not isinstance(obj.get("packages"), dict):
        return "corrupt-index", "missing package map"
    if not file_is_fresh(path):
        return "stale-index", "older than 24h"
    return None, None


def _prune_classify_meta_dir(directory):
    files = []
    for path in directory.rglob("*"):
        if path.is_file() or path.is_symlink():
            files.append(path)
    if not files:
        return "empty-meta", "no cached files"
    for path in files:
        if path.name.endswith(".json"):
            try:
                json.loads(path.read_text())
            except (OSError, ValueError) as e:
                return "corrupt-meta", f"{path.name}: {e}"
        elif path.name == "repomd.xml":
            try:
                ET.fromstring(path.read_bytes())
            except (OSError, ET.ParseError) as e:
                return "corrupt-meta", f"repomd.xml: {e}"
    newest = 0.0
    for path in files:
        try:
            newest = max(newest, path.lstat().st_mtime)
        except OSError:
            pass
    if time.time() - newest >= INDEX_TTL:
        return "stale-meta", "older than 24h"
    return None, None


def _prune_classify_json(path):
    try:
        obj = json.loads(path.read_text())
    except (OSError, ValueError) as e:
        return "corrupt-metadata", str(e)
    if not isinstance(obj, (dict, list)):
        return "corrupt-metadata", "unexpected JSON type"
    if not file_is_fresh(path):
        return "stale-metadata", "older than 24h"
    return None, None


def _prune_remove_dir(data_dir, path):
    trash_root = data_dir / "cache" / "tmp"
    trash_root.mkdir(parents=True, exist_ok=True)
    trash = trash_root / f"removed-{path.name}-{time.time_ns()}"
    _move_dir(path, trash)
    try:
        if trash.is_dir() and not trash.is_symlink():
            shutil.rmtree(trash)
        else:
            trash.unlink(missing_ok=True)
    except OSError as e:
        print(f"warning: could not delete pruned path {trash}: {e}",
              file=sys.stderr)


def _prune_caches(args, data_dir, filters):
    count = 0
    distros, releases, streams, arches, flavors = filters
    index_root = data_dir / "cache" / "index"
    if index_root.is_dir():
        for path in sorted(index_root.rglob("*.json")):
            if not (path.is_file() or path.is_symlink()):
                continue
            ident = _prune_index_identity(data_dir, path)
            if ident is None:
                continue
            distro, release, stream, arch, _suite = ident
            identity = Identity(distro, release, stream,
                                DEFAULT_FLAVOR, arch)
            if not _prune_identity_matches(filters, identity):
                continue
            reason, detail = _prune_classify_index(path)
            if reason is None:
                continue
            lock_name = _prune_index_lock_name(
                distro, release, arch, stream)
            context = (FileLock(data_dir, lock_name) if lock_name
                       else contextlib.nullcontext())
            with context:
                if not path.exists() and not path.is_symlink():
                    continue
                reason, detail = _prune_classify_index(path)
                if reason is None:
                    continue
                if not args.dry_run:
                    try:
                        path.unlink(missing_ok=True)
                    except OSError as e:
                        print(f"warning: cannot remove {path}: {e}",
                              file=sys.stderr)
                        continue
                count = _prune_report(args, count, path, reason, detail)

    meta_root = data_dir / "cache" / "meta"
    if meta_root.is_dir():
        discovery = [
            ("ubuntu", "ubuntu/series.json",
             "meta-ubuntu-launchpad-series"),
            ("fedora", "fedora/releases.json",
             "meta-fedora-bodhi-releases"),
            ("fedora", "fedora/bodhi.json",
             "meta-fedora-bodhi-releases"),
            ("almalinux", "almalinux/releases.json",
             "meta-almalinux-releases"),
            ("rocky", "rocky/releases.json", "meta-rocky-releases"),
            ("rhel", "rhel/releases.json", "meta-rhel-releases"),
        ]
        for distro, rel_path, lock_name in discovery:
            if releases or streams or arches:
                continue
            if distros and distro not in distros:
                continue
            path = meta_root / rel_path
            if not (path.is_file() or path.is_symlink()):
                continue
            reason, detail = _prune_classify_json(path)
            if reason is None:
                continue
            with FileLock(data_dir, lock_name):
                if not (path.is_file() or path.is_symlink()):
                    continue
                reason, detail = _prune_classify_json(path)
                if reason is None:
                    continue
                if not args.dry_run:
                    try:
                        path.unlink(missing_ok=True)
                    except OSError as e:
                        print(f"warning: cannot remove {path}: {e}",
                              file=sys.stderr)
                        continue
                count = _prune_report(args, count, path, reason, detail)

        # Identity-specific metadata: <distro>/<release>/<arch>/<subdir>
        for distro_dir in sorted(meta_root.iterdir()):
            if not distro_dir.is_dir() or distro_dir.is_symlink():
                continue
            distro = distro_dir.name
            if distro not in ADAPTERS:
                continue
            for release_dir in sorted(distro_dir.iterdir()):
                if not release_dir.is_dir() or release_dir.is_symlink():
                    continue
                for arch_dir in sorted(release_dir.iterdir()):
                    if not arch_dir.is_dir() or arch_dir.is_symlink():
                        continue
                    for meta_dir in sorted(arch_dir.iterdir()):
                        if not meta_dir.is_dir() or meta_dir.is_symlink():
                            continue
                        release = release_dir.name
                        arch = arch_dir.name
                        subdir = meta_dir.name
                        try:
                            canonical_arch(arch)
                        except HarnessError:
                            continue
                        extra_releases = []
                        if distro == "ubuntu":
                            pocket = subdir
                            try:
                                pocket_obj = json.loads(
                                    (meta_dir / "index.json").read_text())
                                series = pocket_obj.get("series")
                                if series:
                                    extra_releases.append(series)
                            except (OSError, ValueError):
                                pass
                            if pocket == "backports":
                                stream = "backports"
                                if streams and "backports" not in streams:
                                    continue
                            elif pocket in ("release", "updates",
                                            "security"):
                                stream = "ga"
                                if streams and not (
                                        streams & {"ga", "hwe", "default"}):
                                    continue
                            else:
                                continue
                        elif distro == "debian":
                            stream = subdir
                            if stream not in ("default", "backports"):
                                continue
                        elif distro == "fedora":
                            if subdir not in ("ga", "updates"):
                                continue
                            stream = "default"
                        elif distro in RHEL_FAMILY_NAMES:
                            if subdir == "keys":
                                continue
                            stream = "default"
                        else:
                            continue
                        identity = Identity(
                            distro, release, stream, DEFAULT_FLAVOR,
                            canonical_arch(arch))
                        if not _prune_identity_matches(
                                filters, identity, extra_releases):
                            continue
                        reason, detail = _prune_classify_meta_dir(meta_dir)
                        if reason is None:
                            continue
                        lock_name = _prune_index_lock_name(
                            distro, release, arch, stream)
                        if distro == "ubuntu":
                            lock_name = f"index-ubuntu-{release}-{arch}"
                        context = (FileLock(data_dir, lock_name)
                                   if lock_name
                                   else contextlib.nullcontext())
                        with context:
                            if not meta_dir.exists():
                                continue
                            reason, detail = _prune_classify_meta_dir(
                                meta_dir)
                            if reason is None:
                                continue
                            if not args.dry_run:
                                try:
                                    _prune_remove_dir(data_dir, meta_dir)
                                except OSError as e:
                                    print(f"warning: cannot remove "
                                          f"{meta_dir}: {e}",
                                          file=sys.stderr)
                                    continue
                            count = _prune_report(
                                args, count, meta_dir, reason, detail)
    return count


def _prune_version_compare(adapter, km_a, km_b):
    va = str(km_a.get("version") or km_a.get("kernel_release") or "")
    vb = str(km_b.get("version") or km_b.get("kernel_release") or "")
    if adapter is not None:
        try:
            return adapter.compare_candidate_versions(va, vb)
        except (HarnessError, ValueError):
            pass
    return (va > vb) - (va < vb)


def _prune_duplicate_extractions(args, data_dir, filters):
    count = 0
    groups = {}
    for kernel_dir in iter_kernel_dirs(data_dir):
        if kernel_dir.is_symlink():
            continue
        try:
            km = _load_manifest_file(kernel_dir)
        except HarnessError as e:
            print(f"warning: skipping unreadable kernel manifest "
                  f"{kernel_dir}: {e}", file=sys.stderr)
            continue
        distro = str(km.get("distro") or "")
        if distro == "custom" or distro not in ADAPTERS:
            continue
        identity = normalize_identity(km["identity"])
        if not _prune_identity_matches(
                filters, identity, (km.get("series"),)):
            continue
        groups.setdefault(identity, []).append(kernel_dir)
    for identity in sorted(groups):
        adapter = ADAPTERS.get(identity.distro)
        lock_name = (f"fetch-{identity.distro}-{identity.release}-"
                     f"{identity.stream}-{identity.flavor}-"
                     f"{identity.arch}")
        with FileLock(data_dir, lock_name):
            entries = []
            for kernel_dir, km in list_identity_extractions(
                    data_dir, identity):
                if not _prune_identity_matches(
                        filters, identity, (km.get("series"),)):
                    continue
                entries.append((kernel_dir, km))
            if len(entries) <= 1:
                continue

            def compare_entries(a, b):
                dir_a, km_a = a
                dir_b, km_b = b
                cmp = _prune_version_compare(adapter, km_a, km_b)
                if cmp:
                    return -cmp
                canon_a = dir_a.name == km_a.get("canonical_id")
                canon_b = dir_b.name == km_b.get("canonical_id")
                if canon_a != canon_b:
                    return -1 if canon_a else 1
                fa = km_a.get("fetched_at") or km_a.get("fetched") or 0
                fb = km_b.get("fetched_at") or km_b.get("fetched") or 0
                try:
                    fa, fb = int(fa), int(fb)
                except (TypeError, ValueError):
                    fa = fb = 0
                if fa != fb:
                    return -1 if fa > fb else 1
                if dir_a.name != dir_b.name:
                    return -1 if dir_a.name < dir_b.name else 1
                return 0

            entries.sort(key=functools.cmp_to_key(compare_entries))
            keep_dir = entries[0][0]
            include_pinned = bool(getattr(args, "include_pinned", False))
            for kernel_dir, _km in entries[1:]:
                if is_pinned_kernel(kernel_dir) and not include_pinned:
                    print(f"skipped: {kernel_dir} (pinned "
                          f"duplicate-extraction; pass --include-pinned "
                          f"to allow)")
                    continue
                if args.dry_run:
                    count = _prune_report(
                        args, count, kernel_dir, "duplicate-extraction",
                        f"identity {identity}, keeping {keep_dir.name}")
                    continue
                try:
                    remove_kernel_extraction(data_dir, kernel_dir)
                except OSError as e:
                    print(f"warning: cannot remove duplicate extraction "
                          f"{kernel_dir}: {e}", file=sys.stderr)
                    continue
                count = _prune_report(
                    args, count, kernel_dir, "duplicate-extraction",
                    f"identity {identity}, keeping {keep_dir.name}")
    return count


def _unpublished_suite(identity):
    if identity.distro == "debian":
        if identity.stream == "default":
            return identity.release
        return f"{identity.release}-{identity.stream}"
    return f"{identity.release}-{identity.stream}"


def _load_cached_index_only(adapter, data_dir, identity):
    data_dir = Path(data_dir)
    arch = canonical_arch(identity.arch)
    adapter.validate_stream(identity.stream)
    paths = [cache_index_path(data_dir, adapter.name, identity.release,
                              arch, identity.stream)]
    if adapter.name == "debian" and arch == "amd64":
        paths.append(data_dir / "cache" / "index" /
                     f"{_unpublished_suite(identity)}.json")
    path = next((p for p in paths if p.is_file()), None)
    if path is None:
        fail(f"offline: no cached index for {adapter.name} "
             f"{identity.release}/{identity.stream}/{arch} "
             f"(checked {', '.join(str(p) for p in paths)})")
    try:
        obj = json.loads(path.read_text())
    except (OSError, ValueError) as e:
        fail(f"offline: cannot read cached index {path}: {e}")
    packages = obj.get("packages")
    if not isinstance(packages, dict):
        fail(f"offline: cached index {path} has no package map")
    meta = {
        "distro": adapter.name,
        "release": identity.release,
        "stream": identity.stream,
        "arch": arch,
        "suite": obj.get("suite") or _unpublished_suite(identity),
        "fetched": obj.get("fetched"),
        "source": obj.get("source") if isinstance(obj.get("source"), dict)
        else {},
    }
    for key in ("series", "repo_arch", "package_versions", "distro_arch"):
        if key in obj:
            meta[key] = obj[key]
    if adapter.name == "ubuntu" and not meta.get("series"):
        series_dir = (data_dir / "cache" / "meta" / "ubuntu" /
                      "series.json")
        try:
            series_obj = json.loads(series_dir.read_text())
            for entry in series_obj.get("series") or []:
                if str(entry.get("version")) == str(identity.release):
                    meta["series"] = entry.get("name")
                    break
        except (OSError, ValueError):
            pass
    return packages, meta


def _load_unpublished_index(adapter, data_dir, identity, offline, refresh):
    if offline:
        if refresh:
            fail("--offline cannot be combined with --refresh")
        return _load_cached_index_only(adapter, data_dir, identity)
    return adapter.load_index(
        data_dir, identity.release, identity.stream, identity.arch,
        refresh=refresh)


def _kernel_matches_published_candidate(kernel_dir, km, cand):
    kernel_dir = Path(kernel_dir)
    if normalize_identity(km).flavor != normalize_flavor(
            cand.get("flavor")):
        return False
    km_names = {kernel_dir.name, km.get("id"), km.get("canonical_id")}
    km_names.update(km.get("legacy_ids") or [])
    cand_names = {cand.get("id"), cand.get("canonical_id")}
    cand_names.update(cand.get("legacy_ids") or [])
    left = {str(n) for n in km_names if n}
    right = {str(n) for n in cand_names if n}
    if left & right:
        return True
    cand_suffix = cand.get("suffix")
    km_suffix = km.get("suffix")
    if cand_suffix and km_suffix and str(cand_suffix) == str(km_suffix):
        return True
    cand_rel = cand.get("kernel_release") or cand.get("kernel_release_hint")
    km_rel = km.get("kernel_release")
    if cand_rel and km_rel and str(cand_rel) == str(km_rel):
        return True
    return False


def _prune_unpublished(args, data_dir, filters):
    data_dir = Path(data_dir)
    offline = bool(getattr(args, "offline", False))
    refresh = bool(getattr(args, "refresh", False))
    include_pinned = bool(getattr(args, "include_pinned", False))
    if offline and refresh:
        fail("--offline cannot be combined with --refresh")
    groups = {}
    for kernel_dir in iter_kernel_dirs(data_dir):
        if kernel_dir.is_symlink():
            continue
        try:
            km = _load_manifest_file(kernel_dir)
        except HarnessError as e:
            print(f"warning: skipping unreadable kernel manifest "
                  f"{kernel_dir}: {e}", file=sys.stderr)
            continue
        distro = str(km.get("distro") or "")
        if distro == "custom":
            continue
        if distro not in ADAPTERS:
            print(f"skipped: source {distro or 'unknown'} for "
                  f"{kernel_dir} is unsupported; preserving extraction")
            continue
        identity = normalize_identity(km["identity"])
        if not _prune_identity_matches(
                filters, identity, (km.get("series"),)):
            continue
        groups.setdefault(identity, []).append((kernel_dir, km))
    count = 0
    for identity in sorted(groups):
        entries = groups[identity]
        adapter = ADAPTERS.get(identity.distro)
        suite = _unpublished_suite(identity)
        try:
            pkgs, meta = _load_unpublished_index(
                adapter, data_dir, identity, offline, refresh)
            if isinstance(pkgs, dict) and not pkgs:
                cands = []
            else:
                cands = adapter.candidates_for_suite(
                    suite, pkgs, identity.arch, meta)
        except HarnessError as e:
            names = ", ".join(d.name for d, _km in entries)
            print(f"skipped: source {identity} unavailable/unverified: "
                  f"{e}; preserving {len(entries)} extraction(s): "
                  f"{names}")
            continue
        for kernel_dir, km in entries:
            if any(_kernel_matches_published_candidate(
                    kernel_dir, km, cand) for cand in cands):
                continue
            if is_pinned_kernel(kernel_dir) and not include_pinned:
                print(f"skipped: {kernel_dir} (pinned unpublished kernel; "
                      f"pass --include-pinned to allow, or keep it pinned)")
                continue
            if args.dry_run:
                count = _prune_report(
                    args, count, kernel_dir, "unpublished-identity",
                    f"identity {identity}, not published by {suite}")
                continue
            try:
                remove_kernel_extraction(data_dir, kernel_dir)
            except OSError as e:
                print(f"warning: cannot remove unpublished extraction "
                      f"{kernel_dir}: {e}", file=sys.stderr)
                continue
            count = _prune_report(
                args, count, kernel_dir, "unpublished-identity",
                f"identity {identity}, not published by {suite}")
    return count


def cmd_prune(args):
    data_dir = Path(args.data_dir)
    filters = _prune_filters(args)
    stale_age = float(getattr(args, "stale_age", PRUNE_STALE_AGE))
    if stale_age < 0:
        fail("--stale-age must be non-negative")
    offline = bool(getattr(args, "offline", False))
    refresh = bool(getattr(args, "refresh", False))
    if offline and not getattr(args, "unpublished", False):
        fail("--offline requires --unpublished")
    if offline and refresh:
        fail("--offline cannot be combined with --refresh")
    count = 0
    count += _prune_stale_temp(args, data_dir, filters, stale_age)
    if getattr(args, "unpublished", False):
        count += _prune_unpublished(args, data_dir, filters)
    count += _prune_caches(args, data_dir, filters)
    count += _prune_duplicate_extractions(args, data_dir, filters)
    if count == 0:
        print("prune: nothing to remove")
    else:
        suffix = " (dry-run)" if getattr(args, "dry_run", False) else ""
        print(f"prune: {count} removal(s){suffix}")


# ---------------------------------------------------------------------------
# Clean: deliberate deletion of selected runtime data categories.
# Every target is constrained to known paths under the configured data root;
# escaping symlinks and active guests/locks are skipped or refused.
# ---------------------------------------------------------------------------

CLEAN_SCOPES = (
    "logs", "builds", "kernels", "packages", "images", "indexes",
    "temp", "userland", "run", "share", "ssh", "all",
)
CLEAN_ALL_SCOPES = (
    "logs", "builds", "kernels", "packages", "images", "indexes",
    "temp", "userland", "run", "share", "ssh",
)
CLEAN_SCOPE_FILTERS = {
    "logs": {"distro", "release", "stream", "arch", "flavor", "kernel",
             "label", "older_than"},
    "builds": {"distro", "release", "stream", "arch", "flavor", "kernel",
               "label", "older_than"},
    "kernels": {"distro", "release", "stream", "arch", "flavor", "kernel",
                "older_than"},
    "packages": {"distro", "release", "arch", "older_than"},
    "images": {"arch", "older_than"},
    "indexes": {"distro", "release", "stream", "arch", "older_than"},
    "temp": {"older_than"},
    "userland": {"label", "older_than"},
    "run": {"kernel", "older_than"},
    "share": {"older_than"},
    "ssh": {"older_than"},
}
CLEAN_IMAGE_NAMES = (
    "init", "init.stamp", "busybox", "dropbear", "qga", "rootfs",
    "rootfs.stamp",
)
CLEAN_OUTER_IMAGES = ("boot-images", "tool-libs")


def parse_older_than(value):
    if value is None:
        return None
    if isinstance(value, (int, float)):
        if value < 0:
            fail("--older-than must be non-negative")
        return float(value)
    raw = str(value).strip().lower()
    m = re.fullmatch(r"(\d+(?:\.\d+)?)([smhdw]?)", raw)
    if not m:
        fail(f"invalid --older-than '{value}'; use seconds or a suffix "
             f"s/m/h/d/w (for example 3600, 24h, 7d)")
    mult = {"": 1.0, "s": 1.0, "m": 60.0, "h": 3600.0, "d": 86400.0,
            "w": 604800.0}[m.group(2)]
    return float(m.group(1)) * mult


def _clean_filter_name(name):
    return "--" + name.replace("_", "-")


def _clean_parse_filters(args):
    distros = {str(d).strip().lower() for d in
               (getattr(args, "distro", None) or []) if str(d).strip()}
    known = set(ADAPTERS) | {"custom"}
    for distro in sorted(distros):
        if distro not in known:
            fail(f"unknown distro '{distro}' for clean; supported: "
                 f"{', '.join(sorted(known))}")
    releases = {str(r).strip().lower() for r in
                (getattr(args, "release", None) or []) if str(r).strip()}
    streams = {str(s).strip().lower() for s in
               (getattr(args, "stream", None) or []) if str(s).strip()}
    arches = set(parse_arch_args(getattr(args, "arch", None)))
    flavors = {str(f).strip().lower() for f in
               (getattr(args, "flavor", None) or []) if str(f).strip()}
    if flavors:
        validate_flavor_filters(flavors, "clean")
    kernels = [str(k).strip() for k in
               (getattr(args, "kernel", None) or []) if str(k).strip()]
    labels = [str(l).strip() for l in
              (getattr(args, "label", None) or []) if str(l).strip()]
    older = parse_older_than(getattr(args, "older_than", None))
    present = set()
    if distros:
        present.add("distro")
    if releases:
        present.add("release")
    if streams:
        present.add("stream")
    if arches:
        present.add("arch")
    if flavors:
        present.add("flavor")
    if kernels:
        present.add("kernel")
    if labels:
        present.add("label")
    if older is not None:
        present.add("older_than")
    return {
        "distros": distros,
        "releases": releases,
        "streams": streams,
        "arches": arches,
        "flavors": flavors,
        "kernels": kernels,
        "labels": labels,
        "older_than": older,
        "present": present,
    }


def _clean_has_identity_filters(filters):
    return bool(filters["distros"] or filters["releases"] or
                filters["streams"] or filters["arches"] or
                filters["flavors"])


def _clean_validate_scope_filters(scope, filters):
    if scope == "all":
        return
    allowed = CLEAN_SCOPE_FILTERS[scope]
    unsupported = sorted(filters["present"] - allowed)
    if unsupported:
        fail(f"clean {scope} does not support filter(s): " +
             ", ".join(_clean_filter_name(n) for n in unsupported))


def _clean_validate_flags(args, scope):
    if getattr(args, "include_pinned", False) and scope not in (
            "kernels", "all"):
        fail(f"--include-pinned is only valid with clean kernels or "
             f"clean all (not clean {scope})")
    if getattr(args, "include_ssh_keys", False) and scope not in (
            "ssh", "all"):
        fail(f"--include-ssh-keys is only valid with clean all or "
             f"clean ssh (not clean {scope})")


def _clean_validate_data_root(data_dir):
    root = Path(data_dir).expanduser().resolve()
    home = Path.home().resolve()
    repo = SCRIPT_DIR.resolve()
    if root.exists() and not root.is_dir():
        fail(f"clean data directory is not a directory: {root}")
    protected = {
        Path("/"), Path("/home"), Path("/root"), Path("/usr"), Path("/etc"),
        Path("/var"), Path("/tmp"), Path("/opt"), Path("/boot"),
        Path("/bin"), Path("/sbin"), Path("/lib"), Path("/lib64"),
        Path("/proc"), Path("/sys"), Path("/dev"), Path("/run"),
    }
    if root in protected:
        fail(f"refusing dangerous data directory for clean: {root}")
    if root == home or root.parent in (Path("/home"), Path("/root")):
        fail(f"refusing home directory as clean data directory: {root}")
    if root == repo or root in repo.parents:
        fail(f"refusing repository/source path as clean data directory: "
             f"{root}")
    try:
        rel = root.relative_to(repo)
    except ValueError:
        rel = None
    if rel is not None:
        parts = rel.parts
        allowed = ((parts and parts[0] == "data") or
                   (len(parts) >= 2 and parts[:2] == ("tests", "tmp")))
        if not allowed:
            fail(f"refusing clean data directory inside repository "
                 f"source tree: {root}")
    for marker in (".git", "kernel-harness.py", "configure.ac"):
        if (root / marker).exists():
            fail(f"refusing repository/source-like path as clean data "
                 f"directory: {root}")
    return root


def _clean_within(child, root):
    try:
        Path(child).resolve(strict=False).relative_to(Path(root).resolve())
        return True
    except (ValueError, OSError, RuntimeError):
        return False


def _clean_is_ancestor(ancestor, path):
    ancestor = Path(ancestor)
    path = Path(path)
    if ancestor == path:
        return True
    try:
        path.relative_to(ancestor)
        return True
    except ValueError:
        return False


def _clean_target_ok(root, target):
    root = Path(root).resolve()
    target = Path(target)
    if not target.is_absolute():
        target = root / target
    try:
        rel = target.relative_to(root)
    except ValueError:
        return False, "outside data directory"
    if not rel.parts or any(p in ("", ".", "..") for p in rel.parts):
        return False, "invalid target path"
    cur = root
    for part in rel.parts[:-1]:
        cur = cur / part
        if cur.is_symlink():
            if not _clean_within(cur, root):
                return False, "symlink escapes data directory"
            return False, "refusing to traverse symlink in target path"
    if target.is_symlink() and not _clean_within(target, root):
        return False, "symlink escapes data directory"
    if not _clean_within(target, root):
        return False, "path resolves outside data directory"
    return True, None


def _clean_scan_escaping(root, target):
    root = Path(root).resolve()
    target = Path(target)
    found = []
    if target.is_symlink():
        if not _clean_within(target, root):
            found.append(target)
        return found
    if not target.is_dir():
        return found
    for dirpath, dirnames, filenames in os.walk(str(target),
                                               followlinks=False):
        for name in list(dirnames) + list(filenames):
            p = Path(dirpath) / name
            if p.is_symlink() and not _clean_within(p, root):
                found.append(p)
    return found


def _clean_new_plan():
    return {
        "entries": [],
        "entry_paths": set(),
        "skipped": [],
        "skip_keys": set(),
        "notes": [],
        "note_keys": set(),
        "final_cleanup": [],
    }


def _clean_note(plan, message):
    if message not in plan["note_keys"]:
        plan["note_keys"].add(message)
        plan["notes"].append(message)


def _clean_skip(plan, path, reason):
    key = (str(path), str(reason))
    if key in plan["skip_keys"]:
        return
    plan["skip_keys"].add(key)
    plan["skipped"].append((Path(path), reason))


def _clean_add_entry(plan, root, path, reason, cleanup_root=None,
                     lock_check=False):
    path = Path(path)
    if path in plan["entry_paths"]:
        return
    for existing in plan["entries"]:
        epath = existing["path"]
        if _clean_is_ancestor(epath, path):
            return
    for existing in list(plan["entries"]):
        epath = existing["path"]
        if _clean_is_ancestor(path, epath):
            plan["entries"].remove(existing)
            plan["entry_paths"].discard(epath)
    ok, why = _clean_target_ok(root, path)
    if not ok:
        _clean_skip(plan, path, why)
        return
    if not (path.exists() or path.is_symlink()):
        return
    for bad in _clean_scan_escaping(root, path):
        _clean_skip(plan, bad, "symlink escapes data directory")
    plan["entries"].append({
        "path": path,
        "reason": reason,
        "cleanup_root": Path(cleanup_root) if cleanup_root is not None
        else None,
        "lock_check": bool(lock_check),
    })
    plan["entry_paths"].add(path)


def _clean_older_ok(path, older_than):
    if older_than is None:
        return True
    try:
        age = time.time() - Path(path).lstat().st_mtime
    except OSError:
        return False
    return age > older_than


def _clean_ident_matches(filters, distro, release, stream, arch):
    if filters["distros"] and str(distro or "").lower() not in \
            filters["distros"]:
        return False
    if filters["releases"] and str(release or "").lower() not in \
            filters["releases"]:
        return False
    if filters["streams"]:
        if stream is None or str(stream).lower() not in filters["streams"]:
            return False
    if filters["arches"]:
        if arch is None or str(arch).lower() not in filters["arches"]:
            return False
    return True


def _clean_kernel_catalog(data_dir):
    catalog = {}
    aliases = {}
    kroot = Path(data_dir) / "kernels"
    if not kroot.is_dir() or kroot.is_symlink():
        return catalog, aliases
    for d in sorted(kroot.iterdir(), key=lambda p: p.name):
        if not d.is_dir() or d.is_symlink():
            continue
        pinned = is_pinned_kernel(d)
        km = None
        error = None
        if (d / "manifest.json").is_file():
            try:
                km = _load_manifest_file(d)
            except HarnessError as e:
                error = str(e)
        names = {d.name}
        if km is not None:
            for name in ([km.get("id"), km.get("canonical_id")] +
                         list(km.get("legacy_ids") or [])):
                if name:
                    names.add(str(name))
        entry = {
            "path": d,
            "name": d.name,
            "km": km,
            "error": error,
            "names": names,
            "pinned": pinned,
        }
        catalog[d.name] = entry
        for name in names:
            aliases.setdefault(name, set()).add(d.name)
    return catalog, aliases


def _clean_allowed_kernel_names(filters, catalog, aliases):
    if not filters["kernels"]:
        return None, set()
    names = set()
    dirs = set()
    for req in filters["kernels"]:
        req = str(req)
        names.add(req)
        if req in catalog:
            dirs.add(req)
        for dname in aliases.get(req, ()):
            dirs.add(dname)
    for dname in dirs:
        names.add(dname)
        entry = catalog.get(dname)
        if entry is not None:
            names.update(entry["names"])
    return names, dirs


def _clean_kernel_meta_matches(km, filters):
    if not _clean_has_identity_filters(filters):
        return True
    if km is None:
        return False
    if filters["distros"] and \
            str(km.get("distro") or "").lower() not in filters["distros"]:
        return False
    if filters["releases"] and \
            str(km.get("release") or "").lower() not in filters["releases"]:
        return False
    if filters["streams"] and \
            str(km.get("stream") or "").lower() not in filters["streams"]:
        return False
    if filters["arches"] and \
            str(km.get("arch") or "").lower() not in filters["arches"]:
        return False
    if filters["flavors"]:
        if not flavor_matches_value(
                km.get("distro"), km.get("flavor"), filters["flavors"]):
            return False
    return True


def _clean_known_owner(name, catalog):
    matches = []
    for entry in catalog.values():
        for n in entry["names"]:
            if n and (name == n or name.startswith(n + "-")):
                matches.append((len(n), entry["name"], entry))
    if not matches:
        return None, None
    matches.sort(key=lambda item: (-item[0], item[1]))
    return matches[0][2], matches[0][1]


def _clean_collect_logs(plan, root, filters, catalog, allowed_names):
    lroot = root / "logs"
    if not (lroot.exists() or lroot.is_symlink()):
        return
    if not filters["present"]:
        _clean_add_entry(plan, root, lroot, "logs")
        return
    if lroot.is_symlink() or not lroot.is_dir():
        _clean_add_entry(plan, root, lroot, "logs")
        return
    for child in sorted(lroot.iterdir(), key=lambda p: p.name):
        name = child.name
        owner = None
        owner_name = None
        if allowed_names is not None:
            if not any(name == n or name.startswith(n + "-")
                       for n in allowed_names):
                continue
        if (_clean_has_identity_filters(filters) or filters["labels"]):
            owner, owner_name = _clean_known_owner(name, catalog)
            if owner is None:
                continue
            if _clean_has_identity_filters(filters) and \
                    not _clean_kernel_meta_matches(owner["km"], filters):
                continue
            if filters["labels"] and owner_name:
                rest = name[len(owner_name):].lstrip("-")
                if not any(rest == label or
                           rest.startswith(label + "-") or
                           rest.startswith(label + ".")
                           for label in filters["labels"]):
                    continue
        if not _clean_older_ok(child, filters["older_than"]):
            continue
        _clean_add_entry(plan, root, child, "log",
                         cleanup_root=lroot)


def _clean_is_recipe_container(path, recipe_names):
    if not path.is_dir() or path.is_symlink():
        return False
    if path.name not in recipe_names:
        return False
    if (path / "manifest.json").exists() or (path / "modules").exists():
        return False
    return True


def _clean_collect_builds(plan, root, filters, catalog, allowed_names):
    broot = root / "build"
    if not (broot.exists() or broot.is_symlink()):
        return
    if not filters["present"]:
        _clean_add_entry(plan, root, broot, "builds")
        return
    if broot.is_symlink() or not broot.is_dir():
        _clean_add_entry(plan, root, broot, "builds")
        return
    recipe_names = set(list_recipe_names())
    for kd in sorted(broot.iterdir(), key=lambda p: p.name):
        if not kd.is_dir() or kd.is_symlink():
            continue
        kid = kd.name
        entry = catalog.get(kid)
        names = {kid}
        if entry is not None:
            names.update(entry["names"])
        if allowed_names is not None and not (names & allowed_names):
            continue
        if _clean_has_identity_filters(filters):
            if entry is None or entry["km"] is None:
                continue
            if not _clean_kernel_meta_matches(entry["km"], filters):
                continue
        for ld in sorted(kd.iterdir(), key=lambda p: p.name):
            if _clean_is_recipe_container(ld, recipe_names):
                nested = [nd for nd in sorted(ld.iterdir(),
                                              key=lambda p: p.name)
                          if nd.is_dir() and not nd.is_symlink()]
                if not nested:
                    if filters["labels"]:
                        continue
                    if not _clean_older_ok(ld, filters["older_than"]):
                        continue
                    _clean_add_entry(
                        plan, root, ld,
                        f"build {kid}/{ld.name} (recipe build)",
                        cleanup_root=broot)
                    continue
                for nd in nested:
                    label = nd.name
                    if filters["labels"] and label not in filters["labels"]:
                        continue
                    if not _clean_older_ok(nd, filters["older_than"]):
                        continue
                    _clean_add_entry(
                        plan, root, nd,
                        f"build {kid}/{ld.name}/{label}",
                        cleanup_root=broot)
                continue
            label = ld.name
            if filters["labels"] and label not in filters["labels"]:
                continue
            if not _clean_older_ok(ld, filters["older_than"]):
                continue
            _clean_add_entry(plan, root, ld, f"build {kid}/{label}",
                             cleanup_root=broot)


def _clean_collect_kernels(plan, root, filters, catalog, allowed_names,
                           include_pinned):
    kroot = root / "kernels"
    if not (kroot.exists() or kroot.is_symlink()):
        return
    if kroot.is_symlink() or not kroot.is_dir():
        if not filters["present"]:
            _clean_add_entry(plan, root, kroot, "kernels")
        return
    for path in sorted(kroot.iterdir(), key=lambda p: p.name):
        entry = catalog.get(path.name)
        names = set(entry["names"]) if entry is not None else {path.name}
        km = entry["km"] if entry is not None else None
        if allowed_names is not None and not (names & allowed_names):
            continue
        if _clean_has_identity_filters(filters):
            if km is None:
                if path.is_dir() and not path.is_symlink():
                    _clean_skip(plan, path,
                                "manifest unreadable; not selected by "
                                "identity filter")
                continue
            if not _clean_kernel_meta_matches(km, filters):
                continue
        if not _clean_older_ok(path, filters["older_than"]):
            continue
        pinned = path.is_dir() and not path.is_symlink() and \
            is_pinned_kernel(path)
        if pinned and not include_pinned:
            _clean_skip(plan, path,
                        "pinned kernel; pass --include-pinned to remove")
            continue
        _clean_add_entry(plan, root, path, "kernel extraction")


def _deb_filename_arch(name):
    low = name.lower()
    if "_all." in low:
        return "all"
    for arch in CANONICAL_ARCHES:
        names = {arch, DEBIAN_REPO_ARCHES.get(arch),
                 DEBIAN_ARCH_PROFILES.get(arch, {}).get("package_arch")}
        if any(n and f"_{str(n).lower()}." in low for n in names):
            return arch
    return None


def _clean_collect_packages(plan, root, filters):
    pkgs_root = root / "cache" / "pkgs"
    debs_root = root / "cache" / "debs"
    if not filters["present"]:
        for base in (pkgs_root, debs_root):
            if base.exists() or base.is_symlink():
                _clean_add_entry(plan, root, base, "packages")
        cache_root = root / "cache"
        if cache_root.is_dir() and not cache_root.is_symlink():
            for child in sorted(cache_root.iterdir(), key=lambda p: p.name):
                if child.is_dir() or child.is_symlink():
                    continue
                if child.name.endswith(".part") or ".part." in child.name:
                    _clean_add_entry(plan, root, child,
                                     "partial package download")
        return
    for base in (pkgs_root, debs_root):
        if not base.is_dir() or base.is_symlink():
            if base.is_symlink():
                _clean_add_entry(plan, root, base, "packages")
            continue
        for bad in _clean_scan_escaping(root, base):
            _clean_skip(plan, bad, "symlink escapes data directory")
        for dirpath, _dirnames, filenames in os.walk(str(base),
                                                       followlinks=False):
            for filename in sorted(filenames):
                path = Path(dirpath) / filename
                if path.is_symlink() and not _clean_within(path, root):
                    _clean_skip(plan, path,
                                "symlink escapes data directory")
                    continue
                if base == pkgs_root:
                    try:
                        parts = path.relative_to(pkgs_root).parts
                    except ValueError:
                        continue
                    if len(parts) >= 4:
                        distro, release, arch = parts[0], parts[1], parts[2]
                        if not _clean_ident_matches(
                                filters, distro, release, None, arch):
                            continue
                    elif filters["distros"] or filters["releases"] or \
                            filters["arches"]:
                        continue
                else:
                    try:
                        parts = path.relative_to(debs_root).parts
                    except ValueError:
                        continue
                    suite = parts[0] if len(parts) >= 2 else None
                    release, stream = (debian_split_suite(suite)
                                       if suite else (None, None))
                    file_arch = _deb_filename_arch(filename)
                    if filters["arches"] and (
                            file_arch is None or
                            file_arch not in filters["arches"]):
                        continue
                    if not _clean_ident_matches(
                            filters, "debian", release, stream,
                            file_arch if file_arch != "all" else None):
                        continue
                if not _clean_older_ok(path, filters["older_than"]):
                    continue
                _clean_add_entry(plan, root, path, "package file",
                                 cleanup_root=base)
    cache_root = root / "cache"
    if cache_root.is_dir() and not cache_root.is_symlink():
        for child in sorted(cache_root.iterdir(), key=lambda p: p.name):
            if child.is_dir() or child.is_symlink():
                continue
            if child.name.endswith(".part") or ".part." in child.name:
                if not _clean_older_ok(child, filters["older_than"]):
                    continue
                _clean_add_entry(plan, root, child,
                                 "partial package download")


def _clean_collect_images(plan, root, filters, data_dir):
    cache = root / "cache"
    arches = filters["arches"]
    for arch in CANONICAL_ARCHES:
        if arches and arch not in arches:
            continue
        prof = ARCH_ROOTFS_PROFILES[arch]
        sub = prof["cache_subdir"]
        base = cache if sub is None else cache / sub
        cleanup = None if sub is None else base
        for name in CLEAN_IMAGE_NAMES:
            path = base / name
            if not (path.exists() or path.is_symlink()):
                continue
            if not _clean_older_ok(path, filters["older_than"]):
                continue
            _clean_add_entry(plan, root, path, f"cache image ({arch})",
                             cleanup_root=cleanup)
    boot = cache / "boot-images"
    if (boot.exists() or boot.is_symlink()) and \
            (not arches or bool(set(arches) & set(CANONICAL_ARCHES) -
                                {"amd64"})):
        if _clean_older_ok(boot, filters["older_than"]):
            _clean_add_entry(plan, root, boot,
                             "derived boot-image cache")
    tools = cache / "tool-libs"
    if (tools.exists() or tools.is_symlink()) and not arches:
        if _clean_older_ok(tools, filters["older_than"]):
            _clean_add_entry(plan, root, tools,
                             "shared host tool runtime cache")


def _clean_meta_index_identity(distro, release, stream, arch, subdir=None):
    if distro == "ubuntu":
        if subdir == "backports":
            mapped = "backports"
        elif subdir in ("release", "updates", "security"):
            mapped = "ga"
        else:
            return None
        return distro, release, mapped, arch
    if distro == "debian":
        if subdir not in (None, "default", "backports"):
            return None
        return distro, release, subdir or stream, arch
    if distro == "fedora":
        if subdir is not None and subdir not in ("ga", "updates"):
            return None
        return distro, release, "default", arch
    if distro in RHEL_FAMILY_NAMES:
        if subdir == "keys":
            return None
        if subdir is not None and subdir not in (
                "BaseOS", "AppStream", "ga", "updates"):
            return None
        return distro, release, "default", arch
    return None


def _clean_index_matches(filters, distro, release, stream, arch):
    if not filters["present"]:
        return True
    if filters["distros"] and distro not in filters["distros"]:
        return False
    if filters["releases"] and str(release).lower() not in \
            filters["releases"]:
        return False
    if filters["arches"] and str(arch).lower() not in filters["arches"]:
        return False
    if filters["streams"]:
        low = filters["streams"]
        if stream == "ga" and distro == "ubuntu":
            if not (low & {"ga", "hwe", "default"}):
                return False
        elif stream not in low:
            return False
    return True


def _clean_collect_indexes(plan, root, filters):
    cache = root / "cache"
    index_root = cache / "index"
    meta_root = cache / "meta"
    if not _clean_has_identity_filters(filters) and \
            filters["older_than"] is None:
        for base in (index_root, meta_root):
            if base.exists() or base.is_symlink():
                _clean_add_entry(plan, root, base, "cached indexes/meta")
        return
    if index_root.is_dir() and not index_root.is_symlink():
        for bad in _clean_scan_escaping(root, index_root):
            _clean_skip(plan, bad, "symlink escapes data directory")
        index_files = []
        for dirpath, _dirnames, filenames in os.walk(
                str(index_root), followlinks=False):
            for filename in sorted(filenames):
                if filename.endswith(".json"):
                    index_files.append(Path(dirpath) / filename)
        for path in sorted(index_files):
            if path.is_symlink() and not _clean_within(path, root):
                _clean_skip(plan, path, "symlink escapes data directory")
                continue
            if not path.is_file():
                continue
            rel = path.relative_to(index_root).parts
            if len(rel) == 1:
                suite = path.stem
                release, stream = debian_split_suite(suite)
                distro, arch = "debian", "amd64"
            elif len(rel) == 4:
                distro, release, arch = rel[0], rel[1], rel[2]
                stream = path.stem
            else:
                continue
            if not _clean_index_matches(
                    filters, distro, release, stream, arch):
                continue
            if not _clean_older_ok(path, filters["older_than"]):
                continue
            _clean_add_entry(plan, root, path, "cached index",
                             cleanup_root=index_root)
    if meta_root.is_dir() and not meta_root.is_symlink():
        for bad in _clean_scan_escaping(root, meta_root):
            _clean_skip(plan, bad, "symlink escapes data directory")
        for distro_dir in sorted(meta_root.iterdir(), key=lambda p: p.name):
            if not distro_dir.is_dir() or distro_dir.is_symlink():
                continue
            distro = distro_dir.name
            if filters["distros"] and distro not in filters["distros"]:
                continue
            for child in sorted(distro_dir.iterdir(), key=lambda p: p.name):
                if child.is_file() or (child.is_symlink() and
                                       not child.is_dir()):
                    if filters["releases"] or filters["streams"] or \
                            filters["arches"]:
                        continue
                    if not _clean_older_ok(child, filters["older_than"]):
                        continue
                    _clean_add_entry(plan, root, child,
                                     "cached discovery metadata",
                                     cleanup_root=meta_root)
                    continue
                if not child.is_dir() or child.is_symlink():
                    continue
                release = child.name
                if filters["releases"] and \
                        release.lower() not in filters["releases"]:
                    continue
                for arch_dir in sorted(child.iterdir(),
                                       key=lambda p: p.name):
                    if not arch_dir.is_dir() or arch_dir.is_symlink():
                        continue
                    try:
                        arch = canonical_arch(arch_dir.name)
                    except HarnessError:
                        continue
                    if filters["arches"] and arch not in filters["arches"]:
                        continue
                    for sub in sorted(arch_dir.iterdir(),
                                      key=lambda p: p.name):
                        if not sub.is_dir() or sub.is_symlink():
                            continue
                        mapped = _clean_meta_index_identity(
                            distro, release, None, arch, subdir=sub.name)
                        if mapped is None:
                            continue
                        _d, _r, stream, _a = mapped
                        if not _clean_index_matches(
                                filters, distro, release, stream, arch):
                            continue
                        if not _clean_older_ok(sub, filters["older_than"]):
                            continue
                        _clean_add_entry(plan, root, sub,
                                         "cached metadata",
                                         cleanup_root=meta_root)


def _clean_lock_is_active(path):
    path = Path(path)
    try:
        fd = os.open(str(path), os.O_RDWR)
    except OSError:
        try:
            fd = os.open(str(path), os.O_RDONLY)
        except OSError:
            return True
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        except OSError:
            return True
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        return False
    finally:
        os.close(fd)


def _clean_active_locks(data_dir):
    locks_root = Path(data_dir) / "cache" / "locks"
    active = []
    if not locks_root.is_dir() or locks_root.is_symlink():
        return active
    for entry in sorted(locks_root.iterdir(), key=lambda p: p.name):
        if not entry.is_file() or entry.is_symlink():
            continue
        if _clean_lock_is_active(entry):
            active.append(entry)
    return active


def _clean_active_guests(data_dir):
    run_root = Path(data_dir) / "run"
    active = []
    if not run_root.is_dir() or run_root.is_symlink():
        return active
    for entry in sorted(run_root.iterdir(), key=lambda p: p.name):
        if entry.suffix != ".json" or entry.is_symlink() or \
                not entry.is_file():
            continue
        try:
            state = json.loads(entry.read_text())
        except (OSError, ValueError):
            continue
        if not isinstance(state, dict):
            continue
        pid = state.get("pid")
        if pid is not None and pid_alive(pid):
            kernel = (state.get("kernel") or state.get("kernel_id") or
                      entry.stem)
            active.append((str(kernel), pid, entry))
    return active


def _clean_collect_temp(plan, root, filters):
    cache = root / "cache"
    tmp_root = cache / "tmp"
    if tmp_root.is_dir() and not tmp_root.is_symlink():
        for bad in _clean_scan_escaping(root, tmp_root):
            _clean_skip(plan, bad, "symlink escapes data directory")
        active_children = []
        for entry in sorted(tmp_root.iterdir(), key=lambda p: p.name):
            if entry.is_symlink() and not _clean_within(entry, root):
                _clean_skip(plan, entry,
                            "symlink escapes data directory")
                active_children.append(entry)
                continue
            pid = _prune_temp_pid(entry.name)
            if pid and pid_alive(pid):
                _clean_skip(plan, entry,
                            f"active temp (pid {pid} alive)")
                active_children.append(entry)
                continue
            if not _clean_older_ok(entry, filters["older_than"]):
                continue
            _clean_add_entry(plan, root, entry, "temp",
                             cleanup_root=tmp_root)
        if not filters["present"] and not active_children:
            try:
                empty = not any(tmp_root.iterdir())
            except OSError:
                empty = False
            if empty:
                _clean_add_entry(plan, root, tmp_root, "temp directory")
    elif tmp_root.is_symlink() or tmp_root.exists():
        if _clean_older_ok(tmp_root, filters["older_than"]):
            _clean_add_entry(plan, root, tmp_root, "temp")
    for base in (cache / "pkgs", cache / "debs", cache / "index",
                 cache / "meta"):
        if not base.is_dir() or base.is_symlink():
            continue
        for dirpath, _dirnames, filenames in os.walk(str(base),
                                                       followlinks=False):
            for filename in sorted(filenames):
                if not (filename.endswith(".part") or
                        ".part." in filename or ".tmp." in filename or
                        ".open." in filename):
                    continue
                path = Path(dirpath) / filename
                if path.is_symlink() and not _clean_within(path, root):
                    _clean_skip(plan, path,
                                "symlink escapes data directory")
                    continue
                pid = _prune_temp_pid(filename)
                if pid and pid_alive(pid):
                    _clean_skip(plan, path,
                                f"active partial (pid {pid} alive)")
                    continue
                if not _clean_older_ok(path, filters["older_than"]):
                    continue
                _clean_add_entry(plan, root, path, "stale partial",
                                 cleanup_root=base)
    if cache.is_dir() and not cache.is_symlink():
        for entry in sorted(cache.iterdir(), key=lambda p: p.name):
            if not entry.is_file() or entry.is_symlink():
                continue
            if not (entry.name.endswith(".part") or
                    ".part." in entry.name or ".tmp." in entry.name or
                    ".open." in entry.name):
                continue
            pid = _prune_temp_pid(entry.name)
            if pid and pid_alive(pid):
                _clean_skip(plan, entry, f"active partial (pid {pid} alive)")
                continue
            if not _clean_older_ok(entry, filters["older_than"]):
                continue
            _clean_add_entry(plan, root, entry, "stale partial")
    locks_root = cache / "locks"
    if locks_root.is_dir() and not locks_root.is_symlink():
        for entry in sorted(locks_root.iterdir(), key=lambda p: p.name):
            if entry.is_symlink():
                if not _clean_within(entry, root):
                    _clean_skip(plan, entry,
                                "symlink escapes data directory")
                continue
            if not entry.is_file():
                continue
            if _clean_lock_is_active(entry):
                _clean_skip(plan, entry,
                            "active lock held by a live process")
                continue
            if not _clean_older_ok(entry, filters["older_than"]):
                continue
            _clean_add_entry(plan, root, entry, "unlocked stale lock",
                             cleanup_root=locks_root, lock_check=True)


def _clean_collect_userland(plan, root, filters):
    uroot = root / "userland"
    if not (uroot.exists() or uroot.is_symlink()):
        return
    if not filters["present"]:
        _clean_add_entry(plan, root, uroot, "userland")
        return
    if uroot.is_symlink() or not uroot.is_dir():
        _clean_add_entry(plan, root, uroot, "userland")
        return
    recipe_names = set(list_recipe_names())
    for bad in _clean_scan_escaping(root, uroot):
        _clean_skip(plan, bad, "symlink escapes data directory")
    for child in sorted(uroot.iterdir(), key=lambda p: p.name):
        if _clean_is_recipe_container(child, recipe_names) and \
                not (child / "root").exists():
            nested = [nd for nd in sorted(child.iterdir(),
                                          key=lambda p: p.name)
                      if nd.is_dir() and not nd.is_symlink()]
            if not nested:
                if filters["labels"]:
                    continue
                if not _clean_older_ok(child, filters["older_than"]):
                    continue
                _clean_add_entry(plan, root, child,
                                 f"userland {child.name} (recipe export)",
                                 cleanup_root=uroot)
                continue
            for nd in nested:
                label = nd.name
                if filters["labels"] and label not in filters["labels"]:
                    continue
                if not _clean_older_ok(nd, filters["older_than"]):
                    continue
                _clean_add_entry(
                    plan, root, nd,
                    f"userland {child.name}/{label}",
                    cleanup_root=uroot)
            continue
        if filters["labels"] and child.name not in filters["labels"]:
            continue
        if not _clean_older_ok(child, filters["older_than"]):
            continue
        _clean_add_entry(plan, root, child, f"userland {child.name}",
                         cleanup_root=uroot)


def _clean_collect_run(plan, root, filters, allowed_names):
    rroot = root / "run"
    if not (rroot.exists() or rroot.is_symlink()):
        return
    if not filters["present"]:
        _clean_add_entry(plan, root, rroot, "run state")
        return
    if rroot.is_symlink() or not rroot.is_dir():
        _clean_add_entry(plan, root, rroot, "run state")
        return
    for bad in _clean_scan_escaping(root, rroot):
        _clean_skip(plan, bad, "symlink escapes data directory")
    state_names = {}
    for entry in rroot.iterdir():
        if entry.suffix != ".json" or not entry.is_file() or \
                entry.is_symlink():
            continue
        names = {entry.stem}
        try:
            obj = json.loads(entry.read_text())
            if isinstance(obj, dict):
                for key in ("kernel", "kernel_id", "canonical_id"):
                    if obj.get(key):
                        names.add(str(obj[key]))
        except (OSError, ValueError):
            pass
        state_names[entry.stem] = names
    for entry in sorted(rroot.iterdir(), key=lambda p: p.name):
        if allowed_names is not None:
            if entry.suffix == ".json":
                names = state_names.get(entry.stem, {entry.stem})
            else:
                base = entry.name
                for suffix in (".qga.sock", ".qmp.sock", ".lock"):
                    if base.endswith(suffix):
                        base = base[:-len(suffix)]
                        break
                names = set(state_names.get(base, set()))
                names.add(base)
            if not any(str(n) in allowed_names for n in names if n):
                continue
        if not _clean_older_ok(entry, filters["older_than"]):
            continue
        _clean_add_entry(plan, root, entry, "run state",
                         cleanup_root=rroot)


def _clean_collect_share(plan, root, filters):
    sroot = root / "share"
    if not (sroot.exists() or sroot.is_symlink()):
        return
    _clean_note(plan, f"warning: cleaning share directory {sroot}; "
                      f"non-harness files may exist")
    if not filters["present"]:
        _clean_add_entry(plan, root, sroot, "share directory")
        return
    if sroot.is_symlink() or not sroot.is_dir():
        _clean_add_entry(plan, root, sroot, "share directory")
        return
    for bad in _clean_scan_escaping(root, sroot):
        _clean_skip(plan, bad, "symlink escapes data directory")
    for child in sorted(sroot.iterdir(), key=lambda p: p.name):
        if not _clean_older_ok(child, filters["older_than"]):
            continue
        _clean_add_entry(plan, root, child, "share entry",
                         cleanup_root=sroot)


def _clean_collect_ssh(plan, root, filters):
    sroot = root / "cache" / "ssh"
    if not (sroot.exists() or sroot.is_symlink()):
        return
    if not filters["present"]:
        _clean_add_entry(plan, root, sroot, "SSH keys")
        return
    if sroot.is_symlink() or not sroot.is_dir():
        _clean_add_entry(plan, root, sroot, "SSH keys")
        return
    for bad in _clean_scan_escaping(root, sroot):
        _clean_skip(plan, bad, "symlink escapes data directory")
    for child in sorted(sroot.iterdir(), key=lambda p: p.name):
        if not _clean_older_ok(child, filters["older_than"]):
            continue
        _clean_add_entry(plan, root, child, "SSH key",
                         cleanup_root=sroot)


def _clean_collect_scope(plan, scope, args, root, filters, catalog, aliases,
                         allowed_names, data_dir):
    include_pinned = bool(getattr(args, "include_pinned", False))
    if scope == "logs":
        _clean_collect_logs(plan, root, filters, catalog, allowed_names)
    elif scope == "builds":
        _clean_collect_builds(plan, root, filters, catalog, allowed_names)
    elif scope == "kernels":
        _clean_collect_kernels(plan, root, filters, catalog, allowed_names,
                               include_pinned)
    elif scope == "packages":
        _clean_collect_packages(plan, root, filters)
    elif scope == "images":
        _clean_collect_images(plan, root, filters, data_dir)
    elif scope == "indexes":
        _clean_collect_indexes(plan, root, filters)
    elif scope == "temp":
        _clean_collect_temp(plan, root, filters)
    elif scope == "userland":
        _clean_collect_userland(plan, root, filters)
    elif scope == "run":
        _clean_collect_run(plan, root, filters, allowed_names)
    elif scope == "share":
        _clean_collect_share(plan, root, filters)
    elif scope == "ssh":
        _clean_collect_ssh(plan, root, filters)


def _clean_collect_all(plan, args, root, filters, catalog, aliases,
                       allowed_names, data_dir):
    for sub in CLEAN_ALL_SCOPES:
        unsupported = sorted(filters["present"] -
                             CLEAN_SCOPE_FILTERS[sub])
        if unsupported:
            _clean_note(plan, f"skipped scope {sub}: filter(s) not "
                              f"applicable: " +
                              ", ".join(_clean_filter_name(n)
                                        for n in unsupported))
            continue
        if sub == "ssh" and not getattr(args, "include_ssh_keys", False):
            ssh_root = root / "cache" / "ssh"
            if ssh_root.exists() or ssh_root.is_symlink():
                _clean_skip(plan, ssh_root,
                            "SSH keys preserved by default; pass "
                            "--include-ssh-keys to remove")
            continue
        _clean_collect_scope(plan, sub, args, root, filters, catalog,
                             aliases, allowed_names, data_dir)
    plan["final_cleanup"].append(root / "cache")


def _clean_remove_target(root, target):
    root = Path(root).resolve()
    target = Path(target)
    ok, why = _clean_target_ok(root, target)
    if not ok:
        return "skipped", why, []
    if not (target.exists() or target.is_symlink()):
        return "missing", None, []
    skipped = []
    if target.is_symlink() or not target.is_dir():
        try:
            target.unlink()
            return "removed", None, []
        except OSError as e:
            return "skipped", str(e), []

    def rec(directory):
        try:
            entries = list(os.scandir(str(directory)))
        except OSError as e:
            skipped.append((Path(directory), str(e)))
            return
        for de in entries:
            path = Path(de.path)
            if path.is_symlink():
                if not _clean_within(path, root):
                    skipped.append((path,
                                    "symlink escapes data directory"))
                    continue
                try:
                    path.unlink()
                except OSError as e:
                    skipped.append((path, str(e)))
                continue
            try:
                is_dir = de.is_dir(follow_symlinks=False)
            except OSError as e:
                skipped.append((path, str(e)))
                continue
            if is_dir:
                rec(path)
            else:
                try:
                    path.unlink()
                except OSError as e:
                    skipped.append((path, str(e)))
        try:
            directory.rmdir()
        except OSError:
            if directory.exists():
                skipped.append((directory, "directory not empty"))

    rec(target)
    if target.exists() or target.is_symlink():
        return "skipped", "incomplete: entries skipped", skipped
    return "removed", None, skipped


def _clean_prune_empty_parents(root, start, stop):
    root = Path(root).resolve()
    stop = Path(stop).resolve()
    cur = Path(start)
    while True:
        try:
            cur = cur.resolve(strict=False)
        except OSError:
            break
        try:
            rel = cur.relative_to(root)
        except ValueError:
            break
        if not rel.parts:
            break
        try:
            cur.relative_to(stop)
        except ValueError:
            break
        if cur.is_symlink() or not cur.is_dir():
            break
        try:
            cur.rmdir()
        except OSError:
            break
        cur = cur.parent


def _clean_emit_plan(plan, dry_run):
    for note in plan["notes"]:
        print(note)
    for path, reason in plan["skipped"]:
        print(f"skipped: {path} ({reason})")
    if dry_run:
        for entry in plan["entries"]:
            print(f"would remove: {entry['path']} ({entry['reason']})")


def _clean_apply_plan(root, plan):
    removed = 0
    extra_skipped = 0
    known_skip_paths = {str(path) for path, _reason in plan["skipped"]}
    for entry in plan["entries"]:
        path = entry["path"]
        if entry.get("lock_check") and _clean_lock_is_active(path):
            print(f"skipped: {path} (active lock held by a live process)")
            extra_skipped += 1
            continue
        status, detail, extra = _clean_remove_target(root, path)
        if status == "removed":
            removed += 1
            print(f"removed: {path} ({entry['reason']})")
            if entry.get("cleanup_root") is not None:
                _clean_prune_empty_parents(root, path.parent,
                                           entry["cleanup_root"])
        elif status == "skipped":
            print(f"skipped: {path} ({detail})")
            extra_skipped += 1
        for skipped_path, why in extra:
            if str(skipped_path) in known_skip_paths:
                continue
            print(f"skipped: {skipped_path} ({why})")
            extra_skipped += 1
    for path in plan["final_cleanup"]:
        ok, _why = _clean_target_ok(root, path)
        if not ok:
            continue
        if path.is_dir() and not path.is_symlink():
            try:
                path.rmdir()
            except OSError:
                pass
    return removed, extra_skipped


def _clean_guard(scope, data_dir):
    if scope in ("run", "all"):
        guests = _clean_active_guests(data_dir)
        if guests:
            detail = ", ".join(f"{kernel} (pid {pid})"
                               for kernel, pid, _entry in guests)
            fail(f"cannot clean {scope}: detached guest(s) running: "
                 f"{detail}; run 'stop <kernel>' first")
    if scope != "temp":
        active = _clean_active_locks(data_dir)
        if active:
            names = ", ".join(p.name for p in active)
            fail(f"cannot clean {scope}: active harness lock(s): {names}; "
                 f"wait for the other harness command to finish")


def _clean_confirm(root, scope, plan):
    if not plan["entries"]:
        return
    print(f"clean {scope}: would remove {len(plan['entries'])} "
          f"entr{'y' if len(plan['entries']) == 1 else 'ies'} from {root}:")
    for entry in plan["entries"]:
        print(f"  {entry['path']} ({entry['reason']})")
    sys.stdout.write("Proceed? [y/N] ")
    sys.stdout.flush()
    try:
        answer = sys.stdin.readline()
    except (OSError, EOFError):
        answer = ""
    if answer is None or answer.strip().lower() not in ("y", "yes"):
        fail(f"aborted: clean {scope} not confirmed (pass --yes to skip "
             f"the prompt)")


def cmd_clean(args):
    scope = args.scope
    filters = _clean_parse_filters(args)
    _clean_validate_scope_filters(scope, filters)
    _clean_validate_flags(args, scope)
    root = _clean_validate_data_root(args.data_dir)
    if scope == "all" and not getattr(args, "yes", False) and \
            not getattr(args, "dry_run", False):
        fail("clean all requires --yes (explicit confirmation); pass --yes "
             "to delete or --dry-run to preview")
    _clean_guard(scope, root)
    catalog, aliases = _clean_kernel_catalog(root)
    allowed_names, _dirs = _clean_allowed_kernel_names(
        filters, catalog, aliases)
    plan = _clean_new_plan()
    if scope == "all":
        _clean_collect_all(plan, args, root, filters, catalog, aliases,
                           allowed_names, root)
    else:
        _clean_collect_scope(plan, scope, args, root, filters, catalog,
                             aliases, allowed_names, root)
    dry_run = bool(getattr(args, "dry_run", False))
    _clean_emit_plan(plan, dry_run)
    if dry_run:
        print(f"clean {scope} (dry-run): {len(plan['entries'])} would be "
              f"removed, {len(plan['skipped'])} skipped")
        return
    if not getattr(args, "yes", False):
        _clean_confirm(root, scope, plan)
    removed, extra_skipped = _clean_apply_plan(root, plan)
    skipped = len(plan["skipped"]) + extra_skipped
    if removed == 0 and skipped == 0 and not plan["notes"]:
        print(f"clean {scope}: nothing to remove")
    else:
        print(f"clean {scope}: {removed} removed, {skipped} skipped")

def _pinned_kernel_names(data_dir):
    names = set()
    kroot = Path(data_dir) / "kernels"
    if not kroot.is_dir():
        return names
    for d in sorted(kroot.iterdir()):
        if not d.is_dir() or d.is_symlink():
            continue
        if not is_pinned_kernel(d):
            continue
        names.add(d.name)
        try:
            km = _load_manifest_file(d)
        except HarnessError:
            continue
        for name in ([km.get("id"), km.get("canonical_id")] +
                     list(km.get("legacy_ids") or [])):
            if name:
                names.add(str(name))
    return names


def _cmd_list(args):
    data_dir = args.data_dir
    distro_args = getattr(args, "distro", None) or []
    if distro_args:
        adapters = []
        for name in distro_args:
            adapter = get_adapter(name)
            if adapter not in adapters:
                adapters.append(adapter)
    else:
        adapters = list(ADAPTERS.values())
    explicit_arches = parse_arch_args(getattr(args, "arch", None))
    flavor_args = [f for f in (getattr(args, "flavor", None) or [])
                   if str(f).strip()]
    suite_args = getattr(args, "suite", None) or []
    release_args = getattr(args, "release", None) or []
    stream_args = getattr(args, "stream", None) or []
    cands = []
    flavor_errors = []
    for adapter in adapters:
        try:
            requested_flavors = adapter.canonical_flavors(flavor_args)
        except HarnessError as e:
            if distro_args or not flavor_args:
                raise
            print(f"warning: skipping {adapter.name}: {e}",
                  file=sys.stderr)
            continue
        try:
            suites = adapter.list_suites(
                args, suite_args, release_args, stream_args)
        except HarnessError as e:
            if distro_args:
                raise
            print(f"warning: skipping {adapter.name}: {e}",
                  file=sys.stderr)
            continue
        arches = explicit_arches or list(adapter.arches)
        explicit_rpm = (adapter.name in ("fedora",) + RHEL_FAMILY_NAMES
                        and bool(distro_args))
        for suite in suites:
            release, stream = adapter.split_suite(suite)
            for arch in arches:
                if arch not in adapter.arches:
                    if explicit_arches and (
                            distro_args or release_args or suite_args):
                        adapter.validate_arch(arch)
                    print(f"warning: skipping {adapter.name} {suite} "
                          f"{arch}: architecture '{arch}' is not "
                          f"supported for {adapter.name}; supported: "
                          f"{', '.join(adapter.arches)}",
                          file=sys.stderr)
                    continue
                try:
                    adapter.validate_arch(arch, release=release)
                except HarnessError as e:
                    if explicit_arches and (
                            distro_args or release_args or suite_args):
                        raise
                    print(f"warning: skipping {adapter.name} {suite} "
                          f"{arch}: {e}", file=sys.stderr)
                    continue
                try:
                    pkgs, meta = adapter.load_index(
                        data_dir, release, stream, arch,
                        refresh=args.refresh)
                except HarnessError as e:
                    unavailable = any(
                        marker in str(e) for marker in (
                            "is not supported for", "is not available for",
                            "no linux-image packages",
                            "repository missing", "not published for"))
                    if release_args or suite_args:
                        raise
                    if not unavailable and (
                            explicit_rpm or
                            (suite in DEFAULT_SUITES and
                             arch == "amd64") or explicit_arches):
                        raise
                    print(f"warning: skipping {adapter.name} {suite} "
                          f"{arch}: {e}", file=sys.stderr)
                    continue
                try:
                    suite_cands = adapter.candidates_for_suite(
                        suite, pkgs, arch, meta,
                        flavors=requested_flavors)
                except HarnessError as e:
                    if (release_args and stream_args) or explicit_rpm:
                        raise
                    if requested_flavors:
                        flavor_errors.append(str(e))
                    print(f"warning: skipping {adapter.name} {suite} "
                          f"{arch}: {e}", file=sys.stderr)
                    continue
                cands.extend(suite_cands)
    if args.grep:
        cands = [c for c in cands
                 if re.search(args.grep, _candidate_search_text(c))]
    if not cands:
        if flavor_errors and flavor_args:
            fail(flavor_errors[0])
        if distro_args and (release_args or stream_args):
            fail("no kernels found for the requested filters")
        print("no kernels found")
        return
    pinned_names = _pinned_kernel_names(data_dir)
    print(f"{'ID':60} {'LEGACY':28} {'VERSION':22} {'ARCH':5} "
          f"{'FLAVOR':16} {'DISTRO':8} {'RELEASE':11} {'STREAM':9} "
          f"{'IMAGE':44} {'SIZE':>8} {'PIN':3}")
    for c in cands:
        size = (c["image_size"] + c["headers_size"]) // (1024 * 1024)
        legacy = ",".join(c.get("legacy_ids") or []) or "-"
        names = {c.get("id"), c.get("canonical_id"),
                 *(c.get("legacy_ids") or [])}
        pinned = any(str(name) in pinned_names for name in names if name)
        print(f"{c['id']:60} {legacy:28} {c['version']:22} "
              f"{c['arch']:5} {c.get('flavor') or 'generic':16} "
              f"{c['distro']:8} {c['release']:11} "
              f"{c['stream']:9} {c['image_pkg'] or '-':44} "
              f"{size:6}MB {'yes' if pinned else '-':3}")


def resolve_pkg(suite, name, constraint, packages, want_version=None):
    pkg = packages.get(name)
    if pkg is None:
        return None
    if constraint.startswith("="):
        want = constraint[1:].strip()
        if pkg.get("Version") != want:
            return None
    if want_version and pkg.get("Version") != want_version:
        return None
    return pkg


def cmd_list(args):
    with refresh_session():
        return _cmd_list(args)


def _pin_fetch_result(args, kernel_dir):
    if not getattr(args, "pin", False) or kernel_dir is None:
        return None
    kernel_dir = Path(kernel_dir)
    if not kernel_dir.is_dir():
        return None
    try:
        info, changed = pin_kernel_dir(
            kernel_dir, reason=getattr(args, "pin_reason", None),
            update=True)
    except OSError as e:
        fail(f"cannot pin {kernel_dir}: {e}")
    reason = info.get("reason") if isinstance(info, dict) else None
    extra = f" (reason: {reason})" if reason is not None else ""
    action = "pinned" if changed else "already pinned"
    print(f"{action}: {kernel_dir}{extra}")
    return info


def _cmd_fetch(args):
    data_dir = args.data_dir
    explicit_id = getattr(args, "id", None)
    force = getattr(args, "force", False)
    refresh = getattr(args, "refresh", False)
    local_ref = None
    if explicit_id and not force:
        try:
            ref = resolve_kernel(data_dir, explicit_id)
            if kernel_manifest_complete(ref.manifest):
                local_ref = ref
                if not refresh:
                    print(f"already fetched: {ref.dir}")
                    _pin_fetch_result(args, ref.dir)
                    return ref.dir
        except HarnessError:
            pass
    try:
        cand, packages, meta, adapter, _suites, _arches = \
            _candidate_context(args, data_dir)
    except HarnessError as e:
        if local_ref is not None and "not found" in str(e):
            print(f"already fetched: {local_ref.dir}")
            _pin_fetch_result(args, local_ref.dir)
            return local_ref.dir
        raise
    try:
        result = adapter.fetch(args, data_dir, cand, packages, meta)
    except HarnessError:
        identity = Identity(cand["distro"], cand["release"],
                           cand["stream"],
                           cand.get("flavor") or DEFAULT_FLAVOR,
                           cand["arch"])
        existing = [d.name for d, _km in
                    list_identity_extractions(data_dir, identity)]
        if existing:
            print(f"note: previous extraction for {identity} preserved: "
                  f"{', '.join(existing)}", file=sys.stderr)
        raise
    _pin_fetch_result(args, result)
    return result


def cmd_fetch(args):
    with refresh_session():
        return _cmd_fetch(args)


def cmd_pin(args):
    data_dir = args.data_dir
    ref = resolve_kernel(data_dir, args.kernel)
    reason = getattr(args, "reason", None)
    try:
        info, changed = pin_kernel_dir(
            ref.dir, reason=reason, update=reason is not None)
    except OSError as e:
        fail(f"cannot pin {ref.dir}: {e}")
    shown_reason = info.get("reason") if isinstance(info, dict) else None
    suffix = f" (reason: {shown_reason})" if shown_reason is not None else ""
    if changed:
        print(f"pinned: {ref.dir}{suffix}")
    else:
        print(f"already pinned: {ref.dir}{suffix}")


def cmd_unpin(args):
    data_dir = args.data_dir
    ref = resolve_kernel(data_dir, args.kernel)
    try:
        removed = unpin_kernel_dir(ref.dir)
    except OSError as e:
        fail(f"cannot unpin {ref.dir}: {e}")
    if removed:
        print(f"unpinned: {ref.dir}")
    else:
        print(f"not pinned: {ref.dir}")


# ---------------------------------------------------------------------------
# Recipes: drop-in JSON manifests under recipes/<name>/recipe.json with
# optional executable hook scripts.
# ---------------------------------------------------------------------------

RECIPE_SCHEMA = 1
RECIPE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
RECIPE_PLACEHOLDER_RE = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")
RECIPE_HOOK_KEYS = ("script", "hook")
RECIPE_BUILD_PLACEHOLDERS = frozenset({
    "linux_src", "linux_obj", "src", "build_dir", "jobs", "arch",
    "cross_compile", "kernel_cc", "kernel_ld", "kernel_release",
    "debug_args",
})
RECIPE_USERLAND_PLACEHOLDERS = frozenset({
    "src", "build_dir", "jobs", "destdir", "arch", "kernel_cc",
    "debug_args",
})
RECIPE_TEST_CMDLINE_PLACEHOLDERS = frozenset({
    "bind", "expect", "check", "isolated", "mode", "cpus", "loglevel",
})
RECIPE_TEST_MODE_PLACEHOLDERS = frozenset({"isolated", "cpus", "mode"})


def _recipe_bad_name(name):
    return (not isinstance(name, str) or not name or
            name in (".", "..") or not RECIPE_NAME_RE.match(name))


def _recipe_safe_relpath(value, where, errors, allow_glob=True):
    if not isinstance(value, str) or not value:
        errors.append(f"{where} must be a non-empty string")
        return False
    if value.startswith("/") or os.path.isabs(value):
        errors.append(f"{where} must be a relative path: '{value}'")
        return False
    parts = value.split("/")
    if any(p in ("", ".", "..") for p in parts):
        errors.append(f"{where} has an unsafe path component: '{value}'")
        return False
    if not allow_glob and any(ch in value for ch in "*?["):
        errors.append(f"{where} must not contain glob characters: "
                      f"'{value}'")
        return False
    return True


def _recipe_glob_has_chars(value):
    return any(ch in value for ch in "*?[")


def _recipe_placeholders_in(value, where, errors, allowed):
    if isinstance(value, str):
        for m in RECIPE_PLACEHOLDER_RE.finditer(value):
            if m.group(1) not in allowed:
                errors.append(f"unknown placeholder {{{m.group(1)}}} "
                              f"in {where}")
    elif isinstance(value, list):
        for i, item in enumerate(value):
            _recipe_placeholders_in(item, f"{where}[{i}]", errors, allowed)
    elif isinstance(value, dict):
        for key, item in value.items():
            _recipe_placeholders_in(item, f"{where}.{key}", errors, allowed)


def _recipe_validate_env(env, where, errors, allowed):
    if env is None:
        return
    if not isinstance(env, dict):
        errors.append(f"{where} must be an object of string values")
        return
    for key, value in env.items():
        if not isinstance(key, str) or not key or "=" in key:
            errors.append(f"{where} has an invalid variable name")
        if not isinstance(value, str):
            errors.append(f"{where}.{key} must be a string")
    _recipe_placeholders_in(env, where, errors, allowed)


def _recipe_validate_steps(steps, where, errors, allowed, allow_stage):
    if not isinstance(steps, list) or not steps:
        errors.append(f"{where} must be a non-empty list of steps")
        return
    for i, step in enumerate(steps):
        w = f"{where}[{i}]"
        if isinstance(step, list):
            argv = step
        elif isinstance(step, dict):
            allowed_keys = {"argv", "env", "cwd"}
            if allow_stage:
                allowed_keys.add("stage")
            extra = sorted(set(step) - allowed_keys)
            if extra:
                errors.append(f"{w} has unknown field(s): "
                              f"{', '.join(extra)}")
            if not isinstance(step.get("argv"), list):
                errors.append(f"{w}.argv must be a list of strings")
                continue
            argv = step["argv"]
            _recipe_validate_env(step.get("env"), f"{w}.env", errors,
                                 allowed)
            if "cwd" in step:
                cwd = step["cwd"]
                if not isinstance(cwd, str) or not cwd:
                    errors.append(f"{w}.cwd must be a non-empty string")
                else:
                    _recipe_placeholders_in(cwd, f"{w}.cwd", errors,
                                            allowed)
            if allow_stage and "stage" in step:
                if step["stage"] not in ("configure", "make"):
                    errors.append(f"{w}.stage must be 'configure' or "
                                  f"'make'")
        else:
            errors.append(f"{w} must be an argv array or object")
            continue
        if not argv:
            errors.append(f"{w} argv must not be empty")
            continue
        for j, arg in enumerate(argv):
            if not isinstance(arg, str):
                errors.append(f"{w}.argv[{j}] must be a string")
        _recipe_placeholders_in(argv, f"{w}.argv", errors, allowed)


def _recipe_validate_debug_args(value, where, errors, allowed):
    if value is None:
        return
    if not isinstance(value, list) or any(
            not isinstance(x, str) for x in value):
        errors.append(f"{where} must be a list of strings")
        return
    _recipe_placeholders_in(value, where, errors, allowed)


def _recipe_hook_path(section, rdir, where, errors):
    present = [k for k in RECIPE_HOOK_KEYS if k in section]
    if len(present) != 1:
        errors.append(f"{where} must define exactly one of 'script' or "
                      f"'hook'")
        return None
    key = present[0]
    rel = section[key]
    if not _recipe_safe_relpath(rel, f"{where}.{key}", errors,
                                allow_glob=False):
        return None
    path = Path(rdir) / rel
    try:
        real = path.resolve()
        real.relative_to(Path(rdir).resolve())
    except (OSError, ValueError):
        errors.append(f"{where}.{key} escapes the recipe directory: "
                      f"'{rel}'")
        return None
    if not path.is_file():
        errors.append(f"{where}.{key} script does not exist: {path}")
        return None
    if not os.access(str(path), os.X_OK):
        errors.append(f"{where}.{key} script is not executable: {path}")
        return None
    return path


def _recipe_validate_requires(value, where, errors):
    if value is None:
        return
    if not isinstance(value, dict):
        errors.append(f"{where} must be an object")
        return
    extra = sorted(set(value) - {"commands", "paths", "libs"})
    if extra:
        errors.append(f"{where} has unknown field(s): {', '.join(extra)}")
    for kind in ("commands", "paths", "libs"):
        entries = value.get(kind)
        if entries is None:
            continue
        if not isinstance(entries, list):
            errors.append(f"{where}.{kind} must be a list")
            continue
        field = {"commands": "name", "paths": "path",
                 "libs": "name"}[kind]
        for i, entry in enumerate(entries):
            w = f"{where}.{kind}[{i}]"
            if isinstance(entry, str):
                if not entry:
                    errors.append(f"{w} must not be empty")
                continue
            if not isinstance(entry, dict):
                errors.append(f"{w} must be a string or object")
                continue
            unknown = sorted(set(entry) - {field, "package"})
            if unknown:
                errors.append(f"{w} has unknown field(s): "
                              f"{', '.join(unknown)}")
            v = entry.get(field)
            if not isinstance(v, str) or not v:
                errors.append(f"{w}.{field} must be a non-empty string")
            pkg = entry.get("package")
            if pkg is not None and (not isinstance(pkg, str) or not pkg):
                errors.append(f"{w}.package must be a non-empty string")


def _recipe_validate_source(source, rdir, errors):
    if source is None:
        return
    if not isinstance(source, dict):
        errors.append("source must be an object")
        return
    extra = sorted(set(source) - {"kind", "required_paths", "dir"})
    if extra:
        errors.append(f"source has unknown field(s): {', '.join(extra)}")
    kind = source.get("kind", "git")
    if kind not in ("git", "local"):
        errors.append("source.kind must be 'git' or 'local'")
        return
    rpaths = source.get("required_paths")
    if rpaths is not None:
        if not isinstance(rpaths, list):
            errors.append("source.required_paths must be a list")
        else:
            for i, item in enumerate(rpaths):
                _recipe_safe_relpath(item, f"source.required_paths[{i}]",
                                     errors, allow_glob=False)
    if kind == "local":
        if "dir" not in source:
            errors.append("source.kind 'local' requires source.dir")
        else:
            if _recipe_safe_relpath(source["dir"], "source.dir", errors,
                                    allow_glob=False):
                d = Path(rdir) / source["dir"]
                if not d.is_dir():
                    errors.append(f"source.dir does not exist or is not "
                                  f"a directory: {d}")
    elif "dir" in source:
        errors.append("source.dir is only valid with source.kind 'local'")


def _recipe_validate_modules(modules, errors):
    if not isinstance(modules, list) or not modules:
        errors.append("modules must be a non-empty list")
        return
    names = set()
    fixed_basenames = {}
    for i, mod in enumerate(modules):
        w = f"modules[{i}]"
        if not isinstance(mod, dict):
            errors.append(f"{w} must be an object")
            continue
        extra = sorted(set(mod) - {"name", "path", "paths", "load",
                                   "params"})
        if extra:
            errors.append(f"{w} has unknown field(s): {', '.join(extra)}")
        name = mod.get("name")
        if _recipe_bad_name(name):
            errors.append(f"{w}.name must be a simple identifier")
        elif name in names:
            errors.append(f"duplicate module name '{name}'")
        else:
            names.add(name)
        has_path = "path" in mod
        has_paths = "paths" in mod
        if has_path == has_paths:
            errors.append(f"{w} must define exactly one of 'path' or "
                          f"'paths'")
        else:
            pats = mod["path"] if has_path else mod.get("paths")
            if has_path and not isinstance(pats, str):
                errors.append(f"{w}.path must be a string")
            elif not has_path and (not isinstance(pats, list) or not pats):
                errors.append(f"{w}.paths must be a non-empty list")
            else:
                plist = pats if isinstance(pats, list) else [pats]
                for j, pat in enumerate(plist):
                    pw = f"{w}.{'path' if has_path else f'paths[{j}]'}"
                    if _recipe_safe_relpath(pat, pw, errors):
                        if not _recipe_glob_has_chars(pat):
                            base = Path(pat).name
                            if base in fixed_basenames and \
                                    fixed_basenames[base] != name:
                                errors.append(
                                    f"duplicate module output basename "
                                    f"'{base}'")
                            fixed_basenames[base] = name
        load = mod.get("load", True)
        if not isinstance(load, bool):
            errors.append(f"{w}.load must be a boolean")
        params = mod.get("params", [])
        if not isinstance(params, list) or any(
                not isinstance(x, str) or not x for x in params):
            errors.append(f"{w}.params must be a list of strings")


def _recipe_validate_userland(userland, rdir, errors):
    if userland is None:
        return
    if not isinstance(userland, dict):
        errors.append("userland must be an object")
        return
    allowed = {"kind", "steps", "env", "script", "hook", "debug_args",
               "binaries", "libraries", "requires"}
    extra = sorted(set(userland) - allowed)
    if extra:
        errors.append(f"userland has unknown field(s): {', '.join(extra)}")
    kind = userland.get("kind")
    if kind not in ("commands", "hook"):
        errors.append("userland.kind must be 'commands' or 'hook'")
    if kind == "commands":
        if any(k in userland for k in RECIPE_HOOK_KEYS):
            errors.append("build/userland hook script is not allowed with "
                          "kind 'commands'")
        _recipe_validate_steps(userland.get("steps"), "userland.steps",
                               errors, RECIPE_USERLAND_PLACEHOLDERS,
                               allow_stage=False)
    elif kind == "hook":
        if "steps" in userland:
            errors.append("userland.steps is not allowed with kind 'hook'")
        _recipe_hook_path(userland, rdir, "userland", errors)
    _recipe_validate_env(userland.get("env"), "userland.env", errors,
                         RECIPE_USERLAND_PLACEHOLDERS)
    _recipe_validate_debug_args(userland.get("debug_args"),
                                "userland.debug_args", errors,
                                RECIPE_USERLAND_PLACEHOLDERS)
    bins = userland.get("binaries")
    if not isinstance(bins, list) or not bins:
        errors.append("userland.binaries must be a non-empty list")
    else:
        for i, item in enumerate(bins):
            _recipe_safe_relpath(item, f"userland.binaries[{i}]", errors)
    libs = userland.get("libraries", [])
    if not isinstance(libs, list):
        errors.append("userland.libraries must be a list")
    else:
        for i, pat in enumerate(libs):
            if not isinstance(pat, str) or not pat or "/" in pat:
                errors.append(f"userland.libraries[{i}] must be a "
                              f"non-empty basename glob")
    _recipe_validate_requires(userland.get("requires"),
                              "userland.requires", errors)


def _recipe_validate_build(build, rdir, errors):
    if not isinstance(build, dict):
        errors.append("build must be an object")
        return
    kind = build.get("kind")
    allowed = {"kind", "steps", "env", "make_args", "src_subdir",
               "script", "hook", "debug_args"}
    extra = sorted(set(build) - allowed)
    if extra:
        errors.append(f"build has unknown field(s): {', '.join(extra)}")
    if kind not in ("commands", "kbuild", "hook"):
        errors.append("build.kind must be 'commands', 'kbuild' or 'hook'")
        return
    _recipe_validate_env(build.get("env"), "build.env", errors,
                         RECIPE_BUILD_PLACEHOLDERS)
    _recipe_validate_debug_args(build.get("debug_args"),
                                "build.debug_args", errors,
                                RECIPE_BUILD_PLACEHOLDERS)
    if kind == "commands":
        _recipe_validate_steps(build.get("steps"), "build.steps", errors,
                               RECIPE_BUILD_PLACEHOLDERS, allow_stage=True)
        for key in ("make_args", "src_subdir"):
            if key in build:
                errors.append(f"build.{key} is only valid with kind "
                              f"'kbuild'")
        if any(k in build for k in RECIPE_HOOK_KEYS):
            errors.append("build script is only valid with kind 'hook'")
    elif kind == "kbuild":
        if "steps" in build:
            errors.append("build.steps is not allowed with kind 'kbuild'; "
                          "use make_args")
        if any(k in build for k in RECIPE_HOOK_KEYS):
            errors.append("build script is only valid with kind 'hook'")
        if "src_subdir" in build:
            _recipe_safe_relpath(build["src_subdir"], "build.src_subdir",
                                 errors, allow_glob=False)
        margs = build.get("make_args", [])
        if not isinstance(margs, list) or any(
                not isinstance(x, str) for x in margs):
            errors.append("build.make_args must be a list of strings")
        else:
            _recipe_placeholders_in(margs, "build.make_args", errors,
                                    RECIPE_BUILD_PLACEHOLDERS)
    elif kind == "hook":
        _recipe_hook_path(build, rdir, "build", errors)
        for key in ("steps", "make_args", "src_subdir"):
            if key in build:
                errors.append(f"build.{key} is not allowed with kind "
                              f"'hook'")


def _recipe_validate_test(test, errors):
    if test is None:
        return
    if not isinstance(test, dict):
        errors.append("test must be an object")
        return
    allowed = {"kind", "modes", "default_mode", "cmdline",
               "check_by_bind", "default_check", "bind_choices",
               "default_bind", "parse"}
    extra = sorted(set(test) - allowed)
    if extra:
        errors.append(f"test has unknown field(s): {', '.join(extra)}")
    if test.get("kind") != "payload":
        errors.append("test.kind must be 'payload' (unsupported test "
                      "kind)")
        return
    modes = test.get("modes")
    mode_names = []
    if not isinstance(modes, dict) or not modes:
        errors.append("test.modes must be a non-empty object")
    else:
        for name, spec in modes.items():
            w = f"test.modes.{name}"
            if not isinstance(name, str) or not name:
                errors.append("test.modes keys must be non-empty strings")
                continue
            mode_names.append(name)
            if not isinstance(spec, dict):
                errors.append(f"{w} must be an object")
                continue
            mex = sorted(set(spec) - {"arg", "isolate", "config"})
            if mex:
                errors.append(f"{w} has unknown field(s): "
                              f"{', '.join(mex)}")
            arg = spec.get("arg")
            if arg is not None and not isinstance(arg, str):
                errors.append(f"{w}.arg must be a string or null")
            elif isinstance(arg, str):
                _recipe_placeholders_in(arg, f"{w}.arg", errors,
                                        RECIPE_TEST_MODE_PLACEHOLDERS)
            iso = spec.get("isolate", True)
            if not isinstance(iso, bool):
                errors.append(f"{w}.isolate must be a boolean")
            cfg = spec.get("config", [])
            if not isinstance(cfg, list) or any(
                    not isinstance(s, str) or
                    not re.match(r"^CONFIG_[A-Za-z0-9_]+$", s)
                    for s in cfg):
                errors.append(f"{w}.config must be a list of CONFIG_* "
                              f"symbols")
    dflt = test.get("default_mode")
    if not isinstance(dflt, str) or dflt not in mode_names:
        errors.append("test.default_mode must name a mode in test.modes")
    cmdline = test.get("cmdline")
    cmdline_ok = isinstance(cmdline, list) and bool(cmdline) and all(
        isinstance(x, str) and x for x in cmdline)
    if not cmdline_ok:
        errors.append("test.cmdline must be a non-empty list of strings")
    else:
        _recipe_placeholders_in(cmdline, "test.cmdline", errors,
                                RECIPE_TEST_CMDLINE_PLACEHOLDERS)
        if any("{check}" in item for item in cmdline) and not (
                isinstance(test.get("default_check"), str) and
                test.get("default_check")):
            errors.append("test.default_check is required when test.cmdline "
                          "uses {check}")
    cbb = test.get("check_by_bind")
    if cbb is not None:
        if not isinstance(cbb, dict) or any(
                not isinstance(k, str) or not isinstance(v, str) or not v
                for k, v in cbb.items()):
            errors.append("test.check_by_bind must map bind values to "
                          "non-empty strings")
    if "default_check" in test and (
            not isinstance(test["default_check"], str) or
            not test["default_check"]):
        errors.append("test.default_check must be a non-empty string")
    choices = test.get("bind_choices", [0])
    if not isinstance(choices, list) or not choices or any(
            isinstance(x, bool) or not isinstance(x, int) for x in choices):
        errors.append("test.bind_choices must be a non-empty list of "
                      "integers")
        choices = [0]
    dbind = test.get("default_bind", choices[0])
    if isinstance(dbind, bool) or dbind not in choices:
        errors.append("test.default_bind must be one of bind_choices")
    parse = test.get("parse")
    if not isinstance(parse, dict):
        errors.append("test.parse must be an object")
        return
    pex = sorted(set(parse) - {
        "kernel_prefix", "result_prefix", "thread_prefix", "mask_regex",
        "pass_prefix", "result_missing"})
    if pex:
        errors.append(f"test.parse has unknown field(s): "
                      f"{', '.join(pex)}")
    for key in ("kernel_prefix", "result_prefix", "thread_prefix",
                "mask_regex", "pass_prefix"):
        if not isinstance(parse.get(key), str) or not parse.get(key):
            errors.append(f"test.parse.{key} must be a non-empty string")
    if isinstance(parse.get("mask_regex"), str) and parse["mask_regex"]:
        try:
            compiled = re.compile(parse["mask_regex"])
            if compiled.groups < 1:
                errors.append("test.parse.mask_regex must contain a "
                              "capturing group")
        except re.error as e:
            errors.append(f"test.parse.mask_regex is invalid: {e}")
    if "result_missing" in parse and (
            not isinstance(parse["result_missing"], str) or
            not parse["result_missing"]):
        errors.append("test.parse.result_missing must be a non-empty "
                      "string")


def recipe_errors(data, rdir, expected_name=None):
    errors = []
    if not isinstance(data, dict):
        return ["recipe.json must contain a JSON object"]
    allowed = {"schema", "name", "description", "source", "build",
               "modules", "userland", "test", "guest_dirs", "requires",
               "legacy_build_path", "legacy_userland_path"}
    extra = sorted(set(data) - allowed)
    if extra:
        errors.append(f"unknown top-level field(s): {', '.join(extra)}")
    if data.get("schema") != RECIPE_SCHEMA or isinstance(
            data.get("schema"), bool):
        errors.append(f"schema must be {RECIPE_SCHEMA}")
    name = data.get("name")
    if _recipe_bad_name(name):
        errors.append("name must be a simple recipe identifier")
    elif expected_name is not None and name != expected_name:
        errors.append(f"name '{name}' does not match recipe directory "
                      f"'{expected_name}'")
    if not isinstance(data.get("description"), str) or \
            not data["description"]:
        errors.append("description must be a non-empty string")
    if "build" not in data:
        errors.append("build is required")
    else:
        _recipe_validate_build(data.get("build"), rdir, errors)
    _recipe_validate_source(data.get("source"), rdir, errors)
    if "modules" not in data:
        errors.append("modules is required")
    else:
        _recipe_validate_modules(data.get("modules"), errors)
    _recipe_validate_userland(data.get("userland"), rdir, errors)
    _recipe_validate_test(data.get("test"), errors)
    guest_dirs = data.get("guest_dirs")
    if guest_dirs is not None:
        if not isinstance(guest_dirs, list):
            errors.append("guest_dirs must be a list")
        else:
            for i, d in enumerate(guest_dirs):
                w = f"guest_dirs[{i}]"
                if not isinstance(d, str) or not d.startswith("/") or \
                        d == "/":
                    errors.append(f"{w} must be an absolute path below /")
                    continue
                norm = os.path.normpath(d)
                if norm != d or ".." in d.split("/"):
                    errors.append(f"{w} must be a normalized absolute "
                                  f"path: '{d}'")
    _recipe_validate_requires(data.get("requires"), "requires", errors)
    for key in ("legacy_build_path", "legacy_userland_path"):
        if key in data and not isinstance(data[key], bool):
            errors.append(f"{key} must be a boolean")
    return errors


def recipe_manifest_hash(data, rdir):
    hooks = []
    for section in (data.get("build") or {}, data.get("userland") or {}):
        if not isinstance(section, dict):
            continue
        for key in RECIPE_HOOK_KEYS:
            if isinstance(section.get(key), str):
                rel = section[key]
                path = Path(rdir) / rel
                try:
                    digest = hashlib.sha256(path.read_bytes()).hexdigest()
                except OSError:
                    digest = None
                hooks.append({"path": rel, "sha256": digest})
    hooks.sort(key=lambda item: item["path"])
    canonical = json.dumps(data, sort_keys=True, separators=(",", ":"),
                           ensure_ascii=True)
    h = hashlib.sha256()
    h.update(canonical.encode())
    h.update(b"\n")
    h.update(json.dumps(hooks, sort_keys=True, separators=(",", ":"),
                        ensure_ascii=True).encode())
    return h.hexdigest()


def recipes_root():
    return Path(RECIPES_DIR)


def list_recipe_names(recipes_dir=None):
    root = Path(recipes_dir) if recipes_dir is not None else recipes_root()
    if not root.is_dir():
        return []
    names = []
    for child in sorted(root.iterdir(), key=lambda p: p.name):
        if child.is_dir() and not child.is_symlink() and \
                (child / "recipe.json").is_file():
            names.append(child.name)
    return names


def load_recipe(name, recipes_dir=None):
    root = Path(recipes_dir) if recipes_dir is not None else recipes_root()
    available = list_recipe_names(root)
    if _recipe_bad_name(name):
        fail(f"invalid recipe name '{name}'; available recipes: "
             f"{', '.join(available) or 'none'}")
    rdir = root / name
    if not rdir.is_dir() or rdir.is_symlink():
        fail(f"unknown recipe '{name}'; available recipes: "
             f"{', '.join(available) or 'none'} "
             f"(expected {rdir / 'recipe.json'})")
    manifest = rdir / "recipe.json"
    if not manifest.is_file():
        fail(f"recipe '{name}' is missing {manifest}")
    try:
        data = json.loads(manifest.read_text())
    except (OSError, ValueError) as e:
        fail(f"invalid JSON in {manifest}: {e}")
    errors = recipe_errors(data, rdir, expected_name=name)
    if errors:
        fail(f"invalid recipe '{name}': " + "; ".join(errors))
    recipe = dict(data)
    recipe["_dir"] = rdir
    recipe["_hash"] = recipe_manifest_hash(data, rdir)
    return recipe


def recipe_selected_name(args):
    value = getattr(args, "recipe", None)
    if value:
        return str(value)
    env = os.environ.get("KERNEL_HARNESS_RECIPE")
    if env:
        return env
    value = _local_config().get("default_recipe")
    if value:
        return str(value)
    return None


def select_recipe(args):
    name = recipe_selected_name(args)
    if not name:
        available = list_recipe_names()
        fail("no recipe selected; pass --recipe NAME, set "
             "KERNEL_HARNESS_RECIPE, or add \"default_recipe\" to "
             f"{LOCAL_CONFIG_PATH} (available recipes: "
             f"{', '.join(available) or 'none'})")
    return load_recipe(name)


def recipe_source(recipe):
    src = recipe.get("source") or {}
    return {"kind": src.get("kind", "git"),
            "required_paths": list(src.get("required_paths") or []),
            "dir": src.get("dir")}


def source_matches_recipe(path, recipe):
    path = Path(path)
    if not path.is_dir():
        return False
    for rel in recipe_source(recipe).get("required_paths"):
        if not (path / rel).exists():
            return False
    return True


def validate_source_tree(path, recipe):
    path = Path(path)
    if not path.is_dir():
        fail(f"recipe '{recipe['name']}' source tree does not exist or "
             f"is not a directory: {path}")
    missing = [rel for rel in recipe_source(recipe).get("required_paths")
               if not (path / rel).exists()]
    if missing:
        fail(f"source tree {path} does not match recipe "
             f"'{recipe['name']}': missing required path(s) "
             f"{', '.join(missing)}; pass --src PATH or set "
             f"\"source_repo\" in {LOCAL_CONFIG_PATH}")


def _local_config_source_repo():
    value = _local_config().get("source_repo")
    if not value:
        return None
    path = Path(str(value)).expanduser()
    if not path.is_absolute():
        path = SCRIPT_DIR / path
    return path


def find_repo(args, recipe=None):
    if getattr(args, "src", None):
        return Path(args.src).resolve()
    candidates = []
    try:
        out = subprocess.check_output(
            ["git", "-C", os.getcwd(), "rev-parse", "--show-toplevel"],
            stderr=subprocess.DEVNULL, text=True).strip()
        candidates.append(Path(out))
    except Exception:
        pass
    candidates.append(Path.cwd())
    configured = _local_config_source_repo()
    if configured is not None:
        candidates.append(configured)
    if recipe is not None:
        for cand in candidates:
            try:
                if source_matches_recipe(cand, recipe):
                    return cand.resolve()
            except OSError:
                continue
    return candidates[0] if candidates else Path.cwd()


# Recipe placeholder rendering and source export.

def expand_recipe_text(text, context):
    def repl(m):
        key = m.group(1)
        if key not in context:
            fail(f"recipe placeholder {{{key}}} is not available in this "
                 f"context")
        val = context[key]
        if isinstance(val, (list, tuple)):
            return " ".join(str(x) for x in val)
        if val is None:
            return ""
        return str(val)
    return RECIPE_PLACEHOLDER_RE.sub(repl, text)


def expand_recipe_argv(argv, context):
    out = []
    for arg in argv:
        if arg == "{debug_args}":
            out.extend(str(x) for x in (context.get("debug_args") or []))
        else:
            out.append(expand_recipe_text(arg, context))
    return out


def expand_recipe_env(env, context):
    if not env:
        return {}
    return {str(k): expand_recipe_text(v, context)
            for k, v in env.items()}


def recipe_steps(section):
    steps = []
    for step in section.get("steps") or []:
        if isinstance(step, list):
            steps.append({"argv": list(step), "env": {}, "cwd": None,
                          "stage": "make"})
        else:
            steps.append({
                "argv": list(step["argv"]),
                "env": dict(step.get("env") or {}),
                "cwd": step.get("cwd"),
                "stage": step.get("stage", "make"),
            })
    return steps


def resolve_recipe_step_cwd(cwd, src_dir, context):
    src_dir = Path(src_dir)
    if cwd is None:
        return src_dir
    expanded = expand_recipe_text(cwd, context)
    path = Path(expanded)
    if not path.is_absolute():
        path = src_dir / path
    try:
        path.resolve().relative_to(src_dir.resolve())
    except (OSError, ValueError):
        fail(f"recipe step cwd escapes source tree: {expanded}")
    if not path.is_dir():
        fail(f"recipe step cwd does not exist: {path}")
    return path


def prepare_recipe_command(recipe, section, step, context, base_env,
                           src_dir):
    env = base_env.copy()
    env.update(expand_recipe_env(section.get("env"), context))
    env.update(expand_recipe_env(step.get("env"), context))
    argv = expand_recipe_argv(step["argv"], context)
    cwd = resolve_recipe_step_cwd(step.get("cwd"), src_dir, context)
    return argv, env, cwd


def recipe_kbuild_command(recipe, context, src_dir, out_dir, make_env):
    build = recipe["build"]
    subdir = build.get("src_subdir")
    m_dir = Path(src_dir) / subdir if subdir else Path(src_dir)
    if not m_dir.is_dir():
        fail(f"recipe '{recipe['name']}' kbuild src_subdir '{subdir}' "
             f"does not exist under {src_dir}")
    margs = expand_recipe_argv(build.get("make_args") or [], context)
    argv = ["make", "-C", str(context["linux_obj"]), f"M={m_dir}",
            *margs, "modules"]
    env = make_env.copy()
    env.update(expand_recipe_env(build.get("env"), context))
    return argv, env, Path(src_dir)


def recipe_hook_script(recipe, section):
    for key in RECIPE_HOOK_KEYS:
        if key in section:
            return Path(recipe["_dir"]) / section[key]
    return None


def recipe_hook_env(recipe, context, base_env, hook, log, destdir=None):
    env = base_env.copy()
    env.update({
        "KERNEL_HARNESS_RECIPE_NAME": recipe["name"],
        "KERNEL_HARNESS_RECIPE_DIR": str(recipe["_dir"]),
        "KERNEL_HARNESS_RECIPE_HASH": recipe["_hash"],
        "KERNEL_HARNESS_HOOK": hook,
        "KERNEL_HARNESS_BUILD_DIR": str(context.get("build_dir") or ""),
        "KERNEL_HARNESS_SRC": str(context.get("src") or ""),
        "KERNEL_HARNESS_LINUX_SRC": str(context.get("linux_src") or ""),
        "KERNEL_HARNESS_LINUX_OBJ": str(context.get("linux_obj") or ""),
        "KERNEL_HARNESS_KERNEL_CC": str(context.get("kernel_cc") or ""),
        "KERNEL_HARNESS_KERNEL_LD": str(context.get("kernel_ld") or ""),
        "KERNEL_HARNESS_ARCH": str(context.get("arch") or ""),
        "KERNEL_HARNESS_KERNEL_RELEASE": str(
            context.get("kernel_release") or ""),
        "KERNEL_HARNESS_JOBS": str(context.get("jobs") or ""),
        "KERNEL_HARNESS_DEBUG": "1" if context.get("debug") else "0",
        "KERNEL_HARNESS_LOG": str(log),
    })
    if destdir is not None:
        env["KERNEL_HARNESS_DESTDIR"] = str(destdir)
    return env


def export_source_tree(repo, ref, src_dir, worktree_diff, recipe):
    src_dir = Path(src_dir)
    src = recipe_source(recipe)
    if src["kind"] == "local":
        print(f"exporting {repo} (recipe-local source) -> {src_dir}",
              file=sys.stderr)
        shutil.copytree(repo, src_dir, dirs_exist_ok=True, symlinks=True,
                        ignore=shutil.ignore_patterns(".git"))
        return None
    print(f"exporting {repo} @ {ref} -> {src_dir}", file=sys.stderr)
    p1 = subprocess.Popen(["git", "-C", str(repo), "archive",
                           "--format=tar", ref], stdout=subprocess.PIPE)
    p2 = subprocess.Popen(["tar", "-C", str(src_dir), "-xf", "-"],
                          stdin=p1.stdout)
    p1.stdout.close()
    rc2 = p2.wait()
    rc1 = p1.wait()
    if rc1 != 0 or rc2 != 0:
        die(f"failed to export source tree (git={rc1}, tar={rc2})")
    patch_file = None
    if worktree_diff:
        diff = subprocess.check_output(
            ["git", "-C", str(repo), "diff", "--binary", ref])
        if diff:
            patch_file = src_dir.parent / "working.patch"
            patch_file.write_bytes(diff)
            with open(patch_file, "rb") as f:
                p = subprocess.run(["patch", "-p1", "-d", str(src_dir)],
                                   stdin=f, stdout=subprocess.DEVNULL,
                                   stderr=subprocess.PIPE)
            if p.returncode != 0:
                die("failed to apply working-tree diff: " +
                    p.stderr.decode(errors="replace"))
    return patch_file


# Recipe module output resolution, validation and label staging.

def recipe_module_patterns(mod):
    return [mod["path"]] if "path" in mod else list(mod.get("paths") or [])


def recipe_fixed_module_basenames(mod):
    return [Path(p).name for p in recipe_module_patterns(mod)
            if not _recipe_glob_has_chars(p)]


def kernel_release_for_km(km):
    artifacts = km.get("artifacts")
    candidates = [km.get("kernel_release")]
    if isinstance(artifacts, dict):
        candidates.append(artifacts.get("kernel_release"))
    for value in candidates:
        if value:
            return str(value)
    root = km.get("root")
    if root:
        root = Path(root)
        for base in (root / "lib" / "modules",
                     root / "usr" / "lib" / "modules"):
            if base.is_dir():
                dirs = sorted(p.name for p in base.iterdir()
                              if p.is_dir() and not p.is_symlink())
                if len(dirs) == 1:
                    return dirs[0]
        for pattern in ("boot/vmlinuz-*", "boot/vmlinux-*",
                        "vmlinuz-*", "vmlinux-*"):
            matches = sorted(root.glob(pattern))
            if len(matches) == 1:
                name = matches[0].name
                for prefix in ("vmlinuz-", "vmlinux-"):
                    if name.startswith(prefix):
                        return name[len(prefix):]
    return None


def validate_built_module(path, kernel_arch, expected_release, label):
    path = Path(path)
    machine = _elf_machine(path)
    if machine is None:
        fail(f"{label} {path} is not an ELF file")
    mod_arch = ELF_ARCH_BY_MACHINE.get(machine)
    if mod_arch is None:
        fail(f"{label} {path} has unsupported ELF architecture {machine}")
    if mod_arch != kernel_arch:
        fail(f"{label} {path} has ELF architecture {machine}, expected "
             f"{kernel_arch}")
    if not expected_release:
        return
    try:
        data = path.read_bytes()
    except OSError as e:
        fail(f"cannot read {label} {path}: {e}")
    modinfo = _elf_modinfo_bytes(data)
    if not modinfo:
        return
    vermagic = None
    for item in modinfo.split(b"\0"):
        if item.startswith(b"vermagic="):
            vermagic = item[len(b"vermagic="):].decode(
                "utf-8", "replace").strip()
            break
    if not vermagic:
        return
    tokens = vermagic.split()
    release = tokens[0] if tokens else vermagic
    if release != expected_release:
        fail(f"{label} {path} was built for kernel release '{release}' "
             f"(vermagic '{vermagic}'), expected '{expected_release}'")


def _recipe_module_matches(pattern, base_dir):
    base_dir = Path(base_dir)
    if not base_dir.is_dir():
        return []
    if _recipe_glob_has_chars(pattern):
        try:
            matches = sorted(p for p in base_dir.glob(pattern)
                             if p.is_file() and not p.is_symlink())
        except (ValueError, OSError):
            return []
        return matches
    p = base_dir / pattern
    return [p] if p.is_file() and not p.is_symlink() else []


def resolve_recipe_module_outputs(recipe, src_dir, out_dir, kernel_arch,
                                  expected_release):
    src_dir = Path(src_dir)
    out_dir = Path(out_dir)
    entries = []
    seen = {}
    for mod in recipe.get("modules") or []:
        found_for_mod = []
        for pat in recipe_module_patterns(mod):
            matches = _recipe_module_matches(pat, src_dir)
            if not matches:
                matches = _recipe_module_matches(pat, out_dir)
            if not matches:
                fail(f"recipe '{recipe['name']}' module '{mod['name']}' "
                     f"output {pat!r} was not built under {src_dir} or "
                     f"{out_dir}")
            for path in matches:
                if path not in found_for_mod:
                    found_for_mod.append(path)
        for path in found_for_mod:
            basename = path.name
            if basename in seen:
                fail(f"recipe '{recipe['name']}' produced duplicate "
                     f"module output '{basename}' from modules "
                     f"'{seen[basename]}' and '{mod['name']}'")
            seen[basename] = mod["name"]
            validate_built_module(path, kernel_arch, expected_release,
                                  f"module '{mod['name']}'")
            entries.append({
                "name": mod["name"],
                "basename": basename,
                "path": path,
                "load": bool(mod.get("load", True)),
                "params": list(mod.get("params") or []),
            })
    return entries


def stage_recipe_modules(out_dir, entries):
    out_dir = Path(out_dir)
    staging = Path(tempfile.mkdtemp(prefix=".modules-", dir=str(out_dir)))
    manifest_modules = {}
    try:
        for entry in entries:
            dest = staging / entry["basename"]
            shutil.copy2(entry["path"], dest)
            manifest_modules[entry["basename"]] = {
                "name": entry["name"],
                "sha256": _sha256_of(dest),
                "size": dest.stat().st_size,
                "load": bool(entry["load"]),
                "params": list(entry["params"]),
            }
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    return staging, manifest_modules


def _read_json_obj(path):
    try:
        data = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def build_cache_valid(out_dir, recipe):
    out_dir = Path(out_dir)
    modules_dir = out_dir / "modules"
    manifest = _read_json_obj(out_dir / "manifest.json")
    if manifest is None or not modules_dir.is_dir():
        return False
    mmods = manifest.get("modules")
    if not isinstance(mmods, dict) or not mmods:
        return False
    for base in mmods:
        if not (modules_dir / base).is_file():
            return False
    mrecipe = manifest.get("recipe")
    if mrecipe is not None:
        if not isinstance(mrecipe, dict):
            return False
        if mrecipe.get("name") != recipe["name"]:
            return False
        if mrecipe.get("hash") != recipe["_hash"]:
            return False
        for mod in recipe.get("modules") or []:
            for base in recipe_fixed_module_basenames(mod):
                if base not in mmods or not (modules_dir / base).is_file():
                    return False
        return True
    if not recipe.get("legacy_build_path"):
        return False
    for mod in recipe.get("modules") or []:
        fixed = recipe_fixed_module_basenames(mod)
        if fixed:
            for base in fixed:
                if base not in mmods or not (modules_dir / base).is_file():
                    return False
        else:
            pats = [Path(p).name for p in recipe_module_patterns(mod)]
            if not any(any(fnmatch.fnmatch(base, pat) for pat in pats)
                       for base in mmods):
                return False
    return True


def label_module_entries(label_dir, recipe):
    label_dir = Path(label_dir)
    modules_dir = label_dir / "modules"
    manifest = _read_json_obj(label_dir / "manifest.json") or {}
    mmods = manifest.get("modules")
    if not isinstance(mmods, dict):
        mmods = {}
    entries = []
    for mod in recipe.get("modules") or []:
        name = mod["name"]
        basenames = []
        for base, meta in mmods.items():
            if isinstance(meta, dict) and meta.get("name") == name:
                if base not in basenames:
                    basenames.append(base)
        if not basenames:
            for base in recipe_fixed_module_basenames(mod):
                if base not in basenames:
                    basenames.append(base)
        if not basenames:
            pats = [Path(p).name for p in recipe_module_patterns(mod)]
            if modules_dir.is_dir():
                files = sorted(p.name for p in modules_dir.iterdir()
                               if p.is_file())
                for pat in pats:
                    for base in files:
                        if fnmatch.fnmatch(base, pat) and \
                                base not in basenames:
                            basenames.append(base)
        if not basenames:
            pats = [Path(p).name for p in recipe_module_patterns(mod)]
            basenames = pats[:1]
        for base in basenames:
            p = modules_dir / base
            entries.append({
                "name": name,
                "file": base,
                "load": bool(mod.get("load", True)),
                "params": list(mod.get("params") or []),
                "path": p if p.is_file() else None,
            })
    return entries


# ---------------------------------------------------------------------------
# Distro-aware build inputs, toolchains, host tools and runtime.
# ---------------------------------------------------------------------------

ELF_ARCH_BY_MACHINE = {
    "x86_64": "amd64", "x86-64": "amd64", "amd64": "amd64",
    "aarch64": "arm64", "arm64": "arm64",
    "riscv64": "riscv64",
    "ppc64le": "ppc64le",
    "s390x": "s390x",
    "armhf": "armhf",
    "i386": "i386",
}
ARCH_TRIPLETS = {
    "amd64": "x86_64-linux-gnu",
    "arm64": "aarch64-linux-gnu",
    "riscv64": "riscv64-linux-gnu",
    "ppc64le": "powerpc64le-linux-gnu",
    "s390x": "s390x-linux-gnu",
    "armhf": "arm-linux-gnueabihf",
    "i386": "i686-linux-gnu",
}
HOST_LIB_TRIPLETS = dict(ARCH_TRIPLETS)
HOST_TOOL_LOADERS = {
    "amd64": "ld-linux-x86-64.so.2",
    "arm64": "ld-linux-aarch64.so.1",
    "riscv64": "ld-linux-riscv64-lp64d.so.1",
    "ppc64le": "ld64.so.2",
    "s390x": "ld64.so.1",
    "armhf": "ld-linux-armhf.so.3",
    "i386": "ld-linux.so.2",
}
KBUILD_SRCARCH = {
    "amd64": "x86", "arm64": "arm64", "riscv64": "riscv",
    "ppc64le": "powerpc", "s390x": "s390", "armhf": "arm",
    "i386": "x86",
}
CROSS_TOOLCHAINS = {
    "arm64": {
        "prefix": "aarch64-linux-gnu-",
        "kbuild_arch": "arm64",
        "packages": [
            "gcc-aarch64-linux-gnu", "binutils-aarch64-linux-gnu",
            "libc6-dev-arm64-cross", "linux-libc-dev-arm64-cross",
        ],
        "libc_packages": [
            "libc6-dev-arm64-cross", "linux-libc-dev-arm64-cross",
        ],
        "versioned_packages": [
            "gcc-{gcc_major}-aarch64-linux-gnu",
            "libgcc-{gcc_major}-dev-arm64-cross",
        ],
    },
    "riscv64": {
        "prefix": "riscv64-linux-gnu-",
        "kbuild_arch": "riscv",
        "packages": [
            "gcc-riscv64-linux-gnu", "binutils-riscv64-linux-gnu",
            "libc6-dev-riscv64-cross", "linux-libc-dev-riscv64-cross",
        ],
        "libc_packages": [
            "libc6-dev-riscv64-cross", "linux-libc-dev-riscv64-cross",
        ],
        "versioned_packages": [
            "gcc-{gcc_major}-riscv64-linux-gnu",
            "libgcc-{gcc_major}-dev-riscv64-cross",
        ],
    },
    "ppc64le": {
        "prefix": "powerpc64le-linux-gnu-",
        "kbuild_arch": "powerpc",
        "packages": [
            "gcc-powerpc64le-linux-gnu",
            "binutils-powerpc64le-linux-gnu",
            "libc6-dev-ppc64el-cross", "linux-libc-dev-ppc64el-cross",
        ],
        "libc_packages": [
            "libc6-dev-ppc64el-cross", "linux-libc-dev-ppc64el-cross",
        ],
        "versioned_packages": [
            "gcc-{gcc_major}-powerpc64le-linux-gnu",
            "libgcc-{gcc_major}-dev-ppc64el-cross",
        ],
    },
    "s390x": {
        "prefix": "s390x-linux-gnu-",
        "kbuild_arch": "s390",
        "packages": [
            "gcc-s390x-linux-gnu", "binutils-s390x-linux-gnu",
            "libc6-dev-s390x-cross", "linux-libc-dev-s390x-cross",
        ],
        "libc_packages": [
            "libc6-dev-s390x-cross", "linux-libc-dev-s390x-cross",
        ],
        "versioned_packages": [
            "gcc-{gcc_major}-s390x-linux-gnu",
            "libgcc-{gcc_major}-dev-s390x-cross",
        ],
    },
    "armhf": {
        "prefix": "arm-linux-gnueabihf-",
        "kbuild_arch": "arm",
        "packages": [
            "gcc-arm-linux-gnueabihf",
            "binutils-arm-linux-gnueabihf",
            "libc6-dev-armhf-cross", "linux-libc-dev-armhf-cross",
        ],
        "libc_packages": [
            "libc6-dev-armhf-cross", "linux-libc-dev-armhf-cross",
        ],
        "versioned_packages": [
            "gcc-{gcc_major}-arm-linux-gnueabihf",
            "libgcc-{gcc_major}-dev-armhf-cross",
        ],
    },
    "i386": {
        "prefix": "i686-linux-gnu-",
        "kbuild_arch": "x86",
        "packages": [
            "gcc-i686-linux-gnu", "binutils-i686-linux-gnu",
            "libc6-dev-i386-cross", "linux-libc-dev-i386-cross",
        ],
        "libc_packages": [
            "libc6-dev-i386-cross", "linux-libc-dev-i386-cross",
        ],
        "versioned_packages": [
            "gcc-{gcc_major}-i686-linux-gnu",
            "libgcc-{gcc_major}-dev-i386-cross",
        ],
    },
}
HOST_TOOL_CRITICAL_SOURCES = {
    "scripts/basic/fixdep": ["scripts/basic/fixdep.c"],
    "scripts/basic/bin2c": ["scripts/basic/bin2c.c"],
    "scripts/kconfig/conf": None,
    "scripts/mod/modpost": None,
    "scripts/mod/mk_elfconfig": ["scripts/mod/mk_elfconfig.c"],
    "scripts/genksyms/genksyms": None,
    "scripts/kallsyms": ["scripts/kallsyms.c"],
    "scripts/recordmcount": ["scripts/recordmcount.c"],
    "scripts/unifdef": ["scripts/unifdef.c"],
}
HOST_TOOL_IGNORED_REL = (
    "tools/objtool/objtool",
    "tools/bpf/resolve_btfids/resolve_btfids",
)
HOST_TOOL_EXTRA_LIBS = {
    "scripts/gendwarfksyms/gendwarfksyms": ("-ldw", "-lelf", "-lz"),
}
HOST_TOOL_PACKAGE_HINTS = {
    "scripts/gendwarfksyms/gendwarfksyms":
        "libdw-dev, libelf development files and zlib1g-dev",
}
# Tools that only matter when the packaged config enables a feature.
HOST_TOOL_CONFIG_REQUIRED = {
    "scripts/gendwarfksyms/gendwarfksyms": "CONFIG_GENDWARFKSYMS",
}


def host_arch():
    machine = os.uname().machine
    arch = ARCH_ALIASES.get(str(machine).strip().lower())
    if arch is None:
        fail(f"unsupported host architecture '{machine}'; supported: "
             f"{', '.join(CANONICAL_ARCHES)}")
    return arch


def elf_arch_of(path):
    return ELF_ARCH_BY_MACHINE.get(_elf_machine(path))


def _kernel_arch(km):
    return canonical_arch(km.get("arch") or "amd64")


def _manifest_existing_file(km, key, fallback=()):
    path = manifest_path(km, key, fallback=fallback)
    if path is None:
        return None
    path = Path(path)
    if path.exists() or path.is_symlink():
        return path
    return None


def _decompress_config(path):
    path = Path(path)
    data = path.read_bytes()
    if path.name.endswith(".gz") or path.name.endswith(".config.gz"):
        try:
            data = gzip.decompress(data)
        except OSError as e:
            fail(f"cannot decompress kernel config {path}: {e}")
    return data


def _system_map_is_placeholder(path):
    try:
        if Path(path).stat().st_size < 1024:
            data = Path(path).read_bytes()
            return (b"System.map" in data or b"-dbg" in data or
                    b"linux-image" in data)
    except OSError:
        pass
    return False


def _module_tree_dirs(root, kernel_release=None):
    root = Path(root)
    dirs = []
    for base_rel in ("usr/lib/modules", "lib/modules"):
        base = root / base_rel
        if not base.is_dir():
            continue
        if kernel_release:
            exact = base / str(kernel_release)
            if exact.is_dir() and exact not in dirs:
                dirs.append(exact)
        for d in sorted(base.iterdir()):
            if d.is_dir() and d not in dirs:
                dirs.append(d)
    return dirs


def resolve_build_inputs(km):
    """Validate and normalize manifest-selected kernel build inputs."""
    kernel_id = km.get("id") or "unknown"
    notes = []
    actions = {}
    linux_src = _manifest_existing_file(km, "linux_src")
    linux_obj = _manifest_existing_file(km, "linux_obj")
    if linux_src is None:
        fail(f"kernel '{kernel_id}' has an invalid/unresolved linux_src "
             f"tree (manifest value {km.get('linux_src')!r}); re-fetch "
             f"the kernel or check the manifest")
    if linux_obj is None:
        fail(f"kernel '{kernel_id}' has an invalid/unresolved linux_obj "
             f"tree (manifest value {km.get('linux_obj')!r}); re-fetch "
             f"the kernel or check the manifest")
    linux_src = Path(linux_src)
    linux_obj = Path(linux_obj)
    if not linux_src.is_dir():
        fail(f"kernel '{kernel_id}' invalid header layout: linux_src "
             f"'{linux_src}' is not a directory")
    if not linux_obj.is_dir():
        fail(f"kernel '{kernel_id}' invalid header layout: linux_obj "
             f"'{linux_obj}' is not a directory")
    if not (linux_obj / "Makefile").is_file():
        fail(f"kernel '{kernel_id}' invalid header layout: missing "
             f"{linux_obj / 'Makefile'}; the kernel headers/devel tree "
             f"is incomplete or unsupported")
    if linux_src != linux_obj and not (linux_src / "Makefile").is_file():
        fail(f"kernel '{kernel_id}' invalid header layout: missing "
             f"{linux_src / 'Makefile'}; the kernel headers source tree "
             f"is incomplete or unsupported")
    scripts = linux_obj / "scripts"
    if not scripts.is_dir():
        fail(f"kernel '{kernel_id}' invalid header layout: missing "
             f"scripts/kbuild tree at {scripts}")
    if not any((scripts / n).exists() for n in
               ("Makefile.modpost", "Makefile.build", "Kbuild.include",
                "Makefile")):
        fail(f"kernel '{kernel_id}' unsupported kbuild layout: {scripts} "
             f"does not contain kbuild makefiles (expected at least one "
             f"of Makefile.modpost, Makefile.build, Kbuild.include)")

    root = _manifest_existing_file(km, "root")
    if root is None:
        root = Path(km.get("root") or "")
        if not root.is_dir():
            root = None
    kernel_release = km.get("kernel_release")
    module_dirs = _module_tree_dirs(root, kernel_release) if root else []

    # Ensure .config exists in linux_obj, copying it from the manifest or
    # module/boot location when a distro package ships it elsewhere.
    obj_cfg = linux_obj / ".config"
    cfg_candidates = []
    for key in ("config", "config_source"):
        p = _manifest_existing_file(km, key)
        if p is not None and p.is_file():
            cfg_candidates.append(p)
    for p in (obj_cfg, linux_src / ".config"):
        if p.is_file():
            cfg_candidates.append(p)
    if root is not None:
        boot = root / "boot"
        if boot.is_dir():
            cfg_candidates.extend(sorted(
                p for p in boot.glob("config*") if p.is_file()))
    for moddir in module_dirs:
        p = moddir / "config"
        if p.is_file():
            cfg_candidates.append(p)
    config_source = None
    config_action = "existing"
    if obj_cfg.is_file() and obj_cfg.stat().st_size > 0:
        config_source = obj_cfg
        config_action = "existing .config"
    else:
        for cand in cfg_candidates:
            if cand.is_file() and cand.stat().st_size > 0:
                config_source = cand
                break
    if config_source is None:
        fail(f"kernel '{kernel_id}' missing kernel .config: expected "
             f"{obj_cfg} or a manifest/boot/module config (manifest "
             f"config={km.get('config')!r}); the kernel headers package "
             f"looks incomplete")
    if not obj_cfg.is_file() or obj_cfg.stat().st_size == 0:
        data = _decompress_config(config_source)
        if not data:
            fail(f"kernel '{kernel_id}' kernel config {config_source} "
                 f"is empty")
        obj_cfg.parent.mkdir(parents=True, exist_ok=True)
        obj_cfg.write_bytes(data)
        config_action = f"copied from {config_source}"
        notes.append(f"copied .config from {config_source} to "
                     f"{obj_cfg}")
    else:
        config_source = config_source or obj_cfg
    actions["config"] = config_action

    # Generated kbuild configuration files (and their source fallback).
    auto_conf = linux_obj / "include/config/auto.conf"
    autoconf_h = linux_obj / "include/generated/autoconf.h"
    for label, dst, rel in (
            ("include/config/auto.conf", auto_conf,
             Path("include/config/auto.conf")),
            ("include/generated/autoconf.h", autoconf_h,
             Path("include/generated/autoconf.h"))):
        if dst.is_file():
            continue
        src = None
        if linux_src != linux_obj:
            cand = linux_src / rel
            if cand.is_file():
                src = cand
        if src is None:
            for moddir in module_dirs:
                cand = moddir / rel
                if cand.is_file():
                    src = cand
                    break
        if src is None:
            fail(f"kernel '{kernel_id}' missing generated kbuild file "
                 f"{label}: expected {dst}"
                 f"{f' or {linux_src / rel}' if linux_src != linux_obj else ''}; "
                 f"the kernel headers/devel package looks incomplete")
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
        actions[label] = f"copied from {src}"
        notes.append(f"copied {label} from {src} to {dst}")
    actions.setdefault("include/config/auto.conf", "existing")
    actions.setdefault("include/generated/autoconf.h", "existing")

    # Module.symvers (including Fedora/RHEL compressed symvers fallback).
    obj_symvers = linux_obj / "Module.symvers"
    symvers_source = None
    symvers_action = "existing"
    if obj_symvers.is_file() and obj_symvers.stat().st_size > 0:
        symvers_source = obj_symvers
    else:
        for key in ("module_symvers", "symvers"):
            p = _manifest_existing_file(km, key)
            if p is not None and p.is_file() and p.stat().st_size > 0:
                symvers_source = p
                break
    if symvers_source is None:
        for cand in (linux_src / "Module.symvers",):
            if cand.is_file() and cand.stat().st_size > 0:
                symvers_source = cand
                break
    if symvers_source is None:
        plain_candidates = []
        compressed = []
        for base in (linux_obj, linux_src, *module_dirs):
            if not base.is_dir():
                continue
            p = base / "Module.symvers"
            if p.is_file() and p.stat().st_size > 0:
                plain_candidates.append(p)
            for name in ("symvers.xz", "symvers.gz", "symvers.zst",
                         "Module.symvers.xz", "Module.symvers.gz"):
                p = base / name
                if p.is_file() and p.stat().st_size > 0:
                    compressed.append(p)
        if plain_candidates:
            symvers_source = plain_candidates[0]
        elif compressed:
            src = compressed[0]
            try:
                data = decompress_metadata_bytes(
                    src.read_bytes(), src.name, url=str(src))
            except HarnessError as e:
                fail(f"cannot decompress {src} for kernel '{kernel_id}': "
                     f"{e}")
            if not data:
                fail(f"decompressed Module.symvers from {src} is empty")
            obj_symvers.write_bytes(data)
            symvers_source = obj_symvers
            symvers_action = f"decompressed from {src}"
            notes.append(f"decompressed Module.symvers from {src} to "
                         f"{obj_symvers}")
    if symvers_source is None:
        searched = [str(obj_symvers), str(linux_src / "Module.symvers")] + [
            str(d) for d in module_dirs]
        fail(f"kernel '{kernel_id}' missing Module.symvers: checked "
             f"{', '.join(searched)} (and symvers.xz/.gz/.zst); "
             f"the kernel headers/devel package is incomplete")
    if symvers_source != obj_symvers:
        if not obj_symvers.exists():
            shutil.copy2(symvers_source, obj_symvers)
            symvers_action = f"copied from {symvers_source}"
            notes.append(f"copied Module.symvers from {symvers_source} to "
                         f"{obj_symvers}")
        symvers_source = obj_symvers
    if symvers_source.stat().st_size == 0:
        fail(f"kernel '{kernel_id}' Module.symvers {symvers_source} is "
             f"empty")
    actions["module_symvers"] = symvers_action

    # System.map is optional and Debian placeholders carry no symbols.
    system_map = _manifest_existing_file(km, "system_map")
    if system_map is None:
        for base in (root / "boot" if root else None,
                     *module_dirs, linux_obj, linux_src):
            if base is None or not Path(base).is_dir():
                continue
            cands = sorted(p for p in Path(base).glob("System.map*")
                           if p.is_file())
            if cands:
                hinted = [p for p in cands
                          if kernel_release and str(kernel_release) in p.name]
                system_map = hinted[0] if hinted else cands[0]
                break
    artifacts = km.get("artifacts") if isinstance(km.get("artifacts"), dict) else {}
    placeholder = bool(artifacts.get("system_map_placeholder"))
    if system_map is not None:
        placeholder = placeholder or _system_map_is_placeholder(system_map)
    actions["system_map"] = (
        "placeholder (symbols not required)" if placeholder else
        ("present" if system_map else "absent"))

    # Ensure module build/source links exist inside the extracted root.
    links_created = []
    if root is not None and root.is_dir():
        try:
            links_created = ensure_module_links(root, linux_src, linux_obj)
        except OSError as e:
            fail(f"cannot ensure module build/source links for kernel "
                 f"'{kernel_id}': {e}")
        if links_created:
            notes.append(f"created/repaired {len(links_created)} module "
                         f"build/source link(s)")

    return {
        "linux_src": str(linux_src),
        "linux_obj": str(linux_obj),
        "config": str(obj_cfg),
        "config_source": str(config_source),
        "auto_conf": str(auto_conf),
        "autoconf_h": str(autoconf_h),
        "module_symvers": str(obj_symvers),
        "symvers_source": str(symvers_source),
        "system_map": str(system_map) if system_map else None,
        "system_map_placeholder": placeholder,
        "module_links_created": links_created,
        "actions": actions,
        "notes": notes,
    }


def _config_quote(value):
    return str(value).replace("\\", "\\\\").replace('"', '\\"')


def apply_config_changes(km, updates):
    """Rewrite .config, auto.conf and autoconf.h for clear/set updates.

    updates is a list of (name, kind, value) with kind in str/int/bool.
    Missing files are left untouched (only present files are updated).
    """
    norm = {}
    for name, kind, value in updates or []:
        norm[name] = (kind, value)
    if not norm:
        return
    obj = Path(km["linux_obj"])
    cfg = obj / ".config"
    auto_conf = obj / "include/config/auto.conf"
    autoconf_h = obj / "include/generated/autoconf.h"

    def config_line(name, kind, value):
        if kind == "str":
            return f'{name}="{_config_quote(value)}"'
        if kind == "int":
            return f"{name}={value}"
        return f"{name}=y" if value else f"# {name} is not set"

    def make_line(name, kind, value):
        if kind == "str":
            return f"{name}={value}"
        if kind == "int":
            return f"{name}={value}"
        return f"{name}=y" if value else None

    def header_line(name, kind, value):
        if kind == "str":
            return f'#define {name} "{_config_quote(value)}"'
        if kind == "int":
            return f"#define {name} {value}"
        return f"#define {name} 1" if value else None

    def rewrite(path, formatter):
        if not path.is_file():
            return
        lines = path.read_text().splitlines()
        out = []
        for line in lines:
            replaced = False
            for name, (kind, value) in norm.items():
                if (line.startswith(name + "=") or
                        line == f"# {name} is not set" or
                        line.startswith("#define " + name + " ") or
                        line.startswith("#define " + name + "\t") or
                        line == f"#define {name}"):
                    new = formatter(name, kind, value)
                    if new is not None:
                        out.append(new)
                    replaced = True
                    break
            if not replaced:
                out.append(line)
        path.write_text("\n".join(out) + "\n")

    rewrite(cfg, config_line)
    rewrite(auto_conf, make_line)
    rewrite(autoconf_h, header_line)


def apply_config_clears(km, clear_list):
    if not clear_list:
        return
    updates = []
    for name, is_str in clear_list:
        if is_str:
            updates.append((name, "str", ""))
        else:
            updates.append((name, "bool", False))
    apply_config_changes(km, updates)


def _run_capture(cmd, timeout=60):
    try:
        p = subprocess.run(cmd, stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT, text=True,
                           env={**os.environ, "LC_ALL": "C"},
                           timeout=timeout)
        return p.returncode, p.stdout or ""
    except (OSError, subprocess.SubprocessError) as e:
        return -1, str(e)


def _version_number(text, label=None):
    matches = re.findall(r"(\d+)\.(\d+)(?:\.(\d+))?", text)
    if not matches:
        return None
    major, minor, patch = matches[-1]
    return (int(major) * 10000 + int(minor) * 100 +
            int(patch or 0))


def _tool_version_info(tc):
    cc = tc["cc"]
    rc, out = _run_capture([cc, "--version"])
    cc_text = None
    if rc == 0 and out:
        cc_text = out.splitlines()[0].replace("#", "").strip()
    rc, out = _run_capture([cc, "-dumpfullversion", "-dumpversion"])
    gcc_version = None
    if rc == 0:
        for line in out.splitlines():
            line = line.strip()
            if re.match(r"^\d+\.\d+(\.\d+)?$", line):
                gcc_version = _version_number(line)
    if gcc_version is None and cc_text:
        gcc_version = _version_number(cc_text)
    as_rc, as_out = _run_capture([tc["as"], "--version"])
    as_version = _version_number(as_out) if as_rc == 0 else None
    ld_rc, ld_out = _run_capture([tc["ld"], "--version"])
    ld_version = _version_number(ld_out) if ld_rc == 0 else None
    return {
        "cc_version_text": cc_text,
        "gcc_version": gcc_version,
        "as_version": as_version,
        "ld_version": ld_version,
    }


def _host_pahole_version():
    rc, out = _run_capture(["pahole", "--version"])
    if rc != 0:
        return None
    m = re.search(r"v?(\d+)\.(\d+)", out)
    if not m:
        return None
    return int(m.group(1)) * 100 + int(m.group(2))


def _host_gcc_major():
    rc, out = _run_capture(["gcc", "-dumpversion"])
    if rc == 0:
        m = re.match(r"^(\d+)", out.strip())
        if m:
            return m.group(1)
    rc, out = _run_capture(["gcc", "--version"])
    if rc == 0:
        m = re.search(r"(\d+)\.\d+", out)
        if m:
            return m.group(1)
    return None


def resolve_toolchain(km):
    kernel_arch = _kernel_arch(km)
    host = host_arch()
    host_cc = os.environ.get("HOSTCC") or "gcc"
    if kernel_arch == host:
        cc = os.environ.get("KERNEL_CC") or "gcc"
        ld = os.environ.get("KERNEL_LD") or "ld"
        return {
            "mode": "native",
            "kernel_arch": kernel_arch,
            "host_arch": host,
            "cc": cc,
            "ld": ld,
            "as": "as",
            "ar": "ar",
            "objcopy": "objcopy",
            "objdump": "objdump",
            "nm": "nm",
            "strip": "strip",
            "readelf": "readelf",
            "host_cc": host_cc,
            "prefix": None,
            "kbuild_arch": None,
            "cross_compile": None,
        }
    spec = CROSS_TOOLCHAINS.get(kernel_arch)
    if spec is None:
        crosses = ", ".join(sorted(CROSS_TOOLCHAINS))
        fail(f"cross-building {kernel_arch} kernels on a {host} host is "
             f"not supported; supported builds: native on the host arch "
             f"and cross targets {crosses}")
    prefix = spec["prefix"]
    return {
        "mode": "cross",
        "kernel_arch": kernel_arch,
        "host_arch": host,
        "cc": prefix + "gcc",
        "ld": prefix + "ld",
        "as": prefix + "as",
        "ar": prefix + "ar",
        "objcopy": prefix + "objcopy",
        "objdump": prefix + "objdump",
        "nm": prefix + "nm",
        "strip": prefix + "strip",
        "readelf": prefix + "readelf",
        "host_cc": host_cc,
        "prefix": prefix,
        "kbuild_arch": spec["kbuild_arch"],
        "cross_compile": prefix,
        "packages": list(spec["packages"]),
        "versioned_packages": list(spec["versioned_packages"]),
    }


def preflight_toolchain(tc, which=None):
    which = which or shutil.which
    missing = []
    if tc["mode"] == "native":
        if which(tc["cc"]) is None:
            fail(f"host C compiler '{tc['cc']}' not found; install gcc "
                 f"(or set KERNEL_CC to a working compiler)")
        return
    required = [
        (tc["cc"], "gcc"),
        (tc["as"], "binutils"),
        (tc["ld"], "binutils"),
        (tc["ar"], "binutils"),
        (tc["objcopy"], "binutils"),
        (tc["objdump"], "binutils"),
        (tc["nm"], "binutils"),
        (tc["strip"], "binutils"),
        (tc["readelf"], "binutils"),
        (tc["host_cc"], "host-gcc"),
    ]
    for cmd, kind in required:
        if which(cmd) is None:
            missing.append((cmd, kind))
    if not missing:
        return
    pkgs = []
    gcc_major = _host_gcc_major()
    for cmd, kind in missing:
        if kind == "gcc":
            for p in tc.get("packages") or []:
                if p.startswith("gcc-"):
                    pkgs.append(p)
            for p in tc.get("versioned_packages") or []:
                if gcc_major:
                    pkgs.append(p.format(gcc_major=gcc_major))
            pkgs.extend(tc.get("libc_packages") or [])
        elif kind == "binutils":
            for p in tc.get("packages") or []:
                if p.startswith("binutils-"):
                    pkgs.append(p)
        elif kind == "host-gcc":
            pkgs.append("gcc")
    seen = []
    for p in pkgs:
        if p not in seen:
            seen.append(p)
    names = ", ".join(cmd for cmd, _kind in missing)
    fail(f"missing {tc['kernel_arch']} cross-toolchain prerequisite(s) "
         f"on {tc['host_arch']} host: {names}; install Debian/Ubuntu "
         f"packages: {' '.join(seen)} (the harness does not install "
         f"packages automatically)")


def build_env(tc, stage="configure"):
    env = os.environ.copy()
    defaults = (
        ("KBUILD_BUILD_USER", "kernel-harness"),
        ("KBUILD_BUILD_HOST", "kernel-harness"),
        ("KBUILD_BUILD_TIMESTAMP", "Thu Jan  1 00:00:00 UTC 1970"),
    )
    defaults_applied = []
    for key, value in defaults:
        if not env.get(key):
            env[key] = value
            defaults_applied.append(key)
    if tc["mode"] == "native":
        env.setdefault("KERNEL_CC", tc["cc"])
        meta = {
            "defaults_applied": defaults_applied,
            "kbuild_env": {k: env.get(k) for k, _ in defaults},
            "toolchain_env": {},
        }
        return env, meta
    env["KERNEL_CC"] = tc["cc"]
    env["KERNEL_LD"] = tc["ld"]
    env["KERNEL_CROSS_COMPILE"] = tc["cross_compile"]
    env["KERNEL_ARCH"] = tc["kbuild_arch"]
    env["ARCH"] = tc["kbuild_arch"]
    env["CROSS_COMPILE"] = tc["cross_compile"]
    env["HOSTCC"] = tc["host_cc"]
    env["HOSTLD"] = tc["host_cc"]
    env["HOSTAR"] = "ar"
    env["HOSTNM"] = "nm"
    env["HOSTOBJCOPY"] = "objcopy"
    env["HOSTOBJDUMP"] = "objdump"
    env["HOSTREADELF"] = "readelf"
    env["HOSTSTRIP"] = "strip"
    if stage == "make":
        env["CC"] = tc["cc"]
        env["LD"] = tc["ld"]
        env["AS"] = tc["as"]
        env["AR"] = tc["ar"]
        env["OBJCOPY"] = tc["objcopy"]
        env["OBJDUMP"] = tc["objdump"]
        env["NM"] = tc["nm"]
        env["STRIP"] = tc["strip"]
        env["READELF"] = tc["readelf"]
        # Kernel headers from some distributions hardcode versioned host
        # and target compilers in their Makefiles, which ignores plain
        # environment variables. Command-line variable assignments passed
        # through MAKEFLAGS override those assignments (unlike -e, which
        # changes make's implicit-rule behavior) and propagate to sub-makes.
        overrides = [
            ("CC", tc["cc"]),
            ("LD", tc["ld"]),
            ("AS", tc["as"]),
            ("AR", tc["ar"]),
            ("OBJCOPY", tc["objcopy"]),
            ("OBJDUMP", tc["objdump"]),
            ("NM", tc["nm"]),
            ("STRIP", tc["strip"]),
            ("READELF", tc["readelf"]),
            ("HOSTCC", tc["host_cc"]),
            ("HOSTLD", tc["host_cc"]),
            ("HOSTAR", "ar"),
            ("HOSTNM", "nm"),
            ("HOSTOBJCOPY", "objcopy"),
            ("HOSTOBJDUMP", "objdump"),
            ("HOSTREADELF", "readelf"),
            ("HOSTSTRIP", "strip"),
            ("ARCH", tc["kbuild_arch"]),
            ("CROSS_COMPILE", tc["cross_compile"]),
        ]
        if tc["kernel_arch"] == "ppc64le":
            # GCC 12 places -fpatchable-function-entry nops before the
            # ppc64 TOC setup prologue, which makes modules fault on init.
            # Older kernels use ftrace mcount instead; patchable entries
            # are not required for module loading or tests.
            kcflags = (env.get("KCFLAGS") or "").strip()
            env["KCFLAGS"] = (kcflags + " -fpatchable-function-entry=0"
                              ).strip()
            overrides.append(("KCFLAGS", env["KCFLAGS"]))
        flags = (env.get("MAKEFLAGS") or "").strip()
        assign = " ".join(f"{k}={v}" for k, v in overrides)
        env["MAKEFLAGS"] = (flags + " " + assign).strip()
    toolchain_env = {
        k: env[k] for k in (
            "KERNEL_CC", "KERNEL_LD", "KERNEL_CROSS_COMPILE",
            "KERNEL_ARCH", "ARCH", "CROSS_COMPILE", "HOSTCC",
            "HOSTLD", "HOSTAR", "HOSTNM", "HOSTOBJCOPY",
            "HOSTOBJDUMP", "HOSTREADELF", "HOSTSTRIP")}
    if stage == "make":
        toolchain_env.update({k: env[k] for k in (
            "CC", "LD", "AS", "AR", "OBJCOPY", "OBJDUMP", "NM",
            "STRIP", "READELF")})
    return env, {
        "defaults_applied": defaults_applied,
        "kbuild_env": {k: env.get(k) for k, _ in defaults},
        "toolchain_env": toolchain_env,
    }


def compiler_accepts(cc, flags, code=b"int x;\n"):
    if not flags and not code:
        return True
    try:
        p = subprocess.run(
            [cc, "-Werror"] + list(flags) +
            ["-x", "c", "-c", "-o", "/dev/null", "-"],
            input=code, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL)
    except OSError:
        return False
    return p.returncode == 0


def sanitize_cc_flags(km, cc, toolchain=None, arch=None):
    """Clear unsupported compiler configs and align metadata to this cc."""
    obj = Path(km["linux_obj"])
    cfg = obj / ".config"
    text = cfg.read_text()
    updates = []
    cleared = []
    updated = []

    def add_clear(name, is_str):
        if name not in [n for n, _ in cleared]:
            cleared.append((name, is_str))

    opt_re = re.compile(r'^(CONFIG_CC_OPT_\w+)="(.*)"$', re.M)
    for name, val in opt_re.findall(text):
        if val and not compiler_accepts(cc, shlex.split(val)):
            add_clear(name, True)
    m = re.search(r'^CONFIG_FUNCTION_ALIGNMENT=(\d+)$', text, re.M)
    align = m.group(1) if m else None
    align_ok = True
    min_ok = True
    if align is not None:
        align_ok = compiler_accepts(cc, [f"-falign-functions={align}"])
        min_ok = compiler_accepts(
            cc, [f"-fmin-function-alignment={align}"])
        has_min = bool(re.search(
            r'^CONFIG_CC_HAS_MIN_FUNCTION_ALIGNMENT=y$', text, re.M))
        is_clang = bool(re.search(
            r'^CONFIG_CC_IS_CLANG=y$', text, re.M))
        if has_min and not min_ok:
            add_clear("CONFIG_CC_HAS_MIN_FUNCTION_ALIGNMENT", False)
        if not min_ok and not is_clang and re.search(
                r'^CONFIG_CC_HAS_SANE_FUNCTION_ALIGNMENT=y$', text, re.M):
            # Kconfig defines SANE as MIN || CLANG; keep it consistent so
            # __cold is suppressed when -falign-functions ignores cold code.
            add_clear("CONFIG_CC_HAS_SANE_FUNCTION_ALIGNMENT", False)
        if int(align) != 0 and not align_ok and not (has_min and min_ok):
            updates.append(("CONFIG_FUNCTION_ALIGNMENT", "int", 0))
            updated.append({
                "name": "CONFIG_FUNCTION_ALIGNMENT",
                "value": 0,
                "reason": "compiler supports neither function alignment "
                          "flag",
            })
        if not align_ok and re.search(
                r'^CONFIG_CC_HAS_SANE_FUNCTION_ALIGNMENT=y$', text, re.M):
            add_clear("CONFIG_CC_HAS_SANE_FUNCTION_ALIGNMENT", False)
    feature_probes = {
        "CONFIG_CC_HAS_ASSUME":
            b"void f(int x) { __attribute__((__assume__(x))); }\n",
        "CONFIG_CC_HAS_COUNTED_BY":
            b"struct s { int n; char a[] "
            b"__attribute__((__counted_by__(n))); };\n",
        "CONFIG_CC_HAS_COUNTED_BY_PTR":
            b"struct s { int n; int *p "
            b"__attribute__((__counted_by__(n))); };\n",
        "CONFIG_CC_HAS_MULTIDIMENSIONAL_NONSTRING":
            b"struct s { char n; char a[2][2] "
            b"__attribute__((__nonstring__)); };\n",
        "CONFIG_CC_HAS_ASM_INLINE":
            b"static inline void f(void) { asm inline(\"\"); }\n",
        "CONFIG_CC_HAS_NO_PROFILE_FN_ATTR":
            b"void f(void) "
            b"__attribute__((no_profile_instrument_function));\n",
        "CONFIG_CC_HAS_ASM_GOTO_OUTPUT":
            b"int f(int x) { asm goto(\"\" : \"=r\"(x) : : : out); "
            b"out: return x; }\n",
    }
    flag_probes = {
        "CONFIG_CC_HAS_AUTO_VAR_INIT_ZERO":
            ["-ftrivial-auto-var-init=zero"],
        "CONFIG_CC_HAS_AUTO_VAR_INIT_PATTERN":
            ["-ftrivial-auto-var-init=pattern"],
        "CONFIG_CC_HAS_ZERO_CALL_USED_REGS":
            ["-fzero-call-used-regs=all"],
    }
    for sym, code in feature_probes.items():
        if re.search(rf"^{sym}=y$", text, re.M) and \
                not compiler_accepts(cc, [], code):
            add_clear(sym, False)
    for sym, flags in flag_probes.items():
        if re.search(rf"^{sym}=y$", text, re.M) and \
                not compiler_accepts(cc, flags):
            add_clear(sym, False)
    for name, is_str in cleared:
        if is_str:
            updates.append((name, "str", ""))
        else:
            updates.append((name, "bool", False))

    if toolchain is None:
        toolchain = {"cc": cc, "as": "as", "ld": "ld"}
    info = _tool_version_info(toolchain)

    def config_value(symbol, is_string=False):
        if is_string:
            mm = re.search(rf'^{symbol}="(.*)"$', text, re.M)
            return mm.group(1) if mm else None
        mm = re.search(rf"^{symbol}=(\d+)$", text, re.M)
        return int(mm.group(1)) if mm else None

    if info["cc_version_text"] and \
            config_value("CONFIG_CC_VERSION_TEXT", True) != \
            info["cc_version_text"]:
        updates.append(("CONFIG_CC_VERSION_TEXT", "str",
                        info["cc_version_text"]))
        updated.append({
            "name": "CONFIG_CC_VERSION_TEXT",
            "value": info["cc_version_text"],
            "reason": "compiler version metadata",
        })
    if re.search(r'^CONFIG_CC_IS_GCC=y$', text, re.M) and \
            info["gcc_version"] is not None and \
            config_value("CONFIG_GCC_VERSION") != info["gcc_version"]:
        updates.append(("CONFIG_GCC_VERSION", "int",
                        info["gcc_version"]))
        updated.append({
            "name": "CONFIG_GCC_VERSION",
            "value": info["gcc_version"],
            "reason": "compiler version metadata",
        })
    for symbol, key in (("CONFIG_AS_VERSION", "as_version"),
                        ("CONFIG_LD_VERSION", "ld_version")):
        if info[key] is not None and \
                config_value(symbol) != info[key]:
            updates.append((symbol, "int", info[key]))
            updated.append({
                "name": symbol,
                "value": info[key],
                "reason": "binutils version metadata",
            })
    if updates:
        apply_config_changes(km, updates)
    if cleared:
        names = ", ".join(n for n, _ in cleared)
        print(f"cleared compiler flags unsupported by {cc}: {names}",
              file=sys.stderr)
    if updated:
        names = ", ".join(
            f"{u['name']}={u['value']}" for u in updated)
        print(f"updated kernel build metadata for {cc}: {names}",
              file=sys.stderr)
    return {
        "cleared": [n for n, _ in cleared],
        "cleared_strings": [n for n, is_str in cleared if is_str],
        "updated": updated,
        "alignment": align,
        "compiler": {
            "cc_version_text": info["cc_version_text"],
            "gcc_version": info["gcc_version"],
            "as_version": info["as_version"],
            "ld_version": info["ld_version"],
        },
        "config_path": str(cfg),
        "auto_conf": str(obj / "include/config/auto.conf"),
        "autoconf_h": str(obj / "include/generated/autoconf.h"),
    }


def host_glibc_version():
    try:
        ver = os.confstr("CS_GNU_LIBC_VERSION").split()[1]
        return tuple(int(x) for x in ver.split(".")[:2])
    except Exception:
        return (0, 0)


def _iter_scan_roots(km, inputs=None):
    """Yield (real_root, prefix) scan roots for packaged ELF tools."""
    pairs = []

    def add(path, prefix=""):
        if path is None:
            return
        p = Path(path)
        if not p.exists():
            return
        real = Path(os.path.realpath(p))
        if not real.is_dir():
            return
        key = (str(real), prefix)
        if key not in pairs:
            pairs.append(key)

    if inputs:
        obj = Path(inputs["linux_obj"])
        src = Path(inputs["linux_src"])
        for base in (obj, src):
            add(base / "scripts", "scripts")
            add(base / "tools", "tools")
        kb = _manifest_existing_file(km, "kbuild")
        if kb is not None:
            add(kb, "")
    root = _manifest_existing_file(km, "root")
    if root is not None and Path(root).is_dir():
        usr_src = Path(root) / "usr/src"
        if usr_src.is_dir():
            for d in sorted(usr_src.iterdir()):
                if not d.is_dir():
                    continue
                if d.name.startswith(("linux-headers-", "linux-hwe-",
                                      "linux-kbuild-")):
                    add(d / "scripts", "scripts")
                    add(d / "tools", "tools")
                elif d.name == "kernels":
                    for sub in sorted(d.iterdir()):
                        if sub.is_dir():
                            add(sub / "scripts", "scripts")
                            add(sub / "tools", "tools")
        for base in (Path(root) / "usr/lib", Path(root) / "lib"):
            if base.is_dir():
                for d in sorted(base.glob("linux-kbuild-*")):
                    add(d, "")
    return pairs


def _iter_elf_executables(scan_roots, host_arch, limit=64 * 1024 * 1024):
    """Yield (key, real_path, machine, arch) for executable ELFs."""
    seen = set()
    for root_str, prefix in scan_roots:
        root = Path(root_str)
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames.sort()
            for filename in sorted(filenames):
                if filename.endswith((".orig", ".o", ".a", ".cmd", ".d") ):
                    continue
                path = Path(dirpath) / filename
                try:
                    if not path.is_file():
                        continue
                    if path.stat().st_size > limit:
                        continue
                    if not os.access(path, os.X_OK):
                        continue
                    real = Path(os.path.realpath(path))
                    if real in seen:
                        continue
                    machine = _elf_machine(real)
                    if machine is None:
                        continue
                    arch = ELF_ARCH_BY_MACHINE.get(machine)
                    if arch is None:
                        continue
                    rel = path.relative_to(root).as_posix()
                    key = f"{prefix}/{rel}" if prefix else rel
                    seen.add(real)
                    yield key, real, machine, arch
                except OSError:
                    continue


def elfs_needing_newer_glibc(km, host_ver, host_arch=None):
    host_arch = host_arch or globals()["host_arch"]()
    found = []
    seen = set()
    scan_roots = []
    root = _manifest_existing_file(km, "root")
    if root is not None and Path(root).is_dir():
        usr_src = Path(root) / "usr/src"
        if usr_src.is_dir():
            for d in sorted(usr_src.iterdir()):
                if not d.is_dir():
                    continue
                if d.name.startswith(("linux-headers-", "linux-hwe-",
                                      "linux-kbuild-")):
                    for sub in ("scripts", "tools"):
                        if (d / sub).is_dir():
                            scan_roots.append((str(Path(os.path.realpath(d / sub))), sub))
                elif d.name == "kernels":
                    for subdir in sorted(d.iterdir()):
                        if not subdir.is_dir():
                            continue
                        for sub in ("scripts", "tools"):
                            if (subdir / sub).is_dir():
                                scan_roots.append((str(Path(os.path.realpath(subdir / sub))), sub))
        for base in (Path(root) / "usr/lib", Path(root) / "lib"):
            if base.is_dir():
                for d in sorted(base.glob("linux-kbuild-*")):
                    if d.is_dir():
                        scan_roots.append((str(Path(os.path.realpath(d))), ""))
    for key in ("linux_obj", "linux_src"):
        p = _manifest_existing_file(km, key)
        if p is not None and Path(p).is_dir():
            for sub in ("scripts", "tools"):
                if (Path(p) / sub).is_dir():
                    scan_roots.append((str(Path(os.path.realpath(Path(p) / sub))), sub))
    kb = _manifest_existing_file(km, "kbuild")
    if kb is not None and Path(kb).is_dir():
        scan_roots.append((str(Path(os.path.realpath(kb))), ""))
    dedup = []
    for item in scan_roots:
        if item not in dedup:
            dedup.append(item)
    for key, real, machine, arch in _iter_elf_executables(dedup, host_arch):
        if arch != host_arch:
            continue
        if real in seen:
            continue
        seen.add(real)
        try:
            if real.stat().st_size > 8 * 1024 * 1024:
                continue
        except OSError:
            continue
        data = real.read_bytes()
        vers = [(int(a), int(b)) for a, b in
                re.findall(rb"GLIBC_(\d+)\.(\d+)", data)]
        if vers and max(vers) > host_ver:
            found.append(real)
    return sorted(set(found))


def _libc_from_debian(km, data_dir, host_arch):
    adapter = get_adapter("debian")
    candidates = []
    release = km.get("release")
    stream = km.get("stream") or "default"
    if release in adapter.known_releases():
        candidates.append((release, stream))
    for suite in ("trixie", "sid", "forky", "experimental"):
        if (suite, "default") not in candidates:
            candidates.append((suite, "default"))
    tried = []
    for rel, st in candidates:
        try:
            pkgs, meta = adapter.load_index(
                data_dir, rel, st, host_arch, refresh=False)
        except (HarnessError, SystemExit) as e:
            tried.append(f"{rel}/{st}: {e}")
            continue
        pkg = pkgs.get("libc6")
        if pkg:
            src = meta.get("source") or {}
            suite = src.get("suite") or (
                rel if st == "default" else f"{rel}-{st}")
            return {
                "name": "libc6",
                "pkg": pkg,
                "repo_base": src.get("repository") or REPOS.get(suite),
                "kind": "deb",
                "distro": "debian",
                "version": pkg.get("Version"),
                "arch": pkg.get("Architecture") or host_arch,
                "source": f"debian {rel}/{st}",
                "auth": None,
            }
    fail("could not find libc6 in Debian indexes for host tool "
         "runtime" + (f" ({'; '.join(tried[-2:])})" if tried else ""))


def _libc_from_ubuntu(km, data_dir, host_arch):
    adapter = get_adapter("ubuntu")
    release = km.get("release")
    stream = km.get("stream") or "ga"
    if not release:
        fail("cannot resolve Ubuntu libc6: kernel manifest has no release")
    series_entry = adapter._resolve_release(
        data_dir, release, refresh=False, strict=True,
        allow_obsolete=True, warn_obsolete=False)
    release = series_entry["version"]
    base = adapter.repo_base(host_arch)
    pockets = dict(UBUNTU_POCKETS)
    best = None
    for label, suffix in UBUNTU_POCKETS:
        try:
            adapter._load_pocket(
                data_dir, release, series_entry, host_arch, label, suffix,
                refresh=False, required=(label == "release"))
        except (HarnessError, SystemExit):
            pass
        pocket_dir = (Path(data_dir) / "cache" / "meta" / "ubuntu" /
                      str(release) / host_arch / label)
        raw_files = []
        if pocket_dir.is_dir():
            for name in ("Packages.xz", "Packages.gz", "Packages.bz2"):
                p = pocket_dir / name
                if p.is_file():
                    raw_files.append(p)
        for raw in raw_files:
            data = raw.read_bytes()
            try:
                if raw.name.endswith(".xz"):
                    text = lzma.decompress(data).decode("utf-8", "replace")
                elif raw.name.endswith(".gz"):
                    text = gzip.decompress(data).decode("utf-8", "replace")
                else:
                    text = bz2.decompress(data).decode("utf-8", "replace")
            except Exception:
                continue
            pkgs = parse_packages_text(text, prefixes=(), extra=("libc6",))
            pkg = pkgs.get("libc6")
            if not pkg:
                continue
            if best is None:
                best = pkg
            else:
                try:
                    if dpkg_version_compare(
                            pkg.get("Version", ""),
                            best.get("Version", "")) > 0:
                        best = pkg
                except ValueError:
                    pass
    if best is None:
        fail(f"could not find libc6 in Ubuntu {release} {stream} "
             f"Packages metadata for host arch {host_arch}")
    return {
        "name": "libc6",
        "pkg": best,
        "repo_base": base,
        "kind": "deb",
        "distro": "ubuntu",
        "version": best.get("Version"),
        "arch": best.get("Architecture") or host_arch,
        "source": f"ubuntu {release}/{stream}",
        "auth": None,
    }


def _libc_from_rpm(km, data_dir, host_arch):
    distro = km.get("distro")
    release = str(km.get("release") or "")
    if not release:
        fail(f"cannot resolve {distro} glibc: kernel manifest has no "
             f"release")
    adapter = get_adapter(distro)
    host_repo_arch = adapter.repo_arch(host_arch)
    auth = None
    if distro == "fedora":
        repos = [
            ("ga", fedora_repo_base(release, "ga", host_repo_arch), True),
            ("updates", fedora_repo_base(release, "updates", host_repo_arch),
             False),
        ]
    else:
        config = adapter._config(require=True)
        auth = config.get("auth")
        repos = adapter._repo_entries(config, release, host_arch)
    best = None
    best_base = None
    errors = []
    for label, base, _required in repos:
        safe = re.sub(r"[^A-Za-z0-9_.+-]+", "_", str(label))
        cache_dir = (Path(data_dir) / "cache" / "meta" / distro /
                     release / host_arch / "tool-libs" / safe)
        try:
            pkgs, _src = load_repomd_repository(
                data_dir, base, cache_dir, host_repo_arch,
                f"tool-libs-{distro}-{release}-{host_arch}-{safe}",
                refresh=False, required=False, name_filter=("glibc",),
                signature_probe=False, auth=auth)
        except (HarnessError, SystemExit) as e:
            errors.append(f"{label}: {e}")
            continue
        pkg = pkgs.get("glibc")
        if not pkg:
            continue
        if best is None:
            best = pkg
            best_base = base
            continue
        try:
            cmp = rpm_evr_compare(_pkg_evr(pkg), _pkg_evr(best))
        except ValueError:
            cmp = 1
        if cmp > 0:
            best = pkg
            best_base = base
    if best is None:
        fail(f"could not find glibc package in {distro} {release} "
             f"repositories for host tool runtime (host arch "
             f"{host_arch})" + (f": {'; '.join(errors)}" if errors else ""))
    return {
        "name": "glibc",
        "pkg": best,
        "repo_base": best_base,
        "kind": "rpm",
        "distro": distro,
        "version": best.get("EVR") or best.get("Version"),
        "arch": best.get("Architecture"),
        "source": f"{distro} {release}",
        "auth": auth,
    }


def find_tool_libc_package(km, data_dir, host_arch):
    distro = km.get("distro") or "debian"
    if distro in ("debian", "custom") or distro not in ADAPTERS:
        return _libc_from_debian(km, data_dir, host_arch)
    if distro == "ubuntu":
        return _libc_from_ubuntu(km, data_dir, host_arch)
    if distro in ("fedora", "almalinux", "rocky", "rhel"):
        return _libc_from_rpm(km, data_dir, host_arch)
    fail(f"unsupported distro '{distro}' for host tool runtime libc")


def _download_tool_libc_pkg(km, data_dir, host_arch, info):
    pkg = info["pkg"]
    distro = info["distro"]
    base = info["repo_base"]
    rel_path = pkg.get("Location") or pkg.get("Filename")
    if not base or not rel_path:
        fail(f"cannot resolve download URL for tool runtime package "
             f"{info['name']} ({info['version']})")
    filename = Path(rel_path).name
    url = join_url(base, rel_path)
    release = str(km.get("release") or "tool-libs")
    cache_dir = (Path(data_dir) / "cache" / "pkgs" / distro /
                 release / host_arch)
    cache_dir.mkdir(parents=True, exist_ok=True)
    local = cache_dir / filename
    ctype, expected = apt_package_checksum(pkg)
    if ctype not in ("sha256", "sha512"):
        fail(f"tool runtime package {info['name']} "
             f"{info['version']} has no SHA256/SHA512 checksum")
    auth = info.get("auth")
    with package_cache_lock(data_dir, local):
        if local.exists():
            try:
                verify_file_checksum(local, pkg, url)
            except HarnessError:
                local.unlink(missing_ok=True)
        if not local.exists():
            print(f"downloading {info['name']} {info['version']} for host "
                  f"tool runtime...", file=sys.stderr)
            download(
                url, local,
                expected_sha=(expected if ctype == "sha256" else None),
                expected_sha512=(expected if ctype == "sha512" else None),
                auth=auth)
        verify_file_checksum(local, pkg, url)
    return local


def _ensure_tool_libc(km, data_dir, host_arch):
    info = find_tool_libc_package(km, data_dir, host_arch)
    local = _download_tool_libc_pkg(km, data_dir, host_arch, info)
    distro = info["distro"]
    safe_ver = re.sub(r"[^A-Za-z0-9_.+~-]+", "_",
                      str(info["version"] or "unknown"))
    lib_root = (Path(data_dir) / "cache" / "tool-libs" /
                f"{distro}-{host_arch}-{info['name']}-{safe_ver}")
    loader_name = HOST_TOOL_LOADERS[host_arch]

    def find_paths(root):
        loaders = sorted(p for p in Path(root).rglob(loader_name)
                         if p.is_file() or p.is_symlink())
        libcs = sorted(p for p in Path(root).rglob("libc.so.6")
                       if p.is_file() or p.is_symlink())
        return loaders, libcs

    loaders, libcs = find_paths(lib_root) if lib_root.is_dir() else ([], [])
    if not loaders or not libcs:
        staging = make_staging_dir(data_dir, "tool-libs-")
        try:
            get_extractor(local).extract(local, staging)
            loaders, libcs = find_paths(staging)
            if not loaders or not libcs:
                fail(f"extracted {distro} {info['name']} "
                     f"{info['version']} package {local.name} has no "
                     f"{loader_name} loader or libc.so.6")
            atomic_install_dir(staging, lib_root, data_dir)
        except BaseException:
            shutil.rmtree(staging, ignore_errors=True)
            raise
        loaders, libcs = find_paths(lib_root)
        if not loaders or not libcs:
            fail(f"installed tool runtime libc "
                 f"{lib_root} is missing {loader_name} or libc.so.6")
    return lib_root, loaders[0], libcs[0], info


def _existing_runtime_wrappers(km):
    found = []
    for root_str, _prefix in _iter_scan_roots(km):
        for dirpath, _dirnames, filenames in os.walk(root_str):
            for filename in filenames:
                p = Path(dirpath) / filename
                try:
                    if p.is_symlink() or not p.is_file():
                        continue
                    if p.stat().st_size > 4096 or not os.access(p, os.X_OK):
                        continue
                    txt = p.read_text(errors="ignore")
                except OSError:
                    continue
                if "kernel-harness host-tool runtime wrapper" in txt:
                    found.append(str(Path(os.path.realpath(p))))
    return sorted(set(found))


def setup_tool_runtime(km, data_dir):
    host_arch = globals()["host_arch"]()
    host_ver = host_glibc_version()
    tools = elfs_needing_newer_glibc(km, host_ver, host_arch=host_arch)
    tools = sorted({t for t in tools
                    if not (t.parent / (t.name + ".orig")).exists()})
    existing = _existing_runtime_wrappers(km)
    meta = {
        "host_arch": host_arch,
        "host_glibc": list(host_ver),
        "wrapped": [],
        "existing_wrapped": existing,
        "libc": None,
    }
    if not tools:
        return meta
    lib_root, loader, libc, info = _ensure_tool_libc(km, data_dir, host_arch)
    triplet = HOST_LIB_TRIPLETS[host_arch]
    libdirs = []
    for p in (str(libc.parent), str(loader.parent)):
        if p not in libdirs:
            libdirs.append(p)
    for rel in (f"usr/lib/{triplet}", f"lib/{triplet}",
                "usr/lib64", "lib64", "usr/lib", "lib"):
        p = lib_root / rel
        if p.is_dir() and str(p) not in libdirs:
            libdirs.append(str(p))
    for p in (Path("/lib") / triplet, Path("/usr/lib") / triplet,
              Path("/lib64"), Path("/usr/lib64")):
        if p.is_dir() and str(p) not in libdirs:
            libdirs.append(str(p))
    libpath = ":".join(libdirs)
    wrapped = []
    for tool in tools:
        orig = tool.parent / (tool.name + ".orig")
        if orig.exists():
            continue
        tool.rename(orig)
        script = (
            "#!/bin/sh\n"
            "# kernel-harness host-tool runtime wrapper\n"
            f"exec {shlex.quote(str(loader))} "
            f"--library-path {shlex.quote(libpath)} "
            f"{shlex.quote(str(orig))} \"$@\"\n"
        )
        tool.write_text(script)
        tool.chmod(0o755)
        wrapped.append({"tool": str(tool), "orig": str(orig)})
    if wrapped:
        print(f"wrapped {len(wrapped)} packaged tool(s) with "
              f"{info['distro']} {info['name']} {info['version']}",
              file=sys.stderr)
    meta["wrapped"] = wrapped
    meta["libc"] = {
        "distro": info["distro"],
        "name": info["name"],
        "version": info["version"],
        "arch": info["arch"],
        "source": info["source"],
        "package": info["pkg"].get("Package") or info["pkg"].get("name"),
        "cache_dir": str(lib_root),
        "loader": str(loader),
        "library_path": libpath,
    }
    return meta


def _parse_make_var(text, name):
    lines = text.splitlines()
    collecting = False
    buf = ""
    for line in lines:
        if not collecting:
            m = re.match(rf"^\s*{re.escape(name)}\s*(?::=|\+=|=)\s*(.*)$",
                         line)
            if not m:
                continue
            buf = m.group(1)
            collecting = True
        else:
            buf += " " + line.strip()
        if buf.rstrip().endswith("\\"):
            buf = buf.rstrip()[:-1]
            continue
        return buf.strip().split()
    return buf.strip().split() if collecting else []


def _expand_make_objs(tokens, variables):
    out = []
    for tok in tokens:
        m = re.match(r"^\$[({]([^)}]+)[)}]$", tok)
        if m and m.group(1) in variables:
            out.extend(_expand_make_objs(variables[m.group(1)], variables))
        else:
            out.append(tok)
    return out


def _kconfig_conf_sources(obj):
    mk = Path(obj) / "scripts/kconfig/Makefile"
    if mk.is_file():
        text = mk.read_text()
        variables = {
            "common-objs": _parse_make_var(text, "common-objs"),
            "conf-objs": _parse_make_var(text, "conf-objs"),
        }
        objs = _expand_make_objs(variables.get("conf-objs") or [], variables)
        srcs = []
        for o in objs:
            if o.endswith(".o"):
                src = Path("scripts/kconfig") / (Path(o).with_suffix(".c"))
                srcs.append(src.as_posix())
        if srcs and all((Path(obj) / s).is_file() for s in srcs):
            return srcs
    fallback = [
        "scripts/kconfig/conf.c", "scripts/kconfig/confdata.c",
        "scripts/kconfig/expr.c", "scripts/kconfig/menu.c",
        "scripts/kconfig/preprocess.c", "scripts/kconfig/symbol.c",
        "scripts/kconfig/util.c", "scripts/kconfig/lexer.lex.c",
        "scripts/kconfig/parser.tab.c",
    ]
    if (Path(obj) / fallback[0]).is_file():
        return [s for s in fallback if (Path(obj) / s).is_file()]
    return None


def _modpost_sources(obj):
    obj = Path(obj)
    mk = obj / "scripts/mod/Makefile"
    objs = []
    if mk.is_file():
        objs = _parse_make_var(mk.read_text(), "modpost-objs")
    if not objs:
        objs = ["modpost.o", "file2alias.o", "sumversion.o",
                "symsearch.o"]
    srcs = []
    for o in objs:
        if o.endswith(".o"):
            srcs.append((Path("scripts/mod") /
                         Path(o).with_suffix(".c")).as_posix())
    missing = [s for s in srcs if not (obj / s).is_file()]
    generated = [g for g in ("scripts/mod/elfconfig.h",
                             "scripts/mod/devicetable-offsets.h")
                 if not (obj / g).is_file()]
    if missing or generated:
        detail = []
        if missing:
            detail.append("missing source " + ", ".join(missing))
        if generated:
            detail.append("missing generated header " +
                          ", ".join(generated))
        return None, "; ".join(detail)
    return srcs, None


def _genksyms_sources(obj):
    obj = Path(obj)
    mk = obj / "scripts/genksyms/Makefile"
    objs = []
    if mk.is_file():
        objs = _parse_make_var(mk.read_text(), "genksyms-objs")
    if not objs:
        objs = ["genksyms.o", "parse.tab.o", "lex.lex.o"]
    srcs = []
    for o in objs:
        if o.endswith(".o"):
            srcs.append((Path("scripts/genksyms") /
                         Path(o).with_suffix(".c")).as_posix())
    missing = [s for s in srcs if not (obj / s).is_file()]
    if missing:
        return None, "missing source " + ", ".join(missing)
    return srcs, None


def _host_tool_include_dirs(obj, *extra):
    dirs = [str(e) for e in extra if e is not None]
    shared = Path(obj) / "scripts/include"
    if shared.is_dir() and str(shared) not in dirs:
        dirs.append(str(shared))
    return dirs


def _gendwarfksyms_sources(obj):
    obj = Path(obj)
    src_dir = obj / "scripts/gendwarfksyms"
    mk = src_dir / "Makefile"
    objs = []
    if mk.is_file():
        for line in mk.read_text().splitlines():
            m = re.match(
                r"^\s*gendwarfksyms-objs\s*(?:\+=|:=|=)\s*(.*)$", line)
            if m:
                objs.extend(m.group(1).split())
    if not objs:
        objs = ["gendwarfksyms.o", "cache.o", "die.o", "dwarf.o",
                "kabi.o", "symbols.o", "types.o"]
    srcs = [(Path("scripts/gendwarfksyms") /
             Path(o).with_suffix(".c")).as_posix()
            for o in objs if o.endswith(".o")]
    missing = [s for s in srcs if not (obj / s).is_file()]
    if missing:
        return None, "missing source " + ", ".join(missing)
    return srcs, None


def _host_tool_source_plan(obj, key):
    obj = Path(obj)
    if key == "scripts/gendwarfksyms/gendwarfksyms":
        srcs, err = _gendwarfksyms_sources(obj)
        if srcs:
            return (srcs,
                    _host_tool_include_dirs(
                        obj, obj / "scripts/gendwarfksyms"), None)
        return None, [], err
    if key == "scripts/mod/modpost":
        srcs, err = _modpost_sources(obj)
        if srcs:
            return srcs, _host_tool_include_dirs(obj, obj / "scripts/mod"), None
        return None, [], err
    if key == "scripts/kconfig/conf":
        srcs = _kconfig_conf_sources(obj)
        if srcs:
            return (srcs, _host_tool_include_dirs(obj, obj / "scripts/kconfig"),
                    None)
        return None, [], "missing scripts/kconfig/conf.c and kconfig sources"
    if key == "scripts/genksyms/genksyms":
        srcs, err = _genksyms_sources(obj)
        if srcs:
            return (srcs,
                    _host_tool_include_dirs(obj, obj / "scripts/genksyms"),
                    None)
        return None, [], err
    if key in HOST_TOOL_CRITICAL_SOURCES:
        srcs = HOST_TOOL_CRITICAL_SOURCES[key]
        if srcs:
            missing = [s for s in srcs if not (obj / s).is_file()]
            if not missing:
                return (srcs,
                        _host_tool_include_dirs(obj, (obj / srcs[0]).parent),
                        None)
            return None, [], "missing source " + ", ".join(missing)
    return None, [], "not a required host tool for external module build"


def _compile_host_tool(obj, sources, include_dirs, output, host_cc, log=None,
                       libs=()):
    output = Path(output)
    output.parent.mkdir(parents=True, exist_ok=True)
    tmp = output.parent / f".{output.name}.harness-tmp-{os.getpid()}"
    cmd = [host_cc, "-O2", "-Wall", "-Wmissing-prototypes",
           "-Wstrict-prototypes", "-fomit-frame-pointer", "-std=gnu11"]
    for inc in include_dirs:
        cmd.extend(["-I", str(inc)])
    cmd.extend(["-o", str(tmp)])
    cmd.extend(str(Path(obj) / s) for s in sources)
    cmd.extend(libs)
    p = subprocess.run(cmd, cwd=str(obj), stdout=subprocess.PIPE,
                       stderr=subprocess.STDOUT, text=True)
    if log is not None:
        with open(log, "ab") as f:
            f.write(b"\n$ " + " ".join(cmd).encode() + b"\n")
            if p.stdout:
                f.write(p.stdout.encode())
    if p.returncode != 0:
        tmp.unlink(missing_ok=True)
        fail(f"failed to rebuild host tool {output} with {host_cc}: "
             f"{' '.join(cmd)}\n{(p.stdout or '').strip()[-2000:]}")
    return tmp


def _elf_class_data_from_ident(ident):
    if len(ident) < 6 or ident[:4] != b"\x7fELF":
        return None
    if ident[4] not in (1, 2) or ident[5] not in (1, 2):
        return None
    return ident[4], ident[5]


def _host_elf_class_data():
    try:
        with open("/proc/self/exe", "rb") as f:
            ident = f.read(6)
        got = _elf_class_data_from_ident(ident)
        if got:
            return got
    except OSError:
        pass
    cls = 2 if struct.calcsize("P") == 8 else 1
    data = 1 if sys.byteorder == "little" else 2
    return cls, data


def refresh_elfconfig_header(obj, kernel_arch, log=None):
    mod_dir = Path(obj) / "scripts/mod"
    header = mod_dir / "elfconfig.h"
    if not mod_dir.is_dir():
        return None
    target = None
    empty = mod_dir / "empty.o"
    if empty.is_file():
        try:
            target = _elf_class_data_from_ident(empty.read_bytes()[:6])
        except OSError:
            target = None
    if target is None:
        cls = 1 if kernel_arch in ("armhf", "i386") else 2
        data = 2 if kernel_arch == "s390x" else 1
        target = (cls, data)
    host_cls, host_data = _host_elf_class_data()
    names_cls = {1: "ELFCLASS32", 2: "ELFCLASS64"}
    names_data = {1: "ELFDATA2LSB", 2: "ELFDATA2MSB"}
    text = (
        f"#define KERNEL_ELFCLASS {names_cls[target[0]]}\n"
        f"#define KERNEL_ELFDATA {names_data[target[1]]}\n"
        f"#define HOST_ELFCLASS {names_cls[host_cls]}\n"
        f"#define HOST_ELFDATA {names_data[host_data]}\n"
    )
    old = header.read_text() if header.is_file() else None
    if old != text:
        header.write_text(text)
        if log is not None:
            with open(log, "ab") as f:
                f.write(b"\n# refreshed scripts/mod/elfconfig.h for "
                        b"host kbuild tool rebuild\n" + text.encode())
        return {"path": str(header), "kernel_class": names_cls[target[0]],
                "kernel_data": names_data[target[1]],
                "host_class": names_cls[host_cls],
                "host_data": names_data[host_data],
                "rewritten": True}
    return {"path": str(header), "kernel_class": names_cls[target[0]],
            "kernel_data": names_data[target[1]],
            "host_class": names_cls[host_cls],
            "host_data": names_data[host_data],
            "rewritten": False}


def prepare_host_tools(km, inputs, toolchain, log=None):
    obj = Path(inputs["linux_obj"])
    host_arch = toolchain["host_arch"]
    kernel_arch = toolchain["kernel_arch"]
    scan_roots = []
    for key in ("linux_obj", "linux_src"):
        base = Path(inputs[key])
        for sub in ("scripts", "tools"):
            if (base / sub).is_dir():
                scan_roots.append(
                    (str(Path(os.path.realpath(base / sub))), sub))
    kb = _manifest_existing_file(km, "kbuild")
    if kb is not None and Path(kb).is_dir():
        scan_roots.append((str(Path(os.path.realpath(kb))), ""))
    dedup = []
    for item in scan_roots:
        if item not in dedup:
            dedup.append(item)
    wrong = []
    for key, real, machine, arch in _iter_elf_executables(dedup,
                                                           host_arch):
        if arch == host_arch:
            continue
        wrong.append({
            "key": key,
            "path": str(real),
            "machine": machine,
            "arch": arch,
        })
    meta = {
        "host_arch": host_arch,
        "kernel_arch": kernel_arch,
        "host_cc": toolchain.get("host_cc"),
        "wrong_arch": [],
        "rebuilt": [],
        "ignored": [],
        "missing_sources": [],
    }
    if not wrong:
        return meta
    meta["elfconfig"] = refresh_elfconfig_header(
        obj, kernel_arch, log=log)
    plans = []
    missing_critical = []
    for item in wrong:
        key = item["key"]
        entry = {
            "tool": key,
            "path": item["path"],
            "machine": item["machine"],
            "arch": item["arch"],
        }
        if key in HOST_TOOL_IGNORED_REL:
            entry["action"] = "ignored (not required for external module build)"
            meta["wrong_arch"].append(entry)
            meta["ignored"].append(entry)
            continue
        sources, incs, err = _host_tool_source_plan(obj, key)
        if sources:
            entry["action"] = "rebuild with host compiler"
            entry["sources"] = sources
            libs = list(HOST_TOOL_EXTRA_LIBS.get(key) or ())
            if libs:
                entry["libs"] = libs
            meta["wrong_arch"].append(entry)
            plans.append((Path(item["path"]), sources, incs, libs, key))
            continue
        config_required = False
        cfg_symbol = HOST_TOOL_CONFIG_REQUIRED.get(key)
        if cfg_symbol:
            cfg = Path(inputs["linux_obj"]) / ".config"
            cfg_text = cfg.read_text() if cfg.is_file() else ""
            config_required = bool(re.search(
                rf"^{re.escape(cfg_symbol)}=y$", cfg_text, re.M))
        if key in HOST_TOOL_CRITICAL_SOURCES or config_required:
            entry["action"] = "cannot rebuild"
            entry["reason"] = err
            meta["wrong_arch"].append(entry)
            meta["missing_sources"].append(entry)
            missing_critical.append((item, err))
        else:
            entry["action"] = "ignored (not required for external module build)"
            entry["reason"] = err
            meta["wrong_arch"].append(entry)
            meta["ignored"].append(entry)
    if missing_critical:
        distro = km.get("distro") or "unknown"
        release = km.get("release") or km.get("kernel_release") or "unknown"
        detail = "; ".join(
            f"{item['path']} ({item['key']}: {err})"
            for item, err in missing_critical)
        fail(f"cannot build {kernel_arch} kernel modules on {host_arch} "
             f"host: extracted kbuild tree for {distro} {release} contains "
             f"target-arch ({missing_critical[0][0]['arch']}) host tools "
             f"that cannot run on this host and cannot be rebuilt: "
             f"{detail}. Package gap: the {distro} headers/kbuild package "
             f"does not ship the kbuild tool sources needed to build host "
             f"tools; install a matching full kernel source (for example "
             f"linux-source-<version>) or same-version host-arch kbuild "
             f"tools, or build on an {kernel_arch} host")
    compiled = []
    try:
        for real, sources, incs, libs, key in plans:
            try:
                tmp = _compile_host_tool(
                    obj, sources, incs, real,
                    toolchain.get("host_cc") or "gcc", log=log, libs=libs)
            except HarnessError as e:
                hint = HOST_TOOL_PACKAGE_HINTS.get(key)
                if hint:
                    fail(f"{e}\ninstall host development packages for "
                         f"{real.name}: {hint}")
                raise
            compiled.append((tmp, real, sources))
    except BaseException:
        for tmp, _real, _srcs in compiled:
            Path(tmp).unlink(missing_ok=True)
        raise
    for tmp, real, sources in compiled:
        out_arch = elf_arch_of(tmp)
        if out_arch != host_arch:
            Path(tmp).unlink(missing_ok=True)
            fail(f"rebuilt host tool {real} has unexpected ELF "
                 f"architecture {out_arch or 'unknown'} (expected "
                 f"{host_arch})")
        os.replace(str(tmp), str(real))
        real.chmod(0o755)
        meta["rebuilt"].append({
            "tool": real.name,
            "path": str(real),
            "sources": sources,
        })
    if meta["rebuilt"]:
        print(f"rebuilt {len(meta['rebuilt'])} target-arch kbuild "
              f"host tool(s) for {host_arch} host", file=sys.stderr)
    return meta


def disable_module_btf_generation(km):
    obj = Path(km["linux_obj"])
    cfg_text = (obj / ".config").read_text()
    meta = {
        "enabled": bool(re.search(
            r"^CONFIG_DEBUG_INFO_BTF_MODULES=y$", cfg_text, re.M)),
        "hidden": [],
        "vmlinux_h_present": False,
        "host_pahole": _host_pahole_version(),
        "config_pahole": None,
    }
    m = re.search(r"^CONFIG_PAHOLE_VERSION=(\d+)$", cfg_text, re.M)
    if m:
        meta["config_pahole"] = int(m.group(1))
    if not meta["enabled"]:
        return meta
    bases = [obj]
    src = _manifest_existing_file(km, "linux_src")
    if src is not None and Path(src) != obj:
        bases.append(Path(src))
    seen = set()
    for base in bases:
        if (base / "vmlinux.h").exists():
            meta["vmlinux_h_present"] = True
        vmlinux = base / "vmlinux"
        if vmlinux.exists() or vmlinux.is_symlink():
            real_base = Path(os.path.realpath(base))
            if real_base in seen:
                continue
            seen.add(real_base)
            hidden = base / "vmlinux.no-btf"
            if hidden.exists() or hidden.is_symlink():
                hidden.unlink()
            vmlinux.rename(hidden)
            meta["hidden"].append({
                "from": str(vmlinux), "to": str(hidden)})
    if meta["hidden"]:
        print("hiding packaged vmlinux to skip module BTF generation "
              "with host pahole", file=sys.stderr)
    else:
        meta["note"] = ("no packaged vmlinux; kbuild skips module BTF "
                        "generation")
    return meta


def disable_unrunnable_objtool(km, toolchain=None):
    obj = Path(km["linux_obj"])
    host = toolchain["host_arch"] if toolchain else globals()["host_arch"]()
    kernel_arch = toolchain["kernel_arch"] if toolchain else _kernel_arch(km)
    srcarch = KBUILD_SRCARCH.get(kernel_arch, kernel_arch)
    cfg = obj / ".config"
    cfg_text = cfg.read_text() if cfg.is_file() else ""
    candidates = []
    bases = [obj]
    src = _manifest_existing_file(km, "linux_src")
    if src is not None and Path(src) != obj:
        bases.append(Path(src))
    kb = _manifest_existing_file(km, "kbuild")
    if kb is not None:
        bases.append(Path(kb))
    for base in bases:
        tool = base / "tools/objtool/objtool"
        if tool.exists() or tool.is_symlink():
            real = Path(os.path.realpath(tool))
            if real not in candidates:
                candidates.append(real)
    meta = {"checked": [], "disabled": None, "skipped": []}
    for tool in candidates:
        machine = _elf_machine(tool)
        arch = ELF_ARCH_BY_MACHINE.get(machine)
        reason = None
        if arch is not None and arch != host:
            reason = f"wrong-arch ELF ({machine}) for {host} host"
        else:
            env = os.environ.copy()
            env["SRCARCH"] = srcarch
            try:
                p = subprocess.run([str(tool), "--version"], env=env,
                                   capture_output=True, text=True,
                                   timeout=30)
            except (OSError, subprocess.SubprocessError) as e:
                reason = f"exec failed: {e}"
            else:
                if p.returncode != 0:
                    out = (p.stdout + p.stderr).strip()
                    first = out.splitlines()[0] if out else (
                        f"exit {p.returncode}")
                    bad_tokens = (
                        "GLIBC_", "error while loading shared libraries",
                        "cannot execute", "Exec format error",
                        "No such file or directory", "not found",
                        "Permission denied", "error while loading")
                    if (p.returncode in (126, 127) or
                            any(tok in out for tok in bad_tokens)):
                        reason = f"cannot execute: {first}"
                    else:
                        meta["checked"].append({
                            "tool": str(tool),
                            "status": "executed",
                            "version_probe_returncode": p.returncode,
                            "version_probe_output": first,
                        })
                        continue
        if reason is None:
            meta["checked"].append({"tool": str(tool),
                                    "status": "ok"})
            continue
        has_objtool = bool(re.search(r"^CONFIG_OBJTOOL=y$", cfg_text, re.M))
        has_stack = bool(re.search(
            r"^CONFIG_STACK_VALIDATION=y$", cfg_text, re.M))
        updates = []
        if has_objtool:
            updates.append(("CONFIG_OBJTOOL", "bool", False))
        if has_stack:
            updates.append(("CONFIG_STACK_VALIDATION", "bool", False))
        if not updates:
            meta["skipped"].append({
                "tool": str(tool), "reason": reason,
                "note": "CONFIG_OBJTOOL not enabled"})
            continue
        apply_config_changes(km, updates)
        cleared = [u[0] for u in updates]
        meta["disabled"] = {
            "tool": str(tool), "reason": reason, "cleared": cleared}
        print(f"packaged objtool is not runnable on this host "
              f"({reason}); disabled {', '.join(cleared)}",
              file=sys.stderr)
        return meta
    return meta


def run_logged(cmd, cwd, log, env=None):
    with open(log, "ab") as f:
        f.write(b"\n$ " + " ".join(cmd).encode() + b"\n")
        f.flush()
        p = subprocess.run(cmd, cwd=cwd, stdout=f, stderr=subprocess.STDOUT,
                           env=env)
    return p.returncode


def tail(path, n=50):
    try:
        lines = path.read_text(errors="replace").splitlines()
    except OSError:
        return ""
    return "\n".join(lines[-n:])


def _sha256_of(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(1 << 20)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _build_artifact_hash(path, extra=None):
    if not path or not Path(path).is_file():
        return {"path": str(path) if path else None, "present": False,
                **(extra or {})}
    out = {
        "path": str(path),
        "present": True,
        "size": Path(path).stat().st_size,
        "sha256": _sha256_of(path),
    }
    out.update(extra or {})
    return out


def cmd_build(args):
    data_dir = args.data_dir
    recipe = select_recipe(args)
    kref = resolve_kernel(data_dir, args.kernel)
    km = kref.manifest
    out_dir = resolve_build_dir(data_dir, kref, args.label, recipe=recipe)
    modules_dir = out_dir / "modules"
    if not args.force and build_cache_valid(out_dir, recipe):
        print(f"cached build: {modules_dir}")
        return

    source = recipe_source(recipe)
    if source["kind"] == "local":
        if getattr(args, "src", None) or getattr(args, "worktree_diff",
                                                 False):
            fail(f"recipe '{recipe['name']}' uses a local source tree; "
                 f"--src and --worktree-diff are not applicable")
        repo = Path(recipe["_dir"]) / source["dir"]
    else:
        repo = find_repo(args, recipe)
    validate_source_tree(repo, recipe)

    started = int(time.time())
    toolchain = resolve_toolchain(km)
    preflight_toolchain(toolchain)
    preflight_recipe_requires(recipe, include_userland=False)
    inputs = resolve_build_inputs(km)

    src_dir = out_dir / "src"
    if src_dir.exists():
        shutil.rmtree(src_dir)
    src_dir.mkdir(parents=True)
    log = out_dir / "build.log"
    log.write_bytes(b"")
    export_source_tree(repo, args.ref, src_dir, args.worktree_diff,
                       recipe)

    host_tools_meta = prepare_host_tools(
        km, inputs, toolchain, log=log)
    runtime_meta = setup_tool_runtime(km, data_dir)
    sanitize_meta = sanitize_cc_flags(
        km, toolchain["cc"], toolchain=toolchain)
    btf_meta = disable_module_btf_generation(km)
    objtool_meta = disable_unrunnable_objtool(km, toolchain=toolchain)

    configure_env, configure_env_meta = build_env(
        toolchain, stage="configure")
    make_env, make_env_meta = build_env(toolchain, stage="make")
    jobs = args.jobs or max(1, os.cpu_count() or 1)
    linux_src = inputs["linux_src"]
    linux_obj = inputs["linux_obj"]
    kernel_arch = toolchain["kernel_arch"]
    expected_release = kernel_release_for_km(km)
    build_section = recipe["build"]
    build_kind = build_section["kind"]
    source_kind = source["kind"]
    context = {
        "linux_src": str(linux_src),
        "linux_obj": str(linux_obj),
        "src": str(src_dir),
        "build_dir": str(out_dir),
        "jobs": str(jobs),
        "arch": kernel_arch,
        "cross_compile": toolchain.get("cross_compile") or "",
        "kernel_cc": toolchain["cc"],
        "kernel_ld": toolchain["ld"],
        "kernel_release": expected_release or "",
        "debug_args": [] if args.no_debug else list(
            build_section.get("debug_args") or []),
        "debug": not args.no_debug,
    }

    if build_kind == "commands":
        for step in recipe_steps(build_section):
            base = (configure_env if step["stage"] == "configure"
                    else make_env)
            argv, step_env, cwd = prepare_recipe_command(
                recipe, build_section, step, context, base, src_dir)
            print(f"  {' '.join(argv)}", file=sys.stderr)
            if run_logged(argv, cwd, log, env=step_env) != 0:
                print(f"build failed; last log lines:\n{tail(log, 80)}",
                      file=sys.stderr)
                die(f"build failed for {args.kernel}/{args.label} "
                    f"(see {log})")
    elif build_kind == "kbuild":
        argv, step_env, cwd = recipe_kbuild_command(
            recipe, context, src_dir, out_dir, make_env)
        print(f"  {' '.join(argv)}", file=sys.stderr)
        if run_logged(argv, cwd, log, env=step_env) != 0:
            print(f"build failed; last log lines:\n{tail(log, 80)}",
                  file=sys.stderr)
            die(f"build failed for {args.kernel}/{args.label} "
                f"(see {log})")
    else:
        script = recipe_hook_script(recipe, build_section)
        hook_env = recipe_hook_env(recipe, context, make_env, "build", log)
        hook_env.update(expand_recipe_env(build_section.get("env"),
                                          context))
        print(f"  {script}", file=sys.stderr)
        if run_logged([str(script)], src_dir, log, env=hook_env) != 0:
            print(f"build failed; last log lines:\n{tail(log, 80)}",
                  file=sys.stderr)
            die(f"build hook failed for {args.kernel}/{args.label} "
                f"(see {log})")

    module_entries = resolve_recipe_module_outputs(
        recipe, src_dir, out_dir, kernel_arch, expected_release)

    staging = None
    manifest_tmp = out_dir / f".manifest.json.tmp-{os.getpid()}"
    installed = False
    try:
        staging, module_manifest = stage_recipe_modules(
            out_dir, module_entries)
        built = int(time.time())
        tool_info = _tool_version_info(toolchain)
        cc_path = shutil.which(toolchain["cc"]) or toolchain["cc"]
        manifest = {
            "kernel": args.kernel,
            "label": args.label,
            "repo": str(repo),
            "ref": None if source_kind == "local" else args.ref,
            "worktree_diff": (False if source_kind == "local"
                              else bool(args.worktree_diff)),
            "source_kind": source_kind,
            "debug": not args.no_debug,
            "built": built,
            "modules": module_manifest,
            "recipe": {
                "name": recipe["name"],
                "hash": recipe["_hash"],
                "kind": build_kind,
                "schema": RECIPE_SCHEMA,
            },
            "kernel_id": kref.id,
            "canonical_id": kref.canonical_id,
            "identity": list(kref.identity),
            "distro": km.get("distro"),
            "release": km.get("release"),
            "stream": km.get("stream"),
            "flavor": normalize_identity(kref.identity).flavor
            if kref.identity else km.get("flavor") or DEFAULT_FLAVOR,
            "arch": kernel_arch,
            "kernel_release": km.get("kernel_release"),
            "linux_src": linux_src,
            "linux_obj": linux_obj,
            "compiler": {
                "mode": toolchain["mode"],
                "cc": toolchain["cc"],
                "cc_path": cc_path,
                "cc_version_text": tool_info["cc_version_text"],
                "gcc_version": tool_info["gcc_version"],
                "as": toolchain["as"],
                "as_version": tool_info["as_version"],
                "ld": toolchain["ld"],
                "ld_version": tool_info["ld_version"],
                "ar": toolchain["ar"],
                "objcopy": toolchain["objcopy"],
                "objdump": toolchain["objdump"],
                "nm": toolchain["nm"],
                "strip": toolchain["strip"],
                "readelf": toolchain["readelf"],
                "host_cc": toolchain.get("host_cc"),
                "host_arch": toolchain["host_arch"],
                "kernel_arch": kernel_arch,
                "cross_compile": toolchain.get("cross_compile"),
                "kbuild_arch": toolchain.get("kbuild_arch"),
            },
            "toolchain_env": make_env_meta.get("toolchain_env")
            or configure_env_meta.get("toolchain_env"),
            "kbuild_env": make_env_meta.get("kbuild_env"),
            "kbuild_defaults_applied":
                make_env_meta.get("defaults_applied"),
            "sanitized_config": sanitize_meta,
            "tool_runtime": runtime_meta,
            "host_tools": host_tools_meta,
            "btf": btf_meta,
            "objtool": objtool_meta,
            "build_inputs": {
                "actions": inputs["actions"],
                "config_source": inputs["config_source"],
                "symvers_source": inputs["symvers_source"],
                "system_map": inputs["system_map"],
                "system_map_placeholder":
                    inputs["system_map_placeholder"],
                "module_links_created": inputs["module_links_created"],
                "notes": inputs["notes"],
            },
            "artifact_hashes": {
                "config": _build_artifact_hash(inputs["config"]),
                "module_symvers": _build_artifact_hash(
                    inputs["module_symvers"]),
                "system_map": _build_artifact_hash(
                    inputs["system_map"], {
                        "placeholder": inputs["system_map_placeholder"]}),
            },
            "timestamps": {
                "started": started,
                "finished": built,
                "built_at": built,
            },
        }
        manifest_tmp.write_text(json.dumps(manifest, indent=2))
        atomic_install_dir(staging, modules_dir, data_dir)
        installed = True
        os.replace(str(manifest_tmp), str(out_dir / "manifest.json"))
    finally:
        if not installed and staging is not None:
            shutil.rmtree(staging, ignore_errors=True)
        manifest_tmp.unlink(missing_ok=True)

    if not args.keep_build:
        shutil.rmtree(src_dir, ignore_errors=True)
        (out_dir / "working.patch").unlink(missing_ok=True)
    print(f"built {args.kernel}/{args.label} -> {modules_dir}")


ARM64_IMAGE_MAGIC_OFFSET = 0x38
ARM64_IMAGE_MAGIC = b"ARM\x64"

ARCH_ROOTFS_PROFILES = {
    "amd64": {
        "triplet": "x86_64-linux-gnu",
        "lib_dirs": ("lib/x86_64-linux-gnu",
                     "usr/lib/x86_64-linux-gnu"),
        "loader_name": "ld-linux-x86-64.so.2",
        "loader_dir": "lib64",
        "cache_subdir": None,
        "console": "ttyS0",
        "tty_device": ("dev/ttyS0", stat.S_IFCHR | 0o600, 4, 64),
    },
    "arm64": {
        "triplet": "aarch64-linux-gnu",
        "lib_dirs": ("lib/aarch64-linux-gnu",
                     "usr/lib/aarch64-linux-gnu"),
        "loader_name": "ld-linux-aarch64.so.1",
        "loader_dir": "lib",
        "cache_subdir": "arm64",
        "console": "ttyAMA0",
        "tty_device": ("dev/ttyAMA0", stat.S_IFCHR | 0o600, 204, 64),
    },
    "riscv64": {
        "triplet": "riscv64-linux-gnu",
        "lib_dirs": ("lib/riscv64-linux-gnu",
                     "usr/lib/riscv64-linux-gnu"),
        "loader_name": "ld-linux-riscv64-lp64d.so.1",
        "loader_dir": "lib",
        "cache_subdir": "riscv64",
        "console": "ttyS0",
        "tty_device": ("dev/ttyS0", stat.S_IFCHR | 0o600, 4, 64),
    },
    "ppc64le": {
        "triplet": "powerpc64le-linux-gnu",
        "lib_dirs": ("lib/powerpc64le-linux-gnu",
                     "usr/lib/powerpc64le-linux-gnu"),
        "loader_name": "ld64.so.2",
        "loader_dir": "lib64",
        "cache_subdir": "ppc64le",
        "console": "hvc0",
        "tty_device": ("dev/hvc0", stat.S_IFCHR | 0o600, 229, 0),
    },
    "s390x": {
        "triplet": "s390x-linux-gnu",
        "lib_dirs": ("lib/s390x-linux-gnu",
                     "usr/lib/s390x-linux-gnu"),
        "loader_name": "ld64.so.1",
        "loader_dir": "lib",
        "cache_subdir": "s390x",
        "console": "ttyS0",
        "tty_device": ("dev/ttyS0", stat.S_IFCHR | 0o600, 4, 64),
    },
    "armhf": {
        "triplet": "arm-linux-gnueabihf",
        "lib_dirs": ("lib/arm-linux-gnueabihf",
                     "usr/lib/arm-linux-gnueabihf"),
        "loader_name": "ld-linux-armhf.so.3",
        "loader_dir": "lib",
        "cache_subdir": "armhf",
        "console": "ttyAMA0",
        "tty_device": ("dev/ttyAMA0", stat.S_IFCHR | 0o600, 204, 64),
    },
    "i386": {
        "triplet": "i686-linux-gnu",
        "lib_dirs": ("lib/i386-linux-gnu",
                     "usr/lib/i386-linux-gnu"),
        "loader_name": "ld-linux.so.2",
        "loader_dir": "lib",
        "cache_subdir": "i386",
        "console": "ttyS0",
        "tty_device": ("dev/ttyS0", stat.S_IFCHR | 0o600, 4, 64),
    },
}

QEMU_ARCH_PROFILES = {
    "amd64": {
        "binary": "qemu-system-x86_64",
        "package_hint": "qemu-system-x86",
        "console": "ttyS0",
        "console_arg": "ttyS0,115200",
        "default_test_timeout": 60,
        "default_run_timeout": 120,
        "default_shell_timeout": 60,
    },
    "arm64": {
        "binary": "qemu-system-aarch64",
        "package_hint": "qemu-system-arm (provides qemu-system-aarch64)",
        "console": "ttyAMA0",
        "console_arg": "ttyAMA0,115200",
        "default_test_timeout": 300,
        "default_run_timeout": 480,
        "default_shell_timeout": 300,
    },
    "riscv64": {
        "binary": "qemu-system-riscv64",
        "package_hint": "qemu-system-misc (provides qemu-system-riscv64)",
        "machine": "virt",
        "accel": "tcg",
        "cpu": "rv64",
        "console": "ttyS0",
        "console_arg": "ttyS0,115200",
        "net_device": "virtio-net-pci",
        "firmware_package_hint": "opensbi",
        "firmware_paths": (
            "/usr/share/qemu/opensbi-riscv64-generic-fw_dynamic.bin",
            "/usr/lib/riscv64-linux-gnu/opensbi/generic/fw_dynamic.bin",
            "/usr/lib/qemu/opensbi-riscv64-generic-fw_dynamic.bin",
        ),
        "default_test_timeout": 300,
        "default_run_timeout": 480,
        "default_shell_timeout": 300,
    },
    "ppc64le": {
        "binary": "qemu-system-ppc64",
        "package_hint": "qemu-system-ppc (provides qemu-system-ppc64)",
        "machine": "pseries",
        "accel": "tcg",
        "cpu": "power9",
        "console": "hvc0",
        "console_arg": "hvc0",
        "net_device": "virtio-net-pci",
        "default_test_timeout": 300,
        "default_run_timeout": 480,
        "default_shell_timeout": 300,
    },
    "s390x": {
        "binary": "qemu-system-s390x",
        "package_hint": "qemu-system-misc (provides qemu-system-s390x)",
        "machine": "s390-ccw-virtio",
        "accel": "tcg",
        "cpu": "qemu",
        "console": "ttyS0",
        "console_arg": "ttyS0,115200",
        "net_device": "virtio-net-ccw",
        "share_style": "ccw",
        "default_test_timeout": 300,
        "default_run_timeout": 480,
        "default_shell_timeout": 300,
    },
    "armhf": {
        "binary": "qemu-system-arm",
        "package_hint": "qemu-system-arm (provides qemu-system-arm)",
        "machine": "virt",
        "accel": "tcg",
        "cpu": "cortex-a15",
        "console": "ttyAMA0",
        "console_arg": "ttyAMA0,115200",
        "net_device": "virtio-net-pci",
        "default_test_timeout": 300,
        "default_run_timeout": 480,
        "default_shell_timeout": 300,
    },
    "i386": {
        "binary": "qemu-system-i386",
        "package_hint": "qemu-system-x86 (provides qemu-system-i386)",
        "accel": "tcg",
        "cpu": "qemu32",
        "console": "ttyS0",
        "console_arg": "ttyS0,115200",
        "net_device": "virtio-net-pci",
        "default_test_timeout": 180,
        "default_run_timeout": 300,
        "default_shell_timeout": 180,
    },
}

BUSYBOX_FALLBACK_APPLETS = (
    "[", "[[", "acpid", "adjtimex", "arch", "arp", "arping", "ash",
    "awk", "base64", "basename", "bbconfig", "bc", "beep", "blkdiscard",
    "blkid", "blockdev", "brctl", "bunzip2", "bzcat", "bzip2", "cal",
    "cat", "chattr", "chgrp", "chmod", "chown", "chpasswd", "chpst",
    "chroot", "chrt", "chvt", "cksum", "clear", "cmp", "comm", "cp",
    "cpio", "crond", "crontab", "cut", "date", "dc", "dd", "deallocvt",
    "delgroup", "deluser", "depmod", "df", "diff", "dirname", "dmesg",
    "dnsdomainname", "dos2unix", "du", "dumpkmap", "dumpleases", "echo",
    "ed", "egrep", "eject", "env", "ether-wake", "expand", "expr",
    "factor", "fallocate", "false", "fatattr", "fbset", "fbsplash",
    "fdflush", "fgrep", "find", "findfs", "flock", "fold", "free",
    "fsck", "fsck.minix", "fstrim", "fsync", "ftpd", "ftpget", "ftpput",
    "fuser", "getopt", "getty", "grep", "groups", "gunzip", "gzip",
    "halt", "hd", "head", "hexdump", "hexedit", "hostid", "hostname",
    "httpd", "hush", "hwclock", "i2cdetect", "i2cdump", "i2cget",
    "i2cset", "i2ctransfer", "id", "ifconfig", "ifdown", "ifenslave",
    "ifplugd", "ifup", "inetd", "init", "inotifyd", "insmod", "install",
    "ionice", "iostat", "ip", "ipaddr", "ipcalc", "ipcrm", "ipcs",
    "iplink", "ipneigh", "iproute", "iprule", "iptunnel", "kbd_mode",
    "kill", "killall", "killall5", "klogd", "last", "less", "link",
    "linux32", "linux64", "ln", "loadfont", "loadkmap", "logger",
    "login", "logname", "losetup", "lpd", "lpq", "lpr", "ls", "lsattr",
    "lsmod", "lsof", "lspci", "lsscsi", "lsusb", "lzcat", "lzma",
    "lzop", "md5sum", "mdev", "mesg", "microcom", "mkdir", "mkdosfs",
    "mke2fs", "mkfifo", "mkfs.ext2", "mkfs.minix", "mkfs.vfat", "mknod",
    "mkpasswd", "mkswap", "mktemp", "modinfo", "modprobe", "more",
    "mount", "mountpoint", "mpstat", "mv", "nameif", "nc", "netstat",
    "nice", "nl", "nmeter", "nohup", "nologin", "nproc", "nsenter",
    "nslookup", "ntpd", "od", "openvt", "partprobe", "passwd", "paste",
    "patch", "pgrep", "pidof", "ping", "ping6", "pipe_progress", "pivot_root",
    "pkill", "pmap", "poweroff", "powertop", "printenv", "printf", "ps",
    "pstree", "pwd", "pwdx", "raidautorun", "rdate", "rdev", "readlink",
    "realpath", "reboot", "reformime", "renice", "reset", "resize", "rev",
    "rfkill", "rm", "rmdir", "rmmod", "route", "run-parts", "runlevel",
    "rx", "script", "scriptreplay", "sed", "sendmail", "seq", "setconsole",
    "setfattr", "setfont", "setkeycodes", "setlogcons", "setpriv",
    "setserial", "setsid", "setuidgid", "sh", "sha1sum", "sha256sum",
    "sha3sum", "sha512sum", "showkey", "shred", "shuf", "slattach", "sleep",
    "softlimit", "sort", "split", "ssl_client", "start-stop-daemon", "stat",
    "strings", "stty", "su", "sulogin", "sum", "sv", "svc", "svlogd",
    "swapoff", "swapon", "switch_root", "sync", "sysctl", "syslogd", "tac",
    "tail", "tar", "taskset", "tc", "tcpsvd", "tee", "telnet", "telnetd",
    "test", "tftp", "tftpd", "time", "timeout", "top", "touch", "tr",
    "traceroute", "traceroute6", "tree", "true", "truncate", "ts", "tty",
    "ttysize", "tunctl", "ubiattach", "ubidetach", "ubimkvol", "ubirename",
    "ubirmvol", "ubirsvol", "ubiupdatevol", "udhcpc", "udhcpd", "udpsvd",
    "uevent", "umount", "uname", "uncompress", "unexpand", "uniq", "unix2dos",
    "unlink", "unlzma", "unshare", "unxz", "unzip", "uptime", "usleep",
    "uudecode", "uuencode", "vconfig", "vi", "vlock", "volname", "watch",
    "watchdog", "wc", "wget", "which", "who", "whoami", "whois", "xargs",
    "xxd", "xz", "xzcat", "yes", "zcat", "zcip",
)


def arch_cache_root(data_dir, arch="amd64"):
    arch = canonical_arch(arch)
    cache = Path(data_dir) / "cache"
    subdir = ARCH_ROOTFS_PROFILES[arch]["cache_subdir"]
    return cache if subdir is None else cache / subdir


def rootfs_profile(arch):
    return ARCH_ROOTFS_PROFILES[canonical_arch(arch)]


def rootfs_dirs_for_arch(arch):
    arch = canonical_arch(arch)
    dirs = [
        "bin", "sbin", "usr/bin", "usr/sbin", "etc/init.d",
        "etc/dropbear", "root/.ssh", "proc", "sys", "dev",
        "dev/pts", "tmp", "run", "var/run", "var/log",
        "mnt/host", "test", "lib/modules", "lib64",
    ]
    prof = rootfs_profile(arch)
    dirs.extend(prof["lib_dirs"])
    if arch != "amd64" and prof["loader_dir"] not in dirs:
        dirs.append(prof["loader_dir"])
    return dirs


def guest_devices_for_arch(arch):
    arch = canonical_arch(arch)
    if arch == "amd64":
        return GUEST_DEVICES
    tty = rootfs_profile(arch)["tty_device"]
    return (
        ("dev/console", stat.S_IFCHR | 0o600, 5, 1),
        ("dev/null", stat.S_IFCHR | 0o666, 1, 3),
        ("dev/ptmx", stat.S_IFCHR | 0o666, 5, 2),
        tty,
    )


def inittab_shell_for_arch(arch):
    arch = canonical_arch(arch)
    if arch == "amd64":
        return INITTAB_SHELL
    console = rootfs_profile(arch)["console"]
    return (
        "::sysinit:/etc/init.d/rcS\n"
        f"{console}::respawn:/bin/sh -l\n"
    )


def rc_s_for_arch(arch):
    arch = canonical_arch(arch)
    if arch == "amd64":
        return RC_S
    triplet = rootfs_profile(arch)["triplet"]
    rc = RC_S.replace("x86_64-linux-gnu", triplet)
    # Static non-amd64 dropbear may be built key-only (no crypt() in a
    # cross sysroot); dropbear then rejects the password-only -s/-g options.
    rc = rc.replace("/usr/sbin/dropbear -R -s -g -p 22",
                    "/usr/sbin/dropbear -R -p 22")
    return rc


def arch_toolchain_commands(arch):
    arch = canonical_arch(arch)
    names = ("gcc", "as", "ld", "ar", "objcopy", "objdump", "nm",
             "strip", "readelf")
    if arch == host_arch():
        return {name: name for name in names}
    spec = CROSS_TOOLCHAINS.get(arch)
    if spec is None:
        fail(f"no cross-toolchain profile for architecture '{arch}'; "
             f"supported cross targets: "
             f"{', '.join(sorted(CROSS_TOOLCHAINS))}")
    prefix = spec["prefix"]
    return {name: prefix + name for name in names}


def preflight_arch_cc(arch, purpose="static guest helper"):
    arch = canonical_arch(arch)
    tools = arch_toolchain_commands(arch)
    if arch == host_arch():
        if shutil.which(tools["gcc"]) is None:
            fail(f"missing host C compiler '{tools['gcc']}' for {purpose}; "
                 f"install gcc (the harness does not install packages "
                 f"automatically)")
        return tools
    missing = [tools[name] for name in
               ("gcc", "as", "ld", "ar") if shutil.which(tools[name]) is None]
    if missing:
        spec = CROSS_TOOLCHAINS.get(arch) or {}
        gcc_major = _host_gcc_major()
        pkgs = list(spec.get("packages") or [])
        if gcc_major:
            versioned = [p.format(gcc_major=gcc_major)
                         for p in spec.get("versioned_packages") or []]
            pkgs[1:1] = versioned
        fail(f"missing {arch} cross-toolchain prerequisite(s) on "
             f"{host_arch()} host for {purpose}: {', '.join(missing)}; "
             f"install Debian/Ubuntu packages: {' '.join(pkgs)} (the "
             f"harness does not install packages automatically)")
    return tools


def verify_elf_arch(path, arch, label):
    arch = canonical_arch(arch)
    machine = _elf_machine(path)
    got = ELF_ARCH_BY_MACHINE.get(machine)
    if got != arch:
        fail(f"{label} {path} has ELF architecture "
             f"{machine or 'unknown'} (expected {arch})")


def _run_busybox_list(binary):
    try:
        out = subprocess.check_output([str(binary), "--list"],
                                      text=True, stderr=subprocess.DEVNULL)
    except (OSError, subprocess.CalledProcessError):
        return None
    applets = [line.strip() for line in out.splitlines() if line.strip()]
    return applets or None


def busybox_applets(busybox_bin, arch, host_busybox=None):
    arch = canonical_arch(arch)
    if host_arch() == arch:
        applets = _run_busybox_list(busybox_bin)
        if applets:
            return applets
    if host_busybox is None:
        host_busybox = shutil.which("busybox")
    if host_busybox:
        applets = _run_busybox_list(host_busybox)
        if applets:
            return applets
    return list(BUSYBOX_FALLBACK_APPLETS)


def _local_config():
    if not LOCAL_CONFIG_PATH.is_file():
        return {}
    try:
        data = json.loads(LOCAL_CONFIG_PATH.read_text())
    except (OSError, ValueError) as e:
        fail(f"cannot read {LOCAL_CONFIG_PATH}: {e}")
    if not isinstance(data, dict):
        fail(f"{LOCAL_CONFIG_PATH} must contain a JSON object")
    return data


def resolve_test_payload(explicit=None, required=True):
    if explicit:
        path = Path(explicit).expanduser()
    elif os.environ.get("KERNEL_HARNESS_TEST_PAYLOAD"):
        path = Path(os.environ["KERNEL_HARNESS_TEST_PAYLOAD"]).expanduser()
    else:
        value = _local_config().get("test_payload")
        if not value:
            if not required:
                return None
            fail("no external test payload configured; pass "
                 "--test-payload PATH, set KERNEL_HARNESS_TEST_PAYLOAD, or "
                 f"add \"test_payload\" to {LOCAL_CONFIG_PATH}")
        path = Path(str(value)).expanduser()
        if not path.is_absolute():
            path = SCRIPT_DIR / path
    if not path.is_absolute():
        path = Path.cwd() / path
    path = Path(os.path.normpath(str(path)))
    if not path.is_file():
        fail(f"test payload {path} does not exist or is not a file")
    return path


def _test_payload_stamp(payload):
    return f"v1\n{sha256_file(payload)}\n{payload}\n"


def build_test_payload(data_dir, arch="amd64", payload=None):
    arch = canonical_arch(arch)
    payload_path = resolve_test_payload(payload, required=True)
    cache = arch_cache_root(data_dir, arch)
    cache.mkdir(parents=True, exist_ok=True)
    init = cache / "init"
    stamp_path = cache / "init.stamp"
    stamp = _test_payload_stamp(payload_path)
    if init.exists() and stamp_path.exists() and \
            stamp_path.read_text() == stamp:
        verify_elf_arch(init, arch, "compiled init")
        return init
    tools = preflight_arch_cc(
        arch, f"guest test payload ({payload_path.name})")
    print(f"compiling static test payload ({arch}) from {payload_path} ...",
          file=sys.stderr)
    tmp = cache / f".init.tmp-{os.getpid()}"
    try:
        p = subprocess.run([tools["gcc"], "-static", "-O2", "-Wall",
                            "-Wextra", str(payload_path), "-o", str(tmp)],
                           capture_output=True, text=True)
        if p.returncode != 0:
            die(f"test payload compile failed ({arch}):\n"
                f"{p.stdout}{p.stderr}")
        verify_elf_arch(tmp, arch, "compiled init")
        os.replace(tmp, init)
    finally:
        tmp.unlink(missing_ok=True)
    stamp_path.write_text(stamp)
    return init


def pad4(data):
    return data + b"\0" * ((4 - len(data) % 4) % 4)


def cpio_header(name, ino, mode, size, rdevmajor=0, rdevminor=0):
    hdr = (
        f"070701{ino:08x}{mode:08x}{0:08x}{0:08x}{1:08x}{0:08x}"
        f"{size:08x}{0:08x}{0:08x}{rdevmajor:08x}{rdevminor:08x}"
        f"{len(name) + 1:08x}{0:08x}"
    ).encode() + name.encode() + b"\0"
    return pad4(hdr)


INITTAB_BASE = "::sysinit:/etc/init.d/rcS\n"
INITTAB_SHELL = (
    "::sysinit:/etc/init.d/rcS\n"
    "ttyS0::respawn:/bin/sh -l\n"
)
PASSWD = (
    "root:x:0:0:root:/root:/bin/sh\n"
    "nobody:x:65534:65534:nobody:/nonexistent:/bin/false\n"
)
GROUP = "root:x:0:\nnobody:x:65534:\n"
SHADOW = "root:*:19700:0:99999:7:::\nnobody:*:19700:0:99999:7:::\n"
SHELLS = "/bin/sh\n/bin/ash\n"
PROFILE = (
    "export PATH=/bin:/sbin:/usr/bin:/usr/sbin\n"
    "export PS1='hbguest:\\w# '\n"
    "umask 022\n"
)
RC_S = r'''#!/bin/sh
PATH=/bin:/sbin:/usr/bin:/usr/sbin
export PATH

mount -t proc proc /proc 2>/dev/null
mount -t sysfs sysfs /sys 2>/dev/null
mount -t devtmpfs devtmpfs /dev 2>/dev/null
mkdir -p /dev/pts /dev/shm /dev/virtio-ports /tmp /run /var/run /var/log
mkdir -p /mnt/host /etc/dropbear /root/.ssh
mount -t devpts devpts /dev/pts 2>/dev/null
mount -t tmpfs tmpfs /tmp 2>/dev/null
mount -t tmpfs tmpfs /run 2>/dev/null
[ -e /dev/ptmx ] || mknod /dev/ptmx c 5 2 2>/dev/null
chmod 700 /root/.ssh 2>/dev/null
chmod 600 /root/.ssh/authorized_keys 2>/dev/null
hostname hbguest 2>/dev/null

cmdline_get() {
	tr ' ' '\n' < /proc/cmdline | sed -n "s/^$1=//p" | tail -n 1
}

HB_MODE=$(cmdline_get hb_mode)
[ -n "$HB_MODE" ] || HB_MODE=shell

load_modules() {
	MODDIR=/lib/modules/$(uname -r)
	if [ -d "$MODDIR" ]; then
		for m in virtio_pci virtio_net virtio_console 9pnet_virtio 9p; do
			modprobe "$m" 2>/dev/null || true
		done
	fi
}

load_recipe_modules() {
	if [ -x /test/load-modules.sh ]; then
		/test/load-modules.sh
	fi
}

setup_net() {
	IFACE=""
	i=0
	while [ $i -lt 50 ]; do
		for n in /sys/class/net/*; do
			b=${n##*/}
			[ "$b" = lo ] && continue
			IFACE=$b
			break
		done
		[ -n "$IFACE" ] && break
		sleep 0.1
		i=$((i + 1))
	done
	if [ -n "$IFACE" ]; then
		ifconfig "$IFACE" 10.0.2.15 netmask 255.255.255.0 up
		route add default gw 10.0.2.2 2>/dev/null
		echo "nameserver 10.0.2.3" > /etc/resolv.conf
		echo "HB_NET iface=$IFACE addr=10.0.2.15/24 gw=10.0.2.2"
	else
		echo "HB_WARN no network interface"
	fi
}

mount_9p() {
	if mount -t 9p -o trans=virtio,version=9p2000.L,msize=104857600 \
	    host /mnt/host 2>/dev/null; then
		echo "HB_9P mounted /mnt/host"
	else
		echo "HB_WARN 9p mount failed"
	fi
}

start_ssh() {
	if [ -x /usr/sbin/dropbear ]; then
		/usr/sbin/dropbear -R -s -g -p 22 -P /run/dropbear.pid \
		    2>/tmp/dropbear.log
		echo "HB_SSH dropbear started"
	fi
}

start_qga() {
	if [ -x /usr/sbin/qemu-ga ]; then
		port=""
		i=0
		while [ $i -lt 50 ]; do
			for v in /sys/class/virtio-ports/vport*; do
				[ -e "$v/name" ] || continue
				n=$(cat "$v/name" 2>/dev/null)
				b=${v##*/}
				if [ "$n" = "org.qemu.guest_agent.0" ] && \
				    [ -e "/dev/$b" ]; then
					mkdir -p /dev/virtio-ports
					ln -sf "/dev/$b" \
					    "/dev/virtio-ports/$n"
					port="/dev/virtio-ports/$n"
					break
				fi
			done
			[ -n "$port" ] && break
			sleep 0.1
			i=$((i + 1))
		done
		if [ -n "$port" ]; then
			LD_LIBRARY_PATH=/lib/x86_64-linux-gnu:/usr/lib/x86_64-linux-gnu \
			    /usr/sbin/qemu-ga -m virtio-serial \
			    -p "$port" -d -l /tmp/qga.log
			echo "HB_QGA started"
		fi
	fi
}

case "$HB_MODE" in
	test)
		if [ -x /test/run.sh ]; then
			/test/run.sh
			echo "HB_WARN test payload returned $?"
		fi
		sync
		poweroff -f
		reboot -f
		while true; do sleep 3600; done
		;;
	cmd)
		load_modules
		setup_net
		mount_9p
		load_recipe_modules
		if [ -f /test/cmd.sh ]; then
			/bin/sh /test/cmd.sh
		fi
		sync
		poweroff -f
		reboot -f
		while true; do sleep 3600; done
		;;
	shell|*)
		load_modules
		setup_net
		mount_9p
		load_recipe_modules
		start_qga
		start_ssh
		echo "HB_READY mode=shell"
		;;
esac
'''
TEST_RUN_SH = "#!/bin/sh\nexec /test/payload\n"
LOAD_MODULES_SH = r'''#!/bin/sh
CONF=/test/modules.conf
LOG=/tmp/modules.load.log
[ -f "$CONF" ] || exit 0
: > "$LOG"
while IFS='|' read -r flag name file params; do
	case "$flag" in
	load)
		if insmod "/test/$file" $params 2>>"$LOG"; then
			echo "loaded $name ($file)" >> "$LOG"
		else
			echo "failed $name ($file)" >> "$LOG"
		fi
		;;
	esac
done < "$CONF"
'''


def get_package(suite, name, data_dir, arch="amd64"):
    pkgs = load_suite_packages(suite, data_dir, arch=arch)
    if name not in pkgs:
        try:
            pkgs = load_suite_packages(suite, data_dir, refresh=True,
                                       arch=arch)
        except HarnessError:
            return None
    return pkgs.get(name)


def get_package_any(data_dir, name, suites=("bookworm", "trixie"),
                    arch="amd64"):
    arch = canonical_arch(arch)
    for suite in suites:
        if suite not in REPOS:
            continue
        try:
            pkg = get_package(suite, name, data_dir, arch=arch)
        except HarnessError:
            continue
        if pkg is not None:
            return suite, pkg
    return None, None


def fetch_deb(data_dir, suite, pkg, repo_base=None, arch="amd64"):
    arch = canonical_arch(arch)
    deb_dir = data_dir / "cache" / "debs" / suite
    if arch != "amd64":
        deb_dir = deb_dir / arch
    deb_dir.mkdir(parents=True, exist_ok=True)
    filename = pkg["Filename"]
    local = deb_dir / Path(filename).name
    base = repo_base or REPOS.get(suite)
    if base is None:
        fail(f"unknown Debian suite '{suite}'")
    url = join_url(base, filename)
    if local.exists():
        try:
            verify_file_checksum(local, pkg, url)
        except HarnessError:
            local.unlink(missing_ok=True)
    if not local.exists():
        print(f"downloading {pkg.get('Package', '?')} "
              f"{pkg.get('Version')} "
              f"({int_size(pkg.get('Size')) // 1024} KiB)...",
              file=sys.stderr)
        ctype, expected = apt_package_checksum(pkg)
        if ctype is None:
            fail(f"package {pkg.get('Package', filename)} has no "
                 f"SHA256/SHA512 checksum")
        download(
            url, local,
            expected_sha=(expected if ctype == "sha256" else None),
            expected_sha512=(expected if ctype == "sha512" else None))
    return local


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(1 << 20)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def build_busybox(data_dir, arch="amd64"):
    arch = canonical_arch(arch)
    cache = arch_cache_root(data_dir, arch)
    out = cache / "busybox" / "busybox"
    if out.exists():
        verify_elf_arch(out, arch, "cached busybox")
        return out
    out.parent.mkdir(parents=True, exist_ok=True)
    suite, pkg = get_package_any(data_dir, "busybox-static", arch=arch)
    if pkg is None:
        die(f"cannot find busybox-static package for {arch} in Debian "
            f"media")
    deb = fetch_deb(data_dir, suite, pkg, arch=arch)
    tmp = Path(tempfile.mkdtemp(prefix="busybox-", dir=cache))
    try:
        subprocess.run(["dpkg-deb", "-x", str(deb), str(tmp)],
                       check=True)
        src = tmp / "bin" / "busybox"
        if not src.exists():
            cands = list(tmp.rglob("busybox"))
            if not cands:
                die(f"busybox binary not found in {deb.name}")
            src = cands[0]
        verify_elf_arch(src, arch, "busybox-static")
        shutil.copy2(src, out)
        out.chmod(0o755)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        deb.unlink(missing_ok=True)
    print(f"cached static busybox ({arch}): {out}", file=sys.stderr)
    return out


def _cc_can_build_with_crypt(cc):
    code = (b"#include <crypt.h>\nint main(void) {\n"
            b"\treturn (crypt(\"x\", \"y\") == 0);\n}\n")
    try:
        p = subprocess.run(
            [cc, "-static", "-x", "c", "-", "-lcrypt", "-o", "/dev/null"],
            input=code, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL)
    except OSError:
        return False
    return p.returncode == 0


def build_dropbear(data_dir, arch="amd64"):
    arch = canonical_arch(arch)
    cache = arch_cache_root(data_dir, arch)
    out = cache / "dropbear" / "dropbear"
    if out.exists():
        verify_elf_arch(out, arch, "cached dropbear")
        return out
    tools = preflight_arch_cc(arch, "static dropbear build")
    out.parent.mkdir(parents=True, exist_ok=True)
    tarball = cache / "dropbear" / f"dropbear_{DROPBEAR_VERSION}.orig.tar.bz2"
    if not tarball.exists():
        print(f"downloading dropbear {DROPBEAR_VERSION} ({arch}) ...",
              file=sys.stderr)
        download(DROPBEAR_URL, tarball)
    tmp = Path(tempfile.mkdtemp(prefix="dropbear-", dir=cache))
    try:
        subprocess.run(["tar", "-C", str(tmp), "-xf", str(tarball)],
                       check=True)
        src_dirs = sorted(tmp.glob("dropbear-*"))
        if not src_dirs:
            die("dropbear source directory missing after extraction")
        src = src_dirs[0]
        env = os.environ.copy()
        env["CFLAGS"] = "-Os -static"
        cfg = [
            "./configure", "--enable-static", "--disable-zlib",
            "--disable-lastlog", "--disable-utmp", "--disable-utmpx",
            "--disable-wtmp", "--disable-wtmpx", "--disable-loginfunc",
            "--disable-pututline", "--disable-pututxline",
        ]
        if arch != host_arch():
            env["CC"] = tools["gcc"]
            env["AR"] = tools["ar"]
            ranlib = shutil.which(tools["ar"].replace("-ar", "-ranlib"))
            if ranlib:
                env["RANLIB"] = ranlib
            cfg += [f"--host={rootfs_profile(arch)['triplet']}",
                    "--build=" + host_triplet_for_dropbear()]
        if not _cc_can_build_with_crypt(tools["gcc"]):
            (src / "localoptions.h").write_text(
                "/* Guest root login is key-only; crypt() is unavailable */\n"
                "#define DROPBEAR_SVR_PASSWORD_AUTH 0\n")
            print(f"note: {tools['gcc']} lacks usable crypt(); building "
                  f"static dropbear ({arch}) with key-only authentication",
                  file=sys.stderr)
        p = subprocess.run(cfg, cwd=src, env=env, capture_output=True,
                           text=True)
        if p.returncode != 0:
            die(f"dropbear configure failed ({arch}):\n" +
                tail_text(p.stdout + p.stderr))
        p = subprocess.run(["make", "-j4", "PROGRAMS=dropbear",
                            "CC=" + (env.get("CC") or tools["gcc"])],
                           cwd=src, env=env, capture_output=True,
                           text=True)
        if p.returncode != 0:
            die(f"dropbear build failed ({arch}):\n" +
                tail_text(p.stdout + p.stderr))
        verify_elf_arch(src / "dropbear", arch, "built dropbear")
        shutil.copy2(src / "dropbear", out)
        out.chmod(0o755)
        strip_bin = shutil.which(tools["strip"]) if tools.get("strip") \
            else None
        if strip_bin:
            subprocess.run([strip_bin, str(out)], check=False)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print(f"cached static dropbear ({arch}): {out}", file=sys.stderr)
    return out


def host_triplet_for_dropbear():
    return ARCH_TRIPLETS[host_arch()]


def tail_text(text, n=40):
    return "\n".join(text.splitlines()[-n:])


def ldd_paths(binary, env=None):
    p = subprocess.run(["ldd", str(binary)], capture_output=True, text=True,
                       env=env)
    out = p.stdout + p.stderr
    paths = []
    for line in out.splitlines():
        line = line.strip()
        if "=>" in line:
            right = line.split("=>", 1)[1].strip()
            right = right.split(" (", 1)[0].strip()
            if right.startswith("/"):
                paths.append(right)
        elif line.startswith("/"):
            paths.append(line.split(" (", 1)[0].strip())
    if p.returncode != 0 and not paths:
        die(f"ldd failed for {binary}:\n{out}")
    return paths


def prepare_qga(data_dir, arch="amd64"):
    arch = canonical_arch(arch)
    cache = arch_cache_root(data_dir, arch)
    root = cache / "qga" / "root"
    if (root / "usr" / "sbin" / "qemu-ga").exists():
        return root
    if arch != "amd64":
        print(f"note: {arch} qemu-guest-agent runtime is deferred; "
              f"guests boot and run without QGA", file=sys.stderr)
        return None
    suite, pkg = get_package_any(data_dir, "qemu-guest-agent", arch=arch)
    if pkg is None:
        print("warning: qemu-guest-agent package not found; guest agent "
              "will be unavailable", file=sys.stderr)
        return None
    deb = fetch_deb(data_dir, suite, pkg, arch=arch)
    tmp = Path(tempfile.mkdtemp(prefix="qga-", dir=cache))
    try:
        subprocess.run(["dpkg-deb", "-x", str(deb), str(tmp)],
                       check=True)
        cands = [p for p in tmp.rglob("qemu-ga") if p.is_file()]
        if not cands:
            die(f"qemu-ga binary not found in {deb.name}")
        qga_bin = cands[0]
        if root.exists():
            shutil.rmtree(root)
        dest_bin = root / "usr" / "sbin" / "qemu-ga"
        dest_bin.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(qga_bin, dest_bin)
        dest_bin.chmod(0o755)
        prof = rootfs_profile(arch)
        for lib in ldd_paths(qga_bin):
            path = Path(lib)
            if not path.exists():
                continue
            real = path.resolve()
            if path.name.startswith("ld-linux"):
                dest = root / prof["loader_dir"] / path.name
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(real, dest)
                dest.chmod(0o755)
            else:
                dest = root / prof["lib_dirs"][0] / path.name
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(real, dest)
                dest.chmod(0o755)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        deb.unlink(missing_ok=True)
    print(f"cached qemu-guest-agent runtime ({arch}): {root}",
          file=sys.stderr)
    return root


def tree_digest(root):
    h = hashlib.sha256()
    for path in sorted(root.rglob("*")):
        if path.is_symlink():
            h.update(f"L {path.relative_to(root)} "
                     f"{os.readlink(path)}\n".encode())
        elif path.is_dir():
            h.update(f"D {path.relative_to(root)}\n".encode())
        elif path.is_file():
            h.update(f"F {path.relative_to(root)} "
                     f"{path.stat().st_size}\n".encode())
            h.update(sha256_file(path).encode())
    return h.hexdigest()


def write_rel(root, rel, data, mode=0o644):
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(data, str):
        data = data.encode()
    path.write_bytes(data)
    path.chmod(mode)


def symlink_rel(root, rel, target):
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists() or path.is_symlink():
        path.unlink()
    path.symlink_to(target)


def build_base_rootfs(data_dir, arch="amd64"):
    arch = canonical_arch(arch)
    cache = arch_cache_root(data_dir, arch)
    if arch != "amd64":
        cached_helpers = (cache / "busybox" / "busybox").exists() and \
            (cache / "dropbear" / "dropbear").exists()
        if not cached_helpers:
            preflight_arch_cc(arch, f"{arch} guest rootfs")
    root = cache / "rootfs"
    stamp_path = cache / "rootfs.stamp"
    busybox = build_busybox(data_dir, arch)
    dropbear = build_dropbear(data_dir, arch)
    qga_root = None if arch != "amd64" else prepare_qga(data_dir, arch)
    qga_digest = tree_digest(qga_root) if qga_root else "no-qga"
    text_hash = hashlib.sha256("".join((
        INITTAB_BASE, inittab_shell_for_arch(arch), PASSWD, GROUP,
        SHADOW, SHELLS, PROFILE, rc_s_for_arch(arch), TEST_RUN_SH,
        LOAD_MODULES_SH,
    )).encode()).hexdigest()
    common = [
        sha256_file(busybox), sha256_file(dropbear),
        qga_digest, text_hash,
    ]
    new_stamp = hashlib.sha256(
        "\n".join(["rootfs-v4", f"arch:{arch}"] + common).encode()
    ).hexdigest()
    legacy_stamp = None
    if arch == "amd64":
        legacy_stamp = hashlib.sha256(
            "\n".join(["rootfs-v2"] + common).encode()).hexdigest()
    if root.exists() and stamp_path.exists():
        current = stamp_path.read_text().strip()
        if current == new_stamp or (legacy_stamp and
                                     current == legacy_stamp):
            return root

    print(f"building guest base rootfs ({arch}) ...", file=sys.stderr)
    if arch != "amd64":
        print(f"note: {arch} qemu-guest-agent runtime is deferred; "
              f"guests boot and run without QGA", file=sys.stderr)
    if root.exists():
        shutil.rmtree(root)
    root.mkdir(parents=True)
    for d in rootfs_dirs_for_arch(arch):
        (root / d).mkdir(parents=True, exist_ok=True)

    shutil.copy2(busybox, root / "bin/busybox")
    (root / "bin/busybox").chmod(0o755)
    applets = busybox_applets(busybox, arch)
    for applet in applets:
        if not applet or applet == "busybox":
            continue
        symlink_rel(root, f"bin/{applet}", "busybox")
    symlink_rel(root, "init", "bin/busybox")
    symlink_rel(root, "sbin/init", "../bin/busybox")
    symlink_rel(root, "usr/bin/env", "../../bin/busybox")

    shutil.copy2(dropbear, root / "usr/sbin/dropbear")
    (root / "usr/sbin/dropbear").chmod(0o755)
    if qga_root:
        shutil.copytree(qga_root, root, dirs_exist_ok=True)
    write_rel(root, "test/load-modules.sh", LOAD_MODULES_SH, 0o755)

    write_rel(root, "etc/inittab", INITTAB_BASE)
    write_rel(root, "etc/init.d/rcS", rc_s_for_arch(arch), 0o755)
    write_rel(root, "etc/passwd", PASSWD)
    write_rel(root, "etc/group", GROUP)
    write_rel(root, "etc/shadow", SHADOW, 0o600)
    write_rel(root, "etc/shells", SHELLS)
    write_rel(root, "etc/profile", PROFILE)
    write_rel(root, "etc/hostname", "hbguest\n")
    write_rel(root, "etc/hosts",
              "127.0.0.1 localhost hbguest\n10.0.2.15 hbguest\n")
    write_rel(root, "etc/resolv.conf", "nameserver 10.0.2.3\n")
    write_rel(root, "test/run.sh", TEST_RUN_SH, 0o755)
    (root / "root/.ssh").chmod(0o700)
    write_rel(root, "root/.ssh/authorized_keys", "", 0o600)
    stamp_path.write_text(new_stamp + "\n")
    return root


def collect_rootfs_entries(root):
    entries = {}

    def rec(path, rel):
        for de in sorted(os.scandir(path), key=lambda e: e.name):
            r = f"{rel}/{de.name}" if rel else de.name
            if de.is_symlink():
                entries[r] = {"type": "symlink",
                              "target": os.readlink(de.path)}
            elif de.is_dir(follow_symlinks=False):
                st = de.stat(follow_symlinks=False)
                entries[r] = {"type": "dir",
                              "mode": stat.S_IFDIR | (st.st_mode & 0o7777)}
                rec(Path(de.path), r)
            elif de.is_file(follow_symlinks=False):
                st = de.stat(follow_symlinks=False)
                entries[r] = {"type": "file",
                              "mode": stat.S_IFREG | (st.st_mode & 0o7777),
                              "src": Path(de.path)}

    rec(root, "")
    return entries


def add_entry(entries, rel, kind, **kw):
    rel = rel.strip("/")
    parts = rel.split("/")
    for i in range(1, len(parts)):
        parent = "/".join(parts[:i])
        if parent and parent not in entries:
            entries[parent] = {"type": "dir",
                               "mode": stat.S_IFDIR | 0o755}
    entries[rel] = {"type": kind, **kw}


def overlay_tree(entries, src_root, prefix=""):
    for path in sorted(Path(src_root).rglob("*")):
        rel = path.relative_to(src_root).as_posix()
        rel = f"{prefix}/{rel}" if prefix else rel
        if path.is_symlink():
            add_entry(entries, rel, "symlink", target=os.readlink(path))
        elif path.is_dir():
            add_entry(entries, rel, "dir",
                      mode=stat.S_IFDIR | (path.stat().st_mode & 0o7777))
        elif path.is_file():
            add_entry(entries, rel, "file",
                      mode=stat.S_IFREG | (path.stat().st_mode & 0o7777),
                      src=path)


def build_guest_initramfs(data_dir, path, stamp_path, mode, overlays,
                          module_root=None, arch="amd64"):
    arch = canonical_arch(arch)
    base = build_base_rootfs(data_dir, arch)
    base_stamp = (arch_cache_root(data_dir, arch) /
                  "rootfs.stamp").read_text()
    entries = collect_rootfs_entries(base)
    for rel, spec in sorted(overlays.items()):
        kind = spec[0]
        rest = spec[1:]
        if kind == "file":
            file_mode = rest[1] if len(rest) > 1 else 0o644
            add_entry(entries, rel, "file",
                      mode=stat.S_IFREG | file_mode, data=rest[0])
        elif kind == "path":
            file_mode = rest[1] if len(rest) > 1 else 0o644
            add_entry(entries, rel, "file",
                      mode=stat.S_IFREG | file_mode, src=Path(rest[0]))
        elif kind == "symlink":
            add_entry(entries, rel, "symlink", target=rest[0])
        elif kind == "dir":
            add_entry(entries, rel, "dir",
                      mode=stat.S_IFDIR | 0o755)
        else:
            die(f"unknown overlay kind for {rel}: {kind}")
    if module_root is not None:
        overlay_tree(entries, module_root)
    for rel, dev_mode, major, minor in guest_devices_for_arch(arch):
        add_entry(entries, rel, "char", mode=dev_mode, major=major,
                  minor=minor)

    h = hashlib.sha256()
    h.update((base_stamp + "\n").encode())
    for rel in sorted(entries):
        e = entries[rel]
        h.update(f"{rel}|{e['type']}|{e.get('mode', 0):o}|".encode())
        if e["type"] == "file":
            if "data" in e:
                h.update(hashlib.sha256(e["data"]).digest())
            else:
                h.update(sha256_file(e["src"]).encode())
        elif e["type"] == "symlink":
            h.update(e["target"].encode())
        elif e["type"] == "char":
            h.update(f"{e['major']}:{e['minor']}".encode())
    stamp = h.hexdigest()
    if path.exists() and stamp_path.exists() and \
            stamp_path.read_text().strip() == stamp:
        return
    print(f"building guest initramfs ({mode}) ...", file=sys.stderr)
    ino = 1
    with gzip.open(path, "wb", compresslevel=3) as gz:
        for rel in sorted(entries):
            e = entries[rel]
            kind = e["type"]
            if kind == "dir":
                gz.write(cpio_header(rel, ino, e["mode"], 0))
                ino += 1
            elif kind == "symlink":
                target = e["target"].encode()
                gz.write(cpio_header(rel, ino, stat.S_IFLNK | 0o777,
                                     len(target)))
                gz.write(pad4(target))
                ino += 1
            elif kind == "char":
                gz.write(cpio_header(rel, ino, e["mode"], 0,
                                     e["major"], e["minor"]))
                ino += 1
            elif kind == "file":
                if "data" in e:
                    data = e["data"]
                    gz.write(cpio_header(rel, ino, e["mode"], len(data)))
                    gz.write(pad4(data))
                else:
                    src = e["src"]
                    size = src.stat().st_size
                    gz.write(cpio_header(rel, ino, e["mode"], size))
                    with open(src, "rb") as f:
                        while True:
                            chunk = f.read(1 << 20)
                            if not chunk:
                                break
                            gz.write(chunk)
                    gz.write(b"\0" * ((4 - size % 4) % 4))
                ino += 1
        gz.write(cpio_header("TRAILER!!!", 0, 0, 0))
        gz.write(b"\0" * ((4 - gz.tell() % 4) % 4))
    stamp_path.write_text(stamp + "\n")


def is_module_filename(name):
    return name.endswith((".ko", ".ko.xz", ".ko.gz", ".ko.zst"))


def strip_module_compression(name):
    for suf in (".xz", ".gz", ".zst"):
        if name.endswith(suf):
            name = name[:-len(suf)]
            break
    return name


def module_stem(name):
    name = Path(name).name
    name = strip_module_compression(name)
    if name.endswith(".ko"):
        name = name[:-3]
    return name


def decompress_module(path):
    path = Path(path)
    if not path.is_file():
        fail(f"module file missing: {path}")
    name = path.name
    if name.endswith(".ko"):
        return path.read_bytes()
    if name.endswith(".ko.xz"):
        return lzma.decompress(path.read_bytes())
    if name.endswith(".ko.gz"):
        return gzip.decompress(path.read_bytes())
    if name.endswith(".ko.zst"):
        zstd = shutil.which("zstd")
        if not zstd:
            die(f"cannot decompress {path}: zstd not found")
        p = subprocess.run([zstd, "-dc", str(path)], capture_output=True)
        if p.returncode != 0:
            die(f"zstd failed on {path}: {p.stderr.decode(errors='replace')}")
        return p.stdout
    die(f"unsupported module compression: {path}")


def _elf_modinfo_bytes(data):
    if len(data) < 52 or data[:4] != b"\x7fELF":
        return None
    ei_class = data[4]
    ei_data = data[5]
    if ei_data == 1:
        endian = "<"
    elif ei_data == 2:
        endian = ">"
    else:
        return None
    try:
        if ei_class == 2:
            if len(data) < 64:
                return None
            e_shoff = struct.unpack_from(endian + "Q", data, 40)[0]
            e_shentsize = struct.unpack_from(endian + "H", data, 58)[0]
            e_shnum = struct.unpack_from(endian + "H", data, 60)[0]
            e_shstrndx = struct.unpack_from(endian + "H", data, 62)[0]
            sh_fmt = endian + "IIQQQQIIQQ"
            sh_size = 64
        elif ei_class == 1:
            e_shoff = struct.unpack_from(endian + "I", data, 32)[0]
            e_shentsize = struct.unpack_from(endian + "H", data, 46)[0]
            e_shnum = struct.unpack_from(endian + "H", data, 48)[0]
            e_shstrndx = struct.unpack_from(endian + "H", data, 50)[0]
            sh_fmt = endian + "IIIIIIIIII"
            sh_size = 40
        else:
            return None
        if not e_shoff or e_shentsize < sh_size or len(data) < e_shoff:
            return None

        def section(idx):
            off = e_shoff + idx * e_shentsize
            if off < 0 or off + sh_size > len(data):
                return None
            return struct.unpack_from(sh_fmt, data, off)

        sh0 = section(0)
        if sh0 is not None:
            if e_shnum == 0:
                e_shnum = int(sh0[5])
            if e_shstrndx == 0xffff:
                e_shstrndx = int(sh0[6])
        if not e_shnum or e_shstrndx >= e_shnum:
            return None
        shstr = section(e_shstrndx)
        if shstr is None:
            return None
        str_off, str_size = int(shstr[4]), int(shstr[5])
        if str_off + str_size > len(data):
            return None
        strtab = data[str_off:str_off + str_size]
        for idx in range(e_shnum):
            sh = section(idx)
            if sh is None:
                break
            name_off = int(sh[0])
            off, size = int(sh[4]), int(sh[5])
            if name_off >= len(strtab):
                continue
            end = strtab.find(b"\0", name_off)
            if end < 0:
                end = len(strtab)
            if strtab[name_off:end] == b".modinfo":
                if off + size <= len(data):
                    return data[off:off + size]
                return None
    except struct.error:
        return None
    return None


def parse_module_depends(data, tmpdir):
    meta = None
    objcopy = shutil.which("objcopy")
    if objcopy:
        stem = f"mi-{os.getpid()}-{time.time_ns()}"
        tmp_in = Path(tmpdir) / f"{stem}.ko"
        tmp_out = Path(tmpdir) / f"{stem}.modinfo"
        try:
            tmp_in.write_bytes(data)
            p = subprocess.run([
                objcopy, "--dump-section", f".modinfo={tmp_out}",
                str(tmp_in),
            ], capture_output=True)
            if p.returncode == 0 and tmp_out.exists():
                meta = tmp_out.read_bytes()
        except (OSError, subprocess.SubprocessError):
            meta = None
        finally:
            tmp_in.unlink(missing_ok=True)
            tmp_out.unlink(missing_ok=True)
    if meta is None or b"depends=" not in meta:
        fallback = _elf_modinfo_bytes(data)
        if fallback is not None:
            meta = fallback
    if meta:
        for tok in meta.split(b"\0"):
            if tok.startswith(b"depends="):
                val = tok[len(b"depends="):].decode("utf-8", "replace")
                return [x for x in val.split(",") if x]
    return []


def list_deb_members(deb):
    try:
        p = subprocess.run(
            ["dpkg-deb", "-c", str(deb)], capture_output=True, text=True)
    except OSError as e:
        fail(f"cannot list DEB {deb}: {e}")
    if p.returncode != 0:
        fail(f"cannot list DEB {deb}: {(p.stderr or p.stdout).strip()}")
    out = p.stdout
    members = []
    for line in out.splitlines():
        m = re.search(r"\s(\./\S+)$", line)
        if m:
            members.append(m.group(1))
    return members


def extract_deb_members(deb, members, dst):
    if not members:
        return
    Path(dst).mkdir(parents=True, exist_ok=True)
    p1 = subprocess.Popen(["dpkg-deb", "--fsys-tarfile", str(deb)],
                          stdout=subprocess.PIPE)
    p2 = subprocess.Popen(
        ["tar", "-C", str(dst), "-xf", "-", "--no-wildcards"] +
        list(members), stdin=p1.stdout, stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE)
    p1.stdout.close()
    _, err = p2.communicate()
    rc1 = p1.wait()
    if p2.returncode != 0 or rc1 != 0:
        die(f"failed to extract {len(members)} member(s) from "
            f"{deb.name}: {err.decode(errors='replace')}")


def dir_has_modules(path):
    for p in path.rglob("*"):
        if p.is_file() and is_module_filename(p.name):
            return True
    return False


MODULE_METADATA_BASENAMES = ("modules.builtin", "modules.builtin.modinfo")
NINE_P_MODULES = ("9p", "9pnet", "9pnet_virtio")


def guest_modules_for_arch(arch="amd64"):
    arch = canonical_arch(arch)
    if arch == "s390x":
        return list(GUEST_MODULES_S390X)
    return list(GUEST_MODULES)


def normalize_boot_requested(extra_modules=None, requested_modules=None,
                             arch="amd64"):
    names = []
    base = list(guest_modules_for_arch(arch) if requested_modules is None
                else requested_modules)
    for entry in list(base) + list(extra_modules or []):
        for part in re.split(r"[,\s]+", str(entry)):
            if part and part not in names:
                names.append(part)
    return names


def parse_modules_builtin_text(data):
    names = set()
    for line in data.decode("utf-8", "replace").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        base = line.rsplit("/", 1)[-1].strip()
        if base:
            names.add(module_stem(base))
    return names


def parse_modules_builtin_modinfo(data):
    names = set()
    for tok in data.split(b"\0"):
        if not tok or b"=" not in tok:
            continue
        key = tok.split(b"=", 1)[0].decode("ascii", "replace")
        if "." in key:
            prefix = key.split(".", 1)[0].strip()
            if prefix:
                names.add(prefix)
    return names


def collect_root_builtin_modules(root):
    names = set()
    for base_rel in ("lib/modules", "usr/lib/modules"):
        base = Path(root) / base_rel
        if not base.is_dir():
            continue
        for d in sorted(base.iterdir()):
            if not d.is_dir():
                continue
            for fname, parser in (
                    ("modules.builtin", parse_modules_builtin_text),
                    ("modules.builtin.modinfo",
                     parse_modules_builtin_modinfo)):
                fpath = d / fname
                if not fpath.is_file():
                    continue
                try:
                    names |= parser(fpath.read_bytes())
                except OSError:
                    pass
    return names


def _module_member_info(member):
    name = Path(str(member)).name
    if not is_module_filename(name):
        return None
    match = re.search(r"(?:^|/)lib/modules/([^/]+)/", str(member))
    release = match.group(1) if match else None
    return module_stem(name), release


def collect_module_package_records(km):
    source = km.get("source") if isinstance(km.get("source"), dict) else {}
    records = []
    seen = set()

    def add(rec):
        if not isinstance(rec, dict) or not rec.get("name"):
            return
        name = rec.get("name")
        if name in seen:
            return
        seen.add(name)
        records.append(dict(rec))

    for container in (source, km):
        for rec in container.get("module_packages") or []:
            add(rec)
    for container in (source, km):
        add(container.get("module_package"))
    return records


def kernel_expected_module_version(km):
    value = km.get("version") or km.get("meta_version")
    return str(value) if value else None


def _module_record_version_values(rec):
    values = []
    for key in ("version", "evr"):
        value = rec.get(key)
        if value:
            text = str(value)
            if text not in values:
                values.append(text)
            if ":" in text:
                stripped = text.split(":", 1)[1]
                if stripped not in values:
                    values.append(stripped)
    return values


def module_record_matches_version(rec, expected_version):
    if not expected_version:
        return True
    return str(expected_version) in _module_record_version_values(rec)


def _module_record_checksums_match(actual, expected):
    for key in ("checksum", "sha256"):
        want = expected.get(key)
        got = actual.get(key)
        if want and got and str(want).lower() != str(got).lower():
            return False
    return True


def _boot_module_sources_match_kernel(info, km):
    expected_records = collect_module_package_records(km)
    expected_by_name = {
        rec["name"]: rec for rec in expected_records
        if isinstance(rec, dict) and rec.get("name")
    }
    sources = info.get("source_packages")
    if sources is None:
        sources = []
    if not isinstance(sources, list):
        return False
    kernel_version = kernel_expected_module_version(km)
    for source_pkg in sources:
        if not isinstance(source_pkg, dict) or not source_pkg.get("name"):
            return False
        expected = expected_by_name.get(source_pkg.get("name"))
        if expected is None:
            return False
        expected_version = (expected.get("version") or
                            expected.get("evr"))
        if not module_record_matches_version(source_pkg,
                                             expected_version):
            return False
        if kernel_version and not module_record_matches_version(
                source_pkg, kernel_version):
            return False
        if not _module_record_checksums_match(source_pkg, expected):
            return False
    return True


def _module_record_sort_key(rec):
    role = str(rec.get("role") or "").lower()
    if role == "modules_core":
        return 0
    if role == "modules":
        return 1
    if role in ("modules_extra", "extra") or rec.get("on_demand"):
        return 3
    return 2


def module_package_url(rec, km):
    url = rec.get("url")
    if url:
        return url
    repo = rec.get("repository")
    if not repo:
        source = km.get("source") if isinstance(km.get("source"), dict) else {}
        repo = source.get("repository")
    filename = rec.get("filename")
    if repo and filename:
        return join_url(repo, filename)
    return None


def _module_record_checksum(rec):
    ctype = str(rec.get("checksum_type") or "").strip().lower()
    cval = str(rec.get("checksum") or "").strip().lower()
    if ctype in ("sha256", "sha512") and cval:
        return ctype, cval
    sha256 = str(rec.get("sha256") or "").strip().lower()
    if sha256:
        return "sha256", sha256
    sha512 = str(rec.get("sha512") or "").strip().lower()
    if sha512:
        return "sha512", sha512
    return None, None


def legacy_module_lookup_record(data_dir, km):
    adapter = ADAPTERS.get(km.get("distro") or "debian")
    if adapter is None:
        return None
    lookup = adapter.module_package_lookup(data_dir, km)
    if not lookup:
        return None
    try:
        suite, pkg, repo_base = lookup
    except (TypeError, ValueError):
        return None
    rec = make_package_record(
        pkg.get("Package") or pkg.get("name") or "linux-modules",
        pkg, "modules", repo_base, downloaded=False)
    rec.update({
        "suite": suite,
        "distro": km.get("distro") or "debian",
        "release": km.get("release"),
        "stream": km.get("stream"),
        "arch": km.get("arch"),
        "repository": repo_base,
    })
    return rec


def download_module_package(data_dir, rec, km, tmpdir, idx):
    url = module_package_url(rec, km)
    if not url:
        fail(f"module package {rec.get('name')} for {km['id']} has no "
             f"package URL in manifest metadata")
    filename = rec.get("filename")
    basename = (Path(filename).name if filename else
                Path(urllib.parse.urlsplit(url).path).name)
    if not basename:
        basename = f"{rec.get('name') or 'modules'}-{idx}.pkg"
    local = Path(tmpdir) / f"{idx:02d}-{basename}"
    ctype, expected = _module_record_checksum(rec)
    if ctype is None or not expected:
        fail(f"module package {rec.get('name')} for {km['id']} has no "
             f"SHA256/SHA512 checksum; refusing to download {url}")
    expected_size = int_size(rec.get("size"))
    version = rec.get("version") or rec.get("evr") or ""
    print(f"downloading module package {rec.get('name')} {version} "
          f"({expected_size // 1024} KiB)...", file=sys.stderr)
    sha256 = download(
        url, local,
        expected_sha=(expected if ctype == "sha256" else None),
        expected_sha512=(expected if ctype == "sha512" else None))
    actual_size = local.stat().st_size
    if expected_size and actual_size != expected_size:
        local.unlink(missing_ok=True)
        fail(f"size mismatch for module package {rec.get('name')} "
             f"({url}): expected {expected_size} got {actual_size}")
    return local, {
        "name": rec.get("name"),
        "version": rec.get("version"),
        "evr": rec.get("evr"),
        "role": rec.get("role"),
        "architecture": rec.get("architecture"),
        "filename": filename,
        "url": url,
        "size": actual_size,
        "checksum_type": ctype,
        "checksum": expected,
        "sha256": sha256,
        "on_demand": bool(rec.get("on_demand")),
    }


def boot_module_cache_reusable(cache_root, manifest, km, arch, requested):
    if not manifest.exists() or not cache_root.exists():
        return False
    try:
        info = json.loads(manifest.read_text())
    except (OSError, ValueError):
        return False
    fmt = info.get("format")
    if info.get("kernel") and info.get("kernel") != km.get("id"):
        return False
    if fmt == 2:
        if arch != "amd64":
            return False
        if sorted(set(requested)) != sorted(set(GUEST_MODULES)):
            return False
        return True
    if fmt == 3:
        try:
            if canonical_arch(info.get("arch") or "amd64") != arch:
                return False
        except HarnessError:
            return False
        recorded = set(info.get("requested_modules") or [])
        if not set(requested) <= recorded:
            return False
        release = info.get("release")
        if release and not (
                cache_root / "lib/modules" / str(release) /
                "modules.dep").is_file():
            return False
        if release and km.get("kernel_release") and \
                str(release) != str(km.get("kernel_release")):
            return False
        recorded_version = info.get("kernel_version")
        if recorded_version is not None and km.get("version") is not None \
                and str(recorded_version) != str(km.get("version")):
            return False
        recorded_canonical = info.get("kernel_canonical_id")
        if recorded_canonical and km.get("canonical_id") and \
                recorded_canonical != km.get("canonical_id"):
            return False
        if not _boot_module_sources_match_kernel(info, km):
            return False
        return True
    return False


def _record_is_on_demand(rec):
    role = str(rec.get("role") or "").lower()
    return bool(rec.get("on_demand")) or role in ("modules_extra", "extra")


def ensure_boot_modules(data_dir, km, extra_modules=None,
                        requested_modules=None):
    data_dir = Path(data_dir)
    arch = _kernel_arch(km)
    requested = normalize_boot_requested(
        extra_modules, requested_modules, arch=arch)
    cache_root = data_dir / "kernels" / km["id"] / "boot-modules"
    manifest = cache_root / "manifest.json"
    if boot_module_cache_reusable(cache_root, manifest, km, arch, requested):
        try:
            cached_info = json.loads(manifest.read_text())
        except (OSError, ValueError):
            cached_info = {}
        if cached_info.get("format") == 3:
            cached_missing = set(tuple(cached_info.get("requested_missing") or
                                       cached_info.get("missing") or ()))
            req_missing = sorted(n for n in requested
                                 if n in cached_missing)
            if req_missing:
                print(f"warning: cached guest modules for {km['id']} lack "
                      f"requested module(s): {', '.join(req_missing)}",
                      file=sys.stderr)
        return cache_root
    root = Path(km["root"])
    local = None
    for base in (root / "lib/modules", root / "usr/lib/modules"):
        if not base.is_dir():
            continue
        for d in sorted(base.iterdir()):
            if d.is_dir() and dir_has_modules(d):
                local = d
                break
        if local is not None:
            break

    cache_dir = data_dir / "cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix="mods-", dir=cache_dir))
    staging = None
    builtin_set = collect_root_builtin_modules(root)
    source_packages = []
    try:
        needed = {}
        depends = {}
        release = None
        local_mode = local is not None
        if local_mode:
            release = local.name
            member_paths = {}
            for p in sorted(local.rglob("*")):
                if p.is_file() and is_module_filename(p.name):
                    member_paths.setdefault(module_stem(p.name), p)
            member_map = member_paths
            referenced = set(requested)
            batch = []
            for name in requested:
                if name in member_map:
                    batch.append(name)
            while batch:
                frontier = []
                for name in batch:
                    if name in needed:
                        continue
                    p = member_paths[name]
                    data = decompress_module(p)
                    deps = parse_module_depends(data, tmp)
                    needed[name] = (p.relative_to(local).as_posix(), data)
                    depends[name] = deps
                    for dep in deps:
                        referenced.add(dep)
                        if dep in needed or dep in batch or \
                                dep in frontier:
                            continue
                        if dep in member_paths:
                            frontier.append(dep)
                batch = frontier
            builtin_used = sorted(
                name for name in referenced
                if name not in needed and name in builtin_set)
            missing = sorted(
                name for name in referenced
                if name not in needed and name not in builtin_set)
            source = "local"
        else:
            expected_version = kernel_expected_module_version(km)
            all_records = sorted(collect_module_package_records(km),
                                 key=_module_record_sort_key)
            if all_records and expected_version:
                bad = [rec for rec in all_records
                       if not module_record_matches_version(
                           rec, expected_version)]
                if bad:
                    legacy = legacy_module_lookup_record(data_dir, km)
                    if legacy is not None and \
                            module_record_matches_version(
                                legacy, expected_version):
                        all_records = [legacy]
                    else:
                        available = ", ".join(sorted({
                            f"{rec.get('name')} "
                            f"{rec.get('version') or rec.get('evr')}"
                            for rec in all_records}))
                        fail(
                            f"module package metadata for kernel "
                            f"'{km.get('id')}' (release "
                            f"'{km.get('kernel_release') or km.get('suffix')}"
                            f"') does not match kernel package version "
                            f"'{expected_version}': {available}")
            if not all_records:
                legacy = legacy_module_lookup_record(data_dir, km)
                if legacy is not None:
                    if expected_version and \
                            not module_record_matches_version(
                                legacy, expected_version):
                        fail(
                            f"module package metadata for kernel "
                            f"'{km.get('id')}' (release "
                            f"'{km.get('kernel_release') or km.get('suffix')}"
                            f"') does not match kernel package version "
                            f"'{expected_version}'")
                    all_records = [legacy]
            if not all_records:
                print(f"warning: {km['id']} has no local or packaged "
                      f"guest modules; guest networking/9p may be "
                      f"unavailable", file=sys.stderr)
                return None
            records = [rec for rec in all_records
                       if not _record_is_on_demand(rec)]
            pending_ondemand = [rec for rec in all_records
                                if _record_is_on_demand(rec)]
            if requested_modules is not None:
                explicit_user = set(requested)
            else:
                explicit_user = set()
                for entry in list(extra_modules or []):
                    for part in re.split(r"[,\s]+", str(entry)):
                        if part:
                            explicit_user.add(part)
            user_related = set(explicit_user)
            member_map = {}
            pkg_state = {}
            referenced = set(requested)
            queue = []
            next_idx = 0
            extract_root = tmp / "extract"
            extract_root.mkdir(parents=True, exist_ok=True)
            processed_members = set()

            def load_next_package():
                nonlocal next_idx, release
                while next_idx < len(records):
                    idx = next_idx
                    next_idx += 1
                    rec = records[idx]
                    local_pkg, info = download_module_package(
                        data_dir, rec, km, tmp, idx)
                    extractor = get_extractor(local_pkg)
                    pkg_state[idx] = {
                        "local": local_pkg,
                        "info": info,
                        "extractor": extractor,
                    }
                    source_packages.append(info)
                    members = extractor.list_members(local_pkg)
                    for member in members:
                        member_info = _module_member_info(member)
                        if member_info is None:
                            continue
                        stem, rel = member_info
                        if release is None and rel:
                            release = rel
                        if stem not in member_map:
                            member_map[stem] = (idx, member)
                    meta_members = [
                        m for m in members
                        if Path(str(m)).name in MODULE_METADATA_BASENAMES
                    ]
                    if meta_members:
                        meta_dst = tmp / f"meta-{idx}"
                        meta_dst.mkdir(parents=True, exist_ok=True)
                        extractor.extract_members(
                            local_pkg, meta_members, meta_dst)
                        for mp in sorted(meta_dst.rglob("*")):
                            if not mp.is_file():
                                continue
                            if mp.name == "modules.builtin":
                                builtin_set.update(
                                    parse_modules_builtin_text(
                                        mp.read_bytes()))
                            elif mp.name == "modules.builtin.modinfo":
                                builtin_set.update(
                                    parse_modules_builtin_modinfo(
                                        mp.read_bytes()))
                    return True
                return False

            while True:
                for name in sorted(referenced):
                    if name in needed or name in queue:
                        continue
                    if name in member_map:
                        queue.append(name)
                while queue:
                    batch = []
                    for name in queue:
                        if name in needed or name in batch:
                            continue
                        batch.append(name)
                    queue = []
                    in_flight = set(batch)
                    groups = {}
                    for name in batch:
                        idx, member = member_map[name]
                        groups.setdefault(idx, []).append((name, member))
                    for idx, items in groups.items():
                        state = pkg_state[idx]
                        local_pkg = state["local"]
                        extractor = state["extractor"]
                        to_extract = []
                        for name, member in items:
                            key = (idx, member)
                            if key not in processed_members:
                                to_extract.append(member)
                        if to_extract:
                            extractor.extract_members(
                                local_pkg, to_extract, extract_root)
                            processed_members.update(
                                (idx, member) for member in to_extract)
                        for name, member in items:
                            if name in needed:
                                continue
                            rel_path = validate_archive_member(member)
                            extracted = extract_root / rel_path
                            if not extracted.is_file():
                                fail(f"extracted module member {member} "
                                     f"missing for {km['id']}")
                            data = decompress_module(extracted)
                            deps = parse_module_depends(data, tmp)
                            needed[name] = (member, data)
                            depends[name] = deps
                            if name in user_related:
                                user_related.update(deps)
                            for dep in deps:
                                referenced.add(dep)
                                if dep in needed or dep in in_flight or \
                                        dep in queue:
                                    continue
                                if dep in member_map:
                                    queue.append(dep)
                unresolved = sorted(
                    name for name in referenced
                    if name not in needed and name not in builtin_set)
                if not unresolved:
                    break
                if next_idx >= len(records):
                    if pending_ondemand and (set(unresolved) & user_related):
                        records.extend(pending_ondemand)
                        pending_ondemand = []
                    else:
                        break
                if not load_next_package():
                    break
            builtin_used = sorted(
                name for name in referenced
                if name not in needed and name in builtin_set)
            missing = sorted(
                name for name in referenced
                if name not in needed and name not in builtin_set)
            if release is None:
                release = (km.get("kernel_release") or km.get("suffix") or
                           "unknown")
            source = (source_packages[0]["name"]
                      if len(source_packages) == 1 else
                      ("+".join(p["name"] for p in source_packages)
                       if source_packages else
                       ("builtin" if builtin_used else "none")))
        if not needed and not builtin_used:
            print(f"warning: no guest modules available for {km['id']}",
                  file=sys.stderr)
            return None
        staging = make_staging_dir(data_dir, f"bootmods-{km['id']}-")
        mod_root = staging / "lib/modules" / str(release)
        rel_map = {}
        for name in sorted(needed):
            orig, data = needed[name]
            if local_mode:
                rel = strip_module_compression(orig)
            else:
                marker = f"lib/modules/{release}/"
                idx = orig.find(marker)
                if idx >= 0:
                    rel = orig[idx + len(marker):]
                else:
                    rel = Path(orig).name
                rel = strip_module_compression(rel)
            rel = validate_archive_member(rel)
            dest = mod_root / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(data)
            dest.chmod(0o644)
            rel_map[name] = rel

        def topo_deps(name, seen, out):
            for dep in depends.get(name, []):
                if dep in rel_map and dep not in seen:
                    seen.add(dep)
                    topo_deps(dep, seen, out)
                    out.append(dep)

        lines = []
        for name in sorted(needed):
            order = []
            topo_deps(name, {name}, order)
            # Busybox modprobe loads the listed dependencies in reverse
            # order and does not recurse, so provide the full closure
            # with direct dependencies first.
            deps = [rel_map[dep] for dep in reversed(order)]
            line = rel_map[name] + ":"
            if deps:
                line += " " + " ".join(deps)
            lines.append(line)
        (mod_root / "modules.dep").write_text(
            "\n".join(lines) + ("\n" if lines else ""))
        ninep_missing = sorted(
            name for name in NINE_P_MODULES
            if name not in needed and name not in builtin_used)
        info = {
            "format": 3,
            "schema": 1,
            "kernel": km["id"],
            "kernel_canonical_id": km.get("canonical_id"),
            "kernel_identity": km.get("identity"),
            "kernel_version": km.get("version"),
            "arch": arch,
            "release": str(release),
            "source": source,
            "sources": [p["name"] for p in source_packages],
            "source_packages": source_packages,
            "requested_modules": sorted(requested),
            "requested_missing": sorted(
                name for name in requested if name in missing),
            "modules": sorted(needed),
            "dependencies": {
                name: list(depends.get(name) or [])
                for name in sorted(needed)
            },
            "builtin_modules": builtin_used,
            "missing": missing,
            "9p_available": not ninep_missing,
            "9p_missing": ninep_missing,
            "packed": int(time.time()),
        }
        atomic_write_json(staging / "manifest.json", info)
        atomic_install_dir(staging, cache_root, data_dir)
        staging = None
        if ninep_missing:
            print(f"warning: {km['id']} lacks 9p host-share module(s) "
                  f"{', '.join(ninep_missing)}; guest /mnt/host share "
                  f"will be unavailable (test mode, embedded run commands "
                  f"and shell over SSH still work)", file=sys.stderr)
        if missing:
            print(f"warning: missing guest module(s) for {km['id']}: "
                  f"{', '.join(missing)}", file=sys.stderr)
        requested_missing = sorted(
            name for name in requested if name in missing)
        if requested_missing:
            print(f"warning: requested guest module(s) unavailable for "
                  f"{km['id']}: {', '.join(requested_missing)}",
                  file=sys.stderr)
        req_builtin = [name for name in requested if name in builtin_used]
        if req_builtin:
            print(f"note: guest module(s) built-in for {km['id']}: "
                  f"{', '.join(req_builtin)}", file=sys.stderr)
        extra = f", missing={','.join(missing)}" if missing else ""
        print(f"packed guest modules for {km['id']} ({release}): "
              f"{len(needed)} modules{extra}", file=sys.stderr)
        return cache_root
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        if staging is not None and staging.exists():
            shutil.rmtree(staging, ignore_errors=True)

def ensure_ssh_key(data_dir):
    d = data_dir / "cache" / "ssh"
    key = d / "id_ed25519"
    pub = d / "id_ed25519.pub"
    if not key.exists() or not pub.exists():
        d.mkdir(parents=True, exist_ok=True)
        key.unlink(missing_ok=True)
        pub.unlink(missing_ok=True)
        subprocess.run([
            "ssh-keygen", "-q", "-t", "ed25519", "-N", "",
            "-f", str(key), "-C", "kernel-harness",
        ], check=True)
        key.chmod(0o600)
    return key, pub


def find_system_lib(soname):
    for base in (Path("/usr/lib/x86_64-linux-gnu"),
                 Path("/lib/x86_64-linux-gnu"),
                 Path("/usr/lib"), Path("/lib")):
        p = base / soname
        if p.exists():
            return True
    return False


def _recipe_requires_entries(block, kind):
    entries = (block or {}).get(kind)
    if entries is None:
        return []
    field = {"commands": "name", "paths": "path", "libs": "name"}[kind]
    out = []
    for entry in entries:
        if isinstance(entry, str):
            out.append((entry, None))
        elif isinstance(entry, dict):
            out.append((entry.get(field), entry.get("package")))
    return out


def preflight_recipe_requires(recipe, include_userland=False):
    missing = []
    blocks = [recipe.get("requires") or {}]
    if include_userland and isinstance(recipe.get("userland"), dict):
        blocks.append(recipe["userland"].get("requires") or {})
    for block in blocks:
        for name, pkg in _recipe_requires_entries(block, "commands"):
            if shutil.which(name) is None:
                missing.append((f"command '{name}'", pkg))
        for path, pkg in _recipe_requires_entries(block, "paths"):
            if not Path(path).exists():
                missing.append((f"path '{path}'", pkg))
        for name, pkg in _recipe_requires_entries(block, "libs"):
            if not find_system_lib(name):
                missing.append((f"library '{name}'", pkg))
    if not missing:
        return
    labels = set()
    for desc, pkg in missing:
        labels.add(pkg if pkg else desc)
    fail(f"missing host prerequisites for recipe '{recipe['name']}': "
         + ", ".join(sorted(labels)) +
         " (install manually; the harness does not run package managers)")


def _is_elf_file(path):
    try:
        return Path(path).read_bytes()[:4] == b"\x7fELF"
    except OSError:
        return False


def collect_userland_binaries(userland, root):
    root = Path(root)
    bins = {}
    for spec in userland.get("binaries") or []:
        if _recipe_glob_has_chars(spec):
            matches = [p for p in sorted(root.glob(spec))
                       if p.is_file() and not p.is_symlink() and
                       _is_elf_file(p)]
            if not matches:
                fail(f"built userland is missing binary matching {spec} "
                     f"under {root}")
            for p in matches:
                key = p.name
                if key in bins and bins[key] != p:
                    fail(f"userland binary globs produced duplicate name "
                         f"'{key}'")
                bins[key] = p
        else:
            matches = [p for p in sorted(root.rglob(spec))
                       if p.is_file() and not p.is_symlink() and
                       _is_elf_file(p)]
            if not matches:
                fail(f"built userland is missing binary {spec} under "
                     f"{root}")
            if spec in bins:
                fail(f"duplicate userland binary name '{spec}'")
            bins[spec] = matches[0]
    return bins


def collect_userland_library_dirs(userland, root):
    root = Path(root)
    globs = userland.get("libraries") or []
    if not globs:
        return []
    found = {pat: False for pat in globs}
    lib_dirs = set()
    for p in sorted(root.rglob("*")):
        if not p.is_file() or p.is_symlink():
            continue
        for pat in globs:
            if fnmatch.fnmatch(p.name, pat):
                found[pat] = True
                lib_dirs.add(p.parent.relative_to(root).as_posix())
    missing = [pat for pat, ok in found.items() if not ok]
    if missing:
        fail(f"built userland is missing library output(s) matching "
             f"{', '.join(missing)} under {root}")
    return sorted(lib_dirs)


def userland_cache_valid(out_dir, recipe):
    out_dir = Path(out_dir)
    root = out_dir / "root"
    manifest = _read_json_obj(out_dir / "manifest.json")
    if manifest is None or not root.is_dir():
        return False
    mrecipe = manifest.get("recipe")
    if mrecipe is not None:
        return (isinstance(mrecipe, dict) and
                mrecipe.get("name") == recipe["name"] and
                mrecipe.get("hash") == recipe["_hash"])
    return bool(recipe.get("legacy_userland_path"))


def cmd_userland(args):
    data_dir = args.data_dir
    recipe = select_recipe(args)
    userland = recipe.get("userland")
    if not isinstance(userland, dict):
        fail(f"recipe '{recipe['name']}' does not define a userland "
             f"section")
    out_dir = resolve_userland_dir(data_dir, recipe, args.label)
    root = out_dir / "root"
    manifest_path = out_dir / "manifest.json"
    if not args.force and userland_cache_valid(out_dir, recipe):
        print(f"cached userland: {root}")
        return
    if host_arch() != "amd64":
        fail(f"userland export is currently implemented for amd64 hosts "
             f"only (host arch {host_arch()}); non-amd64 userland "
             f"cross-export is deferred")
    preflight_recipe_requires(recipe, include_userland=True)
    source = recipe_source(recipe)
    if source["kind"] == "local":
        if getattr(args, "src", None) or getattr(args, "worktree_diff",
                                                 False):
            fail(f"recipe '{recipe['name']}' uses a local source tree; "
                 f"--src and --worktree-diff are not applicable")
        repo = Path(recipe["_dir"]) / source["dir"]
    else:
        repo = find_repo(args, recipe)
    validate_source_tree(repo, recipe)

    out_dir.mkdir(parents=True, exist_ok=True)
    src_dir = out_dir / "src"
    if src_dir.exists():
        shutil.rmtree(src_dir)
    src_dir.mkdir(parents=True)
    log = out_dir / "build.log"
    log.write_bytes(b"")
    patch_file = export_source_tree(repo, args.ref, src_dir,
                                    args.worktree_diff, recipe)

    if root.exists():
        shutil.rmtree(root)
    root.mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    env.setdefault("CC", "gcc")
    jobs = args.jobs or max(1, os.cpu_count() or 1)
    context = {
        "src": str(src_dir),
        "build_dir": str(out_dir),
        "jobs": str(jobs),
        "destdir": str(root),
        "arch": host_arch(),
        "kernel_cc": os.environ.get("KERNEL_CC") or "gcc",
        "debug_args": [] if args.no_debug else list(
            userland.get("debug_args") or []),
        "debug": not args.no_debug,
    }
    kind = userland.get("kind")
    if kind == "commands":
        for step in recipe_steps(userland):
            argv, step_env, cwd = prepare_recipe_command(
                recipe, userland, step, context, env, src_dir)
            print(f"  {' '.join(argv)}", file=sys.stderr)
            if run_logged(argv, cwd, log, env=step_env) != 0:
                print(f"build failed; last log lines:\n{tail(log, 80)}",
                      file=sys.stderr)
                die(f"userland build failed for {args.label} (see {log})")
    else:
        script = recipe_hook_script(recipe, userland)
        hook_env = recipe_hook_env(recipe, context, env, "userland", log,
                                   destdir=root)
        hook_env.update(expand_recipe_env(userland.get("env"), context))
        print(f"  {script}", file=sys.stderr)
        if run_logged([str(script)], src_dir, log, env=hook_env) != 0:
            print(f"build failed; last log lines:\n{tail(log, 80)}",
                  file=sys.stderr)
            die(f"userland build hook failed for {args.label} (see {log})")

    bins = collect_userland_binaries(userland, root)
    lib_dirs = collect_userland_library_dirs(userland, root)
    env_ld = env.copy()
    env_ld["LD_LIBRARY_PATH"] = ":".join(
        [str(root / d) for d in lib_dirs] +
        ["/lib/x86_64-linux-gnu", "/usr/lib/x86_64-linux-gnu"])
    external = set()
    for binpath in bins.values():
        for lib in ldd_paths(binpath, env=env_ld):
            lp = Path(lib)
            if str(lp).startswith(str(root) + os.sep):
                continue
            external.add(lp)
    # glibc loads libgcc_s lazily for pthread cancellation/unwinding.
    for extra in ("libgcc_s.so.1",):
        for base in (Path("/lib/x86_64-linux-gnu"),
                     Path("/usr/lib/x86_64-linux-gnu")):
            p = base / extra
            if p.exists():
                external.add(p)
                break
    loader_real = Path("/lib64/ld-linux-x86-64.so.2").resolve()
    dest_loader = root / "lib64" / "ld-linux-x86-64.so.2"
    dest_loader.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(loader_real, dest_loader)
    dest_loader.chmod(0o755)
    for lp in sorted(external):
        if not lp.exists() or "ld-linux" in lp.name:
            continue
        dest = root / "lib/x86_64-linux-gnu" / lp.name
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(lp.resolve(), dest)
        dest.chmod(0o644)

    lib_paths = [f"$HB_ROOT/{d}" for d in lib_dirs] + [
        "$HB_ROOT/lib/x86_64-linux-gnu",
        "$HB_ROOT/usr/lib/x86_64-linux-gnu",
        "$HB_ROOT/lib",
    ]
    seen = []
    for item in lib_paths:
        if item not in seen:
            seen.append(item)
    lib_path_str = ":".join(seen)
    for name, binpath in bins.items():
        relbin = binpath.relative_to(root).as_posix()
        wrapper = (
            "#!/bin/sh\n"
            "HB_ROOT=$(cd \"$(dirname \"$0\")/..\" && pwd)\n"
            "exec \"$HB_ROOT/lib64/ld-linux-x86-64.so.2\" \\\n"
            f"    --library-path \"{lib_path_str}\" \\\n"
            f"    \"$HB_ROOT/{relbin}\" \"$@\"\n"
        )
        write_rel(root, f"bin/{name}", wrapper, 0o755)
    env_sh = (
        "#!/bin/sh\n"
        "HB_ROOT=${HB_ROOT:-/mnt/host}\n"
        "export PATH=\"$HB_ROOT/bin:$PATH\"\n"
    )
    write_rel(root, "env.sh", env_sh, 0o755)
    manifest = {
        "label": args.label,
        "arch": host_arch(),
        "repo": str(repo),
        "ref": None if source["kind"] == "local" else args.ref,
        "worktree_diff": (False if source["kind"] == "local"
                          else bool(args.worktree_diff)),
        "source_kind": source["kind"],
        "debug": not args.no_debug,
        "built": int(time.time()),
        "recipe": {
            "name": recipe["name"],
            "hash": recipe["_hash"],
            "kind": kind,
            "schema": RECIPE_SCHEMA,
        },
        "binaries": {k: v.relative_to(root).as_posix()
                     for k, v in bins.items()},
        "library_dirs": lib_dirs,
        "host_libs": sorted(lp.name for lp in external),
        "kernel_id": None,
        "canonical_id": None,
        "identity": None,
        "flavor": None,
    }
    manifest_path.write_text(json.dumps(manifest, indent=2))
    if not args.keep_build:
        shutil.rmtree(src_dir, ignore_errors=True)
        if patch_file is not None:
            patch_file.unlink(missing_ok=True)
        (out_dir / "working.patch").unlink(missing_ok=True)
    print(f"built userland {args.label} -> {root}")


def qemu_profile(arch):
    return QEMU_ARCH_PROFILES[canonical_arch(arch)]


def qemu_firmware_path(arch):
    prof = qemu_profile(arch)
    for path in prof.get("firmware_paths") or ():
        p = Path(path)
        if p.is_file():
            return p
    return None


def qemu_arch_args(arch):
    arch = canonical_arch(arch)
    prof = qemu_profile(arch)
    if arch == "amd64":
        return [prof["binary"], "-accel", "kvm", "-cpu", "host"]
    if arch == "arm64":
        accel = ("kvm" if host_arch() == "arm64" and
                 Path("/dev/kvm").exists() else "tcg")
        return [prof["binary"], "-machine", "virt", "-accel", accel,
                "-cpu", "max"]
    if arch == "i386":
        if host_arch() == "amd64" and Path("/dev/kvm").exists():
            return [prof["binary"], "-accel", "kvm", "-cpu", "host"]
        return [prof["binary"], "-accel", prof["accel"],
                "-cpu", prof["cpu"]]
    args = [prof["binary"], "-machine", prof["machine"],
            "-accel", prof["accel"], "-cpu", prof["cpu"]]
    if prof.get("firmware_paths"):
        fw = qemu_firmware_path(arch)
        if fw is not None:
            args += ["-bios", str(fw)]
    return args


def preflight_qemu(arch):
    arch = canonical_arch(arch)
    prof = qemu_profile(arch)
    if shutil.which(prof["binary"]) is None:
        if arch == "amd64":
            fail(f"missing QEMU prerequisite: '{prof['binary']}' not "
                 f"found on PATH; install Debian/Ubuntu package "
                 f"{prof['package_hint']} or an equivalent package (the "
                 f"harness does not install packages automatically)")
        fail(f"missing {arch} QEMU prerequisite: '{prof['binary']}' not "
             f"found on PATH; install Debian/Ubuntu package "
             f"{prof['package_hint']} or an equivalent "
             f"{prof['binary']} (the harness does not install packages "
             f"automatically)")
    paths = prof.get("firmware_paths") or ()
    if paths and qemu_firmware_path(arch) is None:
        hint = prof.get("firmware_package_hint") or "firmware"
        fail(f"missing {arch} QEMU firmware prerequisite: OpenSBI dynamic "
             f"firmware not found (checked {', '.join(paths)}); install "
             f"Debian/Ubuntu package {hint} or qemu-system-misc (the "
             f"harness does not install packages automatically)")


def effective_qemu_timeout(arch, mode, explicit):
    if explicit is not None:
        return explicit
    prof = qemu_profile(arch)
    return int(prof[f"default_{mode}_timeout"])


def qemu_console_for_arch(arch):
    return qemu_profile(arch)["console"]


def qemu_console_spec(arch):
    prof = qemu_profile(arch)
    return prof.get("console_arg") or f"{prof['console']},115200"


def qemu_net_device_args(arch):
    prof = qemu_profile(arch)
    dev = prof.get("net_device") or "virtio-net-pci"
    return ["-device", f"{dev},netdev=n0"]


def qemu_qga_device_args(arch, qga_sock):
    if arch not in ("amd64", "arm64"):
        return []
    return [
        "-chardev",
        f"socket,id=qga0,path={qga_sock},server=on,wait=off",
        "-device", "virtio-serial-pci",
        "-device", "virtserialport,chardev=qga0,"
        "name=org.qemu.guest_agent.0",
    ]


def is_arm64_image(data):
    return (len(data) >= ARM64_IMAGE_MAGIC_OFFSET + 4 and
            data[ARM64_IMAGE_MAGIC_OFFSET:ARM64_IMAGE_MAGIC_OFFSET + 4] ==
            ARM64_IMAGE_MAGIC)


IMAGE_COMPRESSION_ALIASES = {
    "": "none",
    "none": "none",
    "raw": "none",
    "gzip": "gzip",
    "gz": "gzip",
    "zstd": "zstd",
    "zst": "zstd",
    "zstd22": "zstd",
    "xz": "xz",
    "xzkern": "xz",
    "lzma": "lzma",
    "bzip2": "bzip2",
    "bz2": "bzip2",
    "lz4": "lz4",
    "lzo": "lzo",
}


def _normalize_image_compression(kind):
    kind = (kind or "").strip().lower()
    return IMAGE_COMPRESSION_ALIASES.get(kind)


def _detect_image_compression(data):
    if data[:2] == b"\x1f\x8b":
        return "gzip"
    if data[:6] == b"\xfd7zXZ\x00":
        return "xz"
    if data[:4] == b"\x28\xb5\x2f\xfd":
        return "zstd"
    if data[:3] == b"BZh":
        return "bzip2"
    if data[:4] == b"\x04\x22\x4d\x18":
        return "lz4"
    return None


def _decompress_image_payload(data, kind, label):
    raw_kind = (kind or "").strip().lower()
    kind = _normalize_image_compression(raw_kind)
    if kind is None:
        fail(f"unsupported arm64 kernel image compression "
             f"'{raw_kind}' for {label}")
    try:
        if kind == "gzip":
            return gzip.decompress(data)
        if kind in ("xz", "lzma"):
            return lzma.decompress(data)
        if kind == "bzip2":
            return bz2.decompress(data)
        if kind == "zstd":
            zstd = _zstd_path()
            if not zstd:
                fail(f"cannot decompress {label}: zstd not found; install "
                     f"the 'zstd' command-line tool")
            p = subprocess.run([zstd, "-dc"], input=data,
                               capture_output=True)
            if p.returncode != 0:
                fail(f"zstd failed for {label}: "
                     f"{p.stderr.decode(errors='replace')}")
            return p.stdout
        if kind == "none":
            return data
    except HarnessError:
        raise
    except Exception as e:
        fail(f"cannot decompress {label} ({raw_kind}): {e}")
    if kind in ("lz4", "lzo"):
        fail(f"arm64 kernel image compression '{raw_kind}' in {label} "
             f"is not supported by the harness; recompress or use a "
             f"gzip/zstd/xz image")
    fail(f"unsupported arm64 kernel image compression '{raw_kind}' for "
         f"{label}")


def normalize_arm64_kernel_image_bytes(data, label):
    steps = []
    current = data
    for _depth in range(4):
        if len(current) >= 28 and current[:2] == b"MZ" and \
                current[4:8] == b"zimg":
            payload_offset, payload_size = struct.unpack_from(
                "<II", current, 8)
            comp_raw = current[24:ARM64_IMAGE_MAGIC_OFFSET]
            comp_tag = comp_raw.split(b"\0", 1)[0].decode(
                "ascii", "replace").strip().lower()
            if not payload_offset or not payload_size or \
                    payload_offset + payload_size > len(current):
                fail(f"invalid EFI zboot header in {label}: offset "
                     f"{payload_offset}, size {payload_size}, file "
                     f"{len(current)}")
            payload = current[payload_offset:payload_offset + payload_size]
            comp = _normalize_image_compression(comp_tag)
            if comp_tag and comp is None:
                fail(f"unsupported EFI zboot compression tag "
                     f"'{comp_tag}' in {label}")
            if comp is None:
                comp = _detect_image_compression(payload)
            if comp in (None, "none"):
                fail(f"EFI zboot payload in {label} has no recognizable "
                     f"compression")
            steps.append({
                "format": "efi-zboot",
                "payload_offset": payload_offset,
                "payload_size": payload_size,
                "compression": comp,
                "compression_tag": comp_tag or None,
            })
            current = _decompress_image_payload(payload, comp, label)
            continue
        if is_arm64_image(current):
            break
        comp = _detect_image_compression(current)
        if comp:
            steps.append({"format": "compressed-image",
                          "compression": comp})
            current = _decompress_image_payload(current, comp, label)
            continue
        first = current[:8].hex()
        fail(f"unsupported arm64 kernel image format for {label}: no "
             f"ARM64 Image magic at offset 0x38 and no recognized "
             f"compression/EFI zboot header (first bytes {first})")
    if not is_arm64_image(current):
        fail(f"arm64 kernel image normalization failed for {label}: "
             f"result lacks ARM64 Image magic at offset 0x38")
    detected = "arm64-image"
    if steps:
        first = steps[0]
        if first["format"] == "compressed-image":
            detected = f"{first['compression']}-outer"
        else:
            detected = first["format"]
    return current, steps, detected


ARCH_IMAGE_PROFILES = {
    "amd64": {"mode": "direct"},
    "arm64": {"mode": "normalize-arm64"},
    "riscv64": {
        "mode": "direct",
        "formats": ("pe-riscv64", "elf-riscv64", "riscv-image"),
        "description": "RISC-V PE/EFI or ELF/raw Image",
    },
    "ppc64le": {
        "mode": "direct",
        "formats": ("elf-ppc64le",),
        "description": "powerpc64le ELF vmlinux",
    },
    "s390x": {
        "mode": "direct",
        "formats": ("s390-image", "elf-s390x"),
        "description": "s390 ELF/image vmlinuz",
    },
    "armhf": {
        "mode": "direct",
        "formats": ("arm-zImage", "arm-image", "elf-armhf"),
        "description": "32-bit ARM zImage/Image/ELF",
    },
    "i386": {
        "mode": "direct",
        "formats": ("bzImage", "elf-i386"),
        "description": "x86 bzImage",
    },
}


def normalize_kernel_image_bytes(arch, data, label):
    """Return (bytes, steps, detected_format) for the kernel arch image.

    amd64/arm64 keep their existing direct/normalization behavior; the
    other arches boot raw/ELF/PE images directly in QEMU and are only
    unwrapped when an outer compression container is present.
    """
    arch = canonical_arch(arch)
    if arch == "arm64":
        return normalize_arm64_kernel_image_bytes(data, label)
    prof = ARCH_IMAGE_PROFILES[arch]
    if prof["mode"] == "direct":
        steps = []
        current = data
        for _depth in range(4):
            comp = _detect_image_compression(current)
            if comp is None:
                break
            steps.append({"format": "compressed-image",
                          "compression": comp})
            current = _decompress_image_payload(current, comp, label)
        detected = _detect_vmlinuz_format_bytes(current)
        allowed = prof.get("formats") or ()
        if allowed and detected not in allowed:
            fail(f"unsupported {arch} kernel image format for {label}: "
                 f"detected {detected}, expected "
                 f"{prof.get('description') or ', '.join(allowed)}")
        return current, steps, detected
    fail(f"unsupported kernel image profile for {arch}")


def _boot_image_safe_name(km):
    base = (Path(km["_kernel_dir"]).name if km.get("_kernel_dir")
            else km["id"])
    return re.sub(r"[^A-Za-z0-9_.+-]", "_", str(base))


def kernel_boot_image(data_dir, km, arch=None):
    arch = canonical_arch(arch or _kernel_arch(km))
    vmlinuz = manifest_path(km, "vmlinuz") or km.get("vmlinuz")
    if not vmlinuz:
        fail(f"kernel {km['id']} manifest has no vmlinuz path")
    vmlinuz = Path(vmlinuz)
    if not vmlinuz.is_file():
        fail(f"kernel image vmlinuz missing for {km['id']}: {vmlinuz}")
    if arch == "amd64":
        return str(vmlinuz), None
    data = vmlinuz.read_bytes()
    label = f"{arch} kernel {km['id']} ({vmlinuz})"
    extracted, steps, detected = normalize_kernel_image_bytes(
        arch, data, label)
    metadata = {
        "schema": 1,
        "kernel": km["id"],
        "arch": arch,
        "source_vmlinuz": str(vmlinuz),
        "source_size": len(data),
        "source_sha256": hashlib.sha256(data).hexdigest(),
        "detected_format": detected,
        "normalization_steps": steps,
        "normalized": bool(extracted != data),
        "output_size": len(extracted),
        "output_sha256": hashlib.sha256(extracted).hexdigest(),
        "recorded_at": int(time.time()),
    }
    if arch == "arm64":
        metadata["arm64_magic_offset"] = ARM64_IMAGE_MAGIC_OFFSET
        metadata["arm64_magic"] = ARM64_IMAGE_MAGIC.decode("ascii")
    out_dir = Path(data_dir) / "cache" / "boot-images"
    out_dir.mkdir(parents=True, exist_ok=True)
    safe = _boot_image_safe_name(km)
    if extracted != data:
        image_path = out_dir / f"{safe}.img"
        out_sha = metadata["output_sha256"]
        if not image_path.exists() or sha256_file(image_path) != out_sha:
            print(f"normalizing {arch} kernel image for {km['id']} "
                  f"({detected}) ...", file=sys.stderr)
            atomic_write_bytes(image_path, extracted)
            image_path.chmod(0o644)
        boot_path = str(image_path)
    else:
        boot_path = str(vmlinuz)
    metadata["boot_image"] = boot_path
    metadata_path = out_dir / f"{safe}.json"
    atomic_write_json(metadata_path, metadata)
    metadata["metadata_path"] = str(metadata_path)
    return boot_path, metadata

def qemu_append(mode, loglevel, extra=None, arch="amd64"):
    console = qemu_console_spec(arch)
    cmdline = (f"console={console} rdinit=/init panic=-1 "
               f"loglevel={loglevel} hb_mode={mode} net.ifnames=0")
    if extra:
        cmdline += " " + " ".join(extra)
    return cmdline


def qemu_share_args(share, share_ok, arch="amd64"):
    if not share_ok:
        return []
    prof = qemu_profile(arch)
    if prof.get("share_style") == "ccw":
        return [
            "-fsdev",
            f"local,id=hostshare,path={share},security_model=none",
            "-device", "virtio-9p-ccw,fsdev=hostshare,mount_tag=host",
        ]
    return [
        "-virtfs",
        f"local,path={share},mount_tag=host,security_model=none,"
        "id=hostshare",
    ]


def qemu_numa_args(cpus, memory, nodes):
    if not nodes:
        return []
    if nodes == 1:
        die("--numa must be >= 2 (or omit)")
    if cpus < nodes:
        die(f"--numa {nodes} needs at least {nodes} CPUs (have {cpus})")
    if memory < nodes:
        die(f"--numa {nodes} needs at least {nodes} MiB (have {memory})")

    per_cpu, rem_cpu = divmod(cpus, nodes)
    per_mem, rem_mem = divmod(memory, nodes)
    objects = []
    topology = []
    cpu_start = 0
    for i in range(nodes):
        ncpu = per_cpu + (1 if i < rem_cpu else 0)
        nmem = per_mem + (1 if i < rem_mem else 0)
        cpulist = format_cpulist(set(range(cpu_start, cpu_start + ncpu)))
        memdev = f"hb_numa_mem{i}"
        objects += ["-object",
                    f"memory-backend-ram,id={memdev},size={nmem}M"]
        topology += ["-numa",
                     f"node,nodeid={i},memdev={memdev},cpus={cpulist}"]
        cpu_start += ncpu
    return objects + topology


def qemu_log_suffix(args):
    parts = []
    if getattr(args, "numa", 0):
        parts.append(f"numa{args.numa}")
    for tok in getattr(args, "append", []) or []:
        s = re.sub(r"[^A-Za-z0-9]+", "_", tok).strip("_")
        if s:
            parts.append(f"extra-{s}")
    return ("-" + "-".join(parts)) if parts else ""


def strip_serial_kernel_log(text):
    """Remove timestamped printk fragments interleaved on the serial line."""
    return re.sub(r"\[\s*\d+\.\d+\][^\n]*\n?", "", text)


def pick_free_port():
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def ssh_base_args(key, port):
    return [
        "ssh", "-i", str(key), "-p", str(port),
        "-o", "BatchMode=yes", "-o", "ConnectTimeout=2",
        "-o", "StrictHostKeyChecking=no",
        "-o", "UserKnownHostsFile=/dev/null",
        "-o", "GlobalKnownHostsFile=/dev/null",
        "-o", "LogLevel=ERROR",
        "root@127.0.0.1",
    ]


def ssh_display(key, port):
    return (f"ssh -i {shlex.quote(str(key))} -p {port} "
            "-o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null "
            "root@127.0.0.1")


def state_path(data_dir, kernel):
    return data_dir / "run" / f"{kernel}.json"


def qemu_socket_path(run_dir, state_name, kind):
    run_dir = Path(run_dir)
    base = run_dir / f"{state_name}.{kind}.sock"
    limit = 100
    if len(os.fsencode(str(base))) < limit:
        return base.resolve()
    digest = hashlib.sha256(str(base).encode()).hexdigest()[:16]
    short = run_dir / f"hb-{digest}.{kind}.sock"
    if len(os.fsencode(str(short))) < limit:
        return short.resolve()
    fallback = Path(tempfile.gettempdir()) / f"hb-{digest}.{kind}.sock"
    print(f"warning: data-dir run path is long; using ephemeral QEMU "
          f"socket {fallback}", file=sys.stderr)
    return fallback


def load_state(data_dir, kernel):
    path = state_path(data_dir, kernel)
    if not path.exists():
        die(f"no running guest state for {kernel}; start one with "
            f"'shell {kernel} --detach'")
    return json.loads(path.read_text())


def pid_alive(pid):
    try:
        os.kill(int(pid), 0)
        return True
    except (OSError, ValueError, TypeError):
        return False


def cleanup_state_files(state):
    for key in ("qga_socket", "qmp_socket"):
        sock = state.get(key)
        if sock:
            Path(sock).unlink(missing_ok=True)
    st = state.get("state_path")
    if st:
        Path(st).unlink(missing_ok=True)


def boot_modules_manifest_info(cache_root):
    if not cache_root:
        return None
    manifest = Path(cache_root) / "manifest.json"
    if not manifest.is_file():
        return None
    try:
        info = json.loads(manifest.read_text())
    except (OSError, ValueError):
        return None
    fmt = info.get("format")
    if fmt == 3:
        missing = info.get("9p_missing")
        if missing is None:
            mods = set(info.get("modules") or [])
            builtin = set(info.get("builtin_modules") or [])
            missing = sorted(n for n in NINE_P_MODULES
                             if n not in mods and n not in builtin)
        return {
            "format": 3,
            "9p_available": not missing,
            "9p_missing": list(missing),
            "modules": info.get("modules") or [],
            "builtin_modules": info.get("builtin_modules") or [],
            "missing": info.get("missing") or [],
        }
    if fmt == 2:
        missing_set = set(info.get("missing") or [])
        ninep_missing = sorted(n for n in NINE_P_MODULES
                               if n in missing_set)
        return {
            "format": 2,
            "9p_available": not ninep_missing,
            "9p_missing": ninep_missing,
            "modules": info.get("modules") or [],
            "missing": info.get("missing") or [],
        }
    return {"format": fmt}


def boot_modules_share_available(info):
    if not info:
        return True
    return info.get("9p_available") is not False


def qga_cached_binary(data_dir, arch):
    return (arch_cache_root(data_dir, arch) / "qga" / "root" /
            "usr" / "sbin" / "qemu-ga")


def detect_userland_export_arch(root):
    root = Path(root)
    for arch, rel in (("arm64", "lib/ld-linux-aarch64.so.1"),
                      ("arm64", "lib/aarch64-linux-gnu"),
                      ("amd64", "lib64/ld-linux-x86-64.so.2"),
                      ("amd64", "lib/x86_64-linux-gnu")):
        if (root / rel).exists():
            return arch
    for arch in ("riscv64", "ppc64le", "s390x", "armhf", "i386"):
        prof = rootfs_profile(arch)
        rels = [f"{prof['loader_dir']}/{prof['loader_name']}"] + [
            f"{d}/{prof['loader_name']}" for d in prof["lib_dirs"]]
        rels.extend(prof["lib_dirs"])
        if any((root / rel).exists() for rel in rels):
            return arch
    bin_dir = root / "bin"
    candidates = []
    if bin_dir.is_dir():
        candidates.extend(sorted(p for p in bin_dir.iterdir()
                                 if p.is_file()))
    usr_local = root / "usr" / "local"
    if usr_local.is_dir():
        candidates.extend(sorted(p for p in usr_local.rglob("*")
                                 if p.is_file()))
    for cand in candidates:
        try:
            head = cand.read_bytes()[:4096]
        except OSError:
            continue
        if b"ld-linux-aarch64.so.1" in head or b"aarch64-linux-gnu" in head:
            return "arm64"
        if b"ld-linux-x86-64.so.2" in head or b"x86_64-linux-gnu" in head:
            return "amd64"
        machine = _elf_machine(cand)
        if machine:
            arch = ELF_ARCH_BY_MACHINE.get(machine)
            if arch:
                return arch
    return None


def resolve_share(args, data_dir, arch="amd64", recipe=None):
    arch = canonical_arch(arch)
    share = getattr(args, "share", None)
    if share:
        p = Path(share).expanduser().resolve()
        p.mkdir(parents=True, exist_ok=True)
        return p
    explicit_userland = getattr(args, "userland", None)
    ulabel = explicit_userland or args.label
    cand = resolve_userland_dir(data_dir, recipe, ulabel) / "root"
    if cand.is_dir():
        export_arch = detect_userland_export_arch(cand)
        if export_arch is not None and export_arch != arch:
            detail = (
                f"{export_arch} userland export '{cand}' cannot be shared "
                f"with an {arch} guest; {arch} userland export is deferred "
                f"(host 'userland' builds are {host_arch()}); pass "
                f"--share <dir> to provide an explicit {arch} guest share")
            if explicit_userland:
                fail(detail)
            print(f"warning: skipping implicit {detail}; booting with the "
                  f"fallback share directory instead", file=sys.stderr)
            fallback = Path(data_dir) / "share"
            fallback.mkdir(parents=True, exist_ok=True)
            return fallback
        if export_arch is None and arch != host_arch():
            print(f"warning: cannot determine architecture of userland "
                  f"export {cand}; {arch} guests need {arch} binaries and "
                  f"may not run host {host_arch()} userland",
                  file=sys.stderr)
        return cand
    fallback = Path(data_dir) / "share"
    fallback.mkdir(parents=True, exist_ok=True)
    return fallback


def modules_conf_content(entries):
    lines = ["# flag|name|file|params"]
    for entry in entries:
        if entry.get("path") is None:
            continue
        flag = "load" if entry.get("load", True) else "skip"
        params = " ".join(entry.get("params") or [])
        lines.append(f"{flag}|{entry['name']}|{entry['file']}|{params}")
    return "\n".join(lines) + "\n"


def recipe_test_mode_spec(recipe, mode):
    test_spec = recipe.get("test")
    if not isinstance(test_spec, dict):
        fail(f"recipe '{recipe['name']}' does not define a test protocol; "
             f"use 'run --cmd' or add a \"test\" section to its "
             f"recipe.json")
    modes = test_spec.get("modes") or {}
    if mode not in modes:
        fail(f"unknown test mode '{mode}' for recipe '{recipe['name']}'; "
             f"available modes: {', '.join(modes)}")
    return test_spec, modes[mode]


def recipe_test_cmdline_items(recipe, mode, bind, expect, isolated, cpus,
                              loglevel):
    test_spec, mode_spec = recipe_test_mode_spec(recipe, mode)
    context = {
        "bind": str(bind),
        "expect": expect,
        "check": (test_spec.get("check_by_bind") or {}).get(
            str(bind), test_spec.get("default_check") or ""),
        "isolated": isolated,
        "mode": str(mode),
        "cpus": str(cpus),
        "loglevel": str(loglevel),
    }
    items = [expand_recipe_text(item, context)
             for item in test_spec["cmdline"]]
    arg = mode_spec.get("arg")
    if isinstance(arg, str) and arg:
        items.append(expand_recipe_text(arg, context))
    return items


def parse_recipe_test_output(recipe, text):
    spec = recipe["test"]
    parse_cfg = spec["parse"]
    lines = text.splitlines()
    kernel_line = next(
        (line for line in lines
         if line.startswith(parse_cfg["kernel_prefix"])), "")
    result_line = next(
        (line for line in lines
         if line.startswith(parse_cfg["result_prefix"])), "")
    threads = [line for line in lines
               if line.startswith(parse_cfg["thread_prefix"])]
    masks = {}
    mask_re = re.compile(parse_cfg["mask_regex"])
    for line in threads:
        m = mask_re.search(line)
        if m:
            key = m.group(1)
            masks[key] = masks.get(key, 0) + 1
    actual = "PASS" if result_line.startswith(
        parse_cfg["pass_prefix"]) else "FAIL"
    return {
        "kernel_line": kernel_line,
        "result_line": result_line,
        "threads": threads,
        "masks": masks,
        "actual": actual,
    }


def make_guest_overlays(data_dir, mode, label_dir, pub=None,
                        cmd_script=None, arch="amd64", recipe=None,
                        payload=None):
    arch = canonical_arch(arch)
    overlays = {}
    if mode == "shell":
        overlays["etc/inittab"] = (
            "file", inittab_shell_for_arch(arch).encode(), 0o644)
    if pub is not None:
        key_data = pub.read_bytes()
        if not key_data.endswith(b"\n"):
            key_data += b"\n"
        overlays["root/.ssh/authorized_keys"] = (
            "file", key_data, 0o600)
    if mode == "cmd" and cmd_script is not None:
        overlays["test/cmd.sh"] = (
            "file", cmd_script.encode(), 0o755)
    if payload is not None:
        overlays["test/payload"] = ("path", Path(payload), 0o755)
    if recipe is not None:
        entries = label_module_entries(label_dir, recipe)
        for entry in entries:
            if entry.get("path") is None:
                continue
            overlays[f"test/{entry['file']}"] = (
                "path", entry["path"], 0o644)
        conf = modules_conf_content(entries)
        if any(line.strip() and not line.startswith("#")
               for line in conf.splitlines()):
            overlays["test/modules.conf"] = ("file", conf.encode(), 0o644)
        for guest_dir in recipe.get("guest_dirs") or []:
            rel = guest_dir.strip("/")
            if rel:
                overlays[rel] = ("dir",)
    return overlays


def cmd_shell(args):
    data_dir = args.data_dir
    recipe = select_recipe(args)
    kref = resolve_kernel(data_dir, args.kernel)
    km = kref.manifest
    arch = _kernel_arch(km)
    preflight_qemu(arch)
    label_dir = resolve_build_dir(data_dir, kref, args.label,
                                  recipe=recipe)
    entries = label_module_entries(label_dir, recipe)
    if not entries or any(e.get("path") is None for e in entries):
        print(f"warning: no built modules for {args.kernel}/{args.label}; "
              f"booting shell without recipe modules", file=sys.stderr)
    label_dir.mkdir(parents=True, exist_ok=True)
    boot_image, image_meta = kernel_boot_image(data_dir, km, arch)
    timeout = effective_qemu_timeout(arch, "shell", args.timeout)
    key, pub = ensure_ssh_key(data_dir)
    module_root = ensure_boot_modules(
        data_dir, km, extra_modules=getattr(args, "guest_module", None))
    boot_info = boot_modules_manifest_info(module_root)
    share_ok = boot_modules_share_available(boot_info)
    payload_src = resolve_test_payload(
        getattr(args, "test_payload", None), required=False)
    payload_bin = (build_test_payload(data_dir, arch, payload_src)
                   if payload_src else None)
    overlays = make_guest_overlays(data_dir, "shell", label_dir, pub=pub,
                                   arch=arch, recipe=recipe,
                                   payload=payload_bin)
    initramfs = label_dir / "initramfs-shell.cpio.gz"
    stamp = label_dir / "initramfs-shell.stamp"
    build_guest_initramfs(data_dir, initramfs, stamp, "shell", overlays,
                          module_root=module_root, arch=arch)

    share = resolve_share(args, data_dir, arch=arch, recipe=recipe)
    if not share_ok:
        print(f"warning: guest modules for {km['id']} lack 9p modules "
              f"({', '.join((boot_info or {}).get('9p_missing') or [])}); "
              f"/mnt/host share will be unavailable (SSH shell remains "
              f"usable)", file=sys.stderr)
    port = args.ssh_port or pick_free_port()
    run_dir = data_dir / "run"
    run_dir.mkdir(parents=True, exist_ok=True)
    st_path, state_name = resolve_state_file(data_dir, kref,
                                             arg=args.kernel)
    if st_path.exists():
        old = json.loads(st_path.read_text())
        if pid_alive(old.get("pid", 0)):
            die(f"{args.kernel} already running (pid {old.get('pid')}); "
                f"run 'stop {args.kernel}' first")
        cleanup_state_files(old)
    qga_sock = qemu_socket_path(run_dir, state_name, "qga")
    qmp_sock = qemu_socket_path(run_dir, state_name, "qmp")
    for s in (qga_sock, qmp_sock):
        s.unlink(missing_ok=True)
    cmd = [
        *qemu_arch_args(arch),
        "-smp", str(args.cpus), "-m", str(args.memory),
        *qemu_numa_args(args.cpus, args.memory, args.numa),
        "-kernel", boot_image, "-initrd", str(initramfs),
        "-append", qemu_append("shell", args.loglevel, args.append,
                               arch=arch),
        "-display", "none", "-monitor", "none", "-no-reboot",
        "-netdev",
        f"user,id=n0,restrict=on,hostfwd=tcp:127.0.0.1:{port}-:22",
        *qemu_net_device_args(arch),
        *qemu_share_args(share, share_ok, arch=arch),
        *qemu_qga_device_args(arch, qga_sock),
        "-qmp", f"unix:{qmp_sock},server=on,wait=off",
    ]
    logs = data_dir / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    state = {
        "kernel": args.kernel,
        "kernel_id": kref.id,
        "canonical_id": kref.canonical_id,
        "arch": arch,
        "label": args.label,
        "ssh_port": port,
        "ssh_key": str(key),
        "qga_socket": str(qga_sock),
        "qga_available": qga_cached_binary(data_dir, arch).exists(),
        "qmp_socket": str(qmp_sock),
        "share": str(share),
        "share_available": share_ok,
        "boot_image": boot_image,
        "image_format": ((image_meta or {}).get("detected_format")
                         if image_meta else None),
        "image_normalized": bool(image_meta and
                                 image_meta.get("normalized")),
        "image_metadata": ((image_meta or {}).get("metadata_path")
                           if image_meta else None),
        "boot_modules": str(module_root) if module_root else None,
        "boot_modules_format": ((boot_info or {}).get("format")
                                if boot_info else None),
        "timeout": timeout,
        "state_path": str(st_path),
        "started": int(time.time()),
    }
    share_desc = (f"9p share: {share} -> /mnt/host" if share_ok else
                  f"9p share: {share} -> /mnt/host (unavailable: guest "
                  f"lacks 9p modules)")
    if args.detach:
        suffix = qemu_log_suffix(args)
        serial_log = logs / f"{args.kernel}-{args.label}{suffix}-shell.log"
        qemu_log = logs / (
            f"{args.kernel}-{args.label}{suffix}-shell-qemu.log")
        cmd += ["-serial", f"file:{serial_log}"]
        with open(qemu_log, "wb") as qf:
            proc = subprocess.Popen(
                cmd, stdin=subprocess.DEVNULL, stdout=qf,
                stderr=subprocess.STDOUT, start_new_session=True)
        state["pid"] = proc.pid
        state["serial_log"] = str(serial_log)
        state["qemu_log"] = str(qemu_log)
        st_path.write_text(json.dumps(state, indent=2))
        deadline = time.time() + timeout
        ready = False
        while time.time() < deadline:
            if proc.poll() is not None:
                cleanup_state_files(state)
                print(tail(serial_log, 40), file=sys.stderr)
                die(f"QEMU exited before guest was ready (see {serial_log})")
            try:
                p = subprocess.run(ssh_base_args(key, port) + ["true"],
                                   capture_output=True, timeout=5)
                if p.returncode == 0:
                    ready = True
                    break
            except subprocess.TimeoutExpired:
                pass
            time.sleep(0.5)
        if not ready:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
            cleanup_state_files(state)
            print(tail(serial_log, 40), file=sys.stderr)
            die(f"guest SSH did not become ready within {timeout}s "
                f"(see {serial_log})")
        print(f"guest {args.kernel} running (pid {proc.pid})")
        print(f"arch: {arch}")
        print(f"ssh: {ssh_display(key, port)}")
        print(f"serial log: {serial_log}")
        print(share_desc)
        if state.get("qga_available"):
            print(f"qga socket: {qga_sock}")
        else:
            print(f"qga: unavailable on {arch} (guest boots and runs "
                  f"without QGA)")
        print(f"stop: $K stop {args.kernel}")
        return

    cmd += ["-serial", "stdio"]
    state["pid"] = None
    st_path.write_text(json.dumps(state, indent=2))
    print(f"ssh: {ssh_display(key, port)}", file=sys.stderr)
    print(share_desc, file=sys.stderr)
    if state.get("qga_available"):
        print(f"qga socket: {qga_sock}", file=sys.stderr)
    else:
        print(f"qga: unavailable on {arch} (guest boots and runs without "
              f"QGA)", file=sys.stderr)
    print(f"stop: $K stop {args.kernel}", file=sys.stderr)
    proc = subprocess.Popen(cmd)
    state["pid"] = proc.pid
    try:
        st_path.write_text(json.dumps(state, indent=2))
        rc = proc.wait()
    except KeyboardInterrupt:
        proc.terminate()
        try:
            rc = proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()
            rc = proc.wait()
    finally:
        cleanup_state_files(state)
    if rc != 0:
        raise SystemExit(1)

def cmd_run(args):
    data_dir = args.data_dir
    recipe = select_recipe(args)
    kref = resolve_kernel(data_dir, args.kernel)
    km = kref.manifest
    arch = _kernel_arch(km)
    preflight_qemu(arch)
    label_dir = resolve_build_dir(data_dir, kref, args.label,
                                  recipe=recipe)
    entries = label_module_entries(label_dir, recipe)
    if not entries or any(e.get("path") is None for e in entries):
        print(f"warning: no built modules for {args.kernel}/{args.label}; "
              f"booting cmd without recipe modules", file=sys.stderr)
    label_dir.mkdir(parents=True, exist_ok=True)
    boot_image, image_meta = kernel_boot_image(data_dir, km, arch)
    timeout = effective_qemu_timeout(arch, "run", args.timeout)
    key, pub = ensure_ssh_key(data_dir)
    module_root = ensure_boot_modules(
        data_dir, km, extra_modules=getattr(args, "guest_module", None))
    boot_info = boot_modules_manifest_info(module_root)
    share_ok = boot_modules_share_available(boot_info)
    script = (
        "#!/bin/sh\n"
        "echo HB_CMD_BEGIN\n"
        f"{args.cmd}\n"
        "HB_RC=$?\n"
        "echo HB_CMD_END\n"
        "echo \"HB_CMD_RC $HB_RC\"\n"
        "exit $HB_RC\n"
    )
    payload_src = resolve_test_payload(
        getattr(args, "test_payload", None), required=False)
    payload_bin = (build_test_payload(data_dir, arch, payload_src)
                   if payload_src else None)
    overlays = make_guest_overlays(data_dir, "cmd", label_dir, pub=pub,
                                   cmd_script=script, arch=arch,
                                   recipe=recipe, payload=payload_bin)
    initramfs = label_dir / "initramfs-cmd.cpio.gz"
    stamp = label_dir / "initramfs-cmd.stamp"
    build_guest_initramfs(data_dir, initramfs, stamp, "cmd", overlays,
                          module_root=module_root, arch=arch)
    share = resolve_share(args, data_dir, arch=arch, recipe=recipe)
    if not share_ok:
        print(f"warning: guest modules for {km['id']} lack 9p modules "
              f"({', '.join((boot_info or {}).get('9p_missing') or [])}); "
              f"/mnt/host share will be unavailable (embedded command and "
              f"test modes still work)", file=sys.stderr)
    cmd = [
        *qemu_arch_args(arch),
        "-smp", str(args.cpus), "-m", str(args.memory),
        *qemu_numa_args(args.cpus, args.memory, args.numa),
        "-kernel", boot_image, "-initrd", str(initramfs),
        "-append", qemu_append("cmd", args.loglevel, args.append,
                               arch=arch),
        "-display", "none", "-serial", "stdio", "-monitor", "none",
        "-no-reboot",
        "-netdev", "user,id=n0,restrict=on",
        *qemu_net_device_args(arch),
        *qemu_share_args(share, share_ok, arch=arch),
    ]
    logs = data_dir / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    log_path = logs / (
        f"{args.kernel}-{args.label}{qemu_log_suffix(args)}-run.log")
    print(f"booting {args.kernel} mode=cmd arch={arch} ...",
          file=sys.stderr)
    try:
        p = subprocess.run(cmd, capture_output=True, timeout=timeout)
        raw = p.stdout + p.stderr
    except subprocess.TimeoutExpired as e:
        raw = (e.stdout or b"") + (e.stderr or b"")
        log_path.write_bytes(raw)
        print(f"TIMEOUT after {timeout}s; log: {log_path}",
              file=sys.stderr)
        print(tail(log_path, 40), file=sys.stderr)
        raise SystemExit(1)
    log_path.write_bytes(raw)
    text = strip_serial_kernel_log(raw.decode("utf-8", "replace"))
    begin = text.find("HB_CMD_BEGIN")
    end = text.find("HB_CMD_END", begin + 1) if begin >= 0 else -1
    if begin < 0:
        print(tail(log_path, 60), file=sys.stderr)
        die(f"command did not run (see {log_path})")
    body_start = text.find("\n", begin)
    body = text[body_start + 1:end if end >= 0 else len(text)]
    sys.stdout.write(body)
    if not body.endswith("\n"):
        sys.stdout.write("\n")
    m = re.search(r"HB_CMD_RC (\d+)", text)
    rc = int(m.group(1)) if m else 1
    print(f"rc={rc}")
    print(f"log: {log_path}")
    if rc != 0:
        raise SystemExit(rc)

def cmd_stop(args):
    data_dir = args.data_dir
    state = load_state_any(data_dir, args.kernel)
    pid = state.get("pid")
    qmp = state.get("qmp_socket")
    if qmp and Path(qmp).exists():
        try:
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s.settimeout(2)
            s.connect(qmp)
            buf = b""
            deadline = time.time() + 2
            while b"\"QMP\"" not in buf and time.time() < deadline:
                data = s.recv(4096)
                if not data:
                    break
                buf += data
            s.sendall(b'{"execute":"qmp_capabilities"}\n')
            time.sleep(0.1)
            s.sendall(b'{"execute":"quit"}\n')
            s.close()
        except OSError:
            pass
    if pid and pid_alive(pid):
        deadline = time.time() + 5
        while time.time() < deadline and pid_alive(pid):
            time.sleep(0.1)
    if pid and pid_alive(pid):
        try:
            os.kill(int(pid), 15)
        except OSError:
            pass
        deadline = time.time() + 2
        while time.time() < deadline and pid_alive(pid):
            time.sleep(0.1)
    if pid and pid_alive(pid):
        try:
            os.kill(int(pid), 9)
        except OSError:
            pass
    cleanup_state_files(state)
    print(f"stopped {args.kernel}")


class QgaClient:
    def __init__(self, path):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(30)
        self.sock.connect(path)
        self.buf = b""
        self.next_id = 1
        self.sync()

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass

    def read_line(self):
        while b"\n" not in self.buf:
            data = self.sock.recv(65536)
            if not data:
                raise RuntimeError("guest agent closed connection")
            self.buf += data
        line, self.buf = self.buf.split(b"\n", 1)
        return line

    def read_msg(self):
        while True:
            line = self.read_line().lstrip(b"\xff").strip()
            if not line:
                continue
            try:
                return json.loads(line.decode("utf-8"))
            except ValueError:
                continue

    def sync(self):
        i = self.next_id
        self.next_id += 1
        req = {"execute": "guest-sync-delimited", "arguments": {"id": i}}
        self.sock.sendall(json.dumps(req).encode() + b"\n")
        deadline = time.time() + 10
        while time.time() < deadline:
            msg = self.read_msg()
            if msg.get("id") == i or msg.get("return") == i:
                return
        raise RuntimeError("guest agent sync timeout")

    def command(self, name, arguments=None):
        i = self.next_id
        self.next_id += 1
        req = {"execute": name, "arguments": arguments or {}, "id": i}
        self.sock.sendall(json.dumps(req).encode() + b"\n")
        deadline = time.time() + 30
        while time.time() < deadline:
            msg = self.read_msg()
            if msg.get("id") != i:
                continue
            if "error" in msg:
                raise RuntimeError(msg["error"].get("desc", str(msg["error"])))
            return msg.get("return")
        raise RuntimeError(f"guest agent command {name} timed out")


def qga_exec(client, cmd, timeout):
    r = client.command("guest-exec", {
        "path": "/bin/sh", "arg": ["-c", cmd],
        "capture-output": True,
    })
    pid = r["pid"]
    deadline = time.time() + timeout
    while True:
        st = client.command("guest-exec-status", {"pid": pid})
        if st.get("exited"):
            break
        if time.time() > deadline:
            die(f"guest-exec timed out after {timeout}s")
        time.sleep(0.1)
    out = base64.b64decode(st.get("out-data", "") or "").decode(
        "utf-8", "replace")
    err = base64.b64decode(st.get("err-data", "") or "").decode(
        "utf-8", "replace")
    code = st.get("exitcode", 0)
    return out, err, code


def qga_get(client, remote, local):
    handle = client.command("guest-file-open", {
        "path": remote, "mode": "r"})
    try:
        out = open(local, "wb")
        try:
            while True:
                r = client.command("guest-file-read", {
                    "handle": handle, "count": 65536})
                count = r.get("count", 0)
                buf = r.get("buf-b64", "") or r.get("buf", "")
                if count <= 0:
                    break
                out.write(base64.b64decode(buf))
                if r.get("eof"):
                    break
        finally:
            out.close()
    finally:
        client.command("guest-file-close", {"handle": handle})


def qga_put(client, local, remote):
    handle = client.command("guest-file-open", {
        "path": remote, "mode": "w"})
    try:
        with open(local, "rb") as f:
            while True:
                chunk = f.read(32768)
                if not chunk:
                    break
                client.command("guest-file-write", {
                    "handle": handle,
                    "buf-b64": base64.b64encode(chunk).decode(),
                })
    finally:
        client.command("guest-file-close", {"handle": handle})


def cmd_qga(args):
    data_dir = args.data_dir
    state = load_state_any(data_dir, args.kernel)
    if state.get("qga_available") is False:
        die(f"guest agent is unavailable for {args.kernel} "
            f"(arch={state.get('arch') or 'unknown'}): qemu-guest-agent "
            f"runtime was skipped; run/test/shell work without QGA")
    sock = state.get("qga_socket")
    if not sock or not Path(sock).exists():
        die(f"guest agent socket missing for {args.kernel}; is it running?")
    client = QgaClient(sock)
    try:
        if args.qcmd == "exec":
            out, err, code = qga_exec(client, args.cmd, args.timeout)
            if out:
                sys.stdout.write(out)
            if err:
                sys.stderr.write(err)
            if code != 0:
                raise SystemExit(code)
        elif args.qcmd == "put":
            qga_put(client, args.local, args.remote)
            print(f"put {args.local} -> {args.remote}")
        elif args.qcmd == "get":
            qga_get(client, args.remote, args.local)
            print(f"got {args.remote} -> {args.local}")
        else:
            die(f"unknown qga action {args.qcmd}")
    finally:
        client.close()


def cmd_test(args):
    data_dir = args.data_dir
    recipe = select_recipe(args)
    test_spec = recipe.get("test")
    if not isinstance(test_spec, dict):
        fail(f"recipe '{recipe['name']}' does not define a test protocol; "
             f"use 'run --cmd' or add a \"test\" section to its "
             f"recipe.json")
    if test_spec.get("kind") != "payload":
        fail(f"recipe '{recipe['name']}' uses unsupported test.kind "
             f"{test_spec.get('kind')!r}; only 'payload' is supported")
    bind_choices = test_spec.get("bind_choices", [0])
    bind = getattr(args, "bind", None)
    if bind is None:
        bind = test_spec.get("default_bind", bind_choices[0])
    if bind not in bind_choices:
        fail(f"recipe '{recipe['name']}' requires --bind "
             f"{'|'.join(str(x) for x in bind_choices)}, got {bind}")
    mode = getattr(args, "mode", None) or test_spec.get("default_mode")
    test_spec, mode_spec = recipe_test_mode_spec(recipe, mode)

    kref = resolve_kernel(data_dir, args.kernel)
    km = kref.manifest
    arch = _kernel_arch(km)
    preflight_qemu(arch)
    cfg = read_kconfig(km)
    for sym in mode_spec.get("config") or []:
        if cfg.get(sym) != "y":
            die(f"{args.kernel} is built without {sym}; "
                f"{mode}= has no effect")
    label_dir = resolve_build_dir(data_dir, kref, args.label,
                                  recipe=recipe)
    entries = label_module_entries(label_dir, recipe)
    missing = [e["file"] for e in entries if e.get("path") is None]
    if not entries or missing:
        detail = f" (missing: {', '.join(missing)})" if missing else ""
        die(f"no built modules at {label_dir / 'modules'} for recipe "
            f"'{recipe['name']}'{detail}; run build first")
    boot_image, image_meta = kernel_boot_image(data_dir, km, arch)
    timeout = effective_qemu_timeout(arch, "test", args.timeout)

    payload_src = resolve_test_payload(
        getattr(args, "test_payload", None), required=True)
    payload_bin = build_test_payload(data_dir, arch, payload_src)
    extra_modules = getattr(args, "guest_module", None)
    module_root = None
    if extra_modules:
        module_root = ensure_boot_modules(data_dir, km,
                                          extra_modules=extra_modules)
    initramfs = label_dir / "initramfs.cpio.gz"
    overlays = make_guest_overlays(data_dir, "test", label_dir, arch=arch,
                                   recipe=recipe, payload=payload_bin)
    build_guest_initramfs(data_dir, initramfs,
                          label_dir / "initramfs.stamp", "test",
                          overlays, module_root=module_root, arch=arch)

    all_cpus = set(range(args.cpus))
    if not mode_spec.get("isolate", True):
        isolated = set()
    else:
        if args.isolate:
            isolated = parse_cpulist(args.isolate)
        else:
            if args.cpus < 4:
                die("--cpus must be >= 4 for default isolation 2..N-1")
            isolated = set(range(2, args.cpus))
        if not isolated <= all_cpus:
            die(f"isolated CPUs {format_cpulist(isolated)} not in 0-"
                f"{args.cpus - 1}")
    expect = all_cpus - isolated
    if not expect:
        die("expected housekeeping CPU set is empty")

    console = qemu_console_spec(arch)
    items = recipe_test_cmdline_items(
        recipe, mode, bind, format_cpulist(expect),
        format_cpulist(isolated), args.cpus, args.loglevel)
    append = (f"console={console} rdinit=/init panic=-1 "
              f"loglevel={args.loglevel} " + " ".join(items))
    if args.append:
        append += " " + " ".join(args.append)

    cmd = [
        *qemu_arch_args(arch),
        "-smp", str(args.cpus), "-m", str(args.memory),
        *qemu_numa_args(args.cpus, args.memory, args.numa),
        "-kernel", boot_image, "-initrd", str(initramfs),
        "-append", append, "-display", "none",
        "-serial", "stdio", "-monitor", "none", "-no-reboot",
        "-nic", "none",
    ]
    logs = data_dir / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    log_path = logs / (
        f"{args.kernel}-{args.label}-{mode}-bind{bind}"
        f"{qemu_log_suffix(args)}.log")
    print(f"booting {args.kernel} mode={mode} bind={bind} "
          f"arch={arch} ...", file=sys.stderr)
    try:
        p = subprocess.run(cmd, capture_output=True, timeout=timeout)
        raw = p.stdout + p.stderr
    except subprocess.TimeoutExpired as e:
        raw = (e.stdout or b"") + (e.stderr or b"")
        log_path.write_bytes(raw)
        print(f"TIMEOUT after {timeout}s; log: {log_path}",
              file=sys.stderr)
        print(tail(log_path, 40), file=sys.stderr)
        raise SystemExit(1)
    log_path.write_bytes(raw)
    text = strip_serial_kernel_log(raw.decode("utf-8", "replace"))
    parsed = parse_recipe_test_output(recipe, text)
    parse_cfg = test_spec["parse"]
    kernel_line = parsed["kernel_line"]
    result_line = parsed["result_line"]
    threads = parsed["threads"]
    masks = parsed["masks"]
    masks_str = ", ".join(f"{k}:{v}" for k, v in sorted(masks.items()))
    actual = parsed["actual"]
    matched = actual.lower() == args.expect

    if kernel_line:
        print(f"kernel: {kernel_line[len(parse_cfg['kernel_prefix']):]}")
    else:
        print("")
    print(f"mode: {mode} bind={bind} "
          f"isolated={format_cpulist(isolated) or '-'} "
          f"expect={format_cpulist(expect)}")
    print(f"threads: {len(threads)} masks: {masks_str or '-'}")
    print(result_line or parse_cfg.get("result_missing") or
          (parse_cfg["result_prefix"] + "missing"))
    print(f"expectation: {args.expect.upper()} -> "
          f"{'OK' if matched else 'MISMATCH'}")
    print(f"log: {log_path}")

    if not result_line:
        print(tail(log_path, 40), file=sys.stderr)
        raise SystemExit(1)
    if not matched:
        print(tail(log_path, 40), file=sys.stderr)
        raise SystemExit(1)


def cmd_recipe_list(args):
    names = list_recipe_names()
    if not names:
        fail(f"no recipes found under {recipes_root()}")
    print(f"{'NAME':20} {'BUILD':10} {'MODULES':7} DESCRIPTION")
    for name in names:
        recipe = load_recipe(name)
        kind = recipe["build"]["kind"]
        nmods = len(recipe.get("modules") or [])
        print(f"{name:20} {kind:10} {nmods:<7} "
              f"{recipe.get('description', '')}")


def cmd_recipe_validate(args):
    names = [args.name] if args.name else list_recipe_names()
    if not names:
        fail(f"no recipes found under {recipes_root()}")
    failed = 0
    for name in names:
        if _recipe_bad_name(name):
            print(f"invalid: {name}: invalid recipe name", file=sys.stderr)
            failed += 1
            continue
        rdir = recipes_root() / name
        manifest = rdir / "recipe.json"
        if not rdir.is_dir() or rdir.is_symlink():
            print(f"invalid: {name}: unknown recipe; expected {manifest}",
                  file=sys.stderr)
            failed += 1
            continue
        if not manifest.is_file():
            print(f"invalid: {name}: missing {manifest}", file=sys.stderr)
            failed += 1
            continue
        try:
            data = json.loads(manifest.read_text())
        except (OSError, ValueError) as e:
            print(f"invalid: {name}: invalid JSON: {e}", file=sys.stderr)
            failed += 1
            continue
        errors = recipe_errors(data, rdir, expected_name=name)
        if errors:
            print(f"invalid: {name}: " + "; ".join(errors),
                  file=sys.stderr)
            failed += 1
            continue
        digest = recipe_manifest_hash(data, rdir)
        print(f"valid: {name} (hash {digest[:12]})")
    if failed:
        raise SystemExit(1)


def add_recipe_option(parser):
    parser.add_argument(
        "--recipe", metavar="NAME",
        help="recipe under recipes/ (default: KERNEL_HARNESS_RECIPE, then "
             "default_recipe in harness.local.json)")


def add_common(parser):
    parser.add_argument("--data-dir", type=Path, default=DEFAULT_DATA,
                        help=f"harness data directory (default {DEFAULT_DATA})")


def add_qemu_options(parser):
    parser.add_argument("--append", action="append", default=[],
                        metavar="ARGS",
                        help="extra kernel command-line args (repeatable)")
    parser.add_argument("--numa", type=int, default=0,
                        help="split CPUs/memory across N QEMU NUMA nodes")


def add_payload_option(parser):
    parser.add_argument("--test-payload", metavar="PATH",
                        help="external guest test payload source path; "
                             "overrides KERNEL_HARNESS_TEST_PAYLOAD and "
                             "harness.local.json")


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)

    pl = sub.add_parser("list", help="list available kernels")
    add_common(pl)
    pl.add_argument("--suite", action="append",
                    help="Debian suite (repeatable, compatibility)")
    pl.add_argument("--distro", action="append",
                    help="distribution (repeatable)")
    pl.add_argument("--release", action="append",
                    help="release/suite base (repeatable)")
    pl.add_argument("--stream", action="append",
                    help="stream: distro stream (default, backports, ga, hwe; "
                         "repeatable)")
    pl.add_argument("--arch", action="append",
                    help="architecture: amd64, arm64, riscv64, ppc64le, "
                         "s390x, armhf, i386 and aliases (repeatable)")
    pl.add_argument("--flavor", action="append", metavar="FLAVOR",
                    help="kernel flavor filter (repeatable; default: all "
                         "published flavors; e.g. generic, rt, cloud, "
                         "debug, lowlatency, unsigned, 16k)")
    pl.add_argument("--refresh", action="store_true",
                    help="refresh package indexes")
    pl.add_argument("--grep", help="filter kernel IDs/fields by regex")
    pl.set_defaults(func=cmd_list)

    pf = sub.add_parser("fetch", help="download and extract one kernel")
    add_common(pf)
    pf.add_argument("--id", help="canonical or legacy kernel ID")
    pf.add_argument("--suite", action="append",
                    help="restrict search / suite (Debian compatibility)")
    pf.add_argument("--distro", action="append", help="distribution")
    pf.add_argument("--release", action="append", help="release/suite base")
    pf.add_argument("--stream", action="append",
                    help="stream: distro stream (default, backports, ga, hwe)")
    pf.add_argument("--arch", action="append",
                    help="architecture: amd64, arm64, riscv64, ppc64le, "
                         "s390x, armhf, i386 and aliases (default amd64)")
    pf.add_argument("--flavor", metavar="FLAVOR",
                    help="kernel flavor (default: generic; e.g. rt, cloud, "
                         "debug, lowlatency, unsigned, 16k)")
    pf.add_argument("--latest", action="store_true",
                    help="pick latest kernel for the selected identity")
    pf.add_argument("--name", help="kernel suffix/token, e.g. 7.4")
    pf.add_argument("--refresh", action="store_true")
    pf.add_argument("--force", action="store_true")
    pf.add_argument("--keep-debs", "--keep-packages", dest="keep_debs",
                    action="store_true",
                    help="retain downloaded package files (DEBs/RPMs) in "
                         "cache/pkgs")
    pf.add_argument("--pin", action="store_true",
                    help="pin the fetched or reused extraction with a "
                         ".pinned marker")
    pf.add_argument("--pin-reason", metavar="TEXT",
                    help="optional reason recorded with --pin")
    pf.set_defaults(func=cmd_fetch)

    ppin = sub.add_parser("pin",
                          help="pin an extracted kernel (exempt from "
                               "replacement, prune and clean)")
    add_common(ppin)
    ppin.add_argument("kernel")
    ppin.add_argument("--reason", help="optional reason stored in .pinned")
    ppin.set_defaults(func=cmd_pin)

    pun = sub.add_parser("unpin", help="remove a kernel pin marker")
    add_common(pun)
    pun.add_argument("kernel")
    pun.set_defaults(func=cmd_unpin)

    pp = sub.add_parser(
        "prune",
        help="remove stale temp/partial files, expired/corrupt caches and "
             "older duplicate kernel extractions")
    add_common(pp)
    pp.add_argument("--distro", action="append",
                    help="limit prune to distribution (repeatable)")
    pp.add_argument("--release", action="append",
                    help="limit prune to release/series (repeatable)")
    pp.add_argument("--stream", action="append",
                    help="limit prune to stream (repeatable)")
    pp.add_argument("--arch", action="append",
                    help="limit prune to architecture (canonical or alias, "
                         "repeatable)")
    pp.add_argument("--flavor", action="append",
                    help="limit prune to kernel flavor (repeatable; missing "
                         "flavor metadata is treated as generic)")
    pp.add_argument("--dry-run", action="store_true",
                    help="report removals without deleting anything")
    pp.add_argument("--stale-age", type=float, default=PRUNE_STALE_AGE,
                    help=f"minimum age in seconds for temp/partial cleanup "
                         f"(default {PRUNE_STALE_AGE})")
    pp.add_argument("--unpublished", action="store_true",
                    help="also remove unpinned extracted kernels whose "
                         "identity is no longer published by its source")
    pp.add_argument("--offline", action="store_true",
                    help="with --unpublished: use only cached indexes, "
                         "never network; missing caches skip removals")
    pp.add_argument("--include-pinned", action="store_true",
                    help="allow pruning pinned extractions (default: "
                         "pinned kernels are preserved)")
    pp.add_argument("--refresh", action="store_true",
                    help="with --unpublished (online): bypass index TTL")
    pp.set_defaults(func=cmd_prune)

    pc = sub.add_parser(
        "clean",
        help="delete selected runtime data categories safely "
             "(logs/builds/kernels/packages/images/indexes/temp/userland/"
             "run/share/ssh/all)")
    add_common(pc)
    pc.add_argument("scope", choices=CLEAN_SCOPES,
                    help="runtime category to clean")
    pc.add_argument("--dry-run", action="store_true",
                    help="report planned removals/skips without deleting")
    pc.add_argument("--yes", "-y", action="store_true",
                    help="confirm deletion without prompting (required for "
                         "clean all)")
    pc.add_argument("--include-pinned", action="store_true",
                    help="also remove pinned kernels (kernels/all)")
    pc.add_argument("--include-ssh-keys", action="store_true",
                    help="also remove cache/ssh keys in clean all (clean ssh "
                         "already removes them)")
    pc.add_argument("--distro", action="append",
                    help="limit entries by distribution (repeatable)")
    pc.add_argument("--release", action="append",
                    help="limit entries by release/suite base (repeatable)")
    pc.add_argument("--stream", action="append",
                    help="limit entries by stream (repeatable)")
    pc.add_argument("--flavor", action="append",
                    help="limit entries by manifest flavor metadata if "
                         "present (case-insensitive; missing flavor is "
                         "treated as generic; repeatable)")
    pc.add_argument("--arch", action="append",
                    help="limit entries by architecture (canonical or alias, "
                         "repeatable)")
    pc.add_argument("--kernel", action="append", metavar="ID",
                    help="limit logs/builds/kernels/run to a canonical, "
                         "legacy or custom kernel ID (repeatable; aliases "
                         "match)")
    pc.add_argument("--label", action="append",
                    help="limit logs/builds/userland to a build/export "
                         "label (repeatable)")
    pc.add_argument("--older-than", metavar="DURATION", default=None,
                    help="only remove entries whose own mtime is older than "
                         "DURATION (seconds or s/m/h/d/w suffix, e.g. 7d)")
    pc.set_defaults(func=cmd_clean)

    prec = sub.add_parser(
        "recipe", help="list or validate drop-in recipes under recipes/")
    add_common(prec)
    rsub = prec.add_subparsers(dest="recipe_cmd", required=True)
    rl = rsub.add_parser("list", help="list available recipes")
    add_common(rl)
    rl.set_defaults(func=cmd_recipe_list)
    rv = rsub.add_parser("validate", help="validate recipe manifests")
    add_common(rv)
    rv.add_argument("name", nargs="?", help="recipe name (default: all)")
    rv.set_defaults(func=cmd_recipe_validate)

    pb = sub.add_parser("build", help="build recipe modules for a kernel")
    add_common(pb)
    add_recipe_option(pb)
    pb.add_argument("kernel")
    pb.add_argument("--label", default="patched")
    pb.add_argument("--src", help="source tree (default: cwd, then "
                                   "source_repo in harness.local.json)")
    pb.add_argument("--ref", default="HEAD")
    pb.add_argument("--worktree-diff", action="store_true",
                    help="apply tracked working-tree diff to the exported tree")
    pb.add_argument("--no-debug", action="store_true")
    pb.add_argument("--jobs", type=int)
    pb.add_argument("--keep-build", action="store_true")
    pb.add_argument("--force", action="store_true")
    pb.set_defaults(func=cmd_build)

    pt = sub.add_parser("test",
                        help="boot kernel in QEMU and run recipe test")
    add_common(pt)
    add_recipe_option(pt)
    pt.add_argument("kernel")
    pt.add_argument("--label", default="patched")
    pt.add_argument("--bind", type=int, default=None,
                    help="bind value passed to the recipe test payload "
                         "(default: recipe default)")
    pt.add_argument("--mode", metavar="MODE", default=None,
                    help="test mode declared by the recipe (default: recipe "
                         "default mode)")
    pt.add_argument("--cpus", type=int, default=4)
    pt.add_argument("--isolate", help="isolated CPU list (default 2..N-1)")
    pt.add_argument("--memory", type=int, default=1024)
    pt.add_argument("--timeout", type=int, default=None,
                    help="QEMU timeout in seconds (default from the arch "
                         "profile: 60 amd64, 180 i386, 300 other TCG)")
    pt.add_argument("--guest-module", action="append", default=[],
                    metavar="MODULE",
                    help="extra guest module to include with its closure "
                         "(repeatable; e.g. loop, ext4)")
    pt.add_argument("--loglevel", type=int, default=3)
    pt.add_argument("--expect", choices=("pass", "fail"), default="pass")
    add_payload_option(pt)
    add_qemu_options(pt)
    pt.set_defaults(func=cmd_test)

    pu = sub.add_parser("userland",
                        help="build/export recipe userland into the cache")
    add_common(pu)
    add_recipe_option(pu)
    pu.add_argument("label", nargs="?", default="patched")
    pu.add_argument("--src", help="source tree (default: cwd, then "
                                   "source_repo in harness.local.json)")
    pu.add_argument("--ref", default="HEAD")
    pu.add_argument("--worktree-diff", action="store_true",
                    help="apply tracked working-tree diff to the exported tree")
    pu.add_argument("--no-debug", action="store_true")
    pu.add_argument("--jobs", type=int)
    pu.add_argument("--keep-build", action="store_true")
    pu.add_argument("--force", action="store_true")
    pu.set_defaults(func=cmd_userland)

    ps = sub.add_parser("shell", help="boot a guest shell (serial or SSH)")
    add_common(ps)
    add_recipe_option(ps)
    ps.add_argument("kernel")
    ps.add_argument("--label", default="patched")
    ps.add_argument("--userland", help="userland export label to share")
    ps.add_argument("--share", type=Path, help="host directory for 9p share")
    ps.add_argument("--detach", action="store_true",
                    help="run detached and wait for SSH")
    ps.add_argument("--ssh-port", type=int, default=0,
                    help="fixed loopback port for SSH (default auto)")
    ps.add_argument("--cpus", type=int, default=4)
    ps.add_argument("--memory", type=int, default=1024)
    ps.add_argument("--timeout", type=int, default=None,
                    help="guest readiness timeout in seconds (default "
                         "from the arch profile: 60 amd64, 180 i386, 300 TCG)")
    ps.add_argument("--guest-module", action="append", default=[],
                    metavar="MODULE",
                    help="extra guest module to include with its closure "
                         "(repeatable; e.g. loop, ext4)")
    ps.add_argument("--loglevel", type=int, default=3)
    add_payload_option(ps)
    add_qemu_options(ps)
    ps.set_defaults(func=cmd_shell)

    pr = sub.add_parser("run", help="run a command in a guest and poweroff")
    add_common(pr)
    add_recipe_option(pr)
    pr.add_argument("kernel")
    pr.add_argument("--cmd", required=True,
                    help="shell command/script to run in the guest")
    pr.add_argument("--label", default="patched")
    pr.add_argument("--userland", help="userland export label to share")
    pr.add_argument("--share", type=Path, help="host directory for 9p share")
    pr.add_argument("--cpus", type=int, default=4)
    pr.add_argument("--memory", type=int, default=1024)
    pr.add_argument("--timeout", type=int, default=None,
                    help="QEMU timeout in seconds (default from the arch "
                         "profile: 120 amd64, 300 i386, 480 other TCG)")
    pr.add_argument("--guest-module", action="append", default=[],
                    metavar="MODULE",
                    help="extra guest module to include with its closure "
                         "(repeatable; e.g. loop, ext4)")
    pr.add_argument("--loglevel", type=int, default=3)
    add_payload_option(pr)
    add_qemu_options(pr)
    pr.set_defaults(func=cmd_run)

    pq = sub.add_parser("qga",
                        help="drive guest agent exec/file read-write")
    add_common(pq)
    pq.add_argument("kernel")
    qsub = pq.add_subparsers(dest="qcmd", required=True)
    qe = qsub.add_parser("exec")
    qe.add_argument("--cmd", required=True)
    qe.add_argument("--timeout", type=float, default=30)
    qp = qsub.add_parser("put")
    qp.add_argument("local")
    qp.add_argument("remote")
    qg = qsub.add_parser("get")
    qg.add_argument("remote")
    qg.add_argument("local")
    pq.set_defaults(func=cmd_qga)

    pst = sub.add_parser("stop", help="stop a detached guest shell")
    add_common(pst)
    pst.add_argument("kernel")
    pst.set_defaults(func=cmd_stop)

    args = ap.parse_args()
    args.data_dir = args.data_dir.resolve()
    try:
        args.func(args)
    except HarnessError as e:
        die(str(e))


if __name__ == "__main__":
    main()
