// SPDX-License-Identifier: GPL-2.0-only

#include <linux/delay.h>
#include <linux/jiffies.h>
#include <linux/minmax.h>
#include <linux/spinlock.h>
#include <linux/string.h>

#include "nvmev.h"
#include "conv_ftl.h"
#include "zns_ftl.h"
#include "wop_host_ctrl.h"
#include "wop_lifecycle.h"
#include "wop_protocol.h"
#include "csd_engine.h"

struct wop_ring_state {
	u16 head;
	u16 tail;
	u16 pending;
	u16 capacity;
	u32 busy_mask;
	u32 slot_busy_mask;
	u32 doorbell_count;
	u32 release_count;
	u16 last_cmd_id;
};

struct wop_slot_state {
	bool busy;
	u16 cmd_id;
	u64 desc_host_addr;
	u64 status_host_addr;
};

static DEFINE_SPINLOCK(wop_ring_lock);
static struct wop_ring_state wop_ring_state = {
	.capacity = WOP_DESC_RING_CAPACITY,
};
static struct wop_slot_state wop_slot_states[WOP_DESC_RING_CAPACITY];

static inline void *wop_storage_ptr(u64 addr, size_t size)
{
	u64 storage_start = nvmev_vdev->config.storage_start;
	u64 storage_size = nvmev_vdev->config.storage_size;
	u8 *base = nvmev_vdev->storage_mapped;
	u64 offset;

	if (!base)
		return NULL;

	if (addr >= storage_start && addr + size <= storage_start + storage_size)
		offset = addr - storage_start;
	else
		offset = addr;

	if (offset + size > storage_size)
		return NULL;

	return base + offset;
}

static inline u32 wop_slot_mask(u16 slot)
{
	return BIT(slot & WOP_DESC_RING_SLOT_MASK);
}

static void wop_ring_mark_busy_state(struct wop_ring_state *state,
				     u16 cmd_id, u16 slot)
{
	u32 mask = wop_slot_mask(slot);
	u16 prev_pending = state->pending;

	state->busy_mask |= mask;
	state->slot_busy_mask |= mask;
	state->pending = min_t(u16, state->pending + 1U, state->capacity);
	state->tail = (slot + 1U) % state->capacity;
	if (prev_pending == 0U)
		state->head = slot;
	state->last_cmd_id = cmd_id;
	state->doorbell_count++;
}

static void wop_ring_mark_free_state(struct wop_ring_state *state,
				     u16 cmd_id, u16 slot, bool account_release)
{
	u32 mask = wop_slot_mask(slot);
	u16 next = slot;
	unsigned int i;

	state->busy_mask &= ~mask;
	state->slot_busy_mask &= ~mask;
	if (state->pending > 0U)
		state->pending--;
	if (account_release)
		state->release_count++;
	state->last_cmd_id = cmd_id;

	if (state->head == slot) {
		for (i = 0; i < state->capacity; ++i) {
			next = (next + 1U) % state->capacity;
			if (state->busy_mask & wop_slot_mask(next)) {
				state->head = next;
				return;
			}
		}
		state->head = state->tail;
	}
}

static void wop_pack_ring_meta(const struct wop_ring_state *state, u64 qwords[4])
{
	u32 busy_ext = state->busy_mask;
	u32 slot_ext = state->slot_busy_mask;
	u64 q0 = 0, q1 = 0, q2 = 0, q3 = 0;

	q0 |= (u64)state->head & 0xFFFFULL;
	q0 |= ((u64)state->tail & 0xFFFFULL) << 16;
	q0 |= ((u64)state->pending & 0xFFFFULL) << 32;
	q0 |= ((u64)state->capacity & 0xFFFFULL) << 48;

	q1 |= (u64)busy_ext;
	q1 |= ((u64)state->doorbell_count) << 32;

	q2 |= (u64)state->release_count;
	q2 |= ((u64)state->last_cmd_id & 0xFFFFULL) << 48;

	q3 |= (u64)slot_ext;

	qwords[0] = q0;
	qwords[1] = q1;
	qwords[2] = q2;
	qwords[3] = q3;
}

static void wop_sync_ring_ctrl_host(const struct wop_ring_state *state)
{
	struct wop_ring_ctrl_host *ctrl;

	ctrl = wop_storage_ptr(WOP_DESC_RING_BASE_ADDR,
			       sizeof(*ctrl));
	if (!ctrl)
		return;

	ctrl->head = cpu_to_le16(state->head);
	ctrl->tail = cpu_to_le16(state->tail);
	ctrl->pending = cpu_to_le16(state->pending);
	ctrl->capacity = cpu_to_le16(state->capacity);
	ctrl->busy_mask = cpu_to_le32(state->busy_mask);
	ctrl->doorbell_count = cpu_to_le32(state->doorbell_count);
	ctrl->release_count = cpu_to_le32(state->release_count);
	ctrl->last_cmd_id = cpu_to_le32(state->last_cmd_id);
	ctrl->reserved[0] = cpu_to_le32(state->slot_busy_mask);
	ctrl->reserved[1] = 0;
	ctrl->reserved[2] = 0;
	ctrl->reserved[3] = 0;
}

