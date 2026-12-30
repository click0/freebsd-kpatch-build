/*
 * modid-harness.c — what the kernel takes a module's build for
 * (kpatch-build)
 *
 * test_fuzz_modid.py writes livepatch_obj_id() of
 * kernel/sys/kern/kern_livepatch.c and the function that the diffs of
 * kernel/patches add to the two module linkers for it to modid-body.c and
 * compiles this file around them.  It loads the modules named on the
 * command line as those linkers do, as far as these functions can tell:
 * the sections of a relocatable object, each a block of its own, or the
 * segments of a shared one, with something other than 0 in every field
 * that a relocation fills in.  For each it prints the number of functions
 * and the checksum, or "bad" for a file that it cannot load.
 *
 * Author: Vladyslav V. Prodan
 * Contact: github.com/click0
 * Version: 0.4.2
 * Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)
 */

#include <sys/param.h>
#include <elf.h>
#include <endian.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

typedef unsigned long u_long;
typedef char *caddr_t;
typedef Elf64_Sym Elf_Sym;
typedef Elf64_Rela Elf_Rela;
typedef Elf64_Addr Elf_Addr;
#define	ELF_ST_TYPE(i)	ELF64_ST_TYPE(i)
#define	ELF_R_SYM(i)	ELF64_R_SYM(i)
#define	ELF_R_TYPE(i)	((uint32_t)ELF64_R_TYPE(i))

#ifndef SHT_X86_64_UNWIND
#define	SHT_X86_64_UNWIND	0x70000001
#endif

/* As sys/kern/link_elf_obj.c and sys/kern/link_elf.c have them. */
typedef struct linker_file {
	size_t		size;
} *linker_file_t;
typedef struct {
	void		*addr;
	size_t		size;
	int		flags;
	int		sec;
} Elf_progent;
typedef struct {
	Elf_Rela	*rela;
	int		nrela;
	int		sec;
} Elf_relaent;
typedef struct elf_file {
	struct linker_file lf;
	caddr_t		address;
	Elf_progent	*progtab;
	int		nprogtab;
	Elf_relaent	*relatab;
	int		nrelatab;
	Elf_Sym		*ddbsymtab;
	long		ddbsymcnt;
	caddr_t		ddbstrtab;
	long		ddbstrcnt;
	const Elf_Rela	*rela;
	int		relasize;
	const Elf_Rela	*pltrela;
	int		pltrelasize;
	const Elf_Sym	*symtab;
	uint32_t	nchains;
	caddr_t		strtab;
	int		strsz;
} *elf_file_t;

struct livepatch_mod {
	linker_file_t	lf;
	uint32_t	funcs;
	uint32_t	id;
};

#define	LINKER_SYMTAB_GET(l, p)						\
	(*(p) = ((elf_file_t)(l))->ddbsymtab, ((elf_file_t)(l))->ddbsymcnt)
#define	LINKER_STRTAB_GET(l, p)						\
	(*(p) = ((elf_file_t)(l))->ddbstrtab, ((elf_file_t)(l))->ddbstrcnt)

#define	M_LINKER	0
#define	M_WAITOK	0
#define	M_ZERO		1
#define	malloc(n, type, flags)						\
	((flags) & M_ZERO ? memset(block(n), 0, n) : block(n))
#define	free(p, type)	(free)(p)

static void *
block(size_t n)
{
	void *p;

	p = (malloc)(n);
	if (p == NULL)
		exit(2);
	return (p);
}

/* sys/sys/gsb_crc32.h */
static uint32_t
livepatch_crc(const void *buf, size_t size, uint32_t crc)
{
	const uint8_t *p = buf;
	int i;

	while (size-- > 0) {
		crc ^= *p++;
		for (i = 0; i < 8; i++)
			crc = crc >> 1 ^ (crc & 1 ? 0xedb88320U : 0);
	}
	return (crc);
}

static bool shared;		/* which linker has loaded the module */
static uint32_t	livepatch_md_module_sum(linker_file_t, uint32_t);

#include "modid-body.c"

static uint32_t
livepatch_md_module_sum(linker_file_t lf, uint32_t crc)
{
	return (shared ? link_elf_livepatch_sum(lf, crc) :
	    link_elf_obj_livepatch_sum(lf, crc));
}

static const uint8_t *file;
static size_t filelen;

/* A copy of a part of the file, a block of its own. */
static void *
part(uint64_t off, uint64_t len)
{
	void *p;

	if (off > filelen || len > filelen - off)
		return (NULL);
	p = block(len);
	memcpy(p, file + off, len);
	return (p);
}

/* What a relocation writes; the value does not matter. */
static void
fill(uint8_t *p, uint64_t size, const Elf_Rela *r, bool obj)
{
	size_t n;

	n = obj && ELF_R_TYPE(r->r_info) != R_X86_64_64 ? 4 : 8;
	if (r->r_offset <= size && size - r->r_offset >= n)
		memset(p + r->r_offset, 0xa5, n);
}

