/* Test stub standing in for <sys/livepatch.h> of kernel/: what the file of
 * the members (kpb/members.py) takes of it. */
#ifndef _STUB_SYS_LIVEPATCH_H_
#define _STUB_SYS_LIVEPATCH_H_
struct livepatch_member {
	const char	*name;		/* "structure.member" */
	uintptr_t	id;
	size_t		size;
};
int	livepatch_members_add(const struct livepatch_member *m, size_t n);
void	livepatch_members_remove(const struct livepatch_member *m, size_t n);
void	*livepatch_member_ref(const void *obj, uintptr_t id, size_t size);
const void *livepatch_member_peek(const void *obj, uintptr_t id);
#endif
