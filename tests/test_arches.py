#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Fixture tests for additional architectures."""

import gzip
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
        "kh_arches_tested", HARNESS)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


ARCH_ELF = {
    # arch: (class, data, machine, flags)
    "amd64": (2, 1, 62, 0),
    "arm64": (2, 1, 183, 0),
    "riscv64": (2, 1, 243, 0),
    "ppc64le": (2, 1, 21, 0),
    "s390x": (2, 2, 22, 0),
    "armhf": (1, 1, 40, 0x05000000),
    "i386": (1, 1, 3, 0),
}


def elf_header(arch="amd64", **override):
    cls, data, machine, flags = override.get(
        "spec", ARCH_ELF[arch])
    if "cls" in override:
        cls = override["cls"]
    if "data" in override:
        data = override["data"]
    if "machine" in override:
        machine = override["machine"]
    if "flags" in override:
        flags = override["flags"]
    endian = "<" if data == 1 else ">"
    ident = bytearray(16)
    ident[0:4] = b"\x7fELF"
    ident[4] = cls
    ident[5] = data
    ident[6] = 1
    if cls == 2:
        hdr = bytearray(64)
        hdr[0:16] = ident
        struct.pack_into(endian + "H", hdr, 16, 1)
        struct.pack_into(endian + "H", hdr, 18, machine)
        struct.pack_into(endian + "I", hdr, 20, 1)
        struct.pack_into(endian + "I", hdr, 36, flags)
        struct.pack_into(endian + "H", hdr, 52, 64)
        struct.pack_into(endian + "H", hdr, 58, 64)
        return bytes(hdr)
    hdr = bytearray(52)
    hdr[0:16] = ident
    struct.pack_into(endian + "H", hdr, 16, 1)
    struct.pack_into(endian + "H", hdr, 18, machine)
    struct.pack_into(endian + "I", hdr, 20, 1)
    struct.pack_into(endian + "I", hdr, 36, flags)
    struct.pack_into(endian + "H", hdr, 40, 52)
    struct.pack_into(endian + "H", hdr, 46, 40)
    return bytes(hdr)


def elf_module(arch="amd64", vermagic=None):
    cls, data, machine, flags = ARCH_ELF[arch]
    endian = "<" if data == 1 else ">"
    ident = bytearray(16)
    ident[0:4] = b"\x7fELF"
    ident[4] = cls
    ident[5] = data
    ident[6] = 1
    raw_modinfo = b""
    if vermagic is not None:
        raw_modinfo = b"vermagic=" + vermagic.encode() + b"\0name=test\0"
    padded = raw_modinfo + b"\0" * ((4 - len(raw_modinfo) % 4) % 4)
    shstr = b"\0.modinfo\0.shstrtab\0"
    if cls == 2:
        ehsize, shentsize = 64, 64
        sh_fmt = endian + "IIQQQQIIQQ"
    else:
        ehsize, shentsize = 52, 40
        sh_fmt = endian + "IIIIIIIIII"
    modinfo_off = ehsize
    shstr_off = modinfo_off + len(padded)
    shoff = shstr_off + len(shstr)
    align = 8 if cls == 2 else 4
    shoff += (-shoff) % align
    data_bytes = bytearray(shoff + shentsize * 3)
    data_bytes[0:16] = ident
    struct.pack_into(endian + "H", data_bytes, 16, 1)
    struct.pack_into(endian + "H", data_bytes, 18, machine)
    struct.pack_into(endian + "I", data_bytes, 20, 1)
    struct.pack_into(endian + "I", data_bytes, 36, flags)
    if cls == 2:
        struct.pack_into(endian + "Q", data_bytes, 40, shoff)
        struct.pack_into(endian + "H", data_bytes, 52, 64)
        struct.pack_into(endian + "H", data_bytes, 58, 64)
        struct.pack_into(endian + "H", data_bytes, 60, 3)
        struct.pack_into(endian + "H", data_bytes, 62, 2)
    else:
        struct.pack_into(endian + "I", data_bytes, 32, shoff)
        struct.pack_into(endian + "H", data_bytes, 40, 52)
        struct.pack_into(endian + "H", data_bytes, 46, 40)
        struct.pack_into(endian + "H", data_bytes, 48, 3)
        struct.pack_into(endian + "H", data_bytes, 50, 2)
    data_bytes[modinfo_off:modinfo_off + len(padded)] = padded
    data_bytes[shstr_off:shstr_off + len(shstr)] = shstr

    def sh(idx, name_off, sh_type, offset, size, align=1):
        base = shoff + idx * shentsize
        if cls == 2:
            struct.pack_into(sh_fmt, data_bytes, base, name_off, sh_type,
                             0, 0, offset, size, 0, 0, align, 0)
        else:
            struct.pack_into(sh_fmt, data_bytes, base, name_off, sh_type,
                             0, 0, offset, size, 0, 0, align, 0)

    sh(1, 1, 1, modinfo_off, len(raw_modinfo))
    sh(2, 10, 3, shstr_off, len(shstr))
    return bytes(data_bytes)


