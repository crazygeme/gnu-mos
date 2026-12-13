# Native Mesa Shader Tools

This package installs Mesa 25.1.9 `mesa_clc` and `vtn_bindgen2` into
`.workspace/<arch>/tools/bin`. The tools execute on the build host and generate
internal shaders for the target Mesa build. libclc SPIR-V and OpenCL headers
are embedded in `mesa_clc`.

The build uses the configured native host development packages. The
`glibc-once-flag.patch` file retains the pthread-based C11 thread adapter and
uses libc's `once_flag` definition when available. Its storage size must match
`pthread_once_t`.

`LFS_HOST_PREFIX` optionally identifies a separate host dependency root with a
`usr` directory. Its pkg-config definitions must identify that installed prefix.
The native build searches its headers, libraries, LLVM 19 tools, and pkg-config
files. Native executables retain runtime library paths to this dependency root.
