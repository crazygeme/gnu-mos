import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[2]))
from package_lib import archive_source

source = archive_source("mesa-shader-tools", "mesa-25.1.9.tar.xz", "mesa-25.1.9")
subprocess.run(["patch", "-p1", "-i", str(Path(__file__).with_name("glibc-once-flag.patch").resolve())],
               cwd=source, check=True)
workspace = Path(os.environ["LFS_WORKSPACE"])
tools = workspace / "tools"
build = workspace / "build/mesa-shader-tools"
env = os.environ.copy()
for key in (
    "CC", "CXX", "AR", "AS", "LD", "RANLIB", "STRIP", "NM",
    "CFLAGS", "CXXFLAGS", "CPPFLAGS", "LDFLAGS",
    "PKG_CONFIG_SYSROOT_DIR", "PKG_CONFIG_LIBDIR", "PKG_CONFIG_PATH",
):
    env.pop(key, None)
env.update(CC="/usr/bin/cc", CXX="/usr/bin/c++",
           PATH=f"{tools / 'bin'}:/usr/bin:/bin",
           LD_LIBRARY_PATH=str(tools / "lib"))
if env.get("LFS_HOST_PREFIX"):
    prefix = Path(env["LFS_HOST_PREFIX"]).resolve() / "usr"
    libraries = (prefix / "lib/x86_64-linux-gnu", prefix / "lib/llvm-19/lib")
    env["PATH"] = f"{tools / 'bin'}:{prefix / 'bin'}:{prefix / 'lib/llvm-19/bin'}:/usr/bin:/bin"
    env["PKG_CONFIG_PATH"] = ":".join(str(p) for p in (
        prefix / "lib/x86_64-linux-gnu/pkgconfig", prefix / "lib/pkgconfig",
        prefix / "share/pkgconfig",
        tools / "lib/pkgconfig",
    ))
    env["CFLAGS"] = env["CXXFLAGS"] = shlex.join([
        f"-I{prefix / 'include'}", f"-I{prefix / 'include/x86_64-linux-gnu'}",
    ])
    env["LDFLAGS"] = shlex.join([
        *(f"-L{p}" for p in libraries), "-Wl,--disable-new-dtags",
        *(f"-Wl,-rpath,{p}" for p in libraries),
    ])
    env["LD_LIBRARY_PATH"] = ":".join(map(str, (*libraries, tools / "lib")))
llvm_config = shutil.which("llvm-config-19", path=env["PATH"])
if llvm_config is None:
    raise RuntimeError("The native Mesa shader compiler requires llvm-config-19")
env["LLVM_CONFIG"] = llvm_config
subprocess.run(
    ["meson", "setup", *(["--reconfigure"] if (build / "meson-private/coredata.dat").exists() else []),
     str(build), str(source), f"--prefix={tools}",
     "--libdir=lib", "--buildtype=release", "-Dplatforms=",
     "-Dgallium-drivers=", "-Dvulkan-drivers=", "-Dglx=disabled",
     "-Degl=disabled", "-Dgbm=disabled", "-Dgles1=disabled", "-Dgles2=disabled",
     "-Dopengl=false", "-Dmesa-clc=enabled", "-Dinstall-mesa-clc=true",
     "-Dmesa-clc-bundle-headers=enabled", "-Dstatic-libclc=all",
     "-Dllvm=enabled", "-Dshared-llvm=enabled"],
    env=env, check=True,
)
subprocess.run(["meson", "compile", "-C", str(build), "-j", "4"], env=env, check=True)
subprocess.run(["meson", "install", "-C", str(build)], env=env, check=True)
