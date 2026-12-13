"""Validate live-root encoding and ISO packaging without compilation."""
import contextlib
import ctypes
import ctypes.util
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import struct
import subprocess
import tempfile
import unittest
from unittest.mock import patch
import zlib

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("iso_lfs", ROOT / "src/lfs.py")
lfs = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(lfs)


class LiveRoot(unittest.TestCase):
    @unittest.skipUnless(ctypes.util.find_library("lz4"), "liblz4 is unavailable")
    def test_roundtrip_zero_compressed_raw_and_partial_blocks(self):
        block = lfs.LIVE_BLOCK_SIZE
        original = b"\0" * block + b"ABCD" * (block // 4) + os.urandom(block) + b"tail" * 128
        decoder = ctypes.CDLL(ctypes.util.find_library("lz4"))
        decoder.LZ4_decompress_safe.argtypes = (ctypes.c_void_p, ctypes.c_void_p,
                                               ctypes.c_int, ctypes.c_int)
        decoder.LZ4_decompress_safe.restype = ctypes.c_int
        with tempfile.TemporaryDirectory() as name:
            source, output = Path(name) / "root", Path(name) / "packed"
            source.write_bytes(original)
            with contextlib.redirect_stdout(io.StringIO()):
                lfs.pack_live_root(source, output)
            with output.open("rb") as stream:
                magic, size, block_size, count = struct.unpack("<8sQII", stream.read(24))
                self.assertEqual((magic, size, block_size, count),
                                 (b"MOSRAM1\0", len(original), block, 4))
                restored = bytearray()
                lengths = []
                for index in range(count):
                    length, checksum = struct.unpack("<II", stream.read(8))
                    lengths.append(length)
                    payload = stream.read(length)
                    if length == 0:
                        data = b"\0" * block
                    elif length == block:
                        data = payload
                    else:
                        decoded = ctypes.create_string_buffer(block)
                        self.assertEqual(decoder.LZ4_decompress_safe(payload, decoded, length, block), block)
                        data = decoded.raw
                    self.assertEqual(zlib.adler32(data), checksum)
                    restored.extend(data)
                self.assertEqual(stream.read(), b"")
                self.assertEqual(restored[:size], original)
                self.assertEqual(restored[size:], b"\0" * (block - 512))
                self.assertEqual(lengths[0], 0)
                self.assertLess(lengths[1], block)
                self.assertEqual(lengths[2], block)
            self.assertEqual(source.read_bytes(), original)

    def test_missing_compressor_fails_before_output(self):
        with tempfile.TemporaryDirectory() as name:
            output = Path(name) / "output"
            with patch("ctypes.util.find_library", return_value=None), self.assertRaises(SystemExit):
                lfs.pack_live_root(Path(name) / "missing", output)
            self.assertFalse(output.exists())

    @unittest.skipUnless(ctypes.util.find_library("lz4"), "liblz4 is unavailable")
    def test_unaligned_image_is_rejected(self):
        with tempfile.TemporaryDirectory() as name:
            source, output = Path(name) / "root", Path(name) / "packed"
            source.write_bytes(b"invalid")
            with self.assertRaisesRegex(SystemExit, "sector-aligned"):
                lfs.pack_live_root(source, output)
            self.assertFalse(output.exists())

    @unittest.skipUnless(all(shutil.which(tool) for tool in ("mkfs.ext3", "debugfs", "e2fsck")),
                         "ext3 host tools are unavailable")
    def test_live_copy_resets_home_and_preserves_external_files_and_socket_directories(self):
        with tempfile.TemporaryDirectory() as name:
            image = Path(name) / "root"
            with image.open("wb") as stream:
                stream.truncate(24 * 1024**2)
            subprocess.run(["mkfs.ext3", "-q", str(image)], check=True)
            subprocess.run(["debugfs", "-w", "-f", "-", str(image)], check=True,
                           text=True, capture_output=True,
                           input='mkdir /tmp\nmkdir /tmp/.X11-unix\nmkdir /tmp/.ICE-unix\n'
                                 'mkdir "/tmp/test cache"\nmkdir /home\nmkdir /other\nwrite /etc/hostname /home/private\n'
                                 'write /etc/hostname /other/keep\n'
                                 'write /etc/hostname "/tmp/test cache/temp"\n'
                                 'symlink /tmp/link /other\n')
            lfs.clean_live_root(image)

            def listing(directory):
                return subprocess.check_output(["debugfs", "-R", f"ls -p {directory}", str(image)],
                                               text=True, stderr=subprocess.DEVNULL)
            self.assertIn("/keep/", listing("/other"))
            self.assertNotIn("/private/", listing("/home"))
            self.assertIn("/.profile/", listing("/home/ezheng"))
            contents = listing("/tmp")
            self.assertIn("/.X11-unix/", contents)
            self.assertIn("/.ICE-unix/", contents)
            self.assertNotIn("/test cache/", contents)
            self.assertNotIn("/link/", contents)
            subprocess.run(["e2fsck", "-fn", str(image)], capture_output=True, check=True)


class ISO(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name)
        self.image = self.work / "lfs.img"
        self.image.write_bytes(b"\0" * 8192)
        self.output = self.work / "system.iso"
        for item in (patch.multiple(lfs, WORK=self.work, IMAGE=self.image, ARCH="x64"),
                     patch.object(lfs.shutil, "which", side_effect=lambda cmd: "/usr/bin/" + cmd),
                     patch.object(Path, "is_file", return_value=True)):
            item.start()
            self.addCleanup(item.stop)
        cleanup = patch.object(lfs, "clean_live_root")
        self.clean_root = cleanup.start()
        self.addCleanup(cleanup.stop)
        self.commands = []

    def simulate_command(self, *command):
        self.commands.append(command)
        if command[:2] == ("qemu-img", "convert"):
            Path(command[-1]).write_bytes(b"\0" * 4096)
        elif command[0] == "debugfs":
            expression = command[command.index("-R") + 1]
            if expression.startswith("dump "):
                target = expression.split('"')[1]
                payload = ((ROOT / "src/sysroot/etc/mos-live/fstab").read_bytes()
                           if "fstab" in expression else b"kernel live-root: mosram0 bytes=%llu compressed=%llu parts=%u")
                Path(target).write_bytes(payload)
        elif command[0] == "grub-mkrescue":
            Path(command[command.index("-o") + 1]).write_bytes(b"synthetic ISO")

    def check_output(self, command, **kwargs):
        if command[0] == "losetup":
            return ""
        if command[0] == "sfdisk":
            return json.dumps({"partitiontable": {"sectorsize": 512,
                              "partitions": [{"start": 1, "size": 8}]}})
        if command[0] == "xorriso":
            return "El Torito boot img : 1 BIOS y none\nEl Torito boot img : 2 UEFI y none\n"
        raise AssertionError(command)

    def test_iso_publishes_after_both_boot_entries_are_validated(self):
        original = self.image.read_bytes()
        with patch.object(lfs, "run", side_effect=self.simulate_command), \
             patch.object(lfs.subprocess, "check_output", side_effect=self.check_output), \
             patch.object(lfs, "pack_live_root", side_effect=lambda source, out: out.write_bytes(b"root")), \
             contextlib.redirect_stdout(io.StringIO()):
            lfs.create_iso(self.output)
        self.clean_root.assert_called_once()
        self.assertEqual(self.output.read_bytes(), b"synthetic ISO")
        self.assertEqual(self.image.read_bytes(), original)
        self.assertFalse(any(path.name.startswith("lfs-iso-") for path in self.work.iterdir()))
        conversion = next(cmd for cmd in self.commands if cmd[0] == "qemu-img")
        raw = json.loads(conversion[-2][5:])
        self.assertEqual((raw["offset"], raw["size"]), (512, 4096))
        self.assertFalse(any(cmd[0] in ("make", "mount", "mkfs.ext3", "resize2fs")
                             for cmd in self.commands))

    def test_missing_efi_boot_entry_does_not_publish_output(self):
        def output(command, **kwargs):
            return "El Torito boot img : 1 BIOS y none\n" if command[0] == "xorriso" else self.check_output(command, **kwargs)
        with patch.object(lfs, "run", side_effect=self.simulate_command), \
             patch.object(lfs.subprocess, "check_output", side_effect=output), \
             patch.object(lfs, "pack_live_root", side_effect=lambda source, out: out.write_bytes(b"root")), \
             self.assertRaisesRegex(SystemExit, "BIOS and UEFI"):
            lfs.create_iso(self.output)
        self.assertFalse(self.output.exists())

    def test_running_image_and_existing_output_are_rejected(self):
        with patch.object(lfs.subprocess, "check_output", return_value="/dev/loop0\n"), \
             patch.object(lfs, "run") as command, \
             self.assertRaisesRegex(SystemExit, "loop devices"):
            lfs.create_iso(self.output)
        command.assert_not_called()
        self.output.write_bytes(b"preserved")
        with self.assertRaisesRegex(SystemExit, "already exists"):
            lfs.create_iso(self.output)
        self.clean_root.assert_not_called()
        self.assertEqual(self.output.read_bytes(), b"preserved")

    def test_cli_routes_architecture_output_and_console(self):
        with patch.object(lfs, "create_iso") as create:
            lfs.main(["iso", "--arch", "x64", "--no-gui", "-o", str(self.output)])
        create.assert_called_once_with(self.output, True, sysroot_kernel=False)
        with patch.object(lfs, "ARCH", "x86"), self.assertRaisesRegex(SystemExit, "x64"):
            lfs.create_iso(self.output)

    def test_segments_reassemble_in_grub_order(self):
        with patch.object(lfs, "LIVE_PART_SIZE", 16):
            for length in (1, 16, 17, 32, 95, 96):
                with self.subTest(length=length), tempfile.TemporaryDirectory() as directory:
                    root = Path(directory) / "mos-root.lz4"
                    original = bytes(range(length))
                    root.write_bytes(original)
                    count = lfs.split_live_root(root)
                    self.assertEqual(count, (length + 15) // 16)
                    lines = [line.split()[2] for line in lfs.iso_grub_config(False, count).splitlines()
                             if line.strip().startswith("module ")]
                    files = [root.parent / Path(name).name for name in lines[:count]]
                    self.assertEqual(lines, lines[:count] * 3)
                    self.assertTrue(all(0 < path.stat().st_size <= 16 for path in files))
                    self.assertEqual(b"".join(path.read_bytes() for path in files), original)

    def test_grub_entries_select_live_root_and_console(self):
        config = lfs.iso_grub_config(True)
        self.assertEqual(config.count("module --nounzip /boot/mos-root.lz4"), 3)
        self.assertEqual(config.count("root=mosram0"), 3)
        self.assertIn("multiboot /boot/kernel root=mosram0 3\n", config)
        self.assertNotIn("root=/dev/nvme", config)


if __name__ == "__main__":
    unittest.main()
