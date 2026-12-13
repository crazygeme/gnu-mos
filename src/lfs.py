#!/usr/bin/env python3
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import resource
import struct
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PKG_ROOT = ROOT / "src/packages"
WORK = ROOT / ".workspace"
SOURCES = WORK / "sources"
SYSROOT = WORK / "sysroot"
IMAGE = WORK / "qemu-hd/lfs.img"
BASE_WORK = WORK
ARCH = "x64"
TARGETS = {"x86": "i686-lfs-linux-gnu", "x64": "x86_64-lfs-linux-gnu"}
NO_GUI = False
PCI_SYSFS = Path("/sys/bus/pci/devices")
VFIO_DEV = Path("/dev/vfio")
DRI_DEV = Path("/dev/dri")
USB_SYSFS = Path("/sys/bus/usb/devices")
TTY = sys.stdout.isatty() and not os.environ.get("NO_COLOR")
RESET = "\033[0m" if TTY else ""
CYAN = "\033[36m" if TTY else ""
GREEN = "\033[32m" if TTY else ""
YELLOW = "\033[33m" if TTY else ""
RED = "\033[31m" if TTY else ""
BLUE = "\033[34m" if TTY else ""
DIM = "\033[2m" if TTY else ""


def progress(
    label: str, current: int, total: int, width: int = 28, newline: bool = False
) -> None:
    ratio = current / total if total else 0
    filled = min(width, int(width * ratio))
    print(
        f"\r{label:24} [{('#' * filled) + ('.' * (width - filled))}] {ratio * 100:6.2f}%",
        end="",
        flush=True,
    )
    if newline or (total and current >= total):
        print()


class DownloadLog:
    """Render concurrent downloads on separate terminal lines."""

    def __init__(self):
        self.lock = threading.Lock()
        self.rows = {}

    def interactive(self) -> bool:
        return sys.stdout.isatty() and os.environ.get("TERM") != "dumb"

    def write(self, message: str = "", *, task=None, finished: bool = False) -> None:
        with self.lock:
            if task is None and not self.rows:
                print(message, flush=True)
                return
            if not self.interactive():
                if task is None or finished or task not in self.rows:
                    print(message, flush=True)
                if task is not None:
                    if finished:
                        self.rows.pop(task, None)
                    else:
                        self.rows[task] = message
                return
            output = "\r\033[J"
            if task is None or finished:
                output += message + "\n"
                self.rows.pop(task, None)
            else:
                self.rows[task] = message
            width = max(1, shutil.get_terminal_size().columns - 1)
            output += "".join(line[:width] + "\n" for line in self.rows.values())
            if self.rows:
                output += f"\033[{len(self.rows)}A"
            sys.stdout.write(output)
            sys.stdout.flush()


DOWNLOAD_LOG = DownloadLog()


class DownloadProgress:
    def __init__(self, name: str):
        self.label = f"download {name}"
        self.last_update = 0.0
        DOWNLOAD_LOG.write(f"{self.label}: starting", task=self)

    def __call__(self, blocks: int, block_size: int, total: int) -> None:
        now = time.monotonic()
        if now - self.last_update < 0.1:
            return
        self.last_update = now
        current = max(0, blocks * block_size)
        if total > 0:
            ratio = min(current, total) / total
            filled = int(28 * ratio)
            message = f"{self.label:24} [{('#' * filled) + ('.' * (28 - filled))}] {ratio * 100:6.2f}%"
        else:
            message = f"{self.label}: {current} bytes"
        DOWNLOAD_LOG.write(message, task=self)

    def finish(self, status: str) -> None:
        DOWNLOAD_LOG.write(f"{self.label}: {status}", task=self, finished=True)


def run(
    *cmd: str,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    log_path: Path | None = None,
) -> None:
    DOWNLOAD_LOG.write(f"{BLUE}→{RESET} " + " ".join(cmd))
    if log_path is None:
        subprocess.run(cmd, cwd=cwd, env=env, check=True)
        return
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("a", encoding="utf-8", errors="replace") as log:
        process = subprocess.Popen(
            cmd,
            cwd=cwd,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )
        assert process.stdout is not None
        with process.stdout:
            for line in process.stdout:
                DOWNLOAD_LOG.write(line.rstrip("\n"))
                log.write(line)
                log.flush()
        result = process.wait()
    if result:
        raise subprocess.CalledProcessError(result, cmd)


def sudo_run(*cmd: str) -> None:
    run(*(cmd if os.geteuid() == 0 else ("sudo", *cmd)))


@contextmanager
def source_lock(directory: Path, key: str):
    """Serialize access to each shared source download."""
    locks = directory / ".locks"
    locks.mkdir(parents=True, exist_ok=True)
    filename = hashlib.sha256(key.encode()).hexdigest() + ".lock"
    with (locks / filename).open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def select_workspace(no_gui: bool, arch: str = "x64") -> None:
    global WORK, SOURCES, SYSROOT, IMAGE, NO_GUI, ARCH
    if arch not in TARGETS:
        raise ValueError(f"unsupported architecture: {arch}")
    ARCH = arch
    NO_GUI = no_gui
    WORK = BASE_WORK / arch
    SOURCES = BASE_WORK / "sources"
    SYSROOT = WORK / "sysroot"
    IMAGE = WORK / "qemu-hd/lfs.img"


def architecture_environment() -> dict[str, str]:
    return {
        "LFS_ARCH": ARCH,
        "LFS_TARGET": TARGETS[ARCH],
        "LFS_BITS": "64" if ARCH == "x64" else "32",
    }


def selected_packages(no_gui: bool) -> list[Path]:
    directories = sorted(
        package_dirs(), key=lambda p: (metadata(p).get("order", 9999), p.name)
    )
    directories = [
        p for p in directories if ARCH in metadata(p).get("architectures", TARGETS)
    ]
    if no_gui:
        directories = [
            p for p in directories if "gui" not in metadata(p).get("profiles", [])
        ]
    return directories


def setup_workspace() -> None:
    for path in (WORK, SOURCES, WORK / "build", WORK / "logs", SYSROOT, IMAGE.parent):
        path.mkdir(parents=True, exist_ok=True)
    for path in (
        "boot",
        "dev",
        "dev/pts",
        "dev/shm",
        "etc",
        "home",
        "proc",
        "root",
        "run",
        "sys",
        "tmp",
        "usr/bin",
        "usr/sbin",
        "usr/lib",
        "var/log",
        "var/run",
    ):
        (SYSROOT / path).mkdir(parents=True, exist_ok=True)
    for name, target in (("bin", "usr/bin"), ("sbin", "usr/sbin"), ("lib", "usr/lib")):
        link = SYSROOT / name
        if not link.exists():
            link.symlink_to(target)
    if ARCH == "x64":
        for path, target in (("lib64", "usr/lib"), ("usr/lib64", "lib")):
            link = SYSROOT / path
            if not link.exists() and not link.is_symlink():
                link.symlink_to(target)
    shell = SYSROOT / "usr/bin/sh"
    if shell.is_symlink() and shell.readlink() != Path("bash"):
        shell.unlink()
    if not shell.exists() and not shell.is_symlink():
        shell.symlink_to("bash")


