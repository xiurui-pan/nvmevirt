// SPDX-License-Identifier: GPL-2.0-only

#ifndef _NVMEVIRT_CSD_ENGINE_H
#define _NVMEVIRT_CSD_ENGINE_H

#include <linux/types.h>

struct nvmev_dev;
struct nvmev_request;
struct nvmev_result;

/* Minimal CSD descriptor placeholder (aligned with WoP unified PBS) */
struct nvmev_csd_desc {
	u16 cmd_id;
	u16 tlwe_words;   /* pre-KS words (clamped: 20500/1025/513) */
	u16 glwe_words;   /* WoKS result words (default 2049) */
	u8  flags;        /* bit7: step5_only */
};

int nvmev_csd_init(struct nvmev_dev *dev);
void nvmev_csd_exit(struct nvmev_dev *dev);
bool nvmev_csd_handle_cmd(struct nvmev_dev *dev,
			struct nvmev_request *req,
			struct nvmev_result *ret);

#endif /* _NVMEVIRT_CSD_ENGINE_H */
