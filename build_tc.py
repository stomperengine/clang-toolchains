#!/usr/bin/env python3
"""Build and package the vendored C/C++ toolchain: LLVM/Clang/lld (+ mold on Linux).

Ships the compiler and tools plus everything needed to build tools on top of Clang's
C++ API (not just libclang): the LLVM and Clang headers, llvm-config, the CMake package
files (find_package(LLVM) / find_package(Clang)) and the libraries:
  Linux/macOS: shared libLLVM + libclang-cpp (all of Clang: AST, Sema, Frontend,
               Tooling, ASTMatchers, ...); the tools link them too.
  Windows:     every LLVM and Clang library as a static .lib; the tools link statically.
libclang (C API) is included everywhere as well.

Usage:
  Linux (runs the build inside the pinned Steam Runtime 4 SDK container):
      python3 build_tc.py container

  Linux, already inside a suitable environment:
      python3 build_tc.py build --platform linux --src /src --out /out

  Windows (native; MSVC + Windows SDK are downloaded automatically via portable-msvc):
      py build_tc.py build --platform windows --accept-license
      (default: latest MSVC + SDK; pin with --msvc-version 14.44 --sdk-version 26100;
       list them with: py build_tc.py msvc-versions)

  macOS (native, with the Xcode Command Line Tools):
      python3 build_tc.py build --platform macos
      (optional: --macos-clt /Library/Developer/CommandLineTools --sdkroot <MacOSX.sdk>
       --deployment-target 13.0)

Requirements on the build host: python3 (3.9+), cmake (>= 3.31), ninja, network access
for the source downloads.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import platform as pyplatform
import shutil
import subprocess
import sys
import tarfile
import time
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

# --------------------------------------------------------------------------------------
# Versions and fixed settings
# --------------------------------------------------------------------------------------

LLVM_VER = "23.1.6"
# Last C++ release of mold (3.x is the Rust rewrite and needs cargo to build).
MOLD_VER = "2.42.1"
# Windows: MSVC toolset and Windows SDK versions. None = latest available (resolved at
# build time and recorded in the package MANIFEST); set e.g. "14.44" / "26100" to pin.
MSVC_VER: str | None = None
WINSDK_VER: str | None = None
SOURCE_DATE = "2026-11-29"  # reproducible mtimes in the package

LINUX_IMAGE = (
    "registry.gitlab.steamos.cloud/steamrt/steamrt4/sdk"
    "@sha256:0827d5839550c228b4e454ae2608ce09e0ff023d2bbb6bfceb9812eb5813b742"
)

DIST_COMPONENTS_COMMON = [
    # compiler, linker, runtimes
    "clang", "lld", "clang-resource-headers", "builtins", "runtimes",
    "llvm-ar", "llvm-ranlib", "llvm-nm", "llvm-objcopy", "llvm-objdump", "llvm-strip",
    "llvm-symbolizer",
    # libclang (C API)
    "libclang", "libclang-headers",
    # Clang/LLVM C++ API: shared libraries, headers, llvm-config, CMake package files
    "LLVM", "clang-cpp",
    "llvm-headers", "clang-headers", "llvm-config",
    "cmake-exports", "clang-cmake-exports",
]

# Downloads MSVC + Windows SDK from Microsoft's Visual Studio installer manifests.
# Pin it: set PORTABLE_MSVC_SHA256 to the hash of the revision you reviewed.
PORTABLE_MSVC_URL = "https://gist.githubusercontent.com/mmozeiko/7f3162ec2988e81e56d5c4e22cde9977/raw/portable-msvc.py"
PORTABLE_MSVC_SHA256 = ""

URLS = {
    "llvm": f"https://github.com/llvm/llvm-project/releases/download/llvmorg-{LLVM_VER}/llvm-project-{LLVM_VER}.src.tar.xz",
    "mold": f"https://github.com/rui314/mold/archive/refs/tags/v{MOLD_VER}.tar.gz",
}

# --------------------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------------------


def log(msg: str) -> None:
    print(f"==> {msg}", flush=True)


def die(msg: str) -> None:
    print(f"error: {msg}", file=sys.stderr, flush=True)
    sys.exit(1)


def run(cmd: list[str | Path], cwd: Path | None = None, env: dict[str, str] | None = None) -> None:
    printable = " ".join(str(c) for c in cmd)
    log(printable if cwd is None else f"(in {cwd}) {printable}")
    subprocess.run([str(c) for c in cmd], cwd=cwd, env=env, check=True)


def capture(cmd: list[str | Path], env: dict[str, str] | None = None) -> str:
    return subprocess.run([str(c) for c in cmd], env=env, check=True,
                          capture_output=True, text=True).stdout.strip()


def require_tool(name: str) -> None:
    if shutil.which(name) is None:
        die(f"'{name}' not found on PATH")


def download(url: str, dest: Path) -> None:
    if dest.exists():
        return
    log(f"downloading {url}")
    tmp = dest.with_suffix(dest.suffix + ".part")
    with urllib.request.urlopen(url) as resp, open(tmp, "wb") as f:
        shutil.copyfileobj(resp, f, length=1 << 20)
    tmp.replace(dest)


def untar(archive: Path, dest: Path) -> None:
    """Extract with the system tar (much faster than Python's tarfile; Windows 10+ ships
    tar.exe too). Falls back to tarfile if there's no tar, or if tar fails on Windows
    (e.g. symlinks without Developer Mode)."""
    tar = shutil.which("tar")
    if tar:
        try:
            run([tar, "-xf", archive, "-C", dest])
            return
        except subprocess.CalledProcessError:
            if os.name != "nt":
                raise
            log("system tar failed, falling back to Python's tarfile")
    with tarfile.open(archive) as tf:
        kwargs = {"filter": "data"} if hasattr(tarfile, "data_filter") else {}
        tf.extractall(dest, **kwargs)


def extract(archive: Path, dest_parent: Path, expected_dir: str) -> Path:
    target = dest_parent / expected_dir
    if target.exists():
        return target
    log(f"extracting {archive.name}")
    # Extract into a scratch dir and move into place at the end, so an interrupted
    # extraction never leaves a half-filled source tree that later runs would trust.
    tmp = dest_parent / f".extract-{expected_dir}"
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir()
    untar(archive, tmp)
    if not (tmp / expected_dir).exists():
        die(f"expected {expected_dir} inside {archive}")
    (tmp / expected_dir).rename(target)
    shutil.rmtree(tmp, ignore_errors=True)
    return target


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


# --------------------------------------------------------------------------------------
# Platform configuration
# --------------------------------------------------------------------------------------


@dataclass
class Platform:
    name: str                       # linux / windows / macos
    triple: str                     # used in the package name
    llvm_targets: str
    exe: str = ""                   # ".exe" on Windows
    dist_extra: list[str] = field(default_factory=list)
    dist_remove: list[str] = field(default_factory=list)
    shared: bool = True             # libLLVM + libclang-cpp (Unix); static libraries (Windows)
    env: dict[str, str] = field(default_factory=dict)   # extra env for all build steps
    cmake_args: list[str] = field(default_factory=list)
    host_cc: str = "gcc"
    host_cxx: str = "g++"
    manifest_extra: dict[str, str] = field(default_factory=dict)

    def tool(self, bindir: Path, name: str) -> Path:
        return bindir / f"{name}{self.exe}"

    @property
    def unix(self) -> bool:
        return self.name != "windows"


# Shared libLLVM + libclang-cpp, tools linked against libLLVM (and libclang-cpp on Unix).
SHARED_CMAKE_ARGS_UNIX = [
    "-DLLVM_BUILD_LLVM_DYLIB=ON",
    "-DLLVM_LINK_LLVM_DYLIB=ON",
    "-DCLANG_LINK_CLANG_DYLIB=ON",
]


def linux_platform() -> Platform:
    arch = pyplatform.machine()
    triple = {"x86_64": "x86_64-unknown-linux-gnu", "aarch64": "aarch64-unknown-linux-gnu"}.get(arch)
    if triple is None:
        die(f"unsupported Linux architecture: {arch}")
    return Platform(
        name="linux",
        triple=triple,
        llvm_targets="X86" if arch == "x86_64" else "AArch64",
        dist_extra=["LTO"],
        cmake_args=[
            *SHARED_CMAKE_ARGS_UNIX,
            "-DCMAKE_INSTALL_RPATH=$ORIGIN/../lib",
            "-DLLVM_ENABLE_ZLIB=ON",
        ],
        manifest_extra={"base-image": LINUX_IMAGE},
    )


def only_subdir(parent: Path, what: str) -> Path:
    subdirs = sorted(d for d in parent.iterdir() if d.is_dir()) if parent.is_dir() else []
    if len(subdirs) != 1:
        die(f"expected exactly one {what} in {parent}, found: {[d.name for d in subdirs]}")
    return subdirs[0]


def resolve_msvc_root(root: Path) -> tuple[Path, Path, str]:
    """Layout produced by portable-msvc (and by a normal VS install, for one version):
    <root>/VC/Tools/MSVC/<msvc-ver>/ and <root>/Windows Kits/10/{Include,Lib,bin}/<sdk-ver>/"""
    msvc = only_subdir(root / "VC" / "Tools" / "MSVC", "MSVC version")
    sdk = root / "Windows Kits" / "10"
    ver = only_subdir(sdk / "Include", "Windows SDK version").name
    return msvc, sdk, ver


def windows_arch() -> str:
    machine = pyplatform.machine().lower()
    arch = {"amd64": "x64", "x86_64": "x64", "arm64": "arm64", "aarch64": "arm64"}.get(machine)
    if arch is None:
        die(f"unsupported Windows architecture: {machine}")
    return arch


def portable_msvc_script(src: Path) -> Path:
    script = src / "portable-msvc.py"
    download(PORTABLE_MSVC_URL, script)
    digest = sha256_file(script)
    if PORTABLE_MSVC_SHA256 and digest != PORTABLE_MSVC_SHA256:
        die(f"portable-msvc.py hash mismatch: got {digest}, expected {PORTABLE_MSVC_SHA256}")
    if not PORTABLE_MSVC_SHA256:
        log(f"portable-msvc.py sha256 {digest} (set PORTABLE_MSVC_SHA256 to pin this revision)")
    return script


def version_key(v: str) -> tuple[int, ...]:
    return tuple(int(x) for x in v.split(".") if x.isdigit())


def latest_msvc_versions(src: Path) -> tuple[str, str]:
    """Ask portable-msvc which versions exist and pick the newest of each (numerically)."""
    out = capture([sys.executable, portable_msvc_script(src), "--show-versions"])
    found: dict[str, list[str]] = {}
    for line in out.splitlines():
        key, _, rest = line.partition(":")
        if key.strip() in ("MSVC versions", "Windows SDK versions"):
            found[key.strip()] = rest.split()
    msvc, sdk = found.get("MSVC versions"), found.get("Windows SDK versions")
    if not msvc or not sdk:
        die(f"could not parse portable-msvc --show-versions output:\n{out}")
    return max(msvc, key=version_key), max(sdk, key=version_key)


def fetch_msvc(src: Path, msvc_ver: str, sdk_ver: str, arch: str) -> Path:
    """Download MSVC (compiler, linker, CRT, STL) + Windows SDK with portable-msvc, once per
    version pair. Returns the root containing VC/ and 'Windows Kits/'.
    Microsoft's license applies; the result is not redistributable."""
    dest = src / f"msvc-{msvc_ver}-sdk-{sdk_ver}-{arch}"
    done = dest / ".complete"
    if done.exists():
        log(f"using MSVC {msvc_ver} + Windows SDK {sdk_ver} from {dest}")
        return dest / "msvc"
    shutil.rmtree(dest, ignore_errors=True)   # leftovers of an interrupted download
    dest.mkdir(parents=True)
    script = portable_msvc_script(src)
    run([sys.executable, script, "--accept-license",
         "--msvc-version", msvc_ver, "--sdk-version", sdk_ver,
         "--host", arch, "--target", arch], cwd=dest)
    shutil.rmtree(dest / "downloads", ignore_errors=True)
    resolve_msvc_root(dest / "msvc")          # fail now if the layout isn't as expected
    done.touch()
    return dest / "msvc"


