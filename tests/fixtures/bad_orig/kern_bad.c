/* Cases the tool must refuse. */
struct sysinit { void (*func)(void *); int order; };

static volatile int bad_limit = 10;

static void bad_init(void *arg) { (void)arg; }
static struct sysinit bad_sysinit = { bad_init, 1 };
__attribute__((section("set_sysinit_set"), used))
static struct sysinit *bad_sysinit_ptr = &bad_sysinit;

int
bad_leaf(int v)		/* compiled without frame pointer in the kernel */
{
	return v < bad_limit;
}
