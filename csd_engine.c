// SPDX-License-Identifier: GPL-2.0-only

#include <linux/kernel.h>
#include <linux/slab.h>
#include <linux/errno.h>
#include <linux/bitops.h>
#include <linux/byteorder/generic.h>
#include <linux/string.h>

#include "wop_host_ctrl.h"

#include "nvmev.h"
#include "csd_engine.h"

#define NVMEV_CSD_OPCODE          0xC0

#define CSD_MODE_VP               0u
#define CSD_MODE_BE               1u
#define CSD_MODE_CB               2u

#define CSD_PREKS_LEN_VP_DEFAULT  20500u
#define CSD_PREKS_LEN_BE_DEFAULT  1025u
#define CSD_PREKS_LEN_STEP5       513u
#define CSD_PREKS_MAX_WORDS       CSD_PREKS_LEN_VP_DEFAULT
#define CSD_RESULT_LEN_DEFAULT    2049u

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

struct nvmev_csd_ctx {
	struct nvmev_dev *dev;
};

struct wop_descriptor_host {
	__le16 cmd_id;
	u8 mode;
	u8 flags;
	__le64 tlwe_src_addr;
	__le64 glwe_dst_addr;
	__le64 gpu_shared_addr;
	__le16 tlwe_words;
	u8 glwe_words;
	u8 reserved;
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

int nvmev_csd_init(struct nvmev_dev *dev)
{
	struct nvmev_csd_ctx *ctx;

	ctx = kzalloc(sizeof(*ctx), GFP_KERNEL);
	if (!ctx)
		return -ENOMEM;

	ctx->dev = dev;
	dev->csd_priv = ctx;

	NVMEV_INFO("CSD engine initialized (vendor opcode 0xC0)\n");
	return 0;
}

void nvmev_csd_exit(struct nvmev_dev *dev)
{
	struct nvmev_csd_ctx *ctx = dev ? dev->csd_priv : NULL;
	dev->csd_priv = NULL;
	kfree(ctx);
}

/* Return true if command is consumed by CSD engine */
bool nvmev_csd_handle_cmd(struct nvmev_dev *dev,
			struct nvmev_request *req,
			struct nvmev_result *ret)
{
	struct nvme_command *cmd;
	u32 cdw10, cdw11, cdw12, cdw13, cdw14;
	u16 tlwe_words_raw, glwe_words_raw;
	bool step5_only;
	u8 mode;
	u16 tlwe_words;
	u16 glwe_words;
	u64 gpu_shared_addr;
	u64 cycles;
	u64 total_ns;
	bool host_ctrl_used = false;

	if (!dev || !req || !ret)
		return false;

	cmd = req->cmd;
	if (!cmd || cmd->common.opcode < NVMEV_CSD_OPCODE)
		return false;

	cdw10 = le32_to_cpu(cmd->common.cdw10[0]);
	cdw11 = le32_to_cpu(cmd->common.cdw10[1]);
	cdw12 = le32_to_cpu(cmd->common.cdw10[2]); /* optional extra cycles */
	cdw13 = le32_to_cpu(cmd->common.cdw10[3]);
	cdw14 = le32_to_cpu(cmd->common.cdw10[4]);

	tlwe_words_raw = cdw10 & 0xFFFFU;
	glwe_words_raw = (cdw10 >> 16) & 0xFFFFU;
	mode = cdw11 & 0x3U;
	step5_only = !!(cdw11 & BIT(7));
	gpu_shared_addr = ((u64)cdw14 << 32) | cdw13;

	if (step5_only)
		mode = CSD_MODE_BE; /* step5_only implies short pre-KS, BE-like */

	if (mode > CSD_MODE_CB)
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
		if (glwe_words > CSD_RESULT_LEN_DEFAULT)
			glwe_words = CSD_RESULT_LEN_DEFAULT;
	}

	cycles = (u64)CSD_FLUSH_CYCLES + tlwe_words + glwe_words + cdw12;
	if (dev->host_ctrl)
		cycles += 100; /* bridge bookkeeping overhead */