static int wop_write_ring_meta_tb(const struct wop_ring_state *state)
{
	u64 qwords[4];

	wop_pack_ring_meta(state, qwords);
	return wop_host_ctrl_mem_write(nvmev_vdev->host_ctrl,
				       TB_RING_CTRL_ADDR, qwords);
}

static u64 wop_result_status_default_addr(u16 slot)
{
	return WOP_RESULT_STATUS_BASE_ADDR +
	       (u64)slot * WOP_RESULT_STATUS_ENTRY_BYTES;
}

static int wop_load_descriptor_cpu(u64 host_addr,
				   struct wop_descriptor_cpu *out)
{
	const struct wop_descriptor_host *src;

	if (!out)
		return -EINVAL;

	src = wop_storage_ptr(host_addr, sizeof(*src));
	if (!src)
		return -EFAULT;

	wop_descriptor_cpu_from_host(src, out);
	return 0;
}

static int wop_write_status_host(u64 host_addr,
				 const struct wop_result_status_cpu *status)
{
	struct wop_result_status_host *dst;

	dst = wop_storage_ptr(host_addr, sizeof(*dst));
	if (!dst)
		return -EFAULT;

	wop_result_status_host_from_cpu(status, dst);
	return 0;
}

#define sq_entry(entry_id) \
	queue->nvme_sq[SQ_ENTRY_TO_PAGE_NUM(entry_id)][SQ_ENTRY_TO_PAGE_OFFSET(entry_id)]
#define cq_entry(entry_id) \
	queue->nvme_cq[CQ_ENTRY_TO_PAGE_NUM(entry_id)][CQ_ENTRY_TO_PAGE_OFFSET(entry_id)]

#define prp_address_offset(prp, offset) \
	(page_address(pfn_to_page(prp >> PAGE_SHIFT) + offset) + (prp & ~PAGE_MASK))
#define prp_address(prp) prp_address_offset(prp, 0)

#define NVME_ADMIN_OP_WOP_CONTROL 0xC0

static void __make_cq_entry(int eid, u16 ret);

