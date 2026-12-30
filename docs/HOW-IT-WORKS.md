# How it works, in pictures

What `kpatch-build` and `kernel/` do, step by step, with a diagram for
each step. This is the overview; the reasons and the details are in
[DESIGN.md](DESIGN.md), the options in the [README](../README.md).

[Українською](HOW-IT-WORKS.uk.md) · [The same as a web page](how-it-works.html)
(open the file in a browser; it draws the pictures itself and needs no
network).

The idea and the module format are Federico Angelilli's (FreeBSD GSoC
2026, [D59491](https://reviews.freebsd.org/D59491)). This repository is
an independent companion: the build tool, and `kernel/`, a kernel side
of its own for the same format.

## 1. The problem and the two halves

A running kernel has a bug in one function. Rebooting into a fixed
kernel costs downtime; a live patch replaces the function while the
kernel runs. Two things are needed for that:

```mermaid
flowchart LR
    diff["fix.patch<br/>an ordinary source diff"]
    tree["kernel sources<br/>at the commit of the running kernel"]
    objs["kernel build directory<br/>kernel.full and the objects"]
    tool(["kpatch-build<br/>on the build host"])
    ko["fix.ko<br/>a kernel module"]
    side(["kernel side<br/>in the running kernel"])
    run["patched kernel<br/>no reboot"]

    diff --> tool
    tree --> tool
    objs --> tool
    tool --> ko
    ko -->|kldload| side
    side -->|"sysctl kern.patch.fix.enable=1"| run
```

- **The build tool** (`kpatch-build`, Python, this repository) turns
  the diff into a kernel module that holds the new versions of the
  changed functions and records that say which old functions they
  replace.
- **The kernel side** loads the module, checks the records and
  redirects the old functions to the new ones. Three kernel sides can
  load the modules of this tool: the author's branch `gsoc-livepatch`,
  the code of D59491, and `kernel/` of this repository (`options
  LIVEPATCH` on a stock tree). Sections 5 to 9 describe `kernel/`.

## 2. From a diff to a module

`kpatch-build build` runs these steps. The source tree is put back as it
was, timestamps included, however the run ends.

```mermaid
flowchart TD
    A["1. Check the kernel<br/>build-id, compiler, kernel side"]
    B["2. Which objects does the patch reach,<br/>and how is each compiled?"]
    B1["meta files of a kernel<br/>built in meta mode"]
    B2["make -n on the patched tree"]
    C["3. Compile every such file twice<br/>patched and original, same command<br/>plus -ffunction-sections -fdata-sections"]
    D["4. Compare each pair of objects<br/>function by function"]
    E["5. Copy changed and new functions<br/>into one new object"]
    F["6. Write the records<br/>sets, functions, relocs"]
    G["7. Link fix.ko with bsd.kmod.mk<br/>and mark the references by position"]
    H["8. Read the module back<br/>and check it against kernel.full"]
    R["source tree restored"]

    A --> B
    B --> B1
    B --> B2
    B1 --> C
    B2 --> C
    C --> D --> E --> F --> G --> H
    C -.-> R
```

Step 2 has two sources. A kernel built with `WITH_META_MODE` keeps a
`.meta` file next to every object, with the exact compile command and
the files the compiler read; the tool reads those before it touches the
tree. Without them it applies the patch and asks `make -n` what is now
out of date. Both must give the same module. The modules built with the
kernel are handled in the same way (their objects lie under `modules/`
of the kernel's build directory).

After step 3 the original sources also prove that the tree is the one
the kernel was built from: compiled as the build compiled them, they
must give the code that is in the kernel. An update of the tree would
otherwise go into the patch with the fix.

## 3. What counts as a change

Each file is compiled twice with one function per section, so the two
objects can be compared function by function.

```mermaid
flowchart TD
    O["a pair of objects<br/>original and patched"]
    Dd{"static data or a linker set<br/>differs, and was not named?"}
    X["refused: the tool stops<br/>and names the symbol"]
    P["each function<br/>of the patched object"]
    Q{"same name in the<br/>original object?"}
    S{"same code and same<br/>references, after normalizing?"}
    N["new function<br/>goes into the patch"]
    U["unchanged<br/>stays in the kernel"]
    Cg["changed<br/>goes into the patch,<br/>replaces the old one"]

    O --> Dd
    Dd -- yes --> X
    Dd -- no --> P
    P --> Q
    Q -- no --> N
    Q -- yes --> S
    S -- yes --> U
    S -- no --> Cg
```

"Normalizing" means that a reference is compared by what it points to
(the name of a symbol, the text of a string, the bytes of a constant),
not by where that lies in the file: adding a string or a function
elsewhere does not make unrelated functions count as changed. A function
may differ only in a `__LINE__` number because lines moved above it: one
that calls `vn_lock()`, and on kernels with `WITNESS` or `INVARIANTS` one
that takes a lock or asserts something. Such functions are reported and
left out.

A live patch replaces code, not data. The tool refuses a patch that
changes static data, linker sets (`SYSINIT`, `MODULE`, a `SYSCTL` that is
there) or assembly sources, and names the symbol. There
are four exceptions. A constant that only functions of the file read
comes with the patch. Data that is named with `--change-data` (a table
of methods, a limit) gets its new values from the kernel when the patch
is enabled, and the old ones when it is disabled. A new `SYSCTL` goes
into the patch: the kernel registers it when the patch is loaded, and
takes it away with the patch. A new variable of `DPCPU_DEFINE()` or
`VNET_DEFINE()` does, too: every CPU, or every network stack, gets its own
when the patch is loaded.

## 4. How the new code finds the old kernel

A new function still calls functions and reads variables of the running
kernel. There are three kinds of such references:

```mermaid
flowchart LR
    NEW["new function<br/>in fix.ko"]
    G["global symbol<br/>e.g. printf, malloc"]
    ST["static symbol of the kernel<br/>local, the name may repeat"]
    MS["symbol of a kernel module<br/>e.g. in cc_dctcp.ko"]
    OWN["another function<br/>of the same patch"]

    L1["module linker,<br/>by name, as for any module"]
    L2["reloc record:<br/>name + object + position<br/>resolved by the kernel side"]
    L3["inside the module,<br/>ordinary relocation"]

    NEW --> G --> L1
    NEW --> ST --> L2
    NEW --> MS --> L2
    NEW --> OWN --> L3
```

A static symbol cannot be found by name alone: `kernel.full` may have
several with the same name. The tool records its **position**
(`sympos`): which of the symbols with that name, in symbol table order.
It counts the way the kernel counts. In the module such a reference is
an undefined symbol with a special section index (`SHN_FREEBSD_KPATCH`),
whose value is the number of its reloc record.

A changed function is called directly in the patch, but its *address*
is always that of the original, in the kernel: the kernel may keep it
(a callout, a handler) longer than the patch is there.

## 5. What is inside the module

A live patch is an ordinary `.ko`. The kernel side finds the records
through one global symbol, `kpatch_info`.

```mermaid
flowchart TD
    subgraph KO["fix.ko"]
        direction TB
        TEXT[".text<br/>the new functions, and hooks if the patch has any"]
        INFO[".kpatch.info<br/>format version, build-id of the kernel"]
        SETS[".kpatch.sets<br/>one per set: name, flags, hooks"]
        FUNCS[".kpatch.funcs<br/>new function, old name, object, position"]
        RELOCS[".kpatch.relocs<br/>symbols used by position"]
        OBJS[".kpatch.objs<br/>modules the patch changes, and their build<br/>kernel/ only"]
    end
    INFO --> SETS --> FUNCS
    INFO --> RELOCS
    FUNCS -->|"points to"| TEXT
    OBJS -.-> FUNCS
```

- A **set** is what is switched on and off as a whole:
  `kern.patch.<set>.enable`. A module usually has one.
- The **build-id** ties the module to one kernel build. Another build
  refuses it.
- `kpatch-build inspect fix.ko --kernel kernel.full` prints the records
  and resolves each one against the kernel image, as the kernel would.

## 6. Loading: checked before any of its code runs

`kldload fix.ko` goes through the ordinary module linker, which calls
the live-patching code at four points (`kernel/patches/link_elf_obj.c.diff`).

```mermaid
sequenceDiagram
    actor Admin
    participant L as module linker
    participant P as live-patching code
    participant K as running kernel

    Admin->>L: kldload fix.ko
    L->>P: prepare (local relocations done)
    P->>P: version, build-id, every pointer and name
    P->>K: resolve old functions and relocs by position
    L->>P: lookup, for each reference by position
    P-->>L: the address
    L->>P: finish (all relocations done)
    P->>P: each new function starts a function of the module, build the jumps
    Note over L,P: any failed check: kldload fails, no code of the module has run
    L-->>Admin: loaded
    P->>K: sysctls kern.patch.fix.* appear
    Note over K: nothing is redirected yet
```

Loading changes nothing in the kernel's behaviour. The set is there,
disabled.

## 7. Switching a set on

`sysctl kern.patch.fix.enable=1` is one synchronous step. The hard part
is not writing five bytes; it is knowing that no thread is in the middle
of the old function at that moment.

```mermaid
flowchart TD
    S["sysctl kern.patch.fix.enable=1"]
    H["pre_patch hook, if any<br/>may refuse"]
    A["read the kernel stacks of the threads<br/>that are off the CPUs, nothing stopped"]
    R["stop every other CPU<br/>smp_rendezvous, interrupts off"]
    SC["read the stacks of the threads<br/>that have run since then:<br/>return addresses and interrupted PCs"]
    Q{"is any thread inside<br/>an old function?"}
    W["write jmp to the new function<br/>at the entry of each old one"]
    REL["release the CPUs"]
    WAIT["release the CPUs, wait 100 ms"]
    T{"tried 20 times?"}
    OK["enabled<br/>post_patch hook"]
    BUSY["EBUSY<br/>the console names the thread and the function"]

    S --> H --> A --> R --> SC --> Q
    Q -- no --> W --> REL --> OK
    Q -- yes --> WAIT --> T
    T -- no --> A
    T -- yes --> BUSY
```

What the entry of a patched function looks like, before and after:

```mermaid
flowchart TB
    subgraph before["before"]
        direction LR
        C1["caller"] --> O1["old_function:<br/>push %rbp<br/>mov %rsp,%rbp<br/>..."]
    end
    subgraph after["after"]
        direction LR
        C2["caller"] --> O2["old_function:<br/>jmp new_function<br/>(5 bytes)"]
        O2 --> N2["new_function in fix.ko:<br/>the fixed code"]
        N2 -.->|"calls and data, as before"| K2["the rest of the kernel"]
    end
    before ~~~ after
```

Callers are not touched: they still call the old address, which now
jumps on. Any function of at least 5 bytes can be patched; no special
compiler flags are needed for `kernel/`.

Disabling is the same step in reverse: the saved bytes are written
back. Here the scan looks for threads inside **any** function of the
module, so that after `kldunload` nobody can return into freed memory.

### Thread by thread

A function that some thread is always asleep in never has that moment.
A patch built with `build --per-thread` does not wait for it: the entry
of the function gets a jump to a small piece of code in the patch
module, a *stub*, which asks one question of the thread that runs it.

```mermaid
flowchart LR
    C["caller"] --> E["old_function:<br/>jmp stub"]
    E --> S{"stub in fix.ko:<br/>is this thread marked?"}
    S -- "yes: it was inside<br/>when the switch began" --> O["the old code<br/>(its first instructions run in the stub)"]
    S -- "no" --> N["new_function"]
    K["kernel thread, once a second:<br/>scan the stacks of the threads<br/>that are off the CPUs"]
    K -.->|"a marked thread is outside<br/>the old code: clear its mark"| S
    K -.->|"nobody is marked:<br/>the entry becomes jmp new_function"| E
```

The write to `enable` returns at once. Every thread starts out marked,
and loses the mark as soon as a scan finds it outside the old code, for
most of them the first scan; a new thread is never marked. A thread
that sleeps in the old function finishes it there and moves afterwards,
so no thread sees old and new functions of one patch mixed.
`sysctl kern.patch.transition` shows who is left; writing the other
value to `enable` turns the switch round. The functions must start with
instructions that do the same wherever they run (99 of 100 do).

The scans stop the CPUs only for the threads that were on one, a
handful, and only when no other thread is in the way: while the switch
waits for a sleeper, nothing is stopped at all. On a kernel built with
`-fpatchable-function-entry=5` every function starts with one `nop`
that makes room for the jump; there every function can be switched
this way, and the switch starts without reading a stack or stopping
the CPUs: the jump goes in while they run, a breakpoint first, and a
CPU that meets the breakpoint goes where the jump leads (a disable
starts so on any kernel).

## 8. The life of a set

```mermaid
stateDiagram-v2
    direction LR
    state "not loaded" as Out
    state "loaded, disabled" as Loaded
    state "enabled" as Enabled
    Out --> Loaded: kldload fix.ko
    Loaded --> Enabled: enable=1
    Enabled --> Loaded: enable=0, or a cumulative set takes over
    Loaded --> Out: kldunload fix
```

Rolling back is `enable=0`, then `kldunload`. A switch that finds a
thread inside the code changes nothing and gives `EBUSY`; `kldunload` is
refused while a set of the module is enabled.

## 9. More than one patch

### Cumulative patches

Two fixes for the same function cannot both be enabled. A **cumulative**
patch (`build --replace`) holds every fix the kernel should have, built
against the original kernel. Enabling it takes the place of all enabled
sets in one stop of the CPUs: there is no moment with neither fix, or
with both. With `build --replace-set NAME` it takes the place of the
sets it names only.

```mermaid
sequenceDiagram
    participant A as set fix1 (enabled)
    participant B as set fix2, cumulative
    participant K as kernel text

    Note over A,K: foo() jumps to fix1's foo, bar() to fix1's bar
    B->>K: enable=1, one stop of all CPUs
    K-->>K: foo() now jumps to fix2's foo
    K-->>K: bar(), which fix2 does not change, gets its original bytes back
    A-->>A: disabled, can be unloaded
    Note over A,K: no instant in between
```

### Shadow variables

A fix that needs new per-object state cannot add a field to a structure
of a running kernel. The patch keeps the data beside the object instead:

```mermaid
flowchart LR
    OBJ["an existing object<br/>e.g. a struct socket"]
    KEY["key: address of the object<br/>+ an id the patch picks"]
    TAB["table in the kernel side"]
    DATA["the new data<br/>allocated by the patch"]

    OBJ --> KEY --> TAB --> DATA
```

`livepatch_shadow_get()`, `_alloc()`, `_get_or_alloc()`, `_free()`;
after `_follow()` the kernel frees the data when the object's memory
is freed, and `_within()` names that memory for an object inside it
(a member of a structure, an item of a per-CPU zone).
`kpatch-build hooks-template --shadow` writes an example.

When the fix is a diff that adds a field, nobody has to write this:
`build --keep-layout NAME` leaves the structure as it is, turns each use
of the new field into such a lookup, and the kernel frees the field with
the memory the object lies in. An object that is there begins with zeros
in it.

### Hooks

A set can have four optional callbacks: `pre_patch` and `pre_unpatch`
run before a switch and may refuse it; `post_patch` and `post_unpatch`
run after it with its result. `kpatch-build hooks-template` writes the
file.

They do not run when a cumulative patch takes the place of the set. What
they have done to the system can be named, with a version (`build --state
NAME=VERSION`): then only a patch that knows this state can take the
place, and its hooks ask in which version it is there.

## 10. Patching a kernel module

With `kernel/` a patch can change functions of a module (`cc_dctcp.ko`),
alone or together with functions of the kernel. The module does not
have to be loaded, and may come and go while the patch stays:

```mermaid
stateDiagram-v2
    direction LR
    [*] --> Waiting: patch loaded, module absent
    [*] --> Bound: patch loaded, module present
    Waiting --> Bound: kldload module
    Bound --> Waiting: kldunload module
    note right of Waiting
        records have no addresses
        kern.patch.SET.pending counts them
    end note
    note right of Bound
        functions of an enabled set
        are redirected
    end note
```

When the module is loaded, the kernel side binds the records before any
code of the module runs: it resolves the names in the module, applies
the patch's relocations against them once more, and writes the jumps of
every enabled set. Nobody is in the new code yet, so no CPU has to stop.

```mermaid
sequenceDiagram
    actor Admin
    participant L as module linker
    participant P as live-patching code
    participant M as cc_dctcp.ko

    Note over P: patch loaded and enabled, 1 function pending
    Admin->>L: kldload cc_dctcp
    L->>P: finish hook, relocations done, no code of the module has run
    P->>M: same build as the patch was made for?
    P->>M: resolve the functions and symbols by position
    P->>L: apply the patch's relocations again
    P->>M: write the jumps
    L->>M: now run its initialization
    Note over M: the first call already runs the patched function
```

The patch names the module and what identifies its build (the number of
its functions and a checksum of its code and data). Of a module and
a patch that do not fit, the one loaded second is refused. A patch can
have more callbacks for each module (`build --obj-coming`,
`--obj-going`): they run when its functions in that module come into
effect and when they go, whether it is the patch that is switched or
the module that is loaded or unloaded. One that runs before that
(`--obj-check`) can refuse it.

## 11. The commands

| Command | Does |
|---|---|
| `kpatch-build build` | the whole pipeline of section 2: a diff in, a `.ko` out |
| `kpatch-build kernel-info` | build-id, compiler and kernel side of a `kernel.full`; `--functions` counts what can be patched |
| `kpatch-build inspect` | prints a module's records and checks them against a kernel image |
| `kpatch-build hooks-template` | writes a C file with the callbacks, optionally with a shadow variable |
| `kpatch-build diff`, `extract`, `finalize` | single steps of the pipeline, for debugging |

On the machine that runs the kernel:

```sh
kldload /root/patches/fix_foo.ko
sysctl kern.patch.fix_foo.enable=1
sysctl kern.patch.trampolines        # what is redirected where
sysctl kern.patch.fix_foo.enable=0   # roll back
kldunload fix_foo
```

## 12. How it is tested

```mermaid
flowchart TD
    U["unit tests<br/>synthetic kernel, real compiler,<br/>upstream buildpatch(8) as reference"]
    F["fuzz tests<br/>damaged objects, images, modules,<br/>diffs, meta files; C code of kernel/<br/>on random input, under sanitizers"]
    V["VM tests, QEMU<br/>real kernels: MINI, DEBUG, GENERIC"]
    VF["VM fuzz<br/>2700 damaged modules given to kldload"]
    CI["CI on every push<br/>unit and fuzz tests"]

    U --> CI
    F --> CI
    V --> LOG["results in UPSTREAM.md"]
    VF --> LOG
```

- A damaged input must end in one of the tool's own error messages,
  never in a traceback.
- C code of `kernel/` (the shadow variables, the test for left-over
  return addresses) is compiled on the host with AddressSanitizer and
  runs on random input against a model of what it must do.
- The VM scripts load real patches into real kernels: switching under
  load, a thread asleep inside the patched function, cumulative
  patches, shadow variables, modules that come and go, a patch loaded
  by the boot loader.
- No damaged module may panic the kernel, stay loaded or leak memory.

## 13. What it cannot do

- Change a structure's layout (the tool compares the structures of both
  builds and refuses the patch; new fields can be kept beside the
  objects: `--keep-layout`, shadow variables), or make static data larger
  (but a driver may get more methods), or change a value that the running
  kernel has changed since it started.
- Patch assembly sources, or what the build generates other files from.
- Patch a function that some thread never leaves: the switch gives
  `EBUSY` and names the thread, or, thread by thread, stays open until
  it is turned round (a thread whose sleep a signal could end can be
  woken: `kern.patch.transition_wake`).
- Other architectures than amd64 and, with less of it, arm64: there a
  switch thread by thread stops the CPUs for a moment when it starts.

The full list, with reasons, is in [DESIGN.md](DESIGN.md), section 6.
