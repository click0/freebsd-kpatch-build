/* Cases the tool must refuse. */
struct sysinit { void (*func)(void *); int order; };

static volatile int bad_limit = 20;	/* changed initializer: refused */

static void bad_init(void *arg) { (void)arg; bad_limit++; }	/* SYSINIT callback */
static struct sysinit bad_sysinit = { bad_init, 2 };	/* linker set data */
__attribute__((section("set_sysinit_set"), used))
static struct sysinit *bad_sysinit_ptr = &bad_sysinit;
static struct sysinit bad_sysinit2 = { bad_init, 3 };	/* new SYSINIT */
__attribute__((section("set_sysinit_set"), used))
static struct sysinit *bad_sysinit_ptr2 = &bad_sysinit2;

int
bad_leaf(int v)
{
	return v <= bad_limit;	/* no push %rbp in the kernel copy */
}
