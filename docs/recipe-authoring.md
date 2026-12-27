# Recipe authoring quick start

`README.md` is the canonical reference for the recipe schema, placeholders,
hook environment ABI, cache keys, validation errors and the acceptance
checklist. This page is a short walkthrough using the shipped
`recipes/example-kbuild/` recipe; all repository recipes are
GPL-2.0-or-later (see `LICENSE` and `CONTRIBUTING.md`).

A recipe is a drop-in directory under `recipes/<name>/` containing
`recipe.json` (schema 1) plus optional executable hook scripts or
recipe-local source. The shipped examples are:

- `recipes/example-kbuild/` — minimal generic out-of-tree `kbuild` module
  with local source (`src/example_kbuild.c`, `src/Makefile`).
- `recipes/openzfs/` — commands-based module/userland build with an external
  payload test protocol (the payload itself stays outside this repository).

## 1. Validate statically

Validation needs no host build tools, network access or data directory:

```sh
make recipe-validate
# or:
K=~/workspace/vm/kernel-harness/kernel-harness.py
$K recipe validate
$K recipe validate example-kbuild
$K recipe list
```

`recipe validate` prints every structural error and exits nonzero on failure.

## 2. Build and run the example module

Host build prerequisites and QEMU are listed in `README.md`; the harness never
installs them, invokes sudo, loads host modules or creates host pools. Use a
scratch data directory for experiments. With an extracted kernel (`<kernel-id>`,
for example a cached Debian/Ubuntu kernel):

```sh
K=~/workspace/vm/kernel-harness/kernel-harness.py
DATA=$(mktemp -d /tmp/kh-recipe.XXXXXX)
$K fetch --distro debian --release trixie --arch amd64 --data-dir "$DATA"
$K build <kernel-id> --recipe example-kbuild --label example --data-dir "$DATA"
$K run <kernel-id> --recipe example-kbuild --label example \
  --cmd 'cat /tmp/modules.load.log; grep "^example_kbuild " /proc/modules' \
  --data-dir "$DATA"
```

`build` compiles against the extracted headers on the host; `run` boots the
kernel in QEMU, loads the declared module with its `params`, and powers off.
Host module loading is never used.

## 3. Add a drop-in recipe

1. Create `recipes/<name>/recipe.json` (and a local source directory if using
   `"source": {"kind": "local", "dir": "src"}`). Do not edit
   `kernel-harness.py`.
2. Declare `"schema": 1`, matching `"name"` (directory name), `"description"`,
   the `"source"` contract, `"build"` (`commands`, `kbuild` or `hook`),
   ordered `"modules"` with output paths/globs and optional `"params"`, and
   optional `userland`, `test`, `guest_dirs`, `requires` and `legacy_*` flags.
3. Use the documented placeholders in `README.md` (for example
   `{linux_src}`, `{linux_obj}`, `{build_dir}`, `{jobs}`, `{kernel_cc}`,
   `{debug_args}`); keep paths relative and safe.
4. Validate with `$K recipe validate <name>`, then test a build/boot with a
   temporary `--data-dir`. Add fixture tests and docs for new behavior and keep
   `make check` passing.
5. Review the "Recipe authoring checklist (acceptance criteria)" in
   `README.md` for module ordering, stable output basenames, `--no-debug`
   support, ELF arch/vermagic validation and no project-specific core changes.