def windows_platform(args: argparse.Namespace, src: Path) -> Platform:
    if not args.accept_license:
        die("the Windows build downloads MSVC and the Windows SDK; pass --accept-license "
            "to accept the Visual Studio license terms")
    arch = windows_arch()
    msvc_ver = args.msvc_version or MSVC_VER
    sdk_ver = args.sdk_version or WINSDK_VER
    if msvc_ver is None or sdk_ver is None:
        latest_msvc, latest_sdk = latest_msvc_versions(src)
        msvc_ver = msvc_ver or latest_msvc
        sdk_ver = sdk_ver or latest_sdk
        log(f"latest available: MSVC {latest_msvc}, Windows SDK {latest_sdk}")
    root = fetch_msvc(src, msvc_ver, sdk_ver, arch)
    msvc, sdk, ver = resolve_msvc_root(root)
    triple = "x86_64-pc-windows-msvc" if arch == "x64" else "aarch64-pc-windows-msvc"
    host_arch_dir = "Hostx64" if arch == "x64" else "Hostarm64"

    include = [msvc / "include"] + [sdk / "Include" / ver / d for d in ("ucrt", "shared", "um", "winrt", "cppwinrt")]
    lib = [msvc / "lib" / arch, sdk / "Lib" / ver / "ucrt" / arch, sdk / "Lib" / ver / "um" / arch]
    bins = [msvc / "bin" / host_arch_dir / arch, sdk / "bin" / ver / arch]
    for p in include + lib + bins:
        if not p.is_dir():
            die(f"expected directory missing in the downloaded MSVC/SDK: {p}")

    # Stage-0 compiler for building LLVM itself: MSVC's cl.exe by default,
    # or an existing clang-cl via --host-cc.
    host_cc = Path(args.host_cc).as_posix() if args.host_cc else "cl"
    env = {
        "INCLUDE": os.pathsep.join(str(p) for p in include),
        "LIB": os.pathsep.join(str(p) for p in lib),
        "PATH": os.pathsep.join(str(p) for p in bins) + os.pathsep + os.environ.get("PATH", ""),
    }
    return Platform(
        name="windows",
        triple=triple,
        llvm_targets="X86;AArch64",
        exe=".exe",
        dist_extra=["llvm-lib", "llvm-libraries", "clang-libraries"],
        dist_remove=["LLVM", "clang-cpp"],   # shared-library components, not built here
        shared=False,
        env=env,
        cmake_args=[
            # Static on Windows: every LLVM/Clang library ships as a .lib (llvm-libraries,
            # clang-libraries) and all tools link them statically. A Windows LLVM.dll /
            # clang-cpp.dll only exports annotated symbols and still has missing exports, and
            # objects compiled for the DLL carry __declspec(dllexport), so they can't double as
            # static libraries. If a tool built on these .lib files gets unresolved __imp_
            # symbols, the Clang headers think they're consuming a DLL: define
            # CLANG_BUILD_STATIC (and LLVM_BUILD_STATIC) in that tool.
            "-DLLVM_BUILD_LLVM_DYLIB=OFF",
            "-DLLVM_LINK_LLVM_DYLIB=OFF",
            "-DCLANG_LINK_CLANG_DYLIB=OFF",
            # /MD: matches the engine and any tool you link against these libraries.
            "-DCMAKE_MSVC_RUNTIME_LIBRARY=MultiThreadedDLL",
            # Forward slashes: CMake treats backslashes in these values as escapes.
            f"-DCMAKE_RC_COMPILER={(sdk / 'bin' / ver / arch / 'rc.exe').as_posix()}",
            f"-DCMAKE_MT={(sdk / 'bin' / ver / arch / 'mt.exe').as_posix()}",
            "-DLLVM_ENABLE_ZLIB=OFF",
        ],
        host_cc=host_cc,
        host_cxx=host_cc,
        manifest_extra={"msvc": msvc.name, "windows-sdk": ver},
    )