static void __nvmev_admin_wop_control(int eid)
{
	struct nvmev_admin_queue *queue = nvmev_vdev->admin_q;
	struct nvme_command *sqe = &sq_entry(eid);
	u32 ctrl_word = le32_to_cpu(sqe->common.cdw10[0]);
	u16 cmd_id = ctrl_word & WOP_CTRL_CMD_CMD_ID_MASK;
	u8 mode = (ctrl_word >> WOP_CTRL_CMD_MODE_SHIFT) & 0x3;
	u16 slot = cmd_id & WOP_DESC_RING_SLOT_MASK;
	struct wop_descriptor_cpu desc_cpu;
	struct wop_result_status_cpu status_cpu;
	struct wop_result_status_cpu tb_status_cpu;
	u64 status_host_addr;
	u64 tb_desc_addr;
	u64 tb_status_addr;
	u64 desc_qwords[4];
	u64 status_qwords[4];
	unsigned long flags;
	struct wop_ring_state ring_snapshot;
	bool ring_snapshot_valid = false;
	bool final_status_written = false;
	int rc;
	int ret_code = NVME_SC_SUCCESS;
	bool slot_reserved = false;
	bool issued_doorbell = false;
	bool account_release = false;
	u64 desc_host_addr;


	/* host_ctrl 未配置或 socket_path 为空时直接跳过，避免 NULL 路径也进入桥接 */
	if (!nvmev_vdev->host_ctrl || !wop_host_ctrl_ready(nvmev_vdev->host_ctrl)) {
		__make_cq_entry(eid, NVME_SC_SUCCESS);
		return;
	}

	if (!wop_host_ctrl_ready(nvmev_vdev->host_ctrl)) {
		rc = wop_host_ctrl_ping(nvmev_vdev->host_ctrl);
		if (rc == -ENODEV) {
			__make_cq_entry(eid, NVME_SC_SUCCESS);
			return;
		}
		if (rc) {
			NVMEV_ERROR("WoP host control ping failed (rc=%d)\n", rc);
			__make_cq_entry(eid, NVME_SC_INTERNAL);
			return;
		}
	}

	if (ctrl_word & (WOP_CTRL_CMD_DOORBELL_MASK | WOP_CTRL_CMD_ACK_MASK)) {
		rc = wop_host_ctrl_notify_cmd(nvmev_vdev->host_ctrl,
					      (ctrl_word & WOP_CTRL_CMD_DOORBELL_MASK) ? "doorbell" : "ack",
					      cmd_id,
					      mode);
		if (rc == -ENODEV) {
			__make_cq_entry(eid, NVME_SC_SUCCESS);
			return;
		}
		if (rc) {
			NVMEV_ERROR("WoP host control notify failed (cmd=0x%04x rc=%d)\n",
				    cmd_id, rc);
			__make_cq_entry(eid, NVME_SC_INTERNAL);
			return;
		}
		__make_cq_entry(eid, NVME_SC_SUCCESS);
		return;
	}

	desc_host_addr = ((u64)le32_to_cpu(sqe->common.cdw10[2]) << 32) |
			 le32_to_cpu(sqe->common.cdw10[1]);

	rc = wop_load_descriptor_cpu(desc_host_addr, &desc_cpu);
	if (rc) {
		ret_code = NVME_SC_INVALID_FIELD;
		goto out_complete;
	}

	if (desc_cpu.mode != mode)
		desc_cpu.mode = mode;

	status_host_addr = desc_cpu.gpu_shared_addr ? desc_cpu.gpu_shared_addr
						    : wop_result_status_default_addr(slot);

	status_cpu.cmd_id = cmd_id;
	status_cpu.status = WOP_STATUS_PENDING;
	status_cpu.error_code = 0;
	status_cpu.latency_ns = 0;
	status_cpu.timestamp_ns = 0;

	spin_lock_irqsave(&wop_ring_lock, flags);
	if (wop_slot_states[slot].busy) {
		spin_unlock_irqrestore(&wop_ring_lock, flags);
		ret_code = NVME_SC_CMDID_CONFLICT;
		goto out_complete;
	}

	wop_slot_states[slot].busy = true;
	wop_slot_states[slot].cmd_id = cmd_id;
	wop_slot_states[slot].desc_host_addr = desc_host_addr;
	wop_slot_states[slot].status_host_addr = status_host_addr;
	wop_ring_mark_busy_state(&wop_ring_state, cmd_id, slot);
	ring_snapshot = wop_ring_state;
	ring_snapshot_valid = true;
	spin_unlock_irqrestore(&wop_ring_lock, flags);
	slot_reserved = true;

	wop_sync_ring_ctrl_host(&ring_snapshot);
rc = wop_write_ring_meta_tb(&ring_snapshot);
if (rc) {
	account_release = true;
	ret_code = NVME_SC_INTERNAL;
	goto out_release;
}

	wop_pack_desc_qwords(desc_qwords,
			     desc_cpu.cmd_id,
			     desc_cpu.mode & 0x3U,
			     desc_cpu.flags,
			     desc_cpu.tlwe_src_addr,
			     desc_cpu.glwe_dst_addr,
			     desc_cpu.gpu_shared_addr,
			     desc_cpu.tlwe_words,
			     desc_cpu.glwe_words);
	tb_desc_addr = TB_DESC_BASE_ADDR +
		       (u64)slot * TB_ENTRY_STRIDE_BYTES;
	rc = wop_host_ctrl_mem_write(nvmev_vdev->host_ctrl,
				     tb_desc_addr,
				     desc_qwords);
if (rc) {
	account_release = true;
	ret_code = NVME_SC_INTERNAL;
	goto out_release;
}

rc = wop_write_status_host(status_host_addr, &status_cpu);
if (rc) {
	account_release = true;
	ret_code = NVME_SC_INTERNAL;
	goto out_release;
}

	wop_pack_status_qwords(status_qwords,
			       status_cpu.cmd_id,
			       status_cpu.status,
			       status_cpu.error_code,
			       status_cpu.latency_ns,
			       status_cpu.timestamp_ns,
			       0,
			       0);
	tb_status_addr = TB_STATUS_BASE_ADDR +
			 (u64)slot * TB_ENTRY_STRIDE_BYTES;
rc = wop_host_ctrl_mem_write(nvmev_vdev->host_ctrl,
			     tb_status_addr,
			     status_qwords);
if (rc) {
	account_release = true;
	ret_code = NVME_SC_INTERNAL;
	goto out_release;
}

	rc = wop_ctrl_program_desc_ptr(nvmev_vdev->host_ctrl, tb_desc_addr);
	if (rc) {
		account_release = true;
		ret_code = NVME_SC_INTERNAL;
		goto out_release;
	}

	rc = wop_ctrl_ring_doorbell(nvmev_vdev->host_ctrl,
				    cmd_id,
				    desc_cpu.mode,
				    true);
	if (rc) {
		account_release = true;
		ret_code = NVME_SC_INTERNAL;
		goto out_release;
	}
	issued_doorbell = true;

	rc = wop_wait_terminal_status(nvmev_vdev->host_ctrl,
				      tb_status_addr,
				      cmd_id,
				      5000,
				      &tb_status_cpu);
	if (rc) {
		account_release = true;
		ret_code = NVME_SC_INTERNAL;
		goto out_release;
	}

wop_write_status_host(status_host_addr, &tb_status_cpu);
final_status_written = true;

	if (tb_status_cpu.status == WOP_STATUS_COMPLETE) {
		account_release = false;
		ret_code = NVME_SC_SUCCESS;
	} else {
		account_release = true;
		ret_code = NVME_SC_INTERNAL;
	}

if (issued_doorbell) {
	wop_ctrl_send_ack(nvmev_vdev->host_ctrl, cmd_id, desc_cpu.mode, true);
}

out_release:
if (slot_reserved) {
	if (account_release && !final_status_written && status_host_addr) {
		struct wop_result_status_cpu err_status = {
			.cmd_id = cmd_id,
			.status = WOP_STATUS_ERROR,
			.error_code = 1,
			.latency_ns = 0,
			.timestamp_ns = 0,
		};
		wop_write_status_host(status_host_addr, &err_status);
	}

	spin_lock_irqsave(&wop_ring_lock, flags);
		if (wop_slot_states[slot].busy &&
		    wop_slot_states[slot].cmd_id == cmd_id) {
			wop_slot_states[slot].busy = false;
			wop_slot_states[slot].cmd_id = 0;
			wop_slot_states[slot].desc_host_addr = 0;
			wop_slot_states[slot].status_host_addr = 0;
			wop_ring_mark_free_state(&wop_ring_state, cmd_id, slot, account_release);
			ring_snapshot = wop_ring_state;
			ring_snapshot_valid = true;
		}
		spin_unlock_irqrestore(&wop_ring_lock, flags);
		if (ring_snapshot_valid) {
			wop_sync_ring_ctrl_host(&ring_snapshot);
			wop_write_ring_meta_tb(&ring_snapshot);
		}
	}

out_complete:
	__make_cq_entry(eid, ret_code);
}

