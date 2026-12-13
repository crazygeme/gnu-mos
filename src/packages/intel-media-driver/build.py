import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[2]))
from package_lib import cmake_install

cmake_install(
    "intel-media-driver", "intel-media-25.2.6.tar.gz", "media-driver-intel-media-25.2.6",
    options=(
        "-DCMAKE_POLICY_VERSION_MINIMUM=3.5",
        "-DCMAKE_CXX_FLAGS=-O2 -m64 -Wno-error=array-bounds",
        "-DLIBVA_DRIVERS_PATH=/usr/lib/dri",
        "-DENABLE_KERNELS=ON",
        "-DENABLE_NONFREE_KERNELS=ON",
    ),
)
