# NVMeVirt

## Introduction

NVMeVirt is a versatile software-defined virtual NVMe device. It is implemented as a Linux kernel module providing the system with a virtual NVMe device of various kinds. Currently, NVMeVirt supports conventional SSDs, NVM SSDs, ZNS SSDs, etc. The device is emulated at the PCI layer, presenting a native NVMe device to the entire system. Thus, NVMeVirt has the capability not only to function as a standard storage device, but also to be utilized in advanced storage configurations, such as NVMe-oF target offloading, kernel bypassing, and PCI peer-to-peer communication.

### WoP Host Control bridge (development helper)

For WoP PBS integration experiments, the repository includes `tools/wop_host_bridge.py`. When the environment variable `NVMEVIRT_HOST_CTRL_SOCKET` points to the testbench AXI-Lite DPI socket (e.g. `/tmp/wop_host_ctrl.sock`), higher-level simulators can import this helper to translate WoP descriptors into the JSON protocol understood by the HDL testbench. This script mirrors the behaviour of the Python doorbell stub used in the FPGA project but does not change the kernel module on its own.

```bash
export NVMEVIRT_HOST_CTRL_SOCKET=/tmp/wop_host_ctrl.sock
python3 tools/wop_host_bridge.py --help
```

Future work will wire vendor-specific commands (0xC0+) to the bridge so that NVMeVirt can drive the WoP accelerator path directly.

- ### CSD/GPU passthrough profile (experimental)

- Kernel module accepts `profile_name=d7p5510` to approximate Intel D7-P5510 latency/bandwidth (seq R~6.5GB/s, W~3.4GB/s, 4K R typ ~82µs, W typ ~15µs). Defaults remain unchanged if not set; you may also set `profile_overrides="rd=...,rt=...,rtail=...,wd=...,wt=...,wtail=...,units=...,shift=..."` to tweak timings at load time.
- Vendor-specific opcode `0xC0` is consumed by the in-kernel CSD engine. Command layout: `cdw10[15:0]=tlwe_words`, `cdw10[31:16]=glwe_words`, `cdw11[1:0]=mode(0=VP/CB,1=BE,2=CB,3=FunctionEval)`, `cdw11[7:2]=flags` (bit7 keeps `step5_only` semantics), optional `cdw12` adds extra cycles. Lengths are clamped to RTL defaults (VP 20500, BE 1025, step5-only 513; result max 2049). PRP1/PRP2 carry TLWE source and GLWE destination; data copy is enabled (no `skip_copy`), so buffers in the reserved memmap will be read/written as on real hardware. Engine models a fixed 256-cycle flush plus 5ns/cycle fabric and sets completion latency accordingly.
- Host-control bridge: if `host_ctrl_socket_path` is set, a descriptor/status doorbell is issued to `/tmp/wop_host_ctrl.sock` (default in tools). Bounce buffers now live in the memmap storage window (memmap_start + 1MB) to avoid clobbering NVMe BAR/doorbells; PRP2 inside the memmap is used directly when possible. Important: do not write TLWE payload at `memmap_start` (first 1MB is BAR/doorbells/MSI-X); stage it in the storage window (e.g. `memmap_start+2MB`). A software backend (`tools/csd_sw_backend.py`) mirrors the JSON protocol, pulls TLWE from PRP1 via `/dev/mem`, runs `cpu_reference_runner`, and writes GLWE back to PRP2. Run as root:
  ```bash
  sudo ./tools/csd_sw_backend.py \
    --socket /tmp/wop_host_ctrl.sock \
    --keyset ../hpu_fpga_fin/tmp_assets/wop_keyset.bin \
    --cpu-runner ../hpu_fpga_fin/sw/gpu_runtime_service/build-clean/cpu_reference_runner
  ```
  - OpenSSD/FTL no-hardware emulation: set `CSD_FTL_EMU=1` to enable a lightweight OpenSSD-like FTL staging model and ring(doorbell/ACK) logs in the backend (`[FTL_EMU]` / `[DESC_RING]`).
  Ensure `host_ctrl_socket_path=/tmp/wop_host_ctrl.sock` is passed when loading `nvmev.ko`. This backend is a drop-in for early end-to-end validation; GPU/P2P paths remain unchanged.
- Quick e2e (CPU backend): prepare TLWE data, then run
  ```bash
  TLWE_FILE=/path/to/tlwe.bin OUT_GLWE=/tmp/csd_glwe_out.bin \
    GOLDEN=/path/to/golden_glwe.bin \
    ./tools/csd_e2e_smoke.sh /dev/nvme3n1
  ```
  It reloads the module, starts the software backend, sends opcode 0xC0 (tlwe_words=513, glwe_words=2049 by default), saves GLWE to OUT_GLWE, optional golden compare, tails dmesg, and cleans up.