static bool
load(struct elf_file *ef)
{
	const Elf64_Ehdr *eh;
	const Elf64_Shdr *sh;
	const Elf64_Phdr *ph;
	const char *names;
	Elf_Rela *r;
	uint64_t n;
	int i, j, k;

	eh = part(0, sizeof(*eh));
	if (eh == NULL || memcmp(eh->e_ident, ELFMAG, SELFMAG) != 0)
		return (false);
	shared = eh->e_type == ET_DYN;
	sh = part(eh->e_shoff, eh->e_shnum * sizeof(*sh));
	if (sh == NULL)
		return (false);
	ef->progtab = block(eh->e_shnum * sizeof(*ef->progtab));
	ef->relatab = block(eh->e_shnum * sizeof(*ef->relatab));
	names = eh->e_shstrndx >= eh->e_shnum ? NULL :
	    part(sh[eh->e_shstrndx].sh_offset, sh[eh->e_shstrndx].sh_size);
	if (names == NULL)
		return (false);
	for (i = 0; i < eh->e_shnum; i++) {
		if ((sh[i].sh_type != SHT_SYMTAB &&
		    sh[i].sh_type != SHT_DYNSYM) || sh[i].sh_link >= eh->e_shnum)
			continue;
		n = sh[sh[i].sh_link].sh_size;
		if (sh[i].sh_type == SHT_DYNSYM) {
			ef->symtab = part(sh[i].sh_offset, sh[i].sh_size);
			ef->nchains = sh[i].sh_size / sizeof(Elf_Sym);
			ef->strtab = part(sh[sh[i].sh_link].sh_offset, n);
			ef->strsz = n;
			if (ef->symtab == NULL || ef->strtab == NULL ||
			    n == 0 || ef->strtab[n - 1] != '\0')
				return (false);
			continue;
		}
		ef->ddbsymtab = part(sh[i].sh_offset, sh[i].sh_size);
		ef->ddbsymcnt = sh[i].sh_size / sizeof(Elf_Sym);
		ef->ddbstrtab = part(sh[sh[i].sh_link].sh_offset, n);
		ef->ddbstrcnt = n;
		if (ef->ddbstrtab == NULL || n == 0 ||
		    ef->ddbstrtab[n - 1] != '\0')
			return (false);
	}
	if (ef->ddbsymtab == NULL)
		return (false);

	if (shared) {
		ph = part(eh->e_phoff, eh->e_phnum * sizeof(*ph));
		if (ph == NULL)
			return (false);
		for (i = 0; i < eh->e_phnum; i++) {
			if (ph[i].p_type == PT_LOAD &&
			    ef->lf.size < ph[i].p_vaddr + ph[i].p_memsz)
				ef->lf.size = ph[i].p_vaddr + ph[i].p_memsz;
		}
		ef->address = block(ef->lf.size);
		memset(ef->address, 0, ef->lf.size);
		for (i = 0; i < eh->e_phnum; i++) {
			if (ph[i].p_type != PT_LOAD)
				continue;
			if (ph[i].p_offset > filelen ||
			    ph[i].p_filesz > filelen - ph[i].p_offset)
				return (false);
			memcpy(ef->address + ph[i].p_vaddr,
			    file + ph[i].p_offset, ph[i].p_filesz);
		}
	}
	for (i = 0; i < eh->e_shnum; i++) {
		if (!shared && (sh[i].sh_type == SHT_PROGBITS ||
		    sh[i].sh_type == SHT_NOBITS ||
		    sh[i].sh_type == SHT_INIT_ARRAY ||
		    sh[i].sh_type == SHT_FINI_ARRAY ||
		    sh[i].sh_type == SHT_X86_64_UNWIND) &&
		    (sh[i].sh_flags & SHF_ALLOC) != 0) {
			j = ef->nprogtab++;
			ef->progtab[j].size = sh[i].sh_size;
			ef->progtab[j].flags = sh[i].sh_flags;
			ef->progtab[j].sec = i;
			ef->progtab[j].addr = sh[i].sh_type == SHT_NOBITS ?
			    memset(block(sh[i].sh_size), 0, sh[i].sh_size) :
			    part(sh[i].sh_offset, sh[i].sh_size);
			if (ef->progtab[j].addr == NULL)
				return (false);
		}
	}
	for (i = 0; i < eh->e_shnum; i++) {
		if (sh[i].sh_type != SHT_RELA || (!shared &&
		    (sh[i].sh_info >= eh->e_shnum ||
		    (sh[sh[i].sh_info].sh_flags & SHF_ALLOC) == 0)))
			continue;
		r = part(sh[i].sh_offset, sh[i].sh_size);
		if (r == NULL)
			return (false);
		n = sh[i].sh_size / sizeof(*r);
		for (k = 0; k < (int)n && shared; k++)
			fill((uint8_t *)ef->address, ef->lf.size, &r[k], false);
		if (shared && strcmp(names + sh[i].sh_name, ".rela.plt") == 0) {
			ef->pltrela = r;
			ef->pltrelasize = sh[i].sh_size;
		} else if (shared) {
			ef->rela = r;
			ef->relasize = sh[i].sh_size;
		}
		if (shared)
			continue;
		ef->relatab[ef->nrelatab].rela = r;
		ef->relatab[ef->nrelatab].nrela = n;
		ef->relatab[ef->nrelatab++].sec = sh[i].sh_info;
		for (j = 0; j < ef->nprogtab; j++) {
			for (k = 0; k < (int)n &&
			    ef->progtab[j].sec == (int)sh[i].sh_info; k++)
				fill(ef->progtab[j].addr, ef->progtab[j].size,
				    &r[k], true);
		}
	}
	return (true);
}

int
main(int argc, char **argv)
{
	struct livepatch_mod m;
	struct elf_file ef;
	uint8_t *p;
	FILE *f;
	int i;

	for (i = 1; i < argc; i++) {
		f = fopen(argv[i], "rb");
		if (f == NULL || fseek(f, 0, SEEK_END) != 0)
			return (2);
		filelen = ftell(f);
		rewind(f);
		p = block(filelen);
		if (fread(p, 1, filelen, f) != filelen)
			return (2);
		fclose(f);
		file = p;
		memset(&ef, 0, sizeof(ef));
		if (!load(&ef)) {
			printf("bad\n");
			continue;
		}
		m.lf = &ef.lf;
		livepatch_obj_id(&m);
		printf("%u %08x\n", m.funcs, m.id);
	}
	return (0);
}
