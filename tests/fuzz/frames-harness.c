/*
 * frames-harness.c — which functions make their frame before they call
 * (kpatch-build)
 *
 * test_fuzz_frames.py writes livepatch_framed() of
 * kernel/sys/kern/kern_livepatch.c and, of one of the two
 * livepatch_machdep.c, livepatch_md_step() with what it needs to
 * frames-body.c and compiles this file around them.  It reads functions,
 * each its size in four bytes and its code, and prints 1 or 0 for each.
 * The code of a function is a block of its own, as long as it is: with
 * AddressSanitizer a read outside it stops the run.
 *
 * Author: Vladyslav V. Prodan
 * Contact: github.com/click0
 * Version: 0.5.0
 * Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)
 */

#include <sys/queue.h>

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

typedef unsigned int u_int;
#define	MAX(a, b)	((a) > (b) ? (a) : (b))

/* What the functions ask about the rest of the kernel. */
struct livepatch_func {
	uintptr_t	old_addr, new_addr;
	uint8_t		insn[16], saved[16];
	size_t		len;
};
struct livepatch_set {
	struct livepatch_func *funcs;
	size_t		nfuncs;
};
struct livepatch_file {
	TAILQ_ENTRY(livepatch_file) link;
	struct livepatch_set *sets;
	size_t		nsets;
};
static TAILQ_HEAD(, livepatch_file) livepatch_files =
    TAILQ_HEAD_INITIALIZER(livepatch_files);
static bool	livepatch_code_ok(uintptr_t at, size_t len);
static uintptr_t livepatch_func_of(uintptr_t a, size_t *size);
uintptr_t	livepatch_md_plt(uintptr_t at);

#include "frames-body.c"

/*
 * Several functions that jump to each other: their code in one piece, and
 * of each where it starts, its size and what it is.
 */
#define	NFUNCS		16
#define	FUNC_UNKNOWN	1		/* no symbol */
#define	FUNC_PLT	2		/* an entry that leads to .other */
#define	FUNC_PATCHED	4		/* .other is its new code */
struct function {
	uint32_t	start, size, kind, other;
	uint8_t		saved[8];	/* what the jump replaced */
	uint32_t	len;
};
static uint8_t *code;
static uint32_t ncode, nfuncs;
static struct function funcs[NFUNCS];
static uintptr_t slots[NFUNCS];

static bool
livepatch_code_ok(uintptr_t at, size_t len)
{
	uintptr_t lo;

	lo = (uintptr_t)code;
	if (at >= (uintptr_t)slots && at < (uintptr_t)(slots + NFUNCS))
		return (true);
	return (at >= lo && at - lo <= ncode && len <= ncode - (at - lo));
}

static uintptr_t
livepatch_func_of(uintptr_t a, size_t *size)
{
	uint32_t i;
	uintptr_t at;

	for (i = 0; i < nfuncs; i++) {
		at = (uintptr_t)code + funcs[i].start;
		if (a >= at && a - at < funcs[i].size &&
		    (funcs[i].kind & (FUNC_UNKNOWN | FUNC_PLT)) == 0) {
			if (size != NULL)
				*size = funcs[i].size;
			return (at);
		}
	}
	return (0);
}

uintptr_t
livepatch_md_plt(uintptr_t at)
{
	uint32_t i;

	for (i = 0; i < nfuncs; i++) {
		if (at == (uintptr_t)code + funcs[i].start &&
		    (funcs[i].kind & FUNC_PLT) != 0)
			return ((uintptr_t)&slots[i]);
	}
	return (0);
}

/* The first function of a group, asked for as the scan does. */
static int
group(void)
{
	struct livepatch_func pf[NFUNCS];
	struct livepatch_set set = { pf, 0 };
	struct livepatch_file file = { .sets = &set, .nsets = 1 };
	struct livepatch_func *fn;
	uint32_t i;
	bool answer;

	if (fread(&nfuncs, sizeof(nfuncs), 1, stdin) != 1 ||
	    nfuncs == 0 || nfuncs > NFUNCS ||
	    fread(funcs, sizeof(funcs[0]), nfuncs, stdin) != nfuncs ||
	    fread(&ncode, sizeof(ncode), 1, stdin) != 1 ||
	    (code = malloc(ncode)) == NULL ||
	    fread(code, ncode, 1, stdin) != 1)
		return ('?');
	for (i = 0; i < nfuncs; i++) {
		slots[i] = (uintptr_t)code + funcs[funcs[i].other].start;
		if ((funcs[i].kind & FUNC_PATCHED) == 0)
			continue;
		fn = &pf[set.nfuncs++];
		memset(fn, 0, sizeof(*fn));
		fn->old_addr = (uintptr_t)code + funcs[i].start;
		fn->new_addr = slots[i];
		fn->len = funcs[i].len;
		memcpy(fn->insn, code + funcs[i].start, fn->len);
		memcpy(fn->saved, funcs[i].saved, fn->len);
	}
	TAILQ_INSERT_TAIL(&livepatch_files, &file, link);
	answer = livepatch_entry_framed((uintptr_t)code + funcs[0].start);
	TAILQ_REMOVE(&livepatch_files, &file, link);
	free(code);
	return (answer ? '1' : '0');
}

/*
 * Each record is a length and the code of one function, or no length and
 * a group of them.
 */
int
main(void)
{
	uint32_t n;
	uint8_t *p;

	while (fread(&n, sizeof(n), 1, stdin) == 1) {
		if (n == 0) {
			putchar(group());
			continue;
		}
		if ((p = malloc(n)) == NULL ||
		    fread(p, n, 1, stdin) != 1)
			return (2);
		putchar(livepatch_framed(p, n) ? '1' : '0');
		free(p);
	}
	putchar('\n');
	return (0);
}
