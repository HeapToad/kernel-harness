# Direct-kernel QEMU test harness

Reusable, low-cost way to test kernel-module changes across many kernels and
distributions without downloading or installing full cloud images / VMs.

The harness fetches individual kernel/header packages from supported upstream
repositories (not full images), builds recipe-declared kernel modules against
those headers on the host, and boots the kernel with a tiny generated initramfs
in QEMU. Recipes are drop-in JSON manifests under `recipes/<name>/`; this
repository ships an OpenZFS recipe (`recipes/openzfs/recipe.json`) and a
minimal generic `kbuild` example (`recipes/example-kbuild/`). It supports
**amd64**, **arm64**, **riscv64**, **ppc64le**, **s390x**, **armhf** and
**i386** as canonical architectures (accepted aliases include `x86_64`,
`aarch64`, `riscv`/`rv64`, `ppc64el`/`powerpc64le`, `arm32`/`armv7l` and
`x86`/`i686`; each distro accepts only architectures it publishes) and
first-class per-distro kernel **flavors** (`generic` default, plus RT/realtime,
cloud, lowlatency, debug, unsigned, vendor, edge, page-size and 32-bit PAE/LPAE
flavors where published) for kernel acquisition, module builds and guest boot
tests. Debian behavior, cached kernels, build labels and custom kernels from
earlier versions remain usable through legacy aliases.

