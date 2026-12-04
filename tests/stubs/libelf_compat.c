/*
 * libelf_compat.c — elftoolchain APIs missing from elfutils (kpatch-build tests)
 *
 * buildpatch(8) is written against FreeBSD's elftoolchain libelf; on Linux
 * the tests link it with elfutils, which lacks elf_setshstrndx().
 *
 * Author: Vladyslav V. Prodan
 * Contact: github.com/click0
 * Phone: +38(099)6053340
 * Version: 0.1.0
 * Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)
 */
#include <stddef.h>
#include <gelf.h>

int
elf_setshstrndx(Elf *e, size_t ndx)
{
	GElf_Ehdr eh;

	if (gelf_getehdr(e, &eh) == NULL || ndx >= SHN_LORESERVE)
		return (0);
	eh.e_shstrndx = ndx;
	return (gelf_update_ehdr(e, &eh));
}
