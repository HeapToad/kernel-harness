#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Fixture tests for kernel flavors, flavor identities and adapters."""

import hashlib
import importlib.util
import json
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.dont_write_bytecode = True

REPO = Path(__file__).resolve().parents[1]
HARNESS = REPO / "kernel-harness.py"


def load_harness_module():
    spec = importlib.util.spec_from_file_location(
        "kh_flavors_tested", HARNESS)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def elf_module_bytes(arch="amd64"):
    machine = 62 if arch == "amd64" else 183
    hdr = bytearray(64)
    hdr[0:4] = b"\x7fELF"
    hdr[4] = 2
    hdr[5] = 1
    hdr[6] = 1
    struct.pack_into("<H", hdr, 16, 1)
    struct.pack_into("<H", hdr, 18, machine)
    struct.pack_into("<I", hdr, 20, 1)
    struct.pack_into("<H", hdr, 52, 64)
    struct.pack_into("<H", hdr, 58, 64)
    return bytes(hdr)


def deb(name, version, arch="amd64", depends="", size=4096):
    return {
        "Package": name,
        "Version": version,
        "Architecture": arch,
        "Filename": f"pool/main/l/linux/{name}_{version}_{arch}.deb",
        "Size": str(size),
        "SHA256": hashlib.sha256(f"{name}{version}".encode()).hexdigest(),
        "Depends": depends,
    }


