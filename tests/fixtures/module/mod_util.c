/* Linked after mod_main.c: homonyms of its static symbols. */
static int mod_state = 40;

static int __attribute__((noinline))
mod_helper(int x)
{
	return x - mod_state;
}

int __attribute__((noinline))
mod_scale(int x)
{
	return x * 10;
}

int __attribute__((noinline))
mod_util_sum(int a, int b)
{
	mod_state += b;
	return mod_helper(a) + mod_scale(b);
}
