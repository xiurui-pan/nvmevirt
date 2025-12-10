#include <linux/errno.h>
#include <linux/jiffies.h>
#include <linux/kstrtox.h>
#include <linux/mutex.h>
#include <linux/slab.h>
#include <linux/socket.h>
#include <linux/string.h>
#include <linux/types.h>
#include <linux/un.h>

#include <net/sock.h>

#include "nvmev.h"
#include "wop_host_ctrl.h"

#define WOP_HOST_CTRL_PATH_MAX (sizeof(((struct sockaddr_un *)0)->sun_path))
#define WOP_HOST_CTRL_TIMEOUT_MS 1000

struct wop_host_ctrl {
	struct socket *sock;
	struct mutex lock;
	char socket_path[WOP_HOST_CTRL_PATH_MAX];
	u16 ring_capacity;
	unsigned long timeout_jiffies;
};

static void wop_host_ctrl_close_locked(struct wop_host_ctrl *ctrl)
{
	if (ctrl->sock) {
		kernel_sock_shutdown(ctrl->sock, SHUT_RDWR);
		sock_release(ctrl->sock);
		ctrl->sock = NULL;
	}
}

static int wop_host_ctrl_connect_locked(struct wop_host_ctrl *ctrl)
{
	struct sockaddr_un addr;
	int ret;

	if (!ctrl->socket_path[0])
		return -ENODEV;
	if (ctrl->sock)
		return 0;

	ret = sock_create_kern(&init_net, AF_UNIX, SOCK_STREAM, 0, &ctrl->sock);
	if (ret < 0) {
		ctrl->sock = NULL;
		return ret;
	}

	memset(&addr, 0, sizeof(addr));
	addr.sun_family = AF_UNIX;
	strscpy(addr.sun_path, ctrl->socket_path, sizeof(addr.sun_path));

	ret = kernel_connect(ctrl->sock, (struct sockaddr *)&addr, sizeof(addr), 0);
	if (ret < 0) {
		wop_host_ctrl_close_locked(ctrl);
		return ret;
	}

	lock_sock(ctrl->sock->sk);
	ctrl->sock->sk->sk_rcvtimeo = ctrl->timeout_jiffies;
	ctrl->sock->sk->sk_sndtimeo = ctrl->timeout_jiffies;
	release_sock(ctrl->sock->sk);

	NVMEV_INFO("Connected WoP host control bridge to %s\n", ctrl->socket_path);

	return 0;
}

static int wop_host_ctrl_send_locked(struct wop_host_ctrl *ctrl,
				     const char *payload,
				     size_t length)
{
	struct kvec iov = {
		.iov_base = (void *)payload,
		.iov_len = length,
	};
	struct msghdr msg = {
		.msg_flags = MSG_NOSIGNAL,
	};
	int ret;

	ret = kernel_sendmsg(ctrl->sock, &msg, &iov, 1, length);
	if (ret < 0)
		return ret;
	if (ret != length)
		return -EIO;
	return 0;
}

static int wop_host_ctrl_recv_line_locked(struct wop_host_ctrl *ctrl,
					  char *buffer,
					  size_t buffer_len)
{
	size_t offset = 0;

	if (buffer_len == 0)
		return -EINVAL;

	while (offset + 1 < buffer_len) {
		struct kvec iov = {
			.iov_base = buffer + offset,
			.iov_len = 1,
		};
		struct msghdr msg = {
			.msg_flags = MSG_NOSIGNAL,
		};
		int ret = kernel_recvmsg(ctrl->sock, &msg, &iov, 1, 1, 0);
		if (ret == 0)
			return -ECONNRESET;
		if (ret < 0) {
			if (ret == -EINTR)
				continue;
			return ret;
		}

		if (buffer[offset] == '\n') {
			buffer[offset] = '\0';
			return 0;
		}

		offset += ret;
	}

	buffer[buffer_len - 1] = '\0';
	return -EOVERFLOW;
}

static int wop_host_ctrl_command_locked(struct wop_host_ctrl *ctrl,
					const char *payload,
					size_t payload_len,
					char *response,
					size_t response_len)
{
	int ret = 0;
	int attempt;

	for (attempt = 0; attempt < 2; attempt++) {
		ret = wop_host_ctrl_connect_locked(ctrl);
		if (ret < 0)
			break;

		ret = wop_host_ctrl_send_locked(ctrl, payload, payload_len);
		if (ret < 0) {
			wop_host_ctrl_close_locked(ctrl);
			continue;
		}

		ret = wop_host_ctrl_recv_line_locked(ctrl, response,
						     response_len);
		if (ret < 0) {
			wop_host_ctrl_close_locked(ctrl);
			continue;
		}

		return 0;
	}

	return ret;
}