static void __make_cq_entry_results(int eid, u16 ret, u32 result0, u32 result1)
{
	struct nvmev_admin_queue *queue = nvmev_vdev->admin_q;
	struct nvme_common_command *cmd = &sq_entry(eid).common;
	int cq_head = queue->cq_head;

	cq_entry(cq_head) = (struct nvme_completion) {
		.command_id = cmd->command_id,
		.sq_id = 0,
		.sq_head = eid,
		.result0 = result0,
		.result1 = result1,
		.status = queue->phase | (ret << 1),
	};

	if (++cq_head == queue->cq_depth) {
		cq_head = 0;
		queue->phase = !queue->phase;
	}
	queue->cq_head = cq_head;
}

static void __make_cq_entry(int eid, u16 ret)
{
	__make_cq_entry_results(eid, ret, 0, 0);
}


/***
 * Queue managements
 */
static void __nvmev_admin_create_cq(int eid)
{
	struct nvmev_admin_queue *queue = nvmev_vdev->admin_q;
	struct nvmev_completion_queue *cq;
	struct nvme_create_cq *cmd = &sq_entry(eid).create_cq;
	unsigned int num_pages, i;
	int dbs_idx;

	cq = kzalloc(sizeof(struct nvmev_completion_queue), GFP_KERNEL);

	cq->qid = cmd->cqid;

	cq->irq_enabled = cmd->cq_flags & NVME_CQ_IRQ_ENABLED ? true : false;
	if (cq->irq_enabled) {
		cq->irq_vector = cmd->irq_vector;
	}
	cq->interrupt_ready = false;

	cq->queue_size = cmd->qsize + 1;
	cq->phase = 1;

	cq->cq_head = 0;
	cq->cq_tail = -1;

	spin_lock_init(&cq->entry_lock);
	mutex_init(&cq->irq_lock);

	/* TODO Physically non-contiguous prp list */
	cq->phys_contig = cmd->cq_flags & NVME_QUEUE_PHYS_CONTIG ? true : false;
	WARN_ON(!cq->phys_contig);

	num_pages = DIV_ROUND_UP(cq->queue_size * sizeof(struct nvme_completion), PAGE_SIZE);
	cq->cq = kzalloc(sizeof(struct nvme_completion *) * num_pages, GFP_KERNEL);

	if (pfn_valid(cmd->prp1 >> PAGE_SHIFT)) {
		cq->mapped = NULL;
		for (i = 0; i < num_pages; i++)
			cq->cq[i] = prp_address_offset(cmd->prp1, i);
	} else {
		cq->mapped = memremap(cmd->prp1, num_pages * PAGE_SIZE, MEMREMAP_WT);
		for (i = 0; i < num_pages; i++)
			cq->cq[i] = (void *)((uint64_t)cq->mapped + i * PAGE_SIZE);
	}

	nvmev_vdev->cqes[cq->qid] = cq;

	dbs_idx = cq->qid * 2 + 1;
	nvmev_vdev->dbs[dbs_idx] = nvmev_vdev->old_dbs[dbs_idx] = 0;

	__make_cq_entry(eid, NVME_SC_SUCCESS);
}

static void __nvmev_admin_delete_cq(int eid)
{
	struct nvmev_admin_queue *queue = nvmev_vdev->admin_q;
	struct nvmev_completion_queue *cq;
	unsigned int qid;

	qid = sq_entry(eid).delete_queue.qid;

	cq = nvmev_vdev->cqes[qid];
	nvmev_vdev->cqes[qid] = NULL;

	if (cq) {
		kfree(cq->cq);
		if (cq->mapped)
			memunmap(cq->mapped);
		kfree(cq);
	}

	__make_cq_entry(eid, NVME_SC_SUCCESS);
}

