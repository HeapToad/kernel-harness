# Direct-kernel QEMU test harness

Reusable, low-cost way to test kernel-module changes across many kernels and
distributions without downloading or installing full cloud images / VMs.

The harness fetches individual kernel/header packages from supported upstream
repositories (not full images), builds recipe-declared kernel modules against
those headers on the host, and boots the kernel with a tiny generated initramfs
in QEMU. Recipes are drop-in JSON manifests under `recipes/<name>/`; this
repository ships an OpenZFS recipe (`recipes/openzfs/recipe.json`) and a
minimal generic `kbuild` example (`recipes/example-kbuild/`). It supports
**amd64** and **arm64** as first-class canonical architectures for kernel
acquisition, module builds and guest boot tests. Debian behavior, cached
kernels, build labels and custom kernels from earlier versions remain usable
through legacy aliases.

Supported sources: Debian, Ubuntu, Fedora, AlmaLinux, RockyLinux, and optional
RHEL proper through an explicitly configured repository. See
[Supported sources](#supported-sources).

One run needs only:

- the kernel's `vmlinuz` (from the distro kernel image package),
- extracted headers/kernel-devel for compiling the modules on the host,
- a tiny generated initramfs (PID 1 test binary + recipe-declared `.ko`
  files).

There is no cloud-init, no apt in a guest, and no persistent disk. An optional
kernel-independent base rootfs adds busybox `init`, static dropbear SSH, a 9p
host share, and (on amd64) qemu-guest-agent so tests can be shell scripts
instead of new C programs. Serial-only `test` remains lean and unchanged in
behavior.

## Repository layout and files

`~/workspace/vm/kernel-harness/` is the standalone git repository root. It
contains the real CLI source (not a symlink), `README.md`, `LICENSE`
(GPL-2.0-or-later), `.gitignore`, and an optional ignored local config
`harness.local.json`. Runtime state lives under `data/` and is gitignored.
The harness source and documentation are licensed GPL-2.0-or-later; see
`LICENSE` for the full text.

| Path | Purpose |
|---|---|
| `<repo>/kernel-harness.py` | Fetch/list/pin/unpin/prune/clean/recipe/build/test/shell/run/userland/qga/stop CLI |
| `<repo>/recipes/` | Drop-in recipe directories (`recipes/openzfs/`, generic `recipes/example-kbuild/`); all project-specific build/module/test/userland glue lives here |
| `<repo>/tests/` | Stdlib-only fixture tests for clean, pinning, prune and recipes (temp data dirs; no real data changes) |
| `<repo>/data/` | Default data directory (override with `--data-dir` or `KERNEL_HARNESS_DIR`) |
| `<repo>/harness.local.json` | Optional ignored local config, e.g. `{"test_payload": "/abs/path/init.c", "source_repo": "/path/to/zfs", "default_recipe": "openzfs"}` |
| external test payload | Optional C source kept outside the repo (for OpenZFS: `.meta/workflow/kernel-harness/init.c`); compiled as `/test/payload` |

The optional external test payload is resolved in this priority order:
`--test-payload PATH` (`test`, `run`, `shell`), `KERNEL_HARNESS_TEST_PAYLOAD`,
the `test_payload` key in `<repo>/harness.local.json`. Recipes with a payload
test section require a payload (`test` fails clearly if none is configured);
`run`/`shell` compile and include it only when configured. The compiled helper
is cached per arch under `cache/` (amd64) or `cache/arm64/` together with an
`init.stamp` recording the payload path/content digest; changing either
recompiles the helper. Keeping OpenZFS-specific test code external and
described by `recipes/openzfs/recipe.json` lets the harness core remain generic.

Recipe selection priority is `--recipe NAME`, `KERNEL_HARNESS_RECIPE`, then
`default_recipe` in `harness.local.json`; with none selected, commands that use
recipes fail with the available recipe list. The optional `source_repo`
local-config key supplies a default git source tree for the OpenZFS recipe when
the current directory is not an OpenZFS checkout (for example, when running
from the harness repository root).

The data directory contains:

```text
cache/
  index/<distro>/<release>/<arch>/<stream>.json   normalized candidate indexes
  index/<suite>.json                              legacy Debian amd64 index
  meta/<distro>/<release>/<arch>/...              raw Release/Packages/repomd/primary/pockets and keys
  meta/<distro>/series.json|releases.json|bodhi.json  discovery caches
  pkgs/<distro>/<release>/<arch>/<filename>       package cache (transient; kept with --keep-debs/--keep-packages)
  tmp/                                            atomic staging (cleaned on failure)
  locks/                                          fcntl.flock lock files
  boot-images/<safe>.img + .json                  derived normalized arm64 boot images + metadata
  tool-libs/<distro>-<arch>-<libc>-<version>/     newer libc for packaged host build tools
  rootfs/, rootfs.stamp, init, init.stamp         amd64 base rootfs + compiled payload cache/stamp
  busybox/busybox, dropbear/, qga/root/, ssh/     amd64 guest helpers and harness SSH key
  arm64/rootfs, arm64/rootfs.stamp, arm64/init    arm64 base rootfs + stamp
  arm64/busybox/busybox, arm64/dropbear/          arm64 guest helpers (no QGA)
  debs/<suite>/                                   legacy Debian helper deb cache
kernels/<id>/
  root/                                           extracted package payload
  vmlinuz -> ...                                  kernel image (or link to in-root path)
  manifest.json                                   normalized manifest (schema 2; legacy schemas readable)
  .pinned                                         optional pin sidecar JSON (manifest is never rewritten)
  boot-modules/                                   guest module closure + modules.dep + manifest.json
build/<id>/<label>/                               legacy-compatible recipes (OpenZFS)
build/<id>/<recipe>/<label>/                      other recipes (avoids label collisions)
  modules/<recipe module basenames>               built modules (e.g. spl.ko, zfs.ko)
  manifest.json, build.log                        build recipe metadata + record/log
  initramfs*.cpio.gz, initramfs*.stamp            cached test/cmd/shell initramfs
userland/<label>/{root/,manifest.json,build.log}  legacy-compatible userland export
userland/<recipe>/<label>/...                     other recipe userland exports
run/                                              detached-guest state JSON and qga/qmp sockets
share/                                            fallback 9p host share when no userland export exists
logs/                                             serial/qemu logs from boots
```

Existing Debian directories such as `kernels/trixie-6.12.117+deb13` and their
`build/` trees are **not renamed**. New canonical IDs are added as aliases; see
[Kernel IDs and legacy aliases](#kernel-ids-and-legacy-aliases).

Cache size is small relative to VM images, but multi-distro/multi-arch kernels
and packages add up; use `prune` for cache hygiene and see
[Clean](#clean) for safe targeted cleanup.

## Requirements on the host

Present on the verification host (Debian 12 bookworm, x86_64, GCC 12.2.0):
`python3` (stdlib only), `dpkg-deb`, `rpm`, `rpm2cpio`, `cpio`, `xz`, `zstd`,
`gzip`, `bzip2`, `gpg`, `gpgv`, `pahole`, `objcopy`, `readelf`, `qemu-system-x86_64`
(with `virtio-9p-pci`, `virtio-serial-pci` and standard virtio devices), `gcc`,
`make`, `patch`, `flex`, `bison`, `bc`, `ssh`/`ssh-keygen`.

The harness never invokes sudo or package managers, never loads modules on the
host, and never creates host pools. Install host prerequisites manually; all
module loading and boot tests happen inside QEMU guests. Missing required
tools fail with exact command/package prerequisites. Arm64 guest rootfs helpers
are cross-built; `crypt()` is probed with the selected compiler and, when
absent from the cross sysroot, static dropbear is built with password
authentication disabled (guest root login is key-only).

| Purpose | Required tools | Notes |
|---|---|---|
| Debian/Ubuntu fetch | `python3`, `dpkg-deb`, `xz` | Host `zstd` only for `.zst` metadata (not needed for apt indexes) |
| Fedora/AlmaLinux/RockyLinux/RHEL fetch | `python3`, `rpm`, `rpm2cpio`, `cpio`, `zstd`, `xz`, `gzip` | Fedora primary metadata is `.xml.zst`; host `zstd` is required and reported if missing |
| Module builds (amd64) | `gcc`, `make`, `patch`, `flex`, `bison`, `bc`, `objcopy` | Packaged distro kbuild tools may need a newer `libc6`/`glibc`; the harness downloads it per distro into `cache/tool-libs/` |
| Module builds (arm64) | `aarch64-linux-gnu-gcc`, `aarch64-linux-gnu-as`, `-ld`, `-ar`, `-objcopy`, `-objdump`, `-nm`, `-strip`, `-readelf` | Installed on the verification host: `gcc-aarch64-linux-gnu` 4:12.2.0-3, `gcc-12-aarch64-linux-gnu` 12.2.0-14cross1, `binutils-aarch64-linux-gnu` 2.40-2, `libc6-dev-arm64-cross` 2.36-8cross1, `libgcc-12-dev-arm64-cross` 12.2.0-14cross1, `linux-libc-dev-arm64-cross` 6.1.4-1cross1. The cross sysroot lacks `libcrypt`; static guest dropbear is then built key-only (see rootfs notes) |
| Guest boot (amd64) | `qemu-system-x86_64` | `-accel kvm -cpu host`, `ttyS0` |
| Guest boot (arm64) | `qemu-system-aarch64` | Installed on the verification host via Debian 12 `qemu-system-arm` 1:7.2+dfsg-7+deb12u18+b3 (`qemu-system-aarch64` QEMU 7.2.22), plus `qemu-efi-aarch64` 2022.11-6+deb12u2 / `qemu-efi-arm`; `-machine virt`, `-cpu max`, TCG on x86_64 hosts, `ttyAMA0` |
| Optional userland export (amd64 only) | Example (OpenZFS recipe): `gcc`, `make`, `autoconf`, `automake`, `libtool` (`libtoolize`), `uuid-dev`, `zlib1g-dev`, `libblkid-dev`, `libudev-dev`, `libssl-dev`, `libtirpc-dev`, `libaio-dev`, `libelf-dev`, `ssh-keygen` | Recipe-declared `requires` entries are checked preflight and report exact missing package names; the harness never installs packages and does not substitute distro-provided userland binaries |
| GPG verification (best effort) | `gpg`, `gpgv`, distro keyring/key | Checksums are mandatory; GPG is recorded truthfully as verified/unverified/unavailable and never blocks default fetch |

Environment variables:

| Variable | Meaning |
|---|---|
| `KERNEL_HARNESS_DIR` | Default data directory (same as `--data-dir`; default `<repo>/data`) |
| `KERNEL_HARNESS_RECIPE` | Default recipe name (overridden by `--recipe`; then `default_recipe` in `harness.local.json`) |
| `KERNEL_HARNESS_TEST_PAYLOAD` | External test payload source path (overridden by `--test-payload`) |
| `KERNEL_HARNESS_LOCK_TIMEOUT` | Lock wait timeout in seconds (default `600`) |
| `KERNEL_CC`, `KERNEL_LD` | Override host compiler/linker for native amd64 builds |
| `KBUILD_BUILD_USER`, `KBUILD_BUILD_HOST`, `KBUILD_BUILD_TIMESTAMP` | Override deterministic kbuild defaults (`kernel-harness`, `kernel-harness`, `Thu Jan  1 00:00:00 UTC 1970`) |
| `UBUNTU_ARCHIVE_KEYRING` | Ubuntu archive keyring for optional `gpgv` Release verification |
| `RHEL_REPO_URL`, `RHEL_REPOS` | Configure RHEL repository (see [RHEL proper](#rhel-proper-optional)) |
| `RHEL_USER`, `RHEL_PASSWORD` | Optional HTTP Basic credentials for RHEL repos |
| `ALMALINUX_GPG_KEYRING`, `ROCKY_GPG_KEYRING`, `RHEL_GPG_KEYRING`, `RHEL_GPG_KEY_URL` | Optional GPG keyring/key URL overrides |

## Supported sources

| Distro | Releases | Streams | Canonical arches | Discovery / repositories | Kernel packages | Notes |
|---|---|---|---|---|---|---|
| Debian | `trixie`, `trixie-backports`, `forky`, `sid`, `experimental`, `bookworm`, `bullseye` (archive); `bookworm-backports`/`bullseye-backports` usable via `--suite` | `default` (release suites), `backports` (`*-backports`) | `amd64`, `arm64` | `https://deb.debian.org/debian` and `https://archive.debian.org/debian`; `dists/<suite>/main/binary-<arch>/Packages.xz`; `InRelease`/`Release` | `linux-image-*` (old style) or split `linux-binary-*`/`linux-base-*`/`linux-modules-*` plus `linux-headers-*` arch/common, `linux-kbuild-*`, `linux-compiler-*` | Old and split packaging both resolved from index metadata; excludes `cloud`, `rt`, `dbg`, `unsigned`, arm64 `-16k` |
| Ubuntu | Non-EOL series from Launchpad (`Active Development`, `Current Stable Release`, `Supported`); numeric (`24.04`) or codename (`noble`) accepted; `--release` override | `ga`, `hwe`, `backports` (only when published) | `amd64`, `arm64` | amd64: `https://archive.ubuntu.com/ubuntu`; arm64: `https://ports.ubuntu.com/ubuntu-ports`; pockets `<series>`, `-updates`, `-security`, `-backports` | Meta `linux-image-generic` (GA) / `linux-image-generic-hwe-<numeric-series>` (HWE) resolved to concrete `linux-image-<rel>-generic` or `linux-image-unsigned-<rel>-generic`, headers arch/common (`linux-headers-*` / `linux-hwe-<minor>-headers-*`), `linux-modules-*`, `linux-modules-extra-*` metadata when present, `linux-base` | Generic flavor only; `-64k`, `-edge`, non-generic flavors, `linux-main-modules-*` excluded; SHA512-only metadata accepted for development series (stonking/tenacious); `trusty` uses `Release` + `Packages.gz`; exact-series HWE required; backports currently publish no kernel packages and report `unpublished` |
| Fedora | Currently supported numeric releases from Bodhi (verified F44/F45), fallback directory listing; `--release` override | `default` (GA + updates) | `amd64`, `arm64` (repo `x86_64`/`aarch64`) | `https://dl.fedoraproject.org/pub/fedora/linux/releases/<rel>/Everything/<repo_arch>/os` and `.../updates/<rel>/Everything/<repo_arch>` (no `/os`); repomd -> primary `.xml.zst`/`.gz`/`.xz` | `kernel-core`, `kernel-devel`, `kernel-devel-matched` (when present), `kernel-headers` (independent EVR, newest selected independent of core), module packages `kernel-modules-core`/`kernel-modules`/`kernel-modules-extra` metadata-only on demand | `updates-testing`, rawhide, debug, UKI, realtime excluded; exact-EVR devel/modules; RPM ghost `/boot/*` entries are not payload; arm64 ships DTBs |
| AlmaLinux | Majors `8`, `9`, `10` | `default` (BaseOS + AppStream) | `amd64`, `arm64` | `https://repo.almalinux.org/almalinux/<major>/{BaseOS,AppStream}/<repo_arch>/os`; repomd -> primary `.xml.gz` | `kernel-core`, `kernel-devel`, `kernel-devel-matched` when present, `kernel-headers`, module packages metadata-only | Major 8: modules inside `kernel-core`, no `kernel-modules-core`; majors 9/10: split `kernel-modules-core` + `kernel-modules` + on-demand `kernel-modules-extra`; exact EVR matching; repomd signatures verified live with downloaded repo keys |
| RockyLinux | Majors `8`, `9`, `10` | `default` (BaseOS + AppStream) | `amd64`, `arm64` | `https://dl.rockylinux.org/pub/rocky/<major>/{BaseOS,AppStream}/<repo_arch>/os` | Same RPM family and per-major variants as AlmaLinux | repomd signatures verified live |
| RHEL proper | Explicit major (e.g. `9`) | `default` | `amd64`, `arm64` | Only via `RHEL_REPO_URL` or `RHEL_REPOS`; `file://` allowed; optional HTTP Basic auth | Same RPM family as AlmaLinux/RockyLinux (major variants handled) | Subscription-gated without config; no live access used; validated with local `file://` repo fixture |

Explicitly **unsupported / out of scope**:

- Debian/Ubuntu edge or non-generic flavors (`cloud`, `rt`, `dbg`, `unsigned`-only,
  `lowlatency`, `aws`, `azure`, `gcp`, `oem`, `gke`, `ibm`, `oracle`, `nvidia`,
  `intel`, `-64k`, `-edge`, arm64 `-16k`), and architectures other than
  `amd64`/`arm64`.
- Fedora `updates-testing`, rawhide, EPEL, debug/realtime/UKI kernels, and
  non-x86_64/aarch64 arches by default.
- RHEL without a configured repository; RHEL minor/EUS selection beyond what
  the configured repository exposes.
- Distro-specific guest userland exports; arm64 OpenZFS userland export is
  deferred (kernel acquisition/build/test and a minimal arm64 boot rootfs are
  in scope).
- Building/loading host modules and creating host pools; no sudo.

### Ubuntu details

- Launchpad series discovery is cached at `cache/meta/ubuntu/series.json`
  (24 h TTL); obsolete series require explicit `--release` and warn.
- Pockets are aggregated with Debian version ordering; equal versions merge
  pocket origins. Release pocket is required; backports candidates are only
  those present in `<series>-backports`.
- Meta packages are resolved through dependency alternatives (`signed | unsigned`);
  concrete headers/common headers are resolved dynamically (for example
  `linux-headers-<rel>` or `linux-hwe-<minor>-headers-<rel>`).
- `linux-modules-*` and `linux-modules-extra-*` are recorded as metadata
  package records; payloads are downloaded on demand when boot-module closure
  needs them. `System.map` (shipped by the modules package) is not extracted
  during normal fetch; its absence is recorded and build does not require it.
- `stonking`/`tenacious` currently publish only SHA512 metadata; the harness
  verifies SHA512, stores the metadata hash type, and always computes/stores
  SHA256 of downloaded bytes. No repo SHA256 is claimed.

### RHEL proper (optional)

`RHEL_REPOS` accepts a comma/whitespace-separated or JSON list of complete
repository base URLs (each containing `repodata/repomd.xml`). `RHEL_REPO_URL`
accepts a base URL with layout
`<base>/<major>/{BaseOS,AppStream}/<arch>/os`; a base containing tokens such as
`{repo}`, `{major}`, `{arch}`/`{repo_arch}` is rendered per repository
(`{repo}`/`{repo_kind}` -> `BaseOS`/`AppStream`). `file://` mirrors are
supported. `RHEL_USER`/`RHEL_PASSWORD` add HTTP Basic authentication; embedded
URL credentials are rejected without echoing them; `RHEL_REPO_URL` and
`RHEL_REPOS` together are an error; a password without a user is an error.
Credentials are never printed, placed in manifest URLs or logged.

Without configuration, explicit `--distro rhel` `list`/`fetch` fails with a
subscription-gated message naming `RHEL_REPO_URL`, `RHEL_REPOS`, `RHEL_USER`,
`RHEL_PASSWORD`, and suggesting `almalinux`/`rocky`. Default `list` skips
unconfigured `rhel` with a warning. For `RHEL_REPOS`, an unambiguous major in
the repository URL allows release inference; otherwise pass `--release <major>`
or `--id`.

## Kernel IDs and legacy aliases

Canonical identity is `(distro, release, stream, arch)` and canonical kernel IDs
are:

```text
<distro>-<release>-<stream>-<arch>-<version_token>
```

- `distro`: `debian`, `ubuntu`, `fedora`, `almalinux`, `rocky`, `rhel`.
- `release`: Debian suite base (`bookworm`, `trixie`, `bullseye`, `forky`, `sid`,
  `experimental`); Ubuntu numeric series (`22.04`, `24.04`, ...); Fedora numeric
  release (`44`, ...); RHEL-family major (`8`, `9`, `10`).
- `stream`: Debian `default`/`backports`; Ubuntu `ga`/`hwe`/`backports`;
  Fedora/RHEL-family `default`.
- `arch`: `amd64` or `arm64` (input aliases `x86_64`/`x86-64`/`x64` and
  `aarch64` are accepted).
- `version_token`: Debian suffix (`6.12.117+deb13`), Ubuntu kernel
  release/flavor (`6.8.0-163-generic`), Fedora/RHEL-family kernel release with
  repo arch (`7.3.11-200.fc44.x86_64`, `5.14.0-741.38.1.el9_9.x86_64`).

Examples:

```text
debian-trixie-default-amd64-6.12.117+deb13
debian-trixie-backports-amd64-7.3.8+deb13
debian-trixie-default-arm64-6.12.117+deb13
ubuntu-24.04-ga-amd64-6.8.0-163-generic
ubuntu-24.04-hwe-amd64-7.0.0-56-generic
ubuntu-22.04-hwe-arm64-6.8.0-163-generic
fedora-44-default-amd64-7.3.11-200.fc44.x86_64
fedora-45-default-arm64-7.3.11-300.fc45.aarch64
almalinux-9-default-amd64-5.14.0-741.38.1.el9_9.x86_64
rocky-8-default-arm64-4.18.0-553.201.1.el8_10.aarch64
rhel-9-default-amd64-5.14.0-741.38.1.el9_9.x86_64
```

Legacy compatibility:

- Old Debian cached IDs and canonical aliases: `bookworm-6.1.0-50`,
  `trixie-6.12.117+deb13`, `trixie-backports-7.3.4+deb13`, `experimental-7.4`,
  etc. The old `<suite>-<suffix>` ID remains accepted everywhere a kernel ID is
  accepted (`fetch --id`, `build`, `test`, `run`, `shell`, `qga`, `stop`,
  `prune` filters via manifest).
- Custom kernels (`custom-*`, suite `custom`) have no distro metadata; they
  normalize as custom identities, keep their original paths/ID, and are never
  auto-pruned by distro refresh/prune logic. They remain buildable and bootable.
- Existing physical directories and build/log/userland directories are never
  renamed or recreated by alias resolution. Manifest loading normalizes legacy
  manifests in memory (`distro=debian`, `arch=amd64`, inferred release/stream,
  `canonical_id`, `legacy_ids`) without rewriting files (a legacy absolute
  data-root path recorded before consolidation is rebased to the active data
  directory on load).
- Exact physical directory names take precedence; an ambiguous alias fails with
  an explicit error listing matches. Building/testing a canonical ID finds
  existing `build/<legacy-id>/<label>/` trees.
- When a newer version is fetched for an identity that has an older extraction
  (including a legacy Debian directory), the new canonical directory is
  installed and the older extraction directory for the same identity is removed
  after success; its `build/`, `logs/`, `userland/` and custom kernels are
  preserved.

## Recipes

Recipe support keeps `kernel-harness.py` project-agnostic. The core owns
distro/index discovery, download/verification, kernel extraction/normalization,
caching/TTL/refresh/prune/locks, compiler/toolchain/kbuild normalization,
module artifact validation, QEMU boot, rootfs/initramfs, boot-module closure,
data layout, cleanup and recipe loading/validation. A recipe carries only
project-specific glue:

- how to obtain/validate source (optional; generic git/local export is in core);
- how to build modules against the selected kernel headers/kbuild;
- which module outputs exist and how to load them (order/parameters);
- optional `userland` build/export details and host prerequisite checks;
- optional `test` payload protocol (kernel cmdline/parse configuration).

Recipes never acquire kernels, manage QEMU/rootfs, load host modules, require
sudo, install packages or create host pools. Adding a module or project must
not require editing `kernel-harness.py`. The repository ships:

- `recipes/openzfs/recipe.json` — OpenZFS `spl`/`zfs` module build, userland
  export, external payload test protocol and host prerequisite declarations.
- `recipes/example-kbuild/` — minimal generic out-of-tree `kbuild` example and
  template (`recipe.json` + `src/example_kbuild.c`/`Makefile`).

The core contains no OpenZFS identifiers or OpenZFS test code; project-specific
names such as `spl.ko`, `zfs.ko`, `spl_taskq_thread_bind`, `zpool`/`zfs`/`zdb`/
`zinject`, `--enable-debug`, `/etc/zfs`, and the external payload's `hb_*`
protocol live in `recipes/openzfs/recipe.json`.

### Recipe selection and CLI

`--recipe NAME` is accepted by `build`, `userland`, `test`, `run` and `shell`.
Selection precedence is:

1. `--recipe NAME`
2. `KERNEL_HARNESS_RECIPE` environment variable
3. `default_recipe` in `harness.local.json`
4. otherwise a clear error listing available recipes

The ignored local config on the development host sets
`"default_recipe": "openzfs"` so pre-recipe OpenZFS commands keep working.
Users of the generic example pass `--recipe example-kbuild` (or set
`KERNEL_HARNESS_RECIPE`/`default_recipe`).

```sh
$K recipe list                 # name, build kind, module count, description
$K recipe validate [NAME]      # static validation (all recipes when NAME omitted)
$K build <kernel> --recipe openzfs --label patched
$K build <kernel> --recipe example-kbuild --label example
$K test <kernel> --recipe openzfs --label patched --mode isolcpus --bind 0
```

`recipe validate` reports every structural error with a nonzero exit status. It
does not require host build tools/packages; host/prerequisite checks run at
command preflight (after cache hits where applicable).

### Drop-in directory and manifest schema 1

A recipe is `recipes/<name>/recipe.json` plus optional executable hook scripts
and optional local source files. `schema` must be `1`; `name` must match the
directory name; `description` is required. Unknown fields are rejected to catch
typos. All file paths inside a recipe are relative to the recipe/source/build
directory, must not contain `..`/`.` components or absolute paths, and must not
escape those roots.

```json
{
  "schema": 1,
  "name": "example-kbuild",
  "description": "Example out-of-tree kernel module (kbuild template)",
  "source": {"kind": "local", "dir": "src"},
  "build": {"kind": "kbuild", "make_args": ["V=0"]},
  "modules": [
    {"name": "example_kbuild", "path": "example_kbuild.ko",
     "load": true, "params": ["greeting=hello_harness"]}
  ]
}
```

Manifest fields:

- **`source`** (optional; default `{"kind": "git"}`):
  - `kind: "git"`: core selects `--src`, then the cwd git top-level/cwd, then
    `source_repo` in `harness.local.json`, choosing the first candidate that
    contains all `required_paths`; `validate_source_tree()` gives a clear error
    when an explicit path lacks required entries. `--ref` selects the commit
    (default `HEAD`) and `--worktree-diff` applies tracked changes before
    build. Required paths are recipe-declared (OpenZFS: `configure.ac`,
    `module`, `lib`); core has no hardcoded project markers.
  - `kind: "local"`: `dir` (relative to the recipe directory) is copied into the
    build/export source directory itself. `--src`/`--worktree-diff` are rejected
    for local-source recipes. This is intended for self-contained generic
    examples/templates.
  - `required_paths` is also validated for local source trees.
- **`legacy_build_path` / `legacy_userland_path`** (bool, optional): when true,
  builds use the historical `build/<kernel>/<label>/` and userland exports use
  `userland/<label>/` paths and may reuse legacy manifests without recipe
  metadata. The migrated OpenZFS recipe sets both to `true`; all other recipes
  use `build/<kernel>/<recipe>/<label>/` and `userland/<recipe>/<label>/` to
  avoid label collisions. Alias resolution for recipes is recipe-aware;
  non-legacy recipes never pick up a colliding legacy path.
- **`guest_dirs`** (list of normalized absolute paths, optional): directories
  created in the guest initramfs root before boot (OpenZFS declares
  `/etc/zfs` and `/var/run/zfs`). Core rootfs code no longer hardcodes them.
- **`requires`** and **`userland.requires`** (optional objects): host `commands`
  (`{"name": "...", "package": "..."}` or a string), `paths`
  (`{"path": "/abs/path", "package": "..."}`) and `libs`
  (`{"name": "libfoo.so", "package": "..."}`). Top-level `requires` is checked
  for `build` and `userland`; `userland.requires` is checked for `userland`.
  Missing entries fail before costly work with:
  `missing host prerequisites for recipe '<name>': <packages> (install manually;
  the harness does not run package managers)`. `package` is an operator hint;
  the harness never installs packages.
- **`build`** (required): `kind` is one of `commands`, `kbuild`, `hook`.
  - `commands`: `steps` is a non-empty list; each step is an argv array or an
    object `{"argv": [...], "stage": "configure"|"make", "env": {...}, "cwd":
    "relative/dir"}` (`stage` defaults to `make`, `cwd` defaults to the exported
    source root and must stay inside it). `env` (build-level) and per-step `env`
    merge over the stage environment. `stage: "configure"` uses the
    configure-stage toolchain environment (no `CC`/`LD`/... overrides for cross
    builds); `stage: "make"` uses the full make-stage environment (`CC`, `LD`,
    `AS`, `AR`, `CROSS_COMPILE`, `ARCH`, host tool variables). This preserves
    the existing configure-vs-make toolchain distinction. `debug_args` is a
    recipe-declared argv list (OpenZFS declares `--enable-debug`); core never
    hardcodes it.
  - `kbuild`: core runs `make -C {linux_obj} M={src}[/src_subdir] [make_args...]
    modules` with the normalized make-stage kbuild environment plus recipe
    `env`; supports `src_subdir`, `make_args` (placeholders allowed) and
    module output globs. `steps` is not allowed. Ideal for out-of-tree drivers.
  - `hook`: exactly one of `script` or `hook` naming an executable path inside
    the recipe directory (validated statically for existence/executable bit;
    never run as root). The hook runs with cwd = exported source root; stdout/
    stderr are logged to `build.log`. Stable hook environment ABI:
    `KERNEL_HARNESS_RECIPE_NAME`, `KERNEL_HARNESS_RECIPE_DIR`,
    `KERNEL_HARNESS_RECIPE_HASH`, `KERNEL_HARNESS_HOOK=build`,
    `KERNEL_HARNESS_BUILD_DIR`, `KERNEL_HARNESS_SRC`,
    `KERNEL_HARNESS_LINUX_SRC`, `KERNEL_HARNESS_LINUX_OBJ`,
    `KERNEL_HARNESS_KERNEL_CC`, `KERNEL_HARNESS_KERNEL_LD`,
    `KERNEL_HARNESS_ARCH`, `KERNEL_HARNESS_KERNEL_RELEASE`,
    `KERNEL_HARNESS_JOBS`, `KERNEL_HARNESS_DEBUG` (`1`/`0`),
    `KERNEL_HARNESS_LOG`, plus the toolchain environment and recipe `env`.
  - Placeholders (validated before use; unknown `{name}` is an error):
    `{linux_src}`, `{linux_obj}`, `{src}` (exported source root), `{build_dir}`
    (label directory), `{jobs}`, `{arch}` (canonical kernel arch), `{cross_compile}`
    (empty or cross prefix), `{kernel_cc}`, `{kernel_ld}`, `{kernel_release}`,
    `{debug_args}`. A standalone `"{debug_args}"` argv element expands to the
    recipe `debug_args` list when debug is enabled and to nothing with
    `--no-debug`; inside environment values it expands space-separated.
- **`modules`** (required, non-empty, ordered): each entry is
  `{"name": "spl", "path": "module/spl.ko", "load": true, "params": [...]}` or
  uses `"paths": ["glob/*.ko", ...]` instead of `path` (exactly one of `path`/
  `paths`). Patterns are relative to the exported source tree first, then the
  build label directory, and may be globs. Names must be unique; fixed output
  basenames must be unique. After the build, core resolves all outputs, errors
  on missing/duplicate outputs, checks ELF architecture against the kernel arch,
  and checks the module's `.modinfo` `vermagic` kernel release against the
  kernel release when it can be derived from the extraction/manifest (clear
  error on mismatch; skipped when a minimal/module fixture carries no vermagic).
  Modules are copied atomically into `modules/` preserving basenames (so
  external payloads keep finding `/test/spl.ko`, `/test/zfs.ko`); a failed
  build preserves the previous `modules/` directory and manifest. The build
  manifest records each module's `name`, `sha256`, `size`, `load` and `params`.
- **`userland`** (optional): `kind` is `commands` or `hook`; `steps` use the
  same argv/object format as `commands` builds (without `stage`); `env`,
  `debug_args`, and hook `script`/`hook` work as above. Userland placeholders:
  `{src}`, `{build_dir}`, `{jobs}`, `{destdir}` (exported root), `{arch}`
  (host arch), `{kernel_cc}` (env `KERNEL_CC` or `gcc`), `{debug_args}`. Hook
  mode sets the same `KERNEL_HARNESS_*` variables plus
  `KERNEL_HARNESS_DESTDIR` and `KERNEL_HARNESS_HOOK=userland`. Required outputs
  are declared by `binaries` (list of names searched recursively for ELF files,
  or relative output globs; duplicate names error) and `libraries` (basename
  globs; every glob must match at least one exported file). Core captures the
  `ldd` closure, bundled loader/libs, `bin/*` wrappers and `env.sh`, and records
  `binaries`, `library_dirs`, `host_libs` and recipe metadata in the manifest.
  `userland` remains **amd64-host-only**; another host fails with an explicit
  deferral error.
- **`test`** (optional): `kind` must be `"payload"`. `modes` maps mode names to
  `{"arg": "isolcpus={isolated}"|null, "isolate": true|false, "config":
  ["CONFIG_*", ...]}`; `default_mode` names one. `cmdline` is a list of strings
  with placeholders `{bind}`, `{expect}`, `{check}`, `{isolated}`, `{mode}`,
  `{cpus}`, `{loglevel}`; `{check}` is derived from `check_by_bind` (bind value
  mapping) falling back to `default_check`. `bind_choices`/`default_bind`
  define accepted `--bind` values. `parse` defines `kernel_prefix`,
  `result_prefix`, `thread_prefix`, `pass_prefix`, `mask_regex` (must contain a
  capturing group for the mask value) and optional `result_missing` text.
  `test` preflights required kernel `config` symbols from the mode, verifies
  the recipe's built modules exist, compiles the external payload, builds an
  initramfs with the payload at `/test/payload` and generic `/test/run.sh`,
  builds the kernel cmdline from the recipe template, runs QEMU, parses the
  serial output with the recipe parse config, prints a human summary
  (`kernel: ...`, `mode: ...`, `threads: ...`, result line, expectation, log)
  and exits 0 only when the expectation matches.
  Recipes without a `test` section fail clearly before QEMU with guidance to
  use `run --cmd` or add a `test` section. A payload test recipe requires an
  external payload configured via `--test-payload`/`KERNEL_HARNESS_TEST_PAYLOAD`/
  `test_payload`; `run`/`shell` compile and include the payload only when one
  is configured (the payload is optional there).

### Validation errors

Static validation (`load_recipe`, `recipe validate`) runs before costly work
and reports combined errors for: missing/invalid JSON; wrong schema; name not
matching the directory; missing/unknown fields; invalid description; unknown
build/userland/test kind; empty/invalid steps; invalid stage; hook missing,
non-executable, both `script`/`hook`, or escaping the recipe directory; unknown
placeholders; unsafe/absolute/`..` paths; invalid globs; duplicate module names
or fixed basenames; invalid `modules`/`params`/`binaries`/`libraries` types;
invalid `guest_dirs`; unsupported test spec, missing mode/config/parse fields,
invalid regex/capturing group, missing default check; invalid `requires` fields;
non-boolean legacy flags. Runtime checks report missing build outputs, ELF arch
mismatches, vermagic release mismatches, duplicate output basenames, missing
userland binaries/libraries, missing host prerequisites, missing built modules
on `test`/`run`/`shell`, and source trees that do not match `required_paths`.

### Recipe hash, cache keys and legacy compatibility

Each recipe has a deterministic manifest hash: SHA-256 over canonical JSON
(sorted keys, compact separators) plus SHA-256 digests of every referenced hook
script (`build.script`/`hook`, `userland.script`/`hook`) keyed by relative path.
The build and userland manifests record:

```json
"recipe": {"name": "openzfs", "hash": "<sha256>", "kind": "commands", "schema": 1}
```

Cache hits require the label directory's manifest and module/export outputs to
be complete and, when recipe metadata is present, the recipe name and hash to
match. Legacy manifests without `recipe` fields remain valid only for
`legacy_build_path`/`legacy_userland_path` recipes (the migrated OpenZFS recipe)
so existing cached labels keep working. `--force` always rebuilds. Build
manifests also record source kind/ref/diff, debug flag, kernel identity/arch,
kernel release, toolchain/compiler/binutils, toolchain/kbuild env,
sanitized config, tool runtime, host tools, BTF/objtool, build inputs, artifact
hashes and timestamps; module entries now carry recipe metadata (`name`, `load`,
`params`, `sha256`, `size`). Existing legacy build labels and
`userland/patched` remain usable through the OpenZFS recipe's legacy flags and
kernel aliases; `clean builds`/`clean userland` understand both legacy and
nested recipe-qualified directories.

### Recipe authoring checklist (acceptance criteria)

1. Add only `recipes/<name>/recipe.json` (+ optional executable hook/local
   source); do not edit `kernel-harness.py`.
2. Declare `schema`, matching `name`, description, source contract (if
   project-specific markers are needed), and `build.kind`.
3. Declare ordered `modules` with output paths/globs, `load` and `params`; keep
   output basenames stable for external payloads/scripts.
4. Declare `debug_args` if the build has a debug switch (`--no-debug` must work
   without core changes).
5. Add optional `userland` (`binaries`, `libraries`, `requires`) only when the
   project needs a host-side userland export.
6. Add optional `test` only for a payload protocol; otherwise users run
   `run --cmd`/shell scripts.
7. Use `guest_dirs` for project-specific guest paths rather than adding paths
   to core rootfs code.
8. Ensure `recipe validate` succeeds, placeholders/paths/hooks are safe, no
   kernel acquisition/QEMU/host module load/root/package install logic is in the
   recipe, and outputs validate by ELF arch/vermagic.
9. Add fixture tests and docs for new behavior; run the full unittest suite.
   The shipped `example-kbuild` recipe is the minimal template.

## CLI

Set `K=~/workspace/vm/kernel-harness/kernel-harness.py` in the examples.

### List and fetch

```sh
# Show available kernels (24h index caches are reused unless --refresh)
$K list --suite trixie --suite trixie-backports --arch amd64
$K list --distro ubuntu --release 24.04 --arch amd64
$K list --distro fedora --release 44 --arch amd64 --grep '7\.3\.11'
$K list --distro almalinux --release 9 --arch amd64
$K list --distro rocky --release 8 --arch arm64
$K list --distro ubuntu --release noble --stream hwe --arch amd64 --refresh

# Fetch the newest kernel for an identity (filters are repeatable; arch default amd64)
$K fetch --distro debian --release trixie --arch amd64
$K fetch --distro ubuntu --release 24.04 --stream ga --arch amd64 --latest
$K fetch --distro ubuntu --release noble --stream hwe --arch amd64
$K fetch --distro fedora --release 44 --arch amd64
$K fetch --distro almalinux --release 9 --arch amd64
$K fetch --distro rocky --release 9 --arch amd64

# Legacy Debian compatibility
$K fetch --suite experimental --latest
$K fetch --suite trixie --arch amd64 --latest

# Pin an exact canonical or legacy ID (offline reuse when already extracted)
$K fetch --id bookworm-6.1.0-50
$K fetch --id debian-trixie-default-amd64-6.12.117+deb13
$K fetch --id ubuntu-24.04-ga-arm64-6.8.0-163-generic

# Re-verify/re-extract atomically; refresh metadata; retain package files
$K fetch --id debian-trixie-default-amd64-6.12.117+deb13 --force
$K fetch --distro fedora --release 44 --arch amd64 --refresh
$K fetch --distro ubuntu --release 24.04 --stream ga --arch amd64 --keep-debs
$K fetch --distro ubuntu --release 24.04 --stream ga --arch amd64 --keep-packages

# Pin on successful fetch/reuse (optional --pin-reason recorded in .pinned)
$K fetch --id debian-trixie-default-amd64-6.12.117+deb13 --pin \
  --pin-reason keep-for-regression
$K pin trixie-6.12.117+deb13 --reason old-version
$K unpin trixie-6.12.117+deb13
```

`list` columns are `ID`, `LEGACY`, `VERSION`, `ARCH`, `DISTRO`, `RELEASE`,
`STREAM`, `IMAGE`, `SIZE`, `PIN`; `PIN` is `yes` when a matching extracted
kernel directory is pinned (canonical, legacy or matching alias) and `-`
otherwise. Debian lists available suffixes (canonical IDs plus legacy
aliases); Ubuntu lists newest per stream; Fedora/RHEL-family indexes retain all
kernel versions so historical versions can be listed and pinned with `--id`
(output can be long for large RPM repositories). Filters: `--distro`,
`--release` (numeric/codename aliases for Ubuntu), `--stream`, `--arch`,
`--suite` (Debian compatibility), `--grep` (regex over ID/fields).

`fetch` resolves the newest published candidate for the selected identity, or
pins an exact `--id`; `--latest` and `--name` remain accepted for
compatibility. `--pin` writes the pin marker whether the extraction was newly
fetched or reused; `--pin-reason TEXT` stores an optional reason. `--keep-debs`
and its documented alias `--keep-packages` retain downloaded package files
(DEBs/RPMs) in `cache/pkgs/<distro>/<release>/<arch>/`; without either flag,
files are removed after successful extraction. Without a resolvable target it
fails with an actionable error. Only kernel image, headers/common
headers/kbuild/devel, and small base/meta packages are downloaded for a fetch
(module packages are metadata-only until boot closure needs them).
Size examples observed: Debian trixie amd64 119 MiB; Ubuntu GA amd64 31 MiB;
Fedora 44 amd64 81 MiB; AlmaLinux 9 amd64 38 MiB; RockyLinux 9 amd64 38 MiB.

### Build recipe modules for a kernel

`build` resolves the selected recipe and executes its declared build kind.
The OpenZFS recipe (`commands`) exports the requested git revision, optionally
applies the tracked working-tree diff, runs `autogen.sh`, `configure
--with-config=kernel --enable-linux-experimental --with-linux=... --with-linux-obj=...
[--enable-debug]`, and `make`, then validates/stages `module/spl.ko` and
`module/zfs.ko` declared by the recipe. The generic `kbuild` example builds
`example_kbuild.ko` directly against the extracted headers; a `hook` build runs
one executable recipe script.

```sh
# Generic out-of-tree kbuild example (recipe-local source, no OpenZFS)
$K build bookworm-6.1.0-50 --recipe example-kbuild --label example
$K run bookworm-6.1.0-50 --recipe example-kbuild --label example \
  --cmd 'cat /tmp/modules.load.log; grep "^example_kbuild " /proc/modules'

# OpenZFS (--recipe openzfs, KERNEL_HARNESS_RECIPE=openzfs, or default_recipe)
$K build bookworm-6.1.0-50 --recipe openzfs --label patched --worktree-diff
```

The examples below omit `--recipe` when the local default is OpenZFS.

```sh
# Patched working tree (tracked changes only)
$K build debian-trixie-default-amd64-6.12.117+deb13 --label patched --worktree-diff

# Baseline at upstream ref
$K build ubuntu-24.04-ga-amd64-6.8.0-163-generic --label base --ref openzfs/master

# Specific branch/ref with faster no-debug build
$K build fedora-44-default-amd64-7.3.11-200.fc44.x86_64 \
  --label phase8 --ref cpu-isolation --no-debug --jobs 6

# Legacy/custom IDs work unchanged
$K build trixie-6.12.117+deb13 --label patched
$K build custom-7.4-rc6-rcu --label patched
```

Build behavior and options:

- Source selection follows the recipe's `source` contract: for `kind: "git"`
  core uses `--src`, else the cwd git tree/cwd, else `source_repo` in
  `harness.local.json` when the candidate satisfies recipe-declared
  `required_paths` (OpenZFS requires `configure.ac`, `module`, `lib`); `--ref`
  selects the commit (default `HEAD`); `--worktree-diff` applies tracked
  `git diff` on top. Recipes with `kind: "local"` copy their recipe-local
  source directory and reject `--src`/`--worktree-diff`.
- Labels are free-form (`base`, `patched`, `rev2`, ...). Builds are cached; a
  matching existing build prints `cached build: .../modules`. Legacy-compatible
  recipes (OpenZFS) use `build/<id>/<label>/`, other recipes use
  `build/<id>/<recipe>/<label>/`; kernel aliases are resolved for both. Cache
  validity checks complete module outputs and recipe name/hash when recorded
  (legacy OpenZFS manifests without recipe fields remain reusable). Use
  `--force` to rebuild after changing source/ref.
- `--no-debug` omits the recipe-declared debug arguments (`debug_args`; OpenZFS
  declares `--enable-debug`); default matches acceptance testing (debug).
  `--jobs N` controls make parallelism (and `{jobs}`). `--keep-build` keeps the
  temporary source tree.
- Build kinds are `commands` (ordered argv steps with placeholders and
  configure/make env stages), `kbuild` (generic external module `make -C
  {linux_obj} M=... modules`), and `hook` (one executable recipe script with
  the documented `KERNEL_HARNESS_*` ABI); see [Recipes](#recipes).
- Builds consume manifest paths (`vmlinuz`, `linux_src`, `linux_obj`, config,
  `Module.symvers`, etc.) rather than Debian-specific layout. It copies or
  decompresses `.config` into `linux_obj/.config` when needed, copies generated
  kbuild files/symvers when needed, decompresses `symvers.xz/.gz/.zst`,
  repairs `build`/`source` module links, and reports missing/incomplete inputs.
- Recipe-declared module outputs (for example `module/spl.ko` and
  `module/zfs.ko`) are resolved (paths/globs relative to source/build),
  checked for missing/duplicate outputs, ELF architecture against the kernel
  arch, and `.modinfo` `vermagic` kernel release when derivable; modules are
  staged and installed atomically so a failed rebuild preserves the previous
  `modules/` and manifest.
- Arm64 builds require the `aarch64-linux-gnu-*` cross toolchain (exact missing
  list and Debian/Ubuntu package names are reported before touching the kernel).
  Cross builds use `ARCH=arm64`, `CROSS_COMPILE=aarch64-linux-gnu-`; target-arch
  prebuilt kbuild tools are never executed and are rebuilt on the host when
  sources exist, otherwise a precise package-gap error is reported (Debian
  arm64 `linux-kbuild-*` ships prebuilt arm64-only tools without kbuild
  sources, so Debian arm64 module cross-build reports this package gap).
- `sanitize_cc_flags()` also clears the dependent
  `CONFIG_CC_HAS_SANE_FUNCTION_ALIGNMENT` when it clears
  `CONFIG_CC_HAS_MIN_FUNCTION_ALIGNMENT` for a non-Clang compiler lacking
  `-fmin-function-alignment`. This keeps `__cold` suppressed so GCC does not
  place cold functions in a 4-byte-aligned `.text.unlikely`; otherwise arm64
  `-fpatchable-function-entry=4,2` ftrace sites become misaligned and newer
  kernels with `CONFIG_DYNAMIC_FTRACE_WITH_CALL_OPS` (for example Fedora 7.3)
  reject module load with an ftrace patching BUG.
- `KERNEL_CC`/`KERNEL_LD` override the native compiler/linker; `KBUILD_BUILD_*`
  defaults are deterministic and can be overridden from the environment.
- `build/.../manifest.json` records `recipe` (name/hash/kind/schema), kernel
  identity/arch, source kind/ref/repo, debug flag, `modules` (name/load/params/
  sha256/size), toolchain/compiler/binutils, `toolchain_env`, `kbuild_env`,
  `sanitized_config`, `tool_runtime`, `host_tools`, `btf`, `objtool`,
  `build_inputs`, artifact hashes and timestamps.

### Pin and unpin

Pin state is a sidecar `kernels/<id>/.pinned` JSON file
(`{"schema":1,"pinned":true,"pinned_at":...,"pinned_at_iso":...,"reason":...}`),
written atomically; legacy/custom `manifest.json` files are never rewritten.
`pin <kernel>` and `unpin <kernel>` accept canonical IDs, legacy Debian aliases
and custom IDs, are idempotent (`already pinned:` / `not pinned:`), and fail
clearly for an unknown kernel. `fetch --pin` (with optional `--pin-reason`)
pins the fetched or reused extraction. `list` shows the `PIN` column.

Pinned extractions are protected by default:

- newer same-identity fetches/replacement keep a pinned previous extraction
  alongside the new one (unpinned superseded extractions are still removed);
- duplicate `prune` skips pinned entries (even when a newer unpinned entry is
  kept);
- `prune --unpublished` and `clean kernels` / `clean all` skip pinned kernels
  unless `--include-pinned` is passed;
- `fetch --force` atomically replacing an already pinned extraction preserves
  its `.pinned` marker; `--force --pin` pins/updates it.

`--keep-debs`/`--keep-packages` and pinning are the explicit old-version
retention mechanisms: `fetch --id <ID>` reuses an existing extraction offline
when present, but the harness keeps no automatic package archive or hidden
version history. If upstream removes a package and neither a pinned extraction
nor retained package copy exists, `fetch --id` reports a clear unavailable
error; it does not invent old packages.

### Prune

```sh
# Report only; filters are repeatable
$K prune --dry-run
$K prune --distro rhel --release 9 --arch amd64 --dry-run
$K prune --stale-age 3600
$K prune --distro debian --stream backports

# Unpublished identities from cached indexes (no network) or live/current
# indexes (TTL refresh); report first
$K prune --unpublished --offline --dry-run
$K prune --unpublished --distro debian --release trixie --arch amd64 --dry-run
$K prune --unpublished --include-pinned
```

`prune` removes:

- stale `cache/tmp` entries and `.part`/atomic temporary files older than
  `--stale-age` seconds (default `21600` = 6 h), skipping entries whose encoded
  PID is still alive;
- expired or corrupt normalized index files, and expired/corrupt raw metadata
  and discovery caches under `cache/index`/`cache/meta`;
- older or duplicate extracted kernels for the same identity (keeping the
  newest by distro version ordering and preferring canonical directories for
  equal versions), skipping pinned extractions unless `--include-pinned` is
  given.

`prune --unpublished` adds identity-based removal: it groups selected extracted
kernels by identity `(distro, release, stream, arch)` filtered by `--distro`,
`--release`, `--stream`, `--arch`, loads the current index for each identity
using the adapters and normal 24 h TTL (or `--refresh` to bypass TTL), computes
the published candidates, and removes unpinned, non-custom extractions whose
identity/canonical ID/suffix/kernel release is no longer published. It reports
every removal and every skipped source/kernel. **Safety:** a source whose index
cannot be loaded (network error, missing/corrupt cache, offline with no cached
index, unavailable release/stream) is reported as
`skipped: source ... unavailable/unverified` and all kernels depending on that
source are preserved; failure is never treated as “unpublished”. A successfully
loaded source with zero published candidates *is* distinguished from an
unverifiable source and removes unpinned extractions. `--offline` uses only
cached indexes/metadata without any network access (missing caches produce
warnings/skips, never removals) and is accepted only with `--unpublished`
(and cannot be combined with `--refresh`). `--include-pinned` permits removing
pinned unpublished extractions; without it pinned kernels are skipped and
reported. This is identity-based cache hygiene, not an old-version archive:
upstream-removed old versions remain unavailable unless pinned or retained via
`--keep-debs`/`--keep-packages`.

`prune` (with or without `--unpublished`) **never** removes custom kernels
(except `clean kernels`/`clean all`, which explicitly target kernel
extractions), pinned kernels unless `--include-pinned`, or `build/`, `logs/`,
`userland/` trees. It reports every removal and skipped source/entry, supports
`--dry-run`, and is idempotent (`prune: nothing to remove`).

### Guest modes: test, run, shell, qga, stop

```sh
# Serial shell attached to the current terminal (default)
$K shell debian-trixie-default-amd64-6.12.117+deb13 --label patched

# Detached guest with SSH key-only root login and auto-selected loopback port
$K shell ubuntu-24.04-ga-amd64-6.8.0-163-generic --label patched --detach --timeout 90
# prints the exact ssh command, serial log, qga socket, and stop command
SSH="ssh -i ~/workspace/vm/kernel-harness/data/cache/ssh/id_ed25519 -p PORT \
  -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null root@127.0.0.1"
$SSH 'uname -r; echo hi > /mnt/host/from-guest'

# Run a command/script in the guest, capture output, propagate rc, poweroff
$K run fedora-44-default-amd64-7.3.11-200.fc44.x86_64 --label phase8 \
  --cmd 'uname -r; echo HB_RUN_OK'
$K run almalinux-9-default-amd64-5.14.0-741.38.1.el9_9.x86_64 --label phase8 \
  --cmd 'uname -r; echo HB_RUN_OK'    # 9p unavailable warning; embedded cmd works

# Drive the guest agent QMP socket of a running detached guest (amd64)
$K qga ubuntu-24.04-ga-amd64-6.8.0-163-generic exec --cmd 'uname -r; id'
$K qga ubuntu-24.04-ga-amd64-6.8.0-163-generic put ./local.txt /tmp/remote.txt
$K qga ubuntu-24.04-ga-amd64-6.8.0-163-generic get /tmp/remote.txt ./fetched.txt

# Quit and clean sockets/state
$K stop ubuntu-24.04-ga-amd64-6.8.0-163-generic
```

Shared `test`/`run`/`shell` options: `--recipe`, `--label`, `--cpus` (default
4), `--memory` (default 1024 MB), `--timeout`, `--guest-module` (repeatable),
`--loglevel` (default 3), `--append` (repeatable), `--numa N`. `test` adds
`--bind VALUE`, `--mode MODE`, `--isolate`, `--expect pass|fail`, where modes,
bind choices, defaults and kernel-config requirements are declared by the
recipe's `test` section (OpenZFS declares `--mode isolcpus|nohz_full|none` and
`--bind 0|1`). `run`/`shell` add `--userland`/`--share`; `run` requires `--cmd`;
`shell` adds `--detach` and `--ssh-port`. Per-arch timeout defaults: amd64
test/run/shell 60/120/60 s; arm64 TCG 300/480/300 s.

`test` requires a recipe with a `test` section (currently `kind: "payload"`). It
builds a gzipped newc initramfs containing the base rootfs, the static
`/test/payload` compiled from the external payload source, generic
`/test/run.sh` (execs `/test/payload`), recipe modules at `/test/<basename>`,
`/test/modules.conf`, recipe `guest_dirs`, and boots the kernel with a cmdline
built from the recipe's `test.cmdline`/mode templates. Serial output is parsed
using the recipe's prefixes/regex; the harness prints the kernel release,
per-mask thread counts, the result line, the expectation and the log path, and
exits 0 only when the expectation matches. For the OpenZFS recipe the external
payload loads `spl.ko` with the `hb_bind`-selected `spl_taskq_thread_bind`
parameter and `zfs.ko`, then checks new `PPid == 2` threads against the expected
mask; this protocol is defined entirely in `recipes/openzfs/recipe.json` and
the external `init.c`. A recipe without a `test` section fails before QEMU with
guidance to use `run --cmd` or add a `test` section. A test run reuses existing
build caches and boot-module caches where applicable.

`--test-payload PATH` selects the external payload source. Without the flag,
`KERNEL_HARNESS_TEST_PAYLOAD` is used, then `test_payload` in
`harness.local.json`. For payload test recipes (`test`) a payload is required
and a missing one fails with instructions; `run`/`shell` compile and include the
payload only when one is configured (the local OpenZFS config still provides
it for convenience). The compiled helper is cached with an `init.stamp` digest
of the payload path and content, so changing the payload recompiles it.

`run` boots in `cmd` mode: it loads guest virtio/9p modules, configures
networking, attempts to mount the 9p share, loads recipe modules from
`/test/modules.conf` via the generic `/test/load-modules.sh` (in recipe order,
honoring `load` flags and `params`), executes the command/script (embedded in
the initramfs, so `run` still works when 9p is missing), prints output,
propagates the guest rc and powers off. `shell` boots in `shell` mode and
provides serial root shell or SSH; recipe modules are loaded before the shell
ready message. Both warn generically when no built modules exist for the
label. `test` does **not** run the generic loader so the external payload can
load modules itself (avoiding double-load). On RHEL-family kernels without 9p
modules, SSH and the guest agent still work while `/mnt/host` is unavailable.

Guest base rootfs (per arch) contains:

- static busybox `init` as PID 1 reading `/etc/inittab` and `/etc/init.d/rcS`,
  with busybox applets, `/etc/passwd`, `group`, `shells`, `profile`, and cpio
  device nodes (`/dev/console`, `/dev/null`, `/dev/ptmx`, plus `/dev/ttyS0` on
  amd64 or `/dev/ttyAMA0` on arm64);
- static dropbear (built from upstream tarball with `--enable-static
  --disable-zlib`; host keys generated per boot with `-R`, key-only root login
  via `/root/.ssh/authorized_keys`). When the compiler cannot link `crypt()`
  (the installed arm64 cross sysroot lacks `libcrypt`), `localoptions.h` sets
  `DROPBEAR_SVR_PASSWORD_AUTH 0`, and arm64 rcS omits the password-only
  `-s -g` dropbear options; amd64 rcS/rootfs behavior is unchanged),
- qemu-guest-agent extracted from Debian `qemu-guest-agent` with its `ldd`
  closure (amd64 only; arm64 QGA is deferred and reported unavailable);
- `/init` -> busybox; `/mnt/host` mountpoint; `/test/run.sh` (executes
`/test/payload`); generic `/test/load-modules.sh`; recipe-specific `guest_dirs`
(OpenZFS declares `/etc/zfs` and `/var/run/zfs`); `/test/payload` and
`/test/<module basename>`/`/test/modules.conf` come from per-boot overlays.

Kernel cmdline `hb_mode=` selects behavior in `/etc/init.d/rcS`: `test` runs
`/test/run.sh` then powers off; `cmd` loads virtio/9p modules, configures
networking, mounts 9p, loads recipe modules from `/test/modules.conf`, runs
`/test/cmd.sh`, then powers off; `shell` does the same plus SSH/guest agent and
respawns `/bin/sh -l` on the arch console (`ttyS0`/`ttyAMA0`).

Guest overlays from the build label copy each recipe module to
`/test/<basename>` (preserving `spl.ko`/`zfs.ko` names) and generate
`/test/modules.conf` with ordered lines `flag|name|file|params` (`load` or
`skip`). `/test/load-modules.sh` runs `insmod /test/<file> <params>` for `load`
lines in order and writes results to `/tmp/modules.load.log`. The external
payload is a generic file at `/test/payload`; its protocol (cmdline tokens and
output parsing) is declared by the recipe's `test` section. For OpenZFS the
external `init.c` snapshots `/proc` before loading `/test/spl.ko` and
`/test/zfs.ko`, loads them, then checks new `PPid == 2` threads (ignoring
`kworker/` noise) against the expected mask passed on the kernel command line:

- `hb_bind=0|1` sets `spl_taskq_thread_bind`
- `hb_expect=0-1` is the housekeeping CPU set
- `hb_check=exact|subset` (`exact` for bind=0, `subset` for bind=1)

QEMU/networking details:

- amd64: `qemu-system-x86_64 -accel kvm -cpu host`, console `ttyS0`.
- arm64: `qemu-system-aarch64 -machine virt -accel tcg` (KVM only on an arm64
  host with `/dev/kvm`) `-cpu max`, console `ttyAMA0`.
- Networking: `-netdev user,id=n0,restrict=on[,hostfwd=tcp:127.0.0.1:PORT-:22]`
  with `virtio-net-pci`; fixed slirp guest IP `10.0.2.15/24`, gateway
  `10.0.2.2`, `net.ifnames=0`; rcS also discovers the first non-loopback
  interface dynamically.
- 9p: `-virtfs local,path=SHARE,mount_tag=host,security_model=none,id=hostshare`
  mounted at `/mnt/host` in `shell`/`cmd` modes. Default share is
  `userland/<label>/root` (legacy recipes) or
  `userland/<recipe>/<label>/root` (other recipes) if present, else
  `<data-dir>/share`; override with `--share DIR` or `--userland LABEL`. When guest modules lack `9p` modules,
  the `-virtfs` device is omitted, a warning explains the limitation, and
  `run`/`test`/SSH `shell` continue to work.
- Guest agent: `virtio-serial-pci` + `virtserialport,name=org.qemu.guest_agent.0`
  backed by a host Unix socket. rcS maps devtmpfs `/dev/vportXpY` to
  `/dev/virtio-ports/org.qemu.guest_agent.0` and starts `qemu-ga`. The Python
  `qga` command speaks QMP `guest-exec`/`guest-exec-status` and
  `guest-file-open/read/write/close` over that socket. Detached state lives in
  `run/<kernel>.json`; `stop` sends QMP `quit`, escalates to SIGTERM/SIGKILL if
  needed, and removes sockets/state. On arm64, `qga` reports an explicit
  unavailable error when state records `qga_available: false`.

### Per-kernel guest modules

`run` and `shell` pack the dependency closure of `virtio_net`, `virtio_pci`,
`9p`, `9pnet`, `9pnet_virtio`, `virtio_console` into
`kernels/<id>/boot-modules/lib/modules/<release>/`; `test` packs modules only
when `--guest-module` is supplied. Additional modules can be requested with
repeatable `--guest-module NAME` (for example `--guest-module loop`); their
dependency closure is resolved and on demand module packages
(`linux-modules-extra`, `kernel-modules-extra`) are downloaded only if an
explicitly requested module remains unresolved.

Closure behavior:

- Old-style Debian images and major-8 RHEL-family packages with a local module
  tree use those local modules.
- Split Debian/Ubuntu DEB and Fedora/Alma/Rocky/RHEL RPM module packages are
  selectively extracted (no full disk image) using archive member paths from
  package metadata; `.ko`, `.ko.xz`, `.ko.gz`, `.ko.zst` are handled.
- `.modinfo depends=` is read via `objcopy` with a pure-Python ELF section
  fallback for cross-arch cases; `modules.builtin`/`modules.builtin.modinfo`
  are parsed; a transitive `modules.dep` is generated for busybox `modprobe`.
- Built-in or absent modules are warned about and skipped; missing requested
  modules and archive path traversal are reported clearly.
- Boot cache manifests record format 3 (arch, kernel, release, sources,
  source packages, requested/requested_missing modules, modules, dependencies,
  builtin/missing modules, `9p_available`/`9p_missing`). Existing Debian format-2
  caches remain reusable for the default module set; cache reuse validates the
  requested set, arch, kernel, and `modules.dep`.
- RHEL-family 8/9/10 packages inspected do not ship `9p`/`9pnet`/`9pnet_virtio`;
  the harness records them missing and warns that `/mnt/host` is unavailable.
  `test` needs no share, `run` embeds the command in the initramfs, and `shell`
  remains usable over SSH/QGA.

### Recipe userland build/export

`userland` is driven by the selected recipe's optional `userland` section; a
recipe without one fails clearly. For the OpenZFS recipe (`commands`), it
exports the repo at `--ref` (plus optional `--worktree-diff`), runs
`autogen.sh`, `configure --with-config=user [--enable-debug]`, `make`, and
`make install DESTDIR=...` into the legacy path `userland/<label>/root/`
(`legacy_userland_path: true`); other recipes use
`userland/<recipe>/<label>/root/` and `kind: "hook"` is also supported. Once
per label: existing legacy manifests without recipe fields are reused for the
legacy-compatible recipe, otherwise recipe name/hash must match; `--force`
rebuilds; `--keep-build` keeps sources.

The recipe declares required outputs under `userland.binaries` (OpenZFS:
`zpool`, `zfs`, `zdb`, `zinject`) and `userland.libraries` (`libzfs.so*`,
`libzpool.so*`, `libnvpair.so*`, `libzfs_core.so*`); missing
required outputs fail clearly. Core captures the `ldd` closure of the declared
binaries into the exported tree, including the host loader at
`lib64/ld-linux-x86-64.so.2` and required host libs (plus `libgcc_s.so.1`)
under `lib/x86_64-linux-gnu/`. Wrapper scripts in `bin/` invoke the bundled
loader with `--library-path`, and `env.sh` adds `$HB_ROOT/bin` to `PATH`.
Recipe-declared `requires` entries (commands, header paths, libraries such as
OpenZFS's `gcc`/`make`/`autoconf`/`automake`/`libtoolize`, `uuid-dev`,
`zlib1g-dev`, `libblkid-dev`, `libudev-dev`, `libssl-dev`, `libtirpc-dev`,
`libaio-dev`, `libelf-dev`) are checked before building with exact missing
package names. `userland` is **amd64-host-only**; on another host arch it fails
with an explicit deferral error. Its manifest records `arch`, `recipe`
(name/hash/kind), declared outputs and host libs.

```sh
$K userland patched --worktree-diff
$K run ubuntu-24.04-ga-amd64-6.8.0-163-generic --label phase8 --userland patched --cmd '
  uname -r
  . /mnt/host/env.sh
  zpool version
  truncate -s 128M /tmp/disk.img
  zpool create -f -m none testpool /tmp/disk.img
  zpool status testpool
  zdb -l /tmp/disk.img | head
  zpool destroy testpool
  echo ZPOOL_CHECK_OK
'
```

No per-kernel duplication is needed: host glibc/libs run on guest kernels 5.10+
on amd64. `zpool`/`zdb` use the loaded `/dev/zfs`; `/etc/zfs` and `/var/run/zfs`
are created in the guest initramfs from the OpenZFS recipe's `guest_dirs` (an
absent `/etc/zfs/zpool.cache` only produces a harmless warning for some `zdb`
invocations). The OpenZFS `run` example above relies on the generic recipe
module loader (`/test/load-modules.sh` reading `/test/modules.conf`), which
loads `spl.ko` and then `zfs.ko` in recipe order with the declared parameters
before the command runs; no manual `insmod` is needed (repeating it would report
`File exists`). Sharing
an amd64 export with an arm64 guest is rejected with a clear diagnostic (arm64
userland export is deferred); an explicit `--share <dir>` can still be passed.

## Cache, refresh, replacement, prune and locking semantics

- **TTL:** normalized indexes and metadata/discovery caches have a 24-hour TTL.
  Fresh caches avoid network access for `list`/`fetch`; expired caches refetch.
  Existing legacy Debian `cache/index/<suite>.json` is read for fresh amd64
  compatibility and rewritten on legacy refresh; arm64 and other distros use
  `cache/index/<distro>/<release>/<arch>/<stream>.json`. Corrupt normalized
  indexes are ignored with a warning and rebuilt.
- **`--refresh`:** bypasses TTL and forces metadata/index fetch for all sources;
  per-invocation refresh memoization prevents duplicate fetches within one CLI
  command. Independent of `--force` and composable.
- **Reuse:** if the newest candidate matches an extracted kernel for the same
  identity on kernel release/version, selected package versions and
  SHA256/SHA512 checksums, required artifacts and module metadata, fetch prints
  `already fetched: <dir>` and performs no download, extraction or inode change.
  Explicit `--id` reuse works offline; legacy Debian physical directories and
  custom kernels participate. Same version with changed package checksums is
  not falsely reused and triggers replacement.
- **Atomic replacement:** newer version downloads/verifies packages into temp
  staging, extracts into a temporary tree on the same filesystem, normalizes and
  validates all artifacts, writes the manifest, and installs atomically under
  the per-identity lock. Old same-identity extractions (including legacy Debian
  IDs and duplicate physical aliases) are moved aside and removed only after
  successful install; a failed install restores the previous extraction.
  Pinned previous extractions are skipped by cleanup and coexist with the new
  extraction; a `.pinned` marker on an atomically replaced target is preserved.
  `build/`, `logs/`, `userland/` and custom kernels are never removed by
  replacement.
- **Failure safety:** network errors, HTTP 404/5xx, timeouts, checksum
  mismatches, missing packages, invalid archives/extraction failures, artifact
  validation failures, manifest write failures and lock timeouts leave the
  prior extraction/manifest intact, print a `note: previous extraction ... preserved`
  when applicable, clean staging/`.part` temporary files, and exit nonzero with
  URL/package/identity context. A checksum-verified package file may remain in
  `cache/pkgs` after a later extraction failure (not a temp file).
- **`--force`:** bypasses reuse and re-runs download verification and extraction;
  cached package bytes are reused only when their checksums still match. Useful
  for re-extracting after local cache/manual changes. Replaces atomically.
- **`--keep-debs` / `--keep-packages`:** retain downloaded package files
  (DEBs/RPMs) in `cache/pkgs/<distro>/<release>/<arch>/`; without either flag,
  files are removed after successful extraction. `--keep-packages` is an alias
  with identical semantics.
- **Pinning:** `kernels/<id>/.pinned` protects an extraction from replacement
  cleanup, duplicate/unpublished `prune`, `clean kernels` and `clean all`
  unless `--include-pinned` is explicitly passed; `clean all` also preserves
  `cache/ssh` unless `--include-ssh-keys` is passed. See [Pin and
  unpin](#pin-and-unpin) and [Clean](#clean).
- **Legacy alias replacement:** when a newer fetch targets an identity whose
  existing extraction is a legacy Debian directory, the new canonical directory
  is installed and the old legacy extraction is deleted after success; existing
  `build/<legacy-id>/<label>/` and logs/userland remain usable.
- **`prune`:** see [Prune](#prune); never removes sole current/custom/build/
  log/userland data or pinned kernels unless `--include-pinned`; supports
  filters, `--dry-run`, duplicate extraction pruning and optional
  `--unpublished` (online/`--offline`).
- **`clean`:** see [Clean](#clean); deliberate category deletion with
  confirmation, `--dry-run`, filters, path-safety and active-operation guards.
- **Locking/concurrency:** `fcntl.flock` exclusive locks under `cache/locks/`
  protect per-source metadata/index refresh, per-identity fetch/install/prune and
  per-package cache writes. Wait messages are printed; timeout is configurable
  via `KERNEL_HARNESS_LOCK_TIMEOUT` (default 600 s) with lock path and duration in
  errors. Concurrent same-identity fetches serialize (one downloads/extracts,
  the other reuses); different identities/sources proceed concurrently; readers
  see either old or new complete kernel directories.

## Manifest schema 2 and artifact layout

New fetched kernels write `kernels/<id>/manifest.json` with `schema: 2` while
preserving legacy keys (`id`, `suite`, `suffix`, `version`, `vmlinuz`, `root`,
`linux_src`, `linux_obj`, `packages`, `fixed_files`, `fetched`). New fields
include:

- **Identity:** `schema`, `id`, `distro`, `release`, `stream`, `arch`,
  `distro_arch`, `identity`, `canonical_id`, `legacy_ids`.
- **Kernel:** `version` (package version/EVR), `kernel_release`, `flavor`,
  `suffix`, `suite` (Debian compatibility), plus distro-specific variants such
  as Ubuntu signing/series or RHEL-family `package_variant`, `modules_in_core`,
  `module_compression`, `module_package_roles`.
- **Source:** repository type/URLs, release/stream, Debian suites or Ubuntu
  pockets, BaseOS/AppStream/GA+updates names, index/repomd/primary URLs,
  checksums/open-checksums/sizes/formats/revisions, signature verification
  status and key metadata, fetch timestamps. Credentials never appear.
- **Packages:** `name`, `version`/EVR, architecture, `role` (`image`,
  `headers_common`, `headers_arch`, `kbuild`, `binary`, `base`, `devel`,
  `devel_matched`, `headers`, `modules*`, etc.), `filename`, `url`,
  `checksum_type`/`checksum` and/or `sha256`, `size`, `downloaded`, optional RPM
  signature status. Module packages may be metadata-only with `on_demand`.
- **Artifacts:** relative paths under `artifacts` (resolved against the manifest
  directory) for `vmlinuz`, `root`, `linux_src`, `linux_obj`, config,
  `Module.symvers`, `System.map`, module tree, headers/userspace trees, kbuild
  scripts, `vmlinux`/BTF when present, plus absolute compatibility fields
  `vmlinuz`/`root`/`linux_src`/`linux_obj`. `manifest_path()` resolves relative
  `artifacts` entries first, then legacy absolute keys. Legacy manifests keep
  working.
- **Hashes/normalization/timestamps:** artifact SHA256/tree digests (vmlinuz,
  config, `Module.symvers`, `System.map`, headers/userspace trees), rewritten
  absolute paths, normalized/created symlinks, fixed file count, notes on
  missing optional artifacts (for example Debian placeholder `System.map` or
  Ubuntu `System.map` metadata-only), `fetched_at`/`extracted_at`.
- **Boot modules:** separate `kernels/<id>/boot-modules/manifest.json` with
  format 2 (legacy Debian) or format 3 (current: arch, kernel, release, source
  packages, requested/requested_missing modules, modules, dependencies,
  builtin/missing modules, `9p_available`/`9p_missing`), alongside
  `lib/modules/<release>/` and generated `modules.dep`.

## Build and runtime adaptation

### Build inputs and toolchain normalization

- `resolve_build_inputs()` resolves `linux_src`/`linux_obj` from the manifest,
  requires both trees and Makefiles, a `scripts` kbuild tree with kbuild
  makefiles, generated `include/config/auto.conf` and
  `include/generated/autoconf.h`, and a non-empty `Module.symvers`. It copies or
  decompresses `.config` into `linux_obj/.config` when shipped elsewhere
  (including `.gz`), copies generated kbuild files/symvers from the source or
  module tree, decompresses Fedora/RHEL `symvers.xz`/`symvers.gz`/`symvers.zst`
  fallbacks, and repairs module `build`/`source` links. Debian placeholder
  `System.map` is accepted and recorded without requiring symbols.
- `sanitize_cc_flags()` probes and clears compiler features unsupported by the
  selected compiler: `CONFIG_CC_OPT_*`, function alignment/minimum-alignment
  configs, asm-goto assume, `COUNTED_BY`/`COUNTED_BY_PTR`,
  `MULTIDIMENSIONAL_NONSTRING`, `ASM_INLINE`, `NO_PROFILE_FN_ATTR`,
  `ASM_GOTO_OUTPUT`, auto-var-init and zero-call-used-regs flags, then updates
  `CONFIG_CC_VERSION_TEXT`, `CONFIG_GCC_VERSION`, `CONFIG_AS_VERSION` and
  `CONFIG_LD_VERSION` to the actual host toolchain in `.config`,
  `include/config/auto.conf` and `include/generated/autoconf.h` when present.
  All changes are recorded in the build manifest.
- Packaged host build tools needing newer glibc are wrapped with the distro's
  libc package: Debian/Ubuntu `libc6` DEB, Fedora `glibc` RPM from GA+updates,
  RHEL-family `glibc` RPM from configured/BaseOS+AppStream repos; cached under
  `cache/tool-libs/<distro>-<arch>-<libc-name>-<version>` and invoked through
  the arch loader/library path. Only host-arch tools needing a newer libc are
  wrapped; wrong-arch tools are not executed.
- `objtool` handling is arch-aware (`SRCARCH` x86/arm64); wrong-arch ELF or
  glibc/execution failures disable `CONFIG_OBJTOOL` and
  `CONFIG_STACK_VALIDATION` without executing the tool, and results are recorded.
  BTF handling respects `CONFIG_DEBUG_INFO_BTF_MODULES=y`; when host `pahole` is
  older, only the exact packaged `vmlinux` is hidden as `vmlinux.no-btf`
  (never `vmlinux.h`), and notes record the reason.
- Cross-arm64 toolchain selection/preflight uses
  `aarch64-linux-gnu-{gcc,as,ld,ar,objcopy,objdump,nm,strip,readelf}` and fails
  with exact missing names and Debian/Ubuntu packages before touching the
  kernel. `prepare_host_tools()` rebuilds required kbuild host tools from
  available sources with host gcc (`fixdep`, `bin2c`, `conf`, `modpost`,
  `mk_elfconfig`, `genksyms`, `kallsyms`, `unifdef`), records ignored
  non-required target tools, and fails with tool/path/package-gap detail when
  sources are unavailable (for example Debian arm64 prebuilt-only kbuild
  packages).
- The build manifest records normalized inputs, toolchain/toolchain env, kbuild
  env/defaults, cleared/updated config symbols, tool runtime/wrappers, host-tool
  rebuilds, BTF/objtool records, artifact hashes and timestamps.

### Arm64 image normalization and QEMU profiles

Arm64 kernels are normalized without modifying the manifest `vmlinuz` or the
original file. `normalize_arm64_kernel_image_bytes()` detects and handles raw
ARM64/EFI PE images (ARM64 magic at 0x38), outer gzip/xz/zstd/bzip2
compression, and EFI `zimg` zboot wrappers (validating offset/size fields and
reading the compression tag across the header; supports `gzip`, `zstd`,
`zstd22`, `xzkern`, `lzma`, `bzip2`, raw/none; `lz4`/`lzo` fail clearly).
`kernel_boot_image()` returns the original vmlinuz for amd64 and raw arm64
images, or writes a derived `cache/boot-images/<safe>.img` for compressed/zboot
images, always recording JSON metadata (source/output hashes/sizes, detected
format, normalization steps, normalized flag). Run/shell state records the boot
image path/format/metadata path.

QEMU profiles: amd64 uses `qemu-system-x86_64 -accel kvm -cpu host` with
`ttyS0`; arm64 uses `qemu-system-aarch64 -machine virt -accel tcg` (KVM on an
arm64 host with `/dev/kvm`) `-cpu max` with `ttyAMA0`. Missing
`qemu-system-aarch64` fails preflight with package `qemu-system-arm` hint.
Per-arch default timeouts are 60/120/60 s (amd64 test/run/shell) and 300/480/300 s
(arm64 TCG). Rootfs/rcS library paths, device nodes and console selection are
arch-aware (`x86_64-linux-gnu`/`lib64/ld-linux-x86-64.so.2`/`ttyS0` vs
`aarch64-linux-gnu`/`lib/ld-linux-aarch64.so.1`/`ttyAMA0`); arm64 rootfs
helpers live under `cache/arm64/` and omit QGA.

## Validation summary and limitations

Validated live on this host (2026-12-25, temp data dirs; real cache snapshot
unchanged):

- **List/filter/errors:** Debian (offline legacy cache + live), Ubuntu amd64/
  arm64 GA/HWE, Fedora 44/45 amd64/arm64, AlmaLinux 9/10 amd64/arm64,
  RockyLinux 8/9/10 amd64/arm64; `--distro`, `--release`, `--stream`, `--arch`,
  `--suite`, `--grep`, `--refresh`; unknown distro/release, EOL release, absent
  stream, empty Ubuntu backports, unsupported arch, unsupported Alma major, and
  unconfigured RHEL subscription-gated errors.
- **Fetch/reuse/extraction:** Debian trixie amd64/arm64, Ubuntu 24.04 GA
  amd64/arm64, Fedora 44 amd64/45 arm64, AlmaLinux 9 amd64/10 arm64, RockyLinux
  9 amd64/8 arm64, and RHEL 9 amd64 via local `file://` fixture; repeated
  fetches reuse with `already fetched:`; manifests/artifacts/normalized symlinks
  checked; arm64 boot-module closures and image normalization verified for all
  five distros.
- **Builds/boots (amd64):** Debian trixie, Ubuntu 24.04 GA, Fedora 44,
  AlmaLinux 9, RockyLinux 9 and configured RHEL 9 built `spl.ko`/`zfs.ko`;
  `test --mode isolcpus --bind 0` PASS for all; minimal `run` checks `rc=0`;
  Ubuntu userland `zpool create`/`status`/`zdb -l`/`destroy` passed; legacy
  Debian canonical/legacy alias boot and format-2 boot-module reuse passed;
  `custom-7.4-rc6-rcu` cached build/test/run passed.
- **Cache/failure/locking/prune (fixture/temp):** newer-version replacement
  (RHEL v1->v2) deleted the old extraction and preserved build/log/userland/
  custom markers; legacy trixie-backports 7.3.4 copy was replaced by 7.3.8 with
  markers preserved; bad checksum, missing package and invalid RPM extraction
  failures preserved the old extraction with no `.part`/staging leftovers;
  `--force` reused checksum-verified package cache; `--refresh` TTL bypass;
  `--keep-debs` retained packages; `prune` dry-run/filter/duplicate/stale temp/
  expired index/non-removal/idempotence; lock timeout error and concurrent
  same-identity fetch serialization.
- **Clean/pin/unpublished prune (Phase B fixture/temp tests):** 23 stdlib tests
  (part of the current 37-test suite) run with
  `python3 -B -m unittest discover -s tests -v` in temp data dirs:
  every `clean` scope dry-run/prompt/actual, filters/`--older-than`, custom and
  pinned behavior, `clean all` SSH-key/pin flag combinations, escaping-symlink
  and dangerous-root safety, active-guest/held-lock refusal, PID/lock-safe
  `clean temp`, `pin`/`unpin`/`fetch --pin`/`--keep-packages` alias and atomic
  marker preservation, pinned replacement/duplicate coexistence, and
  `prune --unpublished` online-cache/offline/stale-cache/missing/corrupt/
  unavailable/zero-candidate behavior. Real data inventory hash was unchanged
  by read-only fetch-reuse and manifest-path checks.
- **Recipes (Phase C fixture/temp tests):** 14 standard-library tests in
  `tests/test_recipes.py` run in temp data dirs (no network, no real-data
  mutation) and cover recipe loading/hash/selection (flag/env/local config,
  clear no-recipe error), static validation errors (JSON/schema/name, unknown
  kind/fields, placeholders, unsafe paths, hooks, modules, userland, test
  spec, requires, guest dirs), commands placeholders/env/debug args/stage and
  cwd confinement, kbuild argv/env generation, hook env ABI and execution,
  module output resolution/glob/ELF arch/vermagic/staging, build cache/recipe
  hash/legacy manifest compatibility and recipe-qualified paths, userland
  output discovery/wrappers/requires/cache/legacy path, test spec cmdline/
  parse/mode config/payload-required semantics, guest overlays/modules.conf/
  guest dirs/module ordering, source contract validation, nested clean
  builds/userland paths, and a core scan ensuring no OpenZFS-specific
  identifiers remain in `kernel-harness.py`. Live validation:
  `build bookworm-6.1.0-50 --label patched` printed `cached build` via the
  OpenZFS recipe; `userland patched` printed `cached userland`; `test
  bookworm-6.1.0-50 --label patched --mode isolcpus --bind 0` passed through
  the external payload (`HB_RESULT PASS threads=12 bind=0 expect=0-1
  check=exact`); a full OpenZFS recipe `commands` build (`--recipe openzfs
  --label phasec-openzfs --jobs 8`) built valid `spl.ko`/`zfs.ko` (then removed);
  a generic `example-kbuild` module built against bookworm, loaded in QEMU via
  `/test/modules.conf` (`loaded example_kbuild (example_kbuild.ko)`) and
  appeared in `/proc/modules`; all temp build/log outputs were removed.
- **Arm64 live builds/boots (follow-up after installing arm64 prerequisites):**
  using temp data dir `/tmp/kernel-harness-arm64-live/data` and
  `--ref cpu-isolation --no-debug --jobs 4`:
  - **Ubuntu 24.04 GA arm64** (`6.8.0-163-generic`): cross-built `spl.ko`/
    `zfs.ko`; `test --mode isolcpus --bind 0 --timeout 420` ->
    `HB_KERNEL 6.8.0-163-generic`, `HB_RESULT PASS threads=12 bind=0
    expect=0-1 check=exact`; `run` -> `aarch64`/`6.8.0-163-generic`/
    `SPL_PRESENT`/`UBUNTU_ARM64_RUN_OK` rc=0; detached `shell` SSH returned
    `aarch64`/`6.8.0-163-generic`/`id -u 0`/`ARM64_9P_OK`/`ARM64_SSH_OK`,
    `qga exec` reported the documented arm64-unavailable error (rc=1), and
    `stop` cleaned state/sockets.
  - **Fedora 44 arm64** (`7.3.11-200.fc44.aarch64`): initial test booted but
    module load hit an arm64 ftrace patching BUG; after the function-alignment
    sanitizer fix rebuilt modules with 0 misaligned `__patchable_function_entries`
    and `test --mode isolcpus --bind 0 --timeout 420` -> `HB_KERNEL
    7.3.11-200.fc44.aarch64`, `HB_RESULT PASS threads=12 bind=0 expect=0-1
    check=exact`; `run` -> `aarch64`/`7.3.11-200.fc44.aarch64`/
    `SPL_PRESENT`/`FEDORA_ARM64_RUN_OK` rc=0.
  - **AlmaLinux 9 arm64** (`5.14.0-741.38.1.el9_9.aarch64`): cross-built
    `spl.ko`/`zfs.ko`; `test` PASS (`HB_RESULT PASS threads=12 bind=0
    expect=0-1 check=exact`); `run` -> `aarch64`/`5.14.0-741.38.1.el9_9.aarch64`/
    `SPL_PRESENT`/`ALMA_ARM64_RUN_OK` rc=0 with the expected missing-9p
    warning (embedded command works; `/mnt/host` unavailable).
  - **RockyLinux 9 arm64** (`5.14.0-741.38.1.el9_9.aarch64`): cross-built
    `spl.ko`/`zfs.ko`; `test` PASS (`HB_RESULT PASS threads=12 bind=0
    expect=0-1 check=exact`); `run` -> `aarch64`/`5.14.0-741.38.1.el9_9.aarch64`/
    `SPL_PRESENT`/`ROCKY_ARM64_RUN_OK` rc=0 with the expected missing-9p
    warning.
  - **Debian trixie arm64** (`6.12.117+deb13`): fetch/manifest/normalization/
    boot-module closure succeeded, but cross-build is blocked by Debian's
    arm64 `linux-kbuild-6.12.117+deb13` package shipping only prebuilt arm64
    host tools and no kbuild tool sources (`scripts/basic/fixdep`, `kallsyms`,
    `unifdef`, `genksyms`, `conf`, `modpost` missing sources). Exact
    package-gap error reported; no modules built. The kernel still booted in
    QEMU without OpenZFS modules via `run` -> `aarch64`/`6.12.117+deb13-arm64`/
    `DEBIAN_ARM64_BOOT_OK` rc=0.
  - **Rootfs/QEMU fixes found live:** cross static dropbear initially failed
    because the arm64 sysroot lacks `crypt()`; the harness now probes `crypt()`
    and builds key-only dropbear (`localoptions.h`) when unavailable, and arm64
    `rcS` omits dropbear's password-only `-s -g` options. arm64 cpio/device/
    console (`ttyAMA0`), gzip/zboot normalization, module closure, and
    `trixie`/`ubuntu`/`fedora`/`alma`/`rocky` amd64 list/fetch plus Debian and
    Fedora amd64 build/test regressions all passed in the same temp data dir.

Blocked/skipped and explicit limitations:

- **Debian arm64 module cross-build** is blocked by Debian's prebuilt-only
  `linux-kbuild-*` arm64 package (no kbuild tool sources to rebuild host tools
  on amd64; exact package-gap error). Debian arm64 acquisition, normalization,
  boot-module closure and moduleless QEMU boot were validated; use full kernel
  source, matching host-arch kbuild tools, or an arm64 host to build modules.
- **RHEL live access is unverified**; no credentials/subscription were used.
  Only the subscription-gated error path and a local `file://` repository
  fixture were validated.
- **Arm64 userland export is deferred** (`userland` is amd64-host-only);
  amd64 userland export shared with an arm64 guest is rejected clearly. Arm64
  QGA runtime is deferred; `qga` reports an explicit unavailable error when
  state records `qga_available: false`.
- **GPG verification is best-effort:** package/metadata checksums are mandatory
  (SHA256, or SHA512 when that is the only published hash, with computed SHA256
  always stored), while GPG status is recorded truthfully. Ubuntu archive and
  Fedora keyrings are absent on this host, so those signatures are recorded
  `unverified`; AlmaLinux/RockyLinux repomd signatures verified live with
  downloaded repo keys. RPM package signature verification remains
  `NOKEY`/`unverified` without system key import.
- **Ubuntu backports** currently publish no kernel packages; the stream is
  reported unpublished rather than falling back to another pocket.
- **Debian `System.map`** is often a deliberate placeholder (symbols live in
  dbg packages); builds do not require symbols, and placeholder files are
  recorded. Ubuntu `System.map` is shipped by the modules package and not
  extracted during normal fetch (metadata recorded; not required for build).
- **Prune --unpublished is identity-based, not an archive:** an old version
  removed upstream is only reproducible if it is pinned or its package files
  are retained (`--keep-debs`/`--keep-packages`), or still present as an
  existing extraction when fetched offline by `--id`. Unverifiable/offline
  sources are skipped, never assumed unpublished.
- **Clean filters/archives:** `clean` removes selected runtime data categories
  only (never repo source, tests, recipes, `.git`, `harness.local.json` or
  unknown files under `data/`; nested recipe build/userland paths are handled); `clean kernels`/`clean all` remove custom
  extractions as explicitly requested kernel data, while pinned kernels and
  SSH keys are preserved by default (`--include-pinned`/`--include-ssh-keys`
  explicitly override). See [Clean](#clean).
- **Historical RPM lists:** Fedora/AlmaLinux/RockyLinux indexes retain all kernel
  versions for `--id` pinning, so `list` output can be long; target `--release`,
  `--arch` and `--grep` to narrow it.
- **Existing custom kernels** lack distro metadata; they are exempt from
  adapter list/refresh/prune and remain buildable/testable through their IDs.
- **No host kernel module load, host pool, sudo, package install or git commit**
  is performed by the harness or validation.

## Example matrix loop

```sh
K=~/workspace/vm/kernel-harness/kernel-harness.py
for id in \
    debian-trixie-default-amd64-6.12.117+deb13 \
    ubuntu-24.04-ga-amd64-6.8.0-163-generic \
    fedora-44-default-amd64-7.3.11-200.fc44.x86_64 \
    almalinux-9-default-amd64-5.14.0-741.38.1.el9_9.x86_64 \
    rocky-9-default-amd64-5.14.0-741.38.1.el9_9.x86_64; do
    $K fetch --id "$id"
    $K build "$id" --label patched --worktree-diff
    $K build "$id" --label base --ref openzfs/master
    for mode in isolcpus nohz_full; do
        $K test "$id" --label patched --mode "$mode" --bind 0
        $K test "$id" --label patched --mode "$mode" --bind 1
        $K test "$id" --label base --mode "$mode" --bind 1 --expect fail
    done
done
```

## Clean

Use `clean` instead of `rm -rf` of data directories. All scopes accept
`--dry-run` (report planned removals/skips without deleting and no
confirmation), `--yes` (skip confirmation), `--distro`, `--release`,
`--stream`, `--flavor`, `--arch`, `--kernel`, `--label` and `--older-than`
(where relevant; see below). Without `--yes`, a non-dry-run scope prints the
plan and prompts `Proceed? [y/N]`; an answer other than `y`/`yes`, EOF or a
non-interactive abort leaves everything untouched and exits nonzero. `clean
all` requires explicit `--yes` (or `--dry-run`); it never prompts and fails
safely without `--yes`.

```sh
K=~/workspace/vm/kernel-harness/kernel-harness.py
$K clean logs --dry-run
$K clean logs --yes --older-than 7d
$K clean builds --yes --kernel trixie-6.12.117+deb13 --label patched
$K clean kernels --yes --distro debian --arch arm64
$K clean kernels --yes --include-pinned
$K clean packages --yes
$K clean images --yes --arch arm64
$K clean indexes --yes --distro debian --release bookworm
$K clean temp --yes
$K clean userland --yes --label patched
$K clean run --yes
$K clean share --yes
$K clean ssh --yes
$K clean all --dry-run
$K clean all --yes
$K clean all --yes --include-pinned --include-ssh-keys
```

| Scope | Removes (known paths only) | Notes |
|---|---|---|
| `logs` | `logs/` contents and directory | Serial/QEMU logs; filters kernel/label/identity/flavor/older-than. |
| `builds` | `build/` label directories/contents (legacy `<id>/<label>` and recipe-qualified `<id>/<recipe>/<label>`) and empty build dirs | Never deletes kernels; filters kernel/label/identity/flavor/older-than (`--label` matches the final label component in nested recipe paths). |
| `kernels` | `kernels/<id>` extraction dirs (root, vmlinuz, manifest, boot-modules) | Pinned kernels skipped unless `--include-pinned`; custom extractions are kernels and are removed when selected; builds/logs/userland preserved. |
| `packages` | `cache/pkgs/`, legacy `cache/debs/`, `.part` package partials | Downloaded packages only; filters distro/release/arch/older-than. |
| `images` | Derived/cache images: `cache/{init,init.stamp,busybox,dropbear,qga,rootfs,rootfs.stamp}`, `cache/arm64/...` equivalents, `cache/boot-images/`, `cache/tool-libs/` | Never kernels/builds/indexes/meta/packages/SSH/locks; `--arch` selects arch-specific cache entries (`boot-images` is arm64-derived; shared `tool-libs` is removed only when no `--arch` filter is given); older-than uses each known path’s own mtime. |
| `indexes` | `cache/index/`, `cache/meta/` | Forces metadata refresh next time; filters distro/release/stream/arch/older-than. |
| `temp` | `cache/tmp/` entries, `.part`/temporary files, unlocked stale lock files in `cache/locks/` | PID/lock safe: entries encoding a live PID or held by an active `fcntl.flock` lock are skipped and reported; active temp/locks are never removed. |
| `userland` | `userland/` export labels/dir (legacy `<label>` and nested `<recipe>/<label>`) | Filters label/older-than; empty recipe containers are pruned. |
| `run` | `run/` state JSON and QGA/QMP sockets | Refuses if any detached guest state has a live PID (`stop` first). |
| `share` | `share/` fallback 9p directory | Explicit scope; prints a warning that non-harness files may exist. |
| `ssh` | `cache/ssh/` harness SSH keys | Explicit opt-in; also removable via `clean all --include-ssh-keys`. |
| `all` | All runtime categories below `data/` (`logs`, `build`, `kernels`, `cache/pkgs`, `cache/debs`, `cache/index`, `cache/meta`, derived images, `cache/tmp`, unlocked locks, `userland`, `run`, `share`, selected `ssh`) | Preserves pinned kernels and `cache/ssh` by default; `--include-pinned` removes pinned kernels, `--include-ssh-keys` removes SSH keys (either or both may be passed); refuses active guests/locks; requires `--yes`; known-path deletion only (unknown files under `data/` are left). |

### `clean` filter and safety semantics

- **`--distro`, `--release`, `--stream`, `--arch`:** repeatable exact matches
  (case-insensitive) against manifest identity for `kernels`/`logs`/`builds`,
  against path identities for `packages`/`indexes`, and `--arch` for `images`.
  `--arch` accepts canonical amd64/arm64 aliases and invalid values fail
  clearly. Unsupported filter/scope combinations fail rather than silently
  ignoring the filter (for `clean all`, unsupported combinations skip that
  scope with a reported note).
- **`--flavor` (kernels/logs/builds):** matches manifest `flavor` metadata
  case-insensitively; a missing/empty flavor is treated as `generic` and does
  not fail (future flavors are accepted as opaque names).
- **`--kernel ID` (logs/builds/kernels/run):** repeatable canonical, legacy or
  custom ID/alias; resolved through extracted manifests/aliases, and logs/build
  directory names match directly as a kernel-prefix fallback when the kernel
  directory is gone.
- **`--label LABEL` (logs/builds/userland):** repeatable exact build/export
  label match; for builds/userland it matches the final label directory in both
  legacy and recipe-qualified nested paths; for logs the label portion after
  the kernel prefix is matched (`<label>.log` or `<label>-...`).
- **`--older-than DURATION`:** selects only entries whose own `lstat` mtime is
  older than the duration; accepts seconds or `s`/`m`/`h`/`d`/`w` suffixes
  (for example `3600`, `24h`, `7d`). Applies to individual log files, build
  label dirs, kernel extraction dirs, package files, known image paths, index/
  meta entries, temp/partial/lock entries, userland labels, run files and
  share/ssh entries as applicable; directories are not scanned recursively for
  a newer/older file decision.
- **Safety:** every target is verified to be inside the configured data dir.
  Dangerous data roots (`/`, `/home`, home directories, repo/source roots,
  ancestors of the repo, repo source paths, `.git`/`harness.py`/recipe-like
  roots) are refused. Symlinks are never followed out of the data dir:
  escaping symlinks/targets are skipped and reported, and internal symlinks are
  unlinked without following. `clean` refuses when a detached guest is alive
  (`run`/`all`) or when active harness lock files are held (all scopes except
  `temp`, which skips active locks/temp and reports them). It reports every
  removed path, planned path (dry-run), and skipped path/reason, handles missing
  categories gracefully, and never touches repo source/docs/README/LICENSE/tests/
  recipes/`.git`/`harness.local.json` or unknown runtime files.