def macos_platform(args: argparse.Namespace) -> Platform:
    clt = Path(args.macos_clt or "/Library/Developer/CommandLineTools")
    sdkroot = args.sdkroot or capture(["xcrun", "--show-sdk-path"])
    if not Path(sdkroot).is_dir():
        die(f"macOS SDK not found: {sdkroot}")
    deployment = args.deployment_target or "13.0"
    arch = pyplatform.machine()
    triple = {"arm64": "aarch64-apple-darwin", "x86_64": "x86_64-apple-darwin"}.get(arch)
    if triple is None:
        die(f"unsupported macOS architecture: {arch}")
    return Platform(
        name="macos",
        triple=triple,
        llvm_targets="AArch64;X86",
        dist_extra=["LTO"],
        env={"SDKROOT": sdkroot, "MACOSX_DEPLOYMENT_TARGET": deployment},
        cmake_args=[
            *SHARED_CMAKE_ARGS_UNIX,
            f"-DCMAKE_OSX_SYSROOT={sdkroot}",
            f"-DCMAKE_OSX_DEPLOYMENT_TARGET={deployment}",
            "-DCMAKE_INSTALL_RPATH=@loader_path/../lib",
            "-DCMAKE_INSTALL_NAME_DIR=@rpath",
            "-DLLVM_ENABLE_ZLIB=ON",
            "-DCOMPILER_RT_ENABLE_IOS=OFF",
            "-DCOMPILER_RT_ENABLE_WATCHOS=OFF",
            "-DCOMPILER_RT_ENABLE_TVOS=OFF",
        ],
        host_cc=str(clt / "usr" / "bin" / "clang"),
        host_cxx=str(clt / "usr" / "bin" / "clang++"),
        manifest_extra={"macos-sdk": Path(sdkroot).name, "deployment-target": deployment},
    )


