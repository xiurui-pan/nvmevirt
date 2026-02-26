// SPDX-License-Identifier: GPL-2.0-only

#include <linux/kernel.h>
#include <linux/jiffies.h>
#include <linux/delay.h>
#include <linux/slab.h>
#include <linux/errno.h>
#include <linux/bitops.h>
#include <linux/byteorder/generic.h>
#include <linux/string.h>
#include <linux/dma-mapping.h>
#include <linux/io.h>
#include <linux/workqueue.h>
#include <linux/highmem.h>

#include "wop_host_ctrl.h"

#include "nvmev.h"
#include "csd_engine.h"

#define NVMEV_CSD_OPCODE          0xC0

#define CSD_MODE_VP               0u
#define CSD_MODE_BE               1u
#define CSD_MODE_CB               2u
#define CSD_MODE_FUNC             3u

#define FLAG_FUNC_CONCRETE        0x04u

#define CSD_PREKS_LEN_VP_DEFAULT  20500u
#define CSD_PREKS_LEN_BE_DEFAULT  1025u
#define CSD_PREKS_LEN_STEP5       513u
#define CSD_PREKS_MAX_WORDS       CSD_PREKS_LEN_VP_DEFAULT
#define CSD_RESULT_LEN_DEFAULT    2049u
/* Allow large FunctionEval/Concrete outputs; bounded by 16-bit word count. */
#define CSD_RESULT_LEN_MAX        65535u

#define CSD_FLUSH_CYCLES          256u
#define CSD_CYCLE_NS              5ULL    /* assume ~200 MHz fabric */

/* TB/host_ctrl mirror (aligned with admin.c) */
#define TB_DESC_BASE_ADDR         0x0020ULL
#define TB_STATUS_BASE_ADDR       0x0040ULL
#define TB_ENTRY_STRIDE_BYTES     0x00000020ULL
#define TB_CTRL_CMD_ADDR          0x0000U
#define TB_CTRL_DESC_PTR_LO_ADDR  0x0008U
#define TB_CTRL_DESC_PTR_HI_ADDR  0x000CU
#define WOP_STATUS_PENDING        0x00000001U
#define WOP_STATUS_COMPLETE       0x00000002U
#define WOP_STATUS_ERROR          0x80000000U

#define CSD_CQ_ENTRY(cq, entry_id) (cq)->cq[CQ_ENTRY_TO_PAGE_NUM(entry_id)][CQ_ENTRY_TO_PAGE_OFFSET(entry_id)]

struct nvmev_csd_ctx {
	struct nvmev_dev *dev;
	void *bounce_cpu[16];
	dma_addr_t bounce_dma[16];
	bool bounce_from_memmap[16];
	struct workqueue_struct *wq;
};

struct csd_wq_work {
	struct work_struct work;
	struct nvmev_dev *dev;
	struct nvme_command cmd; /* snapshot */
	int sqid;
	int cqid;
	int sq_entry;
	u64 nsecs_start;
};

static void csd_worker(struct work_struct *work);
static bool csd_prepare_result(struct nvmev_dev *dev,
			       const struct nvme_command *cmd,
			       u64 nsecs_start,
			       u16 *tlwe_words_p, u16 *glwe_words_p,
			       u8 *mode_p, u8 *flags_p,
			       struct nvmev_result *ret,
			       bool *host_ctrl_wanted);
static void csd_complete_vendor(struct nvmev_dev *dev,
					int sqid, int cqid, int sq_entry,
					u16 command_id, struct nvmev_result *ret);

static void *csd_map_phys_page(u64 phys, bool *is_memremap)
{
	phys_addr_t phys_page = (phys_addr_t)(phys & ~((u64)PAGE_OFFSET_MASK));

	if (pfn_valid(phys_page >> PAGE_SHIFT)) {
		*is_memremap = false;
		return kmap_atomic_pfn(PRP_PFN(phys_page));
	}

	*is_memremap = true;
	return memremap(phys_page, PAGE_SIZE, MEMREMAP_WT);
}

static void csd_unmap_phys_page(void *page_base, bool is_memremap)
{
	if (!page_base)
		return;
	if (is_memremap)
		memunmap(page_base);
	else
		kunmap_atomic(page_base);
}

