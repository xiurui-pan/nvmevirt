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
#include "wop_lifecycle.h"
#include "wop_protocol.h"
#include "prp_utils.h"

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

				rc = nvmev_prp_copy_from_prps(stage, tlwe_stage_bytes, prp1_orig, prp2_orig);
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

			/* pending status */
			wop_pack_status_qwords(status_q,
					       job->cmd.common.command_id,
					       WOP_STATUS_PENDING,
					       0,
					       0,
					       0,
					       0,
					       0);
			rc = wop_host_ctrl_mem_write(dev->host_ctrl, status_addr, status_q);
			if (rc) {
				NVMEV_ERROR("CSD host_ctrl mem_write(status_pending) failed rc=%d\n", rc);
				goto complete;
			}

			rc = wop_ctrl_program_desc_ptr(dev->host_ctrl, desc_addr);
			if (rc) {
				NVMEV_ERROR("CSD host_ctrl program desc ptr failed rc=%d\n", rc);
				goto complete;
			}

			rc = wop_ctrl_ring_doorbell(dev->host_ctrl,
						    job->cmd.common.command_id,
						    mode & 0x3U,
						    true);
			if (rc) {
				NVMEV_ERROR("CSD host_ctrl ring doorbell failed rc=%d\n", rc);
				goto complete;
			}

		/*
		 * Keep the NVMe completion fast (do not wait on TB runtime),
		 * but still close the TB control-path loop by sending ACK
		 * after the status flips from PENDING.
		 */
		csd_complete_vendor(dev, job->sqid, job->cqid, job->sq_entry,
				    job->cmd.common.command_id, &ret);

			{
				struct wop_result_status_cpu tb_status = {0};

				/*
				 * CPU fallback (WOP_GPU_FORCE_CPU_WOKS=1) can take >20s;
				 * keep poll budget long enough to avoid false timeouts.
				 */
				rc = wop_wait_terminal_status(dev->host_ctrl,
							      status_addr,
							      job->cmd.common.command_id,
							      300000,
							      &tb_status);
				if (rc == -ETIMEDOUT) {
					NVMEV_ERROR("CSD host_ctrl status poll timeout cmd=0x%04x slot=%u\n",
						    job->cmd.common.command_id, slot);
				} else if (rc) {
					NVMEV_ERROR("CSD host_ctrl status poll failed rc=%d cmd=0x%04x slot=%u\n",
						    rc, job->cmd.common.command_id, slot);
				} else {
					rc = wop_ctrl_send_ack(dev->host_ctrl,
							       job->cmd.common.command_id,
							       mode & 0x3U,
							       true);
					if (rc)
						NVMEV_ERROR("CSD host_ctrl send ACK failed rc=%d\n", rc);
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
