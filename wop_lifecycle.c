// SPDX-License-Identifier: GPL-2.0-only

#include <linux/delay.h>
#include <linux/errno.h>
#include <linux/jiffies.h>
#include <linux/string.h>

#include "nvmev.h"
#include "wop_host_ctrl.h"
#include "wop_lifecycle.h"
#include "wop_protocol.h"

u32 wop_ctrl_build_base_cmd(u16 cmd_id, u8 mode)
{
	return (u32)cmd_id | ((u32)(mode & 0x3U) << WOP_CTRL_CMD_MODE_SHIFT);
}

int wop_ctrl_program_desc_ptr(struct wop_host_ctrl *ctrl, u64 tb_desc_addr)
{
	int rc;

	if (!ctrl)
		return -EINVAL;

	rc = wop_host_ctrl_axil_write(ctrl,
				      TB_CTRL_DESC_PTR_LO_ADDR,
				      (u32)(tb_desc_addr & 0xFFFFFFFFU),
				      0xF);
	if (rc)
		return rc;

	return wop_host_ctrl_axil_write(ctrl,
					TB_CTRL_DESC_PTR_HI_ADDR,
					(u32)((tb_desc_addr >> 32) & 0xFFFFFFFFU),
					0xF);
}

int wop_ctrl_ring_doorbell(struct wop_host_ctrl *ctrl, u16 cmd_id, u8 mode, bool notify)
{
	u32 base_cmd;
	int rc;

	if (!ctrl)
		return -EINVAL;

	base_cmd = wop_ctrl_build_base_cmd(cmd_id, mode);
	rc = wop_host_ctrl_axil_write(ctrl, TB_CTRL_CMD_ADDR, base_cmd, 0xF);
	if (rc)
		return rc;

	rc = wop_host_ctrl_axil_write(ctrl,
				      TB_CTRL_CMD_ADDR,
				      base_cmd | WOP_CTRL_CMD_DOORBELL_MASK,
				      0xF);
	if (rc)
		return rc;

	if (notify) {
		int nrc = wop_host_ctrl_notify_cmd(ctrl, "doorbell", cmd_id, mode);

		if (nrc && nrc != -ENODEV)
			NVMEV_ERROR("WoP doorbell notify failed (cmd=0x%04x rc=%d)\n",
				    cmd_id, nrc);
	}

	return 0;
}

int wop_ctrl_send_ack(struct wop_host_ctrl *ctrl, u16 cmd_id, u8 mode, bool notify)
{
	u32 base_cmd;
	int rc;

	if (!ctrl)
		return -EINVAL;

	base_cmd = wop_ctrl_build_base_cmd(cmd_id, mode);
	rc = wop_host_ctrl_axil_write(ctrl,
				      TB_CTRL_CMD_ADDR,
				      base_cmd | WOP_CTRL_CMD_ACK_MASK,
				      0xF);
	if (rc)
		return rc;

	if (notify) {
		int nrc = wop_host_ctrl_notify_cmd(ctrl, "ack", cmd_id, mode);

		if (nrc && nrc != -ENODEV)
			NVMEV_ERROR("WoP ack notify failed (cmd=0x%04x rc=%d)\n",
				    cmd_id, nrc);
	}

	return 0;
}

bool wop_status_is_terminal_for_cmd(u16 cmd_id,
				    const struct wop_result_status_cpu *status)
{
	if (!status)
		return false;
	if (status->cmd_id != cmd_id)
		return false;
	if (status->status == WOP_STATUS_PENDING || status->status == 0U)
		return false;
	return true;
}

int wop_wait_terminal_status(struct wop_host_ctrl *ctrl,
			     u64 tb_status_addr,
			     u16 cmd_id,
			     unsigned long timeout_ms,
			     struct wop_result_status_cpu *out_status)
{
	unsigned long deadline;
	u64 status_qwords[4];
	int rc;

	if (!ctrl || !out_status)
		return -EINVAL;

	memset(out_status, 0, sizeof(*out_status));
	deadline = jiffies + msecs_to_jiffies(timeout_ms);

	while (true) {
		rc = wop_host_ctrl_mem_read(ctrl, tb_status_addr, status_qwords);
		if (rc)
			return rc;

		wop_unpack_status_qwords(status_qwords, out_status, NULL, NULL);
		if (wop_status_is_terminal_for_cmd(cmd_id, out_status))
			return 0;

		if (time_after(jiffies, deadline))
			return -ETIMEDOUT;

		usleep_range(1000, 2000);
	}
}