static int csd_copy_from_prps(void *dst, size_t len, u64 prp1, u64 prp2)
{
	size_t remaining = len;
	size_t dst_off = 0;
	int prp_offs = 0;
	int prp2_offs = 0;
	u64 paddr = 0;
	void *prp_list_page_base = NULL;
	u64 *prp_list = NULL;
	bool prp_list_is_memremap = false;

	if (!dst || !len || !prp1)
		return -EINVAL;

	while (remaining) {
		size_t io_size = min_t(size_t, remaining, PAGE_SIZE);
		size_t mem_offs;
		void *src_page_base;
		bool src_is_memremap = false;

		prp_offs++;
		if (prp_offs == 1) {
			paddr = prp1;
		} else if (prp_offs == 2) {
			paddr = prp2;
			if (!paddr)
				return -EINVAL;

			/*
			 * If more than one page remains after consuming PRP1, PRP2 points
			 * to a PRP list page, whose first entry is the 2nd data page.
			 */
			if (remaining > PAGE_SIZE) {
				size_t list_offs = paddr & PAGE_OFFSET_MASK;

				prp_list_page_base = csd_map_phys_page(paddr, &prp_list_is_memremap);
				if (!prp_list_page_base)
					return -ENOMEM;

				prp_list = (u64 *)((u8 *)prp_list_page_base + list_offs);
				paddr = prp_list[prp2_offs++];
			}
		} else {
			if (!prp_list)
				return -EINVAL;
			paddr = prp_list[prp2_offs++];
		}

		mem_offs = paddr & PAGE_OFFSET_MASK;
		if (mem_offs && io_size + mem_offs > PAGE_SIZE)
			io_size = PAGE_SIZE - mem_offs;

		src_page_base = csd_map_phys_page(paddr, &src_is_memremap);
		if (!src_page_base) {
			csd_unmap_phys_page(prp_list_page_base, prp_list_is_memremap);
			return -ENOMEM;
		}

		memcpy((u8 *)dst + dst_off, (u8 *)src_page_base + mem_offs, io_size);
		csd_unmap_phys_page(src_page_base, src_is_memremap);

		remaining -= io_size;
		dst_off += io_size;
	}

	csd_unmap_phys_page(prp_list_page_base, prp_list_is_memremap);
	return 0;
}

struct wop_descriptor_host {
	__le16 cmd_id;
	u8 mode;
	u8 flags;
	__le64 tlwe_src_addr;
	__le64 glwe_dst_addr;
	__le64 gpu_shared_addr;
	__le16 tlwe_words;
	__le16 glwe_words;
} __packed;

struct wop_result_status_host {
	__le64 timestamp_ns;
	__le64 latency_ns;
	__le32 error_code;
	__le32 status;
	__le16 cmd_id;
	__le16 reserved0;
	__le32 reserved1;
} __packed;

/*
 * NOTE (RTL/TB alignment):
 * The WoP TB stores packed SystemVerilog structs directly into a 256-bit AXI word.
 * With tb_host_axi_mem_write_qwords(), qword[0] maps to bits [63:0] and qword[3] to
 * bits [255:192]. For packed SV structs, the first-declared field occupies MSBs.
 *
 * Therefore, we must pack/unpack descriptor/status qwords according to the SV bit
 * layout, not the native C struct byte layout.
 */
static void wop_pack_status_qwords(u64 out_qwords[4],
				   u16 cmd_id,
				   u32 status,
				   u32 error_code,
				   u64 latency_ns,
				   u64 timestamp_ns)
{
	out_qwords[0] = (u64)cmd_id << 48;
	out_qwords[1] = ((u64)error_code << 32) | (u64)status;
	out_qwords[2] = latency_ns;
	out_qwords[3] = timestamp_ns;
}

static u32 wop_unpack_status_field(const u64 qwords[4])
{
	return (u32)(qwords[1] & 0xFFFFFFFFULL);
}

static u16 wop_unpack_status_cmd_id(const u64 qwords[4])
{
	return (u16)((qwords[0] >> 48) & 0xFFFF);
}

