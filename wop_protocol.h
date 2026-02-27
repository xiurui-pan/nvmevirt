#ifndef __WOP_PROTOCOL_H__
#define __WOP_PROTOCOL_H__

#include <linux/byteorder/generic.h>
#include <linux/types.h>

#define WOP_DESC_RING_CAPACITY          16U
#define WOP_DESC_RING_SLOT_MASK         (WOP_DESC_RING_CAPACITY - 1U)
#define WOP_DESC_RING_BASE_ADDR         0x00300000ULL
#define WOP_DESC_RING_META_BYTES        0x00000020ULL
#define WOP_DESC_ENTRY_BYTES            0x00000020ULL
#define WOP_RESULT_STATUS_ENTRY_BYTES   0x00000020ULL
#define WOP_RESULT_STATUS_BASE_ADDR     0x00310000ULL
#define WOP_CTRL_BASE_ADDR              0x00280000ULL

#define TB_RING_CTRL_ADDR               0x0000ULL
#define TB_DESC_BASE_ADDR               0x0020ULL
#define TB_STATUS_BASE_ADDR             0x0040ULL
#define TB_ENTRY_STRIDE_BYTES           0x00000020ULL

#define TB_CTRL_CMD_ADDR                0x0000U
#define TB_CTRL_DESC_PTR_LO_ADDR        0x0008U
#define TB_CTRL_DESC_PTR_HI_ADDR        0x000CU

#define WOP_STATUS_PENDING              0x00000001U
#define WOP_STATUS_COMPLETE             0x00000002U
#define WOP_STATUS_ERROR                0x80000000U

struct wop_descriptor_cpu {
	u16 cmd_id;
	u8 mode;
	u8 flags;
	u64 tlwe_src_addr;
	u64 glwe_dst_addr;
	u64 gpu_shared_addr;
	u16 tlwe_words;
	u16 glwe_words;
};

struct wop_result_status_cpu {
	u64 timestamp_ns;
	u64 latency_ns;
	u32 error_code;
	u32 status;
	u16 cmd_id;
};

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

struct wop_ring_ctrl_host {
	__le16 head;
	__le16 tail;
	__le16 pending;
	__le16 capacity;
	__le32 busy_mask;
	__le32 doorbell_count;
	__le32 release_count;
	__le32 last_cmd_id;
	__le32 reserved[4];
} __packed;

static inline void wop_descriptor_cpu_from_host(const struct wop_descriptor_host *host,
						struct wop_descriptor_cpu *cpu)
{
	cpu->cmd_id = le16_to_cpu(host->cmd_id);
	cpu->mode = host->mode & 0x3;
	cpu->flags = host->flags;
	cpu->tlwe_src_addr = le64_to_cpu(host->tlwe_src_addr);
	cpu->glwe_dst_addr = le64_to_cpu(host->glwe_dst_addr);
	cpu->gpu_shared_addr = le64_to_cpu(host->gpu_shared_addr);
	cpu->tlwe_words = le16_to_cpu(host->tlwe_words);
	cpu->glwe_words = le16_to_cpu(host->glwe_words);
}

static inline void wop_descriptor_host_from_cpu(const struct wop_descriptor_cpu *cpu,
						struct wop_descriptor_host *host)
{
	host->cmd_id = cpu_to_le16(cpu->cmd_id);
	host->mode = cpu->mode & 0x3U;
	host->flags = cpu->flags;
	host->tlwe_src_addr = cpu_to_le64(cpu->tlwe_src_addr);
	host->glwe_dst_addr = cpu_to_le64(cpu->glwe_dst_addr);
	host->gpu_shared_addr = cpu_to_le64(cpu->gpu_shared_addr);
	host->tlwe_words = cpu_to_le16(cpu->tlwe_words);
	host->glwe_words = cpu_to_le16(cpu->glwe_words);
}

static inline void wop_result_status_host_from_cpu(const struct wop_result_status_cpu *cpu,
						   struct wop_result_status_host *host)
{
	host->timestamp_ns = cpu_to_le64(cpu->timestamp_ns);
	host->latency_ns = cpu_to_le64(cpu->latency_ns);
	host->error_code = cpu_to_le32(cpu->error_code);
	host->status = cpu_to_le32(cpu->status);
	host->cmd_id = cpu_to_le16(cpu->cmd_id);
	host->reserved0 = 0;
	host->reserved1 = 0;
}

