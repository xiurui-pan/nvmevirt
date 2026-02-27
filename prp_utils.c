// SPDX-License-Identifier: GPL-2.0-only

#include <linux/errno.h>
#include <linux/highmem.h>
#include <linux/io.h>
#include <linux/slab.h>
#include <linux/string.h>

#include "nvmev.h"
#include "prp_utils.h"

void *nvmev_prp_map_page(u64 paddr, bool *is_memremap)
{
	phys_addr_t phys_page = (phys_addr_t)(paddr & ~((u64)PAGE_OFFSET_MASK));

	if (pfn_valid(phys_page >> PAGE_SHIFT)) {
		*is_memremap = false;
		return kmap_atomic_pfn(PRP_PFN(phys_page));
	}

	*is_memremap = true;
	return memremap(phys_page, PAGE_SIZE, MEMREMAP_WT);
}

void nvmev_prp_unmap_page(void *page_base, bool is_memremap)
{
	if (!page_base)
		return;

	if (is_memremap)
		memunmap(page_base);
	else
		kunmap_atomic(page_base);
}

int nvmev_prp_collect(u64 *out_list,
		      int max_entries,
		      size_t total_len,
		      u64 prp1,
		      u64 prp2,
		      int *out_count)
{
	size_t remaining = total_len;
	int prp_offs = 0;
	int prp2_offs = 0;
	u64 paddr = 0;
	void *prp_list_page_base = NULL;
	u64 *prp_list = NULL;
	bool prp_list_is_memremap = false;

	if (!out_list || !out_count || max_entries <= 0 || !total_len || !prp1)
		return -EINVAL;

	memset(out_list, 0, sizeof(*out_list) * (max_entries + 1));
	*out_count = 0;

	while (remaining) {
		size_t io_size = min_t(size_t, remaining, PAGE_SIZE);
		size_t mem_offs;

		prp_offs++;
		if (prp_offs > max_entries) {
			nvmev_prp_unmap_page(prp_list_page_base, prp_list_is_memremap);
			return -E2BIG;
		}

		if (prp_offs == 1) {
			paddr = prp1;
		} else if (prp_offs == 2) {
			paddr = prp2;
			if (!paddr) {
				nvmev_prp_unmap_page(prp_list_page_base, prp_list_is_memremap);
				return -EINVAL;
			}

			/*
			 * If more than one page remains after consuming PRP1, PRP2 points
			 * to a PRP list page, whose first entry is the 2nd data page.
			 */
			if (remaining > PAGE_SIZE) {
				size_t list_offs = paddr & PAGE_OFFSET_MASK;

				prp_list_page_base = nvmev_prp_map_page(paddr, &prp_list_is_memremap);
				if (!prp_list_page_base)
					return -ENOMEM;

				prp_list = (u64 *)((u8 *)prp_list_page_base + list_offs);
				paddr = prp_list[prp2_offs++];
			}
		} else {
			if (!prp_list) {
				nvmev_prp_unmap_page(prp_list_page_base, prp_list_is_memremap);
				return -EINVAL;
			}
			paddr = prp_list[prp2_offs++];
		}

		out_list[prp_offs] = paddr;

		mem_offs = paddr & PAGE_OFFSET_MASK;
		if (mem_offs && io_size + mem_offs > PAGE_SIZE)
			io_size = PAGE_SIZE - mem_offs;
		remaining -= io_size;
	}

	nvmev_prp_unmap_page(prp_list_page_base, prp_list_is_memremap);
	*out_count = prp_offs;
	return 0;
}

int nvmev_prp_copy_from_prps(void *dst, size_t len, u64 prp1, u64 prp2)
{
	int rc;
	int prp_count;
	int idx;
	size_t remaining = len;
	size_t dst_off = 0;
	u64 *prp_list;

	if (!dst || !len)
		return -EINVAL;

	prp_list = kcalloc(NVMEV_MAX_PRP_ENTRIES + 1, sizeof(*prp_list), GFP_KERNEL);
	if (!prp_list)
		return -ENOMEM;

	rc = nvmev_prp_collect(prp_list,
			       NVMEV_MAX_PRP_ENTRIES,
			       len,
			       prp1,
			       prp2,
			       &prp_count);
	if (rc) {
		kfree(prp_list);
		return rc;
	}

	for (idx = 1; idx <= prp_count && remaining; idx++) {
		size_t io_size = min_t(size_t, remaining, PAGE_SIZE);
		size_t mem_offs = prp_list[idx] & PAGE_OFFSET_MASK;
		void *src_page_base;
		bool src_is_memremap = false;

		if (mem_offs && io_size + mem_offs > PAGE_SIZE)
			io_size = PAGE_SIZE - mem_offs;

		src_page_base = nvmev_prp_map_page(prp_list[idx], &src_is_memremap);
		if (!src_page_base) {
			kfree(prp_list);
			return -ENOMEM;
		}

		memcpy((u8 *)dst + dst_off, (u8 *)src_page_base + mem_offs, io_size);
		nvmev_prp_unmap_page(src_page_base, src_is_memremap);
		remaining -= io_size;
		dst_off += io_size;
	}

	kfree(prp_list);
	return remaining ? -EFAULT : 0;
}