# --------------------------------------------------------------------------------------
# Build steps
# --------------------------------------------------------------------------------------


@dataclass
class Paths:
    src: Path        # downloads, extracted sources, build trees (persistent)
    out: Path        # packages
    stage: Path      # DESTDIR-style staging root
    prefix: str      # install prefix as seen by CMake
    stage_tc: Path   # where the package contents end up

    @property
    def llvm_build(self) -> Path:
        return self.src / "llvm-build"


def make_paths(plat: Platform, src: Path, out: Path) -> Paths:
    stage = out / f"stage-{plat.name}"
    if plat.unix:
        prefix = "/opt/tc"
        stage_tc = stage / "opt" / "tc"
    else:
        # DESTDIR doesn't combine with drive-letter paths, so install straight into the stage.
        stage_tc = stage / "tc"
        prefix = stage_tc.as_posix()
    return Paths(src=src, out=out, stage=stage, prefix=prefix, stage_tc=stage_tc)


def base_env(plat: Platform) -> dict[str, str]:
    env = dict(os.environ)
    env.update(plat.env)
    return env


def build_llvm(plat: Platform, p: Paths, llvm_src: Path) -> None:
    components = [c for c in DIST_COMPONENTS_COMMON + plat.dist_extra if c not in plat.dist_remove]
    cmake = [
        "cmake", "-S", llvm_src / "llvm", "-B", p.llvm_build, "-G", "Ninja",
        "-DCMAKE_BUILD_TYPE=Release",
        f"-DCMAKE_INSTALL_PREFIX={p.prefix}",
        f"-DCMAKE_C_COMPILER={plat.host_cc}",
        f"-DCMAKE_CXX_COMPILER={plat.host_cxx}",
        "-DLLVM_ENABLE_PROJECTS=clang;lld",
        "-DLLVM_ENABLE_RUNTIMES=compiler-rt",
        f"-DLLVM_TARGETS_TO_BUILD={plat.llvm_targets}",
        "-DLLVM_ENABLE_ASSERTIONS=OFF",
        "-DLLVM_STATIC_LINK_CXX_STDLIB=OFF",
        "-DLLVM_ENABLE_ZSTD=OFF", "-DLLVM_ENABLE_LIBXML2=OFF",
        "-DLLVM_INCLUDE_TESTS=OFF", "-DLLVM_INCLUDE_BENCHMARKS=OFF", "-DLLVM_INCLUDE_EXAMPLES=OFF",
        "-DLLVM_INSTALL_UTILS=ON",
        "-DCLANG_DEFAULT_LINKER=lld",
        "-DCOMPILER_RT_BUILD_SANITIZERS=ON", "-DCOMPILER_RT_BUILD_XRAY=OFF",
        "-DCOMPILER_RT_BUILD_MEMPROF=OFF", "-DCOMPILER_RT_BUILD_CTX_PROFILE=OFF",
        "-DLLVM_PARALLEL_LINK_JOBS=2",
        f"-DLLVM_DISTRIBUTION_COMPONENTS={';'.join(components)}",
        *plat.cmake_args,
    ]
    env = base_env(plat)
    run(cmake, env=env)
    run(["ninja", "-C", p.llvm_build], env=env)


