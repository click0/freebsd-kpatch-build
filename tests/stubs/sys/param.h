/* Test stub standing in for FreeBSD <sys/param.h>. */
#ifndef _STUB_SYS_PARAM_H_
#define _STUB_SYS_PARAM_H_
#define	__used		__attribute__((__used__))
#define	__section(x)	__attribute__((__section__(x)))
#ifndef NULL
#define	NULL		((void *)0)
#endif
#define	nitems(x)	(sizeof((x)) / sizeof((x)[0]))
typedef unsigned long size_t;
typedef unsigned long uintptr_t;
#endif