Supported sources: Debian, Ubuntu, Fedora, AlmaLinux, RockyLinux, and optional
RHEL proper through an explicitly configured repository. See
[Supported sources](#supported-sources) and
[Known limitations and deferred work](#known-limitations-and-deferred-work).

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

[HeapToad/kernel-harness](https://github.com/HeapToad/kernel-harness) is the
standalone public git repository (default branch `main`; examples show the
checkout directory as `~/workspace/vm/kernel-harness/`). It contains the CLI
source `kernel-harness.py`, `README.md`, `CONTRIBUTING.md`, `LICENSE`
(GPL-2.0-or-later), `.gitignore`, a small `Makefile`, `recipes/`, `tests/`,
`docs/recipe-authoring.md`, and an optional ignored local config
`harness.local.json`. Runtime state lives under `data/` and is gitignored.
The harness source, documentation and recipes are licensed GPL-2.0-or-later;
see `LICENSE` for the full text and `CONTRIBUTING.md` for contribution rules.

| Path | Purpose |
|---|---|
| `<repo>/kernel-harness.py` | Fetch/list/pin/unpin/prune/clean/recipe/build/test/shell/run/userland/qga/stop CLI |
| `<repo>/recipes/` | Drop-in recipe directories (`recipes/openzfs/`, generic `recipes/example-kbuild/`); all project-specific build/module/test/userland glue lives here |
| `<repo>/tests/` | Stdlib-only fixture and repository-hygiene tests for clean, pinning, prune, recipes, flavors, architectures and docs/ignore rules (temp data dirs; no real data changes) |
| `<repo>/CONTRIBUTING.md` | Contribution rules, testing/host-mutation expectations and commit/PR guidance |
| `<repo>/docs/recipe-authoring.md` | Short recipe walkthrough using `example-kbuild`; README remains canonical for the schema/ABI/checklist |
| `<repo>/Makefile` | Non-destructive shortcuts: `make test`, `make recipe-validate`, `make check` |
| `<repo>/data/` | Default data directory (override with `--data-dir` or `KERNEL_HARNESS_DIR`) |
| `<repo>/harness.local.json` | Optional ignored local config, e.g. `{"test_payload": "/abs/path/init.c", "source_repo": "/path/to/zfs", "default_recipe": "openzfs"}` |
| external test payload | Optional C source kept outside the repo (for OpenZFS: `.meta/workflow/kernel-harness/init.c`); compiled as `/test/payload` |

Convenience targets: `make test` runs the stdlib fixture/hygiene tests,
`make recipe-validate` runs static recipe validation, and `make check` runs
both (each uses `PYTHONDONTWRITEBYTECODE=1 python3 -B`). None of them touches
`data/`, deletes files, uses sudo/network or mutates the host.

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
  boot-images/<safe>.img + .json                  derived normalized arm64 boot images + per-arch image metadata
  tool-libs/<distro>-<arch>-<libc>-<version>/     newer libc for packaged host build tools
  rootfs/, rootfs.stamp, init, init.stamp         amd64 base rootfs + compiled payload cache/stamp
  busybox/busybox, dropbear/, qga/root/, ssh/     amd64 guest helpers and harness SSH key
  arm64/rootfs, arm64/rootfs.stamp, arm64/init    arm64 base rootfs + stamp
  arm64/busybox/busybox, arm64/dropbear/          arm64 guest helpers (no QGA)
  riscv64/, ppc64le/, s390x/, armhf/, i386/       per-arch rootfs/init/busybox/dropbear caches (no QGA)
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
`gzip`, `bzip2`, `gpg`, `gpgv`, `pahole`, `objcopy`, `readelf`, `gcc`, `make`,
`patch`, `flex`, `bison`, `bc`, `ssh`/`ssh-keygen`; QEMU binaries
`qemu-system-x86_64`, `qemu-system-aarch64`, `qemu-system-riscv64`,
`qemu-system-ppc64`, `qemu-system-s390x`, `qemu-system-arm`,
`qemu-system-i386` with their virtio/9p/serial devices (PCI, and CCW on s390x);
OpenSBI dynamic firmware for riscv64 (`opensbi`).

The harness never invokes sudo or package managers, never loads modules on the
host, and never creates host pools. Install host prerequisites manually; all
module loading and boot tests happen inside QEMU guests. Missing required
tools fail with exact command/package prerequisites. Non-amd64 guest rootfs
helpers are cross-built; `crypt()` is probed with the selected compiler and,
when absent from the cross sysroot, static dropbear is built with password
authentication disabled (guest root login is key-only). Cross toolchain and
QEMU/firmware prerequisites are checked per architecture before work starts and
report exact Debian/Ubuntu package names; the harness never installs them.

| Purpose | Required tools | Notes |
|---|---|---|
| Debian/Ubuntu fetch | `python3`, `dpkg-deb`, `xz` | Host `zstd` only for `.zst` metadata (not needed for apt indexes) |
| Fedora/AlmaLinux/RockyLinux/RHEL fetch | `python3`, `rpm`, `rpm2cpio`, `cpio`, `zstd`, `xz`, `gzip` | Fedora primary metadata is `.xml.zst`; host `zstd` is required and reported if missing |
| Module builds (amd64) | `gcc`, `make`, `patch`, `flex`, `bison`, `bc`, `objcopy` | Packaged distro kbuild tools may need a newer `libc6`/`glibc`; the harness downloads it per distro into `cache/tool-libs/` |
| Module builds (arm64) | `aarch64-linux-gnu-gcc`, `aarch64-linux-gnu-as`, `-ld`, `-ar`, `-objcopy`, `-objdump`, `-nm`, `-strip`, `-readelf` | Installed on the verification host: `gcc-aarch64-linux-gnu` 4:12.2.0-3, `gcc-12-aarch64-linux-gnu` 12.2.0-14cross1, `binutils-aarch64-linux-gnu` 2.40-2, `libc6-dev-arm64-cross` 2.36-8cross1, `libgcc-12-dev-arm64-cross` 12.2.0-14cross1, `linux-libc-dev-arm64-cross` 6.1.4-1cross1. The cross sysroot lacks `libcrypt`; static guest dropbear is then built key-only (see rootfs notes) |
| Module builds (riscv64) | `riscv64-linux-gnu-{gcc,as,ld,ar,objcopy,objdump,nm,strip,readelf}` | Debian packages: `gcc-riscv64-linux-gnu`, `binutils-riscv64-linux-gnu`, `libc6-dev-riscv64-cross`, `linux-libc-dev-riscv64-cross`; versioned hints `gcc-<major>-riscv64-linux-gnu`, `libgcc-<major>-dev-riscv64-cross`. Cross sysroot lacks `libcrypt`; guest dropbear is key-only. |
| Module builds (ppc64le) | `powerpc64le-linux-gnu-{gcc,as,ld,ar,objcopy,objdump,nm,strip,readelf}` | Debian packages: `gcc-powerpc64le-linux-gnu`, `binutils-powerpc64le-linux-gnu`, `libc6-dev-ppc64el-cross`, `linux-libc-dev-ppc64el-cross`; versioned hints `gcc-<major>-powerpc64le-linux-gnu`, `libgcc-<major>-dev-ppc64el-cross`. Kernel modules need ppc64le TOC/ABI handling; host tools are rebuilt on x86_64. |
| Module builds (s390x) | `s390x-linux-gnu-{gcc,as,ld,ar,objcopy,objdump,nm,strip,readelf}` | Debian packages: `gcc-s390x-linux-gnu`, `binutils-s390x-linux-gnu`, `libc6-dev-s390x-cross`, `linux-libc-dev-s390x-cross`; versioned hints `gcc-<major>-s390x-linux-gnu`, `libgcc-<major>-dev-s390x-cross`. Big-endian target; kbuild `elfconfig.h` is refreshed for the little-endian host. |
| Module builds (armhf) | `arm-linux-gnueabihf-{gcc,as,ld,ar,objcopy,objdump,nm,strip,readelf}` | Debian packages: `gcc-arm-linux-gnueabihf`, `binutils-arm-linux-gnueabihf`, `libc6-dev-armhf-cross`, `linux-libc-dev-armhf-cross`; versioned hints `gcc-<major>-arm-linux-gnueabihf`, `libgcc-<major>-dev-armhf-cross`. 32-bit ELF/EABI5 target. |
| Module builds (i386) | `i686-linux-gnu-{gcc,as,ld,ar,objcopy,objdump,nm,strip,readelf}` | Debian packages: `gcc-i686-linux-gnu`, `binutils-i686-linux-gnu`, `libc6-dev-i386-cross`, `linux-libc-dev-i386-cross`; versioned hints `gcc-<major>-i686-linux-gnu`, `libgcc-<major>-dev-i386-cross`. 32-bit x86 target. |
| Host kbuild helper rebuilds (all cross arches) | host `gcc` plus `libdw-dev`/`libelf`/`zlib1g-dev` development files for `gendwarfksyms` | Wrong-arch packaged host tools (`fixdep`, `modpost`, `genksyms`, `kallsyms`, `unifdef`, `conf`, `mk_elfconfig`, `recordmcount`, `gendwarfksyms`) are rebuilt from shipped sources with the host compiler; `elfconfig.h` is regenerated for host class/endianness. Missing sources report the distro kbuild package gap. |
| Guest boot (amd64) | `qemu-system-x86_64` | `-accel kvm -cpu host`, `ttyS0` |
| Guest boot (arm64) | `qemu-system-aarch64` | Installed on the verification host via Debian 12 `qemu-system-arm` 1:7.2+dfsg-7+deb12u18+b3 (`qemu-system-aarch64` QEMU 7.2.22), plus `qemu-efi-aarch64` 2022.11-6+deb12u2 / `qemu-efi-arm`; `-machine virt`, `-cpu max`, TCG on x86_64 hosts, `ttyAMA0` |
| Guest boot (riscv64) | `qemu-system-riscv64` + OpenSBI firmware | Debian package `qemu-system-misc`; firmware from `opensbi` (`/usr/share/qemu/opensbi-riscv64-generic-fw_dynamic.bin`, `/usr/lib/riscv64-linux-gnu/opensbi/generic/fw_dynamic.bin`). `-machine virt -accel tcg -cpu rv64 -bios <OpenSBI>`, `ttyS0` (PE/ELF/raw Image; no `-cpu max` on QEMU 7.2). |
| Guest boot (ppc64le) | `qemu-system-ppc64` | Debian package `qemu-system-ppc`; `-machine pseries -accel tcg -cpu power9`, `hvc0`. POWER9 is required by RHEL-family 9/10 ppc64le kernels (POWER8 fails early); verified also for Debian/Ubuntu 6.x kernels. |
| Guest boot (s390x) | `qemu-system-s390x` | Debian package `qemu-system-misc`; `-machine s390-ccw-virtio -accel tcg -cpu qemu`, `ttyS0`, `virtio-net-ccw` and `virtio-9p-ccw` (CCW, not PCI). |
| Guest boot (armhf) | `qemu-system-arm` | Debian package `qemu-system-arm`; `-machine virt -accel tcg -cpu cortex-a15`, `ttyAMA0`; boots 32-bit ARM zImage/Image/ELF. |
| Guest boot (i386) | `qemu-system-i386` | Debian package `qemu-system-x86`; uses `-accel kvm -cpu host` on an amd64 host with `/dev/kvm`, otherwise TCG `-cpu qemu32`; `ttyS0`, bzImage. |
| Cross guest rootfs helpers (all non-amd64) | Debian `busybox-static` + selected cross compiler for static dropbear | Busybox is fetched from Debian metadata for the target arch (`bookworm`/`trixie` indexes verified); dropbear is cross-built static with key-only auth when `crypt()` is unavailable; caches live under `cache/<arch>/`; QGA only exists for amd64. |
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

Identities include a kernel flavor (see [Kernel IDs and legacy
aliases](#kernel-ids-and-legacy-aliases)). `list` enumerates all published
supported flavors by default and accepts `--flavor FLAVOR` (repeatable) to
filter; `fetch` defaults to `generic` when `--flavor` is omitted. Unavailable
or unsupported flavors fail with an explicit, actionable error (for example
"flavor 'rt' is not available ...", "missing headers package ...", or
"only debug-symbol packages ... debuginfo is not a bootable kernel") instead
of silently excluding packages.

| Distro | Releases | Streams | Canonical arches | Discovery / repositories | Kernel packages and flavors | Notes |
|---|---|---|---|---|---|---|
| Debian | `trixie`, `trixie-backports`, `forky`, `sid`, `experimental`, `bookworm`, `bullseye` (archive); `bookworm-backports`/`bullseye-backports` usable via `--suite` | `default` (release suites), `backports` (`*-backports`) | `amd64`, `arm64`, `riscv64`, `ppc64le`, `s390x`, `armhf`, `i386` (per release: `trixie`/`forky`/`sid` publish amd64, arm64, riscv64, ppc64le, s390x, armhf (no i386); `experimental` publishes amd64, arm64, ppc64le, s390x, armhf (no riscv64/i386); `bookworm`/`bullseye` publish amd64, arm64, ppc64le, s390x, armhf, i386 (no riscv64)) | `https://deb.debian.org/debian` and `https://archive.debian.org/debian`; `dists/<suite>/main/binary-<repo_arch>/Packages.xz` (`ppc64le` -> repo arch `ppc64el`, others same); `InRelease`/`Release` | Old style `linux-image-<ver>[-cloud|-rt][-<package_arch>][-16k][-unsigned]` or split `linux-binary-*`/`linux-binary-unsigned-*`/`linux-base-*`/`linux-modules-*` plus headers arch/common (`linux-headers-*-common`, `linux-headers-*-common-rt`), `linux-kbuild-*`, `linux-compiler-*`; package arches `powerpc64le`, `armmp`, `686`, and plain `riscv64`/`s390x` | Flavors: `generic`, `cloud`, `rt`, `unsigned`, `cloud-unsigned`, `rt-unsigned`; arm64 `16k`/`16k-unsigned`; ppc64le `64k`; armhf `lpae` (and `rt-armmp` as `rt`); i386 `pae`/`pae-unsigned`/`rt` (`rt-686-pae`); alias `dbg` -> `debug` (debuginfo-only, explicit error). Arch-specific flavor errors: `16k` arm64-only, `pae` i386-only, `lpae` armhf-only, `64k` ppc64le-only. Old and split packaging both resolved from metadata; `-dbg` packages are never listed as bootable |
| Ubuntu | Non-EOL series from Launchpad (`Active Development`, `Current Stable Release`, `Supported`); numeric (`24.04`) or codename (`noble`) accepted; `--release` override | `ga`, `hwe`, `backports` (only when published) | `amd64`, `arm64`, `riscv64`, `ppc64le`, `s390x`, `armhf` (`i386` is explicitly unsupported: Ubuntu publishes no i386 linux-image kernels) | amd64: `https://archive.ubuntu.com/ubuntu`; arm64/riscv64/ppc64le/s390x/armhf: `https://ports.ubuntu.com/ubuntu-ports` (`binary-<repo_arch>`, `ppc64le` -> `ppc64el`); pockets `<series>`, `-updates`, `-security`, `-backports` | Per-flavor meta `linux-image-generic`/`-lowlatency`/`-realtime`/`-virtual`/`-kvm`/`-edge`/`-aws`/`-azure`/`-gcp`/`-oem`/`-gke`/`-ibm`/`-oracle`/`-nvidia`/`-intel-iotg`/`-generic-64k`/... resolved to concrete `linux-image-<rel>-<flavor>` or `linux-image-unsigned-<rel>-<flavor>`; headers arch/common (`linux-headers-*`, vendor `linux-<flavor>-headers-*`/`linux-<vendor>-<ver>-headers-*`), `linux-modules-*`, `linux-modules-extra-*` metadata, `linux-base` | Flavors include `generic`, `lowlatency`, `realtime` (alias `rt`), `unsigned`, `virtual` (alias `cloud`), `kvm`, `edge`, `aws`, `azure`, `gcp`, `oem`, `gke`, `ibm`, `oracle`, `nvidia`, `intel-iotg` (alias `intel`) and `*‑64k` variants (`64k` alias -> `generic-64k`), plus `azure-fde`, `azure-nvidia`, `gkeop`, `vmware`, `raspi`, etc.; ports arches publish generic/virtual/edge and vendor variants (noble verified for riscv64/ppc64el/s390x/armhf). `realtime` is published only in newer series (verified 26.10; absent in 24.04/22.04/20.04); exact-series HWE required; backports currently publish no kernel packages and report `unpublished`; SHA512-only metadata accepted for development series; `trusty` uses `Release` + `Packages.gz` |
| Fedora | Currently supported numeric releases from Bodhi (verified F44/F45), fallback directory listing; `--release` override | `default` (GA + updates) | `amd64`, `arm64` (repo `x86_64`/`aarch64`); `riscv64`, `ppc64le`, `s390x`, `armhf`, `i386` are explicitly unsupported (404/no repo) | `https://dl.fedoraproject.org/pub/fedora/linux/releases/<rel>/Everything/<repo_arch>/os` and `.../updates/<rel>/Everything/<repo_arch>` (no `/os`); repomd -> primary `.xml.zst`/`.gz`/`.xz` | `generic`: `kernel-core`, `kernel-devel`, `kernel-devel-matched`, `kernel-headers`, module packages `kernel-modules-core`/`kernel-modules`/`kernel-modules-extra`; `debug`: `kernel-debug-core`, `kernel-debug-devel`, `kernel-debug-devel-matched`, `kernel-debug-modules-*` plus `kernel-headers`; `rt`: `kernel-rt-*` when published; `uki-virt`: explicit unsupported (no direct vmlinuz path) | `kernel-debuginfo*` is never mapped as bootable; generic headers/devel and modules selected per exact family EVR; `kernel-headers` may be independently versioned; `updates-testing`, rawhide, EPEL and non-x86_64/aarch64 arches excluded; arm64 ships DTBs; explicit `--arch` returns `architecture '<arch>' is not supported for fedora; supported: amd64, arm64` |
| AlmaLinux | Majors `8`, `9`, `10` | `default` (BaseOS + AppStream; separate RT repo auto-fetched when present) | `amd64`, `arm64`, `ppc64le`, `s390x`; `riscv64`, `armhf`, `i386` explicitly unsupported | `https://repo.almalinux.org/almalinux/<major>/{BaseOS,AppStream,RT}/<repo_arch>/os` (repo arch `ppc64le`/`s390x`; RT repo optional; 404 ignored) | `generic`: `kernel-core`, `kernel-devel`, `kernel-devel-matched` when present, `kernel-headers`, module packages metadata-only; `debug`: `kernel-debug-core`/`kernel-debug-devel*`/`kernel-debug-modules-*` plus `kernel-headers`; `rt`: `kernel-rt-core`, `kernel-rt-devel`, `kernel-rt-modules-core`/`modules`/`modules-extra` (major 8 keeps modules in core) plus `kernel-headers`; `uki-virt`: explicit unsupported | RT lives in the separate `<major>/RT/<repo_arch>/os` repository, fetched automatically for AlmaLinux/RockyLinux when published; headers EVR strict for generic, independent `kernel-headers` allowed for RT/debug; major 8: modules inside `kernel-core`; repomd signatures verified live with downloaded repo keys. Live probes: Alma 8/9/10 ppc64le/s390x publish generic/debug kernels; RT repository responds on ppc64le/s390x but has no `kernel-rt-core` for those arches (explicit error) |
| RockyLinux | Majors `8`, `9`, `10` | `default` (BaseOS + AppStream; separate RT repo auto-fetched when present) | `amd64`, `arm64`, `ppc64le`, `s390x`; `riscv64`, `armhf`, `i386` explicitly unsupported (Rocky 10 also serves a riscv64 repository but it is intentionally not enabled) | `https://dl.rockylinux.org/pub/rocky/<major>/{BaseOS,AppStream,RT}/<repo_arch>/os` (RT repo optional) | Same RPM family/flavors and per-major variants as AlmaLinux | RT repo verified for Rocky 8 amd64 and Rocky 9/10 amd64+arm64; Rocky 8 arm64 has no RT repo; Rocky 9/10 ppc64le and s390x publish generic/debug kernels (RT repo has no `kernel-rt-core` for ppc64le/s390x; explicit missing-package error); Rocky 8 ppc64le/s390x repositories are missing (explicit error) |
| RHEL proper | Explicit major (e.g. `9`) | `default` | `amd64`, `arm64`, `ppc64le`, `s390x`; `riscv64`, `armhf`, `i386` explicitly unsupported | Only via `RHEL_REPO_URL` or `RHEL_REPOS`; `file://` allowed; optional HTTP Basic auth; repo arch `ppc64le`/`s390x`; base URL tokens `{major}`, `{repo}`/`{repo_kind}`, `{arch}`/`{repo_arch}` | Same RPM family/flavors as AlmaLinux/RockyLinux (generic, debug, rt, uki-virt unsupported) | Subscription-gated without config; RT requires the configured repository URLs to include the RT repository; no live RHEL access used; configured repo/arch mapping validated with local `file://` fixtures and unit tests |

### Kernel flavors and verified matrix

Flavors are first-class selectors on every distro adapter. Adapters resolve
package families per flavor, verify headers/modules/config/image presence, and
retain legacy aliases. `list --flavor` and `fetch --flavor` accept canonical
flavor names and documented aliases; an unknown flavor lists the supported
flavors. Explicitly requesting an unavailable flavor fails with the reason and
the distro/release/stream/arch; when `list` spans several streams and a flavor
is published in some but not all, it lists published rows and warns about the
skipped stream. Default `list` enumerates every published flavor and never
silently hides a bootable family.

Verified against live repository metadata on 2026-12-27 (see [Validation
summary and limitations](#validation-summary-and-limitations) for live
fetch/build/boot results):

| Distro | Release / stream | Arch | Bootable flavors published and resolved | Explicitly unavailable / unsupported |
|---|---|---|---|---|
| Debian | bookworm, bullseye, trixie (`default` + `backports`) | amd64 | `generic`, `cloud`, `rt`, `unsigned`, `cloud-unsigned`, `rt-unsigned` | `debug`/`dbg`: only `linux-image-*-dbg` debug-symbol packages exist, not bootable; `16k`: arm64-only error |
| Debian | bookworm, trixie (`default` + `backports`) | arm64 | `generic`, `cloud`, `rt`, `unsigned`, `cloud-unsigned`, `rt-unsigned`, `16k`, `16k-unsigned` | `debug`/`dbg`: debug-symbol packages only |
| Debian | forky, sid, experimental | amd64, arm64 | Same metadata-driven discovery (not individually re-probed for this matrix); use `list` to see what is published | Same debuginfo-only and arm64-only rules apply |
| Ubuntu | 24.04 (`ga`/`hwe`), 22.04/20.04 metadata | amd64 | `generic`, `lowlatency`, `unsigned`, `virtual` (alias `cloud`), `kvm`, `edge`, `aws`, `azure`, `gcp`, `oem`, `gke`, `ibm`, `oracle`, `nvidia`, `intel-iotg` (alias `intel`), `azure-fde`, `gkeop`, `vmware`, `nvidia-lowlatency` and other published vendor variants | `realtime`/`rt` not published for 24.04/22.04/20.04 (explicit "not published" error); `backports` publish no kernel packages; vendor flavors missing headers/modules fail with a specific missing-package error |
| Ubuntu | 26.04, 26.10, 27.04 (`ga`/`hwe`) | amd64 | `generic`, `lowlatency`, `realtime` (alias `rt`), `unsigned`, `virtual`, vendor variants; live 26.10 GA/HWE realtime fetch/build/boot verified | `backports` have no realtime kernels (skipped with warning when listing all streams; explicit error if only that stream is selected) |
| Ubuntu | 24.04 (`ga`/`hwe`) | arm64 | `generic`, `generic-64k` (alias `64k`) and published vendor/64k variants; `list` resolved `ubuntu-24.04-ga-generic-64k-arm64-6.8.0-163-generic-64k` | Same unavailable-vendor/missing-package rules |
| Fedora | 44 (`default`) | amd64 | `generic` (`kernel-core` family), `debug` (`kernel-debug-core` family) | `rt`: not published in current Fedora release metadata (`missing kernel-rt-core` error); `uki-virt`: unified kernel images not bootable via direct vmlinuz; `kernel-debuginfo*` excluded |
| Fedora | 44 (`default`) | arm64 | Same family mapping (`aarch64` repo arch) | Same `rt`/`uki-virt` rules |
| AlmaLinux | 9 (`default`, separate RT repo) | amd64 | `generic`, `debug`, `rt` | `uki-virt` unsupported; RT requires the separate RT repository (auto-fetched when present) |
| AlmaLinux | 9 | arm64 | `generic`, `debug` (RT repo absent: explicit `missing kernel-rt-core` error) | `rt` unavailable on arm64; Alma 8/10 RT x86_64 observed, no arm64 RT; `uki-virt` unsupported |
| RockyLinux | 8 (`default`) | amd64 | `generic`, `debug`, `rt` | `uki-virt` unsupported; major 8 layout has modules inside core |
| RockyLinux | 8 | arm64 | `generic`, `debug` | `rt` unavailable (no arm64 RT repository); `uki-virt` unsupported |
| RockyLinux | 9, 10 (`default`, separate RT repo) | amd64, arm64 | `generic`, `debug`, `rt` | `uki-virt` unsupported |
| RHEL proper | Configured major | amd64, arm64 | `generic`, `debug`, and `rt` if the configured RHEL repository URLs include RT packages | Subscription-gated without configuration; `uki-virt` unsupported; RT requires configuring the RT repository URL |

### Architecture support matrix

Canonical architectures are `amd64`, `arm64`, `riscv64`, `ppc64le`, `s390x`,
`armhf` and `i386`. Input aliases (`x86_64`, `aarch64`, `riscv`/`rv64`,
`ppc64el`/`powerpc64le`, `arm32`/`armv7l`, `x86`/`i686`, `ia32`) normalize to
the canonical name; each adapter accepts only architectures published by that
distro/release. The matrix below records live verification on
2026-12-27 (temporary data directories; real `data/` unchanged). "Built" means
the generic `example-kbuild` module cross-built against extracted Ubuntu or
RHEL-family headers; Debian non-amd64 module builds are blocked by the
documented prebuilt-only `linux-kbuild-*` source gap (boot still verified).

| Distro | Release / stream | Arch | Support / verified kernels | Live verification | Unsupported / notes |
|---|---|---|---|---|---|
| Debian | `trixie` (`default` + `backports`) | `riscv64` | Supported (`generic`; backports split `linux-binary-*` listed) | `list`/`fetch` `debian-trixie-default-generic-riscv64-6.12.117+deb13`; QEMU `run --cmd 'uname -m; uname -r'` -> `riscv64` / `6.12.117+deb13-riscv64`, rc=0 | Build blocked by Debian prebuilt-only kbuild tool source gap (exact error reported); trixie/forky/sid/experimental have no i386 kernels |
| Debian | `trixie` (`default` + `backports`) | `ppc64le` | Supported (`generic`, `64k`; backports listed) | `list`/`fetch` `...generic-ppc64le-6.12.117+deb13`; boot with `-cpu power9` -> `ppc64le` / `6.12.117+deb13-powerpc64le`, rc=0 | Build blocked by Debian kbuild source gap; `bookworm`/`bullseye`/`experimental` have no riscv64 kernels |
| Debian | `trixie` (`default` + `backports`) | `s390x` | Supported (`generic`; backports listed) | `list`/`fetch` `...generic-s390x-6.12.117+deb13`; boot -> `s390x` / `6.12.117+deb13-s390x`, rc=0 | Build blocked by Debian kbuild source gap (same package error) |
| Debian | `trixie` (`default` + `backports`) | `armhf` | Supported (`generic`/`armmp`, `rt`/`rt-armmp`, `lpae`) | `list`/`fetch` RT `debian-trixie-default-rt-armhf-6.12.117+deb13-rt`; boot -> `armv7l` / `6.12.117+deb13-rt-armmp`, rc=0 | Build blocked by Debian kbuild source gap; `lpae` is armhf-only |
| Debian | `bookworm` (and `bullseye`) | `i386` | Supported (`generic`/`686`, `pae`/`686-pae`, `rt`/`rt-686-pae`, `unsigned`/`pae-unsigned`) | `list`/`fetch` `debian-bookworm-default-generic-i386-6.1.0-50`; boot -> `i686` / `6.1.0-50-686`, SSH + 9p share verified | Build blocked by Debian kbuild source gap and no 32-bit host loader (`libc6:i386` absent); `trixie`/`forky`/`sid`/`experimental` i386 explicitly unsupported |
| Ubuntu | `24.04` noble `ga` | `riscv64` | Supported (`generic`, `virtual`, `edge`; HWE list) | `list`/`fetch` `ubuntu-24.04-ga-generic-riscv64-7.0.0-43-generic`; generic + **OpenZFS** recipes cross-built (`spl.ko`/`zfs.ko`), booted with OpenSBI/`-cpu rv64`, modules Live, `run --cmd` `riscv64`/`7.0.0-43-generic`, SSH + 9p verified, OpenZFS payload `test --mode isolcpus --bind 0` -> `HB_RESULT PASS threads=12 expect=0-1 check=exact` | OpenZFS built after host `gendwarfksyms` rebuild (new host-tool source plan); QGA deferred |
| Ubuntu | `24.04` noble `ga` | `ppc64le` | Supported (`generic`, `virtual`, `edge`) | Fetched `ubuntu-24.04-ga-generic-ppc64le-6.8.0-163-generic`; `example-kbuild` built, booted (`ppc64le`/`6.8.0-163-generic`), module Live; shell/SSH + 9p verified. OpenZFS build reached link then failed upstream GPL-only `cpu_feature_keys` (modpost) | Requires ppc64le `power9` CPU profile (POWER8 fails RHEL9+ kernels); GCC 12 patchable-entry module fix applied (`KCFLAGS=-fpatchable-function-entry=0`); QGA deferred |
| Ubuntu | `24.04` noble `ga` | `s390x` | Supported (`generic`, `unsigned`, `virtual`, `edge`) | Fetched `ubuntu-24.04-ga-generic-s390x-6.8.0-163-generic`; `example-kbuild` built, booted, module Live; SSH + 9p verified; OpenZFS `spl.ko`/`zfs.ko` built/loaded, `test --mode none` PASS; `test --mode isolcpus` reported `HB_RESULT FAIL threads=12 masks=0-3` (kernel did not restrict masks) | `elfconfig.h` host/endian refresh needed for big-endian target modpost; CCW devices (`virtio-net-ccw`, `virtio-9p-ccw`); QGA deferred |
| Ubuntu | `24.04` noble `ga` | `armhf` | Supported (`generic`, `virtual`, `edge`) | Fetched `ubuntu-24.04-ga-generic-armhf-6.8.0-163-generic`; `example-kbuild` built, booted (`armv7l`/`6.8.0-163-generic`), module Live; SSH + 9p verified. OpenZFS build failed upstream 32-bit `ZFSCTL_INO_SNAPDIR` overflow warning-as-error | `recordmcount` host-tool rebuild added; armhf zImage (`MZ` + zImage magic) detected before generic EFI PE; QGA deferred |
| Ubuntu | any release | `i386` | Unsupported | Explicit `list --arch i386` -> `architecture 'i386' is not supported for ubuntu; supported: amd64, arm64, riscv64, ppc64le, s390x, armhf` | Ubuntu ports has no i386 linux-image kernels; no silent fallback |
| Fedora | `44` | `riscv64`, `ppc64le`, `s390x`, `armhf`, `i386` | Unsupported | Each explicit `--arch` fails with `architecture '<arch>' is not supported for fedora; supported: amd64, arm64` | Only `x86_64`/`aarch64` repositories exist |
| AlmaLinux | `9` | `ppc64le` | Supported (`generic`, `debug`) | `list`/`fetch` `almalinux-9-default-generic-ppc64le-5.14.0-741.38.1.el9_9.ppc64le`; `example-kbuild` built/booted with `power9`, module Live; SSH shell verified; 9p absent fallback warning | Needs `power9`; RT repo has no `kernel-rt-core` for ppc64le; Alma 10 ppc64le fetched and manually booted; `riscv64`/`armhf`/`i386` explicitly unsupported |
| RockyLinux | `9` | `s390x` | Supported (`generic`, `debug`) | `list`/`fetch` `rocky-9-default-generic-s390x-5.14.0-741.38.1.el9_9.s390x`; `example-kbuild` built/booted, module Live; 9p modules absent (`CONFIG_NET_9P` not set) and fallback warning | RT repo has no `kernel-rt-core` for s390x; Rocky 8 ppc64le/s390x repos are missing (explicit error); Rocky 10 s390x/ppc64le list verified; `riscv64`/`armhf`/`i386` explicitly unsupported (Rocky 10 serves a riscv64 repo but it is not enabled) |
| RHEL proper | configured major | `ppc64le`, `s390x` | Configured repository mapping supported | `_rhel_repos_for_major`/adapter fixtures verify BaseOS/AppStream `ppc64le`/`s390x` URL mapping and unsupported arch errors | No live RHEL credentials/subscription used; unconfigured RHEL error retained; `riscv64`/`armhf`/`i386` unsupported |

Package-family notes:

- **Debian:** old-style images `linux-image-<ver>-<arch>` and split images
  `linux-binary-<ver>-<arch>` follow the same flavor suffixes (`-cloud`,
  `-rt`, `-16k`, `-unsigned`, `-64k`, `-lpae`, `-pae`); headers are the
  package arch plus common (`linux-headers-<ver>-common`, or `-common-rt` for
  RT); kbuild is selected by base version (`linux-kbuild-<base>`), compiler
  packages by base version; modules are metadata-only until boot closure needs
  them. Repo arch is `ppc64el` for ppc64le; package arches are `powerpc64le`
  (ppc64le, with `-64k` for 64k flavor), `armmp`/`rt-armmp` (armhf), `686`
  (i386), and plain `riscv64`/`s390x`. Release availability is checked per
  arch/release (`trixie`/`forky`/`sid` lack i386; `bookworm`/`bullseye`/
  `experimental` lack riscv64; `experimental` lacks i386). Debian publishes
  prebuilt target-arch kbuild tools without the kbuild tool sources, so
  module cross-builds on amd64 for all non-amd64 arches report the exact
  package gap (`linux-source-<version>`/same-arch kbuild or an arch host).
  `debug`/`dbg` maps only to `-dbg` debug-symbol packages and reports
  debuginfo-only.
- **Ubuntu:** meta packages are resolved through dependency alternatives
  (`signed | unsigned`) and flavor meta chains; concrete headers/common headers
  are resolved dynamically, including vendor common headers such as
  `linux-realtime-headers-<ver>`, `linux-lowlatency-headers-<ver>` and
  `linux-aws-<ver>-headers-<ver>`. `unsigned` selects the concrete
  `linux-image-unsigned-<rel>` package; `virtual`/`kvm` accept generic meta
  chains when distro-specific packages are absent; `edge` uses the HWE edge
  meta or concrete edge kernel; `oem` selects the newest `linux-image-oem-<major.minor>`
  series meta; `realtime`/`rt` uses `linux-realtime-headers-*`. Non-amd64/
  arm64 ports arches (riscv64/ppc64le/s390x/armhf, repo arch `ppc64el` for
  ppc64le) use `https://ports.ubuntu.com/ubuntu-ports`; `i386` fails with an
  explicit supported-arch error because Ubuntu publishes no i386 kernel
  images.
- **Fedora / AlmaLinux / RockyLinux / RHEL:** RPM families are mapped per
  flavor (`kernel-core`/`kernel-debug-core`/`kernel-rt-core`) with matching
  devel/devel-matched/modules packages, `kernel-headers` as the shared headers
  package (newest fallback for debug/rt; exact EVR for generic), and exact
  EVR/release selection; debuginfo packages are never bootable. RPM module
  compression (`.ko.xz`/`.ko.zst`) is handled by the boot-module closure.
  Fedora repo arches are `x86_64`/`aarch64` only; AlmaLinux/RockyLinux/RHEL
  also map `ppc64le`/`s390x` (other canonical arches fail explicitly).
  RHEL repository base URLs can include `{major}`, `{repo}`/`{repo_kind}`,
  `{arch}`/`{repo_arch}` tokens; configured arch mapping covers
  `amd64`/`arm64`/`ppc64le`/`s390x`.
- **Separate RT repositories:** AlmaLinux/RockyLinux fetch
  `<root>/<major>/RT/<repo_arch>/os` as an optional repository; missing RT
  repos/architectures yield an explicit `missing kernel-rt-core` error.
  Configured RHEL repositories are opt-in and must include RT repository URLs
  to resolve the `rt` flavor.

Explicitly **unsupported / out of scope**:

- Architectures not published by a source: Fedora arches other than
  `amd64`/`arm64`; Ubuntu `i386`; Debian `trixie`/`forky`/`sid` `i386` and
  `bookworm`/`bullseye`/`experimental` `riscv64`; AlmaLinux/RockyLinux
  `riscv64`/`armhf`/`i386` (plus missing Rocky 8 ppc64le/s390x repositories);
  RHEL outside `amd64`/`arm64`/`ppc64le`/`s390x` or without configured
  repositories. Explicit `--arch` requests fail with the supported list;
  default `list` skips unpublished arch rows with a warning.
- Flavors that the distro does not publish or that are not direct-bootable:
  Debian debug-symbol `-dbg` as a kernel, Fedora/RHEL `uki-virt`, vendor
  flavors lacking headers/modules, and arbitrary unknown flavor names (all
  report explicit errors; `list` enumerates what is published rather than
  excluding it).
- Fedora `updates-testing`, rawhide, EPEL; RHEL without a configured
  repository; RHEL minor/EUS selection beyond what the configured repository
  exposes.
- Distro-specific guest userland exports; all non-amd64 guest userland
  cross-exports are deferred (`userland` is amd64-host-only), while non-amd64
  kernel acquisition/build/test and minimal boot rootfs are in scope.
- QEMU guest-agent runtime on non-amd64 arches (deferred; reported
  unavailable), and module package/9p availability where a distro kernel does
  not publish them (for example RHEL-family 9 9p is absent; embedded `run
  --cmd`, recipe `test`, and SSH `shell` still work).
- Building/loading host modules and creating host pools; no sudo.

### Ubuntu details

- Launchpad series discovery is cached at `cache/meta/ubuntu/series.json`
  (24 h TTL); obsolete series require explicit `--release` and warn.
- Pockets are aggregated with Debian version ordering; equal versions merge
  pocket origins. Release pocket is required; backports candidates are only
  those present in `<series>-backports`.
- Meta packages are resolved per flavor through dependency alternatives
  (`signed | unsigned`); concrete headers/common headers are resolved
  dynamically (for example `linux-headers-<rel>`,
  `linux-hwe-<minor>-headers-<rel>`, `linux-realtime-headers-<minor>`,
  `linux-aws-<minor>-headers-<vers>`). `cloud` is an alias for `virtual`,
  `rt` for `realtime`, `intel` for `intel-iotg`, `64k` for `generic-64k`, and
  `kvm`/`virtual` accept generic meta chains when their own meta is absent.
  `oem` resolves the newest series-scoped `linux-image-oem-<major.minor>`
  meta.
- `linux-modules-*` and `linux-modules-extra-*` are recorded as metadata
  package records; payloads are downloaded on demand when boot-module closure
  needs them. `System.map` (shipped by the modules package) is not extracted
  during normal fetch; its absence is recorded and build does not require it.
- `realtime` (alias `rt`) is published only for newer development series
  (verified live for 26.10; absent for 24.04/22.04/20.04), so explicit
  `--flavor rt` on older series fails with an explicit unavailable message.
  Vendor flavors may lack headers or modules in a given release/pocket; those
  fail with the exact missing package rather than being silently dropped.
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

RHEL repositories must include the RT repository URLs to resolve the `rt`
flavor; only configured URLs are consulted. AlmaLinux/RockyLinux automatically
try the optional `<base>/<major>/RT/<repo_arch>/os` repository after
BaseOS/AppStream and ignore it when absent (404).

Without configuration, explicit `--distro rhel` `list`/`fetch` fails with a
subscription-gated message naming `RHEL_REPO_URL`, `RHEL_REPOS`, `RHEL_USER`,
`RHEL_PASSWORD`, and suggesting `almalinux`/`rocky`. Default `list` skips
unconfigured `rhel` with a warning. For `RHEL_REPOS`, an unambiguous major in
the repository URL allows release inference; otherwise pass `--release <major>`
or `--id`.

## Kernel IDs and legacy aliases

Canonical identity has five fields `(distro, release, stream, flavor, arch)`
and canonical kernel IDs are:

```text
<distro>-<release>-<stream>-<flavor>-<arch>-<version_token>
```

- `distro`: `debian`, `ubuntu`, `fedora`, `almalinux`, `rocky`, `rhel`.
- `release`: Debian suite base (`bookworm`, `trixie`, `bullseye`, `forky`, `sid`,
  `experimental`); Ubuntu numeric series (`22.04`, `24.04`, ...); Fedora numeric
  release (`44`, ...); RHEL-family major (`8`, `9`, `10`).
- `stream`: Debian `default`/`backports`; Ubuntu `ga`/`hwe`/`backports`;
  Fedora/RHEL-family `default`.
- `flavor`: kernel family within the distro; `generic` is the default when
  omitted. Debian: `generic`, `cloud`, `rt`, `unsigned`, `cloud-unsigned`,
  `rt-unsigned`, `16k`, `16k-unsigned`, `debug` (alias `dbg`; debug-symbol-only
  explicit error). Ubuntu: `generic`, `lowlatency`, `realtime` (alias `rt`),
  `unsigned`, `virtual` (alias `cloud`), `kvm`, `edge`, `aws`, `azure`, `gcp`,
  `oem`, `gke`, `ibm`, `oracle`, `nvidia`, `intel-iotg` (alias `intel`),
  `generic-64k` (alias `64k`), `lowlatency-64k`, `realtime-64k`, `aws-64k`,
  `azure-64k`, `azure-fde`, `azure-nvidia`, `gcp-64k`, `gke-64k`, `gkeop`,
  `vmware`, `raspi`, `raspi-realtime`, `oracle-64k`, `nvidia-64k`,
  `nvidia-lowlatency`, `nvidia-lowlatency-64k`, `nvidia-bos`, `nvidia-bos-64k`,
  `bluefield`, `xilinx-zynqmp`. Fedora/AlmaLinux/RockyLinux/RHEL: `generic`,
  `debug`, `rt`, `uki-virt` (explicitly unsupported for direct vmlinuz boot).
  Unknown names fail with the supported/alias list.
- `arch`: canonical `amd64`, `arm64`, `riscv64`, `ppc64le`, `s390x`,
  `armhf` or `i386`; accepted aliases are `x86_64`/`x86-64`/`x64` -> amd64,
  `aarch64` -> arm64, `riscv`/`rv64` -> riscv64, `ppc64el`/`powerpc64le` ->
  ppc64le, `arm32`/`armv7l`/`armv7` -> armhf, `x86`/`i686`/`ia32` -> i386.
  Distro repo/package arch mappings stay canonical in IDs (for example
  `ppc64le` maps Debian/Ubuntu repo `ppc64el`, Debian package
  `powerpc64le`, armhf package `armmp`, i386 package `686`).
- `version_token`: Debian suffix including its flavor suffix for non-generic
  kernels (`6.12.117+deb13`, `6.12.117+deb13-rt`, `6.12.117+deb13-cloud`,
  `6.12.117+deb13-16k`); Ubuntu kernel release including flavor
  (`6.8.0-163-generic`, `6.8.0-163-lowlatency`, `7.3.0-10-realtime`,
  `6.8.0-163-generic-64k`); Fedora/RHEL-family kernel release with repo arch
  (`7.3.11-200.fc44.x86_64`, `7.3.11-200.fc44.x86_64+debug`,
  `5.14.0-741.38.1.el9_9.x86_64+rt`).

Examples (canonical IDs):

```text
debian-trixie-default-generic-amd64-6.12.117+deb13
debian-trixie-default-rt-amd64-6.12.117+deb13-rt
debian-trixie-default-cloud-amd64-6.12.117+deb13-cloud
debian-trixie-default-16k-arm64-6.12.117+deb13-16k
debian-trixie-backports-generic-amd64-7.3.8+deb13
ubuntu-24.04-ga-generic-amd64-6.8.0-163-generic
ubuntu-24.04-ga-lowlatency-amd64-6.8.0-163-lowlatency
ubuntu-24.04-ga-unsigned-amd64-6.8.0-163-generic
ubuntu-26.10-ga-realtime-amd64-7.3.0-10-realtime
ubuntu-24.04-ga-generic-64k-arm64-6.8.0-163-generic-64k
ubuntu-24.04-hwe-generic-amd64-7.0.0-56-generic
fedora-44-default-generic-amd64-7.3.11-200.fc44.x86_64
fedora-44-default-debug-amd64-7.3.11-200.fc44.x86_64+debug
almalinux-9-default-generic-amd64-5.14.0-741.38.1.el9_9.x86_64
almalinux-9-default-rt-amd64-5.14.0-741.38.1.el9_9.x86_64+rt
almalinux-9-default-debug-amd64-5.14.0-741.38.1.el9_9.x86_64+debug
rocky-8-default-generic-arm64-4.18.0-553.201.1.el8_10.aarch64
rhel-9-default-generic-amd64-5.14.0-741.38.1.el9_9.x86_64
debian-trixie-default-generic-riscv64-6.12.117+deb13
debian-trixie-default-generic-ppc64le-6.12.117+deb13
debian-trixie-default-64k-ppc64le-6.12.117+deb13-64k
debian-trixie-default-generic-s390x-6.12.117+deb13
debian-trixie-default-rt-armhf-6.12.117+deb13-rt
debian-bookworm-default-generic-i386-6.1.0-50
ubuntu-24.04-ga-generic-riscv64-7.0.0-43-generic
ubuntu-24.04-ga-generic-ppc64le-6.8.0-163-generic
ubuntu-24.04-ga-generic-s390x-6.8.0-163-generic
ubuntu-24.04-ga-generic-armhf-6.8.0-163-generic
almalinux-9-default-generic-ppc64le-5.14.0-741.38.1.el9_9.ppc64le
rocky-9-default-generic-s390x-5.14.0-741.38.1.el9_9.s390x
```

Legacy compatibility:

- Pre-flavor manifests and IDs use 4-element identity
  `(distro, release, stream, arch)` and an old canonical ID without the flavor
  field: `<distro>-<release>-<stream>-<arch>-<version_token>`. On load, old
  4-element identities and manifests without a flavor normalize in memory to
  flavor `generic` (they are not rewritten). When a new canonical ID is
  computed for an existing legacy manifest, the old canonical ID is preserved
  in `legacy_ids`.
- Old Debian cached IDs/canonical aliases such as `bookworm-6.1.0-50`,
  `trixie-6.12.117+deb13`, `trixie-backports-7.3.4+deb13`, `experimental-7.4`
  remain accepted everywhere a kernel ID is accepted (`fetch --id`, `build`,
  `test`, `run`, `shell`, `qga`, `stop`, `pin`, `unpin`, `prune`/`clean`
  filters via manifests). Old pre-flavor canonical IDs such as
  `debian-trixie-default-amd64-6.12.117+deb13`,
  `ubuntu-24.04-ga-amd64-6.8.0-163-generic`,
  `fedora-44-default-amd64-7.3.11-200.fc44.x86_64`, or
  `almalinux-9-default-amd64-5.14.0-741.38.1.el9_9.x86_64` also resolve as
  legacy aliases for the generic flavor.
- Existing physical kernel directories and `build/`, `logs/`, `userland/`
  trees are never renamed or recreated by alias resolution; manifest loading
  normalizes old manifests in memory (`distro`, `arch`, inferred
  release/stream, flavor `generic`, new `canonical_id`, `legacy_ids`) without
  rewriting files. Exact physical directory names take precedence; an
  ambiguous alias fails with an explicit error listing matches. Building/testing
  a new canonical ID finds existing `build/<legacy-id>/<label>/` trees.
- Custom kernels (`custom-*`, suite `custom`) have no distro metadata and no
  canonical distro identity; they normalize as custom identities, keep their
  original paths/ID, remain buildable and bootable, and are never auto-pruned
  by distro refresh/prune logic.
- When a newer version is fetched for an identity that has an older extraction
  (including a legacy Debian directory), the new canonical directory is
  installed and the older extraction directory for the same five-field
  identity is removed after success; its `build/`, `logs/`, `userland/` and
  custom kernels are preserved. Pinned older extractions coexist.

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

Recipe JSON manifests cannot carry comments; the repository and its recipes
are GPL-2.0-or-later (see `LICENSE`/`CONTRIBUTING.md`), and example/hook source
files carry SPDX headers. `docs/recipe-authoring.md` is a short walkthrough
using `example-kbuild`; `README.md` below is the canonical schema/ABI/checklist
reference.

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
9. Add fixture tests and docs for new behavior; run `make check` (the full
   unittest suite plus `recipe validate`). The shipped `example-kbuild` recipe
   is the minimal template.

## CLI

Set `K=~/workspace/vm/kernel-harness/kernel-harness.py` in the examples.

### List and fetch

```sh
# Show available kernels (24h index caches are reused unless --refresh);
# list enumerates every published flavor by default
$K list --suite trixie --suite trixie-backports --arch amd64
$K list --distro ubuntu --release 24.04 --arch amd64
$K list --distro ubuntu --release 24.04 --arch amd64 --flavor lowlatency
$K list --distro ubuntu --release 26.10 --stream ga --arch amd64 --flavor rt
$K list --distro fedora --release 44 --arch amd64 --flavor generic --grep '7\.3\.11'
$K list --distro almalinux --release 9 --arch amd64 --flavor rt
$K list --distro rocky --release 8 --arch arm64
$K list --distro ubuntu --release noble --stream hwe --arch amd64 --refresh
$K list --distro debian --release trixie --arch amd64 --flavor rt \
  --flavor cloud

# Fetch the newest kernel for an identity (filters are repeatable; arch default
# amd64; flavor defaults to generic)
$K fetch --distro debian --release trixie --arch amd64
$K fetch --distro debian --release trixie --arch amd64 --flavor rt
$K fetch --distro debian --release trixie --arch arm64 --flavor 16k
$K fetch --distro ubuntu --release 24.04 --stream ga --arch amd64 --latest
$K fetch --distro ubuntu --release 24.04 --stream ga --arch amd64 --flavor lowlatency
$K fetch --distro ubuntu --release 24.04 --stream ga --arch amd64 --flavor unsigned
$K fetch --distro ubuntu --release 26.10 --stream ga --arch amd64 --flavor rt
$K fetch --distro ubuntu --release noble --stream hwe --arch amd64
$K fetch --distro fedora --release 44 --arch amd64
$K fetch --distro fedora --release 44 --arch amd64 --flavor debug
$K fetch --distro almalinux --release 9 --arch amd64
$K fetch --distro almalinux --release 9 --arch amd64 --flavor rt
$K fetch --distro rocky --release 9 --arch amd64

# Legacy Debian compatibility and pre-flavor canonical aliases
$K fetch --suite experimental --latest
$K fetch --suite trixie --arch amd64 --latest
$K fetch --id ubuntu-24.04-ga-amd64-6.8.0-163-generic

# Pin an exact canonical or legacy ID (offline reuse when already extracted)
$K fetch --id bookworm-6.1.0-50
$K fetch --id debian-trixie-default-generic-amd64-6.12.117+deb13
$K fetch --id ubuntu-24.04-ga-generic-arm64-6.8.0-163-generic
$K fetch --id debian-trixie-default-rt-amd64-6.12.117+deb13-rt

# Re-verify/re-extract atomically; refresh metadata; retain package files
$K fetch --id debian-trixie-default-generic-amd64-6.12.117+deb13 --force
$K fetch --distro fedora --release 44 --arch amd64 --refresh
$K fetch --distro ubuntu --release 24.04 --stream ga --arch amd64 --keep-debs
$K fetch --distro ubuntu --release 24.04 --stream ga --arch amd64 --keep-packages

# Pin on successful fetch/reuse (optional --pin-reason recorded in .pinned)
$K fetch --id debian-trixie-default-generic-amd64-6.12.117+deb13 --pin \
  --pin-reason keep-for-regression
$K pin trixie-6.12.117+deb13 --reason old-version
$K unpin trixie-6.12.117+deb13
```

`list` columns are `ID`, `LEGACY`, `VERSION`, `ARCH`, `FLAVOR`, `DISTRO`,
`RELEASE`, `STREAM`, `IMAGE`, `SIZE`, `PIN`; `PIN` is `yes` when a matching
extracted kernel directory is pinned (canonical, legacy or matching alias) and
`-` otherwise. `list` enumerates all published supported flavors by default
rather than excluding non-generic families; `--flavor` is a repeatable filter
accepting flavor aliases (for example `rt` matches Ubuntu `realtime` and
Debian `rt`; `debug` for Debian reports only debuginfo packages and fails with
an explicit message). Debian lists available suffixes (canonical IDs plus
legacy aliases, per flavor); Ubuntu lists newest per stream and flavor;
Fedora/RHEL-family indexes retain all kernel versions so historical versions
can be listed and pinned with `--id` (output can be long for large RPM
repositories). Filters: `--distro`, `--release` (numeric/codename aliases for
Ubuntu), `--stream`, `--arch`, `--flavor`, `--suite` (Debian compatibility),
`--grep` (regex over ID/fields). An explicit unavailable flavor fails with an
actionable error; when `list` spans streams and a flavor is published in some
but not all, published rows are shown and skipped streams are warned.

`fetch` resolves the newest published candidate for the selected identity
(flavor defaults to `generic`), or pins an exact `--id`; `--latest` and
`--name` remain accepted for compatibility. `--pin` writes the pin marker
whether the extraction was newly fetched or reused; `--pin-reason TEXT` stores
an optional reason. `--keep-debs` and its documented alias `--keep-packages`
retain downloaded package files (DEBs/RPMs) in
`cache/pkgs/<distro>/<release>/<arch>/`; without either flag, files are removed
after successful extraction. Without a resolvable target it fails with an
actionable error; unavailable flavors, stacks without headers/modules, and
debuginfo-only packages fail explicitly. Only kernel image, headers/common
headers/kbuild/devel, and small base/meta packages are downloaded for a fetch
(module packages are metadata-only until boot closure needs them).
Size examples observed: Debian trixie amd64 generic 119 MiB, RT 117 MiB, cloud
48 MiB; Ubuntu 24.04 GA lowlatency 32 MiB, unsigned 31 MiB; Ubuntu 26.10 GA
realtime 34 MiB; Fedora 44 amd64 generic 81 MiB, debug 63 MiB; AlmaLinux 9
amd64 generic/RT 38/37 MiB; RockyLinux 9 amd64 38 MiB.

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
$K build debian-trixie-default-generic-amd64-6.12.117+deb13 --label patched --worktree-diff

# Baseline at upstream ref
$K build ubuntu-24.04-ga-generic-amd64-6.8.0-163-generic --label base --ref openzfs/master

# Specific branch/ref with faster no-debug build
$K build fedora-44-default-generic-amd64-7.3.11-200.fc44.x86_64 \
  --label cpu-isolation --ref cpu-isolation --no-debug --jobs 6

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
- Cross builds select the per-arch triplets/prefixes (`aarch64-linux-gnu-`,
  `riscv64-linux-gnu-`, `powerpc64le-linux-gnu-`, `s390x-linux-gnu-`,
  `arm-linux-gnueabihf-`, `i686-linux-gnu-`; exact missing command/package
  lists are reported before touching the kernel). Target-arch prebuilt kbuild
  tools are never executed; they are rebuilt on the host when sources exist
  (including `recordmcount` and `gendwarfksyms` with host libdw/libelf/zlib),
  and `scripts/mod/elfconfig.h` is refreshed for the host class/endianness.
  When sources are absent, a precise package-gap error is reported: Debian
  `linux-kbuild-*` ships prebuilt target-arch tools without kbuild sources, so
  Debian non-amd64 module cross-builds (including arm64, riscv64, ppc64le,
  s390x, armhf and i386) report this gap. Ubuntu/RHEL-family headers ship the
  sources and build modules after host-tool rebuilds (with the ppc64le GCC 12
  patchable-entry workaround described below).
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
$K prune --unpublished --flavor rt --dry-run
$K prune --unpublished --include-pinned
```

`prune` removes:

- stale `cache/tmp` entries and `.part`/atomic temporary files older than
  `--stale-age` seconds (default `21600` = 6 h), skipping entries whose encoded
  PID is still alive;
- expired or corrupt normalized index files, and expired/corrupt raw metadata
  and discovery caches under `cache/index`/`cache/meta`;
- older or duplicate extracted kernels for the same five-field identity
  (keeping the newest by distro version ordering and preferring canonical
  directories for equal versions), skipping pinned extractions unless
  `--include-pinned` is given.

`prune --unpublished` adds identity-based removal: it groups selected extracted
kernels by five-field identity `(distro, release, stream, flavor, arch)`
filtered by `--distro`, `--release`, `--stream`, `--flavor`, `--arch` (legacy
manifests without a flavor normalize to `generic`), loads the current index for
each identity using the adapters and normal 24 h TTL (or `--refresh` to bypass
TTL), computes the published candidates, and removes unpinned, non-custom
extractions whose identity/canonical ID/suffix/kernel release is no longer
published. Different flavors of the same version/arch are distinct identities
(not duplicates), and duplicate prune groups by the same five-field identity.
It reports every removal and every skipped source/kernel. **Safety:** a source
whose index cannot be loaded (network error, missing/corrupt cache, offline
with no cached index, unavailable release/stream) is reported as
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
$K shell debian-trixie-default-generic-amd64-6.12.117+deb13 --label patched

# Detached guest with SSH key-only root login and auto-selected loopback port
$K shell ubuntu-24.04-ga-generic-amd64-6.8.0-163-generic --label patched --detach --timeout 90
# prints the exact ssh command, serial log, qga socket, and stop command
SSH="ssh -i ~/workspace/vm/kernel-harness/data/cache/ssh/id_ed25519 -p PORT \
  -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null root@127.0.0.1"
$SSH 'uname -r; echo hi > /mnt/host/from-guest'

# Run a command/script in the guest, capture output, propagate rc, poweroff
$K run fedora-44-default-generic-amd64-7.3.11-200.fc44.x86_64 --label example \
  --cmd 'uname -r; echo HB_RUN_OK'
$K run almalinux-9-default-generic-amd64-5.14.0-741.38.1.el9_9.x86_64 --label example \
  --cmd 'uname -r; echo HB_RUN_OK'    # 9p unavailable warning; embedded cmd works

# Drive the guest agent QMP socket of a running detached guest (amd64)
$K qga ubuntu-24.04-ga-generic-amd64-6.8.0-163-generic exec --cmd 'uname -r; id'
$K qga ubuntu-24.04-ga-generic-amd64-6.8.0-163-generic put ./local.txt /tmp/remote.txt
$K qga ubuntu-24.04-ga-generic-amd64-6.8.0-163-generic get /tmp/remote.txt ./fetched.txt

# Quit and clean sockets/state
$K stop ubuntu-24.04-ga-generic-amd64-6.8.0-163-generic
```

Shared `test`/`run`/`shell` options: `--recipe`, `--label`, `--cpus` (default
4), `--memory` (default 1024 MB), `--timeout`, `--guest-module` (repeatable),
`--loglevel` (default 3), `--append` (repeatable), `--numa N`. `test` adds
`--bind VALUE`, `--mode MODE`, `--isolate`, `--expect pass|fail`, where modes,
bind choices, defaults and kernel-config requirements are declared by the
recipe's `test` section (OpenZFS declares `--mode isolcpus|nohz_full|none` and
`--bind 0|1`). `run`/`shell` add `--userland`/`--share`; `run` requires `--cmd`;
`shell` adds `--detach` and `--ssh-port`. Per-arch timeout defaults: amd64
test/run/shell 60/120/60 s; i386 180/300/180 s; arm64/riscv64/ppc64le/s390x/
armhf TCG 300/480/300 s; `--timeout` overrides for slow TCG hosts.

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
  device nodes (`/dev/console`, `/dev/null`, `/dev/ptmx`, plus the arch tty:
  `/dev/ttyS0` on amd64/riscv64/s390x/i386, `/dev/ttyAMA0` on arm64/armhf,
  `/dev/hvc0` on ppc64le; rootfs profile-driven for all canonical arches);
- static dropbear (built from upstream tarball with `--enable-static
  --disable-zlib`; host keys generated per boot with `-R`, key-only root login
  via `/root/.ssh/authorized_keys`). When the selected cross compiler cannot
  link `crypt()`, `localoptions.h` sets `DROPBEAR_SVR_PASSWORD_AUTH 0`, and the
  non-amd64 rcS omits the password-only `-s -g` dropbear options; amd64
  rcS/rootfs behavior is unchanged. Non-amd64 helpers live under
  `cache/<arch>/` (`busybox/`, `dropbear/`, `rootfs/`, stamps);
- qemu-guest-agent extracted from Debian `qemu-guest-agent` with its `ldd`
  closure (amd64 only; all non-amd64 QGA runtimes are deferred and reported
  unavailable);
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
- riscv64: `qemu-system-riscv64 -machine virt -accel tcg -cpu rv64 -bios
  <OpenSBI>`, console `ttyS0`; preflight checks the QEMU binary
  (`qemu-system-misc`) and OpenSBI firmware (`opensbi`).
- ppc64le: `qemu-system-ppc64 -machine pseries -accel tcg -cpu power9`,
  console `hvc0`; `power9` is required by RHEL-family 9/10 ppc64le kernels.
- s390x: `qemu-system-s390x -machine s390-ccw-virtio -accel tcg -cpu qemu`,
  console `ttyS0`; CCW virtio devices.
- armhf: `qemu-system-arm -machine virt -accel tcg -cpu cortex-a15`, console
  `ttyAMA0`.
- i386: `qemu-system-i386`; uses `-accel kvm -cpu host` on an amd64 host with
  `/dev/kvm`, otherwise `-accel tcg -cpu qemu32`; console `ttyS0`.
- Networking: `-netdev user,id=n0,restrict=on[,hostfwd=tcp:127.0.0.1:PORT-:22]`
  with `virtio-net-pci` (s390x: `virtio-net-ccw`); fixed slirp guest IP
  `10.0.2.15/24`, gateway `10.0.2.2`, `net.ifnames=0`; rcS also discovers the
  first non-loopback interface dynamically.
- 9p: `-virtfs local,path=SHARE,mount_tag=host,security_model=none,id=hostshare`
  on PCI arches (s390x: `-fsdev local,...` + `virtio-9p-ccw`) mounted at
  `/mnt/host` in `shell`/`cmd` modes. Default share is
  `userland/<label>/root` (legacy recipes) or
  `userland/<recipe>/<label>/root` (other recipes) if present and compatible
  with the guest architecture, else `<data-dir>/share`; override with
  `--share DIR` or `--userland LABEL`. An implicit userland export with a
  different architecture is skipped with a warning (the guest boots with the
  fallback share); explicitly passing an incompatible `--userland` fails
  clearly. When guest modules lack `9p` modules,
  the share device is omitted, a warning explains the limitation, and
  `run`/`test`/SSH `shell` continue to work (verified on Alma/Rocky ppc64le/
  s390x where kernel packages omit 9p).
- Guest agent: `virtio-serial-pci` + `virtserialport,name=org.qemu.guest_agent.0`
  backed by a host Unix socket. rcS maps devtmpfs `/dev/vportXpY` to
  `/dev/virtio-ports/org.qemu.guest_agent.0` and starts `qemu-ga`. The Python
  `qga` command speaks QMP `guest-exec`/`guest-exec-status` and
  `guest-file-open/read/write/close` over that socket. Detached state lives in
  `run/<kernel>.json`; `stop` sends QMP `quit`, escalates to SIGTERM/SIGKILL if
  needed, and removes sockets/state. On non-amd64 arches, `qga` reports an
  explicit unavailable error when state records `qga_available: false`.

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
- Module package versions must match the installed kernel extraction's
  package version/EVR: Debian split-package module packages (`linux-modules-*`)
  are resolved to the kernel package version (including older versions retained
  in the cached index), Ubuntu `linux-modules-*`/`linux-modules-extra-*` must
  match the image package version, and Fedora/RHEL-family module packages are
  selected by exact kernel-core EVR. If only a mismatched version is available,
  boot-module resolution fails with the kernel ID/release, expected module
  package/version and available versions instead of packing mismatched modules.
- Boot cache manifests record format 3 (arch, kernel, `kernel_version`,
  `kernel_canonical_id`, `kernel_identity`, release, sources, source packages,
  requested/requested_missing modules, modules, dependencies, builtin/missing
  modules, `9p_available`/`9p_missing`). Existing Debian format-2 caches remain
  reusable for the default module set; format-3 cache reuse validates the
  requested set, arch, kernel identity/package version, recorded source package
  names/versions/checksums against the current kernel manifest, and
  `modules.dep`. A stale boot-module cache is rebuilt, or fails clearly when no
  matching module package is available.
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
$K run ubuntu-24.04-ga-generic-amd64-6.8.0-163-generic --label patched --userland patched --cmd '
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
an amd64 export with a non-amd64 guest is skipped with a warning unless
selected explicitly (explicit `--userland` mismatch is rejected; all non-amd64
userland cross-exports are deferred); an explicit `--share <dir>` can still be
passed.

## Cache, refresh, replacement, prune and locking semantics

- **TTL:** normalized indexes and metadata/discovery caches have a 24-hour TTL.
  Fresh caches avoid network access for `list`/`fetch`; expired caches refetch.
  Existing legacy Debian `cache/index/<suite>.json` is read for fresh amd64
  compatibility and rewritten on legacy refresh; non-amd64 arches and other
  distros use `cache/index/<distro>/<release>/<arch>/<stream>.json`. Corrupt normalized
  indexes are ignored with a warning and rebuilt.
- **`--refresh`:** bypasses TTL and forces metadata/index fetch for all sources;
  per-invocation refresh memoization prevents duplicate fetches within one CLI
  command. Independent of `--force` and composable.
- **Reuse:** if the newest candidate matches an extracted kernel for the same
  five-field identity (distro, release, stream, flavor, arch) on kernel
  release/version, selected package versions and SHA256/SHA512 checksums,
  required artifacts and module metadata, fetch prints
  `already fetched: <dir>` and performs no download, extraction or inode change.
  Explicit `--id` reuse works offline; legacy Debian physical directories and
  custom kernels participate. Same version with changed package checksums is
  not falsely reused and triggers replacement. Boot-module caches similarly
  validate their recorded source package versions against the current kernel
  manifest and are rebuilt when stale.
- **Atomic replacement:** newer version downloads/verifies packages into temp
  staging, extracts into a temporary tree on the same filesystem, normalizes and
  validates all artifacts, writes the manifest, and installs atomically under
  the per-identity lock (which includes the flavor). Old same-identity
  extractions (including legacy Debian IDs and duplicate physical aliases) are
  moved aside and removed only after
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
  `distro_arch`, `identity` (five-element list
  `[distro, release, stream, flavor, arch]`; legacy 4-element lists are
  normalized in memory to flavor `generic`), `canonical_id` (new five-field
  ID), `legacy_ids` (old pre-flavor canonical ID, old physical directory name,
  and old flavorless aliases).
- **Kernel:** `version` (package version/EVR), `kernel_release`, `flavor`
  (explicit flavor name, default `generic`; no longer overloaded with the
  package suffix), `suffix`, `suite` (Debian compatibility), plus
  distro-specific variants such as Ubuntu signing/series or RHEL-family
  `package_variant`, `modules_in_core`, `module_compression`,
  `module_package_roles`.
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
- **Build/userland manifests:** recipe build manifests record `kernel_id`,
  `canonical_id`, five-element `identity`, explicit `flavor`, `arch` and
  `kernel_release`; recipe userland manifests record `identity: null` and
  `flavor: null` (kernel-independent) alongside recipe metadata.
- **Boot modules:** separate `kernels/<id>/boot-modules/manifest.json` with
  format 2 (legacy Debian) or format 3 (current: arch, kernel,
  `kernel_version`/`kernel_canonical_id`/`kernel_identity`, release, source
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
- `objtool` handling is arch-aware through `KBUILD_SRCARCH` (`amd64`/`i386` ->
  x86, `arm64` -> arm64, `armhf` -> arm, `riscv64` -> riscv, `ppc64le` ->
  powerpc, `s390x` -> s390); wrong-arch ELF or glibc/execution failures disable
  `CONFIG_OBJTOOL` and `CONFIG_STACK_VALIDATION` without executing the tool,
  and results are recorded.
  BTF handling respects `CONFIG_DEBUG_INFO_BTF_MODULES=y`; when host `pahole` is
  older, only the exact packaged `vmlinux` is hidden as `vmlinux.no-btf`
  (never `vmlinux.h`), and notes record the reason.
- Cross-toolchain selection/preflight uses the per-arch triplets and prefixes:
  `aarch64-linux-gnu-` (arm64), `riscv64-linux-gnu-` (riscv64),
  `powerpc64le-linux-gnu-` (ppc64le), `s390x-linux-gnu-` (s390x),
  `arm-linux-gnueabihf-` (armhf), and `i686-linux-gnu-` (i386), mapping
  `ARCH`/`CROSS_COMPILE` to kbuild `arm64`/`riscv`/`powerpc`/`s390`/`arm`/
  `x86`. Missing commands fail before touching the kernel with exact command
  names and Debian/Ubuntu package hints (`gcc-<arch>-linux-gnu`,
  `binutils-<arch>-linux-gnu`, `libc6-dev-<arch>-cross`,
  `linux-libc-dev-<arch>-cross`, plus versioned `gcc-<major>-...` and
  `libgcc-<major>-dev-...-cross` hints). No package manager is invoked.
- Cross builds pass toolchain/host overrides through `MAKEFLAGS` command-line
  assignments (`CC`, `LD`, `AS`, `AR`, `OBJCOPY`, `OBJDUMP`, `NM`, `STRIP`,
  `READELF`, host tool variables, `ARCH`, `CROSS_COMPILE`, and for ppc64le
  `KCFLAGS=-fpatchable-function-entry=0`) rather than `-e`; this overrides
  versioned compilers hardcoded in Ubuntu header Makefiles without changing
  make's implicit-rule behavior. On ppc64le with GCC 12 the ftrace patchable
  NOPs are emitted before the TOC setup prologue and break large-model module
  entry; disabling patchable function entries keeps modules loadable (kernels
  using recordmcount or other ftrace mechanisms are unaffected).
- `prepare_host_tools()` rebuilds required kbuild host tools from shipped
  sources with host `gcc` (`fixdep`, `bin2c`, `conf`, `modpost`,
  `mk_elfconfig`, `genksyms`, `kallsyms`, `unifdef`, `recordmcount`, and
  `gendwarfksyms` with `-ldw -lelf -lz`), records ignored non-required target
  tools, and fails with tool/path/package-gap detail when sources are
  unavailable (Debian `linux-kbuild-*` ships prebuilt target-arch tools without
  kbuild sources, so all non-amd64 Debian cross-builds report the package gap).
  `scripts/mod/elfconfig.h` is refreshed from the target `empty.o` and the
  actual host ELF class/endianness before rebuilding `modpost` (required for
  big-endian s390x and 32-bit armhf/i386 headers); target architecture and
  host tool rebuilds are recorded in the build manifest.
- Toolchain/image validation maps ELF machine/endianness to canonical arches:
  `EM_X86_64` 62 -> amd64, `EM_AARCH64` 183 -> arm64, `EM_RISCV` 243 class64
  little-endian -> riscv64, `EM_PPC64` 21 little-endian -> ppc64le (big-endian
  rejected), `EM_S390` 22 big-endian -> s390x (little-endian rejected),
  `EM_ARM` 40 little-endian EABI5 -> armhf (old EABI/big-endian rejected), and
  `EM_386` 3 little-endian -> i386 (big-endian rejected).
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
Per-arch default timeouts are 60/120/60 s (amd64 test/run/shell), 180/300/180 s
(i386), and 300/480/300 s (arm64/riscv64/ppc64le/s390x/armhf TCG), with
`--timeout` overriding. Rootfs/rcS library paths, device nodes and console
selection are arch-aware; rootfs helpers live under `cache/<arch>/`
(`cache/arm64/`, `cache/riscv64/`, `cache/ppc64le/`, `cache/s390x/`,
`cache/armhf/`, `cache/i386/`) and omit QGA.

### Additional architecture profiles (riscv64, ppc64le, s390x, armhf, i386)

Image profiles (`ARCH_IMAGE_PROFILES`) and boot behavior:

| Arch | Allowed direct boot formats | QEMU profile | Rootfs console/tty | Notes |
|---|---|---|---|---|
| amd64 | direct original `vmlinuz` | `qemu-system-x86_64 -accel kvm -cpu host` | `ttyS0` | Unchanged behavior |
| arm64 | existing normalize path | `qemu-system-aarch64 -machine virt -accel tcg -cpu max` | `ttyAMA0` | Existing zboot/compressed/image normalization preserved |
| riscv64 | `pe-riscv64`, `elf-riscv64`, `riscv-image` | `qemu-system-riscv64 -machine virt -accel tcg -cpu rv64 -bios <OpenSBI>` | `ttyS0` | Preflight checks `qemu-system-riscv64` (`qemu-system-misc` hint) and OpenSBI firmware paths (package `opensbi`); QEMU 7.2 has no `-cpu max` |
| ppc64le | `elf-ppc64le` | `qemu-system-ppc64 -machine pseries -accel tcg -cpu power9` | `hvc0` | `power9` required for RHEL-family 9/10 kernels; POWER8 failed Alma 9 early with Program Exception; Debian/Ubuntu 6.x also boot with `power9` |
| s390x | `s390-image`, `elf-s390x` | `qemu-system-s390x -machine s390-ccw-virtio -accel tcg -cpu qemu` | `ttyS0` | CCW profile: `virtio-net-ccw`, `-fsdev`/`virtio-9p-ccw`; no QGA |
| armhf | `arm-zImage`, `arm-image`, `elf-armhf` | `qemu-system-arm -machine virt -accel tcg -cpu cortex-a15` | `ttyAMA0` | armhf Ubuntu/Debian `vmlinuz` starts with `MZ` but has zImage magic at `0x24`; detector checks zImage magic before generic EFI PE |
| i386 | `bzImage`, `elf-i386` | `qemu-system-i386 -accel kvm -cpu host` when host is amd64 with `/dev/kvm`, else `-accel tcg -cpu qemu32` | `ttyS0` | Boots Debian bookworm bzImage; KVM/TCG selected from host capability |

All non-amd64 images record `cache/boot-images/<safe>.json` metadata (source/
output hashes, detected format, normalization steps, normalized flag); outer
gzip/xz/zstd/bzip2 containers are decompressed for the direct profiles, while
raw/ELF/PE/zImage/bzImage payloads are passed to QEMU unchanged. `arm-zImage`
detection precedes the `MZ`/EFI branches so real armhf Ubuntu/Debian kernels
are not misclassified as `efi-pe`. Existing amd64 `vmlinuz` handling and arm64
normalization behavior/metadata remain unchanged.

Non-amd64 base rootfs cache paths and device/console profile fields are
profile-driven (`triplet`, `lib_dirs`, `loader_name`, `loader_dir`,
`cache_subdir`, `console`, `tty_device`) for all seven canonical arches.
Busybox comes from Debian `busybox-static` selected for the guest arch; static
dropbear is cross-built per arch with key-only authentication when `crypt()` is
unavailable. QEMU guest-agent runtime and `qga` remain amd64-only (deferred and
explicitly reported unavailable on all other arches). `clean images --arch
<arch>` targets the matching per-arch cache directory (`cache/<arch>/...`);
shared `cache/boot-images` metadata and `cache/tool-libs` are treated as shared
derived caches (boot-images is removed when cleaning any non-amd64 arch or with
no arch filter, matching arm64 behavior).

Additional live-verification limitations: Ubuntu noble s390x OpenZFS `test
--mode isolcpus` reported thread masks `0-3` (FAIL) even though
`CONFIG_CPU_ISOLATION=y`; `--mode none` passed. OpenZFS ppc64le on Ubuntu 6.8
fails upstream modpost on GPL-only `cpu_feature_keys`; OpenZFS armhf fails
upstream on the 32-bit `ZFSCTL_INO_SNAPDIR` overflow. OpenZFS riscv64 (Ubuntu
7.0) and s390x (Ubuntu 6.8) build/load successfully. Debian-all non-amd64
module builds remain blocked by prebuilt-only kbuild tools; booting works.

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
- **Clean/pin/unpublished prune (stdlib fixture/temp tests):** 23 stdlib tests
  in `tests/test_kernel_harness.py` run with
  `PYTHONDONTWRITEBYTECODE=1 python3 -B -m unittest discover -s tests -v`
  (or `make test`) in temp data dirs:
  every `clean` scope dry-run/prompt/actual, filters/`--older-than`, custom and
  pinned behavior, `clean all` SSH-key/pin flag combinations, escaping-symlink
  and dangerous-root safety, active-guest/held-lock refusal, PID/lock-safe
  `clean temp`, `pin`/`unpin`/`fetch --pin`/`--keep-packages` alias and atomic
  marker preservation, pinned replacement/duplicate coexistence, and
  `prune --unpublished` online-cache/offline/stale-cache/missing/corrupt/
  unavailable/zero-candidate behavior. Real data inventory hash was unchanged
  by read-only fetch-reuse and manifest-path checks.
- **Recipes (stdlib fixture/temp tests):** 14 standard-library tests in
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
  --jobs 8`) built valid `spl.ko`/`zfs.ko` (then removed);
  a generic `example-kbuild` module built against bookworm, loaded in QEMU via
  `/test/modules.conf` (`loaded example_kbuild (example_kbuild.ko)`) and
  appeared in `/proc/modules`; all temp build/log outputs were removed.
- **Flavors and RT-first validation (live metadata + temp data dirs,
  2026-12-27):** `list` live metadata probes confirmed Debian `bookworm`/
  `bullseye`/`trixie` amd64 + `bookworm`/`trixie` arm64 flavors (generic,
  cloud, rt, unsigned, cloud-unsigned, rt-unsigned, arm64 16k/16k-unsigned;
  backports split packaging), Ubuntu 24.04/26.10 flavor sets, Fedora 44
  generic/debug plus explicit rt/uki-virt errors, and AlmaLinux 9 generic/
  debug/rt with auto-fetched RT repository (Alma arm64 RT absent). Explicit
  unavailable errors verified for Debian `debug` (debuginfo-only) and 16k on
  amd64, Ubuntu 24.04 `rt` (not published), Fedora `rt`/`uki-virt`, and Alma
  arm64 `rt`. **RT end-to-end first:** Debian trixie amd64 RT
  (`debian-trixie-default-rt-amd64-6.12.117+deb13-rt`) fetched, OpenZFS recipe
  built `spl.ko`/`zfs.ko`, `run --cmd` booted `6.12.117+deb13-rt-amd64` with
  `zfs`/`spl` in `/proc/modules` (`CONFIG_PREEMPT_RT=y` in config), rc=0;
  Ubuntu 26.10 amd64 realtime (`ubuntu-26.10-ga-realtime-amd64-7.3.0-10-realtime`)
  fetched/built/booted `7.3.0-10-realtime` with modules loaded, rc=0; AlmaLinux
  9 amd64 RT (`almalinux-9-default-rt-amd64-5.14.0-741.38.1.el9_9.x86_64+rt`)
  fetched/built/booted `5.14.0-741.38.1.el9_9.x86_64+rt` with modules loaded,
  rc=0 (expected missing-9p warning). Other live validations: Debian trixie
  cloud and Ubuntu 24.04 lowlatency fetched/built/booted with modules loaded;
  Ubuntu 24.04 unsigned fetched, OpenZFS built, booted `6.8.0-163-generic`
  with `zfs`/`spl` loaded; Debian trixie arm64 16k fetched (build blocked by
  the documented Debian arm64 kbuild source gap); Fedora 44 debug fetched and
  the generic `example-kbuild` built/booted/loaded, while the OpenZFS recipe
  failed at modpost on GPL-only/ASAN symbols because Fedora debug enables
  KASAN/LOCKDEP. All live fetches/builds/boots used temporary data directories;
  real `data/` kernels/build labels/userland/SSH keys were preserved. The full
  stdlib suite (`PYTHONDONTWRITEBYTECODE=1 python3 -B -m unittest discover -s
  tests -v`) ran 49 tests: 23 core + 14 recipe + 12 flavor tests, all OK.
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

- **Additional architectures (2026-12-27, temp data dirs; real
  `data/` unchanged):** default-list/alias/fixture tests plus live probes
  across Debian trixie/bookworm/trixie-backports, Ubuntu noble ports, Fedora
  44, AlmaLinux 8/9/10 and RockyLinux 9/10. Live fetch/build/boot results:
  **riscv64** Debian trixie `debian-trixie-default-generic-riscv64-6.12.117+deb13`
  fetched and booted (`riscv64`/`6.12.117+deb13-riscv64`, rc=0; module build
  blocked by Debian kbuild source gap), Ubuntu noble
  `ubuntu-24.04-ga-generic-riscv64-7.0.0-43-generic` fetched, OpenZFS
  `spl.ko`/`zfs.ko` built with host `gendwarfksyms` rebuild, booted with
  OpenSBI/`-cpu rv64`, modules loaded, SSH + 9p verified, and
  `test --recipe openzfs --cpus 4 --mode isolcpus --bind 0` ->
  `HB_RESULT PASS threads=12 bind=0 expect=0-1 check=exact`; **ppc64le**
  Debian trixie generic fetched/booted (no module build due Debian kbuild gap),
  Ubuntu noble generic `example-kbuild` built/booted/module loaded with SSH +
  9p and ppc64le patchable-entry workaround, AlmaLinux 9 ppc64le
  `almalinux-9-default-generic-ppc64le-5.14.0-741.38.1.el9_9.ppc64le`
  built/booted with `-cpu power9` + `example-kbuild` Live + SSH shell, Alma 10
  ppc64le fetched and manually booted, OpenZFS ppc64le reached link and failed
  upstream modpost on GPL-only `cpu_feature_keys`; **s390x** Debian trixie
  generic fetched/booted (no module build), Ubuntu noble generic built/booted
  with `elfconfig.h` refresh, module Live, SSH + 9p verified, OpenZFS
  `spl.ko`/`zfs.ko` built/loaded and `test --mode none` PASS (`isolcpus` test
  reported masks `0-3`, documented), RockyLinux 9 s390x
  `rocky-9-default-generic-s390x-5.14.0-741.38.1.el9_9.s390x` built/booted
  with module Live and missing-9p fallback warning; **armhf** Debian trixie RT
  `debian-trixie-default-rt-armhf-6.12.117+deb13-rt` fetched/booted
  (`armv7l`/`6.12.117+deb13-rt-armmp`, no module build due Debian kbuild gap),
  Ubuntu noble generic built (adding `recordmcount` host-tool rebuild) and
  booted with module Live + SSH/9p, OpenZFS armhf failed upstream 32-bit
  `ZFSCTL_INO_SNAPDIR` overflow warning-as-error; **i386** Debian bookworm
  `debian-bookworm-default-generic-i386-6.1.0-50` fetched/booted
  (`i686`/`6.1.0-50-686`) with SSH/9p verified, module build blocked by Debian
  kbuild source gap/no 32-bit host loader, Ubuntu i386 explicitly unsupported.
  Explicit unsupported errors verified for Ubuntu i386, Fedora riscv64/
  ppc64le/s390x/armhf/i386, Debian release/arch mismatches, Alma/Rocky
  riscv64/armhf/i386, Rocky 8 ppc64le/s390x missing repos; Alma/Rocky ppc64le/
  s390x list verified; host prerequisites (cross toolchains, QEMU packages,
  OpenSBI) present and never installed by the harness. The full stdlib suite ran 62 tests at that point (`test_kernel_harness.py` 23, `test_recipes.py`
  14, `test_flavors.py` 12, `test_arches.py` 13), all OK.
- **Repository hygiene and docs (2026-12-27):** added
  `tests/test_repo_hygiene.py` (7 stdlib tests) covering shipped recipe
  validation, expected CLI subcommands, `.gitignore` coverage, no tracked
  runtime data/secrets/personal home paths, SPDX GPL-2.0-or-later headers and
  documentation pointers. `make check` runs the full suite plus
  `recipe validate`; tracked-file scans found no secrets/personal paths, and
  `data/` plus `harness.local.json` remain ignored/untracked. Read-only cached
  reuse checks (`fetch --id`, `build`, `userland`) left the real `data/`
  inventory unchanged. Full stdlib suite now runs **69 tests**
  (`test_kernel_harness.py` 23, `test_recipes.py` 14, `test_flavors.py` 12,
  `test_arches.py` 13, `test_repo_hygiene.py` 7), all OK.

### Known limitations and deferred work

Explicit unsupported targets and deferred/optional future work:

- **Debian non-amd64 module cross-build** is blocked by Debian's
  prebuilt-only `linux-kbuild-*` packages, which ship target-arch tools without
  kbuild tool sources to rebuild host tools on amd64 (exact package-gap error;
  includes arm64). The same gap blocks module cross-builds for Debian
  riscv64/ppc64le/s390x/armhf/i386 on this amd64 host (verified exact errors
  listing missing `kallsyms`, `unifdef`, `fixdep`, `genksyms`, `recordmcount`,
  `kconfig/conf`, `modpost` sources); i386 additionally lacks a 32-bit host
  loader (`libc6:i386` absent). Acquisition, image format detection,
  moduleless QEMU boot and SSH/9p rootfs were validated for these arches.
  This is deferred/optional future work: use full kernel source, matching
  host-arch kbuild tools, or an arch host to build modules.
- **New architecture host/QEMU constraints:** ppc64le uses `-cpu power9`
  because RHEL-family 9/10 kernels fault on POWER8 in QEMU pseries; riscv64
  requires OpenSBI firmware (`opensbi`) and uses `-cpu rv64` (QEMU 7.2 lacks
  `-cpu max`); s390x requires CCW devices (`virtio-net-ccw`, `virtio-9p-ccw`)
  and no QGA; armhf uses `cortex-a15`; i386 uses KVM on amd64 hosts with
  `/dev/kvm`, otherwise TCG `qemu32`. Ubuntu s390x OpenZFS `test --mode
  isolcpus` reported thread masks `0-3` (FAIL) while `--mode none` passed;
  this reflects the tested kernel's isolation behavior, not a harness skip.
- **OpenZFS on new architectures:** Ubuntu noble riscv64 and s390x build and
  load `spl.ko`/`zfs.ko`; s390x `test --mode isolcpus` reports masks `0-3`
  (observed kernel isolation mismatch) while `--mode none` passes; Ubuntu
  noble ppc64le fails upstream at modpost on GPL-only `cpu_feature_keys`;
  Ubuntu noble armhf fails upstream on the 32-bit `ZFSCTL_INO_SNAPDIR`
  overflow warning-as-error; Debian non-amd64 cannot build modules on this
  amd64 host due the kbuild source gap; Ubuntu i386 is not published. The
  generic `example-kbuild` recipe is the portable module build fallback where
  OpenZFS fails.
- **AlmaLinux/RockyLinux ppc64le/s390x:** repositories publish generic/debug
  kernels; the optional RT repository responds but has no `kernel-rt-core` for
  ppc64le/s390x (explicit error); Rocky 8 ppc64le/s390x repositories are
  missing; Rocky 10 serves a riscv64 repository but riscv64 is intentionally
  not enabled for Alma/Rocky. These kernels do not ship 9p modules
  (or `CONFIG_NET_9P` is disabled); `/mnt/host` share is unavailable while
  embedded `run --cmd`, `test`, and SSH shell work.
- **Flavor validation coverage:** full fetch/build/boot was validated for
  Debian trixie amd64 RT, cloud, generic (cached) and arm64 16k fetch-only;
  Ubuntu 24.04 lowlatency, unsigned and 26.10 realtime; AlmaLinux 9 RT;
  Fedora 44 debug (generic example module only). Other published flavors
  (Ubuntu vendor/64k/edge/virtual/kvm, Fedora debug OpenZFS build, Debian
  arm64 RT/cloud/16k cross-build, Rocky RT live build) were verified at
  metadata discovery/package-resolution level only. Vendor flavors and
  architectures are verified only where this document states live results;
  live `list`/`fetch` should be run before relying on metadata-only entries.
  Debian `debug` is debuginfo-only and Fedora/RHEL `uki-virt` is not
  direct-bootable (both explicit errors).
- **Fedora/RHEL debug kernels and OpenZFS:** Fedora 44 debug enables
  `CONFIG_KASAN=y`/`CONFIG_LOCKDEP=y`/`CONFIG_DEBUG_LOCK_ALLOC=y`/
  `CONFIG_DEBUG_MUTEXES=y`; the non-GPL OpenZFS module build fails at modpost
  on GPL-only symbols (`mutex_lock_nested`, `lockdep_init_map_type`,
  `__init_work`, `mutex_lock_interruptible_nested`,
  `debug_lockdep_rcu_enabled`) and undefined `__asan_*` symbols. The generic
  `example-kbuild` module builds/boots/loads on the debug kernel. This is a
  kernel-config/OpenZFS licensing limitation, not a package-resolution failure.
- **AlmaLinux/RockyLinux RT:** RT packages live in a separate
  `<major>/RT/<repo_arch>/os` repository, fetched automatically when published.
  AlmaLinux 9 RT lacks 9p modules, so `/mnt/host` share is unavailable
  (embedded command/test modes still work). AlmaLinux arm64 has no RT
  repository; Rocky 8 arm64 has no RT repository. Configured RHEL repositories
  must include their RT repository URL for `--flavor rt`.
- **RHEL proper is subscription/config-gated:** live access is unverified; no
  credentials/subscription were used. Only the subscription-gated error path
  and a local `file://` repository fixture were validated.
- **Non-amd64 userland export and QGA are deferred:** `userland` is
  amd64-host-only (non-amd64 exports fail clearly), and `qga` reports an
  explicit unavailable error when state records `qga_available: false`.
  Additional flavors/arches (for example Rocky 10 riscv64, extra vendor
  kernels, Debian non-amd64 module cross-build) are deferred/optional work and
  are enabled only when explicitly implemented and documented; verify any
  advertised matrix with live `list`.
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
- **External test payload:** OpenZFS-specific test code/protocol stays outside
  the repository and is supplied via `--test-payload`,
  `KERNEL_HARNESS_TEST_PAYLOAD` or `test_payload` in `harness.local.json`; the
  core contains no OpenZFS identifiers or tests, and `example-kbuild` is the
  portable generic module recipe.
- **No host kernel module load, host pool, sudo or package install** is
  performed by the harness or validation.

## Example matrix loop

```sh
K=~/workspace/vm/kernel-harness/kernel-harness.py
for id in \
    debian-trixie-default-generic-amd64-6.12.117+deb13 \
    ubuntu-24.04-ga-generic-amd64-6.8.0-163-generic \
    fedora-44-default-generic-amd64-7.3.11-200.fc44.x86_64 \
    almalinux-9-default-generic-amd64-5.14.0-741.38.1.el9_9.x86_64 \
    rocky-9-default-generic-amd64-5.14.0-741.38.1.el9_9.x86_64; do
    $K fetch --id "$id"
    $K build "$id" --label patched --worktree-diff
    $K build "$id" --label base --ref openzfs/master
    for mode in isolcpus nohz_full; do
        $K test "$id" --label patched --mode "$mode" --bind 0
        $K test "$id" --label patched --mode "$mode" --bind 1
        $K test "$id" --label base --mode "$mode" --bind 1 --expect fail
    done
done

# Flavor examples (old pre-flavor IDs such as
# ubuntu-24.04-ga-amd64-6.8.0-163-generic still resolve as aliases)
for id in \
    debian-trixie-default-rt-amd64-6.12.117+deb13-rt \
    ubuntu-26.10-ga-realtime-amd64-7.3.0-10-realtime \
    almalinux-9-default-rt-amd64-5.14.0-741.38.1.el9_9.x86_64+rt; do
    $K build "$id" --label patched --worktree-diff
    $K test "$id" --label patched --mode isolcpus --bind 0
done
```

### Architecture examples

```sh
# RISC-V (Debian trixie boot; Ubuntu noble full OpenZFS workflow)
$K list --distro debian --release trixie --arch riscv64
$K fetch --distro debian --release trixie --arch riscv64 --latest
$K run debian-trixie-default-generic-riscv64-6.12.117+deb13 \
  --recipe example-kbuild --label riscv --cmd 'uname -m; uname -r'
$K fetch --distro ubuntu --release noble --stream ga --arch riscv64 \
  --flavor generic --latest
$K build ubuntu-24.04-ga-generic-riscv64-7.0.0-43-generic \
  --recipe example-kbuild --label riscv
$K test ubuntu-24.04-ga-generic-riscv64-7.0.0-43-generic \
  --recipe openzfs --label riscv-openzfs --mode isolcpus --bind 0

# ppc64le / s390x / armhf / i386 listings and builds
$K list --distro debian --release trixie --arch ppc64le --flavor 64k
$K list --distro ubuntu --release noble --arch s390x
$K list --distro debian --release trixie --arch armhf --flavor rt
$K list --distro debian --release bookworm --arch i386 --flavor pae
$K list --distro almalinux --release 9 --arch ppc64le
$K list --distro rocky --release 9 --arch s390x
# Explicit unsupported combinations fail clearly (no fallback):
$K list --distro ubuntu --arch i386
$K list --distro fedora --arch riscv64
$K list --distro debian --release trixie --arch i386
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
| `images` | Derived/cache images: `cache/{init,init.stamp,busybox,dropbear,qga,rootfs,rootfs.stamp}`, per-arch `cache/{arm64,riscv64,ppc64le,s390x,armhf,i386}/...` equivalents, `cache/boot-images/`, `cache/tool-libs/` | Never kernels/builds/indexes/meta/packages/SSH/locks; `--arch` accepts canonical names/aliases and selects that arch cache directory (`boot-images` is shared derived metadata and is removed when cleaning any non-amd64 arch or with no filter; shared `tool-libs` is removed only when no `--arch` filter is given); older-than uses each known path’s own mtime. |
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
  `--arch` accepts all canonical architectures and aliases (`rv64`, `ppc64el`,
  `armv7l`, `i686`, etc.) and invalid values fail clearly. Unsupported
  filter/scope combinations fail rather than silently
  ignoring the filter (for `clean all`, unsupported combinations skip that
  scope with a reported note).
- **`--flavor` (kernels/logs/builds):** matches the five-field identity/flavor
  using adapter flavor names and aliases (for example `rt` matches Ubuntu
  `realtime` and Debian `rt`); legacy manifests with a missing/empty flavor are
  treated as `generic`. Unknown/unsupported flavor names fail with the
  supported list rather than silently matching nothing.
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