static void sanitize_reason(char *text)
{
	size_t idx;

	if (!text)
		return;

	for (idx = 0; text[idx] != '\0'; ++idx) {
		switch (text[idx]) {
		case '"':
		case '\\':
		case '\n':
		case '\r':
		case '\t':
			text[idx] = ' ';
			break;
		default:
			break;
		}
	}
}

int wop_host_ctrl_create(const char *socket_path, u16 ring_capacity,
			 struct wop_host_ctrl **out_ctrl)
{
	struct wop_host_ctrl *ctrl;

	if (!out_ctrl)
		return -EINVAL;

	ctrl = kzalloc(sizeof(*ctrl), GFP_KERNEL);
	if (!ctrl)
		return -ENOMEM;

	mutex_init(&ctrl->lock);
	ctrl->ring_capacity = ring_capacity ? ring_capacity : 16;
	ctrl->timeout_jiffies = msecs_to_jiffies(WOP_HOST_CTRL_TIMEOUT_MS);
	if (socket_path && socket_path[0])
		strscpy(ctrl->socket_path, socket_path, sizeof(ctrl->socket_path));
	else
		ctrl->socket_path[0] = '\0';

	*out_ctrl = ctrl;
	return 0;
}

void wop_host_ctrl_destroy(struct wop_host_ctrl *ctrl)
{
	if (!ctrl)
		return;

	mutex_lock(&ctrl->lock);
	wop_host_ctrl_close_locked(ctrl);
	mutex_unlock(&ctrl->lock);

	kfree(ctrl);
}

bool wop_host_ctrl_ready(const struct wop_host_ctrl *ctrl)
{
	/* 仅当 socket_path 非空时视为可用，避免 (null) 也走 host_ctrl 路径 */
	return ctrl && ctrl->socket_path[0];
}

static bool response_ok(const char *response)
{
	return response && strstr(response, "\"status\":\"ok\"") != NULL;
}

static int parse_hex_field(const char *response, const char *key, u64 *value)
{
	const char *pos;
	const char *begin;
	const char *end;
	char buffer[32];
	size_t len;
	int ret;

	if (!response || !key || !value)
		return -EINVAL;

	pos = strstr(response, key);
	if (!pos)
		return -ENOENT;

	/* Move past key to the value */
	pos = strchr(pos, ':');
	if (!pos)
		return -EINVAL;

	begin = strchr(pos, '"');
	if (!begin)
		return -EINVAL;
	begin++;
	end = strchr(begin, '"');
	if (!end)
		return -EINVAL;

	len = min_t(size_t, end - begin, sizeof(buffer) - 1);
	memcpy(buffer, begin, len);
	buffer[len] = '\0';

	ret = kstrtoull(buffer, 0, value);
	return ret;
}

int wop_host_ctrl_ping(struct wop_host_ctrl *ctrl)
{
	static const char request[] = "{\"op\":\"ping\"}\n";
	char response[128];
	int ret;

	if (!ctrl)
		return -EINVAL;
	if (!ctrl->socket_path[0])
		return -ENODEV;

	mutex_lock(&ctrl->lock);
	ret = wop_host_ctrl_command_locked(ctrl,
					   request,
					   sizeof(request) - 1,
					   response,
					   sizeof(response));
	if (!ret && !response_ok(response))
		ret = -EIO;
	mutex_unlock(&ctrl->lock);
	return ret;
}

int wop_host_ctrl_axil_write(struct wop_host_ctrl *ctrl,
			     u32 addr, u32 data, u32 strb)
{
	char payload[160];
	char response[128];
	int len;
	int ret;

	if (!ctrl)
		return -EINVAL;
	if (!ctrl->socket_path[0])
		return -ENODEV;

	len = snprintf(payload, sizeof(payload),
		       "{\"op\":\"axil_write\",\"addr\":%u,"
		       "\"data\":%u,\"strb\":%u}\n",
		       addr, data, strb);
	if (len < 0 || len >= sizeof(payload))
		return -E2BIG;

	mutex_lock(&ctrl->lock);
	ret = wop_host_ctrl_command_locked(ctrl, payload, len,
					   response, sizeof(response));
	if (!ret && !response_ok(response))
		ret = -EIO;
	mutex_unlock(&ctrl->lock);
	return ret;
}

