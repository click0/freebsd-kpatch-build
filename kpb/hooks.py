"""hooks.py — a template for the callbacks of a live patch (kpatch-build)

A patch set can carry four callbacks (hooks): pre_patch and pre_unpatch
run before a switch and can refuse it, post_patch and post_unpatch run
after it with its result.  'kpatch-build hooks-template' writes a C file
with all four to start from; 'build --hooks FILE.c --pre-patch NAME ...'
links it into the module.

With shadow=True the template also shows a shadow variable: data that a
fix keeps for an existing object without changing its structure, and
that the kernel frees with the object.  That needs the kernel side of
this repository (kernel/, <sys/livepatch.h>).

With modules the template also has the two hooks of a set for each of
those modules, which run as the module's part of the patch comes into
effect and goes ('build --obj-coming MODULE.ko=NAME --obj-going ...',
kernel/ only).

With state it shows how a state is made and taken over: what the patch
does to the system beside its functions, which the cumulative patch that
replaces it has to go on with ('build --state NAME=VERSION', kernel/
only).

Author: Vladyslav V. Prodan
Contact: github.com/click0
Version: 0.4.2
Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)
"""

import re
import zlib

from . import __version__

NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,47}$")

_HEAD = """\
/*
 * Callbacks of the live patch '%(name)s'.
 * Template written by kpatch-build %(version)s: edit it, then build with
 *
 *	kpatch-build build --hooks THIS_FILE.c \\
 *	    --pre-patch %(name)s_pre_patch --post-patch %(name)s_post_patch \\
 *	    --pre-unpatch %(name)s_pre_unpatch \\
 *	    --post-unpatch %(name)s_post_unpatch ... fix.patch
 *
 * and name only the callbacks you keep.  The file is compiled like any
 * source of a kernel module.  It can call the kernel, but it does not
 * see the static functions and variables of the patched files.
 *
 * The callbacks of a set do not run when a cumulative patch
 * (build --replace) takes its place: the new set takes its state over.
 */

#include <sys/param.h>
#include <sys/systm.h>
#include <sys/kernel.h>
#include <sys/malloc.h>
"""

_SHADOW_HEAD = """\
#include <sys/livepatch.h>

/*
 * A shadow variable: data of the patch for an object of the kernel, found
 * by the object's address and this id.  The patched code and this file
 * must use the same id, and so must a cumulative patch that takes the
 * data over.  In the patched function, where 'obj' is the object:
 *
 *	struct %(name)s_shadow *sh;
 *
 *	sh = livepatch_shadow_get_or_alloc(obj, %(upper)s_SHADOW_ID,
 *	    sizeof(*sh), M_NOWAIT);		(or M_WAITOK; zeroed when new)
 *	if (sh != NULL)
 *		sh->count++;
 *
 * and where the object is destroyed:
 *
 *	livepatch_shadow_free(obj, %(upper)s_SHADOW_ID, NULL);
 *
 * A patch that does not change that place needs no such line when
 * %(name)s_pre_patch() below is one of its callbacks: it has the kernel
 * free the variable when the memory of its object is freed.
 */
#define	%(upper)s_SHADOW_ID	%(shadow_id)s
"""

_FOLLOW = """\
	/*
	 * From now on a variable goes when the memory of its object is
	 * freed with free(9) or uma_zfree(9).  In place of NULL a function
	 * 'void f(void *obj, void *data)' sees it first: in the thread that
	 * frees, which cannot sleep there.  Leave the call out when the
	 * patched code frees the variables itself.
	 */
	livepatch_shadow_follow(%(upper)s_SHADOW_ID, NULL);
"""

_UNFOLLOW = """\
		/*
		 * The switch failed.  (Leave this call out of a cumulative
		 * patch that takes the variables of a set over: that set
		 * is still enabled and has them.)
		 */
		livepatch_shadow_unfollow(%(upper)s_SHADOW_ID);
"""

_FREE = """\
	/* Every variable that is left; they are followed no longer. */
	livepatch_shadow_free_all(%(upper)s_SHADOW_ID, NULL);
"""

_STATE_PRE = """\
	/*
	 * The state "%(state)s": what this patch does to the system beside
	 * its functions, in %(name)s_post_patch() for one.  Build with
	 * --state %(state)s=1; a later patch that does it in another way
	 * gets a higher number.
	 */
	switch (livepatch_state_prev("%(state)s")) {
	case -1:
		/* Not built with --state %(state)s. */
		return (EINVAL);
	case 0:
		/*
		 * Nobody has it: prepare here to make it.  What has to be
		 * kept, a value to give back for one, goes into a shadow
		 * variable of the object NULL: a later patch finds it there
		 * when the module of this one is gone.
		 */
		break;
	default:
		/*
		 * A patch that this one is to replace has it, in the version
		 * returned.  Its callbacks do not run any more: prepare to
		 * go on with what it has made.
		 */
		break;
	}
"""

