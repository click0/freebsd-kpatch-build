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
 * Version: 0.4.0
 * Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)
 */

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

typedef unsigned int u_int;
#define	MAX(a, b)	((a) > (b) ? (a) : (b))

#include "frames-body.c"

int
main(void)
{
	uint32_t n;
	uint8_t *p;

	while (fread(&n, sizeof(n), 1, stdin) == 1) {
		if (n == 0 || (p = malloc(n)) == NULL ||
		    fread(p, n, 1, stdin) != 1)
			return (2);
		putchar(livepatch_framed(p, n) ? '1' : '0');
		free(p);
	}
	putchar('\n');
	return (0);
}
