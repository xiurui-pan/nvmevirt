#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <getopt.h>
#include <linux/nvme_ioctl.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/stat.h>
#include <sys/types.h>
#include <unistd.h>

static void die(const char *msg) {
    perror(msg);
    exit(EXIT_FAILURE);
}

int main(int argc, char **argv) {
    const char *dev = "/dev/nvme3n1";
    const char *tlwe_path = NULL;
    const char *out_path = "/tmp/csd_glwe_out.bin";
    unsigned tlwe_words = 513;
    unsigned glwe_words = 2049;
    unsigned mode = 1;
    unsigned flags = 0;
    unsigned extra = 0;
    unsigned nsid = 1;
    int opt;
    while ((opt = getopt(argc, argv, "d:t:o:T:G:m:f:e:n:")) != -1) {
        switch (opt) {
        case 'd': dev = optarg; break;
        case 't': tlwe_path = optarg; break;
        case 'o': out_path = optarg; break;
        case 'T': tlwe_words = strtoul(optarg, NULL, 0); break;
        case 'G': glwe_words = strtoul(optarg, NULL, 0); break;
        case 'm': mode = strtoul(optarg, NULL, 0); break;
        case 'f': flags = strtoul(optarg, NULL, 0); break;
        case 'e': extra = strtoul(optarg, NULL, 0); break;
        case 'n': nsid = strtoul(optarg, NULL, 0); break;
        default:
            fprintf(stderr, "Usage: %s -t tlwe.bin [-o out.bin] [-d /dev/nvmeXnY] [-T tlwe_words] [-G glwe_words] [-m mode] [-f flags] [-e extra] [-n nsid]\n", argv[0]);
            return 1;
        }
    }
    if (!tlwe_path) {
        fprintf(stderr, "tlwe file required\n");
        return 1;
    }

    size_t tlwe_bytes = (size_t)tlwe_words * 8;
    size_t glwe_bytes = (size_t)glwe_words * 8;

    FILE *ft = fopen(tlwe_path, "rb");
    if (!ft) die("open tlwe");
    void *tlwe_buf = NULL;
    if (posix_memalign(&tlwe_buf, 4096, tlwe_bytes)) die("alloc tlwe");
    if (fread(tlwe_buf, 1, tlwe_bytes, ft) != tlwe_bytes) die("read tlwe");
    fclose(ft);

    void *glwe_buf = NULL;
    if (posix_memalign(&glwe_buf, 4096, glwe_bytes)) die("alloc glwe");
    memset(glwe_buf, 0, glwe_bytes);

    int fd = open(dev, O_RDONLY);
    if (fd < 0) die("open dev");

    struct nvme_passthru_cmd64 cmd = {0};
    cmd.opcode = 0xC0;
    cmd.nsid = nsid;
    cmd.cdw10 = ((glwe_words & 0xFFFF) << 16) | (tlwe_words & 0xFFFF);
    cmd.cdw11 = (mode & 0x3) | ((flags & 0xFF) << 0);
    cmd.cdw12 = extra;
    cmd.addr = (unsigned long)tlwe_buf;
    cmd.data_len = tlwe_bytes;
    cmd.metadata = (unsigned long)glwe_buf; // used as PRP2
    cmd.metadata_len = glwe_bytes;
    cmd.timeout_ms = 120000;

    if (ioctl(fd, NVME_IOCTL_IO64_CMD, &cmd) < 0) die("ioctl");
    close(fd);

    FILE *fo = fopen(out_path, "wb");
    if (!fo) die("open out");
    if (fwrite(glwe_buf, 1, glwe_bytes, fo) != glwe_bytes) die("write out");
    fclose(fo);

    free(tlwe_buf);
    free(glwe_buf);
    printf("OK wrote %s\n", out_path);
    return 0;
}
