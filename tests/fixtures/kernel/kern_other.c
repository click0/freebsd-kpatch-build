/* Linked after kern_demo.c: more homonyms. */
static int demo_counter;

static int __attribute__((noinline))
demo_helper(int x)
{
	return x - demo_counter++;
}

int
other_entry(int v)
{
	return demo_helper(v);
}
