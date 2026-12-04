int aaa_get(void);
int other_entry(int);
int demo_handler(int);
int demo_switch(int);
int demo_unchanged(int);
int bad_leaf(int);
int printf(const char *fmt, ...) { (void)fmt; return 0; }
void _start(void) { demo_handler(aaa_get()); other_entry(demo_switch(3)); demo_unchanged(1); bad_leaf(2); }
