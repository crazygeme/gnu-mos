# Intel GPU Firmware

The package installs `linux-firmware-intel-graphics`
`20260319.git217ca6e4-0ubuntu2.1` into the sysroot. Its postscript decompresses
the i915 firmware payloads and creates corresponding uncompressed aliases in
`/usr/lib/firmware/i915`.

Raptor Lake-P firmware paths include `adlp_dmc.bin`, `adlp_guc_70.bin`, and
`tgl_huc.bin`. Raptor Lake-S uses `adls_dmc_ver2_01.bin`, `tgl_guc_70.bin`,
and `tgl_huc.bin`. Firmware loading requires the native Intel kernel driver.
The compressed package payloads and distribution copyright information are
retained.
