#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Fixture tests for kernel-harness clean, pinning and prune --unpublished."""

import fcntl
import hashlib
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.dont_write_bytecode = True

REPO = Path(__file__).resolve().parents[1]
HARNESS = REPO / "kernel-harness.py"


def load_harness_module():
    spec = importlib.util.spec_from_file_location("kh_harness_tested", HARNESS)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class HarnessTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="kh-phaseb-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.data = self.tmp / "data"
        self.data.mkdir()

    def clean_env(self):
        env = os.environ.copy()
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env.pop("KERNEL_HARNESS_DIR", None)
        for key in ("RHEL_REPO_URL", "RHEL_REPOS", "RHEL_USER",
                    "RHEL_PASSWORD", "RHEL_GPG_KEYRING"):
            env.pop(key, None)
        return env

    def run_kh(self, *args, input_text=None, data_dir=None,
               timeout=60, cwd=None):
        cmd = [sys.executable, "-B", str(HARNESS)]
        cmd.extend(str(a) for a in args)
        cmd.extend(["--data-dir", str(data_dir or self.data)])
        return subprocess.run(
            cmd, input=input_text, text=True, capture_output=True,
            env=self.clean_env(), cwd=str(cwd or self.tmp), timeout=timeout)

    def out(self, proc):
        return proc.stdout + proc.stderr

    def assert_rc(self, proc, rc):
        self.assertEqual(
            proc.returncode, rc,
            f"command returned {proc.returncode}, expected {rc}\n"
            f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}")

    def write(self, path, data="x"):
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(data, str):
            path.write_text(data)
        else:
            path.write_bytes(data)
        return path

    def set_mtime(self, path, age_seconds):
        ts = time.time() - age_seconds
        os.utime(path, (ts, ts))

    def make_kernel(self, dir_id, *, schema=2, distro="debian",
                    release="trixie", stream="default", arch="amd64",
                    suffix="6.12.1-1", version="6.12.1-1",
                    canonical_id=None, legacy_ids=None, flavor=None,
                    custom=False, pinned=False, pin_reason=None, extra=None,
                    complete=True):
        kdir = self.data / "kernels" / dir_id
        root = kdir / "root"
        src = root / "usr" / "src" / f"linux-headers-{suffix}-{arch}"
        obj = root / "usr" / "lib" / f"linux-kbuild-{suffix}"
        vmlinuz = kdir / "vmlinuz"
        if complete:
            vmlinuz.parent.mkdir(parents=True, exist_ok=True)
            vmlinuz.write_text("fake kernel image")
            self.write(src / "Makefile", "# headers\n")
            obj.mkdir(parents=True, exist_ok=True)
            self.write(obj / "modules.order", "")
        if custom:
            distro = "custom"
            stream = "default"
            release = release or suffix
            suite = "custom"
            canonical_id = None
        elif distro == "debian":
            suite = release if stream == "default" else f"{release}-{stream}"
        else:
            suite = f"{release}-{stream}"
        manifest = {
            "id": dir_id,
            "suite": suite,
            "suffix": suffix,
            "version": version,
            "vmlinuz": str(vmlinuz),
            "root": str(root),
            "linux_src": str(src),
            "linux_obj": str(obj),
            "packages": [],
            "fixed_files": 0,
            "fetched": int(time.time()),
        }
        if schema != 2:
            manifest["schema"] = 1
        else:
            manifest["schema"] = 2
            flavor_value = flavor or "generic"
            if not custom:
                manifest["canonical_id"] = (
                    canonical_id or
                    f"{distro}-{release}-{stream}-{flavor_value}-{arch}-"
                    f"{suffix}")
                manifest["legacy_ids"] = list(legacy_ids or [])
            manifest.update({
                "distro": distro,
                "release": release,
                "stream": stream,
                "flavor": flavor_value,
                "arch": arch,
                "distro_arch": arch,
                "identity": [distro, release, stream, flavor_value, arch],
            })
            if flavor is not None:
                manifest["flavor"] = flavor
        if extra:
            manifest.update(extra)
        self.write(kdir / "manifest.json", json.dumps(manifest, indent=2))
        if pinned:
            marker = {"schema": 1, "pinned": True,
                      "pinned_at": int(time.time()),
                      "pinned_at_iso": "2026-12-27T00:00:00Z"}
            if pin_reason:
                marker["reason"] = pin_reason
            self.write(kdir / ".pinned", json.dumps(marker, indent=2))
        return kdir

    def write_debian_index(self, data_dir=None, release="trixie",
                           stream="default", arch="amd64", packages=None,
                           suffix="6.12.1-1", version="6.12.1-1",
                           mtime=None, legacy=False, corrupt=None):
        data_dir = Path(data_dir or self.data)
        if packages is None:
            packages = self.debian_packages(suffix, version, arch)
        suite = release if stream == "default" else f"{release}-{stream}"
        obj = {
            "schema": 1,
            "distro": "debian",
            "release": release,
            "stream": stream,
            "arch": arch,
            "suite": suite,
            "fetched": int(time.time()),
            "source": {
                "type": "apt",
                "repository": "https://deb.debian.org/debian",
                "suite": suite,
                "release": release,
                "stream": stream,
                "arch": arch,
            },
            "packages": packages,
        }
        if legacy:
            path = data_dir / "cache" / "index" / f"{suite}.json"
            obj = {"suite": suite, "fetched": obj["fetched"],
                   "packages": packages}
        else:
            path = (data_dir / "cache" / "index" / "debian" / release /
                    arch / f"{stream}.json")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(corrupt if corrupt is not None
                        else json.dumps(obj, indent=2))
        if mtime is not None:
            os.utime(path, (mtime, mtime))
        return path

    def debian_packages(self, suffix="6.12.1-1", version="6.12.1-1",
                        arch="amd64"):
        image = f"linux-image-{suffix}-{arch}"
        headers = f"linux-headers-{suffix}-{arch}"
        modules = f"linux-modules-{suffix}-{arch}"
        pkgs = {}
        for name, role in ((image, "image"), (headers, "headers"),
                           (modules, "modules")):
            pkgs[name] = {
                "Package": name,
                "Version": version,
                "Architecture": arch,
                "Filename": f"pool/main/l/linux/{name}_{version}_{arch}.deb",
                "Size": "1048576",
                "SHA256": hashlib.sha256(name.encode()).hexdigest(),
                "Depends": "",
            }
        return pkgs

    def seed_full(self, data_dir=None):
        data_dir = Path(data_dir or self.data)
        kernel_id = "debian-trixie-default-amd64-6.12.1-1"
        legacy_id = "trixie-6.12.1-1"
        self.data = data_dir
        self.make_kernel(legacy_id, schema=1, release="trixie",
                         suffix="6.12.1-1", version="6.12.1-1",
                         legacy_ids=[legacy_id])
        self.make_kernel(kernel_id, schema=2, release="trixie",
                         suffix="6.12.1-1", version="6.12.1-1",
                         legacy_ids=[legacy_id], flavor="generic")
        # Avoid duplicate guards where both aliases exist for clean tests by
        # removing the canonical duplicate unless the caller asks otherwise.
        shutil.rmtree(data_dir / "kernels" / kernel_id, ignore_errors=True)
        self.write(data_dir / "logs" / f"{legacy_id}-patched-run.log", "log")
        self.set_mtime(data_dir / "logs" / f"{legacy_id}-patched-run.log",
                       7200)
        self.write(data_dir / "build" / legacy_id / "patched" / "marker",
                   "build")
        self.write(data_dir / "build" / legacy_id / "base" / "marker",
                   "build")
        self.write(data_dir / "userland" / "patched" / "root" / "bin",
                   "userland")
        self.write(data_dir / "share" / "shared.txt", "share")
        self.write(data_dir / "cache" / "ssh" / "id_ed25519", "private")
        self.write(data_dir / "cache" / "ssh" / "id_ed25519.pub", "public")
        self.write(data_dir / "cache" / "pkgs" / "debian" / "bookworm" /
                   "amd64" / "pkg_1_amd64.deb", "deb")
        self.write(data_dir / "cache" / "pkgs" / "debian" / "bookworm" /
                   "amd64" / "pkg_1_amd64.deb.part", "part")
        self.write(data_dir / "cache" / "debs" / "trixie" /
                   "legacy_1_amd64.deb", "deb")
        self.write_debian_index(data_dir, release="bookworm",
                                suffix="6.1.1-1")
        self.write(data_dir / "cache" / "meta" / "debian" / "bookworm" /
                   "amd64" / "default" / "Release", "meta")
        self.write(data_dir / "cache" / "tmp" / "stale-file", "tmp")
        self.write(data_dir / "cache" / "locks" / "unlocked.lock", "")
        self.write(data_dir / "cache" / "init", "init")
        self.write(data_dir / "cache" / "init.stamp", "stamp")
        self.write(data_dir / "cache" / "busybox" / "busybox", "bb")
        self.write(data_dir / "cache" / "dropbear" / "dropbear", "db")
        self.write(data_dir / "cache" / "qga" / "root" / "file", "qga")
        self.write(data_dir / "cache" / "rootfs" / "file", "rootfs")
        self.write(data_dir / "cache" / "rootfs.stamp", "stamp")
        self.write(data_dir / "cache" / "arm64" / "rootfs" / "file", "rootfs")
        self.write(data_dir / "cache" / "arm64" / "init", "init")
        self.write(data_dir / "cache" / "boot-images" / "x.img", "img")
        self.write(data_dir / "cache" / "tool-libs" / "libc" / "libc.so.6",
                   "libc")
        self.write(data_dir / "run" / "state.json",
                   json.dumps({"kernel": legacy_id, "pid": 4194000}))
        return legacy_id

    # -- clean tests -------------------------------------------------------

    def test_clean_logs_dry_run_prompt_and_actual(self):
        self.seed_full()
        logfile = self.data / "logs" / "trixie-6.12.1-1-patched-run.log"
        self.assertTrue(logfile.exists())
        proc = self.run_kh("clean", "logs", "--dry-run")
        self.assert_rc(proc, 0)
        self.assertIn("would remove", self.out(proc))
        self.assertTrue(logfile.exists())
        proc = self.run_kh("clean", "logs", input_text="n\n")
        self.assert_rc(proc, 1)
        self.assertIn("aborted", self.out(proc))
        self.assertTrue(logfile.exists())
        proc = self.run_kh("clean", "logs", input_text="yes\n")
        self.assert_rc(proc, 0)
        self.assertFalse((self.data / "logs").exists())
        self.assertTrue((self.data / "kernels" / "trixie-6.12.1-1").exists())
        self.assertTrue((self.data / "build" / "trixie-6.12.1-1").exists())

    def test_clean_logs_filters_kernel_label_older_than(self):
        self.seed_full()
        logs = self.data / "logs"
        match = self.write(logs / "trixie-6.12.1-1-patched-isolcpus.log",
                           "match")
        wrong_label = self.write(logs / "trixie-6.12.1-1-base-run.log",
                                 "wrong")
        wrong_kernel = self.write(logs / "other-kernel-patched.log",
                                  "wrong")
        newer = self.write(logs / "trixie-6.12.1-1-patched-new.log", "new")
        for path in (match, wrong_label, wrong_kernel):
            self.set_mtime(path, 10 * 86400)
        proc = self.run_kh(
            "clean", "logs", "--yes", "--kernel", "trixie-6.12.1-1",
            "--label", "patched", "--older-than", "7d", "--dry-run")
        self.assert_rc(proc, 0)
        self.assertIn(str(match), self.out(proc))
        proc = self.run_kh(
            "clean", "logs", "--yes", "--kernel",
            "debian-trixie-default-amd64-6.12.1-1", "--label", "patched",
            "--older-than", "2d")
        self.assert_rc(proc, 0)
        self.assertFalse(match.exists())
        self.assertTrue(wrong_label.exists())
        self.assertTrue(wrong_kernel.exists())
        self.assertTrue(newer.exists())

    def test_clean_builds_filters_and_preserves_kernels(self):
        self.seed_full()
        kernel = self.data / "kernels" / "trixie-6.12.1-1"
        patched = self.data / "build" / "trixie-6.12.1-1" / "patched"
        base = self.data / "build" / "trixie-6.12.1-1" / "base"
        self.write(self.data / "build" / "other" / "patched" / "m", "x")
        proc = self.run_kh("clean", "builds", "--yes", "--kernel",
                           "debian-trixie-default-amd64-6.12.1-1",
                           "--label", "patched")
        self.assert_rc(proc, 0)
        self.assertFalse(patched.exists())
        self.assertTrue(base.exists())
        self.assertTrue((self.data / "build" / "other" / "patched").exists())
        self.assertTrue(kernel.exists())

    def test_clean_kernels_pins_custom_flavor_older_and_filters(self):
        self.seed_full()
        logs = self.write(self.data / "logs" / "keep.log", "keep")
        builds = self.write(self.data / "build" / "trixie-6.12.1-1" /
                            "patched" / "m", "keep")
        rt = self.make_kernel(
            "debian-trixie-default-amd64-6.12.0-1", suffix="6.12.0-1",
            version="6.12.0-1", flavor="rt", release="trixie")
        arm = self.make_kernel(
            "debian-trixie-default-arm64-6.12.0-1", suffix="6.12.0-1",
            version="6.12.0-1", arch="arm64", flavor="generic",
            release="trixie")
        missing_flavor = self.make_kernel(
            "debian-trixie-default-amd64-6.13.0-1", suffix="6.13.0-1",
            version="6.13.0-1", release="trixie")
        custom = self.make_kernel(
            "custom-keep", schema=1, custom=True, suffix="7.4",
            version="7.4", pinned=True)
        self.set_mtime(rt, 3 * 86400)
        self.set_mtime(custom, 3 * 86400)
        proc = self.run_kh("clean", "kernels", "--yes", "--flavor", "rt")
        self.assert_rc(proc, 0)
        self.assertFalse(rt.exists())
        self.assertTrue(arm.exists())
        self.assertTrue(missing_flavor.exists())
        self.assertTrue(custom.exists())
        self.assertTrue((self.data / "kernels" /
                         "trixie-6.12.1-1").exists())
        self.assertTrue(logs.exists())
        self.assertTrue(builds.exists())
        # Missing flavor metadata is treated as generic, not an error.
        proc = self.run_kh("clean", "kernels", "--yes", "--flavor",
                           "generic", "--arch", "arm64")
        self.assert_rc(proc, 0)
        self.assertFalse(arm.exists())
        self.assertTrue(missing_flavor.exists())
        # Older-than selects only old entries; pinned custom is skipped.
        proc = self.run_kh("clean", "kernels", "--yes", "--older-than",
                           "2d", "--dry-run")
        self.assert_rc(proc, 0)
        self.assertIn("pinned", self.out(proc))
        proc = self.run_kh("clean", "kernels", "--yes", "--older-than", "2d",
                           "--distro", "debian", "--arch", "amd64")
        self.assert_rc(proc, 0)
        self.assertTrue(missing_flavor.exists())
        self.assertTrue(custom.exists())
        proc = self.run_kh("clean", "kernels", "--yes", "--include-pinned",
                           "--distro", "custom")
        self.assert_rc(proc, 0)
        self.assertFalse(custom.exists())
        proc = self.run_kh("clean", "kernels", "--label", "x", "--dry-run")
        self.assert_rc(proc, 1)
        self.assertIn("does not support", self.out(proc))

    def test_clean_packages_and_arch_filter(self):
        self.seed_full()
        proc = self.run_kh("clean", "packages", "--yes")
        self.assert_rc(proc, 0)
        self.assertFalse((self.data / "cache" / "pkgs").exists())
        self.assertFalse((self.data / "cache" / "debs").exists())
        self.assertTrue((self.data / "kernels" / "trixie-6.12.1-1").exists())
        self.assertTrue((self.data / "cache" / "ssh" / "id_ed25519").exists())
        self.assertTrue((self.data / "cache" / "index").exists())
        # Filter by distro/release/arch and older-than.
        self.write(self.data / "cache" / "pkgs" / "debian" / "bookworm" /
                   "amd64" / "old.deb", "old")
        self.write(self.data / "cache" / "pkgs" / "debian" / "trixie" /
                   "amd64" / "new.deb", "new")
        old = (self.data / "cache" / "pkgs" / "debian" / "bookworm" /
               "amd64" / "old.deb")
        self.set_mtime(old, 3 * 86400)
        proc = self.run_kh("clean", "packages", "--yes", "--distro",
                           "debian", "--release", "bookworm", "--arch",
                           "amd64", "--older-than", "1d")
        self.assert_rc(proc, 0)
        self.assertFalse(old.exists())
        self.assertTrue((self.data / "cache" / "pkgs" / "debian" /
                         "trixie" / "amd64" / "new.deb").exists())
        proc = self.run_kh("clean", "packages", "--stream", "default",
                           "--dry-run")
        self.assert_rc(proc, 1)

    def test_clean_images_arch_filter_and_full(self):
        self.seed_full()
        proc = self.run_kh("clean", "images", "--dry-run", "--arch",
                           "arm64")
        self.assert_rc(proc, 0)
        self.assertIn("cache/arm64", self.out(proc))
        self.assertNotIn(str(self.data / "cache" / "rootfs"),
                         self.out(proc))
        proc = self.run_kh("clean", "images", "--yes", "--arch", "arm64")
        self.assert_rc(proc, 0)
        self.assertFalse((self.data / "cache" / "arm64").exists())
        self.assertTrue((self.data / "cache" / "rootfs").exists())
        self.assertFalse((self.data / "cache" / "boot-images").exists())
        self.assertTrue((self.data / "cache" / "ssh").exists())
        self.assertTrue((self.data / "cache" / "pkgs").exists())
        proc = self.run_kh("clean", "images", "--yes")
        self.assert_rc(proc, 0)
        for rel in ("init", "init.stamp", "busybox", "dropbear", "qga",
                    "rootfs", "rootfs.stamp", "tool-libs"):
            self.assertFalse((self.data / "cache" / rel).exists(), rel)
        self.assertTrue((self.data / "cache" / "ssh").exists())
        self.assertTrue((self.data / "cache" / "pkgs").exists())
        self.assertTrue((self.data / "cache" / "index").exists())
        self.assertTrue((self.data / "kernels" / "trixie-6.12.1-1").exists())

    def test_clean_indexes_userland_run_share_ssh(self):
        self.seed_full()
        log = self.write(self.data / "logs" / "keep.log", "keep")
        proc = self.run_kh("clean", "indexes", "--yes", "--distro",
                           "debian", "--release", "bookworm", "--arch",
                           "amd64")
        self.assert_rc(proc, 0)
        self.assertFalse((self.data / "cache" / "meta" / "debian" /
                          "bookworm").exists())
        self.assertTrue((self.data / "cache" / "pkgs").exists())
        self.assertTrue((self.data / "cache" / "ssh").exists())
        proc = self.run_kh("clean", "indexes", "--yes")
        self.assert_rc(proc, 0)
        self.assertFalse((self.data / "cache" / "index").exists())
        self.assertFalse((self.data / "cache" / "meta").exists())
        self.assertTrue(log.exists())
        # userland label filter
        self.write(self.data / "userland" / "base" / "root" / "bin", "b")
        proc = self.run_kh("clean", "userland", "--yes", "--label", "patched")
        self.assert_rc(proc, 0)
        self.assertFalse((self.data / "userland" / "patched").exists())
        self.assertTrue((self.data / "userland" / "base").exists())
        proc = self.run_kh("clean", "userland", "--yes")
        self.assert_rc(proc, 0)
        self.assertFalse((self.data / "userland").exists())
        # run state
        proc = self.run_kh("clean", "run", "--yes")
        self.assert_rc(proc, 0)
        self.assertFalse((self.data / "run").exists())
        # share warning + removal
        proc = self.run_kh("clean", "share", "--yes")
        self.assert_rc(proc, 0)
        self.assertIn("non-harness", self.out(proc))
        self.assertFalse((self.data / "share").exists())
        # ssh explicit scope
        proc = self.run_kh("clean", "ssh", "--dry-run")
        self.assert_rc(proc, 0)
        self.assertTrue((self.data / "cache" / "ssh" / "id_ed25519").exists())
        proc = self.run_kh("clean", "ssh", "--yes")
        self.assert_rc(proc, 0)
        self.assertFalse((self.data / "cache" / "ssh").exists())

    def test_clean_temp_skips_active_locks_and_live_pids(self):
        self.seed_full()
        stale = self.write(self.data / "cache" / "tmp" / "stale.tmp", "old")
        live_pid = os.getpid()
        live = self.data / "cache" / "tmp" / f"kernel-{live_pid}-live"
        live.mkdir(parents=True)
        (live / "file").write_text("active")
        dead_pid = 4194000
        dead = self.data / "cache" / "tmp" / f"kernel-{dead_pid}-dead"
        dead.mkdir(parents=True)
        (dead / "file").write_text("stale")
        partial_live = self.write(
            self.data / "cache" / "pkgs" / "debian" / "trixie" / "amd64" /
            f"pkg.deb.part.{live_pid}", "part")
        unlocked = self.write(self.data / "cache" / "locks" /
                              "unlocked.lock", "")
        active = self.data / "cache" / "locks" / "active.lock"
        active.parent.mkdir(parents=True, exist_ok=True)
        fh = open(active, "a+")
        self.addCleanup(fh.close)
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        proc = self.run_kh("clean", "temp", "--yes")
        self.assert_rc(proc, 0)
        self.assertFalse(stale.exists())
        self.assertFalse(dead.exists())
        self.assertTrue(live.exists())
        self.assertTrue(partial_live.exists())
        self.assertFalse(unlocked.exists())
        self.assertTrue(active.exists())
        self.assertIn("active", self.out(proc))

    def test_clean_run_and_all_refuse_active_guest(self):
        self.seed_full()
        state = self.data / "run" / "active.json"
        self.write(state, json.dumps({"kernel": "active", "pid": os.getpid()}))
        log = self.write(self.data / "logs" / "keep.log", "keep")
        proc = self.run_kh("clean", "run", "--yes")
        self.assert_rc(proc, 1)
        self.assertIn("detached guest", self.out(proc))
        self.assertTrue(state.exists())
        proc = self.run_kh("clean", "all", "--yes")
        self.assert_rc(proc, 1)
        self.assertIn("detached guest", self.out(proc))
        self.assertTrue(state.exists())
        self.assertTrue(log.exists())

    def test_clean_all_requires_yes_and_preserves_ssh_pinned_unknown(self):
        legacy = self.seed_full()
        pinned = self.make_kernel(
            "debian-trixie-default-arm64-6.12.1-1", suffix="6.12.1-1",
            version="6.12.1-1", arch="arm64", release="trixie",
            pinned=True)
        unpinned_custom = self.make_kernel(
            "custom-remove", schema=1, custom=True, suffix="7.4",
            version="7.4")
        unknown = self.write(self.data / "unknown-runtime-file.txt", "keep")
        proc = self.run_kh("clean", "all")
        self.assert_rc(proc, 1)
        self.assertIn("--yes", self.out(proc))
        self.assertTrue((self.data / "logs").exists())
        proc = self.run_kh("clean", "all", "--dry-run")
        self.assert_rc(proc, 0)
        self.assertIn("would remove", self.out(proc))
        self.assertTrue((self.data / "logs").exists())
        proc = self.run_kh("clean", "all", "--yes")
        self.assert_rc(proc, 0)
        self.assertTrue(pinned.exists())
        self.assertTrue((pinned / ".pinned").exists())
        self.assertFalse(unpinned_custom.exists())
        self.assertFalse((self.data / "kernels" / legacy).exists())
        self.assertFalse((self.data / "logs").exists())
        self.assertFalse((self.data / "build").exists())
        self.assertFalse((self.data / "userland").exists())
        self.assertFalse((self.data / "run").exists())
        self.assertFalse((self.data / "share").exists())
        self.assertTrue((self.data / "cache" / "ssh" /
                         "id_ed25519").exists())
        self.assertTrue(unknown.exists())
        out = self.out(proc)
        self.assertIn("SSH keys preserved", out)
        self.assertIn("pinned", out)

    def test_clean_all_include_flags_combinations(self):
        for name, args, expect_pin_removed, expect_ssh_removed in (
            ("pinned", ["--include-pinned"], True, False),
            ("ssh", ["--include-ssh-keys"], False, True),
            ("both", ["--include-pinned", "--include-ssh-keys"], True, True),
        ):
            with self.subTest(name=name):
                data = self.tmp / f"data-{name}"
                data.mkdir()
                self.seed_full(data)
                pinned = self.make_kernel(
                    "debian-trixie-default-arm64-6.12.1-1",
                    suffix="6.12.1-1", version="6.12.1-1", arch="arm64",
                    release="trixie", pinned=True)
                proc = self.run_kh("clean", "all", "--yes", *args,
                                   data_dir=data)
                self.assert_rc(proc, 0)
                self.assertEqual(not pinned.exists(), expect_pin_removed)
                ssh = data / "cache" / "ssh" / "id_ed25519"
                self.assertEqual(not ssh.exists(), expect_ssh_removed)
                if expect_ssh_removed:
                    self.assertFalse((data / "cache").exists())
                else:
                    self.assertTrue((data / "cache" / "ssh").exists())

    def test_clean_all_refuses_active_lock(self):
        self.seed_full()
        lock = self.data / "cache" / "locks" / "held.lock"
        lock.parent.mkdir(parents=True, exist_ok=True)
        fh = open(lock, "a+")
        self.addCleanup(fh.close)
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        proc = self.run_kh("clean", "all", "--yes")
        self.assert_rc(proc, 1)
        self.assertIn("active harness lock", self.out(proc))
        self.assertTrue((self.data / "cache" / "pkgs").exists())
        proc = self.run_kh("clean", "packages", "--yes")
        self.assert_rc(proc, 1)
        self.assertTrue((self.data / "cache" / "pkgs").exists())

    def test_clean_path_safety_symlink_escape_and_dangerous_roots(self):
        self.seed_full()
        outside_file = self.write(self.tmp / "outside-file.txt", "outside")
        outside_dir = self.tmp / "outside-dir"
        outside_dir.mkdir()
        self.write(outside_dir / "keep.txt", "outside")
        evil = self.data / "logs" / "evil.log"
        evil.symlink_to(outside_file)
        proc = self.run_kh("clean", "logs", "--yes")
        self.assert_rc(proc, 0)
        self.assertTrue(outside_file.exists())
        self.assertEqual(outside_file.read_text(), "outside")
        self.assertIn("skipped", self.out(proc))
        self.assertIn("symlink escapes", self.out(proc))
        # Top-level target symlink escaping is refused/reported, not followed.
        shutil.rmtree(self.data / "cache" / "pkgs")
        (self.data / "cache" / "pkgs").symlink_to(outside_dir)
        proc = self.run_kh("clean", "packages", "--yes")
        self.assert_rc(proc, 0)
        self.assertTrue((outside_dir / "keep.txt").exists())
        self.assertIn("symlink escapes", self.out(proc))
        # Dangerous data roots fail without deleting anything.
        for bad_root in (Path("/"), Path.home(), REPO):
            with self.subTest(root=str(bad_root)):
                proc = self.run_kh("clean", "logs", "--dry-run",
                                   data_dir=bad_root)
                self.assert_rc(proc, 1)
                self.assertIn("refusing", self.out(proc))
        fake_repo = self.tmp / "fake-repo"
        (fake_repo / ".git").mkdir(parents=True)
        proc = self.run_kh("clean", "logs", "--dry-run",
                           data_dir=fake_repo)
        self.assert_rc(proc, 1)
        self.assertIn("refusing", self.out(proc))

    def test_clean_filter_and_option_errors(self):
        proc = self.run_kh("clean", "not-a-scope")
        self.assertEqual(proc.returncode, 2)
        proc = self.run_kh("clean", "logs", "--older-than", "bogus",
                           "--dry-run")
        self.assert_rc(proc, 1)
        self.assertIn("--older-than", self.out(proc))
        proc = self.run_kh("clean", "userland", "--arch", "arm64",
                           "--dry-run")
        self.assert_rc(proc, 1)
        self.assertIn("does not support", self.out(proc))
        proc = self.run_kh("clean", "logs", "--include-pinned", "--dry-run")
        self.assert_rc(proc, 1)
        self.assertIn("--include-pinned", self.out(proc))
        proc = self.run_kh("clean", "packages", "--include-ssh-keys",
                           "--dry-run")
        self.assert_rc(proc, 1)
        self.assertIn("--include-ssh-keys", self.out(proc))
        proc = self.run_kh("clean", "logs", "--arch", "mips",
                           "--dry-run")
        self.assert_rc(proc, 1)
        self.assertIn("unsupported architecture", self.out(proc))

    # -- pinning tests -----------------------------------------------------

    def test_pin_unpin_canonical_legacy_custom_reason(self):
        legacy = "trixie-6.12.1-1"
        kdir = self.make_kernel(legacy, schema=1, release="trixie",
                                suffix="6.12.1-1", version="6.12.1-1")
        manifest_hash = hashlib.sha256(
            (kdir / "manifest.json").read_bytes()).hexdigest()
        proc = self.run_kh("pin", "debian-trixie-default-amd64-6.12.1-1",
                           "--reason", "old release")
        self.assert_rc(proc, 0)
        marker = kdir / ".pinned"
        self.assertTrue(marker.exists())
        obj = json.loads(marker.read_text())
        self.assertEqual(obj["reason"], "old release")
        self.assertTrue(obj["pinned_at"])
        self.assertEqual(
            manifest_hash,
            hashlib.sha256((kdir / "manifest.json").read_bytes()).hexdigest())
        first_pinned_at = obj["pinned_at"]
        proc = self.run_kh("pin", legacy)
        self.assert_rc(proc, 0)
        self.assertIn("already pinned", self.out(proc))
        self.assertEqual(json.loads(marker.read_text())["pinned_at"],
                         first_pinned_at)
        proc = self.run_kh("pin", legacy, "--reason", "updated")
        self.assert_rc(proc, 0)
        updated = json.loads(marker.read_text())
        self.assertEqual(updated["reason"], "updated")
        self.assertEqual(updated["pinned_at"], first_pinned_at)
        proc = self.run_kh("unpin", "debian-trixie-default-amd64-6.12.1-1")
        self.assert_rc(proc, 0)
        self.assertFalse(marker.exists())
        proc = self.run_kh("unpin", legacy)
        self.assert_rc(proc, 0)
        self.assertIn("not pinned", self.out(proc))
        proc = self.run_kh("pin", "missing-kernel")
        self.assert_rc(proc, 1)
        self.assertIn("not fetched", self.out(proc))
        # Custom kernel alias resolution.
        custom = self.make_kernel("custom-7.4-rc6", schema=1, custom=True,
                                  suffix="7.4-rc6", version="7.4-rc6")
        proc = self.run_kh("pin", "custom-7.4-rc6", "--reason", "custom")
        self.assert_rc(proc, 0)
        self.assertTrue((custom / ".pinned").exists())
        proc = self.run_kh("unpin", "custom-7.4-rc6")
        self.assert_rc(proc, 0)
        self.assertFalse((custom / ".pinned").exists())

    def test_fetch_pin_reuse_and_keep_packages_alias(self):
        kdir = self.make_kernel("custom-pinme", schema=1, custom=True,
                                suffix="7.4", version="7.4")
        manifest_hash = hashlib.sha256(
            (kdir / "manifest.json").read_bytes()).hexdigest()
        proc = self.run_kh("fetch", "--id", "custom-pinme", "--pin",
                           "--pin-reason", "held")
        self.assert_rc(proc, 0)
        self.assertIn("already fetched", self.out(proc))
        marker = kdir / ".pinned"
        self.assertTrue(marker.exists())
        self.assertEqual(json.loads(marker.read_text())["reason"], "held")
        self.assertEqual(
            manifest_hash,
            hashlib.sha256((kdir / "manifest.json").read_bytes()).hexdigest())
        # --keep-packages is an alias for --keep-debs; reuse path stays safe.
        proc = self.run_kh("fetch", "--id", "custom-pinme",
                           "--keep-packages")
        self.assert_rc(proc, 0)
        self.assertIn("already fetched", self.out(proc))
        proc = self.run_kh("fetch", "--help")
        self.assert_rc(proc, 0)
        self.assertIn("--keep-packages", self.out(proc))

    def test_keep_packages_alias_and_fetch_pin_options_parse(self):
        mod = load_harness_module()
        captured = {}
        def fake_fetch(args):
            captured.update(vars(args))
        old_func = mod.cmd_fetch
        old_argv = sys.argv
        mod.cmd_fetch = fake_fetch
        try:
            for extra in (["--keep-debs"], ["--keep-packages"]):
                captured.clear()
                sys.argv = ["kernel-harness.py", "fetch", "--id", "x",
                            "--data-dir", str(self.data), *extra]
                mod.main()
                self.assertTrue(captured.get("keep_debs"), extra)
            captured.clear()
            sys.argv = ["kernel-harness.py", "fetch", "--id", "x",
                        "--pin", "--pin-reason", "why", "--data-dir",
                        str(self.data)]
            mod.main()
            self.assertTrue(captured.get("pin"))
            self.assertEqual(captured.get("pin_reason"), "why")
        finally:
            mod.cmd_fetch = old_func
            sys.argv = old_argv

    def test_atomic_install_preserves_pinned_marker(self):
        mod = load_harness_module()
        target = self.data / "kernels" / "k1"
        self.write(target / "manifest.json", '{"old": true}')
        marker_data = json.dumps({"schema": 1, "pinned": True,
                                  "reason": "keep"})
        self.write(target / ".pinned", marker_data)
        staging = self.data / "cache" / "tmp" / "stage-k1"
        self.write(staging / "manifest.json", '{"new": true}')
        mod.atomic_install_dir(staging, target, self.data)
        self.assertEqual((target / "manifest.json").read_text(),
                         '{"new": true}')
        self.assertTrue((target / ".pinned").exists())
        self.assertEqual((target / ".pinned").read_text(), marker_data)

    def test_replacement_and_duplicate_prune_skip_pinned(self):
        mod = load_harness_module()
        pinned = self.make_kernel(
            "debian-trixie-default-amd64-6.12.0-1", suffix="6.12.0-1",
            version="6.12.0-1", release="trixie", pinned=True)
        unpinned = self.make_kernel(
            "debian-trixie-default-amd64-6.11.9-1", suffix="6.11.9-1",
            version="6.11.9-1", release="trixie")
        new = self.make_kernel(
            "debian-trixie-default-amd64-6.12.2-1", suffix="6.12.2-1",
            version="6.12.2-1", release="trixie")
        identity = mod.Identity("debian", "trixie", "default", "generic",
                                "amd64")
        removed = mod.cleanup_previous_identity_extractions(
            self.data, identity, new.name)
        self.assertNotIn(pinned, removed)
        self.assertIn(unpinned, removed)
        self.assertTrue(pinned.exists())
        self.assertTrue(new.exists())
        # Duplicate prune keeps pinned and newest; removes only unpinned old.
        old_unpinned = self.make_kernel(
            "debian-trixie-default-amd64-6.11.8-1", suffix="6.11.8-1",
            version="6.11.8-1", release="trixie")
        proc = self.run_kh("prune", "--dry-run")
        self.assert_rc(proc, 0)
        out = self.out(proc)
        self.assertIn(str(old_unpinned), out)
        self.assertNotIn(f"would remove: {pinned}", out)
        self.assertIn(f"skipped: {pinned}", out)
        proc = self.run_kh("prune")
        self.assert_rc(proc, 0)
        self.assertFalse(old_unpinned.exists())
        self.assertTrue(pinned.exists())
        self.assertTrue(new.exists())
        # --include-pinned allows pruning pinned duplicates.
        proc = self.run_kh("prune", "--include-pinned")
        self.assert_rc(proc, 0)
        self.assertFalse(pinned.exists())
        self.assertTrue(new.exists())

    # -- prune --unpublished tests ----------------------------------------

    def test_prune_unpublished_offline_online_and_pin_rules(self):
        k_published = self.make_kernel(
            "debian-trixie-default-amd64-6.12.1-1", suffix="6.12.1-1",
            version="6.12.1-1", release="trixie")
        k_unpub = self.make_kernel(
            "debian-trixie-default-amd64-6.11.9-1", suffix="6.11.9-1",
            version="6.11.9-1", release="trixie")
        k_pinned = self.make_kernel(
            "debian-trixie-default-amd64-6.11.8-1", suffix="6.11.8-1",
            version="6.11.8-1", release="trixie", pinned=True)
        k_custom = self.make_kernel(
            "custom-7.4-rc6", schema=1, custom=True, suffix="7.4-rc6",
            version="7.4-rc6")
        build = self.write(self.data / "build" / "keep" / "patched" / "m",
                           "build")
        log = self.write(self.data / "logs" / "keep.log", "log")
        userland = self.write(self.data / "userland" / "patched" /
                              "root" / "bin", "ul")
        self.write_debian_index(release="trixie", suffix="6.12.1-1")
        proc = self.run_kh("prune", "--unpublished", "--offline",
                           "--dry-run")
        self.assert_rc(proc, 0)
        out = self.out(proc)
        self.assertIn("would remove", out)
        self.assertIn(str(k_unpub), out)
        self.assertIn("skipped", out)
        self.assertIn("pinned", out)
        self.assertTrue(k_unpub.exists())
        # Online-like path uses the fresh cache without network.
        proc = self.run_kh("prune", "--unpublished")
        self.assert_rc(proc, 0)
        self.assertFalse(k_unpub.exists())
        for kept in (k_published, k_pinned, k_custom, build, log, userland):
            self.assertTrue(kept.exists(), str(kept))
        # Pinned unpublished entries are removed only with --include-pinned.
        proc = self.run_kh("prune", "--unpublished", "--offline",
                           "--include-pinned")
        self.assert_rc(proc, 0)
        self.assertFalse(k_pinned.exists())
        self.assertTrue(k_published.exists())
        self.assertTrue(k_custom.exists())
        # Offline must not be accepted without --unpublished.
        proc = self.run_kh("prune", "--offline")
        self.assert_rc(proc, 1)
        self.assertIn("--unpublished", self.out(proc))
        proc = self.run_kh("prune", "--unpublished", "--offline",
                           "--refresh")
        self.assert_rc(proc, 1)
        self.assertIn("--offline", self.out(proc))

    def test_prune_unpublished_offline_uses_stale_cache_without_network(self):
        k_pub = self.make_kernel(
            "debian-trixie-default-amd64-6.12.1-1", suffix="6.12.1-1",
            version="6.12.1-1", release="trixie")
        k_unpub = self.make_kernel(
            "debian-trixie-default-amd64-6.11.9-1", suffix="6.11.9-1",
            version="6.11.9-1", release="trixie")
        old = time.time() - 3 * 86400
        self.write_debian_index(release="trixie", suffix="6.12.1-1",
                                mtime=old)
        proc = self.run_kh("prune", "--unpublished", "--offline", "--dry-run")
        self.assert_rc(proc, 0)
        self.assertIn(str(k_unpub), self.out(proc))
        proc = self.run_kh("prune", "--unpublished", "--offline")
        self.assert_rc(proc, 0)
        self.assertFalse(k_unpub.exists())
        self.assertTrue(k_pub.exists())

    def test_prune_unpublished_missing_corrupt_and_unavailable_sources(self):
        k_missing = self.make_kernel(
            "debian-bullseye-default-amd64-5.10.1-1", suffix="5.10.1-1",
            version="5.10.1-1", release="bullseye")
        proc = self.run_kh("prune", "--unpublished", "--offline")
        self.assert_rc(proc, 0)
        self.assertIn("skipped: source", self.out(proc))
        self.assertIn("offline", self.out(proc))
        self.assertTrue(k_missing.exists())
        # Corrupt cache is unverified, never unpublished.
        k_corrupt = self.make_kernel(
            "ubuntu-24.04-ga-amd64-6.8.0-1-generic", suffix="6.8.0-1-generic",
            version="6.8.0-1", distro="ubuntu", release="24.04",
            stream="ga", arch="amd64", extra={"series": "noble"})
        path = (self.data / "cache" / "index" / "ubuntu" / "24.04" /
                "amd64" / "ga.json")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{not json")
        proc = self.run_kh("prune", "--unpublished", "--offline")
        self.assert_rc(proc, 0)
        self.assertIn("skipped: source", self.out(proc))
        self.assertTrue(k_corrupt.exists())
        # Unavailable online source (RHEL unconfigured) is skipped, not
        # treated as unpublished; no network is attempted.
        k_rhel = self.make_kernel(
            "rhel-9-default-amd64-5.14.0-1.el9.x86_64",
            suffix="5.14.0-1.el9.x86_64", version="5.14.0-1.el9",
            distro="rhel", release="9", stream="default", arch="amd64")
        proc = self.run_kh("prune", "--unpublished", "--distro", "rhel")
        self.assert_rc(proc, 0)
        self.assertIn("skipped: source", self.out(proc))
        self.assertTrue(k_rhel.exists())
        # A successfully loaded index with zero candidates is verified empty:
        # its unpublished extraction can be removed offline.
        data2 = self.tmp / "data-empty"
        data2.mkdir()
        self.data = data2
        k_empty = self.make_kernel(
            "debian-trixie-default-amd64-6.12.9-1", suffix="6.12.9-1",
            version="6.12.9-1", release="trixie")
        self.write_debian_index(data2, release="trixie", packages={})
        proc = self.run_kh("prune", "--unpublished", "--offline",
                           data_dir=data2)
        self.assert_rc(proc, 0)
        self.assertFalse(k_empty.exists())
        self.assertNotIn("skipped: source", self.out(proc))
        # The same empty verified index behavior applies to RPM adapters.
        data3 = self.tmp / "data-empty-fedora"
        data3.mkdir()
        self.data = data3
        k_f44 = self.make_kernel(
            "fedora-44-default-amd64-7.3.11-200.fc44.x86_64",
            suffix="7.3.11-200.fc44.x86_64", version="7.3.11-200.fc44",
            distro="fedora", release="44", stream="default",
            arch="amd64")
        idx = (data3 / "cache" / "index" / "fedora" / "44" / "amd64" /
               "default.json")
        idx.parent.mkdir(parents=True, exist_ok=True)
        idx.write_text(json.dumps({
            "schema": 1, "distro": "fedora", "release": "44",
            "stream": "default", "arch": "amd64",
            "suite": "44-default", "fetched": int(time.time()),
            "source": {}, "packages": {}}))
        proc = self.run_kh("prune", "--unpublished", "--offline",
                           data_dir=data3)
        self.assert_rc(proc, 0)
        self.assertFalse(k_f44.exists())
        self.assertNotIn("skipped: source", self.out(proc))

    # -- list indicator ----------------------------------------------------

    def test_list_pin_indicator_canonical_and_legacy(self):
        self.write_debian_index(release="trixie", suffix="6.12.1-1")
        self.make_kernel("debian-trixie-default-amd64-6.12.1-1",
                         suffix="6.12.1-1", version="6.12.1-1",
                         release="trixie")
        proc = self.run_kh("list", "--distro", "debian", "--suite",
                           "trixie", "--arch", "amd64")
        self.assert_rc(proc, 0)
        lines = [l for l in proc.stdout.splitlines() if l.strip()]
        self.assertTrue(lines[0].rstrip().endswith("PIN"))
        row = next(l for l in lines if
                   "debian-trixie-default-generic-amd64-6.12.1-1" in l)
        self.assertIn("debian-trixie-default-amd64-6.12.1-1", row)
        self.assertTrue(row.rstrip().endswith("-"))
        proc = self.run_kh("pin", "trixie-6.12.1-1")
        self.assert_rc(proc, 0)
        proc = self.run_kh("list", "--distro", "debian", "--suite",
                           "trixie", "--arch", "amd64")
        self.assert_rc(proc, 0)
        row = next(l for l in proc.stdout.splitlines() if
                   "debian-trixie-default-generic-amd64-6.12.1-1" in l)
        self.assertTrue(row.rstrip().endswith("yes"), row)


if __name__ == "__main__":
    unittest.main()