def install_llvm(plat: Platform, p: Paths) -> None:
    """Install the shipped components into a fresh stage (so nothing stale gets packaged)."""
    shutil.rmtree(p.stage, ignore_errors=True)
    p.stage_tc.mkdir(parents=True)
    env = base_env(plat)
    if plat.unix:
        env["DESTDIR"] = str(p.stage)
    run(["ninja", "-C", p.llvm_build, "install-distribution"], env=env)


def check_llvm(plat: Platform, p: Paths) -> None:
    llvm_config = plat.tool(p.stage_tc / "bin", "llvm-config")
    ver = capture([llvm_config, "--version"])
    if ver != LLVM_VER:
        die(f"llvm-config reports version '{ver}', expected '{LLVM_VER}'")
    expected = "shared" if plat.shared else "static"
    mode = capture([llvm_config, "--shared-mode"])
    if mode != expected:
        die(f"llvm-config reports shared-mode '{mode}', expected '{expected}'")
    for rel in ("include/clang/AST/ASTContext.h", "include/llvm/IR/Module.h",
                "lib/cmake/llvm/LLVMConfig.cmake", "lib/cmake/clang/ClangConfig.cmake"):
        if not (p.stage_tc / rel).exists():
            die(f"missing from the package: {rel}")


def build_mold(plat: Platform, p: Paths, mold_src: Path) -> None:
    """mold (Linux only), built with the clang we just staged."""
    env = base_env(plat)
    bindir = p.stage_tc / "bin"
    build = p.src / "mold-build"
    run([
        "cmake", "-S", mold_src, "-B", build, "-G", "Ninja",
        "-DCMAKE_BUILD_TYPE=Release",
        f"-DCMAKE_INSTALL_PREFIX={p.prefix}",
        f"-DCMAKE_C_COMPILER={bindir / 'clang'}",
        f"-DCMAKE_CXX_COMPILER={bindir / 'clang++'}",
    ], env=env)
    run(["ninja", "-C", build], env=env)
    env["DESTDIR"] = str(p.stage)
    run(["cmake", "--install", build], env=env)


