# kpbmod_if.m — test module, an interface of kobj(9) (kpatch-build)
#
# For kpbmod_meth.c: three methods, and what they do by default.
#
# Author: Vladyslav V. Prodan
# Contact: github.com/click0
# Version: 0.4.2
# Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)

INTERFACE kpbmod;

CODE {
	static int
	kpbmod_default(kobj_t obj __unused, int v)
	{

		return (-v);
	}
}

METHOD int plain {
	kobj_t	obj;
	int	v;
} DEFAULT kpbmod_default;

METHOD int twice {
	kobj_t	obj;
	int	v;
} DEFAULT kpbmod_default;

METHOD int big {
	kobj_t	obj;
	int	v;
} DEFAULT kpbmod_default;