	if (step5_only)
		total_ns = 20000ULL;
	else if (mode == CSD_MODE_BE)
		total_ns = 30000ULL;
	else
		total_ns = 60000ULL;

	total_ns += cycles * CSD_CYCLE_NS;

	/* Optional host-ctrl bridge (best-effort) */
	if (dev->host_ctrl) {
		u64 desc_addr = TB_DESC_BASE_ADDR;
		u64 status_addr = TB_STATUS_BASE_ADDR;
		u64 qwords[4] = {0};
		u64 status_q[4] = {0};
		struct wop_descriptor_host desc = {0};
		struct wop_result_status_host st = {0};
		u32 base_cmd;
		int rc;

		desc.cmd_id = cpu_to_le16(cmd->common.command_id);
		desc.mode = mode & 0x3U;
		desc.flags = (u8)cdw11;
		desc.tlwe_src_addr = cpu_to_le64(cmd->common.prp1);
		desc.glwe_dst_addr = cpu_to_le64(cmd->common.prp2);
		desc.gpu_shared_addr = cpu_to_le64(gpu_shared_addr);
		desc.tlwe_words = cpu_to_le16(tlwe_words);
		desc.glwe_words = (u8)glwe_words;

		memcpy(qwords, &desc, sizeof(desc));
		rc = wop_host_ctrl_mem_write(dev->host_ctrl, desc_addr, qwords);
		if (!rc) {
			base_cmd = (u32)cmd->common.command_id |
				((u32)(desc.mode & 0x3U) << WOP_CTRL_CMD_MODE_SHIFT);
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
			/* non-blocking status write (pending) */
			st.cmd_id = cpu_to_le16(cmd->common.command_id);
			st.status = cpu_to_le32(WOP_STATUS_PENDING);
			memcpy(status_q, &st, sizeof(st));
			wop_host_ctrl_mem_write(dev->host_ctrl, status_addr, status_q);
			host_ctrl_used = true;
		} else {
			NVMEV_ERROR("CSD host_ctrl mem_write(desc) failed rc=%d\n", rc);
		}
	}

	ret->status = NVME_SC_SUCCESS;
	ret->nsecs_target = req->nsecs_start + total_ns;
	ret->result0 = glwe_words;
	ret->result1 = tlwe_words;
	ret->skip_copy = true;

	/* If TB already reported completion, trust its latency/status */
	if (host_ctrl_used) {
		struct wop_result_status_host st_host = {0};
		u64 qres[4] = {0};
		u64 lat = 0;
		int rc;

		rc = wop_host_ctrl_mem_read(dev->host_ctrl, TB_STATUS_BASE_ADDR, qres);
		if (!rc) {
			memcpy(&st_host, qres, sizeof(st_host));
			if (le16_to_cpu(st_host.cmd_id) == cmd->common.command_id &&
			    (le32_to_cpu(st_host.status) & (WOP_STATUS_COMPLETE | WOP_STATUS_ERROR))) {
				lat = le64_to_cpu(st_host.latency_ns);
				if (lat)
					ret->nsecs_target = req->nsecs_start + lat;
				if (le32_to_cpu(st_host.status) & WOP_STATUS_ERROR)
					ret->status = NVME_SC_INTERNAL;
			}
		}
	}

	NVMEV_DEBUG("CSD cmd op=0x%02x tlwe=%u glwe=%u flags=0x%02x gpu=0x%llx delay=%lluns hc=%d\n",
			cmd->common.opcode, tlwe_words, glwe_words,
			(u32)cdw11 & 0xFFU, gpu_shared_addr, total_ns,
			host_ctrl_used);

	NVMEV_INFO("CSD: op=0x%02x mode=%u tlwe=%u glwe=%u flags=0x%02x extra=%u target=%lluns hc=%d%s\n",
		   cmd->common.opcode, mode, tlwe_words, glwe_words, (u32)cdw11 & 0xFFU,
		   cdw12, ret->nsecs_target - req->nsecs_start, host_ctrl_used,
		   host_ctrl_used ? " (host_ctrl)" : "");

	return true;
}
