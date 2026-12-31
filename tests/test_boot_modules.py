#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Fixture tests for boot-module package/kernel version coherence."""

import hashlib
import importlib.util
import json
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.dont_write_bytecode = True

REPO = Path(__file__).resolve().parents[1]
HARNESS = REPO / "kernel-harness.py"


def load_harness_module():
    spec = importlib.util.spec_from_file_location(
        "kh_boot_modules_tested", HARNESS)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def deb(name, version, arch="amd64", depends=""):
    return {
        "Package": name,
        "Version": version,
        "Architecture": arch,
        "Filename": f"pool/main/l/linux/{name}_{version}_{arch}.deb",
        "Size": "4096",
        "SHA256": hashlib.sha256(
            f"{name}:{version}".encode()).hexdigest(),
        "Depends": depends,
    }


class FakeExtractor:
    def __init__(self, members):
        self.members = members

    def list_members(self, package):
        return sorted(self.members)

    def extract_members(self, package, members, dst):
        dst = Path(dst)
        for member in members:
            target = dst / member
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(self.members[member])


class BootModulesTestBase(unittest.TestCase):
    def setUp(self):
        self.mod = load_harness_module()
        self.tmp = Path(tempfile.mkdtemp(prefix="kh-bootmods-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.data = self.tmp / "data"
        self.data.mkdir()

    def write(self, path, data="x"):
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(data, str):
            path.write_text(data)
        else:
            path.write_bytes(data)
        return path

    def write_index(self, distro, release, stream, arch, packages,
                    package_versions=None):
        suite = (release if stream == "default"
                 else f"{release}-{stream}")
        path = (self.data / "cache" / "index" / distro / release / arch /
                f"{stream}.json")
        obj = {
            "schema": 1,
            "distro": distro,
            "release": release,
            "stream": stream,
            "arch": arch,
            "suite": suite,
            "fetched": int(time.time()),
            "source": {
                "type": "fixture",
                "repository": "https://example.invalid/debian",
            },
            "packages": packages,
        }
        if package_versions is not None:
            obj["package_versions"] = package_versions
        self.write(path, json.dumps(obj, indent=2))
        return path

    def debian_kernel(self, *, version="7.4-1~exp1",
                      module_version=None, module_record=True,
                      module_sha=None, kernel_id="experimental-7.4",
                      kernel_release="7.4-amd64", suffix="7.4"):
        kdir = self.data / "kernels" / kernel_id
        root = kdir / "root"
        root.mkdir(parents=True, exist_ok=True)
        source = {}
        manifest = {
            "schema": 2,
            "id": kernel_id,
            "canonical_id": (f"debian-experimental-default-generic-"
                             f"amd64-{suffix}"),
            "legacy_ids": [kernel_id],
            "distro": "debian",
            "release": "experimental",
            "stream": "default",
            "flavor": "generic",
            "arch": "amd64",
            "distro_arch": "amd64",
            "identity": ["debian", "experimental", "default",
                         "generic", "amd64"],
            "suite": "experimental",
            "suffix": suffix,
            "version": version,
            "meta_version": version,
            "kernel_release": kernel_release,
            "vmlinuz": str(kdir / "vmlinuz"),
            "root": str(root),
            "linux_src": str(root / "usr/src/linux-headers-7.4-common"),
            "linux_obj": str(root / "usr/src/linux-headers-7.4-amd64"),
            "packages": [],
            "fixed_files": 0,
            "fetched": int(time.time()),
            "source": source,
        }
        if module_record:
            mver = module_version or version
            sha = module_sha or hashlib.sha256(
                f"modules:{mver}".encode()).hexdigest()
            rec = {
                "name": f"linux-modules-{suffix}-amd64",
                "version": mver,
                "architecture": "amd64",
                "role": "modules",
                "filename": (f"pool/main/l/linux/"
                             f"linux-modules-{suffix}-amd64_"
                             f"{mver}_amd64.deb"),
                "url": (f"https://example.invalid/debian/pool/main/l/"
                        f"linux/linux-modules-{suffix}-amd64_"
                        f"{mver}_amd64.deb"),
                "size": 4096,
                "sha256": sha,
                "checksum_type": "sha256",
                "checksum": sha,
                "downloaded": False,
                "on_demand": False,
                "suite": "experimental",
                "distro": "debian",
                "release": "experimental",
                "stream": "default",
                "arch": "amd64",
                "repository": "https://example.invalid/debian",
            }
            source["module_package"] = rec
            manifest["module_package"] = rec
        self.write(kdir / "manifest.json", json.dumps(manifest, indent=2))
        manifest["_kernel_dir"] = str(kdir)
        return manifest

    def write_boot_cache(self, kernel_id, source_version,
                         kernel_version=None):
        cache_root = self.data / "kernels" / kernel_id / "boot-modules"
        mod_dir = cache_root / "lib" / "modules" / "7.4-amd64"
        self.write(mod_dir / "modules.dep",
                   "kernel/drivers/block/loop.ko:\n")
        self.write(mod_dir / "kernel/drivers/block/loop.ko", b"old")
        info = {
            "format": 3,
            "schema": 1,
            "kernel": kernel_id,
            "arch": "amd64",
            "release": "7.4-amd64",
            "source": "linux-modules-7.4-amd64",
            "sources": ["linux-modules-7.4-amd64"],
            "source_packages": [{
                "name": "linux-modules-7.4-amd64",
                "version": source_version,
                "role": "modules",
                "architecture": "amd64",
                "checksum_type": "sha256",
                "checksum": hashlib.sha256(
                    f"modules:{source_version}".encode()).hexdigest(),
                "sha256": hashlib.sha256(
                    f"modules:{source_version}".encode()).hexdigest(),
                "on_demand": False,
            }],
            "requested_modules": ["loop"],
            "requested_missing": [],
            "modules": ["loop"],
            "dependencies": {"loop": []},
            "builtin_modules": [],
            "missing": [],
            "9p_available": True,
            "9p_missing": [],
            "packed": int(time.time()),
        }
        if kernel_version is not None:
            info["kernel_version"] = kernel_version
        self.write(cache_root / "manifest.json",
                   json.dumps(info, indent=2))
        return cache_root

    # -- tests -------------------------------------------------------------

    def test_debian_index_selects_matching_module_version(self):
        older = deb("linux-modules-7.4-amd64", "7.4~rc6-1~exp1")
        newer = deb("linux-modules-7.4-amd64", "7.4-1~exp1")
        self.write_index(
            "debian", "experimental", "default", "amd64",
            {"linux-modules-7.4-amd64": newer},
            {"linux-modules-7.4-amd64": [newer, older]})
        km = self.debian_kernel(version="7.4~rc6-1~exp1",
                                module_record=False)
        adapter = self.mod.get_adapter("debian")
        lookup = adapter.module_package_lookup(self.data, km)
        self.assertIsNotNone(lookup)
        suite, pkg, _repo = lookup
        self.assertEqual(suite, "experimental")
        self.assertEqual(pkg["Version"], "7.4~rc6-1~exp1")
        rec = self.mod.legacy_module_lookup_record(self.data, km)
        self.assertEqual(rec["name"], "linux-modules-7.4-amd64")
        self.assertEqual(rec["version"], "7.4~rc6-1~exp1")

        # ensure_boot_modules also resolves and downloads the matching
        # older index version rather than the newer package.
        downloads = []

        def fake_download(data_dir, rec, km, tmpdir, idx):
            downloads.append(rec.get("version"))
            local = Path(tmpdir) / f"pkg-{idx}.deb"
            local.write_bytes(b"fake")
            return local, {
                "name": rec.get("name"),
                "version": rec.get("version"),
                "evr": rec.get("evr"),
                "role": rec.get("role"),
                "architecture": rec.get("architecture"),
                "filename": rec.get("filename"),
                "url": rec.get("url"),
                "size": local.stat().st_size,
                "checksum_type": rec.get("checksum_type"),
                "checksum": rec.get("checksum"),
                "sha256": rec.get("sha256"),
                "on_demand": False,
            }

        member = ("lib/modules/7.4-amd64/kernel/drivers/block/loop.ko")
        extractor = FakeExtractor({member: b"fake module"})
        with mock.patch.object(self.mod, "download_module_package",
                               side_effect=fake_download), \
                mock.patch.object(self.mod, "get_extractor",
                                  return_value=extractor), \
                mock.patch.object(self.mod, "parse_module_depends",
                                  return_value=[]):
            cache_root = self.mod.ensure_boot_modules(
                self.data, km, requested_modules=["loop"])
        self.assertIsNotNone(cache_root)
        self.assertEqual(downloads, ["7.4~rc6-1~exp1"])
        info = json.loads(
            (cache_root / "manifest.json").read_text())
        self.assertEqual(info["source_packages"][0]["version"],
                         "7.4~rc6-1~exp1")

    def test_debian_only_mismatched_module_version_fails_clearly(self):
        newer = deb("linux-modules-7.4-amd64", "7.4-1~exp1")
        self.write_index(
            "debian", "experimental", "default", "amd64",
            {"linux-modules-7.4-amd64": newer},
            {"linux-modules-7.4-amd64": [newer]})
        km = self.debian_kernel(version="7.4~rc6-1~exp1",
                                module_record=False)
        with self.assertRaises(self.mod.HarnessError) as cm:
            self.mod.ensure_boot_modules(
                self.data, km, requested_modules=["loop"])
        msg = str(cm.exception)
        self.assertIn("no matching module package", msg)
        self.assertIn("experimental-7.4", msg)
        self.assertIn("7.4-amd64", msg)
        self.assertIn("linux-modules-7.4-amd64", msg)
        self.assertIn("7.4~rc6-1~exp1", msg)
        self.assertIn("7.4-1~exp1", msg)

        # Direct adapter package resolution also refuses the mismatch.
        packages = {
            "linux-image-7.4-amd64": deb(
                "linux-image-7.4-amd64", "7.4~rc6-1~exp1"),
            "linux-headers-7.4-amd64": deb(
                "linux-headers-7.4-amd64", "7.4~rc6-1~exp1"),
            "linux-modules-7.4-amd64": newer,
        }
        adapter = self.mod.get_adapter("debian")
        cands = adapter.candidates_for_suite(
            "experimental", packages, "amd64")
        self.assertEqual(len(cands), 1)
        with self.assertRaises(self.mod.HarnessError) as cm:
            adapter.resolve_packages(cands[0], packages)
        msg = str(cm.exception)
        self.assertIn("linux-modules-7.4-amd64", msg)
        self.assertIn("7.4~rc6-1~exp1", msg)
        self.assertIn("7.4-1~exp1", msg)

    def test_cached_boot_modules_stale_version_rebuilt_and_matching_reused(
            self):
        km = self.debian_kernel(version="7.4-1~exp1")
        cache_root = self.write_boot_cache(
            "experimental-7.4", "7.4~rc6-1~exp1",
            kernel_version="7.4~rc6-1~exp1")
        manifest = cache_root / "manifest.json"
        self.assertFalse(self.mod.boot_module_cache_reusable(
            cache_root, manifest, km, "amd64", ["loop"]))

        downloads = []
        member = "lib/modules/7.4-amd64/kernel/drivers/block/loop.ko"
        extractor = FakeExtractor({member: b"new module"})

        def fake_download(data_dir, rec, km, tmpdir, idx):
            downloads.append((rec.get("name"), rec.get("version")))
            local = Path(tmpdir) / f"pkg-{idx}.deb"
            local.write_bytes(b"fake")
            return local, {
                "name": rec.get("name"),
                "version": rec.get("version"),
                "evr": rec.get("evr"),
                "role": rec.get("role"),
                "architecture": rec.get("architecture"),
                "filename": rec.get("filename"),
                "url": rec.get("url"),
                "size": local.stat().st_size,
                "checksum_type": rec.get("checksum_type"),
                "checksum": rec.get("checksum"),
                "sha256": rec.get("sha256"),
                "on_demand": bool(rec.get("on_demand")),
            }

        with mock.patch.object(self.mod, "download_module_package",
                               side_effect=fake_download), \
                mock.patch.object(self.mod, "get_extractor",
                                  return_value=extractor), \
                mock.patch.object(self.mod, "parse_module_depends",
                                  return_value=[]):
            result = self.mod.ensure_boot_modules(
                self.data, km, requested_modules=["loop"])
        self.assertEqual(result, cache_root)
        self.assertEqual(downloads, [("linux-modules-7.4-amd64",
                                      "7.4-1~exp1")])
        rebuilt = json.loads(manifest.read_text())
        self.assertEqual(rebuilt["kernel_version"], "7.4-1~exp1")
        self.assertEqual(rebuilt["source_packages"][0]["version"],
                         "7.4-1~exp1")
        self.assertIn("loop", rebuilt["modules"])
        self.assertTrue((cache_root / "lib/modules/7.4-amd64/kernel/"
                         "drivers/block/loop.ko").is_file())

        # Matching cache is reused without calling download again.
        self.assertTrue(self.mod.boot_module_cache_reusable(
            cache_root, manifest, km, "amd64", ["loop"]))
        with mock.patch.object(self.mod, "download_module_package",
                               side_effect=AssertionError("unexpected "
                                                          "download")):
            again = self.mod.ensure_boot_modules(
                self.data, km, requested_modules=["loop"])
        self.assertEqual(again, cache_root)

    def test_ubuntu_module_resolution_matches_kernel_version(self):
        base = "6.8.0-163"
        kr = f"{base}-generic"
        old = "6.8.0-163.162"
        new = "6.8.0-163.163"
        image = f"linux-image-{kr}"
        headers = f"linux-headers-{kr}"
        common = f"linux-headers-{base}"
        modules = f"linux-modules-{kr}"

        def packages(module_version):
            return {
                image: deb(image, old, depends=modules),
                headers: deb(headers, old, depends=common),
                common: deb(common, old, arch="all"),
                modules: deb(modules, module_version),
                "linux-image-generic": deb(
                    "linux-image-generic", old, depends=image),
                "linux-headers-generic": deb(
                    "linux-headers-generic", old, depends=headers),
            }

        adapter = self.mod.get_adapter("ubuntu")
        mismatch_pk = packages(new)
        with self.assertRaises(self.mod.HarnessError) as cm:
            adapter.candidates_for_suite(
                "24.04-ga", mismatch_pk, "amd64",
                {"series": "noble"}, flavors=["generic"])
        msg = str(cm.exception)
        self.assertIn("no matching module package", msg)
        self.assertIn(modules, msg)
        self.assertIn(old, msg)
        self.assertIn(new, msg)

        matching_pk = packages(new)
        meta = {
            "series": "noble",
            "package_versions": {modules: [
                deb(modules, new), deb(modules, old)]},
        }
        cands = adapter.candidates_for_suite(
            "24.04-ga", matching_pk, "amd64", meta,
            flavors=["generic"])
        self.assertEqual(len(cands), 1)
        _selected, _roles, module_info = adapter.resolve_packages(
            cands[0], matching_pk)
        self.assertEqual(module_info["primary"]["name"], modules)
        self.assertEqual(module_info["primary"]["version"], old)


if __name__ == "__main__":
    unittest.main()