static void wop_pack_desc_qwords(u64 out_qwords[4],
				 u16 cmd_id,
				 u8 mode,
				 u8 flags,
				 u64 tlwe_src_addr,
				 u64 glwe_dst_addr,
				 u64 gpu_shared_addr,
				 u16 tlwe_words,
				 u16 glwe_words)
{
	u64 q0, q1, q2, q3;

	/*
	 * openssd_wop_desc_t packed layout (MSB->LSB):
	 * [255:240] cmd_id
	 * [239:238] mode
	 * [237:232] reserved0
	 * [231:168] tlwe_src_addr
	 * [167:104] glwe_dst_addr
	 * [103: 40] gpu_shared_addr
	 * [ 39: 24] tlwe_words
	 * [ 23:  8] glwe_words
	 * [  7:  0] flags
	 */
	q0 = ((gpu_shared_addr & 0xFFFFFFULL) << 40) |
	     ((u64)tlwe_words << 24) |
	     ((u64)glwe_words << 8) |
	     (u64)flags;

	q1 = ((glwe_dst_addr & 0xFFFFFFULL) << 40) |
	     ((gpu_shared_addr >> 24) & 0xFFFFFFFFFFULL);

	q2 = ((tlwe_src_addr & 0xFFFFFFULL) << 40) |
	     ((glwe_dst_addr >> 24) & 0xFFFFFFFFFFULL);

	q3 = ((u64)cmd_id << 48) |
	     ((u64)(mode & 0x3U) << 46) |
	     ((tlwe_src_addr >> 24) & 0xFFFFFFFFFFULL);

	out_qwords[0] = q0;
	out_qwords[1] = q1;
	out_qwords[2] = q2;
	out_qwords[3] = q3;
}

int nvmev_csd_init(struct nvmev_dev *dev)
{
	struct nvmev_csd_ctx *ctx;

	ctx = kzalloc(sizeof(*ctx), GFP_KERNEL);
	if (!ctx)
		return -ENOMEM;

	ctx->dev = dev;
	ctx->wq = alloc_workqueue("nvmev_csd_wq",
				  WQ_UNBOUND | WQ_HIGHPRI | WQ_MEM_RECLAIM,
				  1);
	if (!ctx->wq) {
		kfree(ctx);
		return -ENOMEM;
	}
	memset(ctx->bounce_cpu, 0, sizeof(ctx->bounce_cpu));
	memset(ctx->bounce_dma, 0, sizeof(ctx->bounce_dma));
	memset(ctx->bounce_from_memmap, 0, sizeof(ctx->bounce_from_memmap));
	dev->csd_priv = ctx;

	NVMEV_INFO("CSD engine initialized (vendor opcode 0xC0)\n");
	return 0;
}

void nvmev_csd_exit(struct nvmev_dev *dev)
{
	struct nvmev_csd_ctx *ctx = dev ? dev->csd_priv : NULL;
	size_t bounce_sz = CSD_RESULT_LEN_MAX * sizeof(u64);
	int i;

	if (ctx && ctx->wq)
		destroy_workqueue(ctx->wq);

	if (ctx && dev && dev->pdev) {
		for (i = 0; i < 16; i++) {
			if (!ctx->bounce_cpu[i])
				continue;
			if (ctx->bounce_from_memmap[i])
				memunmap(ctx->bounce_cpu[i]);
			else
				dma_free_coherent(&dev->pdev->dev, bounce_sz,
						  ctx->bounce_cpu[i],
						  ctx->bounce_dma[i]);
		}
	}
	dev->csd_priv = NULL;
	kfree(ctx);
}

bool nvmev_csd_queue_snapshot(struct nvmev_dev *dev,
			      const struct nvme_command *cmd_snapshot,
			      int sqid, int cqid, int sq_entry,
			      u64 nsecs_start)
{
	struct nvmev_csd_ctx *ctx = dev ? dev->csd_priv : NULL;
	struct csd_wq_work *job;

	if (!dev || !ctx || !cmd_snapshot)
		return false;
	if (cmd_snapshot->common.opcode < NVMEV_CSD_OPCODE)
		return false;

	job = kzalloc(sizeof(*job), GFP_ATOMIC);
	if (!job)
		return false;

	INIT_WORK(&job->work, csd_worker);
	job->dev = dev;
	job->cmd = *cmd_snapshot;
	job->sqid = sqid;
	job->cqid = cqid;
	job->sq_entry = sq_entry;
	job->nsecs_start = nsecs_start;

	queue_work(ctx->wq, &job->work);
	return true;
}

