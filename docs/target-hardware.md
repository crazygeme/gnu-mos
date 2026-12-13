# ThinkBook 14 G8 IRL Hardware

The target platform is a Lenovo ThinkBook 14 G8 IRL, model 21SG, with an Intel
Core 5 220H processor and 16 logical processors. The MOS processor inventory
supports at most 32 logical processors. The QEMU launcher configures eight
virtual processors.

| Component | Hardware identity | MOS implementation |
| --- | --- | --- |
| Integrated graphics | Intel Raptor Lake-P, PCI `8086:a7aa`, subsystem `17aa:3fa0` | Multiboot RGB boot display; native render-node initialization for revision `04`, with firmware authentication and protected initialization submissions. Application acceleration requires successful hardware initialization and compatible i915 interfaces. |
| Internal keyboard | i8042 translated PS/2 keyboard | PS/2 keyboard driver and shared console input adapter. |
| Wireless keyboard and mouse | Logitech receiver, USB `046d:c534` | xHCI and HID boot-protocol keyboard/mouse drivers. |
| Touchpad controller | Intel LPSS I2C0, PCI `8086:51e8`, subsystem `17aa:3862` | Board-specific DesignWare I²C transport with polled HID input. |
| Touchpad | Goodix GXTP5100, HID `27c6:01e0` | I²C address `0x5d`, HID descriptor register `0x0001`; relative pointer input from mouse reports or one active contact in precision-touchpad reports. |
| Audio controller | Intel cAVS, PCI `8086:51ca`, subsystem `17aa:3878` | HDA-link DMA playback through the ALC257 analog codec. |
| Audio codec | Realtek ALC257, codec ID `10ec0257` | Stereo 48 kHz signed 16-bit PCM, internal speaker and headphone output. |
| Internal storage | YMTC NVMe, PCI `1e49:1083` | NVMe storage driver. |

## Display and GPU interfaces

The boot display consumes a 32-bit XRGB8888 framebuffer supplied through
Multiboot. The firmware establishes the display mode; the kernel maps the
reported physical framebuffer, pitch, and dimensions. This interface provides
console drawing and does not provide GPU command execution or mode switching.

The configured Mesa package builds the VirGL and Iris Gallium drivers, and the
Venus and ANV Vulkan drivers. Intel media-driver 25.2.6 uses GmmLib 22.8.2 and
libva 2.22.0 for the Intel VA-API backend.
The x64 Intel driver matches PCI vendor `8086` and revision `04` for the
following devices. The subsystem identifier does not participate in matching.

| Device | Display version | GuC | DMC | Combo PHY |
| --- | --- | --- | --- | --- |
| Raptor Lake-P `a7aa` | 13 | `adlp_guc_70.bin` | `adlp_dmc.bin` | A, B |
| Raptor Lake-S `a788` | 12 | `tgl_guc_70.bin` | `adls_dmc_ver2_01.bin` | A |

The x64 driver identifies an Intel SR-IOV virtual function through BAR0
`VF_CAP` before requesting forcewake. The VF uses GuC VF ABI 1.1 and PF
relay ABI 1.0. The driver restricts GGTT bindings to the allocated VF range
and uses serialized GuC submission for render and copy contexts. The PF
owns firmware, power management and display registers. The VF publishes
`renderD128` after both engine initialization batches complete. A failed
VF initialization leaves this node available to virtio. The serial log
records the initialization result.

For a physical function, the intel-gpu-firmware package supplies DMC, GuC, and HuC firmware. Its
postscript creates uncompressed i915 firmware paths under `/usr/lib/firmware`.
The Intel PCI driver initializes after the root filesystem is mounted. Both
devices use `tgl_huc.bin`. Raptor Lake-P accepts `adlp_dmc_ver2_16.bin`
when `adlp_dmc.bin` is absent. GuC 70 and HuC 7 CSS
images require 256-byte signatures. The driver configures WOPCM, loads HuC,
submits initialization batches, captures saved engine contexts, starts GuC,
and authenticates HuC through shared command transport buffers. The render
node `/dev/dri/renderD128` is published only after these operations succeed.
A render device number already registered by another driver prevents Intel
node publication. The render endpoint exposes native i915 command submission;
the boot console uses the Multiboot framebuffer independently. A usable native
scanout head also publishes `/dev/dri/card0`. Display failures retain the render
endpoint and report their error codes through the kernel log.

