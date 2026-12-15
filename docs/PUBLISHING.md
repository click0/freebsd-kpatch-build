# Live patches for published kernels

For whoever builds kernels for other machines (a release, an appliance
image, a fleet) and wants to fix them later without a reboot. A live
patch fits one kernel, the one whose build it was made against; so every
kernel that is published needs its build kept, and every patch has to
say which kernel it is for. `kpatch-build` has a command for each half:

- `kpatch-build snapshot` keeps of a kernel build directory what a
  later `build` reads, in one archive, with a list of the sources the
  build read;
- `kpatch-build index` describes the patch modules that are published
  and picks those for one kernel.

Nothing here publishes anything: the commands write files, and where
those go (a release page, a web server, a package) is up to whoever
publishes the kernels.

Idea of FreeBSD kernel live patching: Federico Angelilli (GSoC 2026).
This is the companion tool's side of it; see the [README](../README.md).

## 1. Build the kernel so that it can be patched later

```sh
kldload filemon                      # optional, see below
cd /usr/src
make buildkernel KERNCONF=GENERIC WITH_META_MODE=yes
```

- **Meta mode.** bmake then writes next to every object the command
  that made it and, with filemon(4), the files the command read. A
  later build takes the commands from there and needs neither the
  kernel's objects nor the timestamps of the sources. Without
  filemon (`-DNO_FILEMON`) the `.depend` files of the compiler name
  the headers, which is enough.
- **Fixed places.** The commands name the source tree and the build
  directory by their full paths. A patch can only be built with both
  where they were: build releases in `/usr/src` and `/usr/obj`, or in
  a jail or image that always has them in the same place.
- **The compiler** is not in the snapshot. `build` compares the
  compiler it is given with the one the kernel names in `.comment` and
  refuses another version: keep the build host, or its image, as it
  was for as long as the kernel is patched.
- **The kernel side.** A kernel takes live patches only with a live
  patching subsystem in it: the author's (his branch; see the README
  for the option against shrink-wrapping), or the experimental
  reference implementation in `kernel/` of this repository (`options
  LIVEPATCH`).

## 2. Keep the build: `snapshot`

Right after the build, before the tree changes:

```sh
kpatch-build snapshot -s /usr/src \
    -d /usr/obj/usr/src/amd64.amd64/sys/GENERIC \
    -o kernel-GENERIC.tar.xz
```

```
kernel-GENERIC.tar.xz: kernel 47b4d7c4..., 5213 file(s), 310.2 MB (2104.7 MB left out), 4876 source file(s) listed
unpack: mkdir -p /usr/obj/usr/src/amd64.amd64/sys/GENERIC && tar -xf kernel-GENERIC.tar.xz -C /usr/obj/usr/src/amd64.amd64/sys/GENERIC
```

(The numbers above only show the form of the line.)

In the archive: `kernel.full` and `kernel`, the meta files and
`.depend` files, what the build generated (`opt_*.h`, `vnode_if.h`,
...), and the directories of the modules built with the kernel, whole
(`--no-modules` leaves them out, for patches of the kernel itself
only). Not in it: the kernel's own objects and the split debug files.

First in the archive is `kpb-snapshot.json`, the manifest: the two
directories, the kernel's build-id, the revision of the sources when
the tree is a git checkout, and the SHA-256 of every source file the
build read. `snapshot` refuses

- a directory that was not built in meta mode: keep such a directory
  whole, and the source tree with its timestamps, instead;
- a source that was changed after the object that read it was made:
  the list would describe other files than the build read.

Publish the archive next to the kernel, under a name that tells the
kernel: its build-id is what a machine reports with `sysctl -n
kern.build_id`, and what `kpatch-build kernel-info kernel.full` prints.

## 3. A fix: restore, build

```sh
git -C /usr/src checkout <revision of the manifest>
mkdir -p /usr/obj/usr/src/amd64.amd64/sys/GENERIC
tar -xf kernel-GENERIC.tar.xz -C /usr/obj/usr/src/amd64.amd64/sys/GENERIC
cd /usr/src && make buildenv
kpatch-build build -n fix_2 --replace fix.patch
```

`build` finds the manifest in the build directory and, before it
touches anything, checks that

- the directory is where the manifest says, and so is the source tree;
- `kernel.full` there has the build-id of the manifest;
- the symbolic links of the build directory are there (`machine`,
  `x86`, ...: most lead into the source tree, and the manifest lists
  them). A program that unpacks archives without such links leaves
  plain files in their place, and the compiler would then not find
  its headers (`... machine is not the symbolic link of the build
  (machine -> /usr/src/sys/amd64/include): unpack the snapshot with a
  tar that keeps them`);
- every source file of the list is there with the content the build
  read (`... is not the source tree this kernel was built from:
  sys/kern/kern_mib.c differs from what the build read; check out
  revision ...`).

Then it takes the compile commands from the meta files; make is not
asked about the kernel (`--commands make` is refused there, since a
snapshot has no objects for make to compare). The patch module is the
one the whole build directory would have given: the tests build both
and compare them byte for byte.

A cumulative patch (`--replace`, needs `kernel/`) is the convenient
kind to publish: each new one holds every fix so far and takes the
place of the ones before it in one switch, so a machine needs the
newest only.

## 4. Describe what is published: `index`

```sh
kpatch-build index -o patches.json --update \
    --base-url https://example.org/patches fix_2.ko
```

`patches.json` lists every module with its file name, size, SHA-256,
the build-id of its kernel, its sets (cumulative or not, what it
replaces, switched thread by thread or not) and the modules it changes.
`--update` keeps the entries the file already has, so one list can
serve every kernel that was published. Publish the list with the
modules.

## 5. On a machine

```sh
fetch https://example.org/patches/patches.json
kpatch-build index --select running patches.json
```

```
fix_2.ko	9f2c...	fix_2	https://example.org/patches/fix_2.ko
```

One line for each patch of the running kernel (`running` asks `sysctl
kern.build_id`; a build-id can be given instead): file, SHA-256, sets,
URL. After fetching the files:

```sh
kpatch-build index --select running --verify . patches.json &&
    kldload ./fix_2.ko && sysctl kern.patch.fix_2.enable=1
```

`--verify DIR` compares the files in `DIR` with the list (size and
SHA-256) and ends with status 1 when one is missing or another file.
The list is plain JSON; a machine without the tool can read it with
whatever it has.

**The list is a description, not a signature.** The kernel checks that
a patch module is for its build and that its records are sound, not
where it came from; a patch module is kernel code. Fetch the list over
a channel that is trusted, or sign it with the means the kernels
themselves are signed with.

## What this does not do

- No kernel is built, uploaded or signed by these commands, and they
  were not run in a `make release` or on a FreeBSD build host: the
  tests run them on the trees of the test suite and on a kernel
  cross-built in meta mode (docs/UPSTREAM.md).
- A kernel that was not built in meta mode has no snapshot; its whole
  build directory and source tree have to be kept as they are.
- The compiler and the source tree are not in the archive.
- Modules built outside the kernel build (`build --module-dir`) have
  directories of their own, which a snapshot does not reach.
- A snapshot is as large as `kernel.full` and the modules' directories
  make it; module objects are kept as they are, with their debug data.