static inline void wop_result_status_cpu_from_host(const struct wop_result_status_host *host,
						   struct wop_result_status_cpu *cpu)
{
	cpu->timestamp_ns = le64_to_cpu(host->timestamp_ns);
	cpu->latency_ns = le64_to_cpu(host->latency_ns);
	cpu->error_code = le32_to_cpu(host->error_code);
	cpu->status = le32_to_cpu(host->status);
	cpu->cmd_id = le16_to_cpu(host->cmd_id);
}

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
static inline void wop_pack_desc_qwords(u64 out_qwords[4],
					u16 cmd_id,
					u8 mode,
					u8 flags,
					u64 tlwe_src_addr,
					u64 glwe_dst_addr,
					u64 gpu_shared_addr,
					u16 tlwe_words,
					u16 glwe_words)
{
	out_qwords[0] = ((gpu_shared_addr & 0xFFFFFFULL) << 40) |
			((u64)tlwe_words << 24) |
			((u64)glwe_words << 8) |
			(u64)flags;

	out_qwords[1] = ((glwe_dst_addr & 0xFFFFFFULL) << 40) |
			((gpu_shared_addr >> 24) & 0xFFFFFFFFFFULL);

	out_qwords[2] = ((tlwe_src_addr & 0xFFFFFFULL) << 40) |
			((glwe_dst_addr >> 24) & 0xFFFFFFFFFFULL);

	out_qwords[3] = ((u64)cmd_id << 48) |
			((u64)(mode & 0x3U) << 46) |
			((tlwe_src_addr >> 24) & 0xFFFFFFFFFFULL);
}

static inline void wop_unpack_desc_qwords(const u64 qwords[4],
					  struct wop_descriptor_cpu *desc)
{
	u64 q0 = qwords[0];
	u64 q1 = qwords[1];
	u64 q2 = qwords[2];
	u64 q3 = qwords[3];
	u64 gpu_shared_low24;
	u64 gpu_shared_high40;
	u64 glwe_low24;
	u64 glwe_high40;
	u64 tlwe_low24;
	u64 tlwe_high40;

	desc->cmd_id = (u16)((q3 >> 48) & 0xFFFFULL);
	desc->mode = (u8)((q3 >> 46) & 0x3ULL);
	desc->flags = (u8)(q0 & 0xFFULL);
	desc->glwe_words = (u16)((q0 >> 8) & 0xFFFFULL);
	desc->tlwe_words = (u16)((q0 >> 24) & 0xFFFFULL);

	gpu_shared_low24 = (q0 >> 40) & 0xFFFFFFULL;
	gpu_shared_high40 = q1 & 0xFFFFFFFFFFULL;
	desc->gpu_shared_addr = gpu_shared_low24 | (gpu_shared_high40 << 24);

	glwe_low24 = (q1 >> 40) & 0xFFFFFFULL;
	glwe_high40 = q2 & 0xFFFFFFFFFFULL;
	desc->glwe_dst_addr = glwe_low24 | (glwe_high40 << 24);

	tlwe_low24 = (q2 >> 40) & 0xFFFFFFULL;
	tlwe_high40 = q3 & 0xFFFFFFFFFFULL;
	desc->tlwe_src_addr = tlwe_low24 | (tlwe_high40 << 24);
}

static inline void wop_pack_status_qwords(u64 out_qwords[4],
					  u16 cmd_id,
					  u32 status,
					  u32 error_code,
					  u64 latency_ns,
					  u64 timestamp_ns,
					  u16 reserved0,
					  u32 reserved1)
{
	out_qwords[0] = ((u64)cmd_id << 48) |
			((u64)reserved0 << 32) |
			(u64)reserved1;
	out_qwords[1] = ((u64)error_code << 32) | (u64)status;
	out_qwords[2] = latency_ns;
	out_qwords[3] = timestamp_ns;
}

static inline void wop_unpack_status_qwords(const u64 qwords[4],
					    struct wop_result_status_cpu *status,
					    u16 *reserved0,
					    u32 *reserved1)
{
	u64 q0 = qwords[0];
	u64 q1 = qwords[1];

	status->cmd_id = (u16)((q0 >> 48) & 0xFFFFULL);
	status->status = (u32)(q1 & 0xFFFFFFFFULL);
	status->error_code = (u32)((q1 >> 32) & 0xFFFFFFFFULL);
	status->latency_ns = qwords[2];
	status->timestamp_ns = qwords[3];

	if (reserved0)
		*reserved0 = (u16)((q0 >> 32) & 0xFFFFULL);
	if (reserved1)
		*reserved1 = (u32)(q0 & 0xFFFFFFFFULL);
}

static inline u32 wop_unpack_status_field(const u64 qwords[4])
{
	return (u32)(qwords[1] & 0xFFFFFFFFULL);
}

static inline u16 wop_unpack_status_cmd_id(const u64 qwords[4])
{
	return (u16)((qwords[0] >> 48) & 0xFFFFULL);
}

#endif /* __WOP_PROTOCOL_H__ */
