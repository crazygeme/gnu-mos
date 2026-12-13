"""Exercise GPU assignment without opening host VFIO devices or starting QEMU."""
import contextlib
import os
from pathlib import Path
import struct
import tempfile
import unittest
from unittest.mock import patch

from src import lfs


class GPUSelection(unittest.TestCase):
    def setUp(self):
        self.stack = stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        stack.enter_context(patch.multiple(
            lfs, PCI_SYSFS=root / "pci", VFIO_DEV=root / "vfio", DRI_DEV=root / "dri", NO_GUI=False,
            WORK=root, IMAGE=root / "system.img", ARCH="x64",
        ))
        stack.enter_context(patch.dict(os.environ, clear=True))
        stack.enter_context(patch.object(lfs.resource, "getrlimit", return_value=(-1, -1)))
        stack.enter_context(patch.object(os, "geteuid", return_value=1000))
        self.ioctl = stack.enter_context(patch.object(lfs.fcntl, "ioctl", side_effect=self.status))
        self.flags = 1
        self.pf = lfs.PCI_SYSFS / "0000:00:02.0"
        self.pf.mkdir(parents=True)
        (self.pf / "class").write_text("0x030000")
        (self.pf / "sriov_totalvfs").write_text("7")
        (self.pf / "sriov_numvfs").write_text("0")
        lfs.VFIO_DEV.mkdir()
        (lfs.VFIO_DEV / "vfio").touch()
        (root / "vfio-pci").mkdir()

    def status(self, fd, request, buffer):
        self.assertEqual(request, 0x3B67)
        self.assertEqual(struct.unpack("II", buffer), (8, 0))
        struct.pack_into("II", buffer, 0, 8, self.flags)

    def enable_vf(self, index=1):
        (self.pf / "sriov_numvfs").write_text(str(index))
        vf = lfs.PCI_SYSFS / f"0000:00:02.{index}"
        vf.mkdir()
        (vf / "physfn").symlink_to(self.pf)
        (self.pf / f"virtfn{index-1}").symlink_to(vf)
        for key, value in dict(vendor="0x8086", device="0xa788", revision="0x04",
                               **{"class": "0x030000"}).items():
            (vf / key).write_text(value)
        (vf / "driver").symlink_to(lfs.WORK / "vfio-pci")
        group = lfs.WORK / "groups" / str(index)
        (group / "devices").mkdir(parents=True)
        (group / "devices" / vf.name).symlink_to(vf)
        (vf / "iommu_group").symlink_to(group)
        (lfs.VFIO_DEV / group.name).touch()
        return vf

    def add_render_node(self, pci, number, driver):
        (pci / "drm").mkdir(parents=True)
        (pci / "class").write_text("0x030000")
        (pci / "driver").symlink_to(lfs.WORK / driver)
        lfs.DRI_DEV.mkdir(exist_ok=True)
        node = lfs.DRI_DEV / f"renderD{number}"
        (pci / "drm" / node.name).mkdir()
        node.touch()
        return node

    def test_render_selection(self):
        env = {}
        self.assertIsNone(lfs.host_render_node(env))
        first = self.add_render_node(self.pf, 130, "i915")
        self.assertEqual(lfs.host_render_node(env), str(first))
        self.assertEqual(env["DRI_PRIME"], "pci-0000_00_02_0")
        second = self.add_render_node(lfs.PCI_SYSFS / "0000:01:00.0", 128, "nvidia")
        third = self.add_render_node(lfs.PCI_SYSFS / "0000:02:00.0", 129, "amdgpu")
        env = {}
        self.assertEqual(lfs.host_render_node(env), str(second))
        self.assertEqual(env["__NV_PRIME_RENDER_OFFLOAD"], "1")
        self.assertEqual(env["__GLX_VENDOR_LIBRARY_NAME"], "nvidia")
        env = {"MOS_VIDEO_RENDER_NODE": str(first)}
        self.assertEqual(lfs.host_render_node(env), str(first))
        self.assertEqual(env["DRI_PRIME"], "pci-0000_00_02_0")
        second.unlink()
        self.assertEqual(lfs.host_render_node({}), str(third))
        third.unlink()
        self.assertEqual(lfs.host_render_node({}), str(first))

    def test_skip_virtual_render_device(self):
        first = self.add_render_node(self.pf, 128, "i915")
        vf = self.enable_vf()
        (vf / "drm/renderD129").mkdir(parents=True)
        (lfs.DRI_DEV / "renderD129").touch()
        self.assertEqual(lfs.host_render_node({}), str(first))

    def test_headless_render_selection(self):
        self.add_render_node(self.pf, 128, "i915")
        node = self.add_render_node(lfs.PCI_SYSFS / "0000:01:00.0", 129, "nouveau")
        lfs.IMAGE.touch()
        executable = lfs.WORK / "tools/qemu/bin/qemu-system-x86_64"
        executable.parent.mkdir(parents=True)
        executable.touch()
        with patch.object(lfs, "qemu_camera", return_value=None), \
             patch.object(lfs, "qemu_usb_image", return_value=None), \
             patch.object(lfs, "qemu_network", return_value=contextlib.nullcontext()), \
             patch.object(lfs, "run") as run:
            lfs.qemu(["-display", "egl-headless"], gpu="virtio")
        args = run.call_args.args
        self.assertIn(f"egl-headless,rendernode={node}", args)
        self.assertTrue(any(a.endswith(f"video-rendernode={node}") for a in args))
        self.assertEqual(run.call_args.kwargs["env"]["DRI_PRIME"], "pci-0000_01_00_0")
        self.assertNotIn("DRI_PRIME", os.environ)

    def test_disabled_vfs(self):
        args = lfs.qemu_gpu("auto", "16384")
        self.assertFalse(any("vfio-pci" in arg for arg in args))
        with self.assertRaisesRegex(SystemExit, "0 of 7"):
            lfs.qemu_gpu("sriov", "16384")
        self.ioctl.assert_not_called()

    def test_unrelated_and_stale_devices(self):
        vf = self.enable_vf()
        for field, value in (("class", "020000"), ("vendor", "10de"),
                             ("device", "ffff"), ("revision", "01")):
            original = (vf / field).read_text()
            (vf / field).write_text(value)
            self.assertIsNone(lfs.sriov_vf("512")[0])
            (vf / field).write_text(original)
        (vf / "physfn").unlink()
        self.assertIsNone(lfs.sriov_vf("512")[0])
        self.ioctl.assert_not_called()

    def test_skip_non_vfio_and_unavailable_groups(self):
        vf = self.enable_vf()
        (vf / "driver").unlink()
        (vf / "driver").symlink_to(lfs.WORK)
        self.assertIsNone(lfs.sriov_vf("512")[0])
        second = self.enable_vf(2)
        for self.flags in (0, 3):
            self.assertIsNone(lfs.sriov_vf("512")[0])
        self.flags = 1
        self.assertEqual(lfs.sriov_vf("512")[0], second.name)
        (second / "iommu_group/devices/extra").touch()
        self.assertIsNone(lfs.sriov_vf("512")[0])

    def test_permissions_and_memory(self):
        self.enable_vf()
        with patch.object(lfs.resource, "getrlimit", return_value=(8192, 8192)):
            with self.assertRaisesRegex(SystemExit, "locked memory"):
                lfs.qemu_gpu("sriov", "512")
        self.ioctl.side_effect = PermissionError("access denied")
        with self.assertRaisesRegex(SystemExit, "access denied"):
            lfs.qemu_gpu("sriov", "512")

    def test_manual_and_x86(self):
        self.enable_vf()
        self.assertFalse(any("vfio-pci" in a for a in lfs.qemu_gpu("virtio", "512")))
        with patch.object(lfs, "ARCH", "x86"), self.assertRaisesRegex(SystemExit, "x64"):
            lfs.qemu_gpu("sriov", "512")
        self.ioctl.assert_not_called()

    def test_vf_launch(self):
        vf = self.enable_vf()
        lfs.IMAGE.touch()
        executable = lfs.WORK / "tools/qemu/bin/qemu-system-x86_64"
        executable.parent.mkdir(parents=True)
        executable.touch()
        for mode in ("auto", "sriov"):
            with self.subTest(mode=mode), \
                 patch.object(lfs, "qemu_camera", return_value=None), \
                 patch.object(lfs, "qemu_usb_image", return_value=None), \
                 patch.object(lfs, "qemu_network", return_value=contextlib.nullcontext()), \
                 patch.object(lfs, "run") as run:
                lfs.qemu(["-display", "none"], gpu=mode)
            args = run.call_args.args
            self.assertEqual(sum(arg.startswith("virtio-vga-gl,") for arg in args), 1)
            self.assertEqual([a for a in args if a.startswith("vfio-pci,")],
                             [f"vfio-pci,host={vf.name},x-igd-legacy-mode=off,x-igd-opregion=off"])
            self.assertEqual(args.count("-display"), 1)

    def test_cli(self):
        with patch.object(lfs, "select_workspace"), patch.object(lfs, "qemu") as launch:
            lfs.main(["run", "--gpu", "virtio", "--", "-display", "none"])
            launch.assert_called_once_with(["-display", "none"], gpu="virtio")
