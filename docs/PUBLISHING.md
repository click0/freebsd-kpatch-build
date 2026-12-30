# Live patches for published kernels

[Українською](PUBLISHING.uk.md)

For whoever builds kernels for other machines (a release, an appliance
image, a fleet) and wants to fix them later without a reboot. A live
patch fits one kernel, the one whose build it was made against; so every
kernel that is published needs its build kept, and every patch has to
say which kernel it is for. `kpatch-build` has a command for each half:

- `kpatch-build snapshot` keeps of a kernel build directory what a
  later `build` reads, in one archive, with a list of the sources the
  build read;
- `kpatch-build index` describes the patch modules that are published,
  signs the list, and picks those for one kernel.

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

- **Meta mode, best.** bmake then writes next to every object the
  command that made it and, with filemon(4), the files the command
  read. A later build takes the commands from there and needs neither
  the kernel's objects nor the timestamps of the sources. Without
  filemon (`-DNO_FILEMON`) the `.depend` files of the compiler name
  the headers, which is enough.
- **Without meta mode** the build directory can be kept too, from the
  `.depend` files the compiler writes next to every object (the
  kernel's build always asks for them): they name the sources and
  headers each object read. A later build has make print the
  commands (`make -n`, which finds none of the objects and prints all
  of them) and keeps those of the objects whose `.depend` files name
  a patched file. The commands are then made again from the makefiles
  of the tree, not read from the build, so `snapshot` lists those
  makefiles with the sources; and a patch to a file that the build
  makes other files from (`vnode_if.src`, a `.m` file of kobj) is
  refused, which meta mode can tell.
- **Fixed places.** The commands name the source tree and the build
  directory by their full paths. A patch can only be built with both
  where they were: build releases in `/usr/src` and `/usr/obj`, or in
  a jail or image that always has them in the same place.
- **The compiler** has to be the one that built the kernel, and
  `kernel.full` names it: `build` compiles an empty object with the
  compiler of the commands and refuses one whose `.comment` string is
  not the kernel's, another build of the same version included. Either
  take it along in the snapshot (`snapshot --compiler`, section 2), or
  keep the build host, or its image, as it was for as long as the
  kernel is patched. A kernel
  built after `buildworld` or `kernel-toolchain` was compiled by the
  compiler in the `tmp` directory next to the kernel's build directory
  (`/usr/obj/usr/src/amd64.amd64/tmp`, where `make buildenv` finds it):
  keep it. `make kernel-toolchain` of the same tree makes it again;
  `build` then tells whether it writes the kernel's string (not tried
  on a FreeBSD host).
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

For a kernel built without meta mode, run it where `build` will run,
in `make buildenv` of the tree: it asks make which makefiles it reads
(`make -V .MAKE.MAKEFILES`, in the build directory and in the source
directory of every module), and `--make` names another make, as for
`build`. The line it prints then ends with `(no meta files: the
commands will come from make, the objects that read a patch from the
.depend files)`.

```
kernel-GENERIC.tar.xz: kernel 47b4d7c4..., 5213 file(s), 310.2 MB (2104.7 MB left out), 4876 source file(s) listed
unpack: mkdir -p /usr/obj/usr/src/amd64.amd64/sys/GENERIC && tar -xf kernel-GENERIC.tar.xz -C /usr/obj/usr/src/amd64.amd64/sys/GENERIC
```

(The numbers above only show the form of the line.)

In the archive: `kernel.full` and `kernel`, the meta files (if any)
and `.depend` files, the makefiles `config(8)` wrote, what the build
generated (`opt_*.h`, `vnode_if.h`,
...), and the directories of the modules built with the kernel, whole
(`--no-modules` leaves them out, for patches of the kernel itself
only). Not in it: the kernel's own objects and the split debug files.

`--compiler` takes the compiler along, too: a host that is kept for
years gets another one with an update. Run it where the kernel was
built, in `make buildenv` of the tree if that is where its compiler is.
The archive then has a directory `kpb-compiler` with

- the compiler that the commands of the build name (without meta mode:
  that `make -V CC` names), the shared libraries it loads, and the
  headers that belong to it;
