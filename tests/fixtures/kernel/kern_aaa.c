/* Linked before kern_demo.c: static *objects* that share names with
 * functions/variables of kern_demo.c, so a FUNC-only symbol count disagrees
 * with the kernel's count. */
static volatile int demo_helper = 5;
static volatile int demo_counter = 7;

int
aaa_get(void)
{
	return demo_helper + demo_counter;
}