static void __nvmev_admin_create_sq(int eid)
{
	struct nvmev_admin_queue *queue = nvmev_vdev->admin_q;
	struct nvme_create_sq *cmd = &sq_entry(eid).create_sq;
	struct nvmev_submission_queue *sq;
	unsigned int num_pages, i;
	int dbs_idx;

	sq = kzalloc(sizeof(struct nvmev_submission_queue), GFP_KERNEL);

	sq->qid = cmd->sqid;
	sq->cqid = cmd->cqid;

	sq->priority = cmd->sq_flags & 0xFFFE;
	sq->queue_size = cmd->qsize + 1;

	/* TODO Physically non-contiguous prp list */
	sq->phys_contig = (cmd->sq_flags & NVME_QUEUE_PHYS_CONTIG) ? true : false;
	WARN_ON(!sq->phys_contig);

	num_pages = DIV_ROUND_UP(sq->queue_size * sizeof(struct nvme_command), PAGE_SIZE);
	sq->sq = kzalloc(sizeof(struct nvme_command *) * num_pages, GFP_KERNEL);

	if (pfn_valid(cmd->prp1 >> PAGE_SHIFT)) {
		sq->mapped = NULL;
		for (i = 0; i < num_pages; i++)
			sq->sq[i] = prp_address_offset(cmd->prp1, i);
	} else {
		sq->mapped = memremap(cmd->prp1, num_pages * PAGE_SIZE, MEMREMAP_WT);
		for (i = 0; i < num_pages; i++)
			sq->sq[i] = (void *)((uint64_t)sq->mapped + i * PAGE_SIZE);
	}

	nvmev_vdev->sqes[sq->qid] = sq;

	dbs_idx = sq->qid * 2;
	nvmev_vdev->dbs[dbs_idx] = 0;
	nvmev_vdev->old_dbs[dbs_idx] = 0;

	__make_cq_entry(eid, NVME_SC_SUCCESS);
}

static void __nvmev_admin_delete_sq(int eid)
{
	struct nvmev_admin_queue *queue = nvmev_vdev->admin_q;
	struct nvme_delete_queue *cmd = &sq_entry(eid).delete_queue;
	struct nvmev_submission_queue *sq;
	unsigned int qid;

	qid = cmd->qid;

	sq = nvmev_vdev->sqes[qid];
	nvmev_vdev->sqes[qid] = NULL;

	if (sq) {
		kfree(sq->sq);
		if (sq->mapped)
			memunmap(sq->mapped);
		kfree(sq);
	}

	__make_cq_entry(eid, NVME_SC_SUCCESS);
}


/***
 * Log pages
 */
static void __nvmev_admin_get_log_page(int eid)
{
	struct nvmev_admin_queue *queue = nvmev_vdev->admin_q;
	struct nvme_get_log_page_command *cmd = &sq_entry(eid).get_log_page;
	void *page;
	uint32_t len = ((((uint32_t)cmd->numdu << 16) | cmd->numdl) + 1) << 2;

	page = prp_address(cmd->prp1);

	switch (cmd->lid) {
	case NVME_LOG_SMART: {
		static const struct nvme_smart_log smart_log = {
			.critical_warning = 0,
			.spare_thresh = 20,
			.host_reads[0] = cpu_to_le64(0),
			.host_writes[0] = cpu_to_le64(0),
			.num_err_log_entries[0] = cpu_to_le64(0),
			.temperature[0] = 0 & 0xff,
			.temperature[1] = (0 >> 8) & 0xff,
		};

		__memcpy(page, &smart_log, len);
		break;
	}
	case NVME_LOG_CMD_EFFECTS: {
		static const struct nvme_effects_log effects_log = {
			.acs = {
				[nvme_admin_get_log_page] = cpu_to_le32(NVME_CMD_EFFECTS_CSUPP),
				[nvme_admin_identify] = cpu_to_le32(NVME_CMD_EFFECTS_CSUPP),
				// [nvme_admin_abort_cmd] = cpu_to_le32(NVME_CMD_EFFECTS_CSUPP),
				[nvme_admin_set_features] = cpu_to_le32(NVME_CMD_EFFECTS_CSUPP),
				[nvme_admin_get_features] = cpu_to_le32(NVME_CMD_EFFECTS_CSUPP),
				[nvme_admin_async_event] = cpu_to_le32(NVME_CMD_EFFECTS_CSUPP),
				// [nvme_admin_keep_alive] = cpu_to_le32(NVME_CMD_EFFECTS_CSUPP),
			},
			.iocs = {
#if SUPPORTED_SSD_TYPE(ZNS)
				/*
				 * Zone Append is unsupported at the moment, but we fake it so that
				 * Linux device driver doesn't lock it to R/O.
				 *
				 * A zone append command will result in device failure.
				 */
				[nvme_cmd_zone_append] = cpu_to_le32(NVME_CMD_EFFECTS_CSUPP),
				[nvme_cmd_zone_mgmt_send] = cpu_to_le32(NVME_CMD_EFFECTS_CSUPP | NVME_CMD_EFFECTS_LBCC),
				[nvme_cmd_zone_mgmt_recv] = cpu_to_le32(NVME_CMD_EFFECTS_CSUPP),
#endif
			},
			.resv = { 0, },
		};

		__memcpy(page, &effects_log, len);
		break;
	}
	default:
		/*
		 * The NVMe protocol mandates several commands (lid) to be implemented, but some
		 * aren't in NVMeVirt.
		 *
		 * As the NVMe host device driver will always assume that the device will return
		 * the correct values, blindly memset'ing the return buffer will always result in
		 * heavy system malfunction due to incorrect memory dereferences.
		 *
		 * Warn the users and make it perfectly clear that this needs to be implemented.
		 */
		NVMEV_ERROR("Unimplemented log page identifier: 0x%hhx,"
			    "the system will be unstable!\n", cmd->lid);
		__memset(page, 0, len);
		break;
	}

	__make_cq_entry(eid, NVME_SC_SUCCESS);
}