/* Return true if command is consumed by CSD engine */
static bool csd_prepare_result(struct nvmev_dev *dev,
			       const struct nvme_command *cmd,
			       u64 nsecs_start,
			       u16 *tlwe_words_p, u16 *glwe_words_p,
			       u8 *mode_p, u8 *flags_p,
			       struct nvmev_result *ret,
			       bool *host_ctrl_wanted)
{
	u32 cdw10, cdw11, cdw12, cdw13, cdw14;
	u16 tlwe_words_raw, glwe_words_raw;
	bool step5_only;
	u8 mode;
	u8 flags;
	u16 tlwe_words;
	u16 glwe_words;
	u64 prp2;
	u64 gpu_shared_addr;
	u64 cycles;
	u64 total_ns;
	struct nvmev_csd_ctx *ctx = dev->csd_priv;

	if (!dev || !cmd || !ret || !tlwe_words_p || !glwe_words_p ||
	    !mode_p || !flags_p || !host_ctrl_wanted)
		return false;

	cdw10 = le32_to_cpu(cmd->common.cdw10[0]);
	cdw11 = le32_to_cpu(cmd->common.cdw10[1]);
	cdw12 = le32_to_cpu(cmd->common.cdw10[2]); /* optional extra cycles */
	cdw13 = le32_to_cpu(cmd->common.cdw10[3]);
	cdw14 = le32_to_cpu(cmd->common.cdw10[4]);
	prp2 = le64_to_cpu(cmd->common.prp2);

	tlwe_words_raw = cdw10 & 0xFFFFU;
	glwe_words_raw = (cdw10 >> 16) & 0xFFFFU;
	mode = cdw11 & 0x3U;
	step5_only = !!(cdw11 & BIT(7));
	flags = (u8)(cdw11 & 0xFCU);
	gpu_shared_addr = ((u64)cdw14 << 32) | cdw13;

	if (step5_only)
		mode = CSD_MODE_BE; /* step5_only implies short pre-KS, BE-like */

	if (mode > CSD_MODE_FUNC)
		mode = CSD_MODE_VP;

	{
		u16 default_len = step5_only ? CSD_PREKS_LEN_STEP5 :
			(mode == CSD_MODE_BE ? CSD_PREKS_LEN_BE_DEFAULT : CSD_PREKS_LEN_VP_DEFAULT);
		u16 upper = step5_only ? CSD_PREKS_LEN_STEP5 :
			(mode == CSD_MODE_BE ? CSD_PREKS_LEN_BE_DEFAULT : CSD_PREKS_LEN_VP_DEFAULT);

		tlwe_words = tlwe_words_raw ? tlwe_words_raw : default_len;
		if (tlwe_words < 1)
			tlwe_words = 1;
		if (tlwe_words > upper)
			tlwe_words = upper;
	}

	{
		u16 fallback_preks = step5_only ? CSD_PREKS_LEN_STEP5 : CSD_PREKS_MAX_WORDS;
		u16 default_len = glwe_words_raw ? glwe_words_raw :
			min_t(u16, fallback_preks, CSD_RESULT_LEN_DEFAULT);
		glwe_words = default_len;
		if (glwe_words < 1)
			glwe_words = 1;
		if (glwe_words > CSD_RESULT_LEN_MAX)
			glwe_words = CSD_RESULT_LEN_MAX;
	}

	cycles = (u64)CSD_FLUSH_CYCLES + tlwe_words + glwe_words + cdw12;
	/* host_ctrl 只有配置了有效 socket_path 时才增加额外开销 */
	if (dev->host_ctrl && wop_host_ctrl_ready(dev->host_ctrl))
		cycles += 100; /* bridge bookkeeping overhead */

	if (step5_only)
		total_ns = 20000ULL;
	else if (mode == CSD_MODE_BE)
		total_ns = 30000ULL;
	else
		total_ns = 60000ULL;

	total_ns += cycles * CSD_CYCLE_NS;

	ret->status = NVME_SC_SUCCESS;
	ret->nsecs_target = nsecs_start + 50000ULL; /* minimal latency to satisfy host */
	ret->result0 = glwe_words;
	ret->result1 = tlwe_words;
	/* 需搬运数据：让上层正常处理 PRP 数据路径 */
	ret->skip_copy = false;

	*tlwe_words_p = tlwe_words;
	*glwe_words_p = glwe_words;
	*mode_p = mode;
	*flags_p = flags;
	*host_ctrl_wanted = dev->host_ctrl && wop_host_ctrl_ready(dev->host_ctrl);

	NVMEV_DEBUG("CSD cmd op=0x%02x tlwe=%u glwe=%u flags=0x%02x gpu=0x%llx delay=%lluns hc=%d\n",
			cmd->common.opcode, tlwe_words, glwe_words,
			(u32)flags & 0xFFU, gpu_shared_addr, total_ns,
			*host_ctrl_wanted);

	NVMEV_INFO("CSD: op=0x%02x mode=%u tlwe=%u glwe=%u flags=0x%02x extra=%u target=%lluns hc=%d%s\n",
		   cmd->common.opcode, mode, tlwe_words, glwe_words, (u32)flags & 0xFFU,
		   cdw12, ret->nsecs_target - nsecs_start, *host_ctrl_wanted,
		   *host_ctrl_wanted ? " (host_ctrl)" : "");

	return true;
}

