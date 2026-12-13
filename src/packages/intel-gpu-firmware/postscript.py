"""Install uncompressed i915 firmware paths."""
import os
from pathlib import Path
import subprocess

directory = Path(os.environ["LFS_SYSROOT"]) / "usr/lib/firmware/i915"
compressed = sorted(directory.rglob("*.zst"))
for source in compressed:
    if source.is_symlink():
        continue
    subprocess.run(["zstd", "--decompress", "--force", "--quiet", "--keep",
                    str(source), "-o", str(source.with_suffix(""))], check=True)
for source in compressed:
    if not source.is_symlink():
        continue
    target = source.readlink()
    output = source.with_suffix("")
    if target.suffix != ".zst" or target.is_absolute():
        raise RuntimeError(f"Unsupported i915 firmware alias: {source}")
    destination = target.with_suffix("")
    output.unlink(missing_ok=True)
    output.symlink_to(destination)