/***
 * Identify functions
 */
static void __nvmev_admin_identify_namespace(int eid)
{
	struct nvmev_admin_queue *queue = nvmev_vdev->admin_q;
	struct nvme_id_ns *ns;
	struct nvme_identify *cmd = &sq_entry(eid).identify;
	size_t nsid = cmd->nsid - 1;

	ns = prp_address(cmd->prp1);
	memset(ns, 0x0, PAGE_SIZE);

	ns->lbaf[0].ms = 0;
	ns->lbaf[0].ds = 9;
	ns->lbaf[0].rp = NVME_LBAF_RP_GOOD;

	ns->lbaf[1].ms = 8;
	ns->lbaf[1].ds = 9;
	ns->lbaf[1].rp = NVME_LBAF_RP_GOOD;

	ns->lbaf[2].ms = 16;
	ns->lbaf[2].ds = 9;
	ns->lbaf[2].rp = NVME_LBAF_RP_GOOD;

	ns->lbaf[3].ms = 0;
	ns->lbaf[3].ds = 12;
	ns->lbaf[3].rp = NVME_LBAF_RP_BEST;

	ns->lbaf[4].ms = 8;
	ns->lbaf[4].ds = 12;
	ns->lbaf[4].rp = NVME_LBAF_RP_BEST;

	ns->lbaf[5].ms = 64;
	ns->lbaf[5].ds = 12;
	ns->lbaf[5].rp = NVME_LBAF_RP_BEST;

	ns->lbaf[6].ms = 128;
	ns->lbaf[6].ds = 12;
	ns->lbaf[6].rp = NVME_LBAF_RP_BEST;

	if (LBA_BITS == 9) {
		ns->flbas = 0;
	} else if (LBA_BITS == 12) {
		ns->flbas = 3;
	} else {
		BUG();
	}

	ns->nlbaf = 6;
	ns->dps = 0;

	ns->nsze = (nvmev_vdev->ns[nsid].size >> ns->lbaf[ns->flbas].ds);
	ns->ncap = ns->nsze;
	ns->nuse = ns->nsze;

	__make_cq_entry(eid, NVME_SC_SUCCESS);
}

static void __nvmev_admin_identify_namespaces(int eid)
{
	struct nvmev_admin_queue *queue = nvmev_vdev->admin_q;
	struct nvme_identify *cmd = &sq_entry(eid).identify;
	unsigned int *ns;
	int i;

	ns = prp_address(cmd->prp1);
	memset(ns, 0x00, PAGE_SIZE * 2);

	for (i = 1; i <= nvmev_vdev->nr_ns; i++) {
		if (i > cmd->nsid) {
			*ns = i;
			ns++;
		}
	}

	__make_cq_entry(eid, NVME_SC_SUCCESS);
}

static void __nvmev_admin_identify_namespace_desc(int eid)
{
	struct nvmev_admin_queue *queue = nvmev_vdev->admin_q;
	struct nvme_identify *cmd = &sq_entry(eid).identify;
	struct nvme_id_ns_desc *ns_desc;
	int nsid = cmd->nsid - 1;

	ns_desc = prp_address(cmd->prp1);
	memset(ns_desc, 0x00, sizeof(*ns_desc));

	ns_desc->nidt = NVME_NIDT_CSI;
	ns_desc->nidl = 1;

	ns_desc->nid[0] = nvmev_vdev->ns[nsid].csi; // Zoned Name Space Command Set

	__make_cq_entry(eid, NVME_SC_SUCCESS);
}