_STATE_POST = """\
	/*
	 * Make the state "%(state)s", or take it over, as
	 * livepatch_state_prev("%(state)s") says here too.
	 */
"""

_STATE_UNPATCH = """\
	/* Undo the state "%(state)s", whichever patch has made it. */
"""

_BODY = """\

/*
 * Before the functions are switched to the new code.  A value other than
 * 0 (an errno) refuses the switch.  Prepare here what the new code needs.
 */
int
%(name)s_pre_patch(void)
{

%(state_pre)s%(follow)s	return (0);
}

/*
 * After the attempt: error is 0 when the new code is in effect, else undo
 * what %(name)s_pre_patch() prepared.
 */
void
%(name)s_post_patch(int error)
{

	if (error != 0) {
%(failed)s%(state_post)s}

/*
 * Before the old code is restored.  A value other than 0 refuses.
 */
int
%(name)s_pre_unpatch(void)
{

	return (0);
}

/*
 * After the attempt: with error 0 the old code is back and no thread runs
 * the new code any more.  Free here what the new code used.
 */
void
%(name)s_post_unpatch(int error)
{

	if (error != 0)
		return;
%(state_undo)s%(free)s}
"""

_OBJ = """\

/*
 * Hooks for %(obj)s, a module the patch changes.
 * Build with those of them that you keep:
 *
 *	--obj-check %(obj)s=%(name)s_%(stem)s_check \\
 *	--obj-cancel %(obj)s=%(name)s_%(stem)s_cancel \\
 *	--obj-coming %(obj)s=%(name)s_%(stem)s_coming \\
 *	--obj-going %(obj)s=%(name)s_%(stem)s_going
 *
 * lf is the module.  They may sleep, and must not load or unload a module
 * or switch a patch.
 */

/*
 * The functions of the patch in the module are about to come into effect:
 * the patch is being enabled with the module loaded (this runs after
 * %(name)s_pre_patch()), or the module is being loaded with the patch
 * enabled; then none of the module's code has run yet.  A value other than
 * 0 (an errno) refuses: the patch is not enabled, or the module not loaded.
 */
int
%(name)s_%(stem)s_check(struct linker_file *lf)
{

	return (0);
}

/*
 * The check has returned 0, and they do not come into effect after all.
 * Undo here what it has done.
 */
void
%(name)s_%(stem)s_cancel(struct linker_file *lf)
{
}

/*
 * They have come into effect (when the patch is enabled, this runs after
 * %(name)s_post_patch()).  It cannot refuse.
 */
void
%(name)s_%(stem)s_coming(struct linker_file *lf)
{
}

/*
 * They are out of effect: the patch was disabled with the module loaded
 * (this runs before %(name)s_post_unpatch()), or the module is being
 * unloaded with the patch enabled.  Free here what the new code keeps
 * for the module.
 */
void
%(name)s_%(stem)s_going(struct linker_file *lf)
{
}
"""


def shadow_id(name):
    """An id for the shadow variable of a patch: the same for the same
    name, different between patches."""
    return "0x%08x" % (zlib.crc32(name.encode()) or 1)


def render(name, shadow=False, modules=(), state=None):
    """The text of the template; name prefixes the functions.  modules:
    file names of modules ("foo.ko") to write hooks for; state: the name of
    a state to show (build --state)."""
    if not NAME_RE.match(name):
        raise ValueError("%r cannot start the name of a C function" % name)
    stems = []
    for obj in modules:
        stem = re.sub(r"[^A-Za-z0-9_]", "_", obj[:-3])
        if not obj.endswith(".ko") or not stem or stem in stems:
            raise ValueError("%r: a module by its file name (foo.ko), "
                             "once" % obj)
        stems.append(stem)
    v = {"name": name, "upper": name.upper(), "version": __version__,
         "shadow_id": shadow_id(name),
         "follow": "", "failed": "\t\t/* The switch failed. */\n",
         "free": "", "state": state, "state_pre": "", "state_post": "\t}\n",
         "state_undo": ""}
    if state is not None:
        if not NAME_RE.match(state):
            raise ValueError("%r cannot be the name of a state" % state)
        v["state_pre"] = _STATE_PRE % v
        v["state_post"] = "\t\treturn;\n\t}\n" + _STATE_POST % v
        v["state_undo"] = _STATE_UNPATCH % v
    if shadow:
        v["follow"] = _FOLLOW % v
        v["failed"] = _UNFOLLOW % v
        v["free"] = _FREE % v
    text = (_HEAD + (_SHADOW_HEAD if shadow else "#include "
                     "<sys/livepatch.h>\n" if state is not None else "") +
            _BODY) % v
    if modules:
        text = text.replace("#include <sys/kernel.h>\n",
                            "#include <sys/kernel.h>\n"
                            "#include <sys/linker.h>\n", 1)
    for obj, stem in zip(modules, stems):
        text += _OBJ % {"name": name, "obj": obj, "stem": stem}
    return text
