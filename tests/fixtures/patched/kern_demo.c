/* Demo translation unit: the patched version. */
int printf(const char *, ...);

static int demo_counter;
static const char *const demo_names[] = { "alpha", "beta" };

/* New helper; its strings are placed before the old ones in .rodata. */
static int __attribute__((noinline))
demo_validate(int arg)
{
	if (arg < 0 || arg > 1000) {
		printf("demo: rejected %d\n", arg);
		return 0;
	}
	return 1;
}

static int __attribute__((noinline))
demo_helper(int x)
{
	return x * 3 + demo_counter + 1;	/* behaviour change */
}

static void __attribute__((noinline))
demo_log(const char *what, int v)
{
	printf("demo: %s=%d\n", what, v);
}

int __attribute__((noinline))
demo_handler(int arg)
{
	demo_counter++;
	if (!demo_validate(arg))	/* the "security fix" */
		return -1;
	demo_log(demo_names[arg & 1], arg);
	return demo_helper(arg);
}

int __attribute__((noinline))
demo_unchanged(int v)
{
	printf("unchanged %d\n", v);
	return v + 42;
}

int __attribute__((noinline))
demo_switch(int v)
{
	switch (v) {
	case 0: return demo_helper(10);
	case 1: return demo_helper(11) + 1;
	case 2: return demo_helper(12) * 2;
	case 3: return demo_helper(13) - 3;
	case 4: return demo_helper(14) ^ 4;
	case 5: return demo_helper(15) | 5;
	case 6: return demo_helper(16) & 6;
	default: return 0;
	}
}