def finish_stage(plat: Platform, p: Paths, llvm_src: Path, mold_src: Path | None) -> None:
    for d in ("share/doc", "share/man", "etc/bash_completion.d"):
        shutil.rmtree(p.stage_tc / d, ignore_errors=True)

    lic = p.stage_tc / "share" / "licenses"
    (lic / "llvm").mkdir(parents=True, exist_ok=True)
    shutil.copy2(llvm_src / "llvm" / "LICENSE.TXT", lic / "llvm" / "LICENSE.TXT")
    if mold_src is not None:
        (lic / "mold").mkdir(parents=True, exist_ok=True)
        shutil.copy2(mold_src / "LICENSE", lic / "mold" / "LICENSE")

    lines = [f"llvm-project  {LLVM_VER}"]
    if mold_src is not None:
        lines.append(f"mold          {MOLD_VER}")
    lines += [f"{k:<13} {v}" for k, v in plat.manifest_extra.items()]
    lines.append(f"platform      {plat.name} ({plat.triple})")
    lines.append(f"built         {SOURCE_DATE}")
    (p.stage_tc / "MANIFEST").write_text("\n".join(lines) + "\n")


def package(plat: Platform, p: Paths) -> Path:
    """Reproducible tar.xz: sorted entries, fixed mtime, root-owned. Uses Python's lzma.

    Writes llvm-<ver>-<triple>.tar.xz and llvm-<ver>-<triple>.tar.xz.sha256 (sha256sum
    format: "<hash>  <file name>", check with `sha256sum -c <file>.sha256`). mold's version
    and everything else are recorded in the archive's MANIFEST.
    """
    mtime = int(time.mktime(time.strptime(SOURCE_DATE, "%Y-%m-%d")))
    out = p.out / f"llvm-{LLVM_VER}-{plat.triple}.tar.xz"
    log(f"packaging {out}")

    def normalize(ti: tarfile.TarInfo) -> tarfile.TarInfo:
        ti.mtime = mtime
        ti.uid = ti.gid = 0
        ti.uname = ti.gname = ""
        return ti

    tmp = out.with_suffix(".xz.part")
    with tarfile.open(tmp, "w:xz", preset=9) as tf:
        base = p.stage_tc
        tf.add(base, arcname="tc", recursive=False, filter=normalize)
        for dirpath, dirnames, filenames in os.walk(base):
            dirnames.sort()
            here = Path(dirpath)
            for entry in sorted(dirnames + filenames):
                full = here / entry
                arc = Path("tc") / full.relative_to(base)
                tf.add(full, arcname=arc.as_posix(), recursive=False, filter=normalize)
    tmp.replace(out)

    sums = out.with_name(out.name + ".sha256")
    with open(sums, "w", newline="\n") as f:
        f.write(f"{sha256_file(out)}  {out.name}\n")
    return out


