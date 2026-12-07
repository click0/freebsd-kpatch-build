/* A kernel module of the test tree, built into demo.ko with mod_util.c
 * and mod_third.c: the file a patch changes. */
int printf(const char *, ...);
int mod_util_sum(int, int);
int mod_entry(int);
static int mod_scale(int);

static int mod_state = 3;

/* A static function; mod_util.c has one of the same name. */
static int __attribute__((noinline))
mod_helper(int x)
{
	return x * 2 + mod_state + mod_scale(1);
}

/* Static here, a global function of mod_util.c. */
static int __attribute__((noinline))
mod_scale(int x)
{
	return x << 1;
}

/* Global in the object; the module's build makes it local. */
int __attribute__((noinline))
mod_run(int v)
{
	mod_state++;
	printf("mod_run, patched %d\n", v);
	if (v < 0)
		return mod_entry(-v);
	return mod_util_sum(mod_helper(v), mod_scale(v));
}

/* The one symbol the module exports. */
int __attribute__((noinline))
mod_entry(int v)
{
	return mod_run(v) + 1;
}
