# Contributing to kernel-harness

`kernel-harness` is licensed under **GPL-2.0-or-later**. See `LICENSE` for
the full text. By contributing you agree that your contributions are provided
under the same license.

## Scope and architecture

This repository is a reusable direct-kernel QEMU test harness. The generic core
(`kernel-harness.py`) handles kernel acquisition, caching, manifests, builds,
guest runtime and CLI. Project-specific glue lives in drop-in recipes under
`recipes/<name>/recipe.json` (plus optional executable hooks or recipe-local
source); `recipes/openzfs/` and `recipes/example-kbuild/` are the shipped
examples. The core must not gain OpenZFS-specific identifiers or tests.

Start with `README.md` for the repository layout, supported sources,
architecture/flavor matrices, recipe schema, hook ABI, cache/manifest format and
clean/pin/prune semantics. `docs/recipe-authoring.md` is a short walkthrough
using the shipped `example-kbuild` recipe.

## Ground rules

- Use the Python standard library only; do not add third-party runtime
  dependencies.
- The harness and its tests must never invoke sudo or package managers, never
  load modules on the host, and never create host pools. Host prerequisites are
  installed manually by the operator and are only checked/reported when missing;
  all module loading and boot tests happen inside QEMU guests.
- Keep distribution/platform behavior in adapters and arch profiles and project
  behavior in recipes, not in shared core paths.
- Runtime data (`data/`), local configuration (`harness.local.json`,
  `*.local.json`) and generated caches/logs are gitignored. Never commit runtime
  data, secrets, tokens, SSH keys, personal host paths or generated artifacts.
- Tests must be deterministic, offline, and use temporary data directories
  (`tempfile.mkdtemp`) with cleanup; never mutate a real `data/` cache.

## Running tests and validation without host mutation

From the repository root:

```sh
make test              # stdlib fixture/hygiene tests (temp dirs only)
make recipe-validate   # static validation of every shipped recipe
make check             # both of the above
```

Equivalent direct commands:

```sh
PYTHONDONTWRITEBYTECODE=1 python3 -B -m unittest discover -s tests -v
PYTHONDONTWRITEBYTECODE=1 python3 -B kernel-harness.py recipe validate
```

These targets do not require host build tools, network access, QEMU or live
repositories. Live build/boot checks are optional, need the host prerequisites
listed in `README.md`, and should use a temporary `--data-dir` instead of a
shared cache whose labels/logs should be kept. Do not install packages or load
host modules from tests or harness code.

## Adding tests

- Add standard-library `unittest` cases under `tests/` (`test_*.py`); keep them
  deterministic, offline, temp-dir scoped and free of host mutation.
- Add behavioral coverage for fixes and new CLI/recipe behavior; pure refactors
  do not need artificial reproducers. For asynchronous checks use bounded waits
  and useful failure diagnostics.
- `tests/test_repo_hygiene.py` enforces shipped recipe validation, expected CLI
  subcommands, ignore rules, absence of tracked runtime data/secrets/personal
  paths, SPDX headers and documentation pointers. Keep it passing when adding
  files.
- Run `make check` before opening a pull request.

## Adding recipes

- Add only `recipes/<name>/recipe.json` (plus optional executable hook scripts
  or recipe-local source). Do not edit `kernel-harness.py` for project glue.
- Follow the canonical schema, placeholders, hook ABI, validation rules and
  acceptance checklist in `README.md` under "Recipes" and "Recipe authoring
  checklist". `docs/recipe-authoring.md` shows a minimal workflow with
  `example-kbuild`.
- JSON manifests cannot carry comments; repository documentation states that
  the repository and its recipes are GPL-2.0-or-later. Hook scripts and source
  files carry `SPDX-License-Identifier: GPL-2.0-or-later` headers.
- Validate with `recipe validate`, add fixture tests and update docs when
  recipe behavior changes.

## Code style and repository hygiene

- Match the existing `kernel-harness.py` style: standard-library Python 3,
  small helpers, clear and actionable error messages, and no unrelated
  refactoring.
- Keep changes focused; preserve existing CLI behavior, legacy kernel aliases,
  cache/manifest compatibility and documented output where possible.
- Do not commit `data/`, `harness.local.json`, `*.local.json`, `__pycache__/`,
  `*.pyc`, logs, keys, temporary files or generated caches; `.gitignore` covers
  these. Run `git status` and `git diff --check` before committing.
- Do not hide failures with test skips, excluded checks or suppressed errors;
  report real prerequisites and limitations instead.
- Source, test and example files use SPDX `GPL-2.0-or-later` headers; keep
  `LICENSE` and license statements consistent.

## Commits and pull requests

- Use clear commit subjects/body lines (<= 72 characters) and sign off
  (`git commit -s`, `Signed-off-by: Name <email>`).
- Keep each change independently reviewable; update tests and documentation
  together with code.
- Do not force-push `main` or rewrite shared history, and do not commit runtime
  data or secrets.
- In a pull request, state the host prerequisites, commands/tests run and any
  remaining limitations. Security or hygiene issues (secrets, personal paths,
  unsafe defaults) should be resolved before merge.