def cmd_build(args: argparse.Namespace) -> None:
    name = args.platform or {"linux": "linux", "win32": "windows", "darwin": "macos"}.get(sys.platform)
    if name is None:
        die(f"unknown host platform {sys.platform}; pass --platform")
    for t in ("cmake", "ninja"):
        require_tool(t)

    src = Path(args.src).resolve()
    out = Path(args.out).resolve()
    src.mkdir(parents=True, exist_ok=True)
    out.mkdir(parents=True, exist_ok=True)

    plat = {"linux": linux_platform, "windows": lambda: windows_platform(args, src),
            "macos": lambda: macos_platform(args)}[name]()
    p = make_paths(plat, src, out)

    download(URLS["llvm"], src / f"llvm-project-{LLVM_VER}.src.tar.xz")
    llvm_src = extract(src / f"llvm-project-{LLVM_VER}.src.tar.xz", src, f"llvm-project-{LLVM_VER}.src")
    mold_src = None
    if plat.name == "linux":
        download(URLS["mold"], src / f"mold-{MOLD_VER}.tar.gz")
        mold_src = extract(src / f"mold-{MOLD_VER}.tar.gz", src, f"mold-{MOLD_VER}")

    build_llvm(plat, p, llvm_src)
    install_llvm(plat, p)
    check_llvm(plat, p)

    if mold_src is not None:
        build_mold(plat, p, mold_src)

    finish_stage(plat, p, llvm_src, mold_src)
    out_file = package(plat, p)
    log(f"done: {out_file}")


def cmd_msvc_versions(args: argparse.Namespace) -> None:
    """List the MSVC and Windows SDK versions portable-msvc can download."""
    src = Path(args.src).resolve()
    src.mkdir(parents=True, exist_ok=True)
    run([sys.executable, portable_msvc_script(src), "--show-versions"], cwd=src)


def cmd_container(args: argparse.Namespace) -> None:
    """Linux: run this script's build step inside the pinned Steam Runtime 4 SDK image."""
    require_tool("podman")
    here = Path.cwd()
    src = here / "src"
    out = here / "out"
    src.mkdir(exist_ok=True)
    out.mkdir(exist_ok=True)
    script = Path(__file__).resolve()
    run([
        "podman", "run", "--rm", "--replace", "--name", "tc-build",
        "-v", f"{out}:/out:Z",
        "-v", f"{src}:/src:Z",
        "-v", f"{script}:/build_tc.py:ro,Z",
        LINUX_IMAGE,
        "python3", "/build_tc.py", "build", "--platform", "linux", "--src", "/src", "--out", "/out",
    ])


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="command", required=True)

    sub.add_parser("container", help="Linux: build inside the pinned Steam Runtime 4 SDK container")

    v = sub.add_parser("msvc-versions", help="list MSVC / Windows SDK versions available for download")
    v.add_argument("--src", default="src", help="where to keep portable-msvc.py (default: ./src)")

    b = sub.add_parser("build", help="build on this host")
    b.add_argument("--platform", choices=["linux", "windows", "macos"], help="default: detect from host")
    b.add_argument("--src", default="src", help="sources and build trees (default: ./src)")
    b.add_argument("--out", default="out", help="packages and staging (default: ./out)")
    w = b.add_argument_group("windows")
    w.add_argument("--msvc-version", help=f"MSVC version to download (default: {MSVC_VER or 'latest'})")
    w.add_argument("--sdk-version", help=f"Windows SDK version to download (default: {WINSDK_VER or 'latest'})")
    w.add_argument("--accept-license", action="store_true", help="accept the Visual Studio license terms")
    w.add_argument("--host-cc", help="stage-0 compiler for LLVM (default: cl; or a clang-cl path)")
    m = b.add_argument_group("macos")
    m.add_argument("--macos-clt", help="Command Line Tools dir (default: /Library/Developer/CommandLineTools)")
    m.add_argument("--sdkroot", help="macOS SDK path (default: xcrun --show-sdk-path)")
    m.add_argument("--deployment-target", help="MACOSX_DEPLOYMENT_TARGET (default: 13.0)")

    args = ap.parse_args()
    {"container": cmd_container, "msvc-versions": cmd_msvc_versions, "build": cmd_build}[args.command](args)


if __name__ == "__main__":
    main()