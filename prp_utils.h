#ifndef __PRP_UTILS_H__
#define __PRP_UTILS_H__

#include <linux/types.h>

#define NVMEV_MAX_PRP_ENTRIES 513

void *nvmev_prp_map_page(u64 paddr, bool *is_memremap);
void nvmev_prp_unmap_page(void *page_base, bool is_memremap);

int nvmev_prp_collect(u64 *out_list,
		      int max_entries,
		      size_t total_len,
		      u64 prp1,
		      u64 prp2,
		      int *out_count);

int nvmev_prp_copy_from_prps(void *dst, size_t len, u64 prp1, u64 prp2);

#endif /* __PRP_UTILS_H__ */