The display controller reads VBT port descriptions from ACPI OpRegion, including
physical and relative raw-VBT pointers. Port descriptions identify AUX routing,
internal panels, Type-C capabilities, link limits, and panel power sequencers.
Initialization retains unfused pipe power wells, disables panel self refresh,
uploads DMC program RAM with readback verification, and reads DPCD and EDID from
active DisplayPort SST connectors. Per-connector status records AUX, link, and
EDID errors. Display initialization errors are logged independently of render
initialization. Deep display power states remain disabled after DMC replacement.

Display version 12 uses a chain of power wells, a main DMC and a pipe A
DMC, and two shared display buffer slices with global block indices. Display
version 13 uses individual pipe wells, per-pipe DMC firmware, and four display
buffer slices. The display page table control is programmed on version 13.

The internal scanout interface binds linear, X-tiled, and Y-tiled XRGB8888
buffers with 16-KiB GGTT alignment. Native timing commits program progressive
timings, DisplayPort M/N ratios, programmable arbitration, and display
watermarks within the established link and CDCLK bandwidth. PCODE supplies
memory latency and SAGV blocking time. Live surface registers and hardware
frame counters confirm flip retirement. Pending or active buffers retain their
mappings across timeouts and failed register operations. Scanout layout pins
prevent tiling changes before hardware fence programming. Panning retains
separate old and replacement views until scanout retirement.

The primary DRM interface provides resource, connector, encoder, CRTC, plane,
property, EDID, and framebuffer queries; linear dumb buffers; shared GEM-backed
framebuffers; and hardware-confirmed page-flip events. Atomic properties cover
CRTC activity, immutable mode blobs, connector routing, primary planes, and
ARGB8888 cursor planes. Atomic submissions validate all selected objects before
hardware programming, support TEST_ONLY and queued nonblocking execution, and
retain previous state for rollback. Mode blobs retain references independently
of their creating file. DPMS and CRTC disable stop the pipe and panel backlight
while retaining the selected PHY, PLL, and panel power. Hardware cursors support
64-, 128-, and 256-pixel widths and heights from eight pixels through the cursor
width. Additional DDB slices are powered for native cursor allocations as
required. Active framebuffers cannot be removed until replaced. Native scanout
retains buffer storage across GEM handle and DRM client closure. Connector
polling emits DRM HOTPLUG uevents for changes to acquired DisplayPort connectors.

Cold display-clock initialization, routing to inactive connectors, HDMI output,
and Type-C PHY programming are not implemented. Mode replacement therefore
requires an acquired DisplayPort SST pipe and an established link clock. Source
rectangles use integer pixel coordinates without primary-plane scaling.

DisplayPort training implements 8b/10b clock recovery, channel equalization,
TPS1 through TPS4, indexed eDP link rates, receiver adjustment requests, and
bounded retries. The listed combo PHYs support electrical coefficient programming
for ordinary and low-voltage links. The connector link-status property can
retrain these ports using the established PLL and lane configuration. Failed
training disables receiver training and retains source idle.

The native Intel memory subsystem uses MOS physical-page allocation and locks.
It provides reference-counted buffer objects, four-level 48-bit GPU page tables,
scratch mappings, page permissions, and GGTT range allocation. Active GPU address
spaces retain their backing storage and reject translation changes. Translation
activation requires an engine synchronization callback. GGTT invalidation failures
retain buffer references until successful teardown. The i915 render interface exposes these resources after successful hardware
initialization.
The kernel initializes PAT on each processor and supports write-combining page
attributes with synchronized kernel aliases.

The Intel backend contains Raptor Lake-P and Raptor Lake-S register access, reference-counted
forcewake domains, media-engine fuse discovery, GPU PAT and MOCS programming, and GGTT
and PPGTT invalidation. The command ring uses write-combining pages, validates
consumer progression, preserves a 64-byte guard, and aligns submitted tails to
eight bytes. Gen12 logical context images support render, copy, VCS0, VCS2,
and VECS0 register layouts with 48-bit PPGTT descriptors. The execution backend
provides status-page initialization, single-context execlist register submission,
and Gen12 context-status record parsing. Callers retain GPU mappings and backing
storage until context retirement or a successful full GT reset. A failed reset
retains GPU-addressable storage. The scheduler processes context-status records at
one-millisecond intervals and enforces context ordering, object dependencies,
priorities, and a 30-second execution timeout. Persistent context images retain
GPU-saved rendering state between submissions. Each submission receives an
independent snapshot of its GPU address space.

