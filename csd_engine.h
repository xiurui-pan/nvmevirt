#ifndef CSD_ENGINE_H
#define CSD_ENGINE_H

#include "nvmev.h"

int nvmev_csd_init(struct nvmev_dev *dev);
void nvmev_csd_exit(struct nvmev_dev *dev);

/* Queue a snapshot of CSD vendor command for async processing */
bool nvmev_csd_queue_snapshot(struct nvmev_dev *dev,
			      const struct nvme_command *cmd_snapshot,
			      int sqid, int cqid, int sq_entry,
			      u64 nsecs_start);

#endif /* CSD_ENGINE_H */
