#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Fixture tests for kernel-harness recipes (Phase C)."""

import contextlib
import copy
import importlib.util
import io
import json
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.dont_write_bytecode = True

REPO = Path(__file__).resolve().parents[1]
HARNESS = REPO / "kernel-harness.py"


def load_harness_module():
    spec = importlib.util.spec_from_file_location(
        "kh_recipes_tested", HARNESS)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def elf_module_bytes(arch="amd64", vermagic=None):
    machine = 62 if arch == "amd64" else 183
    ident = bytearray(16)
    ident[0:4] = b"\x7fELF"
    ident[4] = 2
    ident[5] = 1
    ident[6] = 1
    if vermagic is None:
        hdr = bytearray(64)
        hdr[0:16] = ident
        struct.pack_into("<H", hdr, 16, 1)
        struct.pack_into("<H", hdr, 18, machine)
        struct.pack_into("<I", hdr, 20, 1)
        struct.pack_into("<H", hdr, 52, 64)
        struct.pack_into("<H", hdr, 58, 64)
        return bytes(hdr)
    raw_modinfo = (b"vermagic=" + vermagic.encode() +
                   b"\0name=test\0")
    padded_modinfo = raw_modinfo + b"\0" * ((4 - len(raw_modinfo) % 4) % 4)
    shstrtab = b"\0.modinfo\0.shstrtab\0"
    header_size = 64
    modinfo_off = header_size
    shstr_off = modinfo_off + len(padded_modinfo)
    shoff = shstr_off + len(shstrtab)
    shoff += (8 - shoff % 8) % 8
    data = bytearray(shoff + 64 * 3)
    data[0:16] = ident
    struct.pack_into("<H", data, 16, 1)
    struct.pack_into("<H", data, 18, machine)
    struct.pack_into("<I", data, 20, 1)
    struct.pack_into("<Q", data, 40, shoff)
    struct.pack_into("<H", data, 52, 64)
    struct.pack_into("<H", data, 58, 64)
    struct.pack_into("<H", data, 60, 3)
    struct.pack_into("<H", data, 62, 2)
    data[modinfo_off:modinfo_off + len(padded_modinfo)] = padded_modinfo
    data[shstr_off:shstr_off + len(shstrtab)] = shstrtab

    def sh(idx, name_off, sh_type, offset, size, align=1):
        base = shoff + idx * 64
        struct.pack_into("<IIQQQQIIQQ", data, base, name_off, sh_type,
                         0, 0, offset, size, 0, 0, align, 0)

    sh(1, 1, 1, modinfo_off, len(raw_modinfo))
    sh(2, 10, 3, shstr_off, len(shstrtab))
    return bytes(data)


