# Clang Toolchains

Prebuilt, vendored LLVM/Clang toolchains for Linux, Windows and macOS, built from source
with one script (`build_tc.py`) and published as GitHub release assets.

Each package contains the compiler and everything needed to build tools on top of
Clang's C++ API (reflection and code generators, not just libclang).

## What's in a package

| | Linux | Windows | macOS |
|---|---|---|---|
| clang, clang++, clang-cl | ✓ | ✓ | ✓ |
| lld (ld.lld, lld-link) | ✓ | ✓ | ✓ |
| compiler-rt (builtins, sanitizers) | ✓ | ✓ | ✓ |
| llvm-ar, llvm-nm, llvm-objcopy, llvm-objdump, llvm-strip, llvm-symbolizer, llvm-ranlib | ✓ | ✓ | ✓ |
| llvm-lib | | ✓ | |
| mold | ✓ | | |
| libclang (C API) + headers | ✓ | ✓ | ✓ |
| LLVM and Clang C++ headers, `llvm-config`, CMake packages | ✓ | ✓ | ✓ |
| LLVM / Clang libraries | shared: `libLLVM`, `libclang-cpp` | static: every `LLVM*.lib` and `clang*.lib` | shared: `libLLVM`, `libclang-cpp` |
| LTO plugin (`libLTO`) | ✓ | | ✓ |

The tools link the same way the libraries ship: against the shared libraries on Linux and
macOS, statically on Windows. Windows builds use the dynamic CRT (`/MD`).

Every package has a `MANIFEST` with the exact versions it was built from (LLVM, mold,
MSVC, Windows SDK, macOS SDK, base image) and the licenses under `share/licenses/`.

## Supported hosts

| Package | Runs on |
|---|---|
| `x86_64-unknown-linux-gnu` / `aarch64-unknown-linux-gnu` | Steam Runtime 4 or any distribution with a newer glibc and libstdc++ (glibc 2.41, libstdc++ 14.2 or later) |
| `x86_64-pc-windows-msvc` / `aarch64-pc-windows-msvc` | Windows 10 and later |
| `aarch64-apple-darwin` / `x86_64-apple-darwin` | macOS 13 and later (default deployment target) |

## Using a package

Extract it anywhere; everything is relative to the `tc/` folder.

```sh
tar -xf llvm-23.1.6-x86_64-unknown-linux-gnu.tar.xz
./tc/bin/clang++ --version
```

Building a tool against Clang's C++ API with CMake:

```cmake
find_package(Clang REQUIRED CONFIG PATHS "${TC_ROOT}/lib/cmake/clang" NO_DEFAULT_PATH)

add_executable(reflect-gen main.cpp)
target_include_directories(reflect-gen PRIVATE ${LLVM_INCLUDE_DIRS} ${CLANG_INCLUDE_DIRS})

if(WIN32)
    target_link_libraries(reflect-gen PRIVATE clangTooling clangASTMatchers)   # static
else()
    target_link_libraries(reflect-gen PRIVATE clang-cpp LLVM)                  # shared
endif()
```

A tool must use either the static libraries or the shared ones, never both: LLVM's global
state would exist twice in the process.

## Building

Requirements: Python 3.9+, CMake 3.31+, Ninja, network access for the source downloads.

### Linux

Builds inside the pinned Steam Runtime 4 SDK container (Podman):

```sh
python3 build_tc.py container
```

Packages land in `./out`; sources and build trees are kept in `./src` between runs.

### Windows

MSVC and the Windows SDK are downloaded automatically (latest by default) with
[portable-msvc](https://gist.github.com/mmozeiko/7f3162ec2988e81e56d5c4e22cde9977):

```bat
py build_tc.py msvc-versions
py build_tc.py build --accept-license
py build_tc.py build --accept-license --msvc-version 14.44 --sdk-version 26100
```

`--accept-license` accepts Microsoft's Visual Studio license terms. The downloaded MSVC and
Windows SDK are only used to build the toolchain; they are **not** part of the package and
must not be redistributed. Use a Dev Drive for `src/` and `out/` to speed up the build.

### macOS

Native build with the Xcode Command Line Tools (in a clean VM, e.g. via Apple's
Virtualization framework):

```sh
python3 build_tc.py build --platform macos
python3 build_tc.py build --platform macos --deployment-target 13.0 --sdkroot <MacOSX.sdk>
```

### Versions

Pinned at the top of `build_tc.py`:

```python
LLVM_VER = "23.1.6"
MOLD_VER = "2.42.1"        # last C++ release of mold
MSVC_VER = None            # None = latest
WINSDK_VER = None          # None = latest
SOURCE_DATE = "2026-11-29" # fixed mtimes in the archive
```

Archives are reproducible: sorted entries, fixed timestamps, root-owned. Each build writes
a `<archive>.sha256` file next to the package (check with `sha256sum -c`).

## Releases

Each release has one archive per platform, `llvm-<ver>-<triple>.tar.xz`, plus its
`llvm-<ver>-<triple>.tar.xz.sha256` file. Releases are built from the tagged revision of `build_tc.py`.

## Licenses

- LLVM: Apache License 2.0 with LLVM Exceptions (`share/licenses/llvm/`)
- mold: MIT (`share/licenses/mold/`)
- `build_tc.py`: see `LICENSE`