static void __nvmev_admin_identify_zns_namespace(int eid)
{
	struct nvmev_admin_queue *queue = nvmev_vdev->admin_q;
	struct nvme_identify *cmd = &sq_entry(eid).identify;
	struct nvme_id_zns_ns *ns;
	int nsid = cmd->nsid - 1;
	struct zns_ftl *zns_ftl = (struct zns_ftl *)nvmev_vdev->ns[nsid].ftls;
	struct znsparams *zpp = &zns_ftl->zp;

	if (NS_SSD_TYPE(nsid) != SSD_TYPE_ZNS) {
		__make_cq_entry(eid, NVME_SC_SUCCESS);
		return;
	}
	BUG_ON(nvmev_vdev->ns[nsid].csi != NVME_CSI_ZNS);

	ns = prp_address(cmd->prp1);
	memset(ns, 0x00, sizeof(*ns));

	ns->zoc = 0; //currently not support variable zone capacity
	ns->ozcs = 0;
	ns->mar = zpp->nr_active_zones - 1; // 0-based

	ns->mor = zpp->nr_open_zones - 1; // 0-based

	/* zrwa enabled */
	if (zpp->nr_zrwa_zones > 0) {
		ns->ozcs |= OZCS_ZRWA; //Support ZRWA

		ns->numzrwa = zpp->nr_zrwa_zones - 1;

		ns->zrwafg = zpp->zrwafg_size;

		ns->zrwasz = zpp->zrwa_size;

		ns->zrwacap = 0; // explicit zrwa flush
		ns->zrwacap |= ZRWACAP_EXPFLUSHSUP;
	}
	// Zone Size
	ns->lbaf[0].zsze = BYTE_TO_LBA(zpp->zone_size);

	// Zone Descriptor Extension Size
	ns->lbaf[0].zdes = 0; // currently not support

	__make_cq_entry(eid, NVME_SC_SUCCESS);
}

static void __nvmev_admin_identify_zns_ctrl(int eid)
{
	struct nvmev_admin_queue *queue = nvmev_vdev->admin_q;
	struct nvme_identify *cmd = &sq_entry(eid).identify;
	struct nvme_id_zns_ctrl *res;

	res = prp_address(cmd->prp1);

	res->zasl = 0; // currently not support zone append command

	__make_cq_entry(eid, NVME_SC_SUCCESS);
}

static void __nvmev_admin_identify_ctrl(int eid)
{
	struct nvmev_admin_queue *queue = nvmev_vdev->admin_q;
	struct nvme_identify *cmd = &sq_entry(eid).identify;
	struct nvme_id_ctrl *ctrl;

	ctrl = prp_address(cmd->prp1);
	memset(ctrl, 0x00, sizeof(*ctrl));

	ctrl->nn = nvmev_vdev->nr_ns;
	ctrl->oncs = 0; //optional command
	ctrl->acl = 3; //minimum 4 required, 0's based value
	ctrl->vwc = 0;
	snprintf(ctrl->sn, sizeof(ctrl->sn), "CSL_Virt_SN_%02d", 1);
	snprintf(ctrl->mn, sizeof(ctrl->mn), "CSL_Virt_MN_%02d", 1);
	snprintf(ctrl->fr, sizeof(ctrl->fr), "CSL_%03d", 2);
	ctrl->mdts = nvmev_vdev->mdts;
	ctrl->sqes = 0x66;
	ctrl->cqes = 0x44;

	__make_cq_entry(eid, NVME_SC_SUCCESS);
}

static void __nvmev_admin_identify(int eid)
{
	struct nvmev_admin_queue *queue = nvmev_vdev->admin_q;
	int cns = sq_entry(eid).identify.cns;

	switch (cns) {
	case 0x00:
		__nvmev_admin_identify_namespace(eid);
		break;
	case 0x01:
		__nvmev_admin_identify_ctrl(eid);
		break;
	case 0x02:
		__nvmev_admin_identify_namespaces(eid);
		break;
	case 0x03:
		__nvmev_admin_identify_namespace_desc(eid);
		break;
	case 0x05:
		__nvmev_admin_identify_zns_namespace(eid);
		break;
	case 0x06:
		__nvmev_admin_identify_zns_ctrl(eid);
		break;
	default:
		__make_cq_entry(eid, NVME_SC_INVALID_OPCODE);
		NVMEV_ERROR("I don't know %d\n", cns);
	}
}


/***
 * Set/get features
 */
static void __nvmev_admin_set_features(int eid)
{
	struct nvmev_admin_queue *queue = nvmev_vdev->admin_q;
	struct nvme_features *cmd = &sq_entry(eid).features;
	__le32 result0 = 0;
	__le32 result1 = 0;

	switch (cmd->fid) {
	case NVME_FEAT_ARBITRATION:
	case NVME_FEAT_POWER_MGMT:
	case NVME_FEAT_LBA_RANGE:
	case NVME_FEAT_TEMP_THRESH:
	case NVME_FEAT_ERR_RECOVERY:
	case NVME_FEAT_VOLATILE_WC:
		break;
	case NVME_FEAT_NUM_QUEUES: {
		int num_queue;

		// # of sq in 0-base
		num_queue = (sq_entry(eid).features.dword11 & 0xFFFF) + 1;
		nvmev_vdev->nr_sq = min(num_queue, NR_MAX_IO_QUEUE);

		// # of cq in 0-base
		num_queue = ((sq_entry(eid).features.dword11 >> 16) & 0xFFFF) + 1;
		nvmev_vdev->nr_cq = min(num_queue, NR_MAX_IO_QUEUE);

		result0 = ((nvmev_vdev->nr_cq - 1) << 16 | (nvmev_vdev->nr_sq - 1));
		break;
	}
	case NVME_FEAT_IRQ_COALESCE:
	case NVME_FEAT_IRQ_CONFIG:
	case NVME_FEAT_WRITE_ATOMIC:
	case NVME_FEAT_ASYNC_EVENT:
	case NVME_FEAT_AUTO_PST:
	case NVME_FEAT_SW_PROGRESS:
	case NVME_FEAT_HOST_ID:
	case NVME_FEAT_RESV_MASK:
	case NVME_FEAT_RESV_PERSIST:
	default:
		break;
	}

	__make_cq_entry_results(eid, NVME_SC_SUCCESS, result0, result1);
}

