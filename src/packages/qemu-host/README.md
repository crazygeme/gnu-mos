# Host QEMU Build Requirements

The `qemu-host` package builds QEMU 10.2.1 for the native x86-64 Linux host
and installs it into `.workspace/<arch>/tools/qemu`. SDL, OpenGL, VirGL, and Pixman
support are required. The package depends on `ninja` and `virglrenderer-host`.
The latter builds virglrenderer 1.3.0 with video and Venus support and installs it into
`.workspace/<arch>/tools/virglrenderer`. QEMU uses this library through its
pkg-config metadata and embedded runtime library search path.

The host renderer enables `video` and `unstable-apis`. Its pkg-config metadata
exports `VIRGL_RENDERER_UNSTABLE_APIS=1`, which exposes the video-enable flag
to QEMU through the installed header.

The recipe uses native host development libraries. Target libraries in
`.workspace/<arch>/sysroot` do not satisfy these requirements. Target compiler and
pkg-config environment overrides are removed before dependency detection.

On Debian and Ubuntu, `./lfs build` checks the manifest's `host-packages.apt`
list before preparing the QEMU source. Missing packages are installed through
`apt-get install --yes`, with `sudo` authentication when required. Fully
installed prerequisites do not trigger an installation command. Installation
failure stops the build before source preparation and compilation. Automatic
installation requires an APT-based host.

The equivalent manual installation command is:

```sh
sudo apt install pkg-config libsdl2-dev libgbm-dev libdrm-dev libepoxy-dev libglib2.0-dev libpixman-1-dev zlib1g-dev python3-venv libva-dev mesa-va-drivers
```

Verify native library detection independently of the target environment:

```sh
env -u PKG_CONFIG_LIBDIR -u PKG_CONFIG_SYSROOT_DIR \
    PKG_CONFIG_PATH="$(pwd)/.workspace/x64/tools/virglrenderer/lib/pkgconfig" \
    /usr/bin/pkg-config --print-errors --exists \
    glib-2.0 gio-2.0 pixman-1 epoxy sdl2 "virglrenderer >= 1.3.0" gbm libdrm zlib
```

A successful check produces no output and returns zero. Missing modules stop
the recipe before source extraction and compilation. The `sdl2`, `gbm`, and `libdrm` modules are supplied by `libsdl2-dev`,
`libgbm-dev`, and `libdrm-dev`, respectively. The `virglrenderer` module is
supplied by `virglrenderer-host`. The command selects the x64 workspace;
the x86 workspace uses `.workspace/x86/tools/virglrenderer/lib/pkgconfig`.

Run `./lfs build` from the repository root to build the next pending package,
or `./lfs build --all` to process all pending packages in manifest order.

The `virgl-video.patch` patch adds the `video-rendernode` device property,
provides its file descriptor to virglrenderer, and enables the renderer video
flag. The descriptor remains open until renderer cleanup.

The graphical launcher orders physical PCI GPUs with accessible DRM render
nodes by PCI address. It selects the second GPU when available and the sole
GPU otherwise. The selected node supplies `video-rendernode` and the default
`egl-headless` render node. SDL uses Mesa DRI_PRIME or NVIDIA PRIME render
offload according to the host driver. Existing PRIME settings take precedence.
Without an accessible node or an explicit path, QEMU uses its default display
selection and VirGL video acceleration remains disabled.
`MOS_VIDEO_RENDER_NODE` selects another host DRM render node. VFIO assignment
of an Intel SR-IOV VF is independent of this host node. The host account
must have read and write access to this node. Virglrenderer requires a VA-API driver with video codec support and DRM
PRIME surface export. Codec capabilities are
negotiated with the guest through the VirGL2 capability set.

On X11, the graphical launcher sets `SDL_VIDEO_X11_FORCE_EGL=1` because video
surface transfer uses EGL images. The host VA-API device must permit surface
sharing with the GPU used by the display backend.

The SDL frontend releases all guest keys before fullscreen transitions and
when the window loses keyboard focus. Releases received after the transition
are filtered when the corresponding key is already released. This preserves
modifier state when keyboard focus moves between the guest and host.

SDL text input is enabled when a text console receives keyboard focus and
stopped when a graphical console receives keyboard focus.
Graphical consoles forward physical key events to the guest, where the guest
input method performs text composition. Host input methods do not consume
graphical console keys through SDL text composition.

Graphical consoles synchronize Caps Lock and Num Lock with the host state
on keyboard focus and before key presses. Guest keyboard LED feedback records
lock state changes, including initialization by the guest display server.
Physical lock key events apply each host state transition once.
Each SDL key press releases any retained left or right Shift key absent
from the event's modifier mask before dispatching the key to the guest.

Guest configuration and verification commands are documented in
[FFmpeg Video Acceleration](../ffmpeg/README.md).

The graphical device uses `hostmem=256M,blob=true,venus=true`. Guest RAM uses
`memory-backend-memfd` with shared mappings. The host renderer builds the Venus
render server and requires host Vulkan development headers and a compatible
Vulkan driver. The QEMU build selects host system executables before the tools
prefix so that D-Bus code generation matches the host GLib library.

Virglrenderer 1.3.0 accepts Mesa Gallium VA-API drivers for video codecs.
Intel iHD supports host VA-API but cannot expose these codecs through this
VirGL implementation.

The VirGL command and fence queues use a 1 ms polling interval while work
is pending. Empty queues do not rearm the polling timer.

The `blob-ram-cpr.patch` patch limits checkpoint file-descriptor deletion to
named memory regions. Anonymous blob mappings have no checkpoint name and
are released without a named-descriptor lookup.

`xhci-frame-timeline.patch` interprets isochronous Frame IDs in the nearest
2048 ms scheduling epoch. The 11-bit Frame ID and the current microframe
counter determine the signed scheduling offset. This preserves the intended
frame timeline when host execution reaches a queued packet after its target
frame. The valid future scheduling horizon is 895 ms, as defined by xHCI
section 4.11.2.5.