class RecipeTestBase(unittest.TestCase):
    def setUp(self):
        self.mod = load_harness_module()
        self.tmp = Path(tempfile.mkdtemp(prefix="kh-phasec-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.recipes = self.tmp / "recipes"
        self.recipes.mkdir()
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

    def make_recipe_dir(self, name, data, files=None, source_dir=True):
        rdir = self.recipes / name
        rdir.mkdir(parents=True, exist_ok=True)
        if source_dir:
            (rdir / "src").mkdir(exist_ok=True)
        for rel, spec in (files or {}).items():
            if isinstance(spec, tuple):
                content, mode = spec
            else:
                content, mode = spec, None
            self.write(rdir / rel, content, mode=mode)
        if isinstance(data, str):
            text = data
        else:
            text = json.dumps(data, indent=2)
        (rdir / "recipe.json").write_text(text)
        return rdir

    def base_recipe(self, name="demo", **overrides):
        data = {
            "schema": 1,
            "name": name,
            "description": "demo recipe",
            "source": {"kind": "local", "dir": "src"},
            "build": {"kind": "kbuild"},
            "modules": [
                {"name": "demo_mod", "path": "demo_mod.ko", "load": True},
            ],
        }
        data.update(overrides)
        return data

    def load_fixture(self, data, name="demo", files=None):
        self.make_recipe_dir(name, data, files=files)
        return self.mod.load_recipe(name, recipes_dir=self.recipes)

    def recipe_errors(self, data, name="demo", files=None):
        rdir = self.make_recipe_dir(name, data, files=files)
        return self.mod.recipe_errors(data, rdir, expected_name=name)

    def assert_recipe_error(self, data, needle, name="demo", files=None):
        errors = self.recipe_errors(data, name=name, files=files)
        self.assertTrue(any(needle in err for err in errors),
                        f"expected {needle!r} in {errors!r}")

    def clean_env(self):
        env = os.environ.copy()
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        for key in ("KERNEL_HARNESS_DIR", "KERNEL_HARNESS_RECIPE",
                    "KERNEL_HARNESS_TEST_PAYLOAD"):
            env.pop(key, None)
        return env

    def run_kh(self, *args, data_dir=None, env_extra=None, timeout=60):
        cmd = [sys.executable, "-B", str(HARNESS)]
        cmd.extend(str(a) for a in args)
        cmd.extend(["--data-dir", str(data_dir or self.data)])
        env = self.clean_env()
        if env_extra:
            env.update(env_extra)
        return subprocess.run(
            cmd, text=True, capture_output=True, env=env,
            cwd=str(self.tmp), timeout=timeout)

    def out(self, proc):
        return proc.stdout + proc.stderr

    def make_fake_kernel(self, dir_id="k1", config="CONFIG_CPU_ISOLATION=y\n",
                         label="patched", modules=("spl.ko", "zfs.ko")):
        kdir = self.data / "kernels" / dir_id
        root = kdir / "root"
        src = root / "usr" / "src" / "linux-headers"
        obj = root / "usr" / "src" / "linux-headers"
        vmlinuz = kdir / "vmlinuz"
        self.write(vmlinuz, "fake kernel image")
        self.write(src / "Makefile", "# headers\n")
        self.write(obj / ".config", config)
        suffix = f"6.12.1-{dir_id}"
        manifest = {
            "id": dir_id,
            "schema": 2,
            "suite": "trixie",
            "suffix": suffix,
            "version": "6.12.1-1",
            "distro": "debian",
            "release": "trixie",
            "stream": "default",
            "arch": "amd64",
            "distro_arch": "amd64",
            "identity": ["debian", "trixie", "default", "amd64"],
            "canonical_id": (
                f"debian-trixie-default-amd64-{suffix}"),
            "legacy_ids": [dir_id],
            "vmlinuz": str(vmlinuz),
            "root": str(root),
            "linux_src": str(src),
            "linux_obj": str(obj),
            "packages": [],
            "fixed_files": 0,
            "fetched": 1798000000,
        }
        self.write(kdir / "manifest.json", json.dumps(manifest, indent=2))
        if label:
            for name in modules:
                self.write(
                    self.data / "build" / dir_id / label / "modules" / name,
                    elf_module_bytes())
        return kdir

    # -- loading, validation and selection --------------------------------

    def test_load_recipe_valid_hash_and_selection(self):
        hook_recipe = self.base_recipe(
            name="hooky",
            build={"kind": "hook", "script": "build.sh"})
        files = {"build.sh": ("#!/bin/sh\necho one\n", 0o755)}
        recipe = self.load_fixture(hook_recipe, name="hooky", files=files)
        self.assertEqual(recipe["name"], "hooky")
        self.assertEqual(recipe["_dir"], self.recipes / "hooky")
        self.assertEqual(len(recipe["_hash"]), 64)
        first_hash = recipe["_hash"]
        self.assertEqual(
            self.mod.recipe_manifest_hash(hook_recipe,
                                          self.recipes / "hooky"),
            first_hash)
        # Hook script contents are part of the manifest hash.
        self.write(self.recipes / "hooky" / "build.sh",
                   "#!/bin/sh\necho two\n", mode=0o755)
        recipe2 = self.mod.load_recipe("hooky", recipes_dir=self.recipes)
        self.assertNotEqual(recipe2["_hash"], first_hash)
        # Recipe JSON contents are also part of the hash.
        changed = copy.deepcopy(hook_recipe)
        changed["description"] = "changed description"
        self.assertNotEqual(
            self.mod.recipe_manifest_hash(changed,
                                          self.recipes / "hooky"),
            recipe2["_hash"])
        self.assertEqual(self.mod.list_recipe_names(self.recipes),
                         ["hooky"])
        # Selection: flag > env > local config; clear error when none.
        self.load_fixture(self.base_recipe(name="other"), name="other")
        args = SimpleNamespace(recipe=None)
        old_recipes = self.mod.RECIPES_DIR
        old_config = self.mod.LOCAL_CONFIG_PATH
        old_env = os.environ.get("KERNEL_HARNESS_RECIPE")
        cfg = self.tmp / "local.json"
        try:
            self.mod.RECIPES_DIR = self.recipes
            self.mod.LOCAL_CONFIG_PATH = cfg
            os.environ.pop("KERNEL_HARNESS_RECIPE", None)
            with self.assertRaises(self.mod.HarnessError) as cm:
                self.mod.select_recipe(args)
            self.assertIn("no recipe selected", str(cm.exception))
            self.assertIn("hooky", str(cm.exception))
            os.environ["KERNEL_HARNESS_RECIPE"] = "other"
            self.assertEqual(self.mod.select_recipe(args)["name"], "other")
            args.recipe = "hooky"
            self.assertEqual(self.mod.select_recipe(args)["name"], "hooky")
            args.recipe = None
            os.environ.pop("KERNEL_HARNESS_RECIPE", None)
            cfg.write_text(json.dumps({"default_recipe": "hooky"}))
            self.assertEqual(self.mod.select_recipe(args)["name"], "hooky")
            args.recipe = "missing"
            with self.assertRaises(self.mod.HarnessError) as cm:
                self.mod.select_recipe(args)
            self.assertIn("unknown recipe 'missing'", str(cm.exception))
            self.assertIn("hooky", str(cm.exception))
        finally:
            self.mod.RECIPES_DIR = old_recipes
            self.mod.LOCAL_CONFIG_PATH = old_config
            if old_env is None:
                os.environ.pop("KERNEL_HARNESS_RECIPE", None)
            else:
                os.environ["KERNEL_HARNESS_RECIPE"] = old_env

    def test_invalid_json_missing_and_unknown_recipe(self):
        bad = self.recipes / "badjson"
        bad.mkdir()
        (bad / "recipe.json").write_text("{not json")
        with self.assertRaises(self.mod.HarnessError) as cm:
            self.mod.load_recipe("badjson", recipes_dir=self.recipes)
        self.assertIn("invalid JSON", str(cm.exception))
        missing = self.recipes / "norecipejson"
        missing.mkdir()
        with self.assertRaises(self.mod.HarnessError) as cm:
            self.mod.load_recipe("norecipejson", recipes_dir=self.recipes)
        self.assertIn("missing", str(cm.exception))
        with self.assertRaises(self.mod.HarnessError) as cm:
            self.mod.load_recipe("absent", recipes_dir=self.recipes)
        self.assertIn("unknown recipe 'absent'", str(cm.exception))
        with self.assertRaises(self.mod.HarnessError) as cm:
            self.mod.load_recipe("../escape", recipes_dir=self.recipes)
        self.assertIn("invalid recipe name", str(cm.exception))

    def test_recipe_validation_errors_cover_contract(self):
        base = self.base_recipe()

        def case(mutator, needle, files=None):
            with self.subTest(needle=needle):
                data = copy.deepcopy(base)
                mutator(data)
                self.assert_recipe_error(data, needle, files=files)

        case(lambda d: d.update(schema=2), "schema must be 1")
        case(lambda d: d.update(name="other"), "does not match recipe")
        case(lambda d: d.update(bogus=1), "unknown top-level field")
        case(lambda d: d.pop("description"), "description must be")
        case(lambda d: d["build"].update(kind="weird"),
             "build.kind must be")
        case(lambda d: d.update(build={"kind": "commands", "steps": []}),
             "build.steps must be a non-empty")
        case(lambda d: d.update(build={
            "kind": "commands", "steps": [["echo", "{bogus}"]]}),
            "unknown placeholder {bogus}")
        case(lambda d: d.update(build={
            "kind": "commands",
            "steps": [{"argv": ["echo"], "stage": "bogus"}]}),
            "stage must be")
        case(lambda d: d.update(build={
            "kind": "kbuild", "steps": [["make"]]}),
            "build.steps is not allowed")
        case(lambda d: d.update(build={
            "kind": "kbuild", "src_subdir": "../escape"}),
            "unsafe path component")
        case(lambda d: d.update(build={"kind": "hook"}),
             "exactly one of 'script' or 'hook'")
        case(lambda d: d.update(build={
            "kind": "hook", "script": "missing.sh"}),
            "does not exist")
        case(lambda d: d.update(build={
            "kind": "hook", "script": "../escape.sh"}),
            "unsafe path component")
        case(lambda d: d["modules"][0].update(path="/abs/x.ko"),
             "must be a relative path")
        case(lambda d: d["modules"][0].update(path="../x.ko"),
             "unsafe path component")
        case(lambda d: d["modules"][0].update(paths=["a.ko"]),
             "exactly one of 'path' or 'paths'")
        case(lambda d: d.update(modules=[
            {"name": "a", "path": "a.ko"},
            {"name": "a", "path": "b.ko"}]),
            "duplicate module name")
        case(lambda d: d.update(modules=[
            {"name": "a", "path": "x/m.ko"},
            {"name": "b", "path": "y/m.ko"}]),
            "duplicate module output basename")
        case(lambda d: d["modules"][0].update(params="x"),
             "params must be a list")
        case(lambda d: d.update(userland={"kind": "commands",
                                          "steps": [["./configure"]]}),
             "binaries must be a non-empty list")
        case(lambda d: d.update(userland={
            "kind": "commands", "steps": [["./configure"]],
            "binaries": ["bin/tool"], "libraries": ["lib/x.so*"]}),
            "basename glob")
        case(lambda d: d.update(userland={
            "kind": "commands", "steps": [["./configure"]],
            "binaries": ["tool"],
            "requires": {"bogus": []}}),
            "unknown field")
        case(lambda d: d.update(test={"kind": "other"}),
             "test.kind must be 'payload'")
        case(lambda d: d.update(test={
            "kind": "payload",
            "modes": {"only": {"arg": None}},
            "default_mode": "missing",
            "cmdline": ["a=1"],
            "parse": {"kernel_prefix": "K ", "result_prefix": "R ",
                      "thread_prefix": "T ", "mask_regex": "m=(\\S+)",
                      "pass_prefix": "R PASS"}}),
            "default_mode must name a mode")
        case(lambda d: d.update(test={
            "kind": "payload",
            "modes": {"only": {"arg": None}},
            "default_mode": "only",
            "cmdline": ["x={oops}"],
            "parse": {"kernel_prefix": "K ", "result_prefix": "R ",
                      "thread_prefix": "T ", "mask_regex": "m=(\\S+)",
                      "pass_prefix": "R PASS"}}),
            "unknown placeholder {oops}")
        case(lambda d: d.update(test={
            "kind": "payload",
            "modes": {"only": {"arg": None}},
            "default_mode": "only",
            "cmdline": ["a=1"],
            "parse": {"kernel_prefix": "K ", "result_prefix": "R ",
                      "thread_prefix": "T ", "mask_regex": "\\bmask=\\S+",
                      "pass_prefix": "R PASS"}}),
            "capturing group")
        case(lambda d: d.update(guest_dirs=["etc/zfs"]),
             "absolute path below /")
        case(lambda d: d.update(guest_dirs=["/etc/../zfs"]),
             "normalized absolute path")
        case(lambda d: d.update(source={"kind": "local"}),
             "requires source.dir")
        case(lambda d: d.update(source={
            "kind": "git", "required_paths": ["../x"]}),
            "unsafe path component")
        case(lambda d: d.update(requires={"commands": [{"package": "x"}]}),
             "name must be a non-empty string")
        case(lambda d: d.update(legacy_build_path="yes"),
             "must be a boolean")
        # Non-executable hook script.
        data = copy.deepcopy(base)
        data["build"] = {"kind": "hook", "script": "build.sh"}
        errors = self.recipe_errors(
            data, files={"build.sh": ("#!/bin/sh\necho x\n", 0o644)})
        self.assertTrue(any("not executable" in e for e in errors), errors)

    # -- build kinds -------------------------------------------------------

    def test_commands_placeholders_env_debug_and_stage(self):
        data = self.base_recipe(
            name="cmds",
            build={
                "kind": "commands",
                "debug_args": ["--enable-debug"],
                "env": {"RECIPE_ENV": "{build_dir}"},
                "steps": [
                    {
                        "argv": [
                            "./configure",
                            "--with-linux={linux_src}",
                            "--with-linux-obj={linux_obj}",
                            "{debug_args}",
                            "-j{jobs}",
                        ],
                        "stage": "configure",
                        "env": {"STEP_ENV": "{kernel_cc}"},
                    },
                    ["make", "-j{jobs}", "ARCH={arch}"],
                ],
            })
        src = self.tmp / "src"
        (src / "sub").mkdir(parents=True)
        recipe = self.load_fixture(data, name="cmds")
        steps = self.mod.recipe_steps(recipe["build"])
        self.assertEqual([s["stage"] for s in steps],
                         ["configure", "make"])
        context = {
            "linux_src": "/linux/src",
            "linux_obj": "/linux/obj",
            "src": str(src),
            "build_dir": "/build/dir",
            "jobs": "6",
            "arch": "amd64",
            "cross_compile": "",
            "kernel_cc": "gcc-12",
            "kernel_ld": "ld",
            "kernel_release": "6.12.1-1-amd64",
            "debug_args": ["--enable-debug"],
        }
        conf_env = {"STAGE": "configure", "PATH": "/bin"}
        make_env = {"STAGE": "make", "PATH": "/bin"}
        argv, env, cwd = self.mod.prepare_recipe_command(
            recipe, recipe["build"], steps[0], context, conf_env, src)
        self.assertEqual(argv, [
            "./configure", "--with-linux=/linux/src",
            "--with-linux-obj=/linux/obj", "--enable-debug", "-j6"])
        self.assertEqual(env["STAGE"], "configure")
        self.assertEqual(env["RECIPE_ENV"], "/build/dir")
        self.assertEqual(env["STEP_ENV"], "gcc-12")
        self.assertEqual(cwd, src)
        argv2, env2, _cwd2 = self.mod.prepare_recipe_command(
            recipe, recipe["build"], steps[1], context, make_env, src)
        self.assertEqual(argv2, ["make", "-j6", "ARCH=amd64"])
        self.assertEqual(env2["STAGE"], "make")
        self.assertEqual(env2["RECIPE_ENV"], "/build/dir")
        self.assertNotIn("STEP_ENV", env2)
        # --no-debug drops {debug_args}.
        context_no_debug = dict(context, debug_args=[])
        argv_nd, _env, _cwd = self.mod.prepare_recipe_command(
            recipe, recipe["build"], steps[0], context_no_debug,
            conf_env, src)
        self.assertNotIn("--enable-debug", argv_nd)
        self.assertEqual(len(argv_nd), 4)
        # Safe cwd handling and escape refusal.
        self.assertEqual(
            self.mod.resolve_recipe_step_cwd("sub", src, context),
            src / "sub")
        with self.assertRaises(self.mod.HarnessError) as cm:
            self.mod.resolve_recipe_step_cwd("../escape", src, context)
        self.assertIn("escapes source tree", str(cm.exception))

    def test_kbuild_command_generation(self):
        data = self.base_recipe(
            name="kb",
            build={
                "kind": "kbuild",
                "src_subdir": "sub",
                "make_args": ["-j{jobs}", "V=0"],
                "env": {"EXTRA": "{arch}"},
            })
        src = self.tmp / "kbsrc"
        (src / "sub").mkdir(parents=True)
        recipe = self.load_fixture(data, name="kb")
        context = {
            "linux_src": "/linux/src",
            "linux_obj": "/linux/obj",
            "src": str(src),
            "build_dir": "/build",
            "jobs": "8",
            "arch": "amd64",
            "cross_compile": "",
            "kernel_cc": "gcc",
            "kernel_ld": "ld",
            "kernel_release": "",
            "debug_args": [],
        }
        make_env = {"BASE": "make", "PATH": "/bin"}
        argv, env, cwd = self.mod.recipe_kbuild_command(
            recipe, context, src, "/build", make_env)
        self.assertEqual(argv, [
            "make", "-C", "/linux/obj", f"M={src / 'sub'}", "-j8",
            "V=0", "modules"])
        self.assertEqual(env["BASE"], "make")
        self.assertEqual(env["EXTRA"], "amd64")
        self.assertEqual(cwd, src)
        recipe["build"]["src_subdir"] = "missing"
        with self.assertRaises(self.mod.HarnessError) as cm:
            self.mod.recipe_kbuild_command(
                recipe, context, src, "/build", make_env)
        self.assertIn("does not exist", str(cm.exception))

    def test_hook_contract_environment_and_execution(self):
        script = (
            "#!/bin/sh\n"
            "set -eu\n"
            "mkdir -p \"$KERNEL_HARNESS_SRC\"\n"
            "{\n"
            "  echo \"$KERNEL_HARNESS_RECIPE_NAME\"\n"
            "  echo \"$KERNEL_HARNESS_RECIPE_DIR\"\n"
            "  echo \"$KERNEL_HARNESS_RECIPE_HASH\"\n"
            "  echo \"$KERNEL_HARNESS_HOOK\"\n"
            "  echo \"$KERNEL_HARNESS_SRC\"\n"
            "  echo \"$KERNEL_HARNESS_BUILD_DIR\"\n"
            "  echo \"$KERNEL_HARNESS_LINUX_SRC\"\n"
            "  echo \"$KERNEL_HARNESS_LINUX_OBJ\"\n"
            "  echo \"$KERNEL_HARNESS_KERNEL_CC\"\n"
            "  echo \"$KERNEL_HARNESS_ARCH\"\n"
            "  echo \"$KERNEL_HARNESS_KERNEL_RELEASE\"\n"
            "  echo \"$KERNEL_HARNESS_JOBS\"\n"
            "  echo \"$KERNEL_HARNESS_DEBUG\"\n"
            "  echo \"$KERNEL_HARNESS_LOG\"\n"
            "  echo \"$EXTRA_VAR\"\n"
            "} > \"$KERNEL_HARNESS_BUILD_DIR/hook-env.txt\"\n"
            "cp \"$KERNEL_HARNESS_RECIPE_DIR/payload.ko\" "
            "\"$KERNEL_HARNESS_SRC/demo_mod.ko\"\n"
        )
        data = self.base_recipe(
            name="hooky",
            build={
                "kind": "hook",
                "script": "build.sh",
                "env": {"EXTRA_VAR": "{arch}"},
            },
            modules=[{"name": "demo", "path": "demo_mod.ko"}],
        )
        files = {
            "build.sh": (script, 0o755),
            "payload.ko": elf_module_bytes(),
        }
        recipe = self.load_fixture(data, name="hooky", files=files)
        out_dir = self.tmp / "build-out"
        out_dir.mkdir()
        src_dir = out_dir / "src"
        src_dir.mkdir()
        log = out_dir / "build.log"
        context = {
            "linux_src": "/linux/src",
            "linux_obj": "/linux/obj",
            "src": str(src_dir),
            "build_dir": str(out_dir),
            "jobs": "4",
            "arch": "arm64",
            "cross_compile": "aarch64-linux-gnu-",
            "kernel_cc": "aarch64-linux-gnu-gcc",
            "kernel_ld": "aarch64-linux-gnu-ld",
            "kernel_release": "6.12.1-1-arm64",
            "debug_args": ["--enable-debug"],
            "debug": True,
        }
        env = self.mod.recipe_hook_env(
            recipe, context, {"PATH": os.environ["PATH"]}, "build", log)
        env.update(self.mod.expand_recipe_env(
            recipe["build"].get("env"), context))
        proc = subprocess.run(
            [str(self.mod.recipe_hook_script(recipe, recipe["build"]))],
            cwd=str(src_dir), env=env, capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        lines = (out_dir / "hook-env.txt").read_text().splitlines()
        self.assertEqual(lines[0], "hooky")
        self.assertEqual(lines[1], str(recipe["_dir"]))
        self.assertEqual(lines[2], recipe["_hash"])
        self.assertEqual(lines[3], "build")
        self.assertEqual(lines[4], str(src_dir))
        self.assertEqual(lines[5], str(out_dir))
        self.assertEqual(lines[6], "/linux/src")
        self.assertEqual(lines[7], "/linux/obj")
        self.assertEqual(lines[8], "aarch64-linux-gnu-gcc")
        self.assertEqual(lines[9], "arm64")
        self.assertEqual(lines[10], "6.12.1-1-arm64")
        self.assertEqual(lines[11], "4")
        self.assertEqual(lines[12], "1")
        self.assertEqual(lines[13], str(log))
        self.assertEqual(lines[14], "arm64")
        self.assertTrue((src_dir / "demo_mod.ko").is_file())
        ul_env = self.mod.recipe_hook_env(
            recipe, context, {}, "userland", log,
            destdir=self.tmp / "dest")
        self.assertEqual(ul_env["KERNEL_HARNESS_HOOK"], "userland")
        self.assertEqual(ul_env["KERNEL_HARNESS_DESTDIR"],
                         str(self.tmp / "dest"))

    def test_module_resolution_staging_elf_arch_and_vermagic(self):
        src = self.tmp / "modsrc"
        self.write(src / "module/a.ko", elf_module_bytes())
        self.write(src / "glob/b.ko", elf_module_bytes())
        self.write(src / "glob/c.ko", elf_module_bytes())
        self.write(src / "wrong.ko", elf_module_bytes(arch="arm64"))
        self.write(src / "notelf.ko", "not an elf")
        out = self.tmp / "out"
        out.mkdir()
        data = self.base_recipe(
            name="mods",
            modules=[
                {"name": "a", "path": "module/a.ko", "load": True,
                 "params": ["p=1"]},
                {"name": "glob", "paths": ["glob/*.ko"], "load": False},
            ])
        recipe = self.load_fixture(data, name="mods")
        entries = self.mod.resolve_recipe_module_outputs(
            recipe, src, out, "amd64", None)
        self.assertEqual([e["basename"] for e in entries],
                         ["a.ko", "b.ko", "c.ko"])
        self.assertEqual([e["name"] for e in entries],
                         ["a", "glob", "glob"])
        self.assertEqual([e["load"] for e in entries], [True, False, False])
        self.assertEqual(entries[0]["params"], ["p=1"])
        staging, manifest_modules = self.mod.stage_recipe_modules(
            out, entries)
        try:
            self.assertTrue((staging / "a.ko").is_file())
            self.assertTrue((staging / "b.ko").is_file())
            self.assertEqual(
                manifest_modules["a.ko"]["name"], "a")
            self.assertTrue(manifest_modules["a.ko"]["load"])
            self.assertEqual(manifest_modules["a.ko"]["params"], ["p=1"])
            self.assertIn("sha256", manifest_modules["a.ko"])
            self.assertEqual(
                manifest_modules["a.ko"]["size"],
                (staging / "a.ko").stat().st_size)
        finally:
            shutil.rmtree(staging, ignore_errors=True)

        def resolve_one(mod_name, path, arch="amd64", release=None):
            r = copy.deepcopy(recipe)
            r["modules"] = [{"name": mod_name, "path": path}]
            return self.mod.resolve_recipe_module_outputs(
                r, src, out, arch, release)

        with self.assertRaises(self.mod.HarnessError) as cm:
            resolve_one("wrong", "wrong.ko")
        self.assertIn("ELF architecture aarch64", str(cm.exception))
        with self.assertRaises(self.mod.HarnessError) as cm:
            resolve_one("bad", "notelf.ko")
        self.assertIn("not an ELF file", str(cm.exception))
        with self.assertRaises(self.mod.HarnessError) as cm:
            resolve_one("missing", "missing.ko")
        self.assertIn("was not built", str(cm.exception))
        self.write(src / "vm.ko", elf_module_bytes(
            vermagic="6.12.1-1-amd64 SMP preempt mod_unload"))
        self.assertEqual(
            len(resolve_one("vm", "vm.ko", release="6.12.1-1-amd64")), 1)
        with self.assertRaises(self.mod.HarnessError) as cm:
            resolve_one("vm", "vm.ko", release="6.12.2-1-amd64")
        self.assertIn("vermagic", str(cm.exception))
        self.assertIn("6.12.1-1-amd64", str(cm.exception))
        self.assertIn("6.12.2-1-amd64", str(cm.exception))

    # -- build cache, paths and userland -----------------------------------

    def test_build_cache_legacy_hash_and_recipe_paths(self):
        openzfs = self.mod.load_recipe("openzfs")
        fixture = self.load_fixture(
            self.base_recipe(name="demo", legacy_build_path=False),
            name="demo")
        out = self.tmp / "label"
        self.write(out / "modules/spl.ko", elf_module_bytes())
        self.write(out / "modules/zfs.ko", elf_module_bytes())
        legacy_manifest = {
            "kernel": "k1",
            "label": "patched",
            "modules": {
                "spl.ko": {"sha256": "a", "size": 1},
                "zfs.ko": {"sha256": "b", "size": 1},
            },
        }
        self.write(out / "manifest.json", json.dumps(legacy_manifest))
        self.assertTrue(self.mod.build_cache_valid(out, openzfs))
        self.assertFalse(self.mod.build_cache_valid(out, fixture))
        (out / "modules/zfs.ko").unlink()
        self.assertFalse(self.mod.build_cache_valid(out, openzfs))
        self.write(out / "modules/zfs.ko", elf_module_bytes())
        fixture_mods = {
            "demo_mod.ko": {"name": "demo_mod", "sha256": "c",
                            "size": 1, "load": True, "params": []},
        }
        new_manifest = {
            "modules": fixture_mods,
            "recipe": {"name": "demo", "hash": fixture["_hash"],
                       "kind": "kbuild", "schema": 1},
        }
        (out / "modules/demo_mod.ko").write_bytes(elf_module_bytes())
        self.write(out / "manifest.json", json.dumps(new_manifest))
        self.assertTrue(self.mod.build_cache_valid(out, fixture))
        bad_hash = copy.deepcopy(new_manifest)
        bad_hash["recipe"]["hash"] = "0" * 64
        self.write(out / "manifest.json", json.dumps(bad_hash))
        self.assertFalse(self.mod.build_cache_valid(out, fixture))
        bad_name = copy.deepcopy(new_manifest)
        bad_name["recipe"]["name"] = "other"
        self.write(out / "manifest.json", json.dumps(bad_name))
        self.assertFalse(self.mod.build_cache_valid(out, fixture))

        # Recipe-qualified build paths and legacy aliases.
        ref = self.mod.KernelRef(
            id="k1", dir=str(self.tmp / "k1"), manifest={}, identity=None,
            canonical_id="canon-k1", legacy_ids=["alias-k1"], arg="alias-k1")
        legacy_dir = self.data / "build" / "alias-k1" / "patched"
        nested_dir = (self.data / "build" / "alias-k1" / "demo" /
                      "patched")
        self.write(nested_dir / "marker", "x")
        self.assertEqual(
            self.mod.resolve_build_dir(self.data, ref, "patched",
                                       recipe=fixture), nested_dir)
        self.assertEqual(
            self.mod.resolve_build_dir(self.data, ref, "patched",
                                       recipe=openzfs),
            self.data / "build" / "k1" / "patched")
        self.assertEqual(
            self.mod.resolve_build_dir(self.data, ref, "patched"),
            self.data / "build" / "k1" / "patched")
        self.write(legacy_dir / "marker", "x")
        self.assertEqual(
            self.mod.resolve_build_dir(self.data, ref, "patched",
                                       recipe=openzfs), legacy_dir)

        # CLI cache hit on a legacy build label with the OpenZFS recipe.
        kdir = self.make_fake_kernel("k1", label="patched")
        self.write(self.data / "build" / "k1" / "patched" /
                   "manifest.json", json.dumps(legacy_manifest))
        proc = self.run_kh(
            "build", "k1", "--label", "patched", "--recipe", "openzfs",
            data_dir=self.data)
        self.assertEqual(proc.returncode, 0, self.out(proc))
        self.assertIn("cached build", self.out(proc))

    def test_userland_outputs_requires_and_cache(self):
        openzfs = self.mod.load_recipe("openzfs")
        fixture = self.load_fixture(
            self.base_recipe(
                name="demo",
                userland={"kind": "commands",
                          "steps": [["./configure"]],
                          "binaries": ["tool"]}),
            name="demo")
        self.assertEqual(
            self.mod.resolve_userland_dir(self.data, openzfs, "patched"),
            self.data / "userland" / "patched")
        self.assertEqual(
            self.mod.resolve_userland_dir(self.data, fixture, "patched"),
            self.data / "userland" / "demo" / "patched")
        out = self.data / "userland" / "patched"
        self.write(out / "root/bin/tool", "x")
        self.write(out / "manifest.json", json.dumps({
            "label": "patched", "arch": "amd64"}))
        self.assertTrue(self.mod.userland_cache_valid(out, openzfs))
        self.assertFalse(self.mod.userland_cache_valid(out, fixture))
        fout = self.tmp / "fixture-userland"
        self.write(fout / "root/bin/tool", "x")
        self.write(fout / "manifest.json", json.dumps({
            "recipe": {"name": "demo", "hash": fixture["_hash"]}}))
        self.assertTrue(self.mod.userland_cache_valid(fout, fixture))
        self.write(fout / "manifest.json", json.dumps({
            "recipe": {"name": "demo", "hash": "0" * 64}}))
        self.assertFalse(self.mod.userland_cache_valid(fout, fixture))

        root = self.tmp / "ulroot"
        self.write(root / "usr/local/sbin/zpool", elf_module_bytes())
        self.write(root / "usr/local/sbin/zfs", elf_module_bytes())
        self.write(root / "usr/local/lib/libzfs.so.4", elf_module_bytes())
        self.write(root / "usr/local/lib/libzpool.so.4", elf_module_bytes())
        bins = self.mod.collect_userland_binaries(
            {"binaries": ["zpool", "zfs"]}, root)
        self.assertEqual(sorted(bins), ["zfs", "zpool"])
        glob_bins = self.mod.collect_userland_binaries(
            {"binaries": ["usr/local/sbin/*"]}, root)
        self.assertEqual(sorted(glob_bins), ["zfs", "zpool"])
        with self.assertRaises(self.mod.HarnessError) as cm:
            self.mod.collect_userland_binaries(
                {"binaries": ["missingbin"]}, root)
        self.assertIn("missing binary", str(cm.exception))
        lib_dirs = self.mod.collect_userland_library_dirs(
            {"libraries": ["libzfs.so*", "libzpool.so*"]}, root)
        self.assertEqual(lib_dirs, ["usr/local/lib"])
        with self.assertRaises(self.mod.HarnessError) as cm:
            self.mod.collect_userland_library_dirs(
                {"libraries": ["libnope.so*"]}, root)
        self.assertIn("missing library", str(cm.exception))

        # Recipe-declared host prerequisites, top-level vs userland.
        recipe = {
            "name": "req",
            "requires": {"commands": ["sh"]},
            "userland": {"requires": {
                "commands": [{"name": "definitely-missing-kh-cmd",
                              "package": "fake-cmd-pkg"}],
                "paths": [{"path": "/definitely/missing/kh/header.h",
                           "package": "fake-path-pkg"}],
                "libs": [{"name": "libdefinitelymissingkh.so",
                          "package": "fake-lib-pkg"}],
            }},
        }
        self.mod.preflight_recipe_requires(recipe, include_userland=False)
        with self.assertRaises(self.mod.HarnessError) as cm:
            self.mod.preflight_recipe_requires(
                recipe, include_userland=True)
        msg = str(cm.exception)
        self.assertIn("missing host prerequisites for recipe 'req'", msg)
        self.assertIn("fake-cmd-pkg", msg)
        self.assertIn("fake-path-pkg", msg)
        self.assertIn("fake-lib-pkg", msg)
        self.assertIn("install manually", msg)
        self.assertIn("does not run package managers", msg)
        self.mod.preflight_recipe_requires(
            {"name": "req2", "requires": {}}, include_userland=False)

        # CLI cached userland legacy export compatibility.
        proc = self.run_kh(
            "userland", "patched", "--recipe", "openzfs",
            data_dir=self.data)
        self.assertEqual(proc.returncode, 0, self.out(proc))
        self.assertIn("cached userland", self.out(proc))

    # -- test protocol, payload and guest overlays -------------------------

    def test_test_cmdline_parse_modes_and_payload_requirement(self):
        openzfs = self.mod.load_recipe("openzfs")
        items = self.mod.recipe_test_cmdline_items(
            openzfs, "isolcpus", 0, "0-1", "2-3", 4, 3)
        self.assertEqual(items, [
            "hb_mode=test", "hb_bind=0", "hb_expect=0-1",
            "hb_check=exact", "isolcpus=2-3"])
        items1 = self.mod.recipe_test_cmdline_items(
            openzfs, "isolcpus", 1, "0-1", "2-3", 4, 3)
        self.assertIn("hb_check=subset", items1)
        nohz = self.mod.recipe_test_cmdline_items(
            openzfs, "nohz_full", 0, "0-1", "2-3", 4, 3)
        self.assertEqual(nohz[-1], "nohz_full=2-3")
        none = self.mod.recipe_test_cmdline_items(
            openzfs, "none", 0, "0-3", "", 4, 3)
        self.assertEqual(len(none), 4)
        self.assertNotIn("isolcpus=", " ".join(none))
        modes = openzfs["test"]["modes"]
        self.assertEqual(modes["isolcpus"]["config"],
                         ["CONFIG_CPU_ISOLATION"])
        self.assertIn("CONFIG_NO_HZ_FULL", modes["nohz_full"]["config"])
        self.assertFalse(modes["none"]["isolate"])
        self.assertEqual(openzfs["test"]["parse"]["result_missing"],
                         "HB_RESULT missing")
        text = (
            "boot noise\n"
            "HB_KERNEL 6.12.1-1-amd64\n"
            "HB_THREAD pid=10 name=zfs ppid=2 mask=0-1 ok=1\n"
            "HB_THREAD pid=11 name=spl ppid=2 mask=0-1 ok=1\n"
            "HB_RESULT PASS threads=2 bind=0 expect=0-1 check=exact\n"
        )
        parsed = self.mod.parse_recipe_test_output(openzfs, text)
        self.assertEqual(parsed["actual"], "PASS")
        self.assertEqual(parsed["kernel_line"], "HB_KERNEL 6.12.1-1-amd64")
        self.assertEqual(len(parsed["threads"]), 2)
        self.assertEqual(parsed["masks"], {"0-1": 2})
        failed = self.mod.parse_recipe_test_output(
            openzfs, "HB_RESULT FAIL threads=0 bind=0 expect=0-1\n")
        self.assertEqual(failed["actual"], "FAIL")
        missing = self.mod.parse_recipe_test_output(openzfs, "no output\n")
        self.assertEqual(missing["result_line"], "")
        self.assertEqual(missing["actual"], "FAIL")

        # Recipe without a test section fails clearly before QEMU.
        proc = self.run_kh(
            "test", "k1", "--recipe", "example-kbuild",
            data_dir=self.data)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("does not define a test protocol", self.out(proc))
        self.assertIn("run --cmd", self.out(proc))

        # Payload resolution is optional for shell/run and required for
        # payload tests.
        old_config = self.mod.LOCAL_CONFIG_PATH
        old_payload_env = os.environ.pop("KERNEL_HARNESS_TEST_PAYLOAD",
                                         None)
        old_qemu = self.mod.preflight_qemu
        try:
            cfg = self.tmp / "no-local.json"
            self.mod.LOCAL_CONFIG_PATH = cfg
            self.assertIsNone(self.mod.resolve_test_payload(
                required=False))
            with self.assertRaises(self.mod.HarnessError) as cm:
                self.mod.resolve_test_payload(required=True)
            self.assertIn("no external test payload configured",
                          str(cm.exception))
            payload_file = self.write(self.tmp / "payload.c", "int main?")
            resolved = self.mod.resolve_test_payload(
                explicit=str(payload_file), required=False)
            self.assertEqual(resolved, payload_file)
            # cmd_test requires a payload for a payload test recipe.
            self.make_fake_kernel("k1")
            self.mod.preflight_qemu = lambda arch: None
            args = SimpleNamespace(
                data_dir=self.data, recipe="openzfs", kernel="k1",
                label="patched", bind=None, mode=None, cpus=4,
                isolate=None, memory=1024, timeout=None, guest_module=[],
                loglevel=3, expect="pass", test_payload=None, append=[],
                numa=0)
            with self.assertRaises(self.mod.HarnessError) as cm:
                self.mod.cmd_test(args)
            self.assertIn("no external test payload configured",
                          str(cm.exception))
            # Recipe-declared kernel config requirements fail clearly.
            bad_data = self.tmp / "data-badcfg"
            bad_data.mkdir()
            old_data = self.data
            self.data = bad_data
            try:
                self.make_fake_kernel("k1", config="# CONFIG_CPU_ISOLATION "
                                      "is not set\n")
                args.data_dir = bad_data
                err = io.StringIO()
                with contextlib.redirect_stderr(err):
                    with self.assertRaises(SystemExit):
                        self.mod.cmd_test(args)
                self.assertIn("CONFIG_CPU_ISOLATION", err.getvalue())
            finally:
                self.data = old_data
        finally:
            self.mod.LOCAL_CONFIG_PATH = old_config
            self.mod.preflight_qemu = old_qemu
            if old_payload_env is not None:
                os.environ["KERNEL_HARNESS_TEST_PAYLOAD"] = old_payload_env

    def test_guest_overlays_modules_conf_guest_dirs_and_loader(self):
        openzfs = self.mod.load_recipe("openzfs")
        label = self.data / "build" / "k1" / "patched"
        self.write(label / "modules/spl.ko", elf_module_bytes())
        self.write(label / "modules/zfs.ko", elf_module_bytes())
        self.write(label / "manifest.json", json.dumps({
            "modules": {"spl.ko": {"sha256": "a", "size": 1},
                        "zfs.ko": {"sha256": "b", "size": 1}}}))
        payload = self.write(self.tmp / "payload.bin", elf_module_bytes())
        overlays = self.mod.make_guest_overlays(
            self.data, "cmd", label, recipe=openzfs, payload=payload,
            cmd_script="#!/bin/sh\necho hi\n", arch="amd64")
        self.assertIn("test/cmd.sh", overlays)
        self.assertIn("test/payload", overlays)
        self.assertIn("test/spl.ko", overlays)
        self.assertIn("test/zfs.ko", overlays)
        self.assertIn("test/modules.conf", overlays)
        self.assertEqual(overlays["etc/zfs"], ("dir",))
        self.assertEqual(overlays["var/run/zfs"], ("dir",))
        conf = overlays["test/modules.conf"][1].decode()
        lines = [ln for ln in conf.splitlines() if ln.strip()]
        self.assertEqual(lines[0], "# flag|name|file|params")
        self.assertEqual(lines[1],
                         "load|spl|spl.ko|spl_taskq_thread_bind=0")
        self.assertEqual(lines[2], "load|zfs|zfs.ko|")
        self.assertIn("insmod", self.mod.LOAD_MODULES_SH)
        self.assertIn("/test/modules.conf", self.mod.LOAD_MODULES_SH)
        self.assertEqual(self.mod.TEST_RUN_SH,
                         "#!/bin/sh\nexec /test/payload\n")

        # load=false entries are recorded as skip and not loaded; glob
        # outputs are attributed through manifest module metadata.
        fixture = self.load_fixture(
            self.base_recipe(
                name="globbb",
                modules=[
                    {"name": "solo", "path": "solo.ko", "load": False},
                    {"name": "pair", "paths": ["p*.ko"], "load": True,
                     "params": ["x=1"]},
                ]),
            name="globbb")
        glabel = self.tmp / "glabel"
        self.write(glabel / "modules/solo.ko", elf_module_bytes())
        self.write(glabel / "modules/p1.ko", elf_module_bytes())
        self.write(glabel / "modules/p2.ko", elf_module_bytes())
        self.write(glabel / "manifest.json", json.dumps({
            "modules": {
                "solo.ko": {"name": "solo", "sha256": "s", "size": 1,
                            "load": False, "params": []},
                "p1.ko": {"name": "pair", "sha256": "p1", "size": 1,
                          "load": True, "params": ["x=1"]},
                "p2.ko": {"name": "pair", "sha256": "p2", "size": 1,
                          "load": True, "params": ["x=1"]},
            }}))
        entries = self.mod.label_module_entries(glabel, fixture)
        self.assertEqual([e["file"] for e in entries],
                         ["solo.ko", "p1.ko", "p2.ko"])
        self.assertEqual([e["load"] for e in entries],
                         [False, True, True])
        conf2 = self.mod.modules_conf_content(entries)
        self.assertIn("skip|solo|solo.ko|", conf2)
        self.assertIn("load|pair|p1.ko|x=1", conf2)
        self.assertIn("load|pair|p2.ko|x=1", conf2)
        missing = self.mod.label_module_entries(
            self.tmp / "no-such-label", fixture)
        self.assertTrue(all(e["path"] is None for e in missing))
        self.assertFalse(any(not ln.startswith("#")
                             for ln in self.mod.modules_conf_content(
                                 missing).splitlines()))

    def test_source_contract_validation(self):
        data = self.base_recipe(
            name="gitsrc",
            source={"kind": "git",
                    "required_paths": ["configure.ac", "module", "lib"]})
        recipe = self.load_fixture(data, name="gitsrc")
        tree = self.tmp / "source-tree"
        tree.mkdir()
        self.write(tree / "configure.ac", "AC_INIT\n")
        self.assertFalse(self.mod.source_matches_recipe(tree, recipe))
        with self.assertRaises(self.mod.HarnessError) as cm:
            self.mod.validate_source_tree(tree, recipe)
        msg = str(cm.exception)
        self.assertIn("does not match recipe 'gitsrc'", msg)
        self.assertIn("module", msg)
        self.assertIn("--src", msg)
        (tree / "module").mkdir()
        (tree / "lib").mkdir()
        self.assertTrue(self.mod.source_matches_recipe(tree, recipe))
        self.mod.validate_source_tree(tree, recipe)
        with self.assertRaises(self.mod.HarnessError) as cm:
            self.mod.validate_source_tree(self.tmp / "absent-tree", recipe)
        self.assertIn("does not exist", str(cm.exception))
        local = self.base_recipe(name="localsrc")
        del local["source"]
        self.assertEqual(self.mod.recipe_source(local)["kind"], "git")
        local["source"] = {"kind": "local", "dir": "src"}
        self.load_fixture(local, name="localsrc")
        with self.assertRaises(self.mod.HarnessError) as cm:
            self.mod.validate_source_tree(self.tmp / "other-local",
                                          local)
        self.assertIn("does not exist", str(cm.exception))

    # -- clean and repo hygiene --------------------------------------------

    def test_clean_recipe_qualified_build_and_userland_paths(self):
        kdir = self.make_fake_kernel("k1", label=None)
        self.write(kdir / "manifest.json",
                   (kdir / "manifest.json").read_text())
        self.make_fake_kernel("k2", label=None)
        self.make_fake_kernel("k3", label=None)
        nested_k1_patched = (
            self.data / "build/k1/example-kbuild/patched")
        nested_k1_base = self.data / "build/k1/example-kbuild/base"
        legacy_k1_patched = self.data / "build/k1/patched"
        nested_k2_patched = (
            self.data / "build/k2/example-kbuild/patched")
        nested_k3_patched = (
            self.data / "build/k3/example-kbuild/patched")
        for path in (nested_k1_patched, nested_k1_base, legacy_k1_patched,
                     nested_k2_patched, nested_k3_patched):
            self.write(path / "marker", "x")
        proc = self.run_kh(
            "clean", "builds", "--yes", "--kernel", "k1",
            "--label", "patched", data_dir=self.data)
        self.assertEqual(proc.returncode, 0, self.out(proc))
        self.assertFalse(nested_k1_patched.exists())
        self.assertFalse(legacy_k1_patched.exists())
        self.assertTrue(nested_k1_base.exists())
        self.assertTrue(nested_k2_patched.exists())
        self.assertTrue(nested_k3_patched.exists())
        proc = self.run_kh(
            "clean", "builds", "--yes", "--kernel", "k3",
            "--label", "patched", data_dir=self.data)
        self.assertEqual(proc.returncode, 0, self.out(proc))
        self.assertFalse(nested_k3_patched.exists())
        self.assertFalse((self.data / "build/k3").exists())

        # Nested recipe userland export paths and label filtering.
        legacy_ul = self.data / "userland/patched"
        nested_ul_patched = (
            self.data / "userland/example-kbuild/patched")
        nested_ul_base = self.data / "userland/example-kbuild/base"
        for path in (legacy_ul, nested_ul_patched, nested_ul_base):
            self.write(path / "root/bin/tool", "x")
        proc = self.run_kh(
            "clean", "userland", "--yes", "--label", "patched",
            data_dir=self.data)
        self.assertEqual(proc.returncode, 0, self.out(proc))
        self.assertFalse(legacy_ul.exists())
        self.assertFalse(nested_ul_patched.exists())
        self.assertTrue(nested_ul_base.exists())
        proc = self.run_kh(
            "clean", "userland", "--yes", "--label", "base",
            data_dir=self.data)
        self.assertEqual(proc.returncode, 0, self.out(proc))
        self.assertFalse(nested_ul_base.exists())
        self.assertFalse((self.data / "userland/example-kbuild").exists())

    def test_core_has_no_recipe_specific_identifiers(self):
        text = HARNESS.read_text().lower()
        forbidden = [
            "openzfs", "zfs", "spl.ko", "zfs.ko", "zpool", "zdb",
            "zinject", "spl_taskq_thread_bind", "hb_bind", "hb_expect",
            "hb_check", "hb-affinity", "hb_affinity", "hb_kernel",
            "hb_result", "hb_thread", "--with-config",
            "--enable-linux-experimental", "--enable-debug", "/etc/zfs",
            "/var/run/zfs", "uuid-dev", "libblkid-dev", "libudev-dev",
            "libssl-dev", "libtirpc-dev", "libaio-dev", "libelf-dev",
            "zfsutils-linux", "check_userland_host_deps",
        ]
        for token in forbidden:
            self.assertNotIn(token, text,
                             f"core contains recipe-specific token {token!r}")
        openzfs = self.mod.load_recipe("openzfs")
        self.assertEqual(openzfs["name"], "openzfs")
        self.assertEqual([m["path"] for m in openzfs["modules"]],
                         ["module/spl.ko", "module/zfs.ko"])
        self.assertEqual(openzfs["test"]["modes"]["isolcpus"]["arg"],
                         "isolcpus={isolated}")
        example = self.mod.load_recipe("example-kbuild")
        self.assertEqual(example["build"]["kind"], "kbuild")
        self.assertTrue((example["_dir"] / "src" /
                         "example_kbuild.c").is_file())
        example_c = (example["_dir"] / "src" /
                     "example_kbuild.c").read_text()
        self.assertIn("GPL-2.0-or-later", example_c)
        self.assertIn("MODULE_LICENSE", example_c)
        # CLI recipe list/validate and --recipe flags.
        proc = self.run_kh("recipe", "list")
        self.assertEqual(proc.returncode, 0, self.out(proc))
        out = self.out(proc)
        self.assertIn("openzfs", out)
        self.assertIn("example-kbuild", out)
        proc = self.run_kh("recipe", "validate")
        self.assertEqual(proc.returncode, 0, self.out(proc))
        self.assertIn("valid: openzfs", self.out(proc))
        self.assertIn("valid: example-kbuild", self.out(proc))
        proc = self.run_kh("recipe", "validate", "openzfs")
        self.assertEqual(proc.returncode, 0, self.out(proc))
        proc = self.run_kh("recipe", "validate", "missing-recipe")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("unknown recipe", self.out(proc))
        for cmd in ("build", "test", "run", "shell", "userland"):
            proc = self.run_kh(cmd, "--help")
            self.assertEqual(proc.returncode, 0, f"{cmd}: {self.out(proc)}")
            self.assertIn("--recipe", self.out(proc))
            self.assertNotIn("OpenZFS", self.out(proc))
        proc = self.run_kh("test", "--help")
        self.assertIn("--bind", self.out(proc))
        self.assertIn("--mode", self.out(proc))
        proc = self.run_kh("userland", "--help")
        self.assertIn("userland", self.out(proc))


if __name__ == "__main__":
    unittest.main()