def package_dirs() -> list[Path]:
    return [path.parent for path in PKG_ROOT.glob("*/package.json")]


def metadata(directory: Path) -> dict:
    return json.loads((directory / "package.json").read_text())


def artifact(directory: Path, info: dict) -> Path:
    return WORK / info.get("artifact", f"artifacts/{info['name']}.done")


def build_version(directory: Path) -> int:
    version = int((directory / "version").read_text().strip())
    if version < 1:
        raise ValueError(f"invalid build version for {directory.name}: {version}")
    return version


def artifact_current(directory: Path, info: dict) -> bool:
    version = build_version(directory)
    done = artifact(directory, info)
    if not done.exists():
        return False
    content = done.read_text()
    record = json.loads(content) if content.strip() else {}
    if "version" not in record:
        record.update(name=info["name"], version=version)
        done.write_text(json.dumps(record) + "\n")
    recorded_version = record["version"]
    if type(recorded_version) is not int or recorded_version < 1:
        raise ValueError(f"invalid build version in {done}: {recorded_version!r}")
    if (
        info.get("build-profiles")
        and not NO_GUI
        and record.get("build_profile") != "gui"
    ):
        return False
    return recorded_version >= version


def package_state(directory: Path, info: dict) -> str:
    if artifact_current(directory, info):
        return "built"
    if info.get("source") == "git" and (SOURCES / info["name"]).exists():
        return "fetched"
    if info.get("source") in ("archive", "deb") and (SOURCES / info["archive"]).exists():
        return "fetched"
    if info.get("source") == "meta":
        return "empty"
    return "empty"


def status(no_gui: bool = False) -> None:
    rows = []
    for directory in selected_packages(no_gui):
        info = metadata(directory)
        rows.append(
            {
                "name": info["name"],
                "version": info["version"],
                "status": package_state(directory, info),
            }
        )
    done = sum(row["status"] == "built" for row in rows)
    total = len(rows)
    width = 28
    filled = int(width * done / total) if total else 0
    color = sys.stdout.isatty() and not os.environ.get("NO_COLOR")
    reset = "\033[0m" if color else ""
    cyan, green, yellow, dim = (
        ("\033[36m", "\033[32m", "\033[33m", "\033[2m") if color else ("", "", "", "")
    )
    print(f"{cyan}LFS / MOS{reset} {dim}{ARCH} build status{reset}")
    print(f"{dim}{'─' * 72}{reset}")
    print(f"{dim}workspace{reset}  {WORK}")
    print(
        f"{dim}image{reset}      {(green + 'ready' + reset) if IMAGE.exists() else (yellow + 'pending' + reset):16} {IMAGE}"
    )
    print(
        f"{dim}packages{reset}   {cyan}[{('#' * filled) + ('.' * (width - filled))}]{reset} {done}/{total}"
    )
    print(f"{dim}{'─' * 72}{reset}")
    print(f"{dim}{'PACKAGE':20} {'VERSION':18} STATUS{reset}")
    print(f"{dim}{'─' * 72}{reset}")
    for row in rows:
        state = (
            green + "built" + reset
            if row["status"] == "built"
            else (
                cyan + "fetched" + reset
                if row["status"] == "fetched"
                else yellow + "empty" + reset
            )
        )
        print(f"{row['name'][:20]:20} {row['version'][:18]:18} {state}")


def fetch_package(info: dict) -> None:
    if info.get("source") == "meta":
        return
    with source_lock(SOURCES, info.get("archive", info["name"])):
        fetch_source(info)


def verify_download(path: Path, info: dict) -> None:
    expected = info.get("sha256")
    if expected:
        with path.open("rb") as downloaded:
            actual = hashlib.file_digest(downloaded, "sha256").hexdigest()
        if actual != expected.lower():
            raise ValueError(f"SHA256 mismatch for {info['name']}: {path}")


def fetch_source(info: dict) -> None:
    if info.get("source") == "git":
        checkout = SOURCES / info["name"]
        if not checkout.exists():
            run(
                "git",
                "clone",
                "--depth",
                "1",
                "--branch",
                info["version"],
                info["git"],
                str(checkout),
                log_path=WORK / "logs" / f"{info['name']}-download.log",
            )
    elif info.get("source") in ("archive", "deb"):
        if not info.get("url") or not info.get("archive"):
            raise SystemExit(f"invalid source definition for {info['name']}")
        archive = SOURCES / info["archive"]
        if not archive.exists():
            temporary = archive.with_suffix(archive.suffix + ".part")
            reporter = DownloadProgress(f"{info['name']} {info['version']}")
            try:
                urllib.request.urlretrieve(
                    info["url"].format(version=info["version"]),
                    temporary,
                    reporthook=reporter,
                )
                verify_download(temporary, info)
                temporary.replace(archive)
            except BaseException:
                reporter.finish("failed")
                raise
            else:
                reporter.finish("complete")
            finally:
                temporary.unlink(missing_ok=True)
        else:
            verify_download(archive, info)
    elif info.get("source") != "meta":
        raise SystemExit(f"invalid source type for {info['name']}")


def ensure_archive(info: dict) -> None:
    if info.get("source") != "archive":
        return
    archive = SOURCES / info["archive"]
    with source_lock(SOURCES, info["archive"]):
        fetch_source(info)
        try:
            with tarfile.open(archive):
                pass
        except (OSError, tarfile.TarError) as error:
            DOWNLOAD_LOG.write(f"warning: invalid archive for {info['name']}: {error}")
            archive.unlink(missing_ok=True)
            fetch_source(info)
            with tarfile.open(archive):
                pass


def prepare_source(info: dict) -> None:
    if info.get("source") == "archive":
        ensure_archive(info)
    else:
        fetch_package(info)


def prepare_packages(directories: list[Path]) -> None:
    if not directories:
        return
    infos = [metadata(directory) for directory in directories]
    packages = list(dict.fromkeys(
        package
        for info in infos
        for package in info.get("host-packages", {}).get("apt", [])
    ))
    ensure_host_packages({"name": "build", "host-packages": {"apt": packages}})
    with ThreadPoolExecutor(max_workers=4) as executor:
        futures = [executor.submit(prepare_source, info) for info in infos]
        try:
            for future in futures:
                future.result()
        except BaseException:
            for future in futures:
                future.cancel()
            raise


def reset_archive_sources(info: dict) -> None:
    if info.get("source") != "archive":
        return
    archive = SOURCES / info["archive"]
    with tarfile.open(archive) as package:
        roots = {
            Path(member.name).parts[0] for member in package.getmembers() if member.name
        }
    for root in roots:
        extracted = WORK / "build" / root
        if extracted.is_symlink():
            extracted.unlink()
        elif extracted.exists():
            shutil.rmtree(extracted)