- a script under the compiler's name that starts it with these
  libraries.

`snapshot` starts the copy before it writes the archive, and refuses it
when it does not find its headers in the copy or does not write the
kernel's `.comment` string. It can take clang only (gcc is many programs
that find each other by fixed paths). The C library and the loader of
programs are not taken: they belong to the host, and a FreeBSD release
runs the programs of older ones. So the archive needs a host of the same
architecture that is not older than the one of the build. The linker,
`make` and `patch` are the host's as well.

First in the archive is `kpb-snapshot.json`, the manifest: the two
directories, the kernel's build-id, the revision of the sources when
the tree is a git checkout, where the commands come from (`"commands"`:
`"meta"`, format 1, or `"make"`, format 2), and the SHA-256 of every
source file the build read, with the makefiles of the tree when make
is to tell the commands; and that of every file of the compiler.
`snapshot` refuses

- a directory with neither meta files nor `.depend` files: keep such
  a directory whole, and the source tree with its timestamps, instead;
- a source that was changed after the object that read it was made,
  or a makefile changed after the kernel or its module was linked:
  the list would describe other files than the build read;
- without meta mode, a module whose objects make would put elsewhere
  than in its build directory, or whose source directory has no
  `Makefile` (`--no-modules` leaves the modules out).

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
  tar that keeps them`). FreeBSD's `tar` keeps them, and so does
  `bsdtar` of libarchive elsewhere: it is the same program;
- every source file of the list is there with the content the build
  read (`... is not the source tree this kernel was built from:
  sys/kern/kern_mib.c differs from what the build read; check out
  revision ...`);
- every file of the compiler, when the snapshot has it, is the one that
  was put there. `build` then uses this compiler and says so (`compiler
  of the snapshot: ...`), also for the `make` that builds the patch
  module. It runs a program out of the archive: take one only from
  where you would take a compiler. Without the directory `kpb-compiler`
  (`tar --exclude kpb-compiler`) the host's compiler is asked, and has to
  be the kernel's.

Then it takes the compile commands from the meta files; make is not
asked about the kernel (`--commands make` is refused there, since a
snapshot has no objects for make to compare). Of a kernel built
without meta mode (`"commands": "make"`) it takes them from `make -n`
and keeps those of the objects whose `.depend` files name a patched
file (`--commands meta` is refused there); an object without a
`.depend` file makes it refuse a patched file that is not the source
of a command, since nothing tells whether that object reads it. The
patch
module is the one the whole build directory would have given: the
tests build both and compare them byte for byte, and so did a run with
the 29 patches of the VM suite on a real kernel in meta mode, in a
directory `bsdtar` unpacked, and one on a real kernel built without it
(docs/UPSTREAM.md, 2026-12-20).

A cumulative patch (`--replace`, needs `kernel/`) is the convenient
kind to publish: each new one holds every fix so far and takes the
place of the ones before it in one switch, so a machine needs the
newest only.

## 4. Describe what is published: `index`

```sh
kpatch-build index -o patches.json --update --sign-key patches-key.pem \
    --base-url https://example.org/patches fix_2.ko
```

```
patches.json: 3 patch(es) for 2 kernel(s), signed: patches.json.sig
```

`patches.json` lists every module with its file name, size, SHA-256,
the build-id of its kernel, its sets (cumulative or not, what it
replaces, switched thread by thread or not) and the modules it changes.
`--update` keeps the entries the file already has, so one list can
serve every kernel that was published. Publish the list with the
modules, and `patches.json.sig` with it.

**The signature.** The kernel checks that a patch module is for its
build and that its records are sound, not where it came from; a patch
module is kernel code. So the list is signed, and it names every
module by its SHA-256: a machine that trusts the signature can trust
each file it fetches by the list. `--sign-key KEY` has openssl(1) sign
the bytes of the list (`openssl dgst -sha256 -sign KEY`, RSA or EC;
openssl asks on the terminal for the passphrase of a key that has
one); a key that cannot sign leaves the list as it was. A key pair,
once, on the machine that keeps the private key:

```sh
openssl genpkey -algorithm EC -pkeyopt ec_paramgen_curve:P-256 \
    -out patches-key.pem
