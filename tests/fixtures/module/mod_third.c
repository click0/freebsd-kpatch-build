/* Calls the global mod_scale() of mod_util.c, not the static one of
 * mod_main.c. */
int mod_scale(int);

int __attribute__((noinline))
mod_third(int v)
{
	return mod_scale(v) + 7;
}