static void __nvmev_admin_get_features(int eid)
{
	struct nvmev_admin_queue *queue = nvmev_vdev->admin_q;
	struct nvme_features *cmd = &sq_entry(eid).features;
	__le32 result0 = 0;
	__le32 result1 = 0;

	switch (cmd->fid) {
	case NVME_FEAT_ARBITRATION:
	case NVME_FEAT_POWER_MGMT:
	case NVME_FEAT_LBA_RANGE:
	case NVME_FEAT_TEMP_THRESH:
	case NVME_FEAT_ERR_RECOVERY:
	case NVME_FEAT_VOLATILE_WC:
		break;
	case NVME_FEAT_NUM_QUEUES:
		result0 = ((nvmev_vdev->nr_cq - 1) << 16 | (nvmev_vdev->nr_sq - 1));
		break;
	case NVME_FEAT_IRQ_COALESCE:
	case NVME_FEAT_IRQ_CONFIG:
	case NVME_FEAT_WRITE_ATOMIC:
	case NVME_FEAT_ASYNC_EVENT:
	case NVME_FEAT_AUTO_PST:
	case NVME_FEAT_SW_PROGRESS:
	case NVME_FEAT_HOST_ID:
	case NVME_FEAT_RESV_MASK:
	case NVME_FEAT_RESV_PERSIST:
	default:
		break;
	}

	__make_cq_entry_results(eid, NVME_SC_SUCCESS, result0, result1);
}


/***
 * Misc
 */
static void __nvmev_admin_async_event(int eid)
{
	__make_cq_entry(eid, NVME_SC_SUCCESS);
	// __make_cq_entry(eid, NVME_SC_ASYNC_LIMIT);
}


static void __nvmev_proc_admin_req(int entry_id)
{
	struct nvmev_admin_queue *queue = nvmev_vdev->admin_q;
	struct nvme_command *sqe = &sq_entry(entry_id);

	NVMEV_DEBUG("%s: %d 0x%x 0x%x\n", __func__, entry_id,
			sqe->common.opcode, sqe->common.command_id);

	switch (sqe->common.opcode) {
	case nvme_admin_delete_sq:
		__nvmev_admin_delete_sq(entry_id);
		break;
	case nvme_admin_create_sq:
		__nvmev_admin_create_sq(entry_id);
		break;
	case nvme_admin_get_log_page:
		__nvmev_admin_get_log_page(entry_id);
		break;
	case nvme_admin_delete_cq:
		__nvmev_admin_delete_cq(entry_id);
		break;
	case nvme_admin_create_cq:
		__nvmev_admin_create_cq(entry_id);
		break;
	case nvme_admin_identify:
		__nvmev_admin_identify(entry_id);
		break;
	case nvme_admin_abort_cmd:
		break;
	case nvme_admin_set_features:
		__nvmev_admin_set_features(entry_id);
		break;
	case nvme_admin_get_features:
		__nvmev_admin_get_features(entry_id);
		break;
	case nvme_admin_async_event:
		__nvmev_admin_async_event(entry_id);
		break;
	case NVME_ADMIN_OP_WOP_CONTROL:
		__nvmev_admin_wop_control(entry_id);
		break;
	case nvme_admin_activate_fw:
	case nvme_admin_download_fw:
	case nvme_admin_format_nvm:
	case nvme_admin_security_send:
	case nvme_admin_security_recv:
	default:
		__make_cq_entry(entry_id, NVME_SC_INVALID_OPCODE);
		NVMEV_ERROR("Unhandled admin requests: %d", sqe->common.opcode);
		break;
	}
}

void nvmev_proc_admin_sq(int new_db, int old_db)
{
	struct nvmev_admin_queue *queue = nvmev_vdev->admin_q;
	int num_proc = new_db - old_db;
	int curr = old_db;
	int seq;

	if (num_proc < 0)
		num_proc += queue->sq_depth;

	for (seq = 0; seq < num_proc; seq++) {
		__nvmev_proc_admin_req(curr++);

		if (curr == queue->sq_depth) {
			curr = 0;
		}
	}

	nvmev_signal_irq(0); /* ACQ is always associated with interrupt vector 0 */
}

void nvmev_proc_admin_cq(int new_db, int old_db)
{
}