openssl pkey -in patches-key.pem -pubout -out patches-pub.pem
```

`patches-pub.pem` goes to every machine the way its kernel came (in
the image, with the release), not with the list. A list written again
without `--sign-key` keeps no signature: `index` says so when an old
`patches.json.sig` is left next to it, which no longer fits.
`--signature FILE` names another place for the signature.

## 5. On a machine

```sh
fetch https://example.org/patches/patches.json \
    https://example.org/patches/patches.json.sig
kpatch-build index --select running --pubkey patches-pub.pem patches.json
```

```
fix_2.ko	9f2c...	fix_2	https://example.org/patches/fix_2.ko
```

`--pubkey` reads the list only when `patches.json.sig` is a signature
of it by the publisher's key; anything else ends with status 1 before
a line of the list is used:

```
kpatch-build: error: patches.json: patches.json.sig is not a signature of this list by the key patches-pub.pem (another key, or the list was changed)
```

The bytes that are checked are the bytes that are read (openssl is
given them on its standard input). Then one line for each patch of the
running kernel (`running` asks `sysctl kern.build_id`; a build-id can
be given instead): file, SHA-256, sets, URL. After fetching the files:

```sh
kpatch-build index --select running --pubkey patches-pub.pem \
    --verify . patches.json &&
    kldload ./fix_2.ko && sysctl kern.patch.fix_2.enable=1
```

How the patch comes back after a restart says [README.md](../README.md#usage).

`--verify DIR` compares the files in `DIR` with the list (size and
SHA-256) and ends with status 1 when one is missing or another file.
Without `--pubkey` the list is read unchecked, and `index` says so
when a signature lies next to it. `--pubkey` alone checks the list
and prints all of it.

The list is plain JSON; a machine without the tool reads it with
whatever it has, and checks it with the openssl of the base system:

```sh
openssl dgst -sha256 -verify patches-pub.pem \
    -signature patches.json.sig patches.json     # "Verified OK"
```

**The age of the list.** A signature does not say that the list is
the newest one: an older list, signed as well, could be served in its
place and leave out a later fix. So the list says when it was written
(`"issued"`, seconds since 1970, UTC; always later than the list it
was written over, even when the publisher's clock went back), and the
signature covers that too:

```sh
kpatch-build index --select running --pubkey patches-pub.pem \
    --seen /var/db/kpatch-build/patches.seen --max-age 30 patches.json
```

- `--seen FILE` keeps the time of the newest list taken so far, and
  refuses one written before it (`... before the list taken last (...):
  an old list served again?`); the first list taken starts the record.
- `--max-age DAYS` refuses a list written more than `DAYS` days ago.
  It needs the publisher to sign the list again within that time,
  with or without new patches (`index -o patches.json --update
  --sign-key KEY` and no module writes it again as it was, with a new
  time); in return a machine learns when the lists stop coming.

Both need `--pubkey`: without a checked signature the time a list
gives is worth nothing. A machine that never took the newest list
cannot know of it; only `--max-age` bounds how long it can be kept
from it.

## What this does not do

- No kernel is built, uploaded or signed by these commands, and they
  were not run in a `make release` or on a FreeBSD build host: the
  tests run them on the trees of the test suite and on kernels
  cross-built with and without meta mode (docs/UPSTREAM.md). The
  signatures were checked both ways between the host's openssl and
  that of FreeBSD 15.2 in the VM (docs/UPSTREAM.md, 2026-12-20).
- Only the list is signed, and it vouches for the modules by their
  SHA-256; the modules themselves carry no signature, and the kernel
  does not ask for one.
- Without meta mode, a patch to a file that is neither a C source nor
  a header and that no object reads by its `.depend` file (a file the
  build makes others from, a makefile) cannot be built from a
  snapshot.
- The source tree is not in the archive, and the compiler only with
  `--compiler`: not the linker, and nothing for a host of another
  architecture.
- Modules built outside the kernel build (`build --module-dir`) have
  directories of their own, which a snapshot does not reach.
- A snapshot is as large as `kernel.full` and the modules' directories
  make it; module objects are kept as they are, with their debug data.
