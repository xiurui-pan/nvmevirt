#ifndef __WOP_LIFECYCLE_H__
#define __WOP_LIFECYCLE_H__

#include <linux/types.h>

#include "wop_protocol.h"

struct wop_host_ctrl;

u32 wop_ctrl_build_base_cmd(u16 cmd_id, u8 mode);

int wop_ctrl_program_desc_ptr(struct wop_host_ctrl *ctrl, u64 tb_desc_addr);
int wop_ctrl_ring_doorbell(struct wop_host_ctrl *ctrl, u16 cmd_id, u8 mode, bool notify);
int wop_ctrl_send_ack(struct wop_host_ctrl *ctrl, u16 cmd_id, u8 mode, bool notify);

bool wop_status_is_terminal_for_cmd(u16 cmd_id,
				    const struct wop_result_status_cpu *status);
int wop_wait_terminal_status(struct wop_host_ctrl *ctrl,
			     u64 tb_status_addr,
			     u16 cmd_id,
			     unsigned long timeout_ms,
			     struct wop_result_status_cpu *out_status);

#endif /* __WOP_LIFECYCLE_H__ */