static void csd_worker(struct work_struct *work)
{
	struct csd_wq_work *job = container_of(work, struct csd_wq_work, work);
	struct nvmev_dev *dev = job->dev;
	struct nvmev_csd_ctx *ctx = dev ? dev->csd_priv : NULL;
	struct nvmev_result ret = {0};
	u16 tlwe_words = 0, glwe_words = 0;
	u8 mode = 0, flags = 0;
	bool host_ctrl_wanted = false;

	if (!dev || !ctx)
		goto out;

	if (!csd_prepare_result(dev, &job->cmd, job->nsecs_start,
				&tlwe_words, &glwe_words,
				&mode, &flags, &ret, &host_ctrl_wanted))
		goto out;

	if (host_ctrl_wanted && dev->host_ctrl && wop_host_ctrl_ready(dev->host_ctrl)) {
		u16 slot = job->cmd.common.command_id & 0xF;
		u64 desc_addr = TB_DESC_BASE_ADDR + (u64)slot * TB_ENTRY_STRIDE_BYTES;
		u64 status_addr = TB_STATUS_BASE_ADDR + (u64)slot * TB_ENTRY_STRIDE_BYTES;
		u64 desc_qwords[4] = {0};
		u64 status_q[4] = {0};
		u32 base_cmd;
		u32 cdw12;
		int rc;
		size_t bounce_sz;
		bool can_use_prp2_memmap = false;
		bool can_use_slot_memmap = false;
		phys_addr_t phys;
		phys_addr_t stripe_base;
		phys_addr_t stripe_end;
		u64 prp2;
		u64 prp1;
		u64 prp1_orig;
		u64 prp2_orig;
		phys_addr_t tlwe_default;
		size_t tlwe_bytes;
		size_t tlwe_stage_bytes;

		cdw12 = le32_to_cpu(job->cmd.common.cdw10[2]);
		bounce_sz = CSD_RESULT_LEN_MAX * sizeof(u64);
		prp2 = le64_to_cpu(job->cmd.common.prp2);
		prp1 = le64_to_cpu(job->cmd.common.prp1);
		prp1_orig = prp1;
		prp2_orig = prp2;
		/*
		 * If host didn't provide PRP1 (io-passthru with data_len=0),
		 * fallback to a safe staging buffer inside the memmap *storage*
		 * window. Do NOT use memmap_start directly: it overlaps NVMe BAR,
		 * doorbells, and MSI-X tables, and would corrupt admin queues.
		 *
		 * We pick storage_start + 1MB (i.e. memmap_start + 2MB) so it
		 * won't overlap per-slot bounce stripes (placed after this region).
		 */
		tlwe_default = dev->config.storage_start + MB(1);
		tlwe_bytes = (size_t)tlwe_words * sizeof(u64);
		tlwe_stage_bytes = tlwe_bytes;
		if (mode == CSD_MODE_FUNC && (flags & FLAG_FUNC_CONCRETE) && cdw12 > 0) {
			if ((size_t)cdw12 > tlwe_stage_bytes) {
				tlwe_stage_bytes = (size_t)cdw12;
				NVMEV_INFO("CSD host_ctrl: override tlwe_bytes=%zu via cdw12 (desc_words=%u)\n",
					   tlwe_stage_bytes, tlwe_words);
			}
		}

		/*
		 * Use PRP1 fallback only when the staging address is within the
		 * reserved memmap storage window.
		 */
		if (!prp1 && dev->config.storage_start &&
		    (tlwe_default + (phys_addr_t)tlwe_stage_bytes <=
		     dev->config.storage_start + dev->config.storage_size)) {
			job->cmd.common.prp1 = cpu_to_le64(tlwe_default);
			NVMEV_INFO("CSD host_ctrl: PRP1 missing, fallback TLWE addr=0x%llx (%zuB)\n",
				   (unsigned long long)tlwe_default, tlwe_stage_bytes);
		} else if (prp1 && dev->config.storage_start &&
			   (tlwe_default + (phys_addr_t)tlwe_stage_bytes <=
			    dev->config.storage_start + dev->config.storage_size)) {
			/*
			 * PRP1 may point to non-contiguous host pages. The backend expects
			 * a contiguous physical TLWE buffer address, so we stage the TLWE
			 * payload into the reserved memmap storage window and override PRP1
			 * in the descriptor.
			 *
			 * IMPORTANT: do this before NVMe completion, while the host PRPs are
			 * still valid/pinned by the core nvme driver.
			 */
			void *stage = memremap(tlwe_default, tlwe_stage_bytes, MEMREMAP_WB);

			if (!stage) {
				NVMEV_ERROR("CSD host_ctrl tlwe stage memremap failed addr=0x%llx sz=%zu\n",
					    (unsigned long long)tlwe_default, tlwe_bytes);
				goto complete;
			}

			rc = csd_copy_from_prps(stage, tlwe_stage_bytes, prp1_orig, prp2_orig);
			memunmap(stage);

			if (rc) {
				NVMEV_ERROR("CSD host_ctrl tlwe stage copy failed rc=%d prp1=0x%llx prp2=0x%llx\n",
					    rc, (unsigned long long)prp1_orig,
					    (unsigned long long)prp2_orig);
				goto complete;
			}

			job->cmd.common.prp1 = cpu_to_le64(tlwe_default);
			NVMEV_INFO("CSD host_ctrl: staged TLWE to memmap addr=0x%llx (%zuB)\n",
				   (unsigned long long)tlwe_default, tlwe_stage_bytes);
		}

		/* Ensure bounce buffer exists */
		if (!ctx->bounce_cpu[slot]) {
			/* Prefer PRP2 if inside reserved memmap */
			if (prp2 && dev->config.memmap_start && dev->config.memmap_size) {
				phys_addr_t start = dev->config.memmap_start;
				phys_addr_t end = start + dev->config.memmap_size;
				phys_addr_t prp2_end = prp2 + (phys_addr_t)bounce_sz;
				if (prp2 >= start && prp2_end <= end)
					can_use_prp2_memmap = true;
			}

			if (can_use_prp2_memmap) {
				phys = prp2;
				ctx->bounce_cpu[slot] = memremap(phys, bounce_sz, MEMREMAP_WB);
				if (!ctx->bounce_cpu[slot]) {
					NVMEV_ERROR("CSD host_ctrl memremap(PRP2) failed slot=%u addr=0x%llx\n",
						    slot, (unsigned long long)phys);
					goto complete;
				}
				ctx->bounce_dma[slot] = phys;
				ctx->bounce_from_memmap[slot] = true;
			} else {
				/*
				 * Use reserved storage region (memmap_start + 1MB ..) to
				 * avoid clobbering NVMe BAR/doorbells that occupy the
				 * first 1MB of memmap. Each slot gets a dedicated stripe.
				 */
				stripe_base = dev->config.storage_start + MB(2);
				if (tlwe_stage_bytes > MB(1)) {
					stripe_base = dev->config.storage_start + MB(1) + (phys_addr_t)tlwe_stage_bytes;
					stripe_base = ALIGN(stripe_base, 4096);
				}
				stripe_end = stripe_base + (phys_addr_t)(bounce_sz * 16u);
				if (dev->config.storage_start &&
				    (stripe_end <= dev->config.storage_start + dev->config.storage_size)) {
					/*
					 * Reserve:
					 *   - TLWE staging: storage_start + 1MB (memmap_start + 2MB)
					 *   - Bounce stripes: storage_start + 2MB .. +2MB+16*bounce_sz
					 *
					 * This keeps glwe_dst_addr inside the memmap storage window so
					 * user-space backend can access it via /dev/mem even when the
					 * kernel enforces strict devmem (mmap of System RAM is blocked).
					 */
					phys = stripe_base + (phys_addr_t)slot * bounce_sz;
					can_use_slot_memmap = true;
				} else {
					can_use_slot_memmap = false;
				}

				if (can_use_slot_memmap) {
					ctx->bounce_cpu[slot] = memremap(phys, bounce_sz, MEMREMAP_WB);
					if (!ctx->bounce_cpu[slot]) {
						NVMEV_ERROR("CSD host_ctrl bounce memremap failed slot=%u addr=0x%llx\n",
							    slot, (unsigned long long)phys);
						goto complete;
					}
					ctx->bounce_dma[slot] = phys;
					ctx->bounce_from_memmap[slot] = true;
				} else {
					ctx->bounce_cpu[slot] = dma_alloc_coherent(&dev->pdev->dev,
										   bounce_sz,
										   &ctx->bounce_dma[slot],
										   GFP_KERNEL);
					if (!ctx->bounce_cpu[slot]) {
						NVMEV_ERROR("CSD host_ctrl bounce alloc failed slot=%u\n", slot);
						goto complete;
					}
					ctx->bounce_from_memmap[slot] = false;
				}
			}
			memset(ctx->bounce_cpu[slot], 0, bounce_sz);
		}

		wop_pack_desc_qwords(desc_qwords,
				     job->cmd.common.command_id,
				     mode & 0x3U,
				     flags,
				     le64_to_cpu(job->cmd.common.prp1),
				     (u64)ctx->bounce_dma[slot],
				     ((u64)le32_to_cpu(job->cmd.common.cdw10[4]) << 32) |
					     (u64)le32_to_cpu(job->cmd.common.cdw10[3]),
				     tlwe_words,
				     glwe_words);
		NVMEV_INFO("CSD host_ctrl async desc cmd=0x%04x mode=%u tlwe=%u glwe=%u",
			   job->cmd.common.command_id, mode, tlwe_words, glwe_words);

		rc = wop_host_ctrl_mem_write(dev->host_ctrl, desc_addr, desc_qwords);
		if (rc) {
			NVMEV_ERROR("CSD host_ctrl mem_write(desc) failed rc=%d\n", rc);
			goto complete;
		}

		base_cmd = (u32)job->cmd.common.command_id |
			((u32)(mode & 0x3U) << WOP_CTRL_CMD_MODE_SHIFT);
		wop_host_ctrl_axil_write(dev->host_ctrl,
					 TB_CTRL_DESC_PTR_LO_ADDR,
					 (u32)(desc_addr & 0xFFFFFFFFU), 0xF);
		wop_host_ctrl_axil_write(dev->host_ctrl,
					 TB_CTRL_DESC_PTR_HI_ADDR,
					 (u32)((desc_addr >> 32) & 0xFFFFFFFFU), 0xF);
		wop_host_ctrl_axil_write(dev->host_ctrl,
					 TB_CTRL_CMD_ADDR,
					 base_cmd | WOP_CTRL_CMD_DOORBELL_MASK,
					 0xF);

		/* pending status */
		wop_pack_status_qwords(status_q,
				       job->cmd.common.command_id,
				       WOP_STATUS_PENDING,
				       0,
				       0,
				       0);
		rc = wop_host_ctrl_mem_write(dev->host_ctrl, status_addr, status_q);
		if (rc)
			NVMEV_ERROR("CSD host_ctrl mem_write(status_pending) failed rc=%d\n", rc);

		/*
		 * Keep the NVMe completion fast (do not wait on TB runtime),
		 * but still close the TB control-path loop by sending ACK
		 * after the status flips from PENDING.
		 */
		csd_complete_vendor(dev, job->sqid, job->cqid, job->sq_entry,
				    job->cmd.common.command_id, &ret);

			{
					/* CPU fallback (WOP_GPU_FORCE_CPU_WOKS=1) can take >20s; keep the poll long enough to avoid false timeouts. */
					unsigned long deadline = jiffies + msecs_to_jiffies(300000);
				u16 cmd_id = job->cmd.common.command_id;
				u32 status = WOP_STATUS_PENDING;
				u16 status_cmd_id = 0;

				while (true) {
					rc = wop_host_ctrl_mem_read(dev->host_ctrl, status_addr, status_q);
					if (rc) {
						NVMEV_ERROR("CSD host_ctrl mem_read(status) failed rc=%d\n", rc);
						break;
					}

					status = wop_unpack_status_field(status_q);
					status_cmd_id = wop_unpack_status_cmd_id(status_q);

					if (status != WOP_STATUS_PENDING && status != 0)
						break;

					if (time_after(jiffies, deadline)) {
						NVMEV_ERROR("CSD host_ctrl status poll timeout cmd=0x%04x slot=%u last_status=0x%08x\n",
							    cmd_id, slot, status);
						break;
					}

					usleep_range(1000, 2000);
				}

				if (status != WOP_STATUS_PENDING && status != 0) {
					if (status_cmd_id != cmd_id) {
						NVMEV_INFO("CSD host_ctrl status cmd_id mismatch: expect=0x%04x got=0x%04x (status=0x%08x)\n",
							   cmd_id, status_cmd_id, status);
					}

					rc = wop_host_ctrl_axil_write(dev->host_ctrl,
								      TB_CTRL_CMD_ADDR,
								      base_cmd | WOP_CTRL_CMD_ACK_MASK,
								      0xF);
					if (rc)
						NVMEV_ERROR("CSD host_ctrl axil_write(ACK) failed rc=%d\n", rc);
					else
						wop_host_ctrl_notify_cmd(dev->host_ctrl, "ack", cmd_id, mode & 0x3U);
				}
			}

		kfree(job);
		return;
	}

complete:
	csd_complete_vendor(dev, job->sqid, job->cqid, job->sq_entry,
			    job->cmd.common.command_id, &ret);
out:
	kfree(job);
}
static void csd_complete_vendor(struct nvmev_dev *dev,
				int sqid, int cqid, int sq_entry,
				u16 command_id, struct nvmev_result *ret)
{
	struct nvmev_completion_queue *cq = (cqid > 0 && cqid <= dev->nr_cq)
						? dev->cqes[cqid]
						: NULL;
	struct nvme_completion *cqe;
	int cq_head;

	if (!cq || !ret)
		return;

	spin_lock(&cq->entry_lock);
	cq_head = cq->cq_head;
	cqe = &CSD_CQ_ENTRY(cq, cq_head);

	cqe->command_id = command_id;
	cqe->sq_id = sqid;
	cqe->sq_head = sq_entry;
	cqe->status = cq->phase | (ret->status << 1);
	cqe->result0 = ret->result0;
	cqe->result1 = ret->result1;

	if (++cq_head == cq->queue_size) {
		cq_head = 0;
		cq->phase = !cq->phase;
	}

	cq->cq_head = cq_head;
	cq->interrupt_ready = true;
	spin_unlock(&cq->entry_lock);

	if (cq->irq_enabled)
		nvmev_signal_irq(cq->irq_vector);
}
