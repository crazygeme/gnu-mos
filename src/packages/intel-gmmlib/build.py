import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[2]))
from package_lib import cmake_install

cmake_install(
    "intel-gmmlib", "intel-gmmlib-22.8.2.tar.gz", "gmmlib-intel-gmmlib-22.8.2",
    options=("-DRUN_TEST_SUITE=OFF",),
)
