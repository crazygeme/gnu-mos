# Live ISO Packaging

`./lfs iso` packages the installed x64 system image as an ISO with BIOS and
x86-64 UEFI El Torito boot entries. The input is
`.workspace/x64/qemu-hd/lfs.img`. The root filesystem and default kernel are extracted
from that image. The `--sysroot-kernel` option installs the built kernel from
`.workspace/x64/sysroot/boot/kernel` in the staging copy and the GRUB boot
directory. The command does not compile packages, run package postscripts,
or modify the installed system image.

```sh
./lfs iso
./lfs iso --sysroot-kernel
./lfs iso --no-gui -o /path/to/gnu-mos-console.iso
```

The default output is `.workspace/x64/gnu-mos-x64.iso`. Output paths must use
the `.iso` extension. Existing output files are preserved. Temporary files are
removed on success or failure, and the output appears only after both boot
entries have been validated. The installed image must have one filesystem
partition and be inactive without attached loop devices. The selected kernel
must support segmented live-root modules. QEMU image locking protects extraction against an active
QEMU writer. The staging filesystem requires space for a sparse copy of the
root partition and the generated ISO.

## Host requirements

ISO packaging requires `qemu-img`, `sfdisk`, `losetup`, `debugfs`, `e2fsck`,
`grub-mkrescue`, `xorriso`, `mcopy`, `zerofree`, and the shared LZ4 library.
Both `/usr/lib/grub/i386-pc` and `/usr/lib/grub/x86_64-efi` must contain GRUB
platform modules. On Debian and Ubuntu the relevant packages include
`qemu-utils`, `fdisk`, `util-linux`, `e2fsprogs`, `grub-common`, `grub-pc-bin`,
`grub-efi-amd64-bin`, `xorriso`, `mtools`, `zerofree`, and `liblz4-1`.

## Boot and storage behavior

GRUB loads `/boot/kernel` and selects `root=mosram0`. The live root starts
with `/boot/mos-root.lz4` and continues in numbered files beginning with
`/boot/mos-root.lz4.1`. Each Multiboot module contains up to 512 MiB.
The kernel assembles the modules in GRUB order in a contiguous RAM range
outside the bootstrap page tables. The kernel verifies the image index and registers `mosram0` as
a writable block device. Root mounting selects only this device when the live
root parameter is present; an unavailable live root does not select an
internal disk as a fallback.

The ISO staging copy replaces the contents of `/home` with the files under
`src/sysroot/home`. Personal files, browser profiles, and application caches
from the installed home directories are excluded. The staging copy clears
`/tmp` and preserves the `.X11-unix` and `.ICE-unix` directories when present.
The installed image retains its home and temporary files. Other directories,
including `/etc`, may contain machine-specific credentials. The ISO must be
treated as private.

The packer uses LZ4 high compression at level 9 and processes batches in
parallel. The image consists of independent 64 KiB LZ4 blocks with Adler-32
checksums. Zero blocks have no payload; incompressible blocks use their raw
contents. The kernel decodes blocks on demand and retains modified blocks in
RAM. Filesystem writes are volatile and disappear after restart. The compressed
image remains in reserved RAM throughout the session. Available RAM must cover
the compressed image, changed blocks, the kernel, and running applications.
The root filesystem retains the installed partition capacity and its free
blocks. The ISO copy of `/etc/fstab` uses the configuration in
`src/sysroot/etc/mos-live/fstab`, with `/dev/mosram0` as the root device.
The temporary root copy receives an offline filesystem check and metadata
repair. Unallocated filesystem blocks are zeroed before compression. These
operations do not modify the installed disk image.

The raw root image is limited to 64 GiB and the combined packed image to 3 GiB.
The limit leaves address space for GRUB and the kernel below the Multiboot
4 GiB loading boundary. Segmented images require a separate contiguous
RAM range large enough for the packed image, disjoint from the input modules.
Insufficient space prevents startup. BIOS and UEFI use the same x64 kernel. Secure Boot
must be disabled because the MOS kernel is unsigned.

The default entry preserves the installed runlevel. `--no-gui` selects runlevel
3 in the default entry. The boot menu also contains console and diagnostic
entries. The console selection does not remove packages from the image.
Graphics availability depends on the kernel GPU driver and corresponding
userspace drivers; see [Target hardware](target-hardware.md).

The ISO contains `/boot/grub/loopback.cfg` for GRUB-based ISO launchers. USB
media can store the ISO as a regular file for an ISO launcher; packaging does
not write or repartition USB devices.