- Regression matrix (protocol/strict/soak):
  ```bash
  TLWE_FILE=/path/to/tlwe.bin DEV=/dev/nvme3n1 DRY_RUN=0 \
    ./tools/csd_regression_matrix.sh
  ```
  Use `SOAK_ITERS=<N>` for long-run loops and `DRY_RUN=1` to print planned commands only.
- Runtime override: `profile_overrides="rd=2000,rt=630,rtail=80000,wd=2000,wt=1200,wtail=13000,units=8,shift=12"` lets you tune delay/time/trailing and io_unit geometry without rebuilding. Overrides apply after `profile_name`.

Helpers:
- `tools/fio_d7p5510.fio` — fio job set mirroring the calibration mix (QD1/32 randread, randwrite, 128K seq R/W).
- `tools/csd_vendor_test.sh` — sends a vendor 0xC0 io-passthru via nvme-cli; environment variables TLWE_WORDS/GLWE_WORDS/MODE/FLAGS/EXTRA_CYCLES adjust payload.

Prerequisite (official path): reserve a physical memory chunk for BAR/storage, e.g. append to GRUB:
```
GRUB_CMDLINE_LINUX="memmap=64M\$0x90000000"
sudo update-grub && sudo reboot
```
Then load:
```
sudo insmod ./nvmev.ko memmap_start=0x90000000 memmap_size=64M profile_name=d7p5510
```