class ArchTestBase(unittest.TestCase):
    def setUp(self):
        self.mod = load_harness_module()
        self.tmp = Path(tempfile.mkdtemp(prefix="kh-arches-"))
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
                    "RHEL_PASSWORD", "KERNEL_HARNESS_RECIPE"):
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

    def write_index(self, distro, release, stream, arch, packages):
        if isinstance(packages, list):
            packages = {p["Package"]: p for p in packages}
        suite = release if stream == "default" else f"{release}-{stream}"
        if stream == "backports" and distro == "debian":
            suite = f"{release}-backports"
        path = (self.data / "cache" / "index" / distro / release / arch /
                f"{stream}.json")
        self.write(path, json.dumps({
            "schema": 1, "distro": distro, "release": release,
            "stream": stream, "arch": arch, "suite": suite,
            "fetched": int(time.time()),
            "source": {"type": "fixture", "available": True},
            "packages": packages,
        }))
        return path

    def debian_pkg(self, name, arch):
        return {name: {
            "Package": name, "Version": "6.12.1-1",
            "Architecture": arch,
            "Filename": f"pool/main/l/linux/{name}.deb",
            "Size": "1", "SHA256": "0" * 64, "Depends": "",
            "Description": "fixture",
        }}

    def make_kernel(self, dir_id, arch="riscv64", release="trixie",
                    flavor="generic", stream="default", distro="debian",
                    suffix="6.12.1-1"):
        kdir = self.data / "kernels" / dir_id
        self.write(kdir / "root/usr/src/linux-headers/Makefile", "#\n")
        self.write(kdir / "vmlinuz", b"fake")
        canonical = f"{distro}-{release}-{stream}-{flavor}-{arch}-{suffix}"
        self.write(kdir / "manifest.json", json.dumps({
            "schema": 2, "id": dir_id, "canonical_id": canonical,
            "legacy_ids": [], "distro": distro, "release": release,
            "stream": stream, "flavor": flavor, "arch": arch,
            "distro_arch": arch,
            "identity": [distro, release, stream, flavor, arch],
            "suite": release, "suffix": suffix, "version": "6.12.1-1",
            "vmlinuz": str(kdir / "vmlinuz"),
            "root": str(kdir / "root"),
            "linux_src": str(kdir / "root/usr/src/linux-headers"),
            "linux_obj": str(kdir / "root/usr/src/linux-headers"),
            "packages": [], "fixed_files": 0, "fetched": int(time.time()),
        }))
        return kdir

    def test_canonical_arch_aliases_and_errors(self):
        mod = self.mod
        expect = {
            "x86_64": "amd64", "x86-64": "amd64", "aarch64": "arm64",
            "riscv": "riscv64", "rv64": "riscv64",
            "ppc64el": "ppc64le", "powerpc64le": "ppc64le",
            "arm32": "armhf", "armv7l": "armhf", "armv7": "armhf",
            "x86": "i386", "i686": "i386", "ia32": "i386",
        }
        for alias, arch in expect.items():
            self.assertEqual(mod.canonical_arch(alias), arch)
        self.assertEqual(
            mod.parse_arch_args(["rv64,riscv,x86", "ppc64el"]),
            ["riscv64", "i386", "ppc64le"])
        with self.assertRaises(mod.HarnessError) as cm:
            mod.canonical_arch("mips64")
        self.assertIn("unsupported architecture", str(cm.exception))
        for arch in ("amd64", "arm64", "riscv64", "ppc64le", "s390x",
                     "armhf", "i386"):
            self.assertIn(arch, str(cm.exception))

    def test_arch_profile_fields_rootfs_qemu_and_images(self):
        mod = self.mod
        rootfs = mod.ARCH_ROOTFS_PROFILES
        qemu = mod.QEMU_ARCH_PROFILES
        self.assertEqual(rootfs["riscv64"]["triplet"], "riscv64-linux-gnu")
        self.assertEqual(rootfs["ppc64le"]["loader_name"], "ld64.so.2")
        self.assertEqual(rootfs["s390x"]["console"], "ttyS0")
        self.assertEqual(rootfs["armhf"]["console"], "ttyAMA0")
        self.assertEqual(rootfs["i386"]["triplet"], "i686-linux-gnu")
        self.assertEqual(mod.arch_cache_root(self.data, "riscv64"),
                         self.data / "cache" / "riscv64")
        self.assertEqual(mod.arch_cache_root(self.data, "amd64"),
                         self.data / "cache")
        for arch in ("riscv64", "ppc64le", "s390x", "armhf", "i386"):
            prof = rootfs[arch]
            self.assertTrue(prof["lib_dirs"])
            self.assertTrue(prof["loader_name"])
            self.assertTrue(prof["console"])
            self.assertEqual(prof["cache_subdir"], arch)
            dirs = mod.rootfs_dirs_for_arch(arch)
            self.assertIn(prof["loader_dir"], dirs)
            devs = mod.guest_devices_for_arch(arch)
            self.assertIn(prof["tty_device"], devs)
            self.assertIn(f"{prof['console']}::respawn:/bin/sh -l",
                          mod.inittab_shell_for_arch(arch))
            self.assertIn(prof["triplet"], mod.rc_s_for_arch(arch))
        self.assertEqual(qemu["riscv64"]["binary"], "qemu-system-riscv64")
        self.assertEqual(qemu["ppc64le"]["machine"], "pseries")
        self.assertEqual(qemu["ppc64le"]["cpu"], "power9")
        self.assertEqual(qemu["s390x"]["net_device"], "virtio-net-ccw")
        self.assertEqual(qemu["s390x"]["share_style"], "ccw")
        self.assertEqual(qemu["armhf"]["cpu"], "cortex-a15")
        self.assertEqual(qemu["i386"]["binary"], "qemu-system-i386")
        for arch in ("riscv64", "ppc64le", "s390x", "armhf", "i386"):
            self.assertIn(arch, mod.ARCH_IMAGE_PROFILES)
            self.assertEqual(mod.effective_qemu_timeout(arch, "run", None),
                             qemu[arch]["default_run_timeout"])
            self.assertEqual(mod.effective_qemu_timeout(arch, "run", 42), 42)
        self.assertNotIn("virtio_pci",
                         mod.guest_modules_for_arch("s390x"))
        self.assertIn("virtio_pci", mod.guest_modules_for_arch("amd64"))
        self.assertEqual(
            mod.normalize_boot_requested(["loop"], arch="s390x")[-1],
            "loop")
        self.assertIn("virtio_net",
                      mod.normalize_boot_requested(arch="s390x"))

    def test_cross_toolchain_profiles_preflight_and_qemu_hints(self):
        mod = self.mod
        for arch, prefix in (
                ("riscv64", "riscv64-linux-gnu-"),
                ("ppc64le", "powerpc64le-linux-gnu-"),
                ("s390x", "s390x-linux-gnu-"),
                ("armhf", "arm-linux-gnueabihf-"),
                ("i386", "i686-linux-gnu-")):
            with mock.patch.object(mod, "host_arch",
                                   return_value="amd64"):
                cmds = mod.arch_toolchain_commands(arch)
            self.assertEqual(cmds["gcc"], prefix + "gcc")
            self.assertEqual(cmds["ld"], prefix + "ld")
            spec = mod.CROSS_TOOLCHAINS[arch]
            self.assertTrue(spec["packages"])
            self.assertTrue(spec["libc_packages"])
            self.assertTrue(spec["versioned_packages"])
        with mock.patch.object(mod, "host_arch", return_value="amd64"), \
                mock.patch.object(mod, "shutil") as msh:
            msh.which.return_value = None
            with self.assertRaises(mod.HarnessError) as cm:
                mod.preflight_arch_cc("s390x")
            self.assertIn("s390x-linux-gnu-gcc", str(cm.exception))
            self.assertIn("gcc-s390x-linux-gnu", str(cm.exception))
            self.assertIn("libc6-dev-s390x-cross", str(cm.exception))
            with self.assertRaises(mod.HarnessError) as cm:
                mod.preflight_qemu("riscv64")
            self.assertIn("qemu-system-riscv64", str(cm.exception))
            self.assertIn("qemu-system-misc", str(cm.exception))
            msh.which.return_value = "/usr/bin/qemu-system-riscv64"
            with mock.patch.object(mod, "qemu_firmware_path",
                                   return_value=None):
                with self.assertRaises(mod.HarnessError) as cm:
                    mod.preflight_qemu("riscv64")
                self.assertIn("OpenSBI", str(cm.exception))
                self.assertIn("opensbi", str(cm.exception))
            for arch, pkg in (
                    ("ppc64le", "qemu-system-ppc"),
                    ("s390x", "qemu-system-misc"),
                    ("armhf", "qemu-system-arm"),
                    ("i386", "qemu-system-x86")):
                msh.which.return_value = None
                with self.assertRaises(mod.HarnessError) as cm:
                    mod.preflight_qemu(arch)
                self.assertIn(pkg, str(cm.exception))
        tc = {"mode": "cross", "kernel_arch": "ppc64le",
              "host_arch": "amd64", "cc": "powerpc64le-linux-gnu-gcc",
              "ld": "powerpc64le-linux-gnu-ld",
              "as": "powerpc64le-linux-gnu-as",
              "ar": "powerpc64le-linux-gnu-ar",
              "objcopy": "powerpc64le-linux-gnu-objcopy",
              "objdump": "powerpc64le-linux-gnu-objdump",
              "nm": "powerpc64le-linux-gnu-nm",
              "strip": "powerpc64le-linux-gnu-strip",
              "readelf": "powerpc64le-linux-gnu-readelf",
              "host_cc": "gcc", "cross_compile":
                  "powerpc64le-linux-gnu-", "kbuild_arch": "powerpc"}
        env, _meta = mod.build_env(tc, stage="make")
        self.assertNotIn("-e", env["MAKEFLAGS"].split())
        self.assertIn("CC=powerpc64le-linux-gnu-gcc", env["MAKEFLAGS"])
        self.assertIn("HOSTCC=gcc", env["MAKEFLAGS"])
        self.assertIn("-fpatchable-function-entry=0", env["KCFLAGS"])
        riscv = dict(tc, kernel_arch="riscv64", cc="riscv64-linux-gnu-gcc",
                     cross_compile="riscv64-linux-gnu-",
                     kbuild_arch="riscv")
        env_r, _ = mod.build_env(riscv, stage="make")
        self.assertNotIn("KCFLAGS", env_r)

    def test_elf_machine_and_verify_elf_arch(self):
        mod = self.mod
        pairs = [
            ("amd64", "x86_64"), ("arm64", "aarch64"),
            ("riscv64", "riscv64"), ("ppc64le", "ppc64le"),
            ("s390x", "s390x"), ("armhf", "armhf"), ("i386", "i386"),
        ]
        for arch, machine in pairs:
            path = self.write(self.tmp / f"{arch}.ko", elf_module(arch))
            self.assertEqual(mod._elf_machine(path), machine)
            self.assertEqual(mod.elf_arch_of(path), arch)
            mod.verify_elf_arch(path, arch, "test")
            self.assertEqual(mod.ELF_ARCH_BY_MACHINE[machine], arch)
        bad = {
            "ppc64-be": (2, 2, 21, 0),
            "s390x-le": (2, 1, 22, 0),
            "riscv-be": (2, 2, 243, 0),
            "riscv32": (1, 1, 243, 0),
            "i386-be": (1, 2, 3, 0),
            "arm-be": (1, 2, 40, 0),
            "arm-eabi-old": (1, 1, 40, 0x01000000),
        }
        for name, (cls, data, machine, flags) in bad.items():
            path = self.write(
                self.tmp / f"{name}.ko",
                elf_header(cls=cls, data=data, machine=machine,
                           flags=flags))
            self.assertIsNone(mod.ELF_ARCH_BY_MACHINE.get(
                mod._elf_machine_bytes(path.read_bytes())))
            with self.assertRaises(mod.HarnessError):
                mod.verify_elf_arch(path, "riscv64", "bad")
        path = self.write(self.tmp / "s390x-v.ko", elf_module("s390x"))
        mod.verify_elf_arch(path, "s390x", "test")

    def test_new_arch_module_arch_and_vermagic_validation(self):
        mod = self.mod
        for arch in ("riscv64", "ppc64le", "s390x", "armhf", "i386"):
            rel = f"6.12.1-1-{arch}"
            path = self.write(
                self.tmp / f"{arch}.ko",
                elf_module(arch, vermagic=rel + " SMP modversions"))
            mod.validate_built_module(path, arch, rel, "module")
            with self.assertRaises(mod.HarnessError) as cm:
                mod.validate_built_module(path, "amd64", None, "module")
            self.assertIn("expected amd64", str(cm.exception))
            with self.assertRaises(mod.HarnessError) as cm:
                mod.validate_built_module(
                    path, arch, "6.12.2-1-" + arch, "module")
            self.assertIn("vermagic", str(cm.exception))

    def test_image_format_detection_and_normalization(self):
        mod = self.mod
        bz = bytearray(0x210)
        bz[0x202:0x206] = b"HdrS"
        arm_z = bytearray(0x100)
        arm_z[0:2] = b"MZ"
        arm_z[0x24:0x28] = b"\x18\x28\x6f\x01"
        pe_riscv = bytearray(0x100)
        pe_riscv[0:2] = b"MZ"
        pe_riscv[0x38:0x3c] = b"RSC\x05"
        s390 = b"\x00\x08" + b"\0" * 100
        self.assertEqual(
            mod._detect_vmlinuz_format_bytes(bytes(bz)), "bzImage")
        self.assertEqual(
            mod._detect_vmlinuz_format_bytes(bytes(arm_z)), "arm-zImage")
        self.assertEqual(
            mod._detect_vmlinuz_format_bytes(bytes(pe_riscv)),
            "pe-riscv64")
        self.assertEqual(
            mod._detect_vmlinuz_format_bytes(b"MZ" + b"\0" * 100),
            "efi-pe")
        self.assertEqual(
            mod._detect_vmlinuz_format_bytes(s390), "s390-image")
        for arch in ("riscv64", "ppc64le", "s390x", "armhf", "i386"):
            self.assertEqual(
                mod._detect_vmlinuz_format_bytes(elf_header(arch)),
                "elf-" + arch)
        self.assertEqual(
            mod._detect_vmlinuz_format_bytes(
                b"\0" * 0x38 + b"ARM\x64"), "arm64-image")
        riscv = (b"MZ" + b"\0" * 0x36 + b"RSC\x05" + b"\0" * 64)
        out, steps, detected = mod.normalize_kernel_image_bytes(
            "riscv64", riscv, "riscv-test")
        self.assertEqual((out, detected), (riscv, "pe-riscv64"))
        self.assertEqual(steps, [])
        gz = gzip.compress(elf_header("ppc64le"))
        out, steps, detected = mod.normalize_kernel_image_bytes(
            "ppc64le", gz, "ppc-gz")
        self.assertEqual(detected, "elf-ppc64le")
        self.assertEqual(steps[0]["compression"], "gzip")
        self.assertNotEqual(out, gz)
        with self.assertRaises(mod.HarnessError) as cm:
            mod.normalize_kernel_image_bytes(
                "i386", bytes(arm_z), "wrong")
        self.assertIn("unsupported i386 kernel image format",
                      str(cm.exception))
        # arm64 normalization remains unchanged.
        arm64 = bytearray(64)
        arm64[0x38:0x3c] = b"ARM\x64"
        out, _steps, detected = mod.normalize_kernel_image_bytes(
            "arm64", bytes(arm64), "arm64-test")
        self.assertEqual(detected, "arm64-image")
        self.assertEqual(out, bytes(arm64))

    def test_kernel_boot_image_metadata_new_arches(self):
        mod = self.mod
        for arch in ("riscv64", "ppc64le", "s390x", "armhf", "i386"):
            kdir = self.tmp / f"k-{arch}"
            kdir.mkdir()
            img = self.write(kdir / "vmlinuz", elf_header(arch))
            km = {"id": f"test-{arch}", "_kernel_dir": str(kdir),
                  "arch": arch, "vmlinuz": str(img)}
            boot, meta = mod.kernel_boot_image(self.data, km, arch)
            self.assertEqual(boot, str(img))
            self.assertEqual(meta["detected_format"], "elf-" + arch)
            self.assertFalse(meta["normalized"])
            self.assertTrue(Path(meta["metadata_path"]).is_file())

    def test_adapter_arch_mapping_and_validation(self):
        mod = self.mod
        deb = mod.get_adapter("debian")
        for arch, repo, pkg in (
                ("riscv64", "riscv64", "riscv64"),
                ("ppc64le", "ppc64el", "powerpc64le"),
                ("s390x", "s390x", "s390x"),
                ("armhf", "armhf", "armmp"),
                ("i386", "i386", "686")):
            self.assertEqual(deb.repo_arch(arch), repo)
            self.assertEqual(deb.package_arch(arch), pkg)
        for arch, release in (("riscv64", "trixie"),
                              ("ppc64le", "trixie"),
                              ("s390x", "trixie"),
                              ("armhf", "trixie"),
                              ("i386", "bookworm")):
            self.assertEqual(deb.validate_arch(arch, release=release), arch)
        for arch, release in (("riscv64", "bookworm"),
                              ("i386", "trixie"),
                              ("riscv64", "experimental")):
            with self.assertRaises(mod.HarnessError) as cm:
                deb.validate_arch(arch, release=release)
            self.assertIn("is not supported for Debian release",
                          str(cm.exception))
        ubu = mod.get_adapter("ubuntu")
        for arch, repo in (("riscv64", "riscv64"),
                           ("ppc64le", "ppc64el"), ("s390x", "s390x"),
                           ("armhf", "armhf")):
            self.assertEqual(ubu.repo_arch(arch), repo)
            self.assertEqual(ubu.repo_base(arch),
                             "https://ports.ubuntu.com/ubuntu-ports")
        with self.assertRaises(mod.HarnessError) as cm:
            ubu.validate_arch("i386")
        self.assertIn("i386", str(cm.exception))
        fed = mod.get_adapter("fedora")
        self.assertEqual(fed.validate_arch("amd64"), "amd64")
        for arch in ("riscv64", "ppc64le", "s390x", "armhf", "i386"):
            with self.assertRaises(mod.HarnessError) as cm:
                fed.validate_arch(arch)
            self.assertIn("not supported for fedora", str(cm.exception))
        for name in ("almalinux", "rocky"):
            ad = mod.get_adapter(name)
            for arch, repo in (("ppc64le", "ppc64le"),
                               ("s390x", "s390x")):
                self.assertEqual(ad.validate_arch(arch), arch)
                self.assertEqual(ad.repo_arch(arch), repo)
            for arch in ("riscv64", "armhf", "i386"):
                with self.assertRaises(mod.HarnessError) as cm:
                    ad.validate_arch(arch)
                self.assertIn("not supported", str(cm.exception))
        repos = mod._rhel_repos_for_major(
            {"mode": "base",
             "base": "https://example.test/rhel"},
             "9", "ppc64le")
        self.assertEqual([r[1] for r in repos], [
            "https://example.test/rhel/9/BaseOS/ppc64le/os",
            "https://example.test/rhel/9/AppStream/ppc64le/os"])
        repos = mod._rhel_repos_for_major(
            {"mode": "base",
             "base": "https://example.test/rhel/{major}/{repo}/{arch}/os"},
            "9", "s390x")
        self.assertEqual([r[1] for r in repos], [
            "https://example.test/rhel/9/BaseOS/s390x/os",
            "https://example.test/rhel/9/AppStream/s390x/os"])
        with self.assertRaises(mod.HarnessError):
            mod._rhel_repos_for_major({"mode": "base"}, "9", "riscv64")

    def test_list_default_skips_unpublished_arch_and_explicit_errors(self):
        arches = ("amd64", "arm64", "riscv64", "ppc64le", "s390x",
                  "armhf")
        for stream in ("default", "backports"):
            for arch in arches:
                self.write_index("debian", "trixie", stream, arch, {})
        self.write_index(
            "debian", "trixie", "default", "amd64",
            self.debian_pkg("linux-image-6.12.1-1-amd64", "amd64"))
        self.write_index(
            "debian", "trixie", "default", "riscv64",
            self.debian_pkg("linux-image-6.12.1-1-riscv64", "riscv64"))
        proc = self.run_kh("list", "--distro", "debian", "--release",
                           "trixie")
        self.assertEqual(proc.returncode, 0, self.out(proc))
        self.assertIn("warning: skipping debian trixie", self.out(proc))
        self.assertIn("i386", self.out(proc))
        self.assertIn("debian-trixie-default-generic-amd64-6.12.1-1",
                      self.out(proc))
        proc = self.run_kh("list", "--distro", "debian", "--release",
                           "trixie", "--stream", "default", "--arch",
                           "rv64")
        self.assertEqual(proc.returncode, 0, self.out(proc))
        self.assertIn("debian-trixie-default-generic-riscv64-6.12.1-1",
                      self.out(proc))
        proc = self.run_kh("list", "--distro", "debian", "--release",
                           "trixie", "--arch", "i386")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("architecture 'i386' is not supported",
                      self.out(proc))
        proc = self.run_kh("list", "--distro", "debian", "--release",
                           "bookworm", "--arch", "riscv64")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("bookworm", self.out(proc))

    def test_list_arch_filter_and_canonical_new_arch_id(self):
        pkg = {
            "Package": "linux-image-6.12.1-1-riscv64",
            "Version": "6.12.1-1",
            "Architecture": "riscv64",
            "Filename": "pool/main/l/linux/linux-image-riscv64.deb",
            "Size": "1",
            "SHA256": "0" * 64,
            "Depends": "",
            "Description": "fixture",
            "Provides": "",
        }
        self.write_index("debian", "trixie", "default", "riscv64", [pkg])
        proc = self.run_kh("list", "--distro", "debian", "--release",
                           "trixie", "--stream", "default", "--arch",
                           "riscv64")
        self.assertEqual(proc.returncode, 0, self.out(proc))
        self.assertIn("debian-trixie-default-generic-riscv64-6.12.1-1",
                      self.out(proc))
        kdir = self.make_kernel("ri", arch="riscv64")
        proc = self.run_kh("list", "--distro", "debian", "--release",
                           "trixie", "--stream", "default", "--arch",
                           "riscv64")
        self.assertEqual(proc.returncode, 0, self.out(proc))
        self.assertIn("debian-trixie-default-generic-riscv64-6.12.1-1",
                      self.out(proc))
        self.assertIn("debian-trixie-default-generic-riscv64-6.12.1-1",
                      json.loads((kdir / "manifest.json").read_text())
                      ["canonical_id"])
        self.assertEqual(
            self.mod.canonical_kernel_id(
                "debian", "trixie", "default", "generic", "ppc64le",
                "6.12.1-1"),
            "debian-trixie-default-generic-ppc64le-6.12.1-1")
        proc = self.run_kh("pin", "debian-trixie-default-generic-riscv64-"
                                   "6.12.1-1")
        self.assertEqual(proc.returncode, 0, self.out(proc))
        self.assertTrue((kdir / ".pinned").is_file())
        proc = self.run_kh("unpin", "debian-trixie-default-generic-riscv64-"
                                     "6.12.1-1")
        self.assertEqual(proc.returncode, 0, self.out(proc))
        self.assertFalse((kdir / ".pinned").exists())

    def test_clean_images_and_kernels_new_arch_filters(self):
        for arch in ("amd64", "riscv64", "ppc64le", "s390x", "armhf",
                     "i386"):
            base = self.data / "cache"
            if arch != "amd64":
                base = base / arch
            self.write(base / "busybox" / "busybox", b"bb")
            self.write(base / "rootfs" / "init", b"init")
        self.write(self.data / "cache/boot-images/x.json", "{}")
        self.write(self.data / "cache/tool-libs/z", "z")
        proc = self.run_kh("clean", "images", "--dry-run", "--arch",
                           "riscv64")
        self.assertEqual(proc.returncode, 0, self.out(proc))
        self.assertIn("cache/riscv64", self.out(proc))
        self.assertNotIn("cache/s390x", self.out(proc))
        proc = self.run_kh("clean", "images", "--yes", "--arch", "rv64")
        self.assertEqual(proc.returncode, 0, self.out(proc))
        self.assertFalse((self.data / "cache/riscv64").exists())
        self.assertTrue((self.data / "cache/s390x").exists())
        self.assertTrue((self.data / "cache/rootfs").exists())
        self.assertTrue((self.data / "cache/tool-libs").exists())
        proc = self.run_kh("clean", "images", "--yes", "--arch", "i386")
        self.assertEqual(proc.returncode, 0, self.out(proc))
        self.assertFalse((self.data / "cache/i386").exists())
        self.assertTrue((self.data / "cache/s390x").exists())
        for arch in ("riscv64", "ppc64le", "s390x", "armhf", "i386"):
            self.make_kernel(f"k-{arch}", arch=arch)
        proc = self.run_kh("clean", "kernels", "--dry-run", "--arch",
                           "s390x")
        self.assertEqual(proc.returncode, 0, self.out(proc))
        self.assertIn("k-s390x", self.out(proc))
        self.assertNotIn("k-armhf", self.out(proc))
        proc = self.run_kh("prune", "--dry-run", "--arch", "ppc64le")
        self.assertEqual(proc.returncode, 0, self.out(proc))
        self.assertNotIn("k-i386", self.out(proc))

    def test_elfconfig_refresh_for_cross_endian_and_class(self):
        mod = self.mod
        obj = self.tmp / "obj"
        self.write(obj / "scripts/mod/empty.o", elf_header("s390x"))
        self.write(obj / "scripts/mod/elfconfig.h",
                   "#define KERNEL_ELFDATA ELFDATA2MSB\n"
                   "#define HOST_ELFDATA ELFDATA2MSB\n")
        with mock.patch.object(mod, "_host_elf_class_data",
                               return_value=(2, 1)):
            meta = mod.refresh_elfconfig_header(obj, "s390x")
        text = (obj / "scripts/mod/elfconfig.h").read_text()
        self.assertIn("KERNEL_ELFCLASS ELFCLASS64", text)
        self.assertIn("KERNEL_ELFDATA ELFDATA2MSB", text)
        self.assertIn("HOST_ELFCLASS ELFCLASS64", text)
        self.assertIn("HOST_ELFDATA ELFDATA2LSB", text)
        self.assertTrue(meta["rewritten"])
        self.write(obj / "scripts/mod/empty.o", elf_header("armhf"))
        with mock.patch.object(mod, "_host_elf_class_data",
                               return_value=(2, 1)):
            mod.refresh_elfconfig_header(obj, "armhf")
        text = (obj / "scripts/mod/elfconfig.h").read_text()
        self.assertIn("KERNEL_ELFCLASS ELFCLASS32", text)
        self.assertIn("KERNEL_ELFDATA ELFDATA2LSB", text)
        self.assertIn("HOST_ELFCLASS ELFCLASS64", text)
        self.write(obj / "scripts/recordmcount.c", "int main(void){return 0;}\n")
        srcs, incs, err = mod._host_tool_source_plan(
            obj, "scripts/recordmcount")
        self.assertEqual(srcs, ["scripts/recordmcount.c"])
        self.assertIsNone(err)
        for name in ("gendwarfksyms.c", "cache.c", "die.c", "dwarf.c",
                     "kabi.c", "symbols.c", "types.c"):
            self.write(obj / "scripts/gendwarfksyms" / name, "")
        self.write(obj / "scripts/gendwarfksyms/Makefile",
                   "gendwarfksyms-objs += gendwarfksyms.o\n"
                   "gendwarfksyms-objs += types.o\n")
        srcs, incs, err = mod._host_tool_source_plan(
            obj, "scripts/gendwarfksyms/gendwarfksyms")
        self.assertIn("scripts/gendwarfksyms/gendwarfksyms.c", srcs)
        self.assertIn("scripts/gendwarfksyms/types.c", srcs)
        self.assertIsNone(err)
        self.assertIn(
            str(obj / "scripts/gendwarfksyms"),
            [str(p) for p in incs])

    def test_implicit_share_skips_mismatched_userland_export(self):
        mod = self.mod
        root = self.data / "userland" / "patched" / "root"
        self.write(root / "lib64" / "ld-linux-x86-64.so.2", "x")
        args = SimpleNamespace(label="patched", userland=None, share=None)
        with mock.patch.object(mod, "host_arch", return_value="amd64"):
            share = mod.resolve_share(
                args, self.data, arch="arm64", recipe=None)
        self.assertEqual(share, (self.data / "share").resolve())
        args = SimpleNamespace(label="patched", userland="patched",
                               share=None)
        with mock.patch.object(mod, "host_arch", return_value="amd64"):
            with self.assertRaises(mod.HarnessError):
                mod.resolve_share(
                    args, self.data, arch="arm64", recipe=None)
        explicit = self.tmp / "customshare"
        args = SimpleNamespace(label="patched", userland=None,
                               share=explicit)
        share = mod.resolve_share(args, self.data, arch="arm64", recipe=None)
        self.assertEqual(share, explicit.resolve())

    def test_qemu_arch_args_devices_console_and_share(self):
        mod = self.mod
        with mock.patch.object(mod, "qemu_firmware_path",
                               return_value=Path("/fw/opensbi.bin")):
            args = mod.qemu_arch_args("riscv64")
        self.assertEqual(args[:5], [
            "qemu-system-riscv64", "-machine", "virt", "-accel", "tcg"])
        self.assertIn("rv64", args)
        self.assertIn("-bios", args)
        self.assertIn("/fw/opensbi.bin", args)
        self.assertEqual(mod.qemu_console_spec("riscv64"), "ttyS0,115200")
        self.assertEqual(
            mod.qemu_net_device_args("s390x"),
            ["-device", "virtio-net-ccw,netdev=n0"])
        self.assertEqual(
            mod.qemu_net_device_args("riscv64"),
            ["-device", "virtio-net-pci,netdev=n0"])
        share = ["-fsdev", "local,id=hostshare,path=/s,security_model=none",
                 "-device", "virtio-9p-ccw,fsdev=hostshare,mount_tag=host"]
        self.assertEqual(mod.qemu_share_args(Path("/s"), True, "s390x"),
                         share)
        self.assertEqual(
            mod.qemu_share_args(Path("/s"), False, "s390x"), [])
        self.assertEqual(
            mod.qemu_share_args(Path("/s"), True, "armhf")[0], "-virtfs")
        self.assertIn("console=ttyAMA0,115200",
                      mod.qemu_append("cmd", 3, arch="armhf"))
        self.assertIn("console=hvc0",
                      mod.qemu_append("cmd", 3, arch="ppc64le"))
        self.assertEqual(mod.qemu_qga_device_args("riscv64", "/tmp/q"), [])
        self.assertEqual(mod.qemu_qga_device_args("s390x", "/tmp/q"), [])
        with mock.patch.object(mod, "host_arch", return_value="amd64"), \
                mock.patch.object(mod.Path, "exists", return_value=True):
            self.assertEqual(
                mod.qemu_arch_args("i386"),
                ["qemu-system-i386", "-accel", "kvm", "-cpu", "host"])
        with mock.patch.object(mod, "host_arch", return_value="arm64"), \
                mock.patch.object(mod.Path, "exists", return_value=False):
            self.assertEqual(
                mod.qemu_arch_args("i386"),
                ["qemu-system-i386", "-accel", "tcg", "-cpu", "qemu32"])


if __name__ == "__main__":
    unittest.main()
