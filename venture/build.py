#!/usr/bin/env python3
"""Builds Venture's ANGLE (Vulkan only) for one platform and packs it for a release.

  python venture/build.py --target windows-x64 --out dist     (Windows x64 host)
  python3 venture/build.py --target linux-x64 --out dist      (Linux x64, in venture/linux-baseline)
  python3 venture/build.py --target linux-arm64 --out dist --host-llvm /usr/lib/llvm-NN   (Linux arm64 host)

The commit built is this checkout's HEAD (--commit to choose another of this
repository). Chromium's build scripts (build/, a DEPS checkout) take the patches
in venture/patches/chromium-build. Windows provisions portable Microsoft Build
Tools/SDK files and accepts their license (venture/provision_msvc.py);
compilation uses ANGLE's pinned clang-cl. Nothing is installed system-wide.

The result, <out>/angle-<target>.tar.gz, unpacks to the installed layout Venture
stages (bin/, lib/, include/, licenses/, LICENSE, manifest.json with every
file's SHA-256). .github/workflows/venture-release.yml builds all three and
publishes them as release venture-<commit12>; Venture pins that release.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
LOCK = json.loads((HERE / "toolchain.lock.json").read_text())
# The upstream ANGLE commit the `venture` branch is based on: Chromium's
# toolchain pins and the slot Venture installs into come from it.
UPSTREAM = (HERE / "UPSTREAM").read_text().strip()
ANGLE_URL = "https://github.com/Villagers654/venture-angle.git"
PATCHES = sorted((HERE / "patches/chromium-build").glob("*.patch"))
DEPOT_URL = "https://chromium.googlesource.com/chromium/tools/depot_tools.git"
TARGETS = {"windows-x64": ("win32", "x64"), "linux-x64": ("linux", "x64"), "linux-arm64": ("linux", "arm64")}


def sha(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def run(argv, *, cwd: Path, env=None, capture=False):
    argv = [str(a) for a in argv]
    print("+ " + subprocess.list2cmdline(argv), flush=True)
    return subprocess.run(argv, cwd=cwd, env=env, check=True,
                          stdout=subprocess.PIPE if capture else None, text=True).stdout


def checkout(path: Path, url: str, revision: str, env):
    if not (path / ".git").exists():
        path.mkdir(parents=True, exist_ok=True)
        run(["git", "init", path], cwd=path, env=env)
        run(["git", "remote", "add", "origin", url], cwd=path, env=env)
        run(["git", "fetch", "--depth", "1", "origin", revision], cwd=path, env=env)
        run(["git", "checkout", "--detach", "FETCH_HEAD"], cwd=path, env=env)
    actual = run(["git", "rev-parse", "HEAD"], cwd=path, env=env, capture=True).strip()
    if actual != revision:
        raise RuntimeError(f"{path}: expected {revision}, found {actual}; use a fresh --cache")


def applied(patch: Path, repo: Path, env) -> bool:
    return subprocess.run(["git", "apply", "-R", "--check", patch], cwd=repo, env=env,
                          capture_output=True).returncode == 0


def prepare(cache: Path, commit: str, swiftshader: bool, env, cpu: str):
    depot = cache / "depot_tools"
    checkout(depot, DEPOT_URL, LOCK["depot_tools_commit"], env)
    shims = cache / "shims"
    shims.mkdir(exist_ok=True)
    if os.name == "nt":
        # Recent depot_tools assumes git.bat, but user-level Git provides git.exe.
        (shims / "git.bat").write_text('@git.exe %*\n', encoding="ascii")
    env["PATH"] = os.pathsep.join([str(shims), str(depot), env["PATH"]])
    env["DEPOT_TOOLS_UPDATE"] = "0"
    env["DEPOT_TOOLS_WIN_TOOLCHAIN"] = "0"
    env.pop("GIT_CACHE_PATH", None)  # gclient's mirror mode fetches 10,000 commits even with --shallow
    source = cache / "source"
    checkout(source, ANGLE_URL, commit, env)
    custom_deps = {"third_party/VK-GL-CTS/src": None, "third_party/catapult": None}
    if not swiftshader:
        custom_deps["third_party/SwiftShader"] = None
    config = "solutions = " + repr([{
        "name": ".", "url": ANGLE_URL, "managed": False, "deps_file": "DEPS",
        "custom_deps": custom_deps,
        "custom_vars": {"checkout_angle_cl_deps": False, "checkout_angle_dawn_deps": False},
    }]) + "\n"
    (source / ".gclient").write_text(config)
    gclient = depot / ("gclient.bat" if os.name == "nt" else "gclient")
    # gclient refuses to sync a checkout with local changes: take the build/
    # patches back out of an earlier run first (applied again below).
    for patch in reversed(PATCHES):
        if (source / "build/.git").exists() and applied(patch, source / "build", env):
            run(["git", "apply", "-R", patch], cwd=source / "build", env=env)
    run([gclient, "sync", "--nohooks", "--shallow", "-j", "4"], cwd=source, env=env)

    msvc = None
    if os.name == "nt":
        msvc_cache = cache / f"msvc-{LOCK['msvc_version']}-{LOCK['sdk_version']}"
        run([sys.executable, "-u", HERE / "provision_msvc.py", "--cache", msvc_cache], cwd=REPO, env=env)
        msvc = msvc_cache / "msvc"
        env["GYP_MSVS_OVERRIDE_PATH"] = str(msvc)
        env["GYP_MSVS_VERSION"] = "2022"
        env["WINDOWSSDKDIR"] = str(msvc / "Windows Kits/10")
        # Only the rc hook is needed: DEPS already fetched clang, GN and Ninja.
        run([sys.executable, depot / "download_from_google_storage.py", "--no_resume",
             "--bucket", "chromium-browser-clang/rc", "-s",
             "build/toolchain/win/rc/win/rc.exe.sha1"], cwd=source, env=env)
    if cpu == "arm64":
        # Chromium's Debian arm64 sysroot (a hook gclient --nohooks skipped).
        run([sys.executable, "build/linux/sysroot_scripts/install-sysroot.py", "--arch=arm64"], cwd=source, env=env)
    run([sys.executable, "build/util/lastchange.py", "-o", "build/util/LASTCHANGE"], cwd=source, env=env)
    for patch in PATCHES:
        run(["git", "apply", "--check", patch], cwd=source / "build", env=env)
        run(["git", "apply", patch], cwd=source / "build", env=env)
    return source, msvc


def host_llvm(cache: Path, llvm: Path, source: Path) -> Path:
    """A clang_base_path for an LLVM install of the pinned major version.

    Chromium ships no Linux arm64-hosted clang. Its BUILD files expect the
    runtime libraries under per-target directories, as its own packages lay
    them out; distribution LLVM packages use lib/clang/<major>/lib/linux.
    """
    major = clang_major(source)
    version = run([llvm / "bin/clang", "--version"], cwd=cache, capture=True).splitlines()[0]
    if f"clang version {major}." not in version:
        raise RuntimeError(f"{llvm}: Chromium's toolchain expects clang {major}, found: {version}")
    shim = cache / f"llvm-{major}-shim"
    resource = llvm / "lib/clang" / major
    target_lib = shim / "lib/clang" / major / "lib/aarch64-unknown-linux-gnu"
    target_lib.mkdir(parents=True, exist_ok=True)
    for link, real in ((shim / "bin", llvm / "bin"), (shim / "lib/clang" / major / "include", resource / "include")):
        if not link.is_symlink():
            link.symlink_to(real, target_is_directory=True)
    for real in (resource / "lib/linux").glob("*-aarch64.*"):
        link = target_lib / real.name.replace("-aarch64.", ".")
        if not link.is_symlink():
            link.symlink_to(real)
    return shim


def clang_major(source: Path) -> str:
    gni = (source / "build/toolchain/toolchain.gni").read_text()
    return gni.split('clang_version = "', 1)[1].split('"', 1)[0]


def gn_args(msvc: Path | None, swiftshader: bool, cpu: str, clang_base: Path | None) -> str:
    args = {
        "is_debug": False, "is_component_build": False, "symbol_level": 1,
        "target_cpu": cpu, "is_clang": True, "use_siso": False,
        "angle_enable_vulkan": True, "angle_enable_d3d11": False,
        "angle_use_custom_libvulkan": False,
        "angle_enable_gl": False, "angle_enable_null": False,
        "angle_enable_swiftshader": swiftshader, "angle_build_tests": False,
        "angle_enable_vulkan_validation_layers": False,
        "angle_enable_vulkan_api_dump_layer": False,
        "build_angle_deqp_tests": False, "enable_rust": False, "enable_rust_cxx": False,
    }
    if msvc:
        sdk = msvc / "Windows Kits/10"
        args.update(visual_studio_path=msvc.as_posix(), visual_studio_version="2022",
                    windows_sdk_path=sdk.as_posix(), windows_sdk_version=LOCK["sdk_full_version"],
                    wdk_path=sdk.as_posix())
    else:
        # Native Linux compiler toolchain with a headless Vulkan display. Venture
        # selects GPUs through Vulkan/OpenXR, so ANGLE needs no libpci. An arm64
        # build links against Chromium's arm64 sysroot (older glibc than any
        # supported host, so the libraries load everywhere).
        args.update(use_sysroot=cpu != "x64", use_libpci=False, angle_use_x11=False, angle_use_wayland=False,
                    angle_use_vulkan_display=True, angle_vulkan_display_mode="headless")
        if clang_base:
            # An arm64 host compiles with its own LLVM, without Chromium's clang
            # plugins; a newer clang warns where the pinned one does not.
            args.update(clang_base_path=clang_base.as_posix(), clang_use_chrome_plugins=False,
                        treat_warnings_as_errors=False)
    return "".join(f"{key} = {json.dumps(value)}\n" for key, value in args.items())


def install(source: Path, output: Path, destination: Path, manifest: dict):
    destination.mkdir(parents=True)
    for subdir in ("bin", "lib", "licenses"):
        (destination / subdir).mkdir()
    shutil.copytree(source / "include", destination / "include")
    shutil.copytree(source / "third_party/vulkan-headers/src/include/vulkan", destination / "include/vulkan",
                    dirs_exist_ok=True)
    shutil.copytree(source / "third_party/vulkan-headers/src/include/vk_video", destination / "include/vk_video",
                    dirs_exist_ok=True)
    patterns = ("libEGL.dll*", "libEGL.lib", "libEGL.pdb", "libGLESv2.dll*",
                "libGLESv2.lib", "libGLESv2.pdb", "vk_swiftshader*") if os.name == "nt" else (
                "libEGL.so*", "libGLESv2.so*", "libvk_swiftshader.so*", "vk_swiftshader*")
    for pattern in patterns:
        for file in output.glob(pattern):
            shutil.copy2(file, destination / ("lib" if file.suffix == ".lib" else "bin") / file.name)
    shutil.copy2(source / "LICENSE", destination / "LICENSE")
    shutil.copy2(source / "extensions/EGL_VENTURE_vulkan_creation_callbacks.txt", destination)
    # Notices verbatim, indexed by source path; flat names avoid MAX_PATH failures.
    source_long = Path("\\\\?\\" + str(source)) if os.name == "nt" else source
    notices = {}
    for subtree in ("third_party", "src/third_party", "buildtools/third_party"):
        for current, dirs, files in os.walk(source_long / subtree):
            dirs[:] = [d for d in dirs if d not in (".git", ".cipd", "__pycache__", "node_modules")]
            if Path(current) == source_long / "third_party":
                dirs[:] = [d for d in dirs if d not in ("catapult", "VK-GL-CTS")]
            for name in files:
                if name.upper().startswith(("LICENSE", "COPYING", "NOTICE", "COPYRIGHT")):
                    file = Path(current) / name
                    if file.is_symlink():
                        continue
                    relative = file.relative_to(source_long).as_posix()
                    dest_name = hashlib.sha256(relative.encode()).hexdigest()[:20] + ".txt"
                    notices[relative] = dest_name
                    shutil.copy2(file, destination / "licenses" / dest_name)
    (destination / "licenses/INDEX.json").write_text(json.dumps(notices, indent=2, sort_keys=True) + "\n")
    shutil.copy2(output / "args.gn", destination / "args.gn")
    manifest["files"] = {p.relative_to(destination).as_posix(): sha(p)
                         for p in sorted(destination.rglob("*")) if p.is_file()}
    (destination / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--target", choices=sorted(TARGETS), required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--commit", help="commit of this repository to build (default: HEAD)")
    parser.add_argument("--cache", type=Path, default=REPO / "_venture_build")
    parser.add_argument("--jobs", type=int, default=min(os.cpu_count() or 4, 16))
    parser.add_argument("--swiftshader", action="store_true")
    parser.add_argument("--prepare-only", action="store_true", help="check out and patch, then print the clang major")
    parser.add_argument("--host-llvm", type=Path, help="Linux arm64 host: LLVM of the clang major the pin expects")
    args = parser.parse_args()
    target_os, cpu = TARGETS[args.target]
    machine = platform.machine().lower()
    if sys.platform != target_os or (cpu == "x64") != (machine in ("amd64", "x86_64")):
        parser.error(f"{args.target} builds on a {args.target} host")
    if cpu == "arm64" and not args.host_llvm and not args.prepare_only:
        parser.error("a Linux arm64 host needs --host-llvm")
    commit = args.commit or run(["git", "rev-parse", "HEAD"], cwd=REPO, capture=True).strip()
    cache = args.cache.resolve()
    cache.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ)
    count = int(env.get("GIT_CONFIG_COUNT", "0"))  # per-process Git configuration
    env[f"GIT_CONFIG_KEY_{count}"] = "core.longpaths"
    env[f"GIT_CONFIG_VALUE_{count}"] = "true"
    env["GIT_CONFIG_COUNT"] = str(count + 1)
    start = time.monotonic()
    source, msvc = prepare(cache, commit, args.swiftshader, env, cpu)
    if args.prepare_only:
        print(f"clang_major={clang_major(source)}", flush=True)
        return
    clang_base = host_llvm(cache, args.host_llvm.resolve(), source) if cpu == "arm64" else None
    config = gn_args(msvc, args.swiftshader, cpu, clang_base)
    output = source / "out" / "Venture"
    output.mkdir(parents=True, exist_ok=True)
    (output / "args.gn").write_text(config)
    gn = source / "buildtools" / ("win/gn.exe" if os.name == "nt" else "linux64/gn")  # linux64 holds the host-arch gn
    ninja = source / "third_party/ninja" / ("ninja.exe" if os.name == "nt" else "ninja")
    run([gn, "gen", output, "--fail-on-unused-args"], cwd=source, env=env)
    run([ninja, "-C", output, "-j", args.jobs, "libEGL", "libGLESv2"], cwd=source, env=env)
    manifest = {"target": args.target, "angle_commit": commit, "upstream_commit": UPSTREAM,
                "patches": {p.name: sha(p) for p in PATCHES}, "toolchain": LOCK,
                "build_seconds": round(time.monotonic() - start, 1)}
    if clang_base:
        manifest["compiler"] = run([clang_base / "bin/clang", "--version"], cwd=cache, capture=True).splitlines()[0]
    args.out.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=cache) as temp:
        staged = Path(temp) / "angle"
        install(source, output, staged, manifest)
        archive = args.out / f"angle-{args.target}.tar.gz"
        with tarfile.open(archive, "w:gz") as tar:
            for path in sorted(staged.rglob("*")):
                tar.add(path, arcname=path.relative_to(staged).as_posix(), recursive=False)
    print(f"{archive}: {sha(archive)}", flush=True)


if __name__ == "__main__":
    main()