Further details on the design and implementation of NVMeVirt can be found in the following papers.
- [NVMeVirt: A Versatile Software-defined Virtual NVMe Device (FAST 2023)](https://www.usenix.org/conference/fast23/presentation/kim-sang-hoon)
- [Empowering Storage Systems Research with NVMeVirt: A Comprehensive NVMe Device Emulator (Transactions on Storage 2023)](https://dl.acm.org/doi/full/10.1145/3625006)

Please feel free to contact us at [nvmevirt@gmail.com](mailto:nvmevirt@gmail.com) if you have any questions or suggestions. Also you can raise an issue anytime for bug reports or discussions.

We encourage you to cite our paper at FAST 2023 as follows:
```
@InProceedings{NVMeVirt:FAST23,
  author = {Sang-Hoon Kim and Jaehoon Shim and Euidong Lee and Seongyeop Jeong and Ilkueon Kang and Jin-Soo Kim},
  title = {{NVMeVirt}: A Versatile Software-defined Virtual {NVMe} Device},
  booktitle = {Proceedings of the 21st USENIX Conference on File and Storage Technologies (USENIX FAST)},
  address = {Santa Clara, CA},
  month = {February},
  year = {2023},
}
```


## Installation

### Linux kernel requirement

The recommended Linux kernel version is v5.15.x and higher (tested on Linux vanilla kernel v5.15.37 and Ubuntu kernel v5.15.0-58-generic).

### Reserving physical memory

A part of the main memory should be reserved for the storage of the emulated NVMe device. To reserve a chunk of physical memory, add the following option to `GRUB_CMDLINE_LINUX` in `/etc/default/grub` as follows:

```bash
GRUB_CMDLINE_LINUX="memmap=64G\\\$128G"
```

This example will reserve 64GiB of physical memory chunk (out of the total 192GiB physical memory) starting from the 128GiB memory offset. You may need to adjust those values depending on the available physical memory size and the desired storage capacity.

After changing the `/etc/default/grub` file, you are required to run the following commands to update `grub` and reboot your system.

```bash
$ sudo update-grub
$ sudo reboot
```

### Compiling `nvmevirt`

Please download the latest version of `nvmevirt` from Github:

```bash
$ git clone https://github.com/snu-csl/nvmevirt
```

`nvmevirt` is implemented as a Linux kernel module. Thus, the kernel headers should be installed in the `/lib/modules/$(shell uname -r)` directory to compile `nvmevirt`.

Currently, you need to select the target device type by manually editing the `Kbuild`. You may find the following lines in the `Kbuild`, which imply that NVMeVirt is currently configured for emulating NVM(Non-Volatile Memory) SSD (such as Intel Optane SSD). You may uncomment other one to change the target device type. Note that you can select one device type at a time.

```Makefile
# Select one of the targets to build
CONFIG_NVMEVIRT_NVM := y
#CONFIG_NVMEVIRT_SSD := y
#CONFIG_NVMEVIRT_ZNS := y
#CONFIG_NVMEVIRT_KV := y
```

You may find the detailed configuration parameters for conventional SSD and ZNS SSD from `ssd_config.h`.

Build the kernel module by running the `make` command in the `nvmevirt` source directory.
```bash
$ make
make -C /lib/modules/5.15.37/build M=/path/to/nvmev modules
make[1]: Entering directory '/path/to/linux-5.15.37'
  CC [M]  /path/to/nvmev/main.o
  CC [M]  /path/to/nvmev/pci.o
  CC [M]  /path/to/nvmev/admin.o
  CC [M]  /path/to/nvmev/io.o
  CC [M]  /path/to/nvmev/dma.o
  CC [M]  /path/to/nvmev/simple_ftl.o
  LD [M]  /path/to/nvmev/nvmev.o
  MODPOST /path/to/nvmev/Module.symvers
  CC [M]  /path/to/nvmev/nvmev.mod.o
  LD [M]  /path/to/nvmev/nvmev.ko
  BTF [M] /path/to/nvmev/nvmev.ko
make[1]: Leaving directory '/path/to/linux-5.15.37'
$
```

### Using `nvmevirt`

`nvmevirt` is configured to emulate the NVM SSD by default. You can attach an emulated NVM SSD in your system by loading the `nvmevirt` kernel module as follows:

```bash
$ sudo insmod ./nvmev.ko \
  memmap_start=128G \       # e.g., 1M, 4G, 8T
  memmap_size=64G   \       # e.g., 1M, 4G, 8T
  cpus=7,8                  # List of CPU cores to process I/O requests (should have at least 2)
```

In the above example, `memmap_start` and `memmap_size` indicate the relative offset and the size of the reserved memory, respectively. Those values should match the configurations specified in the `/etc/default/grub` file shown earlier. In addition, the `cpus` option specifies the id of cores on which I/O dispatcher and I/O worker threads run. You have to specify at least two cores for this purpose: one for the I/O dispatcher thread, and one or more cores for the I/O worker thread(s).

It is highly recommended to use the `isolcpus` Linux command-line configuration to avoid schedulers putting tasks on the CPUs that NVMeVirt uses:

```bash
GRUB_CMDLINE_LINUX="memmap=64G\\\$128G isolcpus=7,8"
```

When you are successfully load the `nvmevirt` module, you can see something like these from the system message.

```log
$ sudo dmesg
[  144.812917] nvme nvme0: pci function 0001:10:00.0
[  144.812975] NVMeVirt: Successfully created virtual PCI bus (node 1)
[  144.813911] NVMeVirt: nvmev_proc_io_0 started on cpu 7 (node 1)
[  144.813972] NVMeVirt: Successfully created Virtual NVMe device
[  144.814032] NVMeVirt: nvmev_dispatcher started on cpu 8 (node 1)
[  144.822075] nvme nvme0: 48/0/0 default/read/poll queues
```

If you encounter a kernel panic in `__pci_enable_msix()` or in `nvme_hwmon_init()` during `insmod`, it is because the current implementation of `nvmevirt` is not compatible with IOMMU. In this case, you can either turn off Intel VT-d or IOMMU in BIOS, or disable the interrupt remapping using the grub option as shown below:

```bash
GRUB_CMDLINE_LINUX="memmap=64G\\\$128G intremap=off"
```

Now the emulated `nvmevirt` device is ready to be used as shown below. The actual device number (`/dev/nvme0`) can vary depending on the number of real NVMe devices in your system.


```bash
$ ls -l /dev/nvme*
crw------- 1 root root 242, 0 Feb 22 14:13 /dev/nvme0
brw-rw---- 1 root disk 259, 5 Feb 22 14:13 /dev/nvme0n1
```

## Contributing
When contributing to this repository, please first discuss the change you wish to make via [issues](https://github.com/snu-csl/nvmevirt/issues) or email(nvmevirt@gmail.com) before making a change.

### Pull Requests
1. Create a personal fork of the project on Github.
2. Clone the fork on your local machine.
3. Implement/fix your feature, comment your code.
4. Follow the code style of this project, including indentation.
5. Run tests using [nvmev-evaluation](https://github.com/snu-csl/nvmev-evaluation).
6. From your fork open a pull request in our `main` branch!
7. Please wait for the maintainer's review.


## License

NVMeVirt is offered under the terms of the GNU General Public License version 2 as published by the Free Software Foundation. More information about this license can be found [here](https://www.gnu.org/licenses/old-licenses/gpl-2.0.en.html).

Priority queue implementation [`pqueue/`](pqueue/) is offered under the terms of the BSD 2-clause license (GPL-compatible). (Copyright (c) 2014, Volkan Yazıcı <volkan.yazici@gmail.com>. All rights reserved.)