def ensure_host_packages(info: dict) -> None:
    packages = info.get("host-packages", {}).get("apt", [])
    if not packages:
        return
    apt = shutil.which("apt-get", path="/usr/bin:/bin")
    dpkg = shutil.which("dpkg-query", path="/usr/bin:/bin")
    if not apt or not dpkg:
        raise SystemExit(
            f"host dependencies for {info['name']} require an APT-based host; "
            f"install equivalent native development packages: {' '.join(packages)}"
        )
    missing = []
    for package in packages:
        result = subprocess.run(
            [dpkg, "-W", "-f=${Status}", package],
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode or result.stdout.strip() != "install ok installed":
            missing.append(package)
    if missing:
        print(f"{CYAN}host dependencies{RESET} {info['name']}: {' '.join(missing)}")
        sudo_run(apt, "install", "--yes", *missing)


def build_package(directory: Path, *, prepared: bool = False) -> None:
    info = metadata(directory)
    if ARCH not in info.get("architectures", TARGETS):
        raise SystemExit(f"package {info['name']} does not support {ARCH}")
    if not prepared:
        ensure_host_packages(info)
    done = artifact(directory, info)
    # Package builds always start from an empty build tree. Downloaded source
    # archives, installed tools, the sysroot, and package artifacts are kept.
    shutil.rmtree(WORK / "build", ignore_errors=True)
    (WORK / "build").mkdir(parents=True, exist_ok=True)
    if not prepared:
        prepare_source(info)
    reset_archive_sources(info)
    script = (
        ROOT / "src/deb_package.py"
        if info.get("source") == "deb"
        else directory / "build.py"
    )
    if not script.exists():
        raise SystemExit(f"package {info['name']} has no build.py")
    if info.get("source") in ("archive", "deb") and not (SOURCES / info["archive"]).exists():
        raise SystemExit(
            f"source missing for {info['name']}; build cannot continue for {info['name']}"
        )
    if info.get("source") == "git" and not (SOURCES / info["name"]).exists():
        raise SystemExit(
            f"source missing for {info['name']}; build cannot continue for {info['name']}"
        )
    env = os.environ.copy()
    env.update(
        {
            "LFS_WORKSPACE": str(WORK),
            "LFS_SYSROOT": str(SYSROOT),
            "LFS_SOURCES": str(SOURCES),
            **architecture_environment(),
            "LFS_PACKAGE_DIR": str(directory.resolve()),
            "LFS_NO_GUI": "1" if NO_GUI else "0",
            # Host utilities must precede target binaries.  Target programs in the
            # sysroot are not runnable on the build host and must never satisfy
            # commands such as sh, install, or sed during package builds.
            "PATH": f"{WORK / 'tools/bin'}:/usr/bin:/bin:{SYSROOT / 'usr/bin'}:{env['PATH']}",
            "PYTHONDONTWRITEBYTECODE": "1",
        }
    )
    print(f"{CYAN}build{RESET} {info['name']} {DIM}({info['version']}){RESET}")
    log_path = WORK / "logs" / f"{info['name']}.log"
    entry = ROOT / "src/package_entry.py"
    log_path.write_text(f"$ {sys.executable} -B {entry} {script}\n", encoding="utf-8")
    run(
        sys.executable,
        "-B",
        str(entry),
        str(script),
        cwd=directory,
        env=env,
        log_path=log_path,
    )
    done.parent.mkdir(parents=True, exist_ok=True)
    done.write_text(
        json.dumps(
            {
                "name": info["name"],
                "version": build_version(directory),
                "source_version": info["version"],
                **(
                    {"build_profile": "console" if NO_GUI else "gui"}
                    if info.get("build-profiles")
                    else {}
                ),
            }
        )
        + "\n"
    )


def run_postscripts() -> None:
    scripts = []
    for directory in sorted(
        package_dirs(), key=lambda path: (metadata(path).get("order", 9999), path.name)
    ):
        info = metadata(directory)
        script = directory / "postscript.py"
        if package_state(directory, info) == "built" and script.is_file():
            scripts.append(script)
    env = os.environ.copy()
    env.update(
        {
            "LFS_WORKSPACE": str(WORK),
            "LFS_SYSROOT": str(SYSROOT),
            "LFS_SOURCES": str(SOURCES),
            **architecture_environment(),
            "LFS_NO_GUI": "1" if NO_GUI else "0",
        }
    )
    entry = ROOT / "src/package_entry.py"
    for script in scripts:
        print(f"{CYAN}postscript{RESET} {script.name}")
        run(sys.executable, "-B", str(entry), str(script), env=env)


def reset_build_state() -> None:
    for done in (WORK / "artifacts").rglob("*.done"):
        if done.is_file() or done.is_symlink():
            done.unlink()


def build(all_mode: bool, rebuild_mode: bool = False, no_gui: bool = False) -> None:
    global NO_GUI
    NO_GUI = no_gui
    if rebuild_mode:
        reset_build_state()
    setup_workspace()
    directories = selected_packages(no_gui)
    pending = [
        directory
        for directory in directories
        if package_state(directory, metadata(directory)) != "built"
    ]
    if not (all_mode or no_gui):
        pending = pending[:1]
    prepare_packages(pending)
    total = len(pending)
    for index, directory in enumerate(pending, 1):
        info = metadata(directory)
        print(f"{YELLOW}package {index}/{total}{RESET} {info['name']}")
        build_package(directory, prepared=True)
        progress("build packages", index, total, newline=True)
        if not (all_mode or no_gui):
            sync_sysroot()
            return
    sync_sysroot()


def sync_sysroot() -> None:
    source_root = ROOT / "src/sysroot"
    SYSROOT.mkdir(parents=True, exist_ok=True)
    run("cp", "-af", str(source_root) + "/.", str(SYSROOT))


def setup(no_gui: bool = False) -> None:
    setup_workspace()
    sync_sysroot()
    run_postscripts()
    create_image()


def sync_image_sysroot(mountpoint: Path) -> None:
    sudo_run("rsync", "-aHAX", "--force", str(SYSROOT) + "/", str(mountpoint) + "/")


def create_image() -> None:
    grub_install = SYSROOT / "usr/sbin/grub-install"
    grub_modules = SYSROOT / "usr/lib/grub/i386-pc"
    grub_env = os.environ.copy()
    grub_env["GRUB_LIBDIR"] = str(SYSROOT / "usr/lib/grub")
    grub_env["PATH"] = (
        str(SYSROOT / "usr/sbin") + ":/usr/sbin:/usr/bin:/bin:" + grub_env["PATH"]
    )
    new_image = not IMAGE.exists()
    if new_image:
        image_size = os.environ.get("LFS_IMAGE_SIZE", "40G")
        run("qemu-img", "create", "-f", "raw", str(IMAGE), image_size)
    partition_info = subprocess.run(
        ["sfdisk", "--json", str(IMAGE)], capture_output=True, text=True
    )
    with IMAGE.open("rb") as image_file:
        empty_mbr = image_file.read(512) == b"\0" * 512
    if partition_info.returncode and (new_image or empty_mbr):
        # Use the positional sfdisk partition format accepted by util-linux
        # versions used by the build host.
        run(
            "bash",
            "-c",
            f"printf 'label: dos\\nunit: sectors\\n\\n2048,,83,*\\n' | sfdisk {IMAGE}",
        )
        partition_info = subprocess.run(
            ["sfdisk", "--json", str(IMAGE)], capture_output=True, text=True
        )
    if partition_info.returncode:
        raise SystemExit(f"image has no partition table: {IMAGE}")
    partition_table = json.loads(partition_info.stdout)["partitiontable"]
    partitions = partition_table.get("partitions", [])
    if len(partitions) != 1:
        raise SystemExit(f"setup requires one image partition: {IMAGE}")
    sector_size = partition_table.get("sectorsize", 512)
    offset = partitions[0]["start"] * sector_size
    size = partitions[0]["size"] * sector_size
    loop = subprocess.check_output(
        ["sudo", "losetup", "--find", "--show", str(IMAGE)], text=True
    ).strip()
    try:
        partition = subprocess.check_output(
            [
                "sudo",
                "losetup",
                "--find",
                "--show",
                "--offset",
                str(offset),
                "--sizelimit",
                str(size),
                str(IMAGE),
            ],
            text=True,
        ).strip()
    except Exception:
        sudo_run("losetup", "-d", loop)
        raise
    mountpoint = WORK / "mount"
    mountpoint.mkdir(exist_ok=True)
    mounted = False
    try:
        if new_image or empty_mbr or NO_GUI:
            sudo_run("mkfs.ext3", "-F", partition)
        sudo_run("mount", partition, str(mountpoint))
        mounted = True
        sync_image_sysroot(mountpoint)
        command = [
            str(grub_install),
            "--target=i386-pc",
            "--directory=" + str(grub_modules),
            "--boot-directory=" + str(mountpoint / "boot"),
            "--modules=normal part_msdos ext2 multiboot",
            loop,
        ]
        if os.geteuid() != 0:
            command = ["sudo", "-E", *command]
        run(*command, env=grub_env)
        sudo_run("sync")
    finally:
        if mounted:
            sudo_run("umount", str(mountpoint))
        subprocess.run(["sudo", "losetup", "-d", partition], check=False)
        subprocess.run(["sudo", "losetup", "-d", loop], check=False)


LIVE_BLOCK_SIZE = 65536


def pack_live_root(source: Path, output: Path) -> None:
    """Encode independent LZ4 blocks for the MOS live-root block device."""
    import ctypes
    import ctypes.util
    import struct
    import zlib

    library = ctypes.util.find_library("lz4")
    if not library:
        raise SystemExit("ISO creation requires liblz4 (Debian/Ubuntu: liblz4-1)")
    lz4 = ctypes.CDLL(library)
    lz4.LZ4_compress_HC.argtypes = (
        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_int
    )
    lz4.LZ4_compress_HC.restype = ctypes.c_int
    size = source.stat().st_size
    count = (size + LIVE_BLOCK_SIZE - 1) // LIVE_BLOCK_SIZE
    if not size or size % 512 or count > 1048576:
        raise SystemExit("live root requires a sector-aligned image of at most 64 GiB")
    zero_block = b"\0" * LIVE_BLOCK_SIZE
    zero_header = struct.pack("<II", 0, zlib.adler32(zero_block))
    batch_blocks = 32
    workers = min(12, os.cpu_count() or 1)

    def encode_batch(batch: bytes) -> bytes:
        compressed = ctypes.create_string_buffer(LIVE_BLOCK_SIZE)
        encoded = bytearray()
        for start in range(0, len(batch), LIVE_BLOCK_SIZE):
            data = batch[start:start + LIVE_BLOCK_SIZE].ljust(LIVE_BLOCK_SIZE, b"\0")
            if data == zero_block:
                encoded.extend(zero_header)
                continue
            length = lz4.LZ4_compress_HC(data, compressed, LIVE_BLOCK_SIZE, LIVE_BLOCK_SIZE, 9)
            payload = compressed[:length] if length else data
            encoded.extend(struct.pack("<II", len(payload), zlib.adler32(data)))
            encoded.extend(payload)
        return bytes(encoded)

    with source.open("rb") as src, output.open("wb") as dst, ThreadPoolExecutor(workers) as pool:
        dst.write(struct.pack("<8sQII", b"MOSRAM1\0", size, LIVE_BLOCK_SIZE, count))
        # Bound outstanding input and preserve the disk order of completed batches.
        while src.tell() < size:
            pending = []
            for _ in range(workers * 2):
                expected = min(batch_blocks * LIVE_BLOCK_SIZE, size - src.tell())
                if not expected:
                    break
                batch = src.read(expected)
                if len(batch) != expected:
                    raise SystemExit("live root image was truncated during packing")
                pending.append(pool.submit(encode_batch, batch))
            for future in pending:
                dst.write(future.result())
                if dst.tell() > 3 * 1024**3:
                    raise SystemExit("compressed live root exceeds the 3 GiB Multiboot limit")
            progress("pack live root", src.tell(), size)
    print()


def clean_live_root(root_image: Path) -> None:
    """Reset home and temporary directories on the offline ISO copy."""
    def debugfs(commands: list[str], write: bool = False) -> str:
        result = subprocess.run(
            ["debugfs", *(["-w"] if write else []), "-f", "-", str(root_image)],
            input="".join(line + "\n" for line in commands), text=True,
            capture_output=True, check=True, env={**os.environ, "LC_ALL": "C"},
        )
        errors = [s for s in result.stderr.splitlines() if not s.startswith("debugfs ")]
        if errors:
            raise SystemExit(f"live root directory operation failed: {errors[0]}")
        return result.stdout

    def quote(value: str) -> str:
        if not value or any(c in value for c in '"\\\r\n'):
            raise SystemExit("unsupported debugfs filename in live root")
        return f'"{value}"'

    # Walk real directory inodes in batches. A symbolic link is removed as a
    # directory entry, and its target is never traversed.
    pending = {2: "/"}
    seen = set()
    commands = []
    remove_dirs = []
    while pending:
        parents, pending = pending, {}
        seen.update(parents)
        listing = debugfs([f"ls -p <{ino}>" for ino in parents])
        parent = None
        for line in listing.splitlines():
            if not line or line.startswith("debugfs: "):
                continue
            fields = line.split("/")
            if len(fields) != 8 or not fields[1].isdigit():
                raise SystemExit("invalid debugfs directory listing in live root")
            ino, name = int(fields[1]), fields[5]
            if not ino or name == "..":
                continue
            if name == ".":
                parent = ino
                continue
            if parent not in parents:
                raise SystemExit("invalid live root directory inode")
            if parent == 2 and name not in ("tmp", "home"):
                continue
            path = parents[parent].rstrip("/") + "/" + name
            directory = int(fields[2], 8) & 0o170000 == 0o040000
            if parent == 2 and not directory:
                raise SystemExit(f"live root requires a directory at {path}")
            if directory:
                if ino in seen or ino in pending:
                    raise SystemExit("duplicate directory in live root")
                pending[ino] = path
                if parent != 2 and path not in ("/tmp/.X11-unix", "/tmp/.ICE-unix"):
                    remove_dirs.append((parent, name))
            else:
                commands.extend([f"cd <{parent}>", f"rm {quote(name)}"])
    for parent, name in reversed(remove_dirs):
        commands.extend([f"cd <{parent}>", f"rmdir {quote(name)}"])
    commands.append("cd /")
    template = ROOT / "src/sysroot/home"
    for source in sorted(template.rglob("*")):
        target = quote("/home/" + source.relative_to(template).as_posix())
        if source.is_symlink():
            commands.append(f"symlink {target} {quote(os.readlink(source))}")
        elif source.is_dir():
            commands.append(f"mkdir {target}")
        elif source.is_file():
            commands.append(f"write {quote(str(source))} {target}")
        else:
            raise SystemExit(f"unsupported live home entry: {source}")
        stat = source.lstat()
        for field, value in (("uid", stat.st_uid), ("gid", stat.st_gid), ("mode", stat.st_mode)):
            commands.append(f"set_inode_field {target} {field} {value}")
    debugfs(commands, write=True)


LIVE_PART_SIZE = 512 * 1024**2


def split_live_root(image: Path) -> int:
    """Keep each Multiboot transfer within the GRUB BIOS file size range."""
    size = image.stat().st_size
    count = (size + LIVE_PART_SIZE - 1) // LIVE_PART_SIZE
    if not 1 <= count <= 6:
        raise SystemExit("invalid packed live root size")
    if count > 1:
        with image.open("r+b") as source:
            source.seek(LIVE_PART_SIZE)
            for index in range(1, count):
                remaining = min(LIVE_PART_SIZE, size - source.tell())
                with image.with_name(f"{image.name}.{index}").open("xb") as part:
                    while remaining:
                        chunk = source.read(min(remaining, 1024**2))
                        if not chunk:
                            raise SystemExit("packed live root was truncated during splitting")
                        part.write(chunk)
                        remaining -= len(chunk)
            source.truncate(LIVE_PART_SIZE)
    return count


def iso_grub_config(console: bool, parts: int = 1) -> str:
    modules = "".join(
        f"    module --nounzip /boot/mos-root.lz4{'.' + str(i) if i else ''} mos-root\n"
        for i in range(parts)
    )
    entries = [("GNU/MOS", "3" if console else ""),
               ("GNU/MOS (console)", "3"), ("GNU/MOS (debug)", "verbose=2")]
    config = """set timeout=5
set default=0
insmod all_video
set gfxmode=auto
set gfxpayload=keep
"""
    for title, arguments in entries:
        config += (
            f"menuentry '{title}' {{\n"
            "    search --no-floppy --file --set=root /boot/mos-root.lz4\n"
            f"    multiboot /boot/kernel root=mosram0 {arguments}\n"
            f"{modules}"
            "    boot\n}\n"
        )
    return config


def create_iso(output: Path | None = None, console: bool = False, *, sysroot_kernel: bool = False) -> None:
    """Package the installed disk into a BIOS and x86-64 UEFI live ISO."""
    if ARCH != "x64":
        raise SystemExit("live ISO creation requires --arch x64")
    if not IMAGE.is_file():
        raise SystemExit(f"installed image missing: {IMAGE}; run ./lfs setup")
    for command in ("grub-mkrescue", "xorriso", "mcopy", "sfdisk", "qemu-img", "debugfs",
                    "e2fsck", "losetup", "zerofree"):
        if not shutil.which(command):
            raise SystemExit(f"ISO creation requires host command: {command}")
    for platform in ("i386-pc", "x86_64-efi"):
        if not (Path("/usr/lib/grub") / platform / "modinfo.sh").is_file():
            raise SystemExit(
                f"host GRUB modules missing: {platform}; install grub-pc-bin and grub-efi-amd64-bin"
            )
    output = (output or WORK / "gnu-mos-x64.iso").expanduser().resolve()
    if output.exists():
        raise SystemExit(f"output already exists: {output}")
    if output.suffix.lower() != ".iso":
        raise SystemExit("ISO output must use the .iso extension")
    attached = subprocess.check_output(
        ["losetup", "--associated", str(IMAGE.resolve())], text=True
    )
    if attached.strip():
        raise SystemExit("ISO creation requires an image without attached loop devices")
    table = json.loads(subprocess.check_output(
        ["sfdisk", "--json", str(IMAGE)], text=True
    ))["partitiontable"]
    partitions = table.get("partitions", [])
    if len(partitions) != 1:
        raise SystemExit("ISO creation requires one installed image partition")
    sector_size = table.get("sectorsize", 512)
    offset = partitions[0]["start"] * sector_size
    size = partitions[0]["size"] * sector_size
    if offset < 512 or size < 1024 or offset + size > IMAGE.stat().st_size:
        raise SystemExit("installed image partition is outside the image")
    output.parent.mkdir(parents=True, exist_ok=True)
    # The output is published only after xorriso validates both boot entries.
    with tempfile.TemporaryDirectory(prefix="lfs-iso-", dir=output.parent) as name:
        stage = Path(name)
        root_image = stage / "root.ext3"
        tree = stage / "iso"
        boot = tree / "boot"
        (boot / "grub").mkdir(parents=True)
        image_stat = IMAGE.stat()
        partition_source = {"driver": "raw", "offset": offset, "size": size,
                            "file": {"driver": "file", "filename": str(IMAGE.resolve())}}
        run("qemu-img", "convert", "-p", "-O", "raw",
            "json:" + json.dumps(partition_source), str(root_image))
        current_stat = IMAGE.stat()
        if (image_stat.st_ino, image_stat.st_size, image_stat.st_mtime_ns) != (
            current_stat.st_ino, current_stat.st_size, current_stat.st_mtime_ns
        ):
            raise SystemExit("installed image changed during ISO extraction")
        try:
            run("e2fsck", "-f", "-y", str(root_image))
        except subprocess.CalledProcessError as error:
            # Codes 1 and 2 report corrected filesystems, with bit 2 denoting
            # a reboot requirement that does not apply to an offline copy.
            if error.returncode not in (1, 2, 3):
                raise
        kernel = boot / "kernel"
        # debugfs command quoting is independent of shell quoting.
        if any(c in str(kernel) for c in ('"', "\\", "\n", "\r")):
            raise SystemExit("ISO staging path contains unsupported debugfs characters")
        if sysroot_kernel:
            shutil.copy(SYSROOT / "boot/kernel", kernel)
            run("debugfs", "-w", "-R", "rm /boot/kernel", str(root_image))
            run("debugfs", "-w", "-R", f'write "{kernel}" /boot/kernel', str(root_image))
            kernel.unlink()
        run("debugfs", "-R", f'dump /boot/kernel "{kernel}"', str(root_image))
        if not kernel.is_file() or not kernel.stat().st_size:
            raise SystemExit("installed image does not contain /boot/kernel")
        if sysroot_kernel and kernel.read_bytes() != (SYSROOT / "boot/kernel").read_bytes():
            raise SystemExit("ISO kernel installation failed")
        if b"live-root: mosram0 bytes=%llu compressed=%llu parts=%u" not in kernel.read_bytes():
            raise SystemExit("kernel lacks segmented live-root support. Build MOS and use ./lfs iso --sysroot-kernel")
        live_fstab = stage / "fstab"
        shutil.copyfile(ROOT / "src/sysroot/etc/mos-live/fstab", live_fstab)
        if any(c in str(live_fstab) for c in ('"', "\\", "\n", "\r")):
            raise SystemExit("ISO staging path contains unsupported debugfs characters")
        run("debugfs", "-w", "-R", "rm /etc/fstab", str(root_image))
        run("debugfs", "-w", "-R", f'write "{live_fstab}" /etc/fstab', str(root_image))
        extracted_fstab = stage / "check-fstab"
        run("debugfs", "-R", f'dump /etc/fstab "{extracted_fstab}"', str(root_image))
        if not extracted_fstab.is_file() or extracted_fstab.read_bytes() != live_fstab.read_bytes():
            raise SystemExit("ISO live root fstab installation failed")
        clean_live_root(root_image)
        run("e2fsck", "-f", "-n", str(root_image))
        run("zerofree", str(root_image))
        pack_live_root(root_image, boot / "mos-root.lz4")
        root_image.unlink()
        parts = split_live_root(boot / "mos-root.lz4")
        (boot / "grub/grub.cfg").write_text(iso_grub_config(console, parts))
        (boot / "grub/loopback.cfg").write_text("configfile /boot/grub/grub.cfg\n")
        candidate = stage / "gnu-mos.iso"
        run("grub-mkrescue", "--locales=", "--fonts=", "-o", str(candidate),
            str(tree), "-volid", "GNU_MOS")
        report = subprocess.check_output(
            ["xorriso", "-indev", str(candidate), "-report_el_torito", "plain"],
            stderr=subprocess.STDOUT, text=True,
        )
        if not re.search(r"El Torito boot img\s*:\s*\d+\s+BIOS\s+y", report) or not re.search(
            r"El Torito boot img\s*:\s*\d+\s+UEFI\s+y", report
        ):
            raise SystemExit("ISO requires bootable BIOS and UEFI El Torito entries")
        # Hard-link publication refuses an output created concurrently.
        os.link(candidate, output)
    print(f"ISO: {output}")


def qemu_usb_image() -> Path | None:
    configured = os.environ.get("MOS_USB_IMAGE")
    if not configured:
        return None
    image = Path(configured).expanduser().resolve()
    if not image.is_file():
        raise SystemExit(f"USB data image does not exist: {image}")
    return image


def qemu_camera() -> tuple[str, Path] | None:
    selection = os.environ.get("MOS_USB_CAMERA", "auto")
    if selection == "none":
        return None
    candidates = []
    if selection == "auto":
        for entry in sorted(Path("/sys/class/video4linux").glob("video*")):
            device = (entry / "device").resolve()
            for parent in (device, *device.parents):
                if (parent / "idVendor").is_file():
                    candidates.append(parent)
                    break
        # USB descriptors remain available while the host video driver is detached.
        for device in sorted(USB_SYSFS.iterdir()):
            if not (device / "idVendor").is_file():
                continue
            for interface in sorted(device.glob(device.name + ":*")):
                try:
                    video_class = (interface / "bInterfaceClass").read_text().strip()
                    subclass = (interface / "bInterfaceSubClass").read_text().strip()
                except OSError:
                    continue
                if video_class == "0e" and subclass == "02":
                    candidates.append(device)
                    break
    elif re.fullmatch(r"[0-9]+:[0-9]+(?:\.[0-9]+)*", selection):
        bus, port = selection.split(":", 1)
        candidates.append(USB_SYSFS / f"{int(bus)}-{port}")
    else:
        raise SystemExit("MOS_USB_CAMERA requires auto, none, or BUS:PORT")
    for device in candidates:
        if not (device / "busnum").is_file() or not (device / "devnum").is_file():
            continue
        bus = int((device / "busnum").read_text())
        address = int((device / "devnum").read_text())
        port = (device / "devpath").read_text().strip()
        return (
            f"usb-host,id=usb-camera,bus=usb.0,port=5,hostbus={bus},hostport={port},isobsize=256,isobufs=8",
            Path(f"/dev/bus/usb/{bus:03d}/{address:03d}"),
        )
    if selection != "auto":
        raise SystemExit(f"USB camera is unavailable: {selection}")
    return None


@contextmanager
def qemu_camera_access(camera: tuple[str, Path] | None):
    if camera is None or os.geteuid() == 0 or os.access(camera[1], os.R_OK | os.W_OK):
        yield
        return
    if not shutil.which("getfacl") or not shutil.which("setfacl"):
        raise SystemExit("USB camera access requires the host acl package")
    with tempfile.NamedTemporaryFile(prefix="mos-camera-acl-", mode="w") as backup:
        acl = subprocess.check_output(["getfacl", "--absolute-names", str(camera[1])], text=True)
        backup.write(acl)
        backup.flush()
        sudo_run("setfacl", "-m", f"u:{os.getuid()}:rw", str(camera[1]))
        try:
            yield
        finally:
            sudo_run("setfacl", "--restore=" + backup.name)


def check_vfio_group(vf: Path, memory: str) -> None:
    group = (vf / "iommu_group").resolve(strict=True)
    if not group.name.isdecimal() or {p.name for p in (group / "devices").iterdir()} != {vf.name}:
        raise ValueError("VF requires an isolated IOMMU group")
    # Linux VFIO_GROUP_GET_STATUS reports viability and container ownership.
    status = bytearray(struct.pack("II", 8, 0))
    with (VFIO_DEV / "vfio").open("r+b", buffering=0), \
         (VFIO_DEV / group.name).open("r+b", buffering=0) as device:
        fcntl.ioctl(device.fileno(), 0x3B67, status)
    _, flags = struct.unpack("II", status)
    if (flags & 3) != 1:
        raise ValueError("VFIO group unavailable or already assigned")
    limit = resource.getrlimit(resource.RLIMIT_MEMLOCK)[0]
    if os.geteuid() and limit != resource.RLIM_INFINITY and limit < int(memory) * 1024 * 1024:
        raise ValueError("locked memory limit below guest RAM")


def sriov_vf(memory: str) -> tuple[str | None, str]:
    """Select an isolated Intel VF already reserved for PCI assignment."""
    if ARCH != "x64":
        return None, "MOS Intel VF support requires x64"
    reasons = []
    for pf in sorted(PCI_SYSFS.glob("*")):
        try:
            if not (pf / "sriov_totalvfs").exists():
                continue
            if int((pf / "class").read_text(), 16) >> 16 != 3:
                continue
            total = int((pf / "sriov_totalvfs").read_text())
            if total <= 0:
                continue
            enabled = int((pf / "sriov_numvfs").read_text())
            if not 0 < enabled <= total:
                reasons.append(f"{pf.name} has {enabled} of {total} VFs enabled")
                continue
        except (OSError, ValueError) as error:
            reasons.append(f"{pf.name} SR-IOV query failed ({error})")
            continue
        links = sorted(pf.glob("virtfn[0-9]*"))
        if not links:
            reasons.append(f"{pf.name} has no VF links")
        for link in links:
            try:
                vf = link.resolve(strict=True)
                if vf.samefile(pf) or not (vf / "physfn").samefile(pf):
                    raise ValueError("invalid physical function link")
                if (int((vf / "vendor").read_text(), 16) != 0x8086 or
                        int((vf / "class").read_text(), 16) >> 16 != 3 or
                        int((vf / "device").read_text(), 16) not in (0xa788, 0xa7aa) or
                        int((vf / "revision").read_text(), 16) != 4):
                    raise ValueError("unsupported MOS Intel VF")
                if (vf / "driver").resolve(strict=True).name != "vfio-pci":
                    raise ValueError("VF is not bound to vfio-pci")
                check_vfio_group(vf, memory)
                return vf.name, ""
            except (OSError, ValueError, RuntimeError) as error:
                reasons.append(f"{pf.name}/{link.name} ({error})")
    return None, ", ".join(reasons) or "no SR-IOV display controller detected"


def host_render_node(env: dict[str, str]) -> str | None:
    """Select one accessible DRM render node per physical PCI GPU."""
    override = env.get("MOS_VIDEO_RENDER_NODE")
    candidates = []
    for pci in sorted(PCI_SYSFS.glob("*")):
        try:
            if (pci / "physfn").exists() or int((pci / "class").read_text(), 16) >> 16 != 3:
                continue
        except (ValueError, OSError):
            continue
        for entry in sorted((pci / "drm").glob("renderD[0-9]*")):
            node = DRI_DEV / entry.name
            try:
                if override and not node.samefile(override):
                    continue
                with node.open("r+b", buffering=0):
                    candidates.append((pci, node))
                break
            except OSError:
                continue
    if not candidates:
        return override or None

    pci, node = candidates[1] if len(candidates) > 1 else candidates[0]
    driver = (pci / "driver").resolve().name
    if driver == "nvidia":
        env.setdefault("__NV_PRIME_RENDER_OFFLOAD", "1")
        env.setdefault("__GLX_VENDOR_LIBRARY_NAME", "nvidia")
    else:
        env.setdefault("DRI_PRIME", "pci-" + re.sub(r"[:.]", "_", pci.name))
    print(f"Host GPU: {pci.name} ({driver}, {node})", file=sys.stderr)
    return override or str(node)


def qemu_gpu(gpu: str, memory: str, rendernode: str | None = None) -> list[str]:
    # Virtio supplies scanout and the guest fallback if GuC negotiation fails.
    device = "virtio-vga-gl,hostmem=256M,blob=true,venus=true"
    if rendernode:
        device += ",video-rendernode=" + rendernode
    args = ["-vga", "none", "-device", device]
    if gpu == "virtio":
        return args
    vf, reason = sriov_vf(memory)
    if vf is None:
        if gpu == "sriov":
            raise SystemExit(f"SR-IOV unavailable: {reason}")
        print(f"GPU: virtio ({reason})", file=sys.stderr)
        return args
    print(f"GPU: Intel SR-IOV VF {vf} with virtio display", file=sys.stderr)
    args.extend(["-device", f"vfio-pci,host={vf},x-igd-legacy-mode=off,x-igd-opregion=off"])
    return args


def qemu(extra: list[str], gpu: str = "auto") -> None:
    if not IMAGE.exists():
        raise SystemExit("run requires ./lfs setup")
    serial = "file:" + str(WORK / "krn.log")
    qemu_extra = list(extra)
    memory = os.environ.get("LFS_RAM", "16384")
    executable = str(WORK / "tools/qemu/bin/qemu-system-x86_64")
    if not Path(executable).is_file():
        raise SystemExit(
            "desktop QEMU is missing; run ./lfs build --all to build qemu-host"
        )
    env = os.environ.copy()
    if NO_GUI and gpu != "auto":
        raise SystemExit("--gpu virtio and --gpu sriov require graphical mode")
    if not NO_GUI:
        rendernode = host_render_node(env)
        gpu_args = qemu_gpu(gpu, memory, rendernode)
        for index, option in enumerate(qemu_extra[:-1]):
            display = qemu_extra[index + 1]
            if (rendernode and option == "-display" and display.split(",")[0] == "egl-headless"
                    and "rendernode=" not in display):
                qemu_extra[index + 1] += ",rendernode=" + rendernode
    usb_image = qemu_usb_image()
    camera = qemu_camera()
    command = [
        executable,
        "-machine", "i8042=off",
        "-enable-kvm",
        "-cpu",
        "host",
        "-m",
        memory,
        "-smp",
        "8",
        # The i686 kernel maps PCI MMIO only below 4 GiB.
        "-fw_cfg",
        "name=opt/org.seabios/pci64,string=0",
        "-drive",
        f"file={IMAGE},format=raw,if=none,id=system-disk",
        "-device", "nvme,drive=system-disk,serial=MOSNVME0001,bootindex=0",
        "-netdev",
        "tap,id=net0,ifname=lfs-tap0,script=no,downscript=no",
        "-device",
        "e1000,netdev=net0,mac=52:54:00:12:34:56",
        "-device", "qemu-xhci,id=usb,p2=8,p3=8",
        "-device", "usb-kbd,id=usb-keyboard,bus=usb.0,port=1",
        "-device", "usb-mouse,id=usb-mouse,bus=usb.0,port=2",
    ]
    if usb_image is not None:
        command.extend([
            "-blockdev", json.dumps({"driver": "file", "node-name": "usb-file", "filename": str(usb_image)}),
            "-blockdev", json.dumps({"driver": "raw", "node-name": "usbdata", "file": "usb-file"}),
            "-device", "usb-storage,id=usb-disk,bus=usb.0,port=3,drive=usbdata,removable=true",
        ])
    if camera is not None:
        command.extend(["-device", camera[0]])
    if "-audiodev" not in qemu_extra and "-audio" not in qemu_extra:
        audio_backend = os.environ.get("MOS_AUDIO_BACKEND", "sdl")
        audio_options = f"{audio_backend},id=audio0"
        if not any(option.startswith("out.frequency=") for option in audio_backend.split(",")):
            audio_options += ",out.frequency=48000"
        command.extend(
            [
                "-audiodev",
                audio_options,
                "-device",
                "usb-audio,id=usb-audio,bus=usb.0,port=4,audiodev=audio0,buffer=65536",
            ]
        )
    if not NO_GUI:
        command.extend(gpu_args)
        if "-display" not in qemu_extra:
            command.extend(["-display", "sdl,gl=on,full-screen=off"])
    if not NO_GUI:
        command.extend([
            "-object", f"memory-backend-memfd,id=mos-memory,size={memory}M,share=on",
            "-machine", "memory-backend=mos-memory",
        ])
    command.extend(["-serial", serial])
    command.extend(qemu_extra)
    if not NO_GUI:
        # VirGL video imports host VA surfaces through EGL images.
        env["SDL_VIDEO_X11_FORCE_EGL"] = "1"
    with qemu_camera_access(camera), qemu_network():
        run(*command, env=env)


@contextmanager
def qemu_network():
    interface = "lfs-tap0"
    gateway = "10.0.6.1"
    subnet = "10.0.6.0/24"
    pid_file = WORK / "lfs-dnsmasq.pid"
    tap_created = False
    nat_added = False
    forward_out_added = False
    forward_in_added = False
    dnsmasq_started = False
    forwarding = None
    try:
        sudo_run(
            "ip",
            "tuntap",
            "add",
            "dev",
            interface,
            "mode",
            "tap",
            "user",
            str(os.getuid()),
        )
        tap_created = True
        sudo_run("ip", "addr", "add", gateway + "/24", "dev", interface)
        sudo_run("ip", "link", "set", interface, "up")
        forwarding = subprocess.check_output(
            ["sysctl", "-n", "net.ipv4.ip_forward"], text=True
        ).strip()
        if forwarding != "1":
            sudo_run("sysctl", "-qw", "net.ipv4.ip_forward=1")
        sudo_run(
            "iptables",
            "-t",
            "nat",
            "-A",
            "POSTROUTING",
            "-s",
            subnet,
            "-j",
            "MASQUERADE",
        )
        nat_added = True
        sudo_run("iptables", "-A", "FORWARD", "-i", interface, "-j", "ACCEPT")
        forward_out_added = True
        sudo_run(
            "iptables",
            "-A",
            "FORWARD",
            "-o",
            interface,
            "-m",
            "conntrack",
            "--ctstate",
            "ESTABLISHED,RELATED",
            "-j",
            "ACCEPT",
        )
        forward_in_added = True
        sudo_run(
            "dnsmasq",
            "--conf-file=/dev/null",
            "--interface=" + interface,
            "--bind-interfaces",
            "--except-interface=lo",
            "--listen-address=" + gateway,
            "--dhcp-range=10.0.6.2,10.0.6.20,1h",
            "--dhcp-option=option:router," + gateway,
            "--dhcp-option=option:dns-server," + gateway,
            "--pid-file=" + str(pid_file),
            "--log-facility=/dev/null",
        )
        dnsmasq_started = True
        yield
    finally:
        if dnsmasq_started:
            pid = pid_file.read_text().strip() if pid_file.exists() else ""
            if pid.isdecimal():
                cleanup_network("kill", pid)
            pid_file.unlink(missing_ok=True)
        if forward_in_added:
            cleanup_network(
                "iptables",
                "-D",
                "FORWARD",
                "-o",
                interface,
                "-m",
                "conntrack",
                "--ctstate",
                "ESTABLISHED,RELATED",
                "-j",
                "ACCEPT",
            )
        if forward_out_added:
            cleanup_network(
                "iptables", "-D", "FORWARD", "-i", interface, "-j", "ACCEPT"
            )
        if nat_added:
            cleanup_network(
                "iptables",
                "-t",
                "nat",
                "-D",
                "POSTROUTING",
                "-s",
                subnet,
                "-j",
                "MASQUERADE",
            )
        if forwarding not in (None, "1"):
            cleanup_network("sysctl", "-qw", "net.ipv4.ip_forward=" + forwarding)
        if tap_created:
            cleanup_network("ip", "tuntap", "del", "dev", interface, "mode", "tap")


def cleanup_network(*command: str) -> None:
    result = subprocess.run(
        command if os.geteuid() == 0 else ("sudo", *command),
        capture_output=True,
        text=True,
    )
    if result.returncode:
        print(
            f"network cleanup failed: {' '.join(command)}: {result.stderr.strip()}",
            file=sys.stderr,
        )


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="lfs")
    commands = parser.add_subparsers(dest="command", required=True)
    setup_parser = commands.add_parser(
        "setup", help="install the built system into a bootable image"
    )
    setup_parser.add_argument(
        "--no-gui", action="store_true", help="install the console system image"
    )
    iso_parser = commands.add_parser("iso", help="package the installed x64 system as a BIOS/UEFI live ISO")
    iso_parser.add_argument("-o", "--output", type=Path, help="output .iso path")
    iso_parser.add_argument("--sysroot-kernel", action="store_true",
                            help="install the built x64 kernel in the ISO copy")
    iso_parser.add_argument("--no-gui", action="store_true", help="select console boot by default")
    build_parser = commands.add_parser(
        "build", help="fetch and build packages in order"
    )
    build_parser.add_argument(
        "--all",
        action="store_true",
        dest="all_mode",
        help="process all selected packages",
    )
    build_parser.add_argument(
        "--rebuild",
        "-r",
        action="store_true",
        dest="rebuild_mode",
        help="delete all .done markers and continue the normal build",
    )
    build_parser.add_argument(
        "--no-gui",
        action="store_true",
        help="build missing console packages using shared artifacts",
    )
    run_parser = commands.add_parser("run", help="boot MOS and lfs.img with QEMU")
    run_parser.add_argument(
        "--no-gui", action="store_true", help="boot the console system image"
    )
    run_parser.add_argument(
        "--gpu", choices=("auto", "virtio", "sriov"), default="auto",
        help="select native Intel VF or virtio rendering (default: auto)",
    )
    run_parser.add_argument(
        "args",
        nargs=argparse.REMAINDER,
        help="additional QEMU arguments",
    )
    status_parser = commands.add_parser(
        "status", aliases=["stats"], help="show package and image state"
    )
    status_parser.add_argument(
        "--no-gui", action="store_true", help="show console packages and image"
    )
    parser.add_argument(
        "--arch",
        choices=TARGETS,
        default="x64",
        help="target architecture (default: x64)",
    )
    for command_parser in (setup_parser, build_parser, run_parser, status_parser, iso_parser):
        command_parser.add_argument(
            "--arch",
            choices=TARGETS,
            default=argparse.SUPPRESS,
            help="target architecture (default: x64)",
        )
    ns = parser.parse_args(argv)
    select_workspace(getattr(ns, "no_gui", False), ns.arch)
    if ns.command == "setup":
        setup(ns.no_gui)
    elif ns.command == "iso":
        create_iso(ns.output, ns.no_gui, sysroot_kernel=ns.sysroot_kernel)
    elif ns.command == "build":
        build(ns.all_mode, ns.rebuild_mode, ns.no_gui)
    elif ns.command == "run":
        qemu(ns.args[1:] if ns.args[:1] == ["--"] else ns.args, gpu=ns.gpu)
    elif ns.command in ("status", "stats"):
        status(ns.no_gui)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main(sys.argv[1:]))
    except KeyboardInterrupt:
        print(f"\n{YELLOW}interrupted{RESET}", file=sys.stderr)
        raise SystemExit(130)
    except subprocess.CalledProcessError as error:
        command = " ".join(str(part) for part in error.cmd)
        print(
            f"{RED}error{RESET}: command failed ({error.returncode}): {command}",
            file=sys.stderr,
        )
        raise SystemExit(error.returncode or 1)
    except Exception as error:
        print(f"{RED}error{RESET}: {error}", file=sys.stderr)
        raise SystemExit(1)