class FlavorTestBase(unittest.TestCase):
    def setUp(self):
        self.mod = load_harness_module()
        self.tmp = Path(tempfile.mkdtemp(prefix="kh-flavors-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.data = self.tmp / "data"
        self.data.mkdir()

    def write(self, path, data="x", mode=None):
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(data, str):
            path.write_text(data)
        else:
            path.write_bytes(data)
        if mode is not None:
            path.chmod(mode)
        return path

    def clean_env(self):
        env = os.environ.copy()
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env.pop("KERNEL_HARNESS_DIR", None)
        for key in ("RHEL_REPO_URL", "RHEL_REPOS", "RHEL_USER",
                    "RHEL_PASSWORD", "RHEL_GPG_KEYRING",
                    "KERNEL_HARNESS_RECIPE"):
            env.pop(key, None)
        return env

    def run_kh(self, *args, data_dir=None, timeout=60):
        cmd = [sys.executable, "-B", str(HARNESS)]
        cmd.extend(str(a) for a in args)
        cmd.extend(["--data-dir", str(data_dir or self.data)])
        return subprocess.run(
            cmd, text=True, capture_output=True, env=self.clean_env(),
            cwd=str(self.tmp), timeout=timeout)

    def out(self, proc):
        return proc.stdout + proc.stderr

    def write_index(self, distro, release, stream, arch, packages,
                    distro_meta=None):
        suite = (release if distro == "debian" and stream == "default"
                 else (f"{release}-{stream}" if distro != "debian"
                       else f"{release}-{stream}"))
        if distro in ("almalinux", "rocky", "rhel", "fedora"):
            suite = f"{release}-{stream}"
        path = (self.data / "cache" / "index" / distro / release / arch /
                f"{stream}.json")
        obj = {
            "schema": 1, "distro": distro, "release": release,
            "stream": stream, "arch": arch, "suite": suite,
            "fetched": int(time.time()),
            "source": {"type": "fixture"},
            "packages": packages,
        }
        if distro_meta:
            obj.update(distro_meta)
        self.write(path, json.dumps(obj, indent=2))
        return path

    def make_kernel(self, id_name, distro="debian", release="trixie",
                    stream="default", flavor="generic", arch="amd64",
                    suffix="6.12.117+deb13", canonical=None,
                    pinned=False, extra=None):
        kdir = self.data / "kernels" / id_name
        manifest = {
            "schema": 2,
            "id": id_name,
            "canonical_id": canonical or id_name,
            "legacy_ids": [],
            "distro": distro,
            "release": release,
            "stream": stream,
            "flavor": flavor,
            "arch": arch,
            "distro_arch": arch,
            "identity": [distro, release, stream, flavor, arch],
            "suite": (release if stream == "default"
                      else f"{release}-{stream}"),
            "suffix": suffix,
            "version": "6.12.117-1",
            "vmlinuz": str(kdir / "vmlinuz"),
            "root": str(kdir / "root"),
            "linux_src": str(kdir / "root/usr/src/linux-headers"),
            "linux_obj": str(kdir / "root/usr/src/linux-headers"),
            "packages": [],
            "fixed_files": 0,
            "fetched": int(time.time()),
        }
        if extra:
            manifest.update(extra)
        self.write(kdir / "manifest.json", json.dumps(manifest, indent=2))
        if pinned:
            self.write(kdir / ".pinned", json.dumps({
                "schema": 1, "pinned": True,
                "pinned_at": int(time.time())}))
        return kdir

    # -- Debian fixtures ---------------------------------------------------

    def debian_packages(self):
        v = "6.12.117+deb13"
        ver = "6.12.117-1"
        pk = {}

        def add(name, arch="amd64", depends="", version=ver):
            pk[name] = deb(name, version, arch=arch, depends=depends)

        add(f"linux-kbuild-{v}", depends="libc6")
        for build, arch in (("", "amd64"), ("", "arm64")):
            tag = f"-{arch}"
            add(f"linux-headers-{v}-common", arch="all")
            headers = f"linux-headers-{v}{tag}"
            add(headers, arch=arch,
                depends=f"linux-headers-{v}-common (= {ver}), "
                        f"linux-kbuild-{v}, gcc-14")
            image = f"linux-image-{v}{tag}"
            add(image, arch=arch, depends="kmod, initramfs-tools")
            if arch == "amd64":
                add(f"{image}-unsigned", arch=arch)
                add(f"{image}-dbg", arch=arch)
        # Cloud variant (amd64/arm64)
        add(f"linux-headers-{v}-cloud-amd64",
            depends=f"linux-headers-{v}-common, linux-kbuild-{v}")
        add(f"linux-image-{v}-cloud-amd64",
            depends="linux-modules-6.12.117+deb13-cloud-amd64")
        add(f"linux-modules-{v}-cloud-amd64")
        add(f"linux-headers-{v}-cloud-arm64",
            depends=f"linux-headers-{v}-common, linux-kbuild-{v}")
        add(f"linux-image-{v}-cloud-arm64")
        # RT variant with common-rt
        add(f"linux-headers-{v}-common-rt", arch="all")
        add(f"linux-headers-{v}-rt-amd64",
            depends=f"linux-headers-{v}-common-rt (= {ver}), "
                    f"linux-kbuild-{v}")
        add(f"linux-image-{v}-rt-amd64",
            depends=f"linux-modules-{v}-rt-amd64")
        add(f"linux-modules-{v}-rt-amd64")
        add(f"linux-image-{v}-rt-amd64-dbg")
        add(f"linux-headers-{v}-rt-arm64",
            depends=f"linux-headers-{v}-common-rt (= {ver}), "
                    f"linux-kbuild-{v}")
        add(f"linux-image-{v}-rt-arm64")
        # arm64 16k variant
        add(f"linux-headers-{v}-arm64-16k",
            depends=f"linux-headers-{v}-common (= {ver}), "
                    f"linux-kbuild-{v}")
        add(f"linux-image-{v}-arm64-16k")
        return pk

    # -- Ubuntu fixtures ---------------------------------------------------

    @staticmethod
    def ubu(name, version, arch="amd64", depends="",
            pockets=("updates",)):
        rec = deb(name, version, arch=arch, depends=depends)
        rec["_pockets"] = list(pockets)
        return rec

    def ubuntu_packages(self):
        pk = {}
        v = "6.8.0-163.163"

        def add(name, depends="", version=v, arch="amd64", pockets=("updates",)):
            pk[name] = self.ubu(name, version, arch=arch, depends=depends,
                                pockets=pockets)

        def family(token, base, version, tag=None, common=None,
                   pockets=("updates",)):
            concrete = tag or token
            kr = f"{base}-{concrete}"
            img = f"linux-image-{kr}"
            hdr = f"linux-headers-{kr}"
            mod = f"linux-modules-{kr}"
            common_name = common or f"linux-headers-{base}"
            add(img, depends=f"kmod, linux-base (>= 4), {mod}",
                version=version, pockets=pockets)
            add(f"linux-image-unsigned-{kr}",
                depends=f"kmod, linux-base (>= 4), {mod}",
                version=version, pockets=pockets)
            add(hdr, depends=f"{common_name}, libc6 (>= 2.38)",
                version=version, pockets=pockets)
            add(common_name, version=version, arch="all", pockets=pockets)
            add(mod, version=version, pockets=pockets)
            add(f"linux-image-{token}",
                depends=f"{img}, linux-firmware",
                version=version, pockets=pockets)
            add(f"linux-headers-{token}",
                depends=f"{hdr}", version=version, pockets=pockets)
            return kr, img, hdr, mod, common_name

        kr, img, hdr, mod, common = family("generic", "6.8.0-163", v)
        pk["linux-base"] = self.ubu("linux-base", "4.5ubuntu9+24.04.2")
        # HWE generic meta used by release-scoped oem/edge tests.
        add("linux-image-generic-hwe-24.04", depends=img,
            version="7.0.0-56.56~24.04.1", pockets=("updates",))
        add("linux-headers-generic-hwe-24.04", depends=hdr,
            version="7.0.0-56.56~24.04.1", pockets=("updates",))
        # lowlatency
        family("lowlatency", "6.8.0-163", "6.8.0-163.163.1",
               common="linux-lowlatency-headers-6.8.0-163")
        # realtime (Ubuntu package flavor name is realtime; alias rt)
        family("realtime", "7.3.0-10", "7.3.0-10.10.1",
               common="linux-realtime-headers-7.3.0-10")
        # vendor aws with series-prefixed common headers
        family("aws", "7.0.0-1021", "7.0.0-1021.22~24.04.1",
               common="linux-aws-7.0-headers-7.0.0-1021")
        # virtual/kvm alias chains
        add("linux-image-virtual", depends=img)
        add("linux-headers-virtual", depends="linux-headers-generic")
        add("linux-image-kvm", depends="linux-image-virtual")
        add("linux-headers-kvm", depends="linux-headers-virtual")
        # oem series meta resolves concrete oem; release-scoped meta points
        # at generic HWE and must not be chosen for flavor oem.
        family("oem-6.17", "6.17.0-1033", "6.17.0-1033.33",
               tag="oem", common="linux-oem-6.17-headers-6.17.0-1033")
        add("linux-image-oem-6.17", depends="linux-image-6.17.0-1033-oem",
            version="6.17.0-1033.33")
        add("linux-headers-oem-6.17",
            depends="linux-headers-6.17.0-1033-oem",
            version="6.17.0-1033.33")
        add("linux-image-oem-24.04",
            depends="linux-image-generic-hwe-24.04",
            version="7.0.0-56.56~24.04.1")
        # edge generic HWE concrete 7.0 series.
        ebase = "7.0.0-56.56~24.04.1"
        add("linux-image-7.0.0-56-generic",
            depends="kmod, linux-base (>= 4)",
            version=ebase)
        add("linux-headers-7.0.0-56-generic",
            depends="linux-headers-7.0.0-56, libc6",
            version=ebase)
        add("linux-headers-7.0.0-56", version=ebase, arch="all")
        add("linux-modules-7.0.0-56-generic", version=ebase)
        add("linux-image-generic-hwe-24.04-edge",
            depends="linux-image-7.0.0-56-generic",
            version=ebase)
        add("linux-headers-generic-hwe-24.04-edge",
            depends="linux-headers-7.0.0-56-generic",
            version=ebase)
        # azure-fde meta exists but no headers -> explicit missing headers.
        add("linux-image-azure-fde",
            depends="linux-image-7.0.0-1026-azure-fde")
        add("linux-image-7.0.0-1026-azure-fde", depends="kmod",
            version="7.0.0-1026.26~24.04.1")
        add("linux-headers-7.0.0-1026-azure-fde", depends="linux-headers-7.0.0-1026",
            version="7.0.0-1026.26~24.04.1")
        add("linux-headers-7.0.0-1026", arch="all",
            version="7.0.0-1026.26~24.04.1")
        add("linux-modules-7.0.0-1026-azure-fde",
            version="7.0.0-1026.26~24.04.1")
        # Also break azure-fde meta by pointing at package with headers?
        # Use gcp family without modules to test modules error.
        gkr, gimg, ghdr, gmod, gcommon = family(
            "gcp", "7.0.0-1022", "7.0.0-1022.24~24.04.1",
            common="linux-gcp-headers-7.0.0-1022")
        del pk[gmod]
        # A flavor whose meta resolves but headers meta is absent.
        add("linux-image-noheaders",
            depends="linux-image-8.0.0-1-noheaders",
            version="8.0.0-1.1")
        add("linux-image-8.0.0-1-noheaders", depends="kmod",
            version="8.0.0-1.1")
        add("linux-modules-8.0.0-1-noheaders", version="8.0.0-1.1")
        return pk

    def ubuntu_arm64_packages(self):
        v = "6.8.0-163.163"
        pk = {}
        base = "6.8.0-163"
        kr = f"{base}-generic-64k"
        common = f"linux-headers-{base}"
        for name, deps in (
                (f"linux-image-{kr}", f"kmod, linux-modules-{kr}"),
                (f"linux-headers-{kr}", f"{common}, libc6"),
                (common, ""),
                (f"linux-modules-{kr}", ""),
                ("linux-image-generic-64k", f"linux-image-{kr}"),
                ("linux-headers-generic-64k", f"linux-headers-{kr}")):
            pk[name] = self.ubu(name, v, arch="arm64", depends=deps)
        return pk

    # -- Fedora/RHEL fixtures ---------------------------------------------

    @staticmethod
    def rpm(name, ver="7.3.11", rel="200.fc44", arch="x86_64",
            provides=None, repo_kind="updates",
            repo_base="https://example.invalid/repo"):
        return {
            "Package": name,
            "Version": f"{ver}-{rel}",
            "Ver": ver,
            "Rel": rel,
            "Epoch": 0,
            "EVR": f"0:{ver}-{rel}",
            "Architecture": arch,
            "Filename": f"{name}-{ver}-{rel}.{arch}.rpm",
            "Size": "4096",
            "SHA256": hashlib.sha256(name.encode()).hexdigest(),
            "Provides": list(provides or []),
            "_repo_kind": repo_kind,
            "_repo_base": repo_base,
            "_repos": [repo_kind],
        }

    @staticmethod
    def uname_provides(ver, rel):
        return [{"name": "kernel-uname-r", "flags": "EQ", "epoch": "0",
                 "ver": ver, "rel": rel}]

    def add_rpm_family(self, pk, flavor, *, ver="7.3.11",
                       rel="200.fc44", arch="x86_64",
                       headers_ver=None, headers_rel=None,
                       repo_kind="updates", repo_base=None,
                       omit=()):
        prefix = {
            "generic": "kernel",
            "debug": "kernel-debug",
            "rt": "kernel-rt",
        }[flavor]
        core = f"{prefix}-core"
        if core not in omit:
            pk[core] = self.rpm(
                core, ver, rel, arch,
                provides=self.uname_provides(
                    ver, f"{rel}.{arch}" +
                    ("+debug" if flavor == "debug" else
                     "+rt" if flavor == "rt" else "")),
                repo_kind=repo_kind, repo_base=repo_base or
                "https://example.invalid/repo")
        names = {
            "devel": f"{prefix}-devel",
            "devel_matched": f"{prefix}-devel-matched",
            "modules_core": f"{prefix}-modules-core",
            "modules": f"{prefix}-modules",
            "modules_extra": f"{prefix}-modules-extra",
        }
        for key, name in names.items():
            if name in omit:
                continue
            if key == "devel_matched" and flavor == "rt":
                continue
            pk[name] = self.rpm(
                name, ver, rel, arch,
                provides=(self.uname_provides(
                    ver, f"{rel}.{arch}+rt") if key == "devel" else None),
                repo_kind=repo_kind, repo_base=repo_base or
                "https://example.invalid/repo")
        if "kernel-headers" not in omit:
            pk["kernel-headers"] = self.rpm(
                "kernel-headers", headers_ver or ver,
                headers_rel or rel, arch,
                repo_kind=repo_kind, repo_base=repo_base or
                "https://example.invalid/repo")

    # -- tests: identity/IDs ---------------------------------------------

    def test_identity_five_fields_legacy_normalization_and_ids(self):
        mod = self.mod
        ident = mod.Identity("debian", "trixie", "default", "rt", "amd64")
        self.assertEqual(ident.flavor, "rt")
        self.assertEqual(ident[3], "rt")
        self.assertEqual(
            mod.normalize_identity(["ubuntu", "24.04", "ga", "amd64"]),
            mod.Identity("ubuntu", "24.04", "ga", "generic", "amd64"))
        self.assertEqual(
            mod.normalize_identity(["ubuntu", "24.04", "ga",
                                    "lowlatency", "amd64"]).flavor,
            "lowlatency")
        self.assertEqual(
            mod.canonical_kernel_id(
                "debian", "trixie", "default", "rt", "amd64",
                "6.12.117+deb13-rt"),
            "debian-trixie-default-rt-amd64-6.12.117+deb13-rt")
        self.assertEqual(
            mod.legacy_canonical_kernel_id(
                "debian", "trixie", "default", "amd64",
                "6.12.117+deb13"),
            "debian-trixie-default-amd64-6.12.117+deb13")

        # Legacy schema 1 manifest (no identity/canonical) resolves via old
        # directory ID and old canonical ID while computing new canonical.
        legacy = self.make_kernel("bookworm-6.1.0-50", release="bookworm",
                                  suffix="6.1.0-50", extra=None)
        raw = json.loads((legacy / "manifest.json").read_text())
        for key in ("schema", "canonical_id", "legacy_ids", "identity",
                    "flavor", "distro", "release", "stream", "arch",
                    "distro_arch"):
            raw.pop(key, None)
        raw["suite"] = "bookworm"
        self.write(legacy / "manifest.json", json.dumps(raw))
        km = mod._load_manifest_file(legacy)
        self.assertEqual(km["flavor"], "generic")
        self.assertEqual(km["identity"],
                         ["debian", "bookworm", "default", "generic",
                          "amd64"])
        self.assertEqual(
            km["canonical_id"],
            "debian-bookworm-default-generic-amd64-6.1.0-50")
        self.assertIn("bookworm-6.1.0-50", km["legacy_ids"])
        self.assertIn("debian-bookworm-default-amd64-6.1.0-50",
                      km["legacy_ids"])
        for alias in ("bookworm-6.1.0-50",
                      "debian-bookworm-default-amd64-6.1.0-50",
                      "debian-bookworm-default-generic-amd64-6.1.0-50"):
            self.assertEqual(mod.resolve_kernel(self.data, alias).dir,
                             legacy)

        # Old 4-element schema 2 manifest with old canonical ID and flavor
        # field misrecorded as suffix (legacy Debian behavior) -> generic.
        old2 = self.make_kernel(
            "debian-trixie-default-amd64-6.11.0-1",
            release="trixie", suffix="6.11.0-1",
            canonical="debian-trixie-default-amd64-6.11.0-1")
        raw2 = json.loads((old2 / "manifest.json").read_text())
        raw2["identity"] = ["debian", "trixie", "default", "amd64"]
        raw2["flavor"] = "6.11.0-1"
        self.write(old2 / "manifest.json", json.dumps(raw2))
        km2 = mod._load_manifest_file(old2)
        self.assertEqual(km2["flavor"], "generic")
        self.assertEqual(
            km2["canonical_id"],
            "debian-trixie-default-generic-amd64-6.11.0-1")
        self.assertIn("debian-trixie-default-amd64-6.11.0-1",
                      km2["legacy_ids"])

        # New 5-field manifest keeps its flavor and new canonical ID.
        new_k = self.make_kernel(
            "debian-trixie-default-rt-amd64-6.12.1-rt",
            flavor="rt", suffix="6.12.1-rt", canonical=None)
        km3 = mod._load_manifest_file(new_k)
        self.assertEqual(km3["flavor"], "rt")
        self.assertEqual(
            km3["canonical_id"],
            "debian-trixie-default-rt-amd64-6.12.1-rt")

        # Custom manifest stays custom without canonical ID.
        custom = self.make_kernel("custom-7.4-rc6", extra={})
        rawc = json.loads((custom / "manifest.json").read_text())
        rawc["suite"] = "custom"
        rawc.pop("distro", None)
        self.write(custom / "manifest.json", json.dumps(rawc))
        kmc = mod._load_manifest_file(custom)
        self.assertEqual(kmc["distro"], "custom")
        self.assertEqual(kmc["flavor"], "generic")
        self.assertIsNone(kmc["canonical_id"])
        self.assertEqual(mod.resolve_kernel(self.data, "custom-7.4-rc6").id,
                         "custom-7.4-rc6")

        self.assertEqual(
            mod.parse_canonical_kernel_id(
                "debian", "debian-trixie-default-cloud-unsigned-amd64-v"),
            ("trixie", "default", "cloud-unsigned", "amd64", "v"))
        self.assertEqual(
            mod.parse_canonical_kernel_id(
                "ubuntu", "ubuntu-24.04-ga-amd64-6.8.0-163-generic"),
            ("24.04", "ga", "generic", "amd64", "6.8.0-163-generic"))

    # -- tests: Debian flavors -------------------------------------------

    def test_debian_flavor_candidates_resolution_and_errors(self):
        mod = self.mod
        adapter = mod.get_adapter("debian")
        pk = self.debian_packages()
        cands = adapter.candidates_for_suite("trixie", pk, "amd64")
        flavors = {c["flavor"] for c in cands}
        self.assertEqual(flavors,
                         {"generic", "cloud", "rt", "unsigned"})
        by_flavor = {c["flavor"]: c for c in cands}
        self.assertEqual(
            by_flavor["rt"]["id"],
            "debian-trixie-default-rt-amd64-6.12.117+deb13-rt")
        self.assertEqual(
            by_flavor["generic"]["legacy_ids"],
            sorted(["debian-trixie-default-amd64-6.12.117+deb13",
                    "trixie-6.12.117+deb13"]))
        self.assertEqual(by_flavor["unsigned"]["signing"], "unsigned")
        self.assertEqual(
            by_flavor["unsigned"]["image_pkg"],
            "linux-image-6.12.117+deb13-amd64-unsigned")
        self.assertEqual(by_flavor["rt"]["kernel_release_hint"],
                         "6.12.117+deb13-rt-amd64")
        self.assertNotIn("debug", flavors)

        selected, roles, module_info = adapter.resolve_packages(
            by_flavor["rt"], pk)
        self.assertIn(f"linux-headers-6.12.117+deb13-rt-amd64", selected)
        self.assertIn(f"linux-headers-6.12.117+deb13-common-rt", selected)
        self.assertEqual(
            roles[f"linux-headers-6.12.117+deb13-common-rt"],
            "headers_common")
        self.assertEqual(roles[f"linux-kbuild-6.12.117+deb13"], "kbuild")
        self.assertEqual(
            module_info["name"],
            "linux-modules-6.12.117+deb13-rt-amd64")

        # arm64 16k selector.
        arm = adapter.candidates_for_suite("trixie", pk, "arm64")
        arm_by = {c["flavor"]: c for c in arm}
        self.assertIn("16k", arm_by)
        self.assertEqual(arm_by["16k"]["id"],
                         "debian-trixie-default-16k-arm64-"
                         "6.12.117+deb13-16k")
        self.assertEqual(arm_by["16k"]["kernel_release_hint"],
                         "6.12.117+deb13-arm64-16k")
        selected16, roles16, _ = adapter.resolve_packages(
            arm_by["16k"], pk)
        self.assertIn("linux-headers-6.12.117+deb13-arm64-16k", selected16)
        self.assertEqual(
            roles16["linux-headers-6.12.117+deb13-common"],
            "headers_common")

        # Explicit unavailable/unsupported flavors produce actionable errors.
        with self.assertRaises(mod.HarnessError) as cm:
            adapter.candidates_for_suite("trixie", pk, "amd64",
                                         flavors=["debug"])
        self.assertIn("debug-symbol", str(cm.exception))
        self.assertIn("not a bootable kernel", str(cm.exception))
        with self.assertRaises(mod.HarnessError) as cm:
            adapter.candidates_for_suite("trixie", pk, "amd64",
                                         flavors=["16k"])
        self.assertIn("arm64-only", str(cm.exception))
        with self.assertRaises(mod.HarnessError) as cm:
            adapter.candidates_for_suite("trixie", pk, "amd64",
                                         flavors=["bogus"])
        self.assertIn("unsupported flavor 'bogus'", str(cm.exception))

        # Missing headers package is reported by resolution.
        pk_missing = dict(pk)
        del pk_missing["linux-headers-6.12.117+deb13-cloud-amd64"]
        cloud = next(c for c in adapter.candidates_for_suite(
            "trixie", pk_missing, "amd64", flavors=["cloud"]))
        with self.assertRaises(mod.HarnessError) as cm:
            adapter.resolve_packages(cloud, pk_missing)
        self.assertIn("missing headers package", str(cm.exception))

    def test_debian_split_packaging_and_unsigned_derivation(self):
        mod = self.mod
        adapter = mod.get_adapter("debian")
        v = "7.3.8+deb13"
        ver = "7.3.8-1~bpo13+1"
        pk = {}

        def add(name, depends="", arch="amd64"):
            pk[name] = deb(name, ver, arch=arch, depends=depends)

        add(f"linux-kbuild-{v}")
        add(f"linux-headers-{v}-common", arch="all")
        for build in ("rt", "cloud"):
            stem = f"{v}-{build}"
            add(f"linux-headers-{stem}-amd64",
                depends=f"linux-headers-{v}-common, linux-kbuild-{v}")
            add(f"linux-image-{stem}-amd64",
                depends=f"linux-base-{stem}-amd64, "
                        f"linux-binary-{stem}-amd64, "
                        f"linux-modules-{stem}-amd64")
            add(f"linux-base-{stem}-amd64")
            add(f"linux-binary-{stem}-amd64",
                depends=f"linux-base-{stem}-amd64")
            add(f"linux-binary-unsigned-{stem}-amd64",
                depends=f"linux-base-{stem}-amd64")
            add(f"linux-modules-{stem}-amd64")
        cands = adapter.candidates_for_suite("trixie-backports", pk,
                                             "amd64")
        by = {c["flavor"]: c for c in cands}
        self.assertEqual(set(by), {"rt", "rt-unsigned",
                                   "cloud", "cloud-unsigned"})
        self.assertEqual(by["rt"]["image_pkg"],
                         f"linux-binary-{v}-rt-amd64")
        self.assertEqual(by["rt-unsigned"]["image_pkg"],
                         f"linux-binary-unsigned-{v}-rt-amd64")
        self.assertEqual(by["rt-unsigned"]["signing"], "unsigned")
        self.assertEqual(by["rt"]["legacy_ids"], [])
        selected, roles, _ = adapter.resolve_packages(
            by["rt-unsigned"], pk)
        self.assertIn(f"linux-binary-unsigned-{v}-rt-amd64", selected)
        self.assertEqual(roles[f"linux-binary-unsigned-{v}-rt-amd64"],
                         "binary")
        self.assertNotIn(f"linux-binary-{v}-rt-amd64", selected)

    def test_fetch_candidate_context_default_and_explicit_flavor(self):
        mod = self.mod
        pk = self.debian_packages()
        self.write_index("debian", "trixie", "default", "amd64", pk)
        base = dict(
            suite=["trixie"], release=[], stream=["default"],
            arch=["amd64"], distro=["debian"], id=None, flavor=None,
            refresh=False, name=None, latest=False)
        cand, _pkgs, _meta, _adapter, _suites, _arches = \
            mod._candidate_context(SimpleNamespace(**base), self.data)
        self.assertEqual(cand["flavor"], "generic")
        args = dict(base, flavor="rt")
        cand, *_ = mod._candidate_context(SimpleNamespace(**args),
                                           self.data)
        self.assertEqual(cand["flavor"], "rt")
        self.assertEqual(cand["id"],
                         "debian-trixie-default-rt-amd64-"
                         "6.12.117+deb13-rt")
        args = dict(base, flavor="rt", id=cand["id"], suite=[], stream=[])
        cand2, *_ = mod._candidate_context(SimpleNamespace(**args),
                                            self.data)
        self.assertEqual(cand2["flavor"], "rt")
        # New canonical ID without --flavor infers flavor; legacy canonical
        # ID infers generic.
        args = dict(base, flavor=None, suite=[], stream=[],
                    id="debian-trixie-default-rt-amd64-"
                       "6.12.117+deb13-rt")
        cand3, *_ = mod._candidate_context(SimpleNamespace(**args),
                                            self.data)
        self.assertEqual(cand3["flavor"], "rt")
        args = dict(base, flavor=None, suite=[], stream=[],
                    id="debian-trixie-default-amd64-6.12.117+deb13")
        cand4, *_ = mod._candidate_context(SimpleNamespace(**args),
                                            self.data)
        self.assertEqual(cand4["flavor"], "generic")
        with self.assertRaises(mod.HarnessError) as cm:
            mod._candidate_context(
                SimpleNamespace(**dict(base, flavor="debug")), self.data)
        self.assertIn("debug-symbol", str(cm.exception))
        with self.assertRaises(mod.HarnessError) as cm:
            mod._candidate_context(
                SimpleNamespace(**dict(base, flavor="bogus")), self.data)
        self.assertIn("unsupported flavor", str(cm.exception))

    # -- tests: Ubuntu flavors -------------------------------------------

    def test_ubuntu_flavor_candidates_resolution_and_errors(self):
        mod = self.mod
        adapter = mod.get_adapter("ubuntu")
        pk = self.ubuntu_packages()
        cands = adapter.candidates_for_suite(
            "24.04-ga", pk, "amd64", {"series": "noble"})
        by = {c["flavor"]: c for c in cands}
        for flavor in ("generic", "lowlatency", "realtime", "unsigned",
                       "virtual", "kvm", "aws", "oem", "edge"):
            self.assertIn(flavor, by, flavor)
        self.assertEqual(by["generic"]["id"],
                         "ubuntu-24.04-ga-generic-amd64-"
                         "6.8.0-163-generic")
        self.assertEqual(by["generic"]["legacy_ids"],
                         ["ubuntu-24.04-ga-amd64-6.8.0-163-generic"])
        self.assertEqual(by["lowlatency"]["id"],
                         "ubuntu-24.04-ga-lowlatency-amd64-"
                         "6.8.0-163-lowlatency")
        self.assertEqual(by["realtime"]["id"],
                         "ubuntu-24.04-ga-realtime-amd64-"
                         "7.3.0-10-realtime")
        self.assertEqual(by["unsigned"]["signing"], "unsigned")
        self.assertEqual(by["unsigned"]["image_pkg"],
                         "linux-image-unsigned-6.8.0-163-generic")
        self.assertEqual(by["virtual"]["kernel_release_hint"],
                         "6.8.0-163-generic")
        self.assertEqual(by["kvm"]["kernel_release_hint"],
                         "6.8.0-163-generic")
        self.assertEqual(by["oem"]["kernel_release_hint"],
                         "6.17.0-1033-oem")
        self.assertEqual(by["edge"]["kernel_release_hint"],
                         "7.0.0-56-generic")
        self.assertNotIn("azure-fde", by)
        self.assertNotIn("gcp", by)

        # Common headers from vendor/real-time naming are parsed and
        # resolved with the common role.
        selected, roles, modules = adapter.resolve_packages(
            by["aws"], pk)
        self.assertIn("linux-aws-7.0-headers-7.0.0-1021", selected)
        self.assertEqual(roles["linux-aws-7.0-headers-7.0.0-1021"],
                         "headers_common")
        self.assertIn("linux-image-7.0.0-1021-aws", selected)
        self.assertEqual(roles["linux-image-7.0.0-1021-aws"], "image")
        self.assertEqual(modules["primary"]["name"],
                         "linux-modules-7.0.0-1021-aws")
        selected_ll, roles_ll, _ = adapter.resolve_packages(
            by["lowlatency"], pk)
        self.assertEqual(roles_ll["linux-lowlatency-headers-6.8.0-163"],
                         "headers_common")
        selected_rt, roles_rt, _ = adapter.resolve_packages(
            by["realtime"], pk)
        self.assertEqual(roles_rt["linux-realtime-headers-7.3.0-10"],
                         "headers_common")
        selected_u, roles_u, _ = adapter.resolve_packages(
            by["unsigned"], pk)
        self.assertIn("linux-image-unsigned-6.8.0-163-generic",
                      selected_u)
        self.assertNotIn("linux-image-6.8.0-163-generic", selected_u)

        # RT alias and explicit unavailable/missing package errors.
        rt = adapter.candidates_for_suite(
            "24.04-ga", pk, "arm64", {"series": "noble"})
        self.assertTrue(any(c["flavor"] == "realtime" for c in rt))
        with self.assertRaises(mod.HarnessError) as cm:
            adapter.candidates_for_suite(
                "24.04-ga", pk, "amd64", {"series": "noble"},
                flavors=["gcp"])
        self.assertIn("missing Ubuntu modules package", str(cm.exception))
        with self.assertRaises(mod.HarnessError) as cm:
            adapter.candidates_for_suite(
                "24.04-ga", pk, "amd64", {"series": "noble"},
                flavors=["noheaders"])
        self.assertIn("headers", str(cm.exception))
        with self.assertRaises(mod.HarnessError) as cm:
            adapter.candidates_for_suite(
                "24.04-ga", pk, "amd64", {"series": "noble"},
                flavors=["bogus"])
        self.assertIn("unsupported flavor", str(cm.exception))

        # 64k page-size flavor on arm64 with alias 64k.
        arm_pk = self.ubuntu_arm64_packages()
        arm_cands = adapter.candidates_for_suite(
            "24.04-ga", arm_pk, "arm64", {"series": "noble"},
            flavors=["64k"])
        self.assertEqual(len(arm_cands), 1)
        self.assertEqual(arm_cands[0]["flavor"], "generic-64k")
        self.assertEqual(arm_cands[0]["id"],
                         "ubuntu-24.04-ga-generic-64k-arm64-"
                         "6.8.0-163-generic-64k")
        self.assertEqual(arm_cands[0]["kernel_release_hint"],
                         "6.8.0-163-generic-64k")
        _sel64, _roles64, mods64 = adapter.resolve_packages(
            arm_cands[0], arm_pk)
        self.assertEqual(mods64["primary"]["name"],
                         "linux-modules-6.8.0-163-generic-64k")

    def test_ubuntu_hwe_backports_preserved(self):
        mod = self.mod
        adapter = mod.get_adapter("ubuntu")
        pk = {}
        v = "7.0.0-56.56~24.04.1"
        base = "7.0.0-56"
        kr = f"{base}-generic"
        for name, depends, version in (
                (f"linux-image-{kr}", "kmod", v),
                (f"linux-image-unsigned-{kr}", "kmod", v),
                (f"linux-headers-{kr}", f"linux-headers-{base}", v),
                (f"linux-headers-{base}", "", v),
                (f"linux-modules-{kr}", "", v),
                ("linux-image-generic-hwe-24.04",
                 f"linux-image-{kr}", v),
                ("linux-headers-generic-hwe-24.04",
                 f"linux-headers-{kr}", v)):
            pk[name] = self.ubu(name, version, depends=depends,
                                pockets=("backports",))
        cands = adapter.candidates_for_suite(
            "24.04-backports", pk, "amd64", {"series": "noble"},
            flavors=["generic"])
        self.assertEqual(len(cands), 1)
        self.assertEqual(cands[0]["stream"], "backports")
        self.assertEqual(cands[0]["kernel_release_hint"], kr)
        # HWE exact-series meta required.
        cands_hwe = adapter.candidates_for_suite(
            "24.04-hwe", pk, "amd64", {"series": "noble"},
            flavors=["generic"])
        self.assertEqual(len(cands_hwe), 1)
        self.assertEqual(cands_hwe[0]["stream"], "hwe")
        empty = {}
        with self.assertRaises(mod.HarnessError) as cm:
            adapter.candidates_for_suite(
                "24.04-backports", empty, "amd64",
                {"series": "noble"}, flavors=["generic"])
        self.assertIn("backports", str(cm.exception))

    # -- tests: RPM family flavors ---------------------------------------

    def test_fedora_flavor_families_and_resolution(self):
        mod = self.mod
        adapter = mod.get_adapter("fedora")
        pk = {}
        self.add_rpm_family(pk, "generic", ver="7.3.11", rel="200.fc44",
                            headers_ver="7.3.3")
        self.add_rpm_family(pk, "debug", ver="7.3.11", rel="200.fc44",
                            headers_ver="7.3.3")
        pk["kernel-uki-virt"] = self.rpm("kernel-uki-virt")
        pk["kernel-debuginfo"] = self.rpm("kernel-debuginfo")
        cands = adapter.candidates_for_suite("44-default", pk, "amd64")
        by = {c["flavor"]: c for c in cands}
        self.assertEqual(set(by), {"generic", "debug"})
        generic = by["generic"]
        debug = by["debug"]
        self.assertEqual(
            generic["id"],
            "fedora-44-default-generic-amd64-7.3.11-200.fc44.x86_64")
        self.assertEqual(generic["legacy_ids"],
                         ["fedora-44-default-amd64-7.3.11-200.fc44.x86_64"])
        self.assertEqual(
            debug["id"],
            "fedora-44-default-debug-amd64-"
            "7.3.11-200.fc44.x86_64+debug")
        self.assertEqual(debug["kernel_release_hint"],
                         "7.3.11-200.fc44.x86_64+debug")
        self.assertEqual(debug["image_pkg"], "kernel-debug-core")
        self.assertEqual(debug["devel_pkg"], "kernel-debug-devel")
        self.assertEqual(debug["modules_core_pkg"],
                         "kernel-debug-modules-core")
        self.assertEqual(debug["modules_pkg"], "kernel-debug-modules")
        selected, roles, module_info = adapter.resolve_packages(
            debug, pk)
        self.assertEqual(roles["kernel-debug-core"], "image")
        self.assertEqual(roles["kernel-debug-devel"], "devel")
        self.assertEqual(roles["kernel-headers"], "headers")
        mod_roles = {r["name"]: r["role"]
                     for r in module_info["packages"]}
        self.assertEqual(mod_roles["kernel-debug-modules-core"],
                         "modules_core")
        self.assertEqual(mod_roles["kernel-debug-modules"], "modules")
        self.assertEqual(module_info["missing"], [])
        self.assertNotIn("kernel-debuginfo", selected)
        # RT family resolves when packages are published.
        pk_rt = dict(pk)
        self.add_rpm_family(pk_rt, "rt", ver="7.3.11", rel="200.fc44",
                            headers_ver="7.3.3")
        rt = adapter.candidates_for_suite(
            "44-default", pk_rt, "amd64", flavors=["rt"])
        self.assertEqual(len(rt), 1)
        self.assertEqual(rt[0]["image_pkg"], "kernel-rt-core")
        self.assertEqual(rt[0]["kernel_release_hint"],
                         "7.3.11-200.fc44.x86_64+rt")
        selected_rt, roles_rt, mod_rt = adapter.resolve_packages(
            rt[0], pk_rt)
        rt_roles = {r["name"]: r["role"]
                    for r in mod_rt["packages"]}
        self.assertEqual(rt_roles["kernel-rt-modules-core"],
                         "modules_core")
        self.assertEqual(mod_rt["missing"], [])
        # Unavailable / unsupported explicit flavors.
        with self.assertRaises(mod.HarnessError) as cm:
            adapter.candidates_for_suite(
                "44-default", pk, "amd64", flavors=["rt"])
        self.assertIn("kernel-rt-core", str(cm.exception))
        with self.assertRaises(mod.HarnessError) as cm:
            adapter.candidates_for_suite(
                "44-default", pk, "amd64", flavors=["uki-virt"])
        self.assertIn("unified kernel image", str(cm.exception))
        # Missing headers is explicit.
        pk_nohdr = dict(pk)
        del pk_nohdr["kernel-headers"]
        with self.assertRaises(mod.HarnessError) as cm:
            adapter.candidates_for_suite(
                "44-default", pk_nohdr, "amd64", flavors=["generic"])
        self.assertIn("missing Fedora kernel-headers", str(cm.exception))

    def test_rhel_family_flavor_families_rt_debug_roles(self):
        mod = self.mod
        adapter = mod.get_adapter("almalinux")
        pk = {}
        self.add_rpm_family(pk, "generic", ver="5.14.0",
                            rel="741.38.1.el9_9", arch="x86_64",
                            headers_ver="5.14.0",
                            headers_rel="741.38.1.el9_9")
        self.add_rpm_family(pk, "debug", ver="5.14.0",
                            rel="741.38.1.el9_9", arch="x86_64",
                            headers_ver="5.14.0",
                            headers_rel="741.38.1.el9_9")
        self.add_rpm_family(pk, "rt", ver="5.14.0",
                            rel="741.38.1.el9_9", arch="x86_64",
                            headers_ver="5.14.0",
                            headers_rel="741.38.1.el9_9",
                            repo_kind="RT",
                            repo_base="https://example.invalid/RT")
        cands = adapter.candidates_for_suite("9-default", pk, "amd64")
        by = {c["flavor"]: c for c in cands}
        self.assertEqual(set(by), {"generic", "debug", "rt"})
        self.assertEqual(
            by["rt"]["id"],
            "almalinux-9-default-rt-amd64-"
            "5.14.0-741.38.1.el9_9.x86_64+rt")
        self.assertEqual(
            by["debug"]["id"],
            "almalinux-9-default-debug-amd64-"
            "5.14.0-741.38.1.el9_9.x86_64+debug")
        selected, roles, modinfo = adapter.resolve_packages(
            by["rt"], pk)
        self.assertEqual(roles["kernel-rt-core"], "image")
        self.assertEqual(roles["kernel-rt-devel"], "devel")
        self.assertEqual(roles["kernel-headers"], "headers")
        mod_roles = {r["name"]: r["role"]
                     for r in modinfo["packages"]}
        self.assertEqual(mod_roles["kernel-rt-modules-core"],
                         "modules_core")
        self.assertEqual(mod_roles["kernel-rt-modules"], "modules")
        self.assertEqual(mod_roles["kernel-rt-modules-extra"],
                         "modules_extra")
        self.assertEqual(modinfo["missing"], [])
        self.assertEqual(modinfo["primary"]["name"],
                         "kernel-rt-modules-core")
        self.assertEqual(by["rt"]["modules_extra_pkg"],
                         "kernel-rt-modules-extra")
        # Headers EVR may be independent for RT/debug (debug fallback).
        pk_rt_hdr = dict(pk)
        pk_rt_hdr["kernel-headers"] = self.rpm(
            "kernel-headers", "5.14.0", "741.40.1.el9_9", "x86_64",
            repo_kind="AppStream",
            repo_base="https://example.invalid/AppStream")
        rt = next(c for c in adapter.candidates_for_suite(
            "9-default", pk_rt_hdr, "amd64", flavors=["rt"]))
        selected_rt, _roles, _m = adapter.resolve_packages(rt, pk_rt_hdr)
        self.assertEqual(selected_rt["kernel-headers"]["Rel"],
                         "741.40.1.el9_9")
        # Major 8 RT variant has no modules-core package.
        pk8 = {}
        self.add_rpm_family(pk8, "rt", ver="4.18.0",
                            rel="553.201.1.rt7.542.el8_10",
                            arch="x86_64",
                            headers_ver="4.18.0",
                            headers_rel="553.201.1.el8_10",
                            repo_kind="RT",
                            repo_base="https://example.invalid/RT",
                            omit=("kernel-rt-modules-core",))
        rt8 = next(c for c in adapter.candidates_for_suite(
            "8-default", pk8, "amd64", flavors=["rt"]))
        self.assertIsNone(rt8["modules_core_pkg"])
        self.assertEqual(rt8["modules_pkg"], "kernel-rt-modules")
        selected8, roles8, mod8 = adapter.resolve_packages(rt8, pk8)
        roles8_pkgs = {r["name"]: r["role"]
                       for r in mod8["packages"]}
        self.assertEqual(roles8_pkgs["kernel-rt-modules"], "modules")
        self.assertTrue(mod8["modules_in_core"])
        self.assertEqual(mod8["modules_in_core_package"],
                         "kernel-rt-core")
        # Missing RT packages error is explicit.
        pk_no_rt = {k: v for k, v in pk.items()
                    if "rt" not in k or k == "kernel-rt" and False}
        pk_no_rt = {k: v for k, v in pk.items() if "-rt" not in k}
        with self.assertRaises(mod.HarnessError) as cm:
            adapter.candidates_for_suite(
                "9-default", pk_no_rt, "amd64", flavors=["rt"])
        self.assertIn("kernel-rt-core", str(cm.exception))
        # Repo composition: Alma/Rocky add optional RT; configured RHEL
        # repositories remain opt-in.
        entries = adapter._repo_entries(
            {"configured": True, "mode": "default", "auth": None},
            "9", "amd64")
        self.assertEqual([e[0] for e in entries],
                         ["BaseOS", "AppStream", "RT"])
        self.assertTrue(entries[0][2] and entries[1][2])
        self.assertFalse(entries[2][2])
        self.assertTrue(entries[2][1].endswith("/9/RT/x86_64/os"))
        rhel = mod.get_adapter("rhel")
        cfg = {"configured": True, "mode": "repos",
               "repos": ["https://example.invalid/BaseOS",
                         "https://example.invalid/RT"],
               "auth": None}
        rentries = rhel._repo_entries(cfg, "9", "amd64")
        self.assertEqual([r[0] for r in rentries],
                         ["BaseOS", "RT"])

    # -- tests: CLI list/prune/clean/pin----------------------------------

    def test_list_flavor_column_filters_and_errors(self):
        pk = self.debian_packages()
        self.write_index("debian", "trixie", "default", "amd64", pk)
        rt_id = "debian-trixie-default-rt-amd64-6.12.117+deb13-rt"
        self.make_kernel(rt_id, flavor="rt", suffix="6.12.117+deb13-rt",
                         pinned=True, canonical=rt_id)
        proc = self.run_kh("list", "--distro", "debian", "--suite",
                           "trixie", "--arch", "amd64")
        self.assertEqual(proc.returncode, 0, self.out(proc))
        lines = [l for l in proc.stdout.splitlines() if l.strip()]
        header = lines[0]
        self.assertIn("FLAVOR", header)
        self.assertTrue(header.rstrip().endswith("PIN"))
        generic_row = next(l for l in lines if
                           "debian-trixie-default-generic-amd64-"
                           "6.12.117+deb13" in l)
        rt_row = next(l for l in lines if rt_id in l)
        self.assertIn("generic", generic_row)
        self.assertTrue(generic_row.rstrip().endswith("-"))
        self.assertIn("rt", rt_row)
        self.assertTrue(rt_row.rstrip().endswith("yes"), rt_row)
        proc = self.run_kh("list", "--distro", "debian", "--suite",
                           "trixie", "--arch", "amd64", "--flavor", "rt")
        self.assertEqual(proc.returncode, 0, self.out(proc))
        self.assertIn(rt_id, proc.stdout)
        self.assertNotIn("debian-trixie-default-generic-amd64-", proc.stdout)
        for extra, needle in (
                (["--flavor", "debug"], "debug-symbol"),
                (["--flavor", "16k"], "arm64-only"),
                (["--flavor", "bogus"], "unsupported flavor")):
            proc = self.run_kh("list", "--distro", "debian", "--suite",
                               "trixie", "--arch", "amd64", *extra)
            self.assertEqual(proc.returncode, 1, (extra, self.out(proc)))
            self.assertIn(needle, self.out(proc))
        proc = self.run_kh("list", "--help")
        self.assertEqual(proc.returncode, 0)
        self.assertIn("--flavor", proc.stdout)

    def test_prune_flavor_filters_unpublished_and_duplicates(self):
        pk = self.debian_packages()
        # Publish only generic (remove all RT packages).
        pk_pub = {k: v for k, v in pk.items() if "-rt" not in k}
        self.write_index("debian", "trixie", "default", "amd64", pk_pub)
        v = "6.12.117+deb13"
        gen = self.make_kernel(
            "debian-trixie-default-generic-amd64-" + v,
            flavor="generic", suffix=v, canonical=None,
            extra={"version": "6.12.117-1"})
        rt = self.make_kernel(
            "debian-trixie-default-rt-amd64-" + v + "-rt",
            flavor="rt", suffix=v + "-rt", canonical=None,
            extra={"version": "6.12.117-1"})
        # Flavor filter leaves RT alone when filtering generic.
        proc = self.run_kh("prune", "--unpublished", "--offline",
                           "--flavor", "generic", "--dry-run")
        self.assertEqual(proc.returncode, 0, self.out(proc))
        self.assertTrue(rt.exists())
        self.assertEqual(proc.stdout.count("would remove"), 0, self.out(proc))
        # Unfiltered unpublished prune groups by 5-field identity and
        # removes only the unpublished RT extraction.
        proc = self.run_kh("prune", "--unpublished", "--offline",
                           "--dry-run")
        self.assertEqual(proc.returncode, 0, self.out(proc))
        self.assertIn(str(rt), proc.stdout)
        self.assertNotIn(str(gen), proc.stdout)
        proc = self.run_kh("prune", "--unpublished", "--offline")
        self.assertEqual(proc.returncode, 0, self.out(proc))
        self.assertFalse(rt.exists())
        self.assertTrue(gen.exists())
        # Pinned unpublished RT is skipped unless --include-pinned.
        rt2 = self.make_kernel(
            "debian-trixie-default-rt-amd64-6.12.110+deb13-rt",
            flavor="rt", suffix="6.12.110+deb13-rt",
            canonical=None, pinned=True,
            extra={"version": "6.12.110-1"})
        proc = self.run_kh("prune", "--unpublished", "--offline",
                           "--flavor", "rt")
        self.assertEqual(proc.returncode, 0, self.out(proc))
        self.assertTrue(rt2.exists())
        self.assertIn("pinned", self.out(proc))
        proc = self.run_kh("prune", "--unpublished", "--offline",
                           "--flavor", "rt", "--include-pinned")
        self.assertEqual(proc.returncode, 0, self.out(proc))
        self.assertFalse(rt2.exists())
        # Duplicate prune groups by flavor: same version/arch but different
        # flavor are not duplicates; same-flavor older extraction is.
        old_gen = self.make_kernel(
            "debian-trixie-default-generic-amd64-6.11.0-1",
            flavor="generic", suffix="6.11.0-1",
            canonical=None, extra={"version": "6.11.0-1"})
        diff_flavor = self.make_kernel(
            "debian-trixie-default-cloud-amd64-6.11.0-1-cloud",
            flavor="cloud", suffix="6.11.0-1-cloud",
            canonical=None, extra={"version": "6.11.0-1"})
        proc = self.run_kh("prune", "--dry-run")
        self.assertEqual(proc.returncode, 0, self.out(proc))
        self.assertIn(str(old_gen), proc.stdout)
        self.assertNotIn(str(diff_flavor), proc.stdout)
        proc = self.run_kh("prune")
        self.assertEqual(proc.returncode, 0, self.out(proc))
        self.assertFalse(old_gen.exists())
        self.assertTrue(diff_flavor.exists())
        self.assertTrue(gen.exists())
        # Unsupported flavor fails cleanly.
        proc = self.run_kh("prune", "--flavor", "bogus")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("unsupported flavor", self.out(proc))

    def test_clean_flavor_alias_and_cross_arch_pinning(self):
        rt_amd = self.make_kernel(
            "ubuntu-24.04-ga-realtime-amd64-6.8.0-163-generic",
            distro="ubuntu", release="24.04", stream="ga",
            flavor="realtime", arch="amd64", suffix="6.8.0-163-generic",
            canonical=None)
        gen_arm = self.make_kernel(
            "ubuntu-24.04-ga-generic-arm64-6.8.0-163-generic",
            distro="ubuntu", release="24.04", stream="ga",
            flavor="generic", arch="arm64", suffix="6.8.0-163-generic",
            canonical=None, pinned=True)
        proc = self.run_kh("clean", "kernels", "--yes", "--flavor", "rt",
                           "--arch", "amd64")
        self.assertEqual(proc.returncode, 0, self.out(proc))
        self.assertFalse(rt_amd.exists())
        self.assertTrue(gen_arm.exists())
        proc = self.run_kh("clean", "kernels", "--yes", "--flavor",
                           "generic", "--arch", "arm64")
        self.assertEqual(proc.returncode, 0, self.out(proc))
        self.assertTrue(gen_arm.exists())
        self.assertIn("pinned", self.out(proc))
        proc = self.run_kh("clean", "kernels", "--yes", "--flavor", "bogus")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("unsupported flavor", self.out(proc))

    # -- tests: build/userland manifests ---------------------------------

    def test_build_and_userland_manifest_flavor_fields(self):
        mod = self.mod
        recipes = self.tmp / "recipes"
        recipes.mkdir()
        rdir = recipes / "hookflavor"
        (rdir / "src").mkdir(parents=True)
        self.write(rdir / "src/.keep", "")
        self.write(rdir / "payload.ko", elf_module_bytes("amd64"))
        self.write(rdir / "build.sh", (
            "#!/bin/sh\nset -eu\n"
            "cp \"$KERNEL_HARNESS_RECIPE_DIR/payload.ko\" "
            "\"$KERNEL_HARNESS_SRC/demo_mod.ko\"\n"), mode=0o755)
        (rdir / "recipe.json").write_text(json.dumps({
            "schema": 1,
            "name": "hookflavor",
            "description": "hook flavor manifest test",
            "source": {"kind": "local", "dir": "src"},
            "build": {"kind": "hook", "script": "build.sh"},
            "modules": [{"name": "demo", "path": "demo_mod.ko"}],
            "userland": {
                "kind": "hook",
                "script": "userland.sh",
                "binaries": ["tool"],
                "libraries": [],
            },
        }, indent=2))
        self.write(rdir / "userland.sh", (
            "#!/bin/sh\nset -eu\n"
            "mkdir -p \"$KERNEL_HARNESS_DESTDIR/usr/local/bin\"\n"
            "cp /bin/true \"$KERNEL_HARNESS_DESTDIR/usr/local/bin/tool\"\n"
            "chmod 755 \"$KERNEL_HARNESS_DESTDIR/usr/local/bin/tool\"\n"),
            mode=0o755)
        # Make userland hook executable bit present on userland.sh.
        (rdir / "userland.sh").chmod(0o755)

        kernel_id = "debian-trixie-default-rt-amd64-6.12.1-rt"
        kdir = self.make_kernel(kernel_id, flavor="rt",
                                suffix="6.12.1-rt", canonical=None,
                                extra={"kernel_release":
                                       "6.12.1-rt-amd64"})
        old_recipes = mod.RECIPES_DIR
        old_local = mod.LOCAL_CONFIG_PATH
        mod.RECIPES_DIR = recipes
        mod.LOCAL_CONFIG_PATH = self.tmp / "missing.local.json"
        self.addCleanup(setattr, mod, "RECIPES_DIR", old_recipes)
        self.addCleanup(setattr, mod, "LOCAL_CONFIG_PATH", old_local)
        tc = {
            "mode": "native", "cc": "gcc", "as": "as", "ld": "ld",
            "ar": "ar", "objcopy": "objcopy", "objdump": "objdump",
            "nm": "nm", "strip": "strip", "readelf": "readelf",
            "host_cc": "gcc", "host_arch": "amd64",
            "kernel_arch": "amd64", "cross_compile": None,
            "kbuild_arch": "x86_64",
        }
        inputs = {
            "linux_src": "/tmp/linux-src",
            "linux_obj": "/tmp/linux-obj",
            "actions": [], "config_source": None, "symvers_source": None,
            "system_map": None, "system_map_placeholder": False,
            "module_links_created": [], "notes": [],
            "config": None, "module_symvers": None,
        }
        env, meta = ({"PATH": os.environ.get("PATH", "")},
                     {"defaults_applied": [],
                      "kbuild_env": {}, "toolchain_env": {}})
        patches = [
            mock.patch.object(mod, "resolve_toolchain",
                              return_value=tc),
            mock.patch.object(mod, "preflight_toolchain",
                              return_value=None),
            mock.patch.object(mod, "resolve_build_inputs",
                              return_value=inputs),
            mock.patch.object(mod, "prepare_host_tools",
                              return_value={}),
            mock.patch.object(mod, "setup_tool_runtime",
                              return_value={}),
            mock.patch.object(mod, "sanitize_cc_flags",
                              return_value={}),
            mock.patch.object(mod, "disable_module_btf_generation",
                              return_value={}),
            mock.patch.object(mod, "disable_unrunnable_objtool",
                              return_value={}),
            mock.patch.object(mod, "build_env", return_value=(env, meta)),
            mock.patch.object(
                mod, "_tool_version_info", return_value={
                    "cc_version_text": "gcc fake", "gcc_version": 120200,
                    "as_version": 24000, "ld_version": 24000}),
        ]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)
        build_args = SimpleNamespace(
            data_dir=self.data, recipe="hookflavor", kernel=kernel_id,
            label="flav", src=None, ref="HEAD", worktree_diff=False,
            no_debug=False, jobs=1, keep_build=False, force=True)
        with mock.patch("sys.stderr"):
            mod.cmd_build(build_args)
        manifest_path = (self.data / "build" / kernel_id / "hookflavor" /
                         "flav" / "manifest.json")
        bmanifest = json.loads(manifest_path.read_text())
        self.assertEqual(bmanifest["flavor"], "rt")
        self.assertEqual(bmanifest["identity"],
                         ["debian", "trixie", "default", "rt", "amd64"])
        self.assertEqual(bmanifest["canonical_id"],
                         "debian-trixie-default-rt-amd64-6.12.1-rt")
        self.assertEqual(bmanifest["kernel_id"], kernel_id)

        user_args = SimpleNamespace(
            data_dir=self.data, recipe="hookflavor", label="ul",
            src=None, ref="HEAD", worktree_diff=False, no_debug=False,
            jobs=1, keep_build=False, force=True)
        with mock.patch("sys.stderr"):
            mod.cmd_userland(user_args)
        umanifest_path = (self.data / "userland" / "hookflavor" / "ul" /
                          "manifest.json")
        umanifest = json.loads(umanifest_path.read_text())
        self.assertIn("identity", umanifest)
        self.assertIn("flavor", umanifest)
        self.assertIsNone(umanifest["identity"])
        self.assertIsNone(umanifest["flavor"])
        self.assertEqual(umanifest["recipe"]["name"], "hookflavor")


if __name__ == "__main__":
    unittest.main()