The internal i915 client implements GEM creation, CPU transfers, shared mappings,
cache policy, contexts, VMs, hardware-information queries, and execution-buffer
placement and relocation. Fixed GPU addresses support exchanges between
submissions. GPU mappings reserve optional padding and reclaim empty page tables
on unbind. CPU waits release the device transaction lock while retaining buffer
references. Native GEM files retain physical storage independently of client
handles and provide shared-buffer import and export between Intel clients.

Binary and timeline synchronization objects support signals, resets, waits,
queries, point transfers, and file-descriptor sharing. Exported synchronization
files report readiness from the referenced execution fences. Merged fences
require every constituent fence to complete. Fence information includes status
and completion timestamps. Deadline hints order ready jobs within a priority
level without changing context ordering.
Synchronization-object eventfd registrations signal once on fence completion
or point availability. Registrations retain synchronization state across DRM
client closure and are cancelled when the eventfd description closes.

The DRM file interface provides driver identification, capabilities, GEM ioctl
dispatch, mmap backing files, and PRIME sharing between native Intel clients.
HuC status is read from hardware and invalidated by a subsequent GT reset.
Gen12 context descriptors and status records translate between i915 interface
classes and hardware classes.

GT MSI handling acknowledges both interrupt banks and decodes render, copy,
video, enhancement, and GuC identities. Hardware interrupt handlers publish
events without entering the submission scheduler. The worker drains firmware
events and resets the GT on transport or engine failure. Recovery reinitializes
the scheduler, engine contexts, hardware fences, and authenticated firmware.
Recovery permits at most three attempts within 60 seconds; unsuccessful recovery
leaves submission disabled. Reset statistics retain separate counts for
executing and queued jobs; failed reset retries do not duplicate these counts.

GGTT takeover preserves inherited linear RGB plane, cursor, hardware-fence,
and boot framebuffer fetch ranges. Tiled, compressed, rotated, or
YUV inherited planes prevent takeover. Address overflow or insufficient free
GGTT space prevents render-node publication. Firmware mappings outside the
reserved scanout range are reclaimed only under an execution claim following
a successful GT reset.
CPU aperture mappings use native X/Y hardware detiling fences. Tiled-row
padding maps private zero pages and remains reserved across failed invalidation.

PCI MSI supports one message per capability, a physical BSP destination, and
32-bit or 64-bit message-address capabilities. MSI-X is not provided.

## Input

The touchpad driver matches the Intel LPSS controller and Lenovo subsystem
identity, and verifies the Goodix vendor and product in the HID descriptor.
The firmware resource values are specific to this platform. The transport uses
bounded polling transactions and enables Precision Touchpad input mode.
Pointer motion and the primary physical button are forwarded through the
shared mouse interface. Multitouch events, gesture recognition, palm policy,
and tap-to-click are not exposed through this adapter.

The Logitech receiver uses HID boot protocol. Consumer-control and vendor
HID++ reports are outside the boot-protocol interface.

## Audio

The HDA driver uses codec DAC nodes `0x02` and `0x03`, speaker pin `0x14`, and
headphone pin `0x21`. Playback uses a bounded DMA ring and polled hardware
position. The ALSA endpoints are `/dev/snd/controlC0` and
`/dev/snd/pcmC0D0p`; OSS playback and mixer access use `/dev/dsp` and `/dev/mixer`.
The card identifies itself as `MOSHDA`, with the name `Intel HDA ALC257`.

DSP firmware execution, digital microphone capture, HDMI/DisplayPort audio,
and automatic speaker muting on headphone insertion are not implemented.
Both analog output paths are enabled. ALSA format conversion uses the
configured `plug` interface.

## Device addressing

PCI devices may expose MMIO resources above 4 GiB. The x64 kernel maps such
resources through supervisor-only, uncached kernel aliases. xHCI, NVMe, HDA,
and LPSS I²C use these mappings. The x86 kernel requires resources within its
32-bit device-address window.