int wop_host_ctrl_axil_read(struct wop_host_ctrl *ctrl,
			    u32 addr, u32 *out_data)
{
	char payload[128];
	char response[160];
	u64 value;
	int len;
	int ret;

	if (!ctrl || !out_data)
		return -EINVAL;
	if (!ctrl->socket_path[0])
		return -ENODEV;

	len = snprintf(payload, sizeof(payload),
		       "{\"op\":\"axil_read\",\"addr\":%u}\n", addr);
	if (len < 0 || len >= sizeof(payload))
		return -E2BIG;

	mutex_lock(&ctrl->lock);
	ret = wop_host_ctrl_command_locked(ctrl, payload, len,
					   response, sizeof(response));
	if (!ret && !response_ok(response))
		ret = -EIO;
	if (!ret) {
		ret = parse_hex_field(response, "\"data\"", &value);
		if (!ret)
			*out_data = (u32)value;
	}
	mutex_unlock(&ctrl->lock);
	return ret;
}

int wop_host_ctrl_mem_write(struct wop_host_ctrl *ctrl,
			    u64 addr, const u64 data_qwords[4])
{
	char payload[256];
	char response[128];
	int len;
	int ret;

	if (!ctrl || !data_qwords)
		return -EINVAL;
	if (!ctrl->socket_path[0])
		return -ENODEV;

	len = snprintf(payload, sizeof(payload),
		       "{\"op\":\"mem_write\",\"addr\":%llu,"
		       "\"data0\":\"0x%016llx\",\"data1\":\"0x%016llx\","
		       "\"data2\":\"0x%016llx\",\"data3\":\"0x%016llx\"}\n",
		       addr,
		       data_qwords[0], data_qwords[1],
		       data_qwords[2], data_qwords[3]);
	if (len < 0 || len >= sizeof(payload))
		return -E2BIG;

	mutex_lock(&ctrl->lock);
	ret = wop_host_ctrl_command_locked(ctrl, payload, len,
					   response, sizeof(response));
	if (!ret && !response_ok(response))
		ret = -EIO;
	mutex_unlock(&ctrl->lock);
	return ret;
}

int wop_host_ctrl_mem_read(struct wop_host_ctrl *ctrl,
			   u64 addr, u64 out_qwords[4])
{
	char payload[160];
	char response[256];
	int len;
	int ret;
	int attempt;
	int idx;

	if (!ctrl || !out_qwords)
		return -EINVAL;
	if (!ctrl->socket_path[0])
		return -ENODEV;

	len = snprintf(payload, sizeof(payload),
		       "{\"op\":\"mem_read\",\"addr\":%llu}\n", addr);
	if (len < 0 || len >= sizeof(payload))
		return -E2BIG;

	mutex_lock(&ctrl->lock);
	for (attempt = 0; attempt < 2; attempt++) {
		ret = wop_host_ctrl_command_locked(ctrl, payload, len,
						   response, sizeof(response));
		if (ret)
			goto retry;

		if (!response_ok(response)) {
			ret = -EIO;
			goto retry;
		}

		for (idx = 0; idx < 4; idx++) {
			char key[16];
			u64 value;

			snprintf(key, sizeof(key), "\"data%d\"", idx);
			ret = parse_hex_field(response, key, &value);
			if (ret)
				goto retry;
			out_qwords[idx] = value;
		}
		ret = 0;
		break;
retry:
		NVMEV_ERROR("host_ctrl mem_read attempt %d failed rc=%d resp='%s'\n",
			    attempt + 1, ret, response);
		wop_host_ctrl_close_locked(ctrl);
	}
	mutex_unlock(&ctrl->lock);
	return ret;
}

int wop_host_ctrl_set_status(struct wop_host_ctrl *ctrl,
			     const char *status,
			     const char *reason)
{
	char payload[256];
	char response[256];
	char message[160];
	int written;
	int ret;

	if (!ctrl)
		return -EINVAL;
	if (!ctrl->socket_path[0])
		return -ENODEV;

	if (!status)
		status = "unknown";

	strscpy(message, reason ? reason : "", sizeof(message));
	sanitize_reason(message);

	mutex_lock(&ctrl->lock);

	written = snprintf(payload, sizeof(payload),
			   "{\"op\":\"set_status\",\"status\":\"%s\","
			   "\"reason\":\"%s\"}\n",
			   status, message);
	if (written >= sizeof(payload)) {
		ret = -E2BIG;
		goto out_unlock;
	}

	ret = wop_host_ctrl_command_locked(ctrl, payload, written,
					   response, sizeof(response));
	if (!ret && !response_ok(response))
		ret = -EIO;

out_unlock:
	mutex_unlock(&ctrl->lock);
	return ret;
}

int wop_host_ctrl_notify_cmd(struct wop_host_ctrl *ctrl,
			     const char *event,
			     u16 cmd_id,
			     u8 mode)
{
	char reason[96];

	if (!ctrl)
		return -EINVAL;
	if (!event)
		event = "event";

	snprintf(reason, sizeof(reason), "%s cmd=0x%04x mode=%u",
		 event, cmd_id, mode);
	return wop_host_ctrl_set_status(ctrl, event, reason);
}
