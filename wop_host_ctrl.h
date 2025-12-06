#ifndef __WOP_HOST_CTRL_H__
#define __WOP_HOST_CTRL_H__

#include <linux/types.h>

struct wop_host_ctrl;

#define WOP_CTRL_CMD_MODE_SHIFT      16
#define WOP_CTRL_CMD_CMD_ID_MASK     0x0000FFFFu
#define WOP_CTRL_CMD_DOORBELL_MASK   0x80000000u
#define WOP_CTRL_CMD_ACK_MASK        0x40000000u

int wop_host_ctrl_create(const char *socket_path, u16 ring_capacity,
			 struct wop_host_ctrl **out_ctrl);
void wop_host_ctrl_destroy(struct wop_host_ctrl *ctrl);
bool wop_host_ctrl_ready(const struct wop_host_ctrl *ctrl);
int wop_host_ctrl_ping(struct wop_host_ctrl *ctrl);
int wop_host_ctrl_axil_write(struct wop_host_ctrl *ctrl,
			     u32 addr, u32 data, u32 strb);
int wop_host_ctrl_axil_read(struct wop_host_ctrl *ctrl,
			    u32 addr, u32 *out_data);
int wop_host_ctrl_mem_write(struct wop_host_ctrl *ctrl,
			    u64 addr, const u64 data_qwords[4]);
int wop_host_ctrl_mem_read(struct wop_host_ctrl *ctrl,
			   u64 addr, u64 out_qwords[4]);
int wop_host_ctrl_set_status(struct wop_host_ctrl *ctrl,
			     const char *status,
			     const char *reason);
int wop_host_ctrl_notify_cmd(struct wop_host_ctrl *ctrl,
			     const char *event,
			     u16 cmd_id,
			     u8 mode);

#endif /* __WOP_HOST_CTRL_H__ */
