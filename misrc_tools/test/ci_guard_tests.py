#!/usr/bin/env python3
import argparse
import getpass
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple


def fail(message: str) -> int:
    print(f"ERROR: {message}", file=sys.stderr)
    return 1


def read_text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def extract_function_body(source: str, signature: str) -> str:
    pattern = re.compile(rf"{re.escape(signature)}\s*\{{(?P<body>.*?)\n\}}", re.S)
    match = pattern.search(source)
    if not match:
        raise RuntimeError(f"Could not find function body for {signature}")
    return match.group("body")


GUI_WINDOW_CLASS_DEFINE = re.compile(r'^#define\s+MISRC_WINDOW_CLASS_TITLE\s+"([^"]+)"', re.M)

# Tokens that would bake a build version back into WM_CLASS. This is the exact
# regression that broke the dock icon: every build produced a different WM_CLASS,
# so a launcher written by one build stopped matching the next build's window and
# GNOME fell back to the generic executable icon.
WM_CLASS_VERSION_TOKENS = (
    "${BUILD_VERSION}",
    "$BUILD_VERSION",
    "${gui_version}",
    "$gui_version",
    "${VERSION}",
    "MIRSC_TOOLS_VERSION",
)


def strip_shell_comments(source: str) -> str:
    """Drop whole-line # comments so a comment may discuss what it forbids."""
    return "\n".join(l for l in source.splitlines() if not l.lstrip().startswith("#"))


def strip_c_comments(source: str) -> str:
    """Blank out /* */ and // comments, preserving line structure.

    String and character literals are copied through untouched. Without that a
    literal like "rtsp://" reads as the start of a line comment and silently
    blanks the rest of the line, so a guard searching for it finds nothing and
    reports the code missing when it is right there."""
    out = []
    i, n = 0, len(source)
    while i < n:
        ch = source[i]
        if source.startswith("/*", i):
            end = source.find("*/", i + 2)
            end = n if end < 0 else end + 2
            out.append("".join(c if c == "\n" else " " for c in source[i:end]))
            i = end
        elif source.startswith("//", i):
            end = source.find("\n", i)
            end = n if end < 0 else end
            out.append(" " * (end - i))
            i = end
        elif ch in ('"', "'"):
            # Copy the literal verbatim, honouring backslash escapes so that an
            # escaped quote does not end it early.
            out.append(ch)
            i += 1
            while i < n:
                if source[i] == "\\" and i + 1 < n:
                    out.append(source[i:i + 2])
                    i += 2
                    continue
                out.append(source[i])
                if source[i] == ch or source[i] == "\n":
                    i += 1
                    break
                i += 1
        else:
            out.append(ch)
            i += 1
    return "".join(out)



def read_record_c(base: Path) -> str:
    """upstream's gui_record.c plus the fork part it #includes (gui_record_gdh.c).
    base is the repo root or the misrc_gui directory."""
    out = base / "misrc_tools/misrc_gui/output" if (base / "misrc_tools").exists() else base / "output"
    text = read_text(out / "gui_record.c")
    gdh = out / "gui_record_gdh.c"
    if gdh.exists():
        text += "\n" + read_text(gdh)
    return text

def read_gui_window_class_name(gui_c_path: Path) -> str:
    """The one source of truth for WM_CLASS. misrc_gui.c creates its window under
    this exact name, so every .desktop we generate must set StartupWMClass to it."""
    match = GUI_WINDOW_CLASS_DEFINE.search(read_text(gui_c_path))
    if not match:
        raise RuntimeError("Could not find #define MISRC_WINDOW_CLASS_TITLE in misrc_gui.c")
    return match.group(1)


def find_versioned_wm_class(text: str) -> List[str]:
    """Lines that decorate a WM_CLASS assignment with a build version."""
    offenders = []
    for line in text.splitlines():
        if "WMClass" not in line and "startup_wm_class" not in line:
            continue
        if any(token in line for token in WM_CLASS_VERSION_TOKENS):
            offenders.append(line.strip())
    return offenders


def extract_deploy_desktop_entry(deploy_text: str) -> str:
    """The .desktop body that selfhosted-deploy.yml installs onto workflow-master."""
    marker = 'cat > "$app_dir/misrc_gui.desktop" <<EOF'
    start = deploy_text.find(marker)
    if start < 0:
        raise RuntimeError("Could not find the installed .desktop heredoc in selfhosted-deploy.yml")
    start = deploy_text.find("\n", start)
    if start < 0:
        raise RuntimeError("Malformed .desktop heredoc in selfhosted-deploy.yml")
    start += 1
    end = deploy_text.find("\n          EOF", start)
    if end < 0:
        raise RuntimeError("Unterminated .desktop heredoc in selfhosted-deploy.yml")
    return textwrap.dedent(deploy_text[start:end]).lstrip("\n")


def run_checked(command: List[str], *, env: Optional[Dict[str, str]] = None) -> subprocess.CompletedProcess:
    return subprocess.run(command, check=True, capture_output=True, text=True, env=env)


def check_shell_script_git_modes(repo_root: Path) -> int:
    """Protect executable Git index bits, including on Windows checkouts.

    The index is authoritative: os.stat().st_mode is not reliable on Windows,
    where checkout files may all appear readable/executable irrespective of
    the Git tree mode. Skip source tarballs with no .git metadata.
    """
    if not (repo_root / ".git").exists():
        return 0
    try:
        result = subprocess.run(
            ["git", "-C", str(repo_root), "ls-files", "--stage", "-z"],
            check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
    except (OSError, subprocess.CalledProcessError) as exc:
        return fail(f"Cannot validate Git executable bits for shell scripts: {exc}")
    wrong = []
    shell_scripts = 0
    for record in result.stdout.split(b"\x00"):
        if not record or b"\t" not in record:
            continue
        metadata, name = record.split(b"\t", 1)
        if not name.endswith(b".sh"):
            continue
        shell_scripts += 1
        mode = metadata.split(b" ", 1)[0].decode("ascii", "replace")
        if mode != "100755":
            wrong.append(f"{name.decode('utf-8', 'replace')} ({mode})")
    if shell_scripts == 0:
        return fail("No tracked shell scripts were found for Git executable-bit verification")
    if wrong:
        return fail("Tracked shell scripts must be executable in Git (100755), "
                    "fix with git update-index --chmod=+x <path>: "
                    + ", ".join(wrong))
    return 0


def check_cross_platform_workflow_coverage(workflow_path: Path) -> int:
    workflow_text = read_text(workflow_path)
    required_snippets = [
        "linux-appimage:",
        "arch: x86_64",
        "arch: arm64",
        "windows-exe:",
        "runs-on: windows-2022",
        "macos-app-build:",
        "runner: macos-15",
        "runner: macos-15-intel",
        "macos-app-universal:",
        "android-apk:",
        "release:",
        "- linux-appimage",
        "- windows-exe",
        "- macos-app-universal",
        "- android-apk",
    ]
    for snippet in required_snippets:
        if snippet not in workflow_text:
            return fail(f"Workflow cross-platform coverage is missing required snippet: {snippet}")
    return 0


def check_no_legacy_release_sanity_workflow(legacy_workflow_path: Path) -> int:
    if legacy_workflow_path.exists():
        return fail(f"Legacy workflow should be removed after replacement: {legacy_workflow_path}")
    return 0


def check_cross_platform_smoke_tests(workflow_path: Path) -> int:
    workflow_text = read_text(workflow_path)
    required_smokes = [
        "\"$BUILD_DIR/misrc_gui\" --smoke-test",
        "APPIMAGE_EXTRACT_AND_RUN=1 \"./$APPIMAGE_NAME\" --smoke-test",
        "./dist/MISRC.exe --smoke-test",
        "dist/MISRC.app/Contents/MacOS/MISRC --smoke-test",
    ]
    for smoke in required_smokes:
        if smoke not in workflow_text:
            return fail(f"Missing expected smoke test command in workflow: {smoke}")
    return 0
def check_actions_runtime_policy(workflow_path: Path) -> int:
    workflow_text = read_text(workflow_path)
    forbidden_action_pins = [
        "actions/checkout@v4",
        "actions/setup-python@v5",
        "actions/upload-artifact@v4",
        "actions/download-artifact@v4",
        "actions/cache@v4",
    ]
    for pin in forbidden_action_pins:
        if pin in workflow_text:
            return fail(f"Workflow contains deprecated action pin that triggers warning annotations: {pin}")

    required_action_pins = [
        "actions/checkout@v6",
        "actions/setup-python@v6",
        "actions/upload-artifact@v7",
        "actions/download-artifact@v8",
        "actions/cache@v6",
    ]
    for pin in required_action_pins:
        if pin not in workflow_text:
            return fail(f"Workflow is missing expected modern action pin: {pin}")
    return 0
def check_macos_brew_install_policy(workflow_path: Path) -> int:
    workflow_text = read_text(workflow_path)
    forbidden_snippets = [
        "brew install cmake fftw flac libusb libuvc meson nasm ninja pkg-config libsoxr",
    ]
    for snippet in forbidden_snippets:
        if snippet in workflow_text:
            return fail(f"Workflow contains non-conditional brew install that emits warning annotations: {snippet}")
    required_snippets = [
        # fftw, libuvc and ffmpeg come from Homebrew on Apple Silicon only
        # (see the macOS Intel static-dependency check).
        "for formula in cmake flac libusb nasm ninja pkgconf libsoxr opus openh264; do",
        "if ! brew list --versions \"$formula\" >/dev/null 2>&1; then",
        "missing+=(\"$formula\")",
        # One brew install for every missing formula: on Intel each brew
        # install prints Homebrew's Tier 3 notice, which GitHub turns into a
        # warning annotation (five on 2026-12-19 with one call per formula).
        # The count test guards macOS bash 3.2, where an empty "${missing[@]}"
        # fails under set -u.
        "if (( ${#missing[@]} > 0 )); then",
        "brew install \"${missing[@]}\" || relink_python_and_retry \"${missing[@]}\"",
        # meson from PyPI, not brew: brew's meson pulls python@3.15, which has
        # no Intel bottle (source build) and fails to link over python.org's
        # /usr/local/bin files on macos-15-intel.
        "python3 -m venv \"$RUNNER_TEMP/meson-venv\"",
        "echo \"$RUNNER_TEMP/meson-venv/bin\" >> \"$GITHUB_PATH\"",
    ]
    for snippet in required_snippets:
        if snippet not in workflow_text:
            return fail(f"Workflow is missing macOS conditional brew install snippet: {snippet}")
    if "libuvc meson nasm" in workflow_text:
        return fail("macOS brew formula list must not install meson (use the PyPI venv)")
    for line in workflow_text.splitlines():
        code = line.strip()
        if code.startswith("#") or not code.startswith("brew install "):
            continue
        if code not in ("brew install \"${missing[@]}\" || relink_python_and_retry \"${missing[@]}\"",
                        "brew install \"${retry_formulas[@]}\""):
            return fail(f"macOS installs Homebrew formulas outside the one combined brew install: {code}")
    return 0
def check_macos_intel_ffmpeg_policy(repo_root: Path, workflow_path: Path) -> int:
    """Intel macOS builds FFmpeg (minimal), FFTW and libuvc itself, static,
    and installs none of them from Homebrew. Homebrew has no Intel bottles for
    ffmpeg's dependency tree, fftw's libomp or libuvc, and a formula built from
    source first upgrades every outdated build dependency from source too, cmake
    included: a cold Intel job spent 73-94 min on ffmpeg and 25 min on fftw
    (libomp, and cmake 4.4.3 -> 4.5.1) in 2026-12. Apple Silicon keeps all
    three from Homebrew."""
    workflow_text = read_text(workflow_path)
    apple_silicon_only = ("          if [[ \"${{ matrix.arch }}\" != x86_64 ]]; then\n"
                          "            for formula in fftw libuvc ffmpeg; do")
    required = [
        apple_silicon_only,
        "bash scripts/build-monitor-ffmpeg-minimal.sh macos",
        "path: .deps/ffmpeg-macos-x86_64",
        "key: ffmpeg-minimal-macos-x86_64-${{ hashFiles('scripts/build-monitor-ffmpeg-minimal.sh') }}",
        "-Dffmpeg_static=$FFMPEG_STATIC",
        "grep -q ' _avcodec_send_packet$' \"$BUILD_DIR/misrc_gui.symbols\"",
        "gui_monitor_video_ffmpeg.c must see the minimal FFmpeg's headers ahead of Homebrew's",
        "bash scripts/build-fftw-static.sh",
        "path: .deps/fftw-macos-x86_64",
        "key: fftw-static-macos-x86_64-${{ hashFiles('scripts/build-fftw-static.sh') }}",
        "$PWD/.deps/fftw-macos-x86_64/lib/pkgconfig",
        "grep -E 'libav|libsw|libfftw'",
        "grep -q ' _fftwf_execute$' \"$BUILD_DIR/misrc_gui.symbols\"",
        # libuvc: Homebrew's tag, static, before hsdaoh (whose dylib links it).
        "if [[ \"$MACOS_ARCH\" == x86_64 && ! -f \"$DEPS_PREFIX/lib/pkgconfig/libuvc.pc\" ]]; then",
        "git clone --depth 1 --branch v0.0.9 https://github.com/libuvc/libuvc.git .deps/libuvc",
        "-DDISABLE_JPEG=ON",
        "key: deps-macos-${{ matrix.arch }}-raylib5.5-libuvc-v0.0.9-${{ hashFiles('third_party/hsdaoh/**') }}",
        "rm -rf .deps/hsdaoh .deps/raylib",
        "The Intel app must carry the vendored libuvc inside libhsdaoh, not a Homebrew libuvc dylib",
    ]
    for snippet in required:
        if snippet not in workflow_text:
            return fail(f"Workflow is missing the macOS Intel static-dependency snippet: {snippet}")
    code_lines = [line for line in workflow_text.splitlines() if not line.lstrip().startswith("#")]
    for line in code_lines:
        for formula in ("ffmpeg", "fftw", "libuvc"):
            if f"brew install {formula}" in line:
                return fail(f"Workflow installs Homebrew {formula} outside the Apple Silicon-only list: {line.strip()}")
        if line.lstrip().startswith("for formula in ") and line.strip() != "for formula in fftw libuvc ffmpeg; do":
            listed = line.split(";")[0].split()[3:]
            for formula in ("ffmpeg", "fftw", "libuvc"):
                if formula in listed:
                    return fail(f"A macOS formula loop installs {formula} on Intel too: {line.strip()}")
    if workflow_text.count("for formula in fftw libuvc ffmpeg; do") != 1:
        return fail("The Apple Silicon-only formula list must appear once, inside its arch check")
    fftw = read_text(repo_root / "scripts/build-fftw-static.sh")
    for snippet in ("FFTW_SHA256=", "shasum -a 256", "--enable-single", "--disable-shared",
                    "--enable-sse2 --enable-avx --enable-avx2"):
        if snippet not in fftw:
            return fail(f"build-fftw-static.sh is missing: {snippet}")
    script = read_text(repo_root / "scripts/build-monitor-ffmpeg-minimal.sh")
    for snippet in ("--enable-libdav1d --enable-decoder=libdav1d", "--enable-encoder=hevc_videotoolbox",
                    "--pkg-config-flags=--static", "config_components.h"):
        if snippet not in script:
            return fail(f"build-monitor-ffmpeg-minimal.sh macos mode is missing: {snippet}")
    options = read_text(repo_root / "misrc_tools/meson_options.txt")
    meson = read_text(repo_root / "misrc_tools/meson.build")
    if "option('ffmpeg_static'" not in options or "get_option('ffmpeg_static')" not in meson:
        return fail("meson must offer the ffmpeg_static option the macOS Intel build sets")
    package = read_text(repo_root / "scripts/package-macos-app.sh")
    if "grep -q ' _avcodec_send_packet$' <<< \"$GUI_SYMBOLS\"" not in package:
        return fail("package-macos-app.sh must accept an executable with FFmpeg linked in")
    return 0
def check_ci_network_retries(repo_root: Path, workflow_path: Path) -> int:
    """Every download and clone the build workflow makes is retried: a refused
    or reset connection to github.com failed three jobs of one GitHub run on
    2026-12-18 (the Windows x64 job's FFmpeg source clone among them)."""
    workflow_text = read_text(workflow_path)
    for number, line in enumerate(workflow_text.splitlines(), 1):
        code = line.split("#", 1)[0] if line.lstrip().startswith("#") else line
        if re.search(r"(^|[\s;&|(])curl\s+-", code) and "--retry" not in code:
            return fail(f"build.yml line {number}: curl without --retry: {line.strip()}")
        if re.search(r"(^|[\s;&|(])git clone\b", code) and "scripts/ci-retry.sh git clone" not in code:
            return fail(f"build.yml line {number}: git clone without scripts/ci-retry.sh: {line.strip()}")
        if "Invoke-WebRequest" in code and "Invoke-WebRequest $Uri -OutFile $OutFile" not in code:
            return fail(f"build.yml line {number}: Invoke-WebRequest outside Get-Download: {line.strip()}")
    script = read_text(repo_root / "scripts/build-monitor-ffmpeg-minimal.sh")
    for number, line in enumerate(script.splitlines(), 1):
        if re.search(r"(^|\s)git clone\b", line) and "ci-retry.sh" not in line:
            return fail(f"build-monitor-ffmpeg-minimal.sh line {number}: git clone without ci-retry.sh")
    fftw = read_text(repo_root / "scripts/build-fftw-static.sh")
    for number, line in enumerate(fftw.splitlines(), 1):
        if re.search(r"(^|\s)curl\s", line) and "--retry" not in line:
            return fail(f"build-fftw-static.sh line {number}: curl without --retry")
    if not (repo_root / "scripts/ci-retry.sh").exists():
        return fail("Missing scripts/ci-retry.sh")
    # The MSYS2 retry only works on a clean folder: setup-msys2 will not
    # install over the msys64 a failed first attempt leaves behind ("...
    # already exists, cannot continue", Forgejo run #8 on 2026-12-19). Each
    # Windows job clears it between the two attempts.
    clear_step = "      - name: Clear the failed MSYS2 attempt\n        if: steps.setup_msys2_cached.outcome == 'failure'\n"
    retries = workflow_text.count("      - name: Setup MSYS2 (retry no cache)\n")
    if retries == 0 or workflow_text.count(clear_step) != retries:
        return fail(f"Each MSYS2 retry needs the 'Clear the failed MSYS2 attempt' step before it "
                    f"({retries} retries, {workflow_text.count(clear_step)} clear steps)")
    for block in workflow_text.split(clear_step)[1:]:
        step = block.split("\n      - name: ", 1)
        if "Remove-Item -LiteralPath $root -Recurse -Force" not in step[0] or \
           "Stop-Process -Force" not in step[0] or not step[1].startswith("Setup MSYS2 (retry no cache)"):
            return fail("The 'Clear the failed MSYS2 attempt' step must stop msys64's processes, remove "
                        "the folder and come right before 'Setup MSYS2 (retry no cache)'")
    return 0
def check_linux_raylib_gl_policy(meson_path: Path, workflow_path: Path) -> int:
    """raylib is built for the OpenGL version the GUI compiles for: meson
    defines GRAPHICS_API_OPENGL_21 on Linux aarch64 (rlgl.h and the phosphor
    shader syntax), so the arm64 AppImage's raylib is built for 2.1, as
    build-deps-unix.sh and build-appimage-local.sh build it. The CI job built
    it for the default 3.3 until 2026-12-19."""
    meson = read_text(meson_path)
    if "host_system == 'linux' and host_cpu_family == 'aarch64'" not in meson or \
       "-DGRAPHICS_API_OPENGL_21" not in meson:
        return fail("meson.build no longer defines GRAPHICS_API_OPENGL_21 on Linux aarch64; update this check")
    workflow_text = read_text(workflow_path)
    required = [
        "            linuxdeploy_arch: x86_64\n            artifact_suffix: x86\n            raylib_gl: '3.3'\n",
        "            linuxdeploy_arch: aarch64\n            artifact_suffix: arm64\n            raylib_gl: '2.1'\n",
        "-DOPENGL_VERSION=\"${{ matrix.raylib_gl }}\"",
        "key: deps-linux-${{ matrix.arch }}-raylib5.5-gl${{ matrix.raylib_gl }}-",
    ]
    for snippet in required:
        if snippet not in workflow_text:
            return fail(f"Linux AppImage job is missing the raylib OpenGL snippet: {snippet.strip()}")
    return 0
def check_macos_entitlement_policy(repo_root: Path, workflow_path: Path) -> int:
    """Release macOS apps must not claim the restricted DriverKit entitlement.

    An ad-hoc (unprovisioned) signature that claims
    com.apple.developer.driverkit.userclient-access is killed at launch
    (SIGKILL) on every Mac with SIP on. GitHub's macOS runners do not enforce
    this, so only real Macs caught it (2026-12-15). The entitlement is opt-in
    via MISRC_CXADC_ENTITLEMENT=1 and the release workflow must not set it.
    """
    driverkit = "com.apple.developer.driverkit.userclient-access"
    default = read_text(repo_root / "assets/macos/MISRC.entitlements")
    if driverkit in default:
        return fail("assets/macos/MISRC.entitlements must not contain the DriverKit entitlement")
    if "com.apple.security.device.audio-input" not in default:
        return fail("assets/macos/MISRC.entitlements must keep the microphone entitlement")
    for rel in ("scripts/sign-macos-app.sh", "scripts/build-local.sh"):
        text = read_text(repo_root / rel)
        if 'MISRC_CXADC_ENTITLEMENT:-0}" == 1' not in text or "assets/macos/MISRC.entitlements" not in text:
            return fail(f"{rel} must sign with MISRC.entitlements unless MISRC_CXADC_ENTITLEMENT=1")
    if "MISRC_CXADC_ENTITLEMENT" in read_text(workflow_path):
        return fail("Release workflow must not set MISRC_CXADC_ENTITLEMENT (apps would be killed at launch under SIP)")
    if "'com.apple.developer.driverkit.userclient-access' not in entitlements" not in read_text(repo_root / "scripts/verify-macos-app.py"):
        return fail("scripts/verify-macos-app.py must reject the DriverKit entitlement in default builds")
    return 0
def check_windows_mwadc_bundle_policy(workflow_path: Path) -> int:
    """Both Windows jobs bundle the prebuilt Magewell driver DLL inside MISRC.exe.

    The release stays one MISRC.exe (the in-app updater installs the first file
    of the zip, older installed updaters included), so mwadc_ffi.dll travels as a
    resource (meson -Dmwadc_dll). It comes from the harrypm/MISRC-ci-cache release
    for the third_party/mwadc tree (mwadc-cache.yml), sha256-checked, and the x86_64
    smoke test must load it (MISRC_SMOKE_REQUIRE_MWADC=1). 2026-12-14.
    """
    text = read_text(workflow_path)
    required_counts = [
        ("- name: Fetch prebuilt mwadc_ffi.dll (MISRC-ci-cache)", 2),
        ("https://github.com/harrypm/MISRC-ci-cache/releases/download/$tag", 2),
        ("$tag = \"mwadc-ffi-$($tree.Substring(0, 12))\"", 2),
        ("-Dmwadc_dll=\"$(cygpath -m \"$PWD/.mwadc/mwadc_ffi.dll\")\"", 2),
        ("grep -q 'mwadc_api_version' mwadc_ffi.objdump.txt", 2),
        ("MISRC_SMOKE_REQUIRE_MWADC=1 ./dist/MISRC.exe --smoke-test", 1),
    ]
    for snippet, count in required_counts:
        found = text.count(snippet)
        if found != count:
            return fail(f"Windows mwadc bundle: expected {count}x {snippet!r}, found {found}")
    return 0
def check_msys2_toolchain_policy(workflow_path: Path) -> int:
    """MSYS2 toolchain policy for the Windows CI jobs.

    - MINGW64 is deprecated by MSYS2 (run 37035393223 emitted the
      '[msystem-mingw64] MINGW64 is deprecated. Migrate to UCRT64 or CLANG64'
      warning annotation); the x86_64 job must use UCRT64.
    - Both Windows jobs must install libsoxr: run 37035393223's arm64 job
      logged 'libsoxr not found, building without resample support' because
      mingw-w64-clang-aarch64-libsoxr was missing from its install list, so
      the ARM64 build silently shipped without resample support while
      x86_64 had it.
    - The arm64 job must install the LLVM OpenMP runtime: MSYS2's clang-built
      static libsoxr.a references libomp (run 37053411644: ld.lld 'undefined
      symbol: __kmpc_fork_call / omp_init_lock' referenced by
      libsoxr.a(soxr.c.obj)/(filter.c.obj)); meson links -lomp for it.
    - The Windows x86_64 deps cache key must name the ucrt64 toolchain so a
      MINGW64-built .deps/install (msvcrt-based static libs) can never be
      reused by the UCRT64 job.
    """
    workflow_text = read_text(workflow_path)
    forbidden_snippets = [
        "msystem: MINGW64",
    ]
    for snippet in forbidden_snippets:
        if snippet in workflow_text:
            return fail(f"Workflow uses the deprecated MSYS2 environment (migrate to UCRT64/CLANG64): {snippet}")
    required_snippets = [
        "msystem: UCRT64",
        "msystem: CLANGARM64",
        "mingw-w64-ucrt-x86_64-libsoxr",
        "mingw-w64-clang-aarch64-libsoxr",
        "mingw-w64-clang-aarch64-llvm-openmp",
    ]
    for snippet in required_snippets:
        if snippet not in workflow_text:
            return fail(f"Workflow is missing required MSYS2 toolchain/resample parity snippet: {snippet}")
    if "deps-windows-ucrt64-x86_64-" not in workflow_text:
        return fail(
            "Windows x86_64 deps cache key must name the ucrt64 toolchain "
            "(deps-windows-ucrt64-x86_64-) so a MINGW64-built cache entry "
            "(msvcrt-based static libs) can never be reused after the "
            "UCRT64 migration"
        )
    return 0


def check_workflow_fft_dependency_policy(workflow_path: Path) -> int:
    workflow_text = read_text(workflow_path)
    required_snippets = [
        "libfftw3-dev",
        "mingw-w64-ucrt-x86_64-fftw",
        "mingw-w64-clang-aarch64-fftw",
        # macOS: Homebrew's fftw on Apple Silicon, a static build on Intel.
        "            for formula in fftw libuvc ffmpeg; do",
        "bash scripts/build-fftw-static.sh",
    ]
    for snippet in required_snippets:
        if snippet not in workflow_text:
            return fail(f"Workflow is missing required FFT dependency snippet: {snippet}")

    fft_probe = "pkg-config --modversion fftw3f"
    fft_probe_count = workflow_text.count(fft_probe)
    if fft_probe_count != 4:
        return fail(f"Workflow must probe fftw3f exactly 4 times (linux/windows x86/windows arm64/macos), found {fft_probe_count}")
    return 0


# ---------------------------------------------------------------------------
# Libc direct-include contract (include-what-you-use, libc subset).
#
# Regression this prevents (Actions run 37035393223): gui_record_direct.c
# called malloc/free with no <stdlib.h> of its own. common/threading.h
# includes <stdlib.h> only in its POSIX branch, so glibc builds got malloc
# declared transitively while the MSYS2 (Windows) builds did not -> implicit
# declaration: a hard error on MSYS2 GCC/clang, only a warning on
# ubuntu-22.04 gcc 11 / Apple clang / NDK clang. The bug class is invisible
# on every platform except the one it breaks. This static guard makes the
# 10-second preflight (any platform, before any deps build) fail instead:
# a .c/.h whose TOP-LEVEL code (outside any platform-conditional #if, so
# compiled on every platform) calls a libc function must include the libc
# header itself, or get it from a project header that includes it OUTSIDE
# any platform-conditional #if. Platform-conditional provision (threading.h's
# POSIX-only <stdlib.h>) does NOT count - that is exactly the provision
# that compiles on glibc and breaks on MinGW. Calls inside platform-gated
# regions are exempt: by construction their includes live in the same branch
# (the threading.h/posix-branch pattern), and each platform's CI build
# verifies those branches compile with their own branch-local includes.
# ---------------------------------------------------------------------------

_PLATFORM_MACRO_RE = re.compile(
    r"\b(_WIN32|_WIN64|__CYGWIN__|__MINGW32__|__MINGW64__|MSVC|_MSC_VER|"
    r"__APPLE__|__MACH__|__ANDROID__|__linux__|__unix__|__FreeBSD__|"
    r"__NetBSD__|__OpenBSD__|__sun|__EMSCRIPTEN__)\b"
)

_LIBC_HEADER_FAMILIES = {
    "stdlib.h": (
        "malloc", "calloc", "realloc", "free", "exit", "abort", "atexit",
        "atoi", "atol", "strtol", "strtoul", "strtoll", "strtod", "strtof",
        "qsort", "bsearch", "abs", "labs", "rand", "srand", "getenv",
        "posix_memalign", "aligned_alloc",
    ),
    "stdio.h": (
        "printf", "fprintf", "sprintf", "snprintf", "vprintf", "vfprintf",
        "vsnprintf", "fopen", "fclose", "fread", "fwrite", "fseek", "ftell",
        "feof", "ferror", "clearerr", "fflush", "rewind", "remove", "rename",
        "fputs", "fgets", "fgetc", "fputc", "putchar", "puts", "scanf",
        "sscanf", "getline", "perror", "fileno", "setvbuf", "ungetc",
    ),
    "string.h": (
        "memcpy", "memmove", "memset", "memcmp", "strlen", "strcmp",
        "strncmp", "strcpy", "strncpy", "strcat", "strncat", "strchr",
        "strrchr", "strstr", "strdup", "strndup", "strtok", "strtok_r",
        "strcasecmp", "strncasecmp", "strerror", "strcspn", "strspn",
        "strnlen",
    ),
    "time.h": (
        "clock_gettime", "nanosleep", "localtime", "gmtime", "strftime",
        "mktime", "difftime",
    ),
    "math.h": (
        "sin", "cos", "tan", "sqrt", "pow", "floor", "ceil", "fabs",
        "fmod", "round", "lround", "atan2", "exp", "log10", "asin",
        "acos", "atan", "hypot", "fmin", "fmax", "trunc", "rint",
    ),
}


def _strip_c_lines(text: str) -> List[str]:
    strip = _make_c_stripper()
    return [strip(line) for line in text.splitlines()]


def _parse_source(path: Path) -> Tuple[set, List[Path], str]:
    """Parse one source file for the libc direct-include contract.

    Returns (unconditional_system_includes, unconditional_project_include_paths,
    top_level_text) where top_level_text is the comment/string-stripped text
    of the lines OUTSIDE any platform-conditional #if region (code compiled on
    every platform).

    - Directive recognition uses comment/string-stripped lines (a directive
      inside a comment strips to nothing and is skipped), but include names
      are extracted from the RAW line: the stripper blanks string literals,
      which would destroy `#include "header.h"` names.
    - An #include counts as unconditional only if no enclosing #if/#ifdef/#elif
      condition mentions a platform macro. Include guards (#ifndef X_H) do not
      mention platform macros, so guarded headers still count. threading.h's
      POSIX-only <stdlib.h> sits inside `#else` of a _WIN32 chain and does not
      count. Unresolvable project includes (e.g. generated version.h) are
      dropped.
    """
    text = read_text(path)
    raw_lines = text.splitlines()
    stripped_lines = _strip_c_lines(text)
    system: set = set()
    project: List[Path] = []
    top_level_lines: List[str] = []
    stack: List[bool] = []
    for raw_line, stripped_line in zip(raw_lines, stripped_lines):
        s = stripped_line.strip()
        m = re.match(r"#\s*(\w+)", s)
        m_raw = re.match(r"#\s*\w+\s*(.*)", raw_line.strip())
        rest = m_raw.group(1).strip() if m_raw else ""
        if not m:
            if not any(stack):
                top_level_lines.append(stripped_line)
            continue
        if not any(stack):
            top_level_lines.append(s)
        directive = m.group(1)
        if directive in ("if", "ifdef", "ifndef"):
            stack.append(bool(_PLATFORM_MACRO_RE.search(rest)))
        elif directive == "elif" and stack:
            stack[-1] = stack[-1] or bool(_PLATFORM_MACRO_RE.search(rest))
        elif directive == "endif":
            if stack:
                stack.pop()
        elif directive == "include" and not any(stack):
            inc_sys = re.match(r"<([^>]+)>", rest)
            inc_proj = re.match(r'"([^"]+)"', rest)
            if inc_sys:
                system.add(inc_sys.group(1))
            elif inc_proj:
                cand = path.parent / inc_proj.group(1)
                if cand.exists():
                    project.append(cand)
    return system, project, "\n".join(top_level_lines)


def check_libc_direct_include_contract(repo_root: Path) -> int:
    root = repo_root / "misrc_tools"
    if not root.exists():
        return 0
    parsed: Dict[Path, Tuple[set, List[Path], str]] = {}

    def parse(path: Path) -> Tuple[set, List[Path], str]:
        if path not in parsed:
            parsed[path] = _parse_source(path)
        return parsed[path]

    def available_headers(entry: Path) -> set:
        seen = {entry}
        stack = [entry]
        available = set()
        while stack:
            path = stack.pop()
            system, project_paths, _ = parse(path)
            available |= system
            for q in project_paths:
                if q not in seen:
                    seen.add(q)
                    stack.append(q)
        return available

    failures: List[str] = []
    files = sorted(
        p for p in root.rglob("*")
        if p.suffix in (".c", ".h") and p.is_file()
        and ".deps" not in p.parts and "build" not in p.parts
    )
    for path in files:
        _, _, top_level_text = parse(path)
        if not top_level_text:
            continue
        available = available_headers(path)
        for header, funcs in _LIBC_HEADER_FAMILIES.items():
            if header in available:
                continue
            called = [
                fn for fn in funcs
                if re.search(rf"(?<![\w.>]){re.escape(fn)}\s*\(", top_level_text)
            ]
            if called:
                rel = path.relative_to(repo_root)
                failures.append(
                    f"{rel}: top-level code calls {', '.join(called)} without {header} "
                    f"(direct or via a non-platform-conditional project header)"
                )
    if failures:
        for line in failures:
            print(f"ERROR: libc direct-include violation: {line}", file=sys.stderr)
        return fail(
            "libc direct-include contract violated in "
            f"{len(failures)} file(s); add the missing #include(s). A libc call "
            "satisfied only via a platform-conditional transitive include "
            "(e.g. malloc via threading.h's POSIX-only <stdlib.h>) compiles on "
            "glibc but is an implicit-declaration hard error on MSYS2 "
            "(Windows) - run 37035393223."
        )
    return 0


def check_meson_fft_policy(meson_path: Path) -> int:
    meson_text = read_text(meson_path)
    required_snippets = [
        "error('FFTW3 (fftw3f) is required for misrc_gui.",
        "gui_deps = deps + [ raylib_dep, fftw3f_dep ]",
    ]
    for snippet in required_snippets:
        if snippet not in meson_text:
            return fail(f"meson.build is missing required FFT policy snippet: {snippet}")

    forbidden_snippets = [
        "message('FFTW3 not found, building without FFT support')",
    ]
    for snippet in forbidden_snippets:
        if snippet in meson_text:
            return fail(f"meson.build still contains forbidden optional-FFT fallback snippet: {snippet}")
    return 0


def check_meson_vendored_hsdaoh_policy(meson_path: Path) -> int:
    """Ensure meson.build prefers the vendored .deps/install hsdaoh (mirrors CI)
    so a bare local build cannot silently link a stale system libhsdaoh that
    lacks the v1.0.9 connect fixes."""
    meson_text = read_text(meson_path)
    required_snippets = [
        # The vendored-pc probe was generalized (lib/lib64, hsdaoh/libhsdaoh)
        # in the Fedora-build merge, over upstream's per-platform prefix
        # (install-win on Windows, v1.2.6); these match the probing
        # implementation.
        "vendored_pc_dir",
        "fs.exists(hsdaoh_vendored_prefix / _libdir / 'pkgconfig' / (_pc + '.pc'))",
        "Using vendored hsdaoh from ' + hsdaoh_vendored_prefix",
        "declare_dependency",
        "deps = [ hsdaoh_dep ]",
    ]
    for snippet in required_snippets:
        if snippet not in meson_text:
            return fail(f"meson.build is missing vendored-hsdaoh policy snippet: {snippet}")
    forbidden_snippets = [
        "deps = [ dependency('hsdaoh', static: windows_static_deps) ]",
    ]
    for snippet in forbidden_snippets:
        if snippet in meson_text:
            return fail(f"meson.build still contains bare system-hsdaoh dependency (no vendored guard): {snippet}")
    return 0


def check_built_gui_links_vendored_hsdaoh(repo_root: Path, gui_path: Optional[Path] = None) -> int:
    """Runtime check: assert the built misrc_gui links the vendored hsdaoh from
    .deps/install, not a stale system libhsdaoh. Platform-aware:
      - Linux: ldd (dynamic, must resolve to .deps/install)
      - macOS: otool -L (dynamic, must resolve to @rpath/.deps/install)
      - Windows (MSYS2/MinGW static build): no runtime hsdaoh dylib expected —
        assert objdump -p shows no libhsdaoh DLL NEEDED (it's statically linked).
    In pre-build (preflight) mode with no gui_path and no default build/misrc_gui,
    this skips (returns 0) so preflight still passes; CI runs it again post-build
    against the real $BUILD_DIR/misrc_gui via --gui-path.
    """
    gui = gui_path if gui_path is not None else (repo_root / "misrc_tools" / "build" / "misrc_gui")
    if not gui.exists():
        return 0  # no local build present; preflight or no-build context

    if sys.platform == "darwin":
        try:
            res = run_checked(["otool", "-L", str(gui)])
        except subprocess.CalledProcessError as exc:
            return fail(f"otool -L misrc_gui failed (rc={exc.returncode}): {(exc.stderr or '').strip()}")
        found_hsdaoh = False
        for line in res.stdout.splitlines():
            if "libhsdaoh" in line:
                found_hsdaoh = True
                stripped = line.strip()
                # Portable macOS bundles use @rpath/libhsdaoh... resolved from
                # the app Frameworks dir; a bare /usr/local/lib or /opt/homebrew
                # path means a stale system lib got linked.
                if "/usr/local/lib/" in line or "/opt/homebrew/" in line or "/usr/lib/" in line:
                    return fail(f"misrc_gui links a SYSTEM hsdaoh on macOS (expected @rpath/.deps/install): {stripped}")
        if not found_hsdaoh:
            return fail("misrc_gui does not link libhsdaoh at all (macOS otool -L)")
        return 0

    if os.name == "nt" or sys.platform.startswith("win"):
        # Windows MSYS2/MinGW build statically links hsdaoh (.deps/install/lib/libhsdaoh.a).
        # A correctly-built misrc_gui.exe must NOT have a libhsdaoh DLL NEEDED entry.
        objdump = shutil.which("objdump")
        if not objdump:
            return 0  # objdump unavailable (non-MSYS2 python); skip on Windows
        res = subprocess.run([objdump, "-p", str(gui)], capture_output=True, text=True)
        if res.returncode != 0:
            return fail(f"objdump -p misrc_gui failed: {res.stderr.strip()}")
        for line in res.stdout.splitlines():
            if "DLL Name:" in line and "hsdaoh" in line.lower():
                return fail(f"misrc_gui.exe has a runtime libhsdaoh DLL dependency (expected static link to vendored .deps/install/lib/libhsdaoh.a): {line.strip()}")
        return 0  # static: no hsdaoh DLL NEEDED -> correct

    # Linux (and other ELF platforms): ldd
    try:
        res = run_checked(["ldd", str(gui)])
    except subprocess.CalledProcessError as exc:
        return fail(f"ldd misrc_gui failed (rc={exc.returncode}): {(exc.stderr or '').strip()} — not a dynamic ELF binary?")
    found_hsdaoh = False
    for line in res.stdout.splitlines():
        if "libhsdaoh" in line:
            found_hsdaoh = True
            stripped = line.strip()
            if "/usr/local/lib/" in line or " /usr/lib/" in line or " /lib/" in line:
                return fail(f"misrc_gui links a SYSTEM hsdaoh (stale, lacks v1.0.9 connect fixes); expected vendored .deps/install: {stripped}")
            if ".deps/install" not in line:
                return fail(f"misrc_gui links hsdaoh from unexpected path (expected .deps/install): {stripped}")
    if not found_hsdaoh:
        return fail("misrc_gui does not link libhsdaoh at all")
    return 0


def check_meson_fx3_policy(meson_path: Path) -> int:
    """Ensure meson.build builds the vendored cyusb compatibility shim from
    source (third_party/cyusb/cyusb.c) on all platforms and sets ENABLE_FX3=1
    when libusb-1.0 is present. This makes FX3 native on every platform with no
    external libcyusb package and no system-lib shadowing possible."""
    meson_text = read_text(meson_path)
    required_snippets = [
        "third_party/cyusb/cyusb.c",
        "static_library('cyusb_compat'",
        "declare_dependency",
        "-DENABLE_FX3=1",
        "fx3_enabled = true",
    ]
    for snippet in required_snippets:
        if snippet not in meson_text:
            return fail(f"meson.build is missing FX3 native-build policy snippet: {snippet}")
    forbidden_snippets = [
        "dependency('libcyusb', required : false)",
    ]
    for snippet in forbidden_snippets:
        if snippet in meson_text:
            return fail(f"meson.build still contains bare external libcyusb pkg-config lookup (no vendored shim): {snippet}")
    return 0


def check_built_gui_has_fx3_symbols(repo_root: Path, gui_path: Optional[Path] = None) -> int:
    """Runtime check: the built misrc_gui must have FX3 compiled in. Catches a
    silent FX3-disable where libusb was missing and FX3 compiled out, which would
    ship a binary without FX3 support and nobody would know. Uses nm/strings."""
    gui = gui_path if gui_path is not None else (repo_root / "misrc_tools" / "build" / "misrc_gui")
    if not gui.exists():
        return 0  # no local build present; preflight skips
    nm = shutil.which("nm")
    if nm:
        res = subprocess.run([nm, str(gui)], capture_output=True, text=True)
        if res.returncode == 0 and "gui_fx3_start" in res.stdout:
            return 0
    # Fall back to strings (works on stripped binaries + Windows .exe)
    strings = shutil.which("strings")
    if not strings:
        return fail("neither nm nor strings available to verify FX3 symbols in misrc_gui")
    res = subprocess.run([strings, str(gui)], capture_output=True, text=True)
    if res.returncode != 0:
        return fail(f"strings misrc_gui failed: {res.stderr.strip()}")
    # gui_fx3_* log strings are present when gui_fx3.c is compiled in.
    if "[FX3]" not in res.stdout or "fx3usbadc start command sent" not in res.stdout:
        return fail("misrc_gui has no FX3 symbols/strings — FX3 did not compile in (libusb missing or ENABLE_FX3 not set)")
    return 0


APPIMAGE_ASSET_DIR = Path("assets/appimage")
APPIMAGE_DESKTOP_ID = "misrc_gui"
# The AppStream id the AppImage's own desktop entry and metainfo carry
# (appstreamcli wants reverse-DNS); the launcher AppRun installs keeps
# APPIMAGE_DESKTOP_ID.
APPSTREAM_ID = "io.github.harrypm.misrc_gui"
# X11 WM_CLASS class the GUI window is created with; the launcher's
# StartupWMClass must equal it and must NOT contain the version.
APPIMAGE_WM_CLASS = "MISRC Capture"


def read_desktop_key(text: str, key: str) -> Optional[str]:
    for line in text.splitlines():
        if line.startswith(f"{key}="):
            return line.split("=", 1)[1]
    return None


def check_linux_desktop_metadata(repo_root: Path, workflow_path: Path) -> int:
    """The AppDir desktop entry and AppRun are real repo files shared by the CI
    workflow and scripts/build-appimage-local.sh (inline heredocs in YAML broke
    before). The desktop entry carries a version-independent StartupWMClass."""
    workflow_text = read_text(workflow_path)
    metainfo = f"usr/share/metainfo/{APPSTREAM_ID}.appdata.xml"
    required_workflow = [
        "install -m 0755 assets/appimage/AppRun AppDir/AppRun",
        f"install -m 0644 assets/appimage/misrc_gui.desktop AppDir/{APPSTREAM_ID}.desktop",
        f"-d AppDir/{APPSTREAM_ID}.desktop",
        "ln -sf misrc.png AppDir/.DirIcon",
        # AppStream metadata: appimagetool validates it with appstreamcli
        # (2026-12: "appstreamcli command is missing" and "AppStream upstream
        # metadata is missing" on both AppImage jobs).
        f"install -D -m 0644 assets/appimage/{APPSTREAM_ID}.appdata.xml AppDir/{metainfo}",
        f"appstreamcli validate --no-net AppDir/{metainfo}",
        "            appstream \\\n",
        # The udev rules AppRun installs (build-appimage-local.sh bundled
        # them from 2026-11-30; the CI AppImages did not).
        "install -D -m 0644 third_party/hsdaoh/71-hsdaoh.rules AppDir/usr/share/misrc/71-hsdaoh.rules",
        "test -s squashfs-root/usr/share/misrc/71-hsdaoh.rules",
        f"test -s squashfs-root/{metainfo}",
    ]
    for snippet in required_workflow:
        if snippet not in workflow_text:
            return fail(f"Workflow is missing Linux desktop integration snippet: {snippet}")
    forbidden_workflow = [
        "cat > AppDir/AppRun",
        "cat > AppDir/misrc.desktop",
        "MISRC Capture ${BUILD_VERSION}",
    ]
    for snippet in forbidden_workflow:
        if snippet in workflow_text:
            return fail(
                "Workflow still contains a forbidden inline/versioned AppImage desktop snippet "
                f"(use assets/appimage/* and a version-independent StartupWMClass): {snippet}"
            )

    local_script = read_text(repo_root / "scripts" / "build-appimage-local.sh")
    for snippet in ('assets/appimage/AppRun', 'assets/appimage/misrc_gui.desktop',
                    f'"$appdir/{APPSTREAM_ID}.desktop"', f'assets/appimage/{APPSTREAM_ID}.appdata.xml',
                    f'"$appdir/{metainfo}"', '"$appdir/usr/share/misrc/71-hsdaoh.rules"'):
        if snippet not in local_script:
            return fail(f"scripts/build-appimage-local.sh must use the shared file: {snippet}")

    # The metainfo names the AppImage's desktop entry and validates as
    # appimagetool's appstreamcli check needs (reverse-DNS id).
    metainfo_path = repo_root / APPIMAGE_ASSET_DIR / f"{APPSTREAM_ID}.appdata.xml"
    if not metainfo_path.exists():
        return fail(f"Missing AppStream metadata: {metainfo_path}")
    metainfo_text = read_text(metainfo_path)
    for snippet in (f"<id>{APPSTREAM_ID}</id>",
                    f'<launchable type="desktop-id">{APPSTREAM_ID}.desktop</launchable>',
                    "<binary>misrc_gui</binary>", "<project_license>GPL-3.0-or-later</project_license>"):
        if snippet not in metainfo_text:
            return fail(f"{metainfo_path.name} is missing {snippet}")
    appstreamcli = shutil.which("appstreamcli")
    if appstreamcli:
        res = subprocess.run([appstreamcli, "validate", "--no-net", str(metainfo_path)],
                             capture_output=True, text=True)
        if res.returncode != 0:
            return fail(f"appstreamcli validate {metainfo_path.name} failed:\n{res.stdout}{res.stderr}")
    for snippet in ('cat > "$appdir/AppRun"', 'cat > "$appdir/misrc.desktop"'):
        if snippet in local_script:
            return fail(f"scripts/build-appimage-local.sh still has an inline copy: {snippet}")

    desktop_path = repo_root / APPIMAGE_ASSET_DIR / "misrc_gui.desktop"
    if not desktop_path.exists():
        return fail(f"Missing AppDir desktop entry: {desktop_path}")
    desktop_text = read_text(desktop_path)
    expected = {
        "Type": "Application",
        "Exec": "misrc_gui",
        "Icon": "misrc",
        "Terminal": "false",
        "StartupNotify": "true",
        "StartupWMClass": APPIMAGE_WM_CLASS,
    }
    for key, value in expected.items():
        actual = read_desktop_key(desktop_text, key)
        if actual != value:
            return fail(f"{desktop_path.name}: expected {key}={value!r}, found {actual!r}")
    if not (repo_root / APPIMAGE_ASSET_DIR / "AppRun").exists():
        return fail("Missing assets/appimage/AppRun")
    return 0


def check_window_identity_contract(repo_root: Path) -> int:
    """GLFW (raylib) builds X11 WM_CLASS from the window title at creation, so
    the window must be created with a fixed title (the versioned title changed
    the class every release and left StartupWMClass stale). The fixed title,
    the launcher StartupWMClass and AppRun's launcher text must all agree."""
    gui_c = read_text(repo_root / "misrc_tools/misrc_gui/core/misrc_gui.c")
    define = f'#define MISRC_WINDOW_CLASS_TITLE "{APPIMAGE_WM_CLASS}"'
    required = [
        define,
        f'setenv("RESOURCE_NAME", "{APPIMAGE_DESKTOP_ID}", 0);',
        "InitWindow(default_window_width, default_window_height, MISRC_WINDOW_CLASS_TITLE);",
        "SetWindowTitle(window_title);",
    ]
    for snippet in required:
        if snippet not in gui_c:
            return fail(f"misrc_gui.c is missing window identity snippet: {snippet}")
    if "InitWindow(default_window_width, default_window_height, window_title)" in gui_c:
        return fail("misrc_gui.c must not create the window with the versioned title (unstable WM_CLASS)")
    init_pos = gui_c.find("InitWindow(default_window_width")
    title_pos = gui_c.find("SetWindowTitle(window_title);")
    if init_pos < 0 or title_pos < init_pos:
        return fail("SetWindowTitle(window_title) must come after InitWindow()")

    apprun = read_text(repo_root / APPIMAGE_ASSET_DIR / "AppRun")
    if f'export RESOURCE_NAME="{APPIMAGE_DESKTOP_ID}"' not in apprun:
        return fail(f'AppRun must export RESOURCE_NAME="{APPIMAGE_DESKTOP_ID}"')
    if f"StartupWMClass={APPIMAGE_WM_CLASS}" not in apprun:
        return fail(f"AppRun launcher text must use StartupWMClass={APPIMAGE_WM_CLASS}")
    if f'launcher="${{data_home}}/applications/{APPIMAGE_DESKTOP_ID}.desktop"' not in apprun:
        return fail(f"AppRun must install the launcher as {APPIMAGE_DESKTOP_ID}.desktop")
    return 0


def check_macos_layout_policy(gui_ui_c_path: Path) -> int:
    source = read_text(gui_ui_c_path)
    width_body = extract_function_body(source, "static int gui_ui_get_base_layout_width(void)")
    height_body = extract_function_body(source, "static int gui_ui_get_base_layout_height(void)")

    if "#if defined(__APPLE__)" not in width_body:
        return fail("gui_ui_get_base_layout_width() is missing __APPLE__ guard")
    if "#if defined(__APPLE__)" not in height_body:
        return fail("gui_ui_get_base_layout_height() is missing __APPLE__ guard")
    if "GetScreenWidth();" not in width_body:
        return fail("gui_ui_get_base_layout_width() must use GetScreenWidth() on macOS")
    if "GetScreenHeight();" not in height_body:
        return fail("gui_ui_get_base_layout_height() must use GetScreenHeight() on macOS")
    if "GetRenderWidth();" not in width_body:
        return fail("gui_ui_get_base_layout_width() must use GetRenderWidth() for non-macOS")
    if "GetRenderHeight();" not in height_body:
        return fail("gui_ui_get_base_layout_height() must use GetRenderHeight() for non-macOS")
    return 0

def check_macos_admin_elevation_contract(gui_c_path: Path) -> int:
    source = read_text(gui_c_path)
    required_snippets = [
        "static int gui_macos_relaunch_as_admin_if_needed(int argc, char **argv)",
        "MISRC_GUI_ELEVATED",
        "do shell script (item 1 of argv) with administrator privileges",
        "int elevate_rc = gui_macos_relaunch_as_admin_if_needed(argc, argv);",
        "Administrator permissions are required for MS2130 hsdaoh/libusb capture.",
    ]
    for snippet in required_snippets:
        if snippet not in source:
            return fail(f"Missing required macOS startup elevation contract snippet in misrc_gui.c: {snippet}")
    return 0


def check_windows_meson_subsystem_contract(meson_path: Path) -> int:
    meson_text = read_text(meson_path)
    required_snippets = [
        "gui_win_subsystem = 'console'",
        "gui_win_subsystem = 'windows'",
        "win_subsystem: gui_win_subsystem",
    ]
    for snippet in required_snippets:
        if snippet not in meson_text:
            return fail(f"Missing Windows GUI subsystem contract snippet in meson.build: {snippet}")
    return 0


def check_dev_version_naming(repo_root: Path, meson_path: Path, workflow_path: Path) -> int:
    """Dev/untagged builds MUST use a date-stamped version (dev-YYYY-MM-DD-<sha>)
    derived by misrc_tools/git-version.sh, not a hardcoded "vX.Y.Z-dev" literal.
    Regression: the repo carried a hardcoded vN.N.N-dev literal in git-version.sh
    + 4 CI fallbacks and another in the VERSION file while the current release
    had advanced past it, so dev builds reported a version behind the last
    release. This guard forbids stale vX.Y.Z-dev literals across the
    version-resolution path and requires git-version.sh to derive the dev string
    from the current UTC date.
    ci_guard_tests.py check_dev_version_naming."""
    stale_re = re.compile(r"v[0-9]+\.[0-9]+\.[0-9]+-dev")
    targets = [
        meson_path,
        workflow_path,
        repo_root / "misrc_tools" / "git-version.sh",
        repo_root / "misrc_tools" / "ci-resolve-version.sh",
        repo_root / "android" / "build-apk.sh",
        repo_root / "scripts" / "build-appimage-local.sh",
        repo_root / "VERSION",
    ]
    for path in targets:
        if not path.exists():
            continue
        m = stale_re.search(read_text(path))
        if m:
            rel = path.relative_to(repo_root)
            return fail(
                f"{rel} contains a stale hardcoded dev-version literal ({m.group(0)}). "
                "Dev versions must be date-stamped (dev-YYYY-MM-DD-<sha>) via "
                "misrc_tools/git-version.sh, not a vX.Y.Z-dev string that goes "
                "stale as releases advance."
            )
    gv = repo_root / "misrc_tools" / "git-version.sh"
    if gv.exists():
        gv_text = read_text(gv)
        if "date -u" not in gv_text or "dev-" not in gv_text:
            return fail(
                "misrc_tools/git-version.sh must derive the untagged dev version "
                "from `date -u` with a `dev-` prefix (date-stamped scheme)."
            )
        if "--ignore-cr-at-eol" not in gv_text:
            return fail(
                "misrc_tools/git-version.sh dirty check must use --ignore-cr-at-eol "
                "so a fresh Windows checkout (CRLF) does not phantom-tag -dirty "
                "under MSYS2 git (autocrlf=false). It is a no-op on Linux/macOS."
            )
    return 0


def check_no_tracked_generated_dirty_sources(repo_root: Path) -> int:
    """Generated, machine-specific files that `git-version.sh`'s dirty check
    would see MUST be gitignored (untracked), not committed. Regression:
    android/deps-versions.txt was tracked and overwritten by
    build-deps-android.sh with a build timestamp + host NDK path, so every
    Android CI build dirty-tagged the version. Same class as the gitignored
    android/aarch64-linux-android.ini cross-file. Asserts both stay untracked."""
    targets = [
        repo_root / "android" / "deps-versions.txt",
        repo_root / "android" / "aarch64-linux-android.ini",
    ]
    for path in targets:
        if not path.exists():
            continue
        rel = path.relative_to(repo_root)
        tracked = subprocess.run(
            ["git", "ls-files", "--error-unmatch", str(path)],
            cwd=repo_root, capture_output=True, text=True,
        )
        if tracked.returncode == 0:
            return fail(
                f"{rel} is tracked but is a generated, machine-specific file. "
                "It dirty-tags the version string on any host/CI that regenerates "
                "it. Add it to .gitignore and `git rm --cached` it."
            )
        ign = subprocess.run(
            ["git", "check-ignore", str(path)],
            cwd=repo_root, capture_output=True, text=True,
        )
        if ign.returncode != 0:
            return fail(
                f"{rel} is untracked but NOT gitignored; add it to .gitignore so "
                "regenerating it cannot dirty the tree."
            )
    return 0


# Optional-dependency feature macros defined by misrc_tools/meson.build. A
# struct member declared inside an enabled #if <MACRO> branch must not be
# referenced (->name / .name) outside that branch, or the build breaks when
# the dependency is absent. Regression 64b2171: gui_demod.c declared
# soxr_in_buf/soxr_out_buf inside #if LIBSOXR_ENABLED but referenced them
# unguarded; Windows arm64 (no mingw-w64-clang-aarch64-libsoxr =>
# LIBSOXR_ENABLED=0) failed to compile with "no member named 'soxr_in_buf'".
# Regression e34dce9: gui_playback.c's channel-preparation helpers sat
# outside #if LIBFLAC_ENABLED while touching guarded members (decoder_a/b,
# io_a/b) and calling functions defined inside the guard. Member
# declarations are resolved across the source AND the repo headers, so
# members declared unguarded in headers (playback_file_info_t.duration_seconds
# in gui_playback.h) are not false-flagged.
_OPTIONAL_DEP_MACROS = (
    "LIBSOXR_ENABLED",
    "LIBFLAC_ENABLED",
    "LIBFFTW_ENABLED",
    "LIBASOUND_ENABLED",
    "ENABLE_FX3",
    "ENABLE_DDD",
    "ENABLE_RTLSDR",
)

_C_TYPE_KEYWORDS = {
    "const", "static", "extern", "volatile", "register", "auto",
    "unsigned", "signed", "short", "long", "int", "char", "float",
    "double", "void", "bool", "struct", "union", "enum",
    "size_t", "ssize_t", "ptrdiff_t", "wchar_t",
    "int8_t", "int16_t", "int32_t", "int64_t",
    "uint8_t", "uint16_t", "uint32_t", "uint64_t",
}


def _make_c_stripper():
    """Return a stateful function that strips C comments and string/char
    literals from successive lines, replacing their contents with empty
    strings so braces/parens inside them do not affect structural parsing."""
    state = {"in_block_comment": False}

    def strip(line: str) -> str:
        out: List[str] = []
        i = 0
        n = len(line)
        while i < n:
            ch = line[i]
            nxt = line[i + 1] if i + 1 < n else ""
            if state["in_block_comment"]:
                if ch == "*" and nxt == "/":
                    state["in_block_comment"] = False
                    i += 2
                    continue
                i += 1
                continue
            if ch == "/" and nxt == "/":
                break  # line comment to end of line
            if ch == "/" and nxt == "*":
                state["in_block_comment"] = True
                i += 2
                continue
            if ch == '"':
                out.append('""')
                i += 1
                while i < n and line[i] != '"':
                    if line[i] == "\\" and i + 1 < n:
                        i += 2
                        continue
                    i += 1
                i += 1  # skip closing quote
                continue
            if ch == "'":
                out.append("''")
                i += 1
                while i < n and line[i] != "'":
                    if line[i] == "\\" and i + 1 < n:
                        i += 2
                        continue
                    i += 1
                i += 1
                continue
            out.append(ch)
            i += 1
        return "".join(out)

    return strip


def _scan_struct_member_source(
    source: str,
    macro: str,
    members: Optional[Dict[str, Dict[str, bool]]],
    refs: Optional[List[Tuple[int, str, str, bool]]],
) -> None:
    """One comment/string-stripped pass over a C source. When `members` is
    given, record per-region struct member DECLARATIONS (a name declared
    inside an enabled #if <macro> branch / inside a #else branch of that
    chain / outside it). When `refs` is given, record member-style references
    (->name / .name) with their region/enclosure state. Both may be given
    (declarations + references from the same source in one pass)."""
    strip = _make_c_stripper()
    lines = [strip(l) for l in source.splitlines()]

    # pp_stack entries: (macro_or_None, in_else, chain_mentions_macro)
    pp_stack: List[Tuple[str, bool, bool]] = []
    in_struct = False
    struct_depth = 0
    struct_open_re = re.compile(r"(?:typedef\s+)?struct\s+\w*\s*\{")
    member_re = re.compile(r"\b([A-Za-z_]\w*)\s*(?:\[[^\]]*\])?\s*;")
    ref_re = re.compile(r"(?:->|\.)\s*([A-Za-z_]\w*)")
    macro_token_re = re.compile(rf"\b{re.escape(macro)}\b")

    for idx, line in enumerate(lines, start=1):
        stripped = line.strip()
        if stripped.startswith("#"):
            m = re.match(r"#\s*(\w+)(.*)", stripped)
            if m:
                directive, rest = m.group(1), m.group(2).strip()
                mentions = bool(macro_token_re.search(rest))
                if directive in ("if", "ifdef"):
                    negated = bool(re.search(rf"!\s*defined\s*\(\s*{re.escape(macro)}\s*\)", rest)) \
                        or bool(re.search(rf"!\s*{re.escape(macro)}\b", rest))
                    positive = mentions and not negated
                    pp_stack.append((macro if positive else None, False, mentions))
                elif directive == "ifndef":
                    # Block runs when <macro> is UNDEFINED; the chain mentions it.
                    pp_stack.append((None, False, mentions))
                elif directive == "elif":
                    if pp_stack:
                        top_macro, _, top_mentions = pp_stack[-1]
                        pp_stack[-1] = (top_macro, True, top_mentions or mentions)
                elif directive == "else":
                    if pp_stack:
                        top_macro, _, top_mentions = pp_stack[-1]
                        pp_stack[-1] = (top_macro, True, top_mentions)
                elif directive == "endif":
                    if pp_stack:
                        pp_stack.pop()
            continue

        # Region of this line relative to <macro>, and whether any enclosing
        # conditional chain mentions <macro> at all.
        region = "outside"
        enclosed = False
        for m_macro, m_else, m_mentions in pp_stack:
            if m_mentions:
                enclosed = True
            if m_macro == macro:
                region = "disabled" if m_else else "enabled"

        if in_struct:
            for ch in line:
                if ch == "{":
                    struct_depth += 1
                elif ch == "}":
                    struct_depth -= 1
            if struct_depth <= 0:
                in_struct = False
                continue
            if members is not None:
                for m in member_re.finditer(line):
                    name = m.group(1)
                    if name in _C_TYPE_KEYWORDS:
                        continue
                    rec = members.setdefault(name, {"enabled": False, "disabled": False, "outside": False})
                    rec[region] = True
            continue

        if struct_open_re.search(line):
            in_struct = True
            struct_depth = 0
            for ch in line:
                if ch == "{":
                    struct_depth += 1
                elif ch == "}":
                    struct_depth -= 1
            if struct_depth <= 0:
                in_struct = False
            continue

        # Outside any struct body: collect member-style references.
        if refs is not None:
            for m in ref_re.finditer(line):
                refs.append((idx, m.group(1), region, enclosed))


def _struct_member_decl_baseline(header_texts: List[str], macro: str) -> Dict[str, Dict[str, bool]]:
    """Member-name declaration records collected from the repo's headers.

    Struct types legitimately live in headers regardless of whether the
    header text mentions <macro>, so the baseline scans EVERY header: a
    member name declared by any header struct outside an enabled
    #if <macro> branch is NOT guard-only. False-positive class this fixes
    (2026-10-19): gui_playback.c declares duration_seconds inside
    #if LIBFLAC_ENABLED (playback_vorbis_rf_tags_t) while
    playback_file_info_t in gui_playback.h also declares it unguarded, so
    file-local-only analysis false-flagged a plain info->duration_seconds
    reference outside the guard."""
    members: Dict[str, Dict[str, bool]] = {}
    for text in header_texts:
        _scan_struct_member_source(text, macro, members, None)
    return members


def _find_unguarded_struct_member_refs(
    source: str,
    macro: str,
    preseed_members: Optional[Dict[str, Dict[str, bool]]] = None,
) -> List[Tuple[int, str]]:
    """Return [(lineno, member_name), ...] for struct member references
    (->name / .name) that occur in plain code NOT enclosed by any conditional
    chain that mentions <macro>, while the member is declared only inside an
    enabled #if <macro> branch (not outside it, not in a #else branch) across
    the source file AND the repo headers (preseed_members: struct types
    legitimately live in headers, so a member declared unguarded in any
    header is not guard-only). Those compile-fail when <macro> is undefined.

    Limitation: to avoid false positives on the legitimate #if/#elif !MACRO/
    #else idiom (where the final #else is only reached when MACRO is defined),
    a reference is NOT flagged if any enclosing #if/#elif/#else chain mentions
    <macro> at all. This means references inside a negated guard (#if !MACRO)
    are not caught — that rarer pattern would need a real preprocessor to
    evaluate precisely. The guard still catches the common regression where a
    guarded-only member is referenced in plain code with no macro conditional
    around it (regression 64b2171 in gui_demod.c; regression e34dce9 in
    gui_playback.c: decoder_a/b + io_a/b referenced by unguarded
    channel-preparation helpers)."""
    # member name -> per-region declared flags, pre-seeded from the headers
    members: Dict[str, Dict[str, bool]] = {}
    if preseed_members:
        for name, rec in preseed_members.items():
            members[name] = dict(rec)
    # (lineno, name, region, enclosed_by_macro_chain)
    refs: List[Tuple[int, str, str, bool]] = []
    _scan_struct_member_source(source, macro, members, refs)

    guarded_only = {
        name for name, rec in members.items()
        if rec["enabled"] and not rec["outside"] and not rec["disabled"]
    }
    return [(lineno, name) for lineno, name, region, enclosed in refs
            if name in guarded_only and region != "enabled" and not enclosed]


def check_windows_gui_link_no_dll_import_libs(meson_path: Path) -> int:
    """Forbid -l:lib<name>.dll.a DLL import-library references in meson.build.
    Windows builds are static (-static -static-libgcc); such import libs are
    only shipped by the matching MSYS2 mingw package, which the CI install
    list does not necessarily include. Regression 4cb9ced added
    -l:libglfw3.dll.a, breaking the Windows x86_64 link because raylib 5.5
    bundles GLFW into libraylib.a (no glfw DLL import lib is installed)."""
    meson_text = read_text(meson_path)
    # Strip meson line comments so the explanatory comment that names the
    # forbidden flag does not trip the check.
    code = "\n".join(line.split("#", 1)[0] for line in meson_text.splitlines())
    m = re.search(r"-l:lib\w+\.dll\.a", code)
    if m:
        return fail(
            "meson.build Windows GUI link flags reference a DLL import library ("
            + m.group(0) + "). Windows builds are static and the CI MSYS2 install "
            "list does not ship every mingw DLL import lib (regression 4cb9ced: "
            "-l:libglfw3.dll.a broke the link; raylib 5.5 bundles GLFW into "
            "libraylib.a). Link the static archive / system lib name instead."
        )
    return 0


def check_optional_dep_guard_consistency(repo_root: Path) -> int:
    """For each optional-dependency feature macro, scan the C sources for
    struct members declared inside an enabled #if <MACRO> branch that are
    referenced (->name / .name) outside the branch. Those fail to compile
    when the dependency is absent. Regression 64b2171: gui_demod.c soxr
    scratch buffers were #if LIBSOXR_ENABLED-guarded but referenced unguarded,
    breaking the Windows arm64 build (no libsoxr => LIBSOXR_ENABLED=0).
    Regression e34dce9: gui_playback.c channel-preparation helpers sat
    outside #if LIBFLAC_ENABLED while touching guarded members (decoder_a/b,
    io_a/b) and calling FLAC/reader functions defined inside the guard.
    Member declarations are resolved across the source file AND the repo
    headers, so members declared unguarded in headers
    (playback_file_info_t.duration_seconds in gui_playback.h) are not
    false-flagged."""
    tools_dir = repo_root / "misrc_tools"
    sources = [(p, read_text(p)) for p in sorted(tools_dir.rglob("*.c"))]
    header_texts = [read_text(p) for p in sorted(tools_dir.rglob("*.h"))]
    any_problem = False
    for macro in _OPTIONAL_DEP_MACROS:
        # Per-macro header declaration baseline (lazy: only built when some
        # source mentions the macro).
        header_baseline: Optional[Dict[str, Dict[str, bool]]] = None
        for src_path, text in sources:
            if macro not in text:
                continue
            if header_baseline is None:
                header_baseline = _struct_member_decl_baseline(header_texts, macro)
            for lineno, name in _find_unguarded_struct_member_refs(
                text, macro, preseed_members=header_baseline
            ):
                any_problem = True
                rel = src_path.relative_to(repo_root)
                print(
                    f"ERROR: {rel}:{lineno}: struct member '{name}' is declared "
                    f"inside #if {macro} but referenced outside it; the build "
                    f"breaks when {macro} is undefined (a platform without the "
                    f"dependency). Move the member outside the guard or guard the "
                    f"reference.",
                    file=sys.stderr,
                )
    return 1 if any_problem else 0


def check_debug_view_contract(gui_c_path: Path) -> int:
    source = read_text(gui_c_path)
    required_snippets = [
        "--debug-view",
        "bool debug_view = false;",
        "if (strcmp(argv[i], \"--debug-view\") == 0)",
        "gui_enable_debug_console();",
    ]
    for snippet in required_snippets:
        if snippet not in source:
            return fail(f"Missing debug-view runtime contract snippet in misrc_gui.c: {snippet}")
    return 0


def check_cut_marker_command_contract(repo_root: Path) -> int:
    """Copy FLAC-Chop command (input/gui_cut_markers.c, ui/gui_ui.c).

    The copied line always carries a position: the channel's IN / OUT, or the
    playhead as IN when neither is set (reported twice as a command "without
    position data"). The Copy item must build the line from
    gui_cut_marks_for_command(), never from the raw marks. The Windows and
    macOS halves of the command (finding FLAC-Chop, quoting for cmd and
    PowerShell) only run on those runners, so their jobs must run the test.
    """
    ui_c = read_text(repo_root / "misrc_tools/misrc_gui/ui/gui_ui.c")
    copy_at = ui_c.find("case GUI_CUT_ACTION_COPY_COMMAND: {")
    end_at = ui_c.find("default:", copy_at)
    if copy_at < 0 or end_at < 0:
        return fail("gui_ui.c: the Copy FLAC-Chop command case was not found")
    copy_case = ui_c[copy_at:end_at]
    for snippet in (
        "const gui_cut_marks_t send = gui_cut_marks_for_command(",
        "&m, gui_playback_get_cue_samples_channel(app, ch), &from_playhead);",
        "gui_cut_marks_flac_chop_command(&send, exe, path, cmd, sizeof(cmd))",
        "SetClipboardText(cmd);",
    ):
        if snippet not in copy_case:
            return fail(f"gui_ui.c: the Copy FLAC-Chop command case must keep: {snippet}")
    if "gui_cut_marks_flac_chop_command(&m," in ui_c:
        return fail("gui_ui.c: the FLAC-Chop command must not be built from the raw marks "
                    "(with none set it has no position)")
    markers_c = read_text(repo_root / "misrc_tools/misrc_gui/input/gui_cut_markers.c")
    for snippet in ("gui_cut_marks_t gui_cut_marks_for_command(", "send.in = playhead;"):
        if snippet not in markers_c:
            return fail(f"gui_cut_markers.c: missing {snippet}")
    meson = read_text(repo_root / "misrc_tools/meson.build")
    if "test('gui_cut_markers', cut_markers_test" not in meson:
        return fail("meson.build: the gui_cut_markers test is missing")
    workflow = read_text(repo_root / ".github/workflows/build.yml")
    if workflow.count("flac_writer_affinity_test gui_debug_test gui_cut_markers_test\n") != 2 or \
            workflow.count("flac_writer_affinity gui_debug debug_cli gui_cut_markers\n") != 2:
        return fail("build.yml: both Windows jobs must build and run the gui_cut_markers test")
    if workflow.count('meson compile -C "$BUILD_DIR" gui_debug_test gui_cut_markers_test\n') != 1 or \
            workflow.count("--print-errorlogs gui_debug debug_cli gui_cut_markers\n") != 1:
        return fail("build.yml: the macOS build job must build and run the gui_cut_markers test")
    return 0


def check_debug_mode_contract(repo_root: Path) -> int:
    """--debug / --debug-log <file> (core/gui_debug.c, docs/DEBUGGING.md).

    The mode is set up at the top of main(), before the argument loop: each
    source file keeps its first misrc_debug_enabled() answer, and the log file
    has to be in place before the first line is printed. Both flags are GUI
    flags (the loop must take them, or the launch routes into the capture
    CLI), the AppImage launcher treats them as a GUI launch, and the guide
    the usage text names exists and is indexed.
    """
    gui_c = read_text(repo_root / "misrc_tools/misrc_gui/core/misrc_gui.c")
    main_at = gui_c.find("int main(int argc, char **argv)")
    scan_at = gui_c.find("gui_debug_scan_args(argc, argv, &debug_args);")
    loop_at = gui_c.find("for (int i = 1; i < argc; i++) {", main_at)
    if main_at < 0 or scan_at < main_at or loop_at < 0 or scan_at > loop_at:
        return fail("misrc_gui.c: main() must scan for --debug / --debug-log before its argument loop")
    for snippet in (
        "gui_debug_enable_env();",
        "debug_log_open = gui_debug_log_open(",
        "gui_debug_print_header(MIRSC_TOOLS_VERSION",
        'if (strcmp(a, "--debug") == 0) {',
        'if (strcmp(a, "--debug-log") == 0) {',
        "--debug-log requires a <file> value",
        "if (debug_view && !s_debug_mode) {",
        "char **capture_argv = gui_debug_strip_args(argc, argv, &capture_argc);",
        "[--debug] [--debug-log <file>]",
        "Guide: docs/DEBUGGING.md",
    ):
        if snippet not in gui_c:
            return fail(f"Missing debug mode contract snippet in misrc_gui.c: {snippet}")
    debug_c = read_text(repo_root / "misrc_tools/misrc_gui/core/gui_debug.c")
    for name in ("MISRC_GUI_DEBUG", "MISRC_DEBUG", "MISRC_PAUSED_TRACE", "MISRC_STEP_TRACE", "MISRC_AUDIO_TRACE"):
        if f'"{name}",' not in debug_c:
            return fail(f"gui_debug.c: gui_debug_enable_env() must turn on {name}")
    apprun = read_text(repo_root / "assets/appimage/AppRun")
    for snippet in ("--debug-view | --debug | --auto-connect) shift ;;", "--config | --debug-log) shift;"):
        if snippet not in apprun:
            return fail(f"AppRun must treat the debug flags as a GUI launch: {snippet}")
    meson = read_text(repo_root / "misrc_tools/meson.build")
    for snippet in ("'misrc_gui/core/gui_debug.c',", "test('gui_debug', gui_debug_test", "test('debug_cli', path_test_python,"):
        if snippet not in meson:
            return fail(f"meson.build: missing debug mode source or test: {snippet}")
    # The capture CLI inside the GUI must use the command line it is handed
    # (the copy without the two flags). On Windows file_init_utf8_argv() hands
    # back the whole process command line, so a call in that main puts --debug
    # in front of the CLI's getopt again (Forgejo run #15, Windows x64).
    if "c_args: cflags + ['-Dmain=misrc_capture_main', '-DMISRC_CAPTURE_EMBEDDED=1'])" not in meson:
        return fail("meson.build: the GUI's copy of misrc_capture.c must be built with -DMISRC_CAPTURE_EMBEDDED=1")
    capture_c = read_text(repo_root / "misrc_tools/misrc_capture/misrc_capture.c")
    capture_main_at = capture_c.find("int main(int argc, char **argv)")
    guarded_init = ("#if !defined(MISRC_CAPTURE_EMBEDDED)\n"
                    "    if (!file_init_utf8_argv(&argc, &argv)) return 1;\n"
                    "#endif\n")
    if (capture_main_at < 0 or capture_c.count("file_init_utf8_argv(&argc, &argv)") != 1
            or guarded_init not in capture_c[capture_main_at:]):
        return fail("misrc_capture.c: main() must call file_init_utf8_argv() only when it is not built into the GUI")
    # The log file's Windows and macOS branches only run on those runners.
    workflow = read_text(repo_root / ".github/workflows/build.yml")
    if workflow.count("--no-rebuild --print-errorlogs flac_writer_affinity gui_debug debug_cli ") != 2:
        return fail("build.yml: both Windows jobs must run the gui_debug and debug_cli tests")
    if workflow.count('meson test -C "$BUILD_DIR" --no-rebuild --print-errorlogs gui_debug debug_cli ') != 1:
        return fail("build.yml: the macOS build job must run the gui_debug and debug_cli tests")
    guide = repo_root / "docs/DEBUGGING.md"
    if not guide.is_file():
        return fail("docs/DEBUGGING.md is missing (the --help text and the release notes point at it)")
    guide_text = read_text(guide)
    for word in ("--debug", "--debug-log", "Windows", "macOS", "Linux"):
        if word not in guide_text:
            return fail(f"docs/DEBUGGING.md must cover {word}")
    if "(DEBUGGING.md)" not in read_text(repo_root / "docs/README.md"):
        return fail("docs/README.md must index DEBUGGING.md (docs folder HARD rule)")
    return 0


def check_settings_persistence_contract(gui_settings_c_path: Path) -> int:
    source = read_text(gui_settings_c_path)
    required_snippets = [
        "gui_settings_ensure_parent_dirs(path)",
        "file_getenv_utf8(\"APPDATA\")",
        "file_getenv_utf8(\"LOCALAPPDATA\")",
        "file_getenv_utf8(\"XDG_CONFIG_HOME\")",
        "file_mkdir_utf8(path, 0700)",
    ]
    for snippet in required_snippets:
        if snippet not in source:
            return fail(f"Missing settings persistence contract snippet in gui_settings.c: {snippet}")

    # Directory creation and file I/O now live in the shared UTF-8 helpers.
    # Retain the platform checks here as well as the settings call-site checks.
    file_utils = read_text(gui_settings_c_path.parents[2] / "common/file_utils.c")
    for snippet in (
        "GetEnvironmentVariableW(wide_name,",
        "getenv(name)",
        "_wmkdir(wide)",
        "mkdir(path, (mode_t)mode)",
        "_wfopen(wide, wide_mode)",
        "fopen(filename, mode)",
    ):
        if snippet not in file_utils:
            return fail(f"Missing settings filesystem contract snippet in file_utils.c: {snippet}")

    save_pos = source.find("void gui_settings_save(")
    if save_pos < 0:
        return fail("Could not locate gui_settings_save() in gui_settings.c")
    ensure_pos = source.find("gui_settings_ensure_parent_dirs(path)", save_pos)
    fopen_pos = source.find("FILE *f = file_open_utf8(path, \"w\");", save_pos)
    if ensure_pos < 0 or fopen_pos < 0:
        return fail("Missing parent-dir ensure or file_open_utf8 call in gui_settings_save()")
    if ensure_pos > fopen_pos:
        return fail("gui_settings_save() must ensure parent directories before file_open_utf8")
    return 0

def check_flac_large_file_offsets_contract(flac_writer_c_path: Path) -> int:
    source = read_text(flac_writer_c_path)
    required_snippets = [
        "typedef __int64 flac_file_off_t;",
        "#define FLAC_STREAM_FSEEK _fseeki64",
        "#define FLAC_STREAM_FTELL _ftelli64",
        "#define FLAC_STREAM_FSEEK fseeko",
        "#define FLAC_STREAM_FTELL ftello",
        "static FLAC__uint64 flac_stream_max_offset(void)",
    ]
    for snippet in required_snippets:
        if snippet not in source:
            return fail(f"Missing FLAC large-file contract snippet in flac_writer.c: {snippet}")

    seek_start = source.find("static FLAC__StreamEncoderSeekStatus stream_seek_callback(")
    tell_start = source.find("static FLAC__StreamEncoderTellStatus stream_tell_callback(")
    report_start = source.find("static void report_error(")
    if seek_start < 0 or tell_start < 0 or report_start < 0:
        return fail("Missing FLAC stream callback functions in flac_writer.c")

    seek_body = source[seek_start:tell_start]
    tell_body = source[tell_start:report_start]

    if "flac_stream_max_offset()" not in seek_body:
        return fail("stream_seek_callback() must guard against out-of-range large offsets")
    if "FLAC_STREAM_FSEEK(" not in seek_body:
        return fail("stream_seek_callback() must use FLAC_STREAM_FSEEK macro")
    if "fseek(" in seek_body:
        return fail("stream_seek_callback() must not use plain fseek()")

    if "FLAC_STREAM_FTELL(" not in tell_body:
        return fail("stream_tell_callback() must use FLAC_STREAM_FTELL macro")
    if "ftell(" in tell_body:
        return fail("stream_tell_callback() must not use plain ftell()")
    return 0


def check_apprun_static_contract(repo_root: Path) -> int:
    apprun_path = repo_root / APPIMAGE_ASSET_DIR / "AppRun"
    if not apprun_path.exists():
        return fail(f"Missing AppRun: {apprun_path}")
    apprun = read_text(apprun_path)
    # Explanatory comments legitimately mention things the code must not do
    # (e.g. "no set -e"), so scan code lines only.
    code = "\n".join(line for line in apprun.splitlines()
                     if not line.lstrip().startswith("#"))
    required_snippets = [
        "misrc_gui_integrate",
        "--create-shortcut",
        "MISRC_GUI_NO_INTEGRATION",
        "TryExec=${APPIMAGE}",
        "Icon=misrc",
        "StartupNotify=true",
        "update-desktop-database",
        "gtk-update-icon-cache",
    ]
    for snippet in required_snippets:
        if snippet not in code:
            return fail(f"AppRun shortcut contract is missing snippet: {snippet}")
    forbidden_snippets = {
        "set -e": "desktop integration must never be able to block launching the app",
        ".local/bin": "no ~/.local/bin AppImage symlink side effect",
        "%U": "the GUI takes no file arguments; a dropped file would route into CLI capture mode",
        "X-GNOME-WMClass": "legacy key; StartupWMClass is the contract",
        "--version": "launcher identity is version-independent; do not run the binary to build it",
    }
    for snippet, why in forbidden_snippets.items():
        if snippet in code:
            return fail(f"AppRun contains forbidden snippet {snippet!r}: {why}")

    # The Desktop icon is user-requested only. Earlier builds copied one to
    # ~/Desktop on every launch, so it reappeared after being deleted.
    func_start = apprun.find("misrc_gui_create_desktop_icon() {")
    if func_start < 0:
        return fail("AppRun is missing misrc_gui_create_desktop_icon()")
    func_end = apprun.find("\n}\n", func_start)
    func_body = apprun[func_start:func_end]
    outside = apprun[:func_start] + apprun[func_end:]
    stray = [line for line in outside.splitlines()
             if "MISRC GUI.desktop" in line and not line.lstrip().startswith("#")]
    if stray:
        return fail("AppRun writes 'MISRC GUI.desktop' outside misrc_gui_create_desktop_icon()")
    if "MISRC GUI.desktop" not in func_body:
        return fail("misrc_gui_create_desktop_icon() must be the only writer of the Desktop icon")
    calls = [i for i in range(len(apprun)) if apprun.startswith("misrc_gui_create_desktop_icon", i)]
    call_positions = [i for i in calls if i != func_start]
    if len(call_positions) != 1:
        return fail("misrc_gui_create_desktop_icon must be called exactly once (inside --create-shortcut)")
    branch_start = apprun.find('if [ "${1:-}" = "--create-shortcut" ]; then')
    branch_end = apprun.find("\nfi\n", branch_start)
    if branch_start < 0 or not (branch_start < call_positions[0] < branch_end):
        return fail("The Desktop icon may only be created inside the explicit --create-shortcut branch")
    return 0


def _apprun_sandbox(root: Path, apprun_src: Path, icon_path: Path) -> Tuple[Path, Path]:
    """AppDir with stub binaries that log their invocation. Returns (AppRun, calls log)."""
    appdir = root / "AppDir"
    (appdir / "usr/bin").mkdir(parents=True, exist_ok=True)
    calls = root / "calls.log"
    apprun = appdir / "AppRun"
    apprun.write_text(read_text(apprun_src), encoding="utf-8")
    apprun.chmod(apprun.stat().st_mode | stat.S_IXUSR)
    for exe in ("misrc_gui", "misrc_capture", "misrc_extract"):
        exe_path = appdir / "usr/bin" / exe
        exe_path.write_text(
            "#!/usr/bin/env bash\n"
            "printf '%s RESOURCE_NAME=%s args=[%s]\\n' \"$(basename \"$0\")\" "
            "\"${RESOURCE_NAME:-}\" \"$*\" >> \"${MISRC_TEST_CALLS}\"\n"
            "exit 0\n",
            encoding="utf-8",
        )
        exe_path.chmod(exe_path.stat().st_mode | stat.S_IXUSR)
    icon_dir = appdir / "usr/share/icons/hicolor/512x512/apps"
    icon_dir.mkdir(parents=True, exist_ok=True)
    if icon_path.exists():
        shutil.copy2(icon_path, icon_dir / "misrc.png")
    else:
        (icon_dir / "misrc.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    return apprun, calls


def _apprun_home(root: Path, name: str) -> Path:
    """Fresh HOME with a Desktop folder and a deterministic user-dirs config."""
    home = root / name
    (home / "Desktop").mkdir(parents=True, exist_ok=True)
    (home / ".config").mkdir(parents=True, exist_ok=True)
    (home / ".config/user-dirs.dirs").write_text(
        'XDG_DESKTOP_DIR="$HOME/Desktop"\n', encoding="utf-8")
    return home


def _apprun_run(apprun: Path, calls: Path, home: Path, args: List[str],
                appimage: Optional[Path] = None,
                extra_env: Optional[Dict[str, str]] = None) -> subprocess.CompletedProcess:
    # Environment is built from scratch so nothing can leak in from the real
    # session (XDG_*, APPIMAGE) and xdg-user-dir can never resolve the real Desktop.
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(home),
           "LANG": "C", "MISRC_TEST_CALLS": str(calls)}
    if appimage is not None:
        env["APPIMAGE"] = str(appimage)
    env.update(extra_env or {})
    return subprocess.run(["bash", str(apprun), *args], env=env,
                          capture_output=True, text=True)


def _home_files(home: Path) -> List[str]:
    baseline = {".config/user-dirs.dirs"}
    # By-products of update-desktop-database / gtk-update-icon-cache when those
    # tools exist on the host; benign and not something AppRun writes itself.
    tool_cache_names = {"mimeinfo.cache", "icon-theme.cache"}
    found = []
    for path in sorted(home.rglob("*")):
        if path.is_file() or path.is_symlink():
            rel = path.relative_to(home).as_posix()
            if rel not in baseline and path.name not in tool_cache_names:
                found.append(rel)
    return found


def check_apprun_runtime_behavior(repo_root: Path, icon_path: Path) -> int:
    if not sys.platform.startswith("linux"):
        print("SKIP: AppRun runtime behavior (linux-only)")
        return 0
    if shutil.which("bash") is None:
        print("SKIP: AppRun runtime behavior (bash not available)")
        return 0

    apprun_src = repo_root / APPIMAGE_ASSET_DIR / "AppRun"
    with tempfile.TemporaryDirectory(prefix="misrc_ci_guard_") as temp_root:
        root = Path(temp_root)
        apprun, calls = _apprun_sandbox(root, apprun_src, icon_path)
        try:
            run_checked(["bash", "-n", str(apprun)])
        except subprocess.CalledProcessError as exc:
            return fail(f"AppRun has a shell syntax error: {exc.stderr}")

        # A path with a space and a literal '%' exercises .desktop Exec escaping.
        appimage = root / "MISRC 100% Test Build.AppImage"
        appimage.write_text("fake", encoding="utf-8")
        appimage.chmod(appimage.stat().st_mode | stat.S_IXUSR)

        # 1. Plain GUI launch installs the launcher + icon and nothing else.
        home = _apprun_home(root, "home_plain")
        res = _apprun_run(apprun, calls, home, [], appimage)
        if res.returncode != 0:
            return fail(f"AppRun plain launch failed (rc={res.returncode}): {res.stderr}")
        launcher = home / ".local/share/applications/misrc_gui.desktop"
        icon = home / ".local/share/icons/hicolor/512x512/apps/misrc.png"
        if not launcher.exists() or not icon.exists():
            return fail("AppRun plain launch did not install the launcher and icon")
        text = read_text(launcher)
        for required in (f'Exec="{str(appimage).replace("%", "%%")}"',
                         f"TryExec={appimage}", "Icon=misrc", "Terminal=false",
                         "StartupNotify=true", f"StartupWMClass={APPIMAGE_WM_CLASS}"):
            if required not in text.splitlines():
                return fail(f"Launcher is missing line: {required}\n{text}")
        if "%U" in text or "X-GNOME-WMClass" in text:
            return fail("Launcher must not contain %U or X-GNOME-WMClass")
        if shutil.which("desktop-file-validate"):
            check = subprocess.run(["desktop-file-validate", str(launcher)],
                                   capture_output=True, text=True)
            if check.returncode != 0:
                return fail(f"Generated launcher failed desktop-file-validate: {check.stdout}{check.stderr}")
        unexpected = [f for f in _home_files(home)
                      if f not in (".local/share/applications/misrc_gui.desktop",
                                   ".local/share/icons/hicolor/512x512/apps/misrc.png")]
        if unexpected:
            return fail(f"AppRun plain launch created unexpected files: {unexpected}")
        if any((home / "Desktop").iterdir()):
            return fail("AppRun plain launch must NEVER create a Desktop icon")
        if "misrc_gui RESOURCE_NAME=misrc_gui args=[]" not in read_text(calls):
            return fail("AppRun must exec misrc_gui with RESOURCE_NAME=misrc_gui exported")

        # 2. Idempotent: a second launch must not rewrite anything.
        before = (launcher.stat().st_mtime_ns, icon.stat().st_mtime_ns)
        res = _apprun_run(apprun, calls, home, [], appimage)
        after = (launcher.stat().st_mtime_ns, icon.stat().st_mtime_ns)
        if res.returncode != 0 or before != after:
            return fail("AppRun rewrote an unchanged launcher/icon on a repeat launch")

        # 3. Re-pointing to a different AppImage rewrites Exec (follows the last-run copy).
        other = root / "MISRC Other.AppImage"
        other.write_text("fake", encoding="utf-8")
        _apprun_run(apprun, calls, home, [], other)
        if f'Exec="{other}"' not in read_text(launcher).splitlines():
            return fail("AppRun did not re-point the launcher to the AppImage that ran last")

        # 4. GUI-only flags integrate too (mirrors misrc_gui.c main()).
        for args in (["--debug-view"], ["--debug"], ["--debug-log", "/tmp/x.log"],
                     ["--config", "/tmp/x.json"], ["--auto-connect", "--config", "/tmp/x.json"]):
            fresh = _apprun_home(root, "home_flags_" + "_".join(a.strip("-/.") for a in args))
            _apprun_run(apprun, calls, fresh, args, appimage)
            if not (fresh / ".local/share/applications/misrc_gui.desktop").exists():
                return fail(f"AppRun did not integrate for GUI launch args: {args}")

        # 5. Non-GUI launches must not touch the desktop at all.
        zero_touch = [
            (["capture", "-h"], appimage, None, "misrc_capture"),
            (["extract", "-h"], appimage, None, "misrc_extract"),
            (["--smoke-test"], appimage, None, "misrc_gui"),
            (["--version"], appimage, None, "misrc_gui"),
            (["--help"], appimage, None, "misrc_gui"),
            (["-a", "-r", "x"], appimage, None, "misrc_gui"),
            ([], None, None, "misrc_gui"),
            ([], appimage, {"MISRC_GUI_NO_INTEGRATION": "1"}, "misrc_gui"),
            ([], root / "bad$name.AppImage", None, "misrc_gui"),
            ([], root / 'bad"name.AppImage', None, "misrc_gui"),
        ]
        for idx, (args, image, extra, expected_exe) in enumerate(zero_touch):
            if image is not None and not image.exists():
                image.write_text("fake", encoding="utf-8")
            fresh = _apprun_home(root, f"home_zero_{idx}")
            calls.write_text("", encoding="utf-8")
            res = _apprun_run(apprun, calls, fresh, args, image, extra)
            if res.returncode != 0:
                return fail(f"AppRun {args} failed (rc={res.returncode}): {res.stderr}")
            touched = _home_files(fresh)
            if touched or any((fresh / "Desktop").iterdir()):
                return fail(f"AppRun {args} (extra={extra}) must not touch the desktop, but created: {touched}")
            if not read_text(calls).startswith(expected_exe + " "):
                return fail(f"AppRun {args} dispatched to the wrong binary; calls: {read_text(calls)!r}")

        # 6. Explicit --create-shortcut is the only way to get a Desktop icon,
        #    and it does not start the GUI.
        home = _apprun_home(root, "home_shortcut")
        calls.write_text("", encoding="utf-8")
        res = _apprun_run(apprun, calls, home, ["--create-shortcut"], appimage)
        desktop_icon = home / "Desktop/MISRC GUI.desktop"
        if res.returncode != 0 or not desktop_icon.exists():
            return fail(f"--create-shortcut did not create the Desktop icon (rc={res.returncode}): {res.stderr}")
        if read_text(desktop_icon) != read_text(home / ".local/share/applications/misrc_gui.desktop"):
            return fail("Desktop icon must be a copy of the installed launcher")
        if not os.access(desktop_icon, os.X_OK):
            return fail("Desktop icon must be executable so the file manager will launch it")
        if read_text(calls).strip():
            return fail("--create-shortcut must not start the GUI")
        res = _apprun_run(apprun, calls, _apprun_home(root, "home_shortcut_noimage"),
                          ["--create-shortcut"], None)
        if res.returncode == 0:
            return fail("--create-shortcut without an AppImage file must fail instead of pretending")

        # 7. Regression: a deleted Desktop icon must STAY deleted (it used to be
        #    copied back on every launch).
        desktop_icon.unlink()
        for _ in range(2):
            res = _apprun_run(apprun, calls, home, [], appimage)
            if res.returncode != 0:
                return fail(f"AppRun launch after deleting the Desktop icon failed: {res.stderr}")
        if desktop_icon.exists() or any((home / "Desktop").iterdir()):
            return fail("REGRESSION: AppRun re-created the deleted Desktop icon on launch")
    return 0


def check_native_wayland_contract(repo_root: Path) -> int:
    """The Linux GUI runs natively on Wayland instead of through Xwayland (on
    2026-10-02 wm's Xwayland died mid-finalize and took the GNOME session with
    it). raylib defaults its bundled GLFW to X11 only, so build-deps-unix.sh
    must turn the Wayland backend on, apply the fork's raylib patch, and fold
    both into the deps stamp -- or a warm host never rebuilds raylib. Every
    window is created after gui_ui_prepare_window_platform() (backend choice,
    app_id, logical-size framebuffer), the app_id matches the launcher's file
    name, and the per-frame scale detection never asks Wayland for a window
    position (a GLFW warning per frame)."""
    deps = read_text(repo_root / "scripts/build-deps-unix.sh")
    for snippet, why in (
        ("-DGLFW_BUILD_WAYLAND=ON", "raylib's GLFW is built without its Wayland backend"),
        ("-DGLFW_BUILD_X11=ON", "raylib's GLFW must keep X11 (cs0's Xvfb, MISRC_GUI_PLATFORM=x11)"),
        ('raylib_platform_args=', "the deps stamp ignores the GLFW backend flags"),
        ('raylib_patch=', "the deps stamp ignores the raylib patch"),
        ('apply --whitespace=nowarn "$RAYLIB_PATCH"', "the raylib patch is never applied"),
        ('checkout --force --detach "$RAYLIB_TAG"', "the raylib clone is not reset before patching"),
    ):
        if snippet not in deps:
            return fail(f"build-deps-unix.sh: {why} (missing {snippet!r})")
    if re.search(r"--parallel\s*$", deps, re.MULTILINE):
        return fail("build-deps-unix.sh: an unnumbered `cmake --build --parallel` is an unbounded make -j")

    tag = re.search(r'^RAYLIB_TAG="\$\{RAYLIB_TAG:-([^}]+)\}"', deps, re.MULTILINE)
    if not tag:
        return fail("build-deps-unix.sh: no default RAYLIB_TAG")
    patch_path = repo_root / f"scripts/patches/raylib-{tag.group(1)}-window-class.patch"
    if not patch_path.exists():
        return fail(f"missing {patch_path.relative_to(repo_root)}")
    patch = read_text(patch_path)
    for snippet in ("void GdhSetWindowPlatformHints(", "GLFW_WAYLAND_APP_ID", "GLFW_SCALE_FRAMEBUFFER"):
        if snippet not in patch:
            return fail(f"raylib patch lost {snippet!r}")
    reset = patch.find("glfwDefaultWindowHints();")
    if reset < 0 or patch.find("glfwWindowHintString(GLFW_WAYLAND_APP_ID", reset) < 0:
        return fail("raylib patch must set the app_id AFTER glfwDefaultWindowHints() resets the hints")
    # A Wayland client-side resize gets no configure event, so GLFW never calls
    # raylib's WindowSizeCallback: without this the startup SetWindowSize left
    # the UI drawn at the old size in the bottom-left corner (2026-10-02).
    if "WindowSizeCallback(platform.handle, width, height)" not in patch:
        return fail("raylib patch: SetWindowSize must run WindowSizeCallback itself on Wayland")

    ui_h = strip_c_comments(read_text(repo_root / "misrc_tools/misrc_gui/ui/gui_ui.h"))
    if '#define GUI_WAYLAND_APP_ID "misrc_gui"' not in ui_h:
        return fail('gui_ui.h: GUI_WAYLAND_APP_ID must be "misrc_gui" (the launcher is misrc_gui.desktop)')
    if "misrc_gui.desktop" not in read_text(repo_root / ".github/workflows/selfhosted-deploy.yml"):
        return fail("selfhosted-deploy.yml no longer installs misrc_gui.desktop, which the app_id names")

    ui_c = strip_c_comments(read_text(repo_root / "misrc_tools/misrc_gui/ui/gui_ui.c"))
    for snippet in ('getenv("MISRC_GUI_PLATFORM")', "__attribute__((weak))",
                    "GdhSetWindowPlatformHints(GUI_WAYLAND_APP_ID, 1)",
                    "GdhSetWindowPlatformHints(GUI_WAYLAND_APP_ID, 0)"):
        if snippet not in ui_c:
            return fail(f"gui_ui.c: gui_ui_prepare_window_platform lost {snippet!r}")
    # The main window renders at the output's physical resolution on Wayland
    # (2026-12-06): with an unscaled framebuffer GLFW 3.4 also stops tracking the
    # output scale, so the compositor stretched a 1x buffer and text went soft
    # at 1.25x. The cursor then arrives in logical units and must be scaled.
    try:
        sync = extract_function_body(ui_c, "void gui_ui_sync_input_scale(void)")
    except RuntimeError as exc:
        return fail(f"gui_ui.c: {exc}")
    if "SetMouseScale(" not in sync:
        return fail("gui_ui_sync_input_scale must SetMouseScale: a native-scale Wayland window "
                    "reports the cursor in logical units over a physical framebuffer")
    main_c = strip_c_comments(read_text(repo_root / "misrc_tools/misrc_gui/core/misrc_gui.c"))
    req = main_c.find("gui_ui_request_native_scale();")
    prep_main = main_c.find("gui_ui_prepare_window_platform();")
    if req < 0 or prep_main < 0 or req > prep_main:
        return fail("misrc_gui.c: call gui_ui_request_native_scale() before "
                    "gui_ui_prepare_window_platform() (sharp text on fractional Wayland scales)")
    if "gui_ui_sync_input_scale();" not in main_c:
        return fail("misrc_gui.c: the main loop must call gui_ui_sync_input_scale() every frame")
    preview_c = strip_c_comments(read_text(repo_root / "misrc_tools/misrc_gui/input/gui_preview_v4l2.c"))
    if "gui_ui_request_native_scale" in preview_c:
        return fail("gui_preview_v4l2.c: the preview window keeps the compositor-scaled framebuffer "
                    "(its DrawText overlay is not scaled by the app)")
    try:
        detect = extract_function_body(ui_c, "int gui_ui_detect_display_scale_percent(void)")
    except RuntimeError as exc:
        return fail(f"gui_ui.c: {exc}")
    call = detect.find("GetCurrentMonitor()")
    gate = detect.find("if (!gui_ui_display_is_wayland())")
    if call >= 0 and not (0 <= gate < call):
        return fail("gui_ui_detect_display_scale_percent calls GetCurrentMonitor() on Wayland "
                    "(a failed window-position query and a GLFW warning every frame)")

    for rel in ("misrc_tools/misrc_gui/core/misrc_gui.c", "misrc_tools/misrc_gui/input/gui_preview_v4l2.c"):
        code = strip_c_comments(read_text(repo_root / rel))
        init = code.find("InitWindow(")
        prep = code.rfind("gui_ui_prepare_window_platform();", 0, init) if init >= 0 else -1
        if init < 0 or prep < 0 or "InitWindow(" in code[prep:init]:
            return fail(f"{rel}: InitWindow() must directly follow gui_ui_prepare_window_platform()")
    return 0


def check_wm_class_consistency(gui_c_path: Path, repo_root: Path) -> int:
    """WM_CLASS is what ties a running window back to its launcher. misrc_gui.c
    creates the window under MISRC_WINDOW_CLASS_TITLE, so every .desktop we write --
    the AppImage's (assets/appimage, shared by the release and the local build),
    the one its AppRun installs, and the self-hosted deploy that installs onto
    workflow-master -- must set StartupWMClass to exactly that string, and must
    never decorate it with a build version, or a launcher written by one build
    stops matching the next build's window and the dock loses the app icon."""
    wm_class = read_gui_window_class_name(gui_c_path)
    deploy_workflow_path = repo_root / ".github/workflows/selfhosted-deploy.yml"
    required_by_surface = {
        repo_root / "assets/appimage/misrc_gui.desktop": (
            f"StartupWMClass={wm_class}",
        ),
        repo_root / "assets/appimage/AppRun": (
            f"StartupWMClass={wm_class}",
        ),
        repo_root / "scripts/build-appimage-local.sh": (
            '"$REPO_ROOT/assets/appimage/misrc_gui.desktop"',
        ),
    }
    for path, required in required_by_surface.items():
        if not path.exists():
            return fail(f"WM_CLASS surface is missing: {path}")
        text = read_text(path)
        for snippet in required:
            if snippet not in text:
                return fail(
                    f"{path.name} does not match MISRC_WINDOW_CLASS_TITLE "
                    f'("{wm_class}") in misrc_gui.c: missing {snippet!r}'
                )
        offenders = find_versioned_wm_class(text)
        if offenders:
            return fail(
                f"{path.name} bakes a build version into WM_CLASS, which breaks the "
                f"launcher-to-window match the dock icon depends on: {offenders}"
            )

    # The deploy installs the launcher this machine actually uses, so assert on the
    # .desktop it generates rather than on the file -- the surrounding comments are
    # free to name the shim they warn against.
    if not deploy_workflow_path.exists():
        return fail(f"WM_CLASS surface is missing: {deploy_workflow_path}")
    entry = extract_deploy_desktop_entry(read_text(deploy_workflow_path))
    for key in ("StartupWMClass", "X-GNOME-WMClass"):
        if f"{key}={wm_class}\n" not in entry + "\n":
            return fail(
                f"selfhosted-deploy.yml installs a .desktop whose {key} does not match "
                f'MISRC_WINDOW_CLASS_TITLE ("{wm_class}") in misrc_gui.c'
            )
    offenders = find_versioned_wm_class(entry)
    if offenders:
        return fail(
            f"selfhosted-deploy.yml bakes a build version into WM_CLASS: {offenders}"
        )
    # RESOURCE_NAME was the pre-constant-class shim. It pins only the instance
    # half of WM_CLASS, and only for a process started through the Exec line that sets
    # it, so the dock icon silently depended on which launcher you clicked. The constant
    # class name replaces it -- reintroducing it re-splits the contract.
    if "RESOURCE_NAME" in entry:
        return fail(
            "selfhosted-deploy.yml reintroduces the RESOURCE_NAME WM_CLASS shim in the "
            f'installed .desktop; StartupWMClass="{wm_class}" already matches however '
            "the app is started"
        )

    # The install must also sweep stale MISRC launchers it did not write. One leftover
    # .desktop with a dead versioned StartupWMClass is enough to put a second, generic
    # "MISRC GUI" in the app grid, which looks exactly like the bug the constant class
    # name fixes. The sweep must never delete the entry the workflow just wrote.
    deploy_text = read_text(deploy_workflow_path)
    required_sweep_snippets = [
        'for stale in "$app_dir"/*.desktop; do',
        'if [ "$stale" = "$app_dir/misrc_gui.desktop" ]; then',
        '"MISRC Capture "*|misrc_gui|misrc-gui)',
        'rm -f "$stale"',
    ]
    for snippet in required_sweep_snippets:
        if snippet not in deploy_text:
            return fail(
                "selfhosted-deploy.yml is missing the stale-launcher sweep, so a dead "
                f"versioned .desktop can shadow the installed one: {snippet}"
            )
    return 0


def check_preview_tap_mux_runtime(repo_root: Path) -> int:
    """The preview publishes its frame tap through a SINGLE atomic slot, so a
    second install silently displaces the first -- starting a stream would stop
    the reference recording receiving frames, with nothing reporting it. The mux
    owns that slot and fans out. Compiles the real module against a harness that
    stands in for the capture thread, so the fan-out, the install/remove
    lifecycle and the removal quiescence guarantee are all exercised."""
    if not (sys.platform.startswith("linux") or sys.platform == "darwin"):
        print("SKIP: preview tap mux runtime guard (Linux/macOS only)")
        return 0
    cc = shutil.which("cc")
    if cc is None:
        if os.environ.get("GITHUB_ACTIONS", "").lower() == "true":
            return fail("C compiler 'cc' is required for the preview tap mux runtime guard")
        print("SKIP: preview tap mux runtime guard (cc not available)")
        return 0

    harness_path = repo_root / "misrc_tools/test/preview_tap_mux_harness.c"
    mux_path = repo_root / "misrc_tools/misrc_gui/streaming/gui_preview_tap_mux.c"
    mux_include = repo_root / "misrc_tools/misrc_gui/streaming"

    for required in (harness_path, mux_path):
        if not required.exists():
            return fail(f"Preview tap mux guard source is missing: {required}")

    with tempfile.TemporaryDirectory(prefix="misrc_tap_mux_guard_") as temp_root:
        exe_path = Path(temp_root) / "preview_tap_mux_guard"
        compile_cmd = [
            cc,
            "-std=c11",
            "-Wall",
            "-Wextra",
            "-Werror",
            "-D_POSIX_C_SOURCE=200809L",
            "-D_DEFAULT_SOURCE",
            "-pthread",
            f"-I{mux_include}",
            str(harness_path),
            str(mux_path),
            "-o",
            str(exe_path),
        ]
        built = subprocess.run(compile_cmd, capture_output=True, text=True)
        if built.returncode != 0:
            return fail(f"Preview tap mux harness failed to compile:\n{built.stderr.strip()}")
        ran = subprocess.run([str(exe_path)], capture_output=True, text=True)
        if ran.returncode != 0:
            return fail(
                "Preview tap mux harness failed:\n"
                f"{ran.stdout.strip()}\n{ran.stderr.strip()}"
            )
    return 0


def check_cc_record_argv_runtime(repo_root: Path) -> int:
    """The closed-caption ffmpeg command line, asserted token by token, because
    every way of getting it wrong is silent. The VBI node is EXCLUSIVE, so a
    second -i would mean a second open and an EBUSY that costs the capture its
    captions. -raw_timestamps would unrebase the sidecar from t=0 so it no
    longer lines up with the recording -- and it is exactly what someone
    reaches for when trying to 'fix' the constant one-frame offset. A missing
    -y makes ffmpeg block on its own overwrite question with a record session
    open behind it. An input option that drifted after -i silently becomes an
    output option.

    Compiling gui_cc_record.c standalone -- no raylib, no other project source
    -- is itself part of the contract: that module has no project includes, and
    a guard that had to spawn ffmpeg to inspect a command line could not run in
    CI."""
    if not sys.platform.startswith("linux"):
        print("SKIP: closed-caption argv guard (Linux only)")
        return 0
    cc = shutil.which("cc")
    if cc is None:
        if os.environ.get("GITHUB_ACTIONS", "").lower() == "true":
            return fail("C compiler 'cc' is required for the closed-caption argv guard")
        print("SKIP: closed-caption argv guard (cc not available)")
        return 0

    harness_path = repo_root / "misrc_tools/test/gui_cc_record_argv_harness.c"
    module_path = repo_root / "misrc_tools/misrc_gui/output/gui_cc_record.c"
    module_include = repo_root / "misrc_tools/misrc_gui/output"

    for required in (harness_path, module_path):
        if not required.exists():
            return fail(f"Closed-caption argv guard source is missing: {required}")

    with tempfile.TemporaryDirectory(prefix="misrc_cc_argv_guard_") as temp_root:
        exe_path = Path(temp_root) / "cc_argv_guard"
        compile_cmd = [
            cc,
            "-std=c11",
            "-Wall",
            "-Wextra",
            "-Werror",
            "-D_POSIX_C_SOURCE=200809L",
            "-D_DEFAULT_SOURCE",
            f"-I{module_include}",
            str(harness_path),
            str(module_path),
            "-o",
            str(exe_path),
        ]
        built = subprocess.run(compile_cmd, capture_output=True, text=True)
        if built.returncode != 0:
            return fail(
                "Closed-caption argv harness failed to compile -- if this names a "
                "missing project header, gui_cc_record.c has grown an include it "
                f"must not have:\n{built.stderr.strip()}"
            )
        ran = subprocess.run([str(exe_path)], capture_output=True, text=True)
        if ran.returncode != 0:
            return fail(
                "Closed-caption argv harness failed:\n"
                f"{ran.stdout.strip()}\n{ran.stderr.strip()}"
            )
    return 0


def check_cc_record_ioprio_runtime(repo_root: Path) -> int:
    """The caption recorder's ffmpeg must run one I/O step below the RF writers
    (best-effort level 1), and the thread that spawned it -- the render thread in
    the app -- must keep its own class. Driven with a stand-in ffmpeg script, so
    it needs no capture device and no real ffmpeg."""
    if not sys.platform.startswith("linux"):
        print("SKIP: closed-caption I/O class guard (Linux only)")
        return 0
    cc = shutil.which("cc")
    if cc is None:
        if os.environ.get("GITHUB_ACTIONS", "").lower() == "true":
            return fail("C compiler 'cc' is required for the closed-caption I/O class guard")
        print("SKIP: closed-caption I/O class guard (cc not available)")
        return 0

    harness_path = repo_root / "misrc_tools/test/gui_cc_record_ioprio_harness.c"
    module_path = repo_root / "misrc_tools/misrc_gui/output/gui_cc_record.c"
    module_include = repo_root / "misrc_tools/misrc_gui/output"
    for required in (harness_path, module_path):
        if not required.exists():
            return fail(f"Closed-caption I/O class guard source is missing: {required}")

    with tempfile.TemporaryDirectory(prefix="misrc_cc_ioprio_guard_") as temp_root:
        exe_path = Path(temp_root) / "cc_ioprio_guard"
        compile_cmd = [
            cc,
            "-std=c11",
            "-Wall",
            "-Wextra",
            "-Werror",
            "-D_POSIX_C_SOURCE=200809L",
            "-D_DEFAULT_SOURCE",
            f"-I{module_include}",
            str(harness_path),
            str(module_path),
            "-o",
            str(exe_path),
        ]
        built = subprocess.run(compile_cmd, capture_output=True, text=True)
        if built.returncode != 0:
            return fail(
                "Closed-caption I/O class harness failed to compile -- if this names a "
                "missing project header, gui_cc_record.c has grown an include it "
                f"must not have:\n{built.stderr.strip()}"
            )
        ran = subprocess.run([str(exe_path)], capture_output=True, text=True, timeout=60)
        if ran.returncode != 0:
            return fail(
                "Closed-caption I/O class harness failed:\n"
                f"{ran.stdout.strip()}\n{ran.stderr.strip()}"
            )
    return 0


def check_cc_record_stop_runtime(repo_root: Path) -> int:
    """Stopping a recording with captions must reap the caption ffmpeg on one
    thread only. When the frame loop's poll could reap it as well, finish() was
    left with pid 0 and ran kill(0, SIGTERM), which ended the operator's whole
    desktop session and cut the FLAC files short (2026-12-29). The harness runs in a
    session of its own, so a regression cannot signal this suite's caller."""
    if not sys.platform.startswith("linux"):
        print("SKIP: closed-caption stop guard (Linux only)")
        return 0
    cc = shutil.which("cc")
    if cc is None:
        if os.environ.get("GITHUB_ACTIONS", "").lower() == "true":
            return fail("C compiler 'cc' is required for the closed-caption stop guard")
        print("SKIP: closed-caption stop guard (cc not available)")
        return 0

    harness_path = repo_root / "misrc_tools/test/gui_cc_record_stop_harness.c"
    module_path = repo_root / "misrc_tools/misrc_gui/output/gui_cc_record.c"
    module_include = repo_root / "misrc_tools/misrc_gui/output"
    for required in (harness_path, module_path):
        if not required.exists():
            return fail(f"Closed-caption stop guard source is missing: {required}")

    with tempfile.TemporaryDirectory(prefix="misrc_cc_stop_guard_") as temp_root:
        exe_path = Path(temp_root) / "cc_stop_guard"
        compile_cmd = [
            cc,
            "-std=c11",
            "-Wall",
            "-Wextra",
            "-Werror",
            "-D_POSIX_C_SOURCE=200809L",
            "-D_DEFAULT_SOURCE",
            f"-I{module_include}",
            str(harness_path),
            str(module_path),
            "-pthread",
            "-o",
            str(exe_path),
        ]
        built = subprocess.run(compile_cmd, capture_output=True, text=True)
        if built.returncode != 0:
            return fail(
                "Closed-caption stop harness failed to compile -- if this names a "
                "missing project header, gui_cc_record.c has grown an include it "
                f"must not have:\n{built.stderr.strip()}"
            )
        ran = subprocess.run([str(exe_path)], capture_output=True, text=True, timeout=120)
        if ran.returncode != 0:
            return fail(
                "Closed-caption stop harness failed:\n"
                f"{ran.stdout.strip()}\n{ran.stderr.strip()}"
            )
    return 0


def check_dongle_hold_wiring(repo_root: Path) -> int:
    """em28xx suspends the whole dongle when the last file on ONE of its nodes
    closes, even while the other node streams. A captions check therefore cut
    off the preview, and a capture recorded an empty reference video (2026-12-30).
    Whoever streams holds all of the dongle's nodes: opened before the stream,
    because the first open of a node reprograms the dongle, and closed after it."""
    gui = repo_root / "misrc_tools/misrc_gui"

    def body(source: str, signature: str) -> str:
        start = source.find(signature + "\n{")
        if start < 0:
            start = source.find(signature + " {")
        return source[start:source.find("\n}\n", start)] if start >= 0 else ""

    preview = strip_c_comments(read_text(gui / "input/gui_preview_v4l2.c"))
    record = strip_c_comments(read_text(gui / "output/gui_record_gdh.c"))
    ordered = (
        ("gui_preview_connect", body(preview, "int gui_preview_connect(void)"),
         ("gui_dongle_hold_open(&g.hold", "g.fd = open(dev->path")),
        ("preview_release_device", body(preview, "static void preview_release_device(void)"),
         ("close(g.fd)", "gui_dongle_hold_close(&g.hold)")),
        ("gui_record_gdh_start_children",
         body(record, "static void gui_record_gdh_start_children(gui_app_t *app)"),
         ("gui_dongle_hold_open(&s_cc_hold", "gui_cc_record_start(", "gui_dongle_hold_close(&s_cc_hold)")),
        ("gui_record_gdh_finish_children",
         body(record, "static void gui_record_gdh_finish_children(gui_app_t *app)"),
         ("gui_cc_record_finish()", "gui_dongle_hold_close(&s_cc_hold)")),
    )
    for name, text, steps in ordered:
        if not text:
            return fail(f"dongle hold: {name} not found")
        at = [text.find(step) for step in steps]
        if -1 in at or at != sorted(at):
            return fail(
                f"dongle hold: {name} must run {' then '.join(steps)}, in that order; "
                "otherwise em28xx stops the video when captions close (gui_dongle_hold.h)"
            )
    return 0


def check_dongle_hold_runtime(repo_root: Path) -> int:
    """Which nodes a dongle hold opens, on a fake device tree: every node of the
    same dongle, none of another's, close-on-exec, and all released."""
    if not sys.platform.startswith("linux"):
        print("SKIP: dongle hold guard (Linux only)")
        return 0
    cc = shutil.which("cc")
    if cc is None:
        if os.environ.get("GITHUB_ACTIONS", "").lower() == "true":
            return fail("C compiler 'cc' is required for the dongle hold guard")
        print("SKIP: dongle hold guard (cc not available)")
        return 0

    include = repo_root / "misrc_tools/misrc_gui/input"
    with tempfile.TemporaryDirectory(prefix="misrc_dongle_hold_guard_") as temp_root:
        exe_path = Path(temp_root) / "dongle_hold_guard"
        tree = Path(temp_root) / "tree"
        tree.mkdir()
        built = subprocess.run(
            [cc, "-std=c11", "-Wall", "-Wextra", "-Werror", "-D_POSIX_C_SOURCE=200809L",
             "-D_DEFAULT_SOURCE", f"-I{include}",
             str(repo_root / "misrc_tools/test/gui_dongle_hold_harness.c"),
             str(include / "gui_dongle_hold.c"), "-o", str(exe_path)],
            capture_output=True, text=True)
        if built.returncode != 0:
            return fail(f"Dongle hold harness failed to compile:\n{built.stderr.strip()}")
        ran = subprocess.run([str(exe_path), str(tree)], capture_output=True, text=True, timeout=60)
        if ran.returncode != 0:
            return fail(f"Dongle hold harness failed:\n{ran.stdout.strip()}\n{ran.stderr.strip()}")
    return 0


def check_cc_record_is_subprocess_only(repo_root: Path) -> int:
    """The caption recorder feeds ffmpeg nothing -- ffmpeg opens the exclusive
    VBI node itself -- so it has no ring, no thread, no preview tap and no
    buffer-manager hook. That is the whole reason captions cannot stall the
    capture thread or the RF writers, and it is a property that would be lost
    quietly: someone adding a drain thread or a tap 'for symmetry' with
    gui_video_record.c would reintroduce exactly the coupling this design
    avoids.

    Also asserts the module includes nothing from the rest of the project. That
    is what lets the argv guard compile it standalone, and it is the invariant
    that rots first -- one convenience include and the guard stops building."""
    rel = "misrc_tools/misrc_gui/output/gui_cc_record.c"
    code = strip_c_comments(read_text(repo_root / rel))
    for banned, why in (
        ("pthread_create", "a thread"),
        ("preview_tap_t", "a preview tap"),
        ("gui_preview_mux_add", "a preview tap"),
        ("gui_preview_hold_acquire", "a preview hold"),
        ("bufmgr_", "a buffer-manager hook"),
        ("BUF_RECORD", "a record ringbuffer"),
        ("socketpair", "a socket transport"),
        ("eventfd", "an eventfd"),
    ):
        if banned in code:
            return fail(
                f"gui_cc_record.c references {banned}: it has grown {why}. The caption "
                "child opens its own device; nothing is fed to it, and nothing in this "
                "module may be able to block the capture path."
            )
    includes = re.findall(r'#include\s+"([^"]+)"', code)
    stray = [i for i in includes if i != "gui_cc_record.h"]
    if stray:
        return fail(
            f"gui_cc_record.c includes {stray} from the project. It must include only its "
            "own header, or the standalone argv guard can no longer compile it."
        )
    return 0


def check_cc_record_probes_never_assumes(repo_root: Path) -> int:
    """v4l2vbi is not a stock ffmpeg input device. A rebuild without it makes
    the device vanish with no other symptom, so its presence is probed and
    never assumed -- and specifically NOT probed with `ffmpeg -h demuxer=...`,
    which exits 0 even for a format that does not exist and would therefore arm
    the toggle on every host where the device is absent.

    The UI render window and the record preflight must both consult the probe:
    the first so the toggle cannot be armed into a state that would refuse a
    recording, the second so a stale OK cannot start one."""
    rel = "misrc_tools/misrc_gui/output/gui_cc_record.c"
    code = strip_c_comments(read_text(repo_root / rel))
    if "-devices" not in code:
        return fail("gui_cc_record.c never interrogates ffmpeg -devices")
    if '" v4l2vbi "' not in code:
        return fail(
            'gui_cc_record.c must match " v4l2vbi " with its surrounding spaces, or a '
            "future v4l2vbi_something would satisfy the probe"
        )
    if "-h demuxer=" in code:
        return fail(
            "gui_cc_record.c probes with `-h demuxer=`, which exits 0 for formats that do "
            "not exist; use -devices"
        )
    if "install.sh" in code:
        return fail(
            "gui_cc_record.c references install.sh, a path that exists on no other "
            "machine; this module is upstream-bound and must probe ffmpeg directly"
        )
    # The captions toggle lives in the USB Reference Video dialog now.
    ui = strip_c_comments(read_text(repo_root / "misrc_tools/misrc_gui/ui/gui_usbref_settings.c"))
    if "gui_cc_record_probe()" not in ui:
        return fail("gui_usbref_settings.c never calls gui_cc_record_probe(); "
                    "the toggle cannot grey out")
    rec = strip_c_comments(read_record_c(repo_root))
    if "gui_cc_record_probe()" not in rec:
        return fail("gui_record.c never probes before starting captions")
    return 0


def check_cc_preflight_refuses_before_files(repo_root: Path) -> int:
    """Both optional output streams are preflighted before any output file is
    opened, so a refusal leaves nothing to unwind -- no file, no writer thread,
    no session log, no child. Since the v1.2.8 sync the preflight lives in
    gui_record_gdh.c (gui_record_gdh_preflight) and upstream's
    gui_record_start_confirmed calls it before `s_recording_app = app`, ahead
    of every file open."""
    out = repo_root / "misrc_tools/misrc_gui/output"
    rec = strip_c_comments(read_text(out / "gui_record.c"))
    gdh = strip_c_comments(read_text(out / "gui_record_gdh.c"))
    # The definition, not the forward declaration (the first match).
    m = re.search(r"static int gui_record_start_confirmed\(gui_app_t \*app,[^;{]*\{", rec)
    if not m:
        return fail("gui_record_start_confirmed not found")
    body = rec[m.start():]
    pre = body.find("gui_record_gdh_preflight(")
    if pre < 0:
        return fail("gui_record_start_confirmed never calls gui_record_gdh_preflight")
    first_open = min([x for x in (body.find("file_open_utf8("), body.find("s_recording_app = app;"))
                      if x >= 0] or [len(body)])
    if pre > first_open:
        return fail("gui_record_gdh_preflight runs AFTER an output file opens (or after "
                    "s_recording_app is set), so a refusal would have to unwind a live file")
    fn = gdh.find("static bool gui_record_gdh_preflight(")
    if fn < 0:
        return fail("gui_record_gdh_preflight not found in gui_record_gdh.c")
    pbody = gdh[fn:gdh.find("\n}\n", fn)]
    for field, what in (
        ("settings.usbref_cc_enabled", "closed captions"),
        ("settings.video_record_enabled", "reference video"),
    ):
        if field not in pbody:
            return fail(f"gui_record_gdh_preflight never preflights {what}")
    if "return false;" not in pbody:
        return fail("gui_record_gdh_preflight can no longer refuse a start")
    return 0

def check_cc_sidecar_in_overwrite_set(repo_root: Path) -> int:
    """Every output the recorder will write must be in the overwrite prompt's
    stat() set and named in its message. An output missing from it is an output
    silently clobbered -- which happened to the reference video once already,
    and the prompt still said 'the following files will be overwritten' while
    listing only the RF channels."""
    code = strip_c_comments(read_record_c(repo_root))
    start = code.find("int gui_record_start(gui_app_t *app)")
    if start < 0:
        return fail("gui_record_start not found")
    body = code[start:start + 12000]
    # Since upstream v1.2.6 the overwrite set is gui_record_check_output_paths:
    # parallel names/enabled/labels arrays, one entry per output, each stat()ed
    # and named in the prompt's details. The fork's two outputs ride in it.
    if "gui_record_check_output_paths(app, &existing_count, details" not in body:
        return fail("gui_record_start no longer runs gui_record_check_output_paths for the overwrite prompt")
    # 1200: upstream v1.2.7 put a headless-server refusal at the top of this
    # block, ahead of the prompt text.
    if "details" not in body[body.find("existing_count && !app->settings.overwrite_files"):][:1200]:
        return fail("the overwrite prompt no longer prints the per-file details it would replace")
    at = code.find("static bool gui_record_check_output_paths(")
    end = code.find("\n}", at)
    if at < 0 or end < 0:
        return fail("gui_record_check_output_paths not found in gui_record.c")
    check = " ".join(code[at:end].split())
    # Since the v1.2.8 sync the fork's two outputs ride in upstream's arrays as
    # extra slots: gui_record_gdh_extra_outputs fills them and the stat() loop
    # walks GUI_RECORD_CHECKED_OUTPUT_COUNT, not upstream's RF + audio count.
    if "gui_record_gdh_extra_outputs(" not in check:
        return fail("gui_record_check_output_paths no longer adds the fork's Video and Captions "
                    "outputs (gui_record_gdh_extra_outputs is not called)")
    if "i < GUI_RECORD_CHECKED_OUTPUT_COUNT" not in check or "all_names[i]" not in check:
        return fail("gui_record_check_output_paths stat()s only upstream's outputs; its loop must "
                    "walk GUI_RECORD_CHECKED_OUTPUT_COUNT over all_names/all_enabled")
    if "GUI_RECORD_CHECKED_OUTPUT_COUNT = GUI_RECORD_OUTPUT_COUNT + GUI_RECORD_GDH_EXTRA_OUTPUTS" not in " ".join(code.split()):
        return fail("GUI_RECORD_CHECKED_OUTPUT_COUNT no longer counts the fork's extra outputs")
    gx = code.find("static void gui_record_gdh_extra_outputs(")
    if gx < 0:
        return fail("gui_record_gdh_extra_outputs not found in gui_record_gdh.c")
    extra = " ".join(code[gx:code.find("\n}", gx)].split())
    for name, enable, label, what in (
        ("app->settings.usbref_cc_filename", "app->settings.usbref_cc_enabled", '"Captions"', "caption sidecar"),
        ("app->settings.video_filename", "app->settings.video_record_enabled", '"Video"', "reference video"),
    ):
        if name not in extra or enable not in extra:
            return fail(f"gui_record_check_output_paths does not stat() the {what} (its name or enable is missing)")
        if label not in extra:
            return fail(f"the overwrite prompt does not name the {what} it would replace")
    # A new recording must not reuse a file the previous one is still writing:
    # upstream refuses any start while a finalize runs, and the caption child is
    # finished inside that finalize (gui_record_gdh_finish_children).
    if "s_finalize_thread_running" not in body[:body.find("gui_record_check_output_paths(app, &existing_count")]:
        return fail("gui_record_start no longer refuses a start while the previous recording "
                    "finalizes, so a new recording could reuse its caption file")
    return 0


def check_record_start_refuses_while_finalizing(repo_root: Path) -> int:
    """No new recording while the previous one finalizes, as upstream does.
    The fork once allowed a start once the writers drained, which turned the
    orange "Finalize" button into a Record button: on 2026-10-02 a click meant
    to wait for finalize went down that path seconds before wm's Xwayland died
    and took the unfinished capture with it. Every start path ends in
    gui_record_start, so the refusal must sit there, before any output path is
    built, and the button must not read as an action while it holds."""
    code = strip_c_comments(read_record_c(repo_root))
    try:
        body = extract_function_body(code, "int gui_record_start(gui_app_t *app)")
    except RuntimeError as exc:
        return fail(f"gui_record.c: {exc}")
    # The fork's own gate was `if (gui_record_is_finalizing())`; upstream (v1.2.8)
    # reaps a finished finalize first and then tests the two flags that
    # gui_record_is_finalizing() itself reads. Either shape is the refusal.
    gate = body.find("if (gui_record_is_finalizing())")
    if gate < 0:
        gate = body.find("if (atomic_load(&s_record_stop_finalizing) || atomic_load(&s_finalize_thread_running))")
        if gate >= 0 and "return RECORD_ERROR;" not in body[gate:gate + 200]:
            gate = -1
    if gate < 0:
        return fail("gui_record_start does not refuse while gui_record_is_finalizing() "
                    "(or while s_record_stop_finalizing / s_finalize_thread_running hold)")
    for later in ("gui_record_apply_auto_names(app)", "settings.output_filename_a", "gui_record_start_confirmed(app)"):
        at = body.find(later)
        if 0 <= at < gate:
            return fail(f"gui_record_start reaches {later} before the finalize refusal")
    if "->drained" in body:
        return fail("gui_record_start gates on drained again: a start during finalize's metadata tail is back")
    ui = strip_c_comments(read_text(repo_root / "misrc_tools/misrc_gui/ui/gui_ui.c"))
    render_pos = ui.find('CLAY(CLAY_ID("RecordButton")')
    window = ui[max(0, render_pos - 2600):render_pos]
    if '"Finalize"' in window or '"Fin"' in window:
        return fail('gui_ui.c: the Record button says "Finalize" again, which reads as an action')
    return 0


def check_cc_settings_have_defaults_and_rows(repo_root: Path) -> int:
    """A settings field with a default and no table row, or a row and no
    default, is silent: it appears to work until the file is reloaded and is
    then quietly the default again. The generic coverage guard catches a
    missing row; this names the caption fields so a half-added setting cannot
    hide behind a passing suite."""
    header = read_text(repo_root / "misrc_tools/misrc_gui/core/gui_settings.h")
    table = read_text(repo_root / "misrc_tools/misrc_gui/core/gui_settings_table.c")
    for field, key in (
        ("usbref_cc_enabled", "usbref_cc_enabled"),
        ("usbref_cc_filename", "usbref_cc_filename"),
        ("usbref_cc_tag", "usbref_cc_tag"),
        ("usbref_cc_vbi_device", "usbref_cc_vbi_device"),
    ):
        if field not in header:
            return fail(f"gui_settings.h has no {field}")
        if f'"{key}"' not in table:
            return fail(f"gui_settings_table.c has no row for {key}")
        if f"settings->{field}" not in table:
            return fail(f"gui_settings_init_defaults never sets {field}")
    # Both auto-namers derive the caption name, and each has a tagged and an
    # untagged branch. Requiring merely "an .scc appears somewhere" would let one
    # branch drift to another extension unnoticed -- so check EVERY occurrence,
    # and that both branches are present in both files. The muxer writes
    # Scenarist SCC; a name with any other extension is a lie about the content.
    rec = read_record_c(repo_root)
    for rel, text, fn in (
        ("gui_settings_table.c", table, "gui_settings_refresh_auto_names"),
        ("gui_record.c", rec, "gui_record_apply_auto_names"),
    ):
        exts = re.findall(r"_captions\.(\w+)", text)
        if len(exts) < 2:
            return fail(
                f"{rel}: {fn} has {len(exts)} caption-name branch(es), expected 2 "
                "(tagged and untagged)"
            )
        wrong = sorted({e for e in exts if e != "scc"})
        if wrong:
            return fail(
                f"{rel}: {fn} derives a caption filename ending in {wrong}, but the "
                "muxer writes Scenarist SCC"
            )
    return 0


def check_mediamtx_config_runtime(repo_root: Path) -> int:
    """The generated mediamtx.yml stays on its own ports and claims nothing it
    does not serve. Two ways to break it, both silent -- drift off mediamtx
    canonical + 100 onto a stock mediamtx's ports, or forget to disable a
    listener, since mediamtx defaults rtmp/srt/moq to ON and would quietly claim
    1935/8890/8892. Renders the config for both bind modes and asserts neither."""
    if not (sys.platform.startswith("linux") or sys.platform == "darwin"):
        print("SKIP: mediamtx config runtime guard (Linux/macOS only)")
        return 0
    cc = shutil.which("cc")
    if cc is None:
        if os.environ.get("GITHUB_ACTIONS", "").lower() == "true":
            return fail("C compiler 'cc' is required for the mediamtx config runtime guard")
        print("SKIP: mediamtx config runtime guard (cc not available)")
        return 0

    harness_path = repo_root / "misrc_tools/test/mediamtx_config_harness.c"
    module_path = repo_root / "misrc_tools/misrc_gui/streaming/gui_mediamtx.c"
    include_dir = repo_root / "misrc_tools/misrc_gui/streaming"

    for required in (harness_path, module_path):
        if not required.exists():
            return fail(f"mediamtx config guard source is missing: {required}")

    with tempfile.TemporaryDirectory(prefix="misrc_mediamtx_guard_") as temp_root:
        exe_path = Path(temp_root) / "mediamtx_config_guard"
        compile_cmd = [
            cc,
            "-std=c11",
            "-Wall",
            "-Wextra",
            "-Werror",
            "-D_POSIX_C_SOURCE=200809L",
            "-D_DEFAULT_SOURCE",
            f"-I{include_dir}",
            str(harness_path),
            str(module_path),
            "-o",
            str(exe_path),
        ]
        # Same reason as the record-ringbuffer harness: a bare _POSIX_C_SOURCE
        # hides INADDR_LOOPBACK (and the rest of the BSD extensions) on macOS,
        # so the module compiles in the real build -- meson adds this on darwin
        # -- but not in this standalone harness.
        if sys.platform == "darwin":
            compile_cmd.insert(3, "-D_DARWIN_C_SOURCE")
        built = subprocess.run(compile_cmd, capture_output=True, text=True)
        if built.returncode != 0:
            return fail(f"mediamtx config harness failed to compile:\n{built.stderr.strip()}")
        ran = subprocess.run([str(exe_path)], capture_output=True, text=True)
        if ran.returncode != 0:
            return fail(
                "mediamtx config harness failed:\n"
                f"{ran.stdout.strip()}\n{ran.stderr.strip()}"
            )

        # The harness matches substrings, which cannot tell a valid YAML document
        # from an invalid one. An unquoted "::1" in a flow sequence passed every
        # strstr assertion while making the whole config unparseable -- mediamtx
        # would have refused to start and the stream would simply never come up.
        # So the rendered config is handed to a real parser, and the fields that
        # carry the security contract are read back as data rather than as text.
        try:
            import yaml  # noqa: PLC0415
        except ImportError:
            print("SKIP: mediamtx config YAML validation (PyYAML not installed)")
            return 0

        for mode, args in (("loopback", ["--dump"]), ("lan", ["--dump", "lan"])):
            dumped = subprocess.run([str(exe_path)] + args, capture_output=True, text=True)
            if dumped.returncode != 0:
                return fail(f"mediamtx config harness could not dump the {mode} config")
            try:
                doc = yaml.safe_load(dumped.stdout)
            except yaml.YAMLError as exc:
                return fail(
                    f"the generated mediamtx config is not valid YAML in {mode} mode, "
                    f"so mediamtx would refuse to load it:\n{exc}"
                )
            if not isinstance(doc, dict):
                return fail(f"the generated {mode} config did not parse to a mapping")

            users = doc.get("authInternalUsers")
            if not isinstance(users, list) or not users:
                return fail(f"{mode}: no authInternalUsers block; mediamtx would fall "
                            "back to its default of anyone may publish and read")

            publishers = [u for u in users
                          if any(p.get("action") == "publish"
                                 for p in (u.get("permissions") or []))]
            if len(publishers) != 1:
                return fail(f"{mode}: expected exactly one entry granting publish, "
                            f"found {len(publishers)}")
            ips = publishers[0].get("ips")
            if sorted(ips or []) != ["127.0.0.1", "::1"]:
                return fail(
                    f"{mode}: publish is granted to ips={ips!r}. It must be loopback "
                    "only -- anything wider lets a machine on the network displace "
                    "the publisher and put its own video in front of the operator."
                )

            # The metrics principal, like the publisher, is loopback-only. The
            # endpoint is already bound to 127.0.0.1 so this is defence in depth
            # -- but a widened allow-list is exactly the kind of edit that looks
            # harmless and removes the second layer.
            metric_users = [u for u in users
                            if any(p.get("action") == "metrics"
                                   for p in (u.get("permissions") or []))]
            if len(metric_users) != 1:
                return fail(f"{mode}: expected exactly one entry granting metrics, "
                            f"found {len(metric_users)}")
            mips = metric_users[0].get("ips")
            if sorted(mips or []) != ["127.0.0.1", "::1"]:
                return fail(
                    f"{mode}: metrics is granted to ips={mips!r}; it must be loopback "
                    "only, the same as publishing"
                )

            path_cfg = (doc.get("paths") or {}).get("misrc-preview") or {}
            if path_cfg.get("overridePublisher") is not False:
                return fail(f"{mode}: overridePublisher is "
                            f"{path_cfg.get('overridePublisher')!r}, must be no")
            if path_cfg.get("maxReaders") in (None, 0):
                return fail(f"{mode}: maxReaders is {path_cfg.get('maxReaders')!r}; "
                            "mediamtx reads 0 as unlimited")
            for endpoint in ("api", "pprof", "playback"):
                if doc.get(endpoint) is not False:
                    return fail(f"{mode}: {endpoint} is {doc.get(endpoint)!r}, must be "
                                "explicitly no rather than left to a default")
            # metrics is served on purpose -- it is the only source of the real
            # published bitrate -- but it must never follow the bind mode.
            if doc.get("metrics") is not True:
                return fail(f"{mode}: metrics is {doc.get('metrics')!r}; the panel "
                            "reads the stream bitrate from it")
            addr = doc.get("metricsAddress") or ""
            if not str(addr).startswith("127.0.0.1:"):
                return fail(
                    f"{mode}: metricsAddress is {addr!r}. It must be loopback in BOTH "
                    "modes -- on a LAN interface it would hand anyone who asked the "
                    "session addresses and traffic volumes of a customer's tape."
                )
    return 0


def check_alsa_device_resolution(repo_root: Path) -> int:
    """The stream's audio must come from the SAME physical device as its picture,
    or A/V sync stops being free. On this host the CXADC clock-gen -- the RF audio
    path, on a different clock -- sits one USB port away on the same controller,
    so anything coarser than a full bus-address match streams the wrong audio.
    Card indices are never used: they move across reboots and replugs."""
    if not (sys.platform.startswith("linux") or sys.platform == "darwin"):
        print("SKIP: alsa device resolution guard (Linux/macOS only)")
        return 0
    cc = shutil.which("cc")
    if cc is None:
        if os.environ.get("GITHUB_ACTIONS", "").lower() == "true":
            return fail("C compiler 'cc' is required for the alsa device resolution guard")
        print("SKIP: alsa device resolution guard (cc not available)")
        return 0

    harness_path = repo_root / "misrc_tools/test/alsa_device_resolve_harness.c"
    module_path = repo_root / "misrc_tools/misrc_gui/streaming/gui_alsa_device.c"
    include_dir = repo_root / "misrc_tools/misrc_gui/streaming"

    for required in (harness_path, module_path):
        if not required.exists():
            return fail(f"alsa device guard source is missing: {required}")

    with tempfile.TemporaryDirectory(prefix="misrc_alsa_guard_") as temp_root:
        exe_path = Path(temp_root) / "alsa_device_guard"
        compile_cmd = [
            cc, "-std=c11", "-Wall", "-Wextra", "-Werror",
            "-D_POSIX_C_SOURCE=200809L", "-D_DEFAULT_SOURCE",
            f"-I{include_dir}", str(harness_path), str(module_path), "-o", str(exe_path),
        ]
        built = subprocess.run(compile_cmd, capture_output=True, text=True)
        if built.returncode != 0:
            return fail(f"alsa device harness failed to compile:\n{built.stderr.strip()}")
        ran = subprocess.run([str(exe_path)], capture_output=True, text=True)
        if ran.returncode != 0:
            return fail(f"alsa device harness failed:\n{ran.stdout.strip()}\n{ran.stderr.strip()}")
    return 0


def check_usbref_encode_options(repo_root: Path) -> int:
    """How the reference MKV is encoded is a set of settings (fork-only), set in
    the USB Reference Video dialog's Recording codec window, not argv literals.

    The defaults matter: H.264 is 4:2:0 High profile because as High 4:2:2 it
    played as audio over an empty window in VLC on wm (2026-11-17) -- no common
    GPU decodes H.264 4:2:2 and VLC 3.0 uses VDPAU anyway. FFV1 defaults to the
    dongle's full 4:2:2. A 4:2:0 conversion halves the chroma per field on an
    interlaced source (scale=interl=1). Each option is a settings row (its
    automation trigger).

    An interlaced recording must also SAY so: until 2026-12-30 the setting
    reached only the chroma filter, every reference video was coded and marked
    progressive, and no player deinterlaced it. libx264 needs -flags
    +ildct+ilme, and the frames need setfield (raw video carries no field
    information)."""
    rec = repo_root / "misrc_tools/misrc_gui/output/gui_video_record.c"
    hdr = repo_root / "misrc_tools/misrc_gui/output/gui_video_record.h"
    table = repo_root / "misrc_tools/misrc_gui/core/gui_settings_table.c"
    for f in (rec, hdr, table):
        if not f.exists():
            return fail(f"{f.relative_to(repo_root)} is missing")
    hdr_text = read_text(hdr)
    for macro, want in (("VIDEO_H264_CHROMA_DEFAULT", "420"), ("VIDEO_FFV1_CHROMA_DEFAULT", "422"),
                        ("VIDEO_H264_CRF_DEFAULT", "18"), ("VIDEO_H264_PRESET_DEFAULT", '"veryfast"'),
                        ("VIDEO_H264_KEYINT_DEFAULT", "25")):
        m = re.search(r"#define\s+" + macro + r"\s+(\S+)", hdr_text)
        if not m or m.group(1) != want:
            return fail(f"gui_video_record.h: {macro} must stay {want} "
                        "(H.264 4:2:0 plays with hardware decoding; FFV1 keeps the full chroma)")
    table_text = read_text(table)
    for key, macro in (("usbref_h264_chroma", "GS_IH"), ("usbref_ffv1_chroma", "GS_IH"),
                       ("usbref_h264_crf", "GS_IH"), ("usbref_h264_preset", "GS_SH"),
                       ("usbref_h264_keyint", "GS_IH"), ("usbref_interlace", "GS_IH")):
        if not re.search(macro + r'\s*\(\s*"' + key + '"', table_text):
            return fail(f"{key} has no clamping {macro} settings row (it is the automation trigger)")
    code = strip_c_comments(read_text(rec))
    body = func_body_from(code, "static void vr_build_argv(")
    if not body:
        return fail("vr_build_argv not found in gui_video_record.c")
    for needle, why in (
        ('scale=interl=1,format=yuv420p', "per-field 4:2:0 chroma for an interlaced source"),
        ('"high422"', "-profile:v high422 for H.264 4:2:2"),
        ('"high"', "-profile:v high for H.264 4:2:0"),
        ('"-profile:v"', "so x264 refuses rather than writes another profile"),
        ('enc->crf', "the CRF comes from the options"),
        ('enc->preset', "the preset comes from the options"),
        ('enc->keyint', "the keyframe interval comes from the options"),
        ('enc->chroma', "the chroma comes from the options"),
        ('vr_encode_interlaced(enc)', "the interlace option decides per-field chroma and marking"),
        ('"+ildct+ilme"', "interlaced H.264 coding; without it the stream says progressive"),
        ('format=yuv420p,setfield=tff', "4:2:0 frames marked interlaced, top field first"),
        ('"setfield=tff"', "4:2:2 frames marked interlaced too"),
    ):
        if needle not in body:
            return fail(f"vr_build_argv lost {needle}: {why}")
    for literal in ('"veryfast"', '"18"', '"25"'):
        if literal in body:
            return fail(f"vr_build_argv hard-codes {literal} again; it must come from the encode options")
    return 0


def check_usbref_audio_level_probe(repo_root: Path) -> int:
    """The dialog's live audio level (fork-only). The GUI process runs the RF
    capture and never opens ALSA, so the level comes from an ffmpeg child that
    gui_audio_level.c reads through a pipe. Three things must hold:

      - the module has no ALSA call (no snd_pcm_open, no alsa/asoundlib.h);
      - the dialog starts the probe only while no recording and no RTSP stream
        holds the card (a second opener costs the dongle's 341 ms dsnoop buffer
        headroom, the xruns the recorder's -tune zerolatency note records);
      - the meter sits in FIXED-size boxes, because a readout that changed width
        would resize the centre-attached dialog."""
    mod = repo_root / "misrc_tools/misrc_gui/streaming/gui_audio_level.c"
    ui = repo_root / "misrc_tools/misrc_gui/ui/gui_usbref_settings.c"
    for f in (mod, ui):
        if not f.is_file():
            return fail(f"{f.relative_to(repo_root)} is missing")
    m = read_text(mod)
    for banned in ("snd_pcm_open", "alsa/asoundlib.h", "snd_pcm_"):
        if banned in m:
            return fail(f"gui_audio_level.c uses {banned}: the level must come from an ffmpeg "
                        "child, never ALSA in the GUI process")
    # The device name is a setting a net peer can write and it becomes an ffmpeg
    # argument. A "lavfi:" device is a filter graph that can read local files,
    # so only the headless test entry may select one; the public entry point
    # must validate the name as an ALSA PCM.
    if "gui_audio_level_want(const char *device) { level_want(device, false); }" not in m:
        return fail("gui_audio_level_want no longer passes test_source=false: a setting could "
                    "select an ffmpeg lavfi graph")
    if "!gui_audio_level_device_ok(L.device)" not in m:
        return fail("gui_audio_level.c no longer validates the device name as an ALSA PCM "
                    "before starting ffmpeg")
    if m.count("test_source") < 4 or "L.device + 6" in m:
        return fail("gui_audio_level.c: the lavfi test source is no longer confined to "
                    "gui_audio_level_test_main")
    u = read_text(ui)
    want = u.find("gui_audio_level_want(")
    if want < 0:
        return fail("gui_usbref_settings.c no longer drives the audio level probe")
    gate = u.rfind("lv_busy", 0, u.find("gui_audio_level_want((", 0) + 1) if "gui_audio_level_want((" in u else -1
    if gate < 0 or "gui_video_record_get_status().running" not in u or "lv_rs.running" not in u:
        return fail("gui_usbref_settings.c starts the audio level probe without checking that "
                    "the reference recording and the RTSP stream are idle")
    for box in ("UsbRefLevelBar", "UsbRefLevelText"):
        i = u.find(f'CLAY_ID("{box}")')
        if i < 0 or "CLAY_SIZING_FIXED" not in u[i:i + 160]:
            return fail(f"{box} is not a fixed-size box: a live readout would resize the dialog")
    return 0


def check_usbref_audio_contract(repo_root: Path) -> int:
    """The dongle's audio in the reference MKV (fork-only). Its A/V sync rests
    on a handful of ffmpeg arguments that each look optional and are not:

      -copyts            without it every input is shifted to its own zero and
                         the audio/video offset is thrown away;
      -itsoffset         puts the ALSA (CLOCK_REALTIME) stamps on the spawn
                         instant, which is also video slot 0;
      aresample=async    keeps the sample count on those stamps; without it a
                         player clocks the audio by the dongle's crystal;
      -fps_mode passthrough  the writer is the only frame repeat/skip;
      -shortest          the ALSA input never ends by itself;
      -tune zerolatency  ffmpeg pauses an input running >= 100 ms ahead of the
                         slowest stream; x264's lookahead outran that plus the
                         341 ms dsnoop buffer (ALSA xruns, measured);
      -probesize         probing the raw video starved the ALSA input.

    Audio must stay in the ffmpeg child: no ALSA calls in the GUI process, which
    runs the RF capture. Frames reach the timeline by their kernel timestamps."""
    rec = repo_root / "misrc_tools/misrc_gui/output/gui_video_record.c"
    tap = repo_root / "misrc_tools/misrc_gui/input/gui_preview_tap.h"
    pv = repo_root / "misrc_tools/misrc_gui/input/gui_preview_v4l2.c"
    table = repo_root / "misrc_tools/misrc_gui/core/gui_settings_table.c"
    for f in (rec, tap, pv, table):
        if not f.exists():
            return fail(f"{f.relative_to(repo_root)} is missing")
    code = strip_c_comments(read_text(rec))
    for banned in ("snd_pcm_open", "<alsa/asoundlib.h>"):
        if banned in code:
            return fail(f"gui_video_record.c uses ALSA in-process ({banned}); the dongle's "
                        "audio must be opened by the ffmpeg child")
    body = func_body_from(code, "static void vr_build_argv(")
    if not body:
        return fail("vr_build_argv not found in gui_video_record.c")
    for needle, why in (
        ('"-copyts"', "keeps the A/V offset"),
        ('"-itsoffset"', "puts the ALSA stamps on the shared origin"),
        ('aresample=async=', "keeps the audio sample count on its arrival stamps"),
        ('first_pts=0', "pads the audio to the origin"),
        ('"-fps_mode"', "with passthrough, the writer is the only frame repeat/skip"),
        ('"passthrough"', "the writer is the only frame repeat/skip"),
        ('"-shortest"', "ends the ALSA input with the video"),
        ('"zerolatency"', "keeps x264 inside ffmpeg's 100 ms scheduling tolerance"),
        ('"-probesize"', "stops the raw-video probe from starving the ALSA input"),
        ('"-c:a"', "the FLAC track"),
    ):
        if needle not in body:
            return fail(f"vr_build_argv lost {needle}: it {why}")
    if "vr_timeline_place(" not in code:
        return fail("gui_video_record.c no longer places frames with vr_timeline_place()")
    tap_code = strip_c_comments(read_text(tap))
    if not re.search(r"preview_tap_fn\)\([^)]*uint64_t\s+ts_ns", tap_code):
        return fail("preview_tap_fn no longer carries the frame's start timestamp (ts_ns)")
    pv_code = strip_c_comments(read_text(pv))
    if "V4L2_BUF_FLAG_TSTAMP_SRC_SOE" not in pv_code or "V4L2_BUF_FLAG_TIMESTAMP_MONOTONIC" not in pv_code:
        return fail("gui_preview_v4l2.c no longer honours the driver's timestamp flags "
                    "(monotonic, start vs end of frame)")
    if not re.search(r'GS_B\s*\(\s*"usbref_audio_enabled"', read_text(table)):
        return fail("usbref_audio_enabled has no settings table row (it is the automation trigger)")
    return 0


def check_alsa_never_stores_a_card_index(repo_root: Path) -> int:
    """A stored hw:N,0 breaks intermittently across reboots and replugs, pointing
    at whatever card inherited the number. Resolution is by USB bus address, and
    the emitted device name must always be name-based: dsnoop:CARD=<name>, with
    the format and rate pinned (a second dsnoop client copies the first opener's
    parameters unchecked), so the stream and the recording can share it."""
    module = read_text(repo_root / "misrc_tools/misrc_gui/streaming/gui_alsa_device.c")
    code = strip_c_comments(module)
    if "dsnoop:CARD=%s,DEV=0,FORMAT=S16_LE,RATE=48000" not in code:
        return fail("gui_alsa_device.c no longer emits a name-based, pinned "
                    "dsnoop:CARD=<id>,DEV=0,FORMAT=S16_LE,RATE=48000 device")
    for banned in ('"hw:%d', "'hw:%d", '"hw:%u'):
        if banned in code:
            return fail(f"gui_alsa_device.c builds an index-based ALSA device name: {banned}")
    return 0



def check_cxadc_audio_probe_prefers_stable_card_id(repo_root: Path) -> int:
    """The clockgen probe must address a card by its stable ALSA id
    (hw:CARD=wm_cg_audio), not its index. Indices move across reboots and
    replugs, so an index-built device name points at whatever card inherited
    the number. Index forms are tolerated only as a last resort, after the
    id forms have been tried."""
    module = read_text(repo_root / "misrc_tools/misrc_gui/input/gui_cxadc.c")
    code = strip_c_comments(module)

    if "snd_ctl_card_info_get_id" not in code:
        return fail("gui_cxadc.c no longer resolves the card's stable ALSA id")

    marker = "static int cxadc_try_open_card_devices"
    start = code.find(marker)
    if start < 0:
        return fail("gui_cxadc.c no longer has cxadc_try_open_card_devices()")
    end = code.find("\n}\n", start)
    body = code[start:end if end > 0 else len(code)]

    id_form = body.find('"%s:CARD=%s"')
    if id_form < 0:
        return fail("cxadc_try_open_card_devices() no longer builds a name-based CARD= device")
    index_form = body.find('"hw:%d"')
    if index_form >= 0 and index_form < id_form:
        return fail("cxadc_try_open_card_devices() tries an index-based device before the stable id")
    return 0

def check_preview_tap_single_slot_contract(repo_root: Path) -> int:
    """Application code must register through the mux, never install the raw tap
    directly -- a direct install displaces whatever the mux published and takes
    every other consumer offline silently. Only the preview module (which owns
    the slot) and the mux (which owns the fan-out) may call it."""
    allowed = {
        repo_root / "misrc_tools/misrc_gui/input/gui_preview_v4l2.c",
        repo_root / "misrc_tools/misrc_gui/input/gui_preview_v4l2.h",
        repo_root / "misrc_tools/misrc_gui/input/gui_preview_tap.h",
        repo_root / "misrc_tools/misrc_gui/streaming/gui_preview_tap_mux.c",
        repo_root / "misrc_tools/misrc_gui/streaming/gui_preview_tap_mux.h",
        repo_root / "misrc_tools/test/preview_tap_mux_harness.c",
    }
    gui_root = repo_root / "misrc_tools/misrc_gui"
    offenders = []
    for path in sorted(gui_root.rglob("*.[ch]")):
        if path in allowed:
            continue
        # Scan code, not prose: a comment explaining why the raw tap is wrong
        # is exactly what a file that correctly uses the mux should contain.
        code = strip_c_comments(read_text(path))
        if "gui_preview_tap_install(" in code or "gui_preview_tap_remove(" in code:
            offenders.append(str(path.relative_to(repo_root)))
    if offenders:
        return fail(
            "These files install the raw preview tap directly, which displaces the "
            f"mux and silently takes other consumers offline; use "
            f"gui_preview_mux_add/remove instead: {offenders}"
        )
    return 0


def check_bundled_mediamtx_contract(repo_root: Path) -> int:
    """A bundled binary is a supply-chain dependency of every release, so the
    version and hashes are pinned in the repo and the download is verified
    against them. Verifying against a checksums file fetched from the same
    release proves only that the transfer worked. The fork's AppImage is the
    one scripts/build-appimage-local.sh builds; upstream's build.yml (never
    edited here) packages its own release AppImage without a server."""
    fetch = repo_root / "scripts/fetch-mediamtx.sh"
    if not fetch.exists():
        return fail("scripts/fetch-mediamtx.sh is missing; the AppImage cannot bundle mediamtx")
    text = read_text(fetch)

    version = re.search(r'^MEDIAMTX_VERSION="(v[0-9]+\.[0-9]+\.[0-9]+)"', text, re.M)
    if not version:
        return fail("fetch-mediamtx.sh must pin an exact MEDIAMTX_VERSION (vX.Y.Z)")

    for arch in ("x86_64", "aarch64"):
        m = re.search(rf'^SHA256_{arch}="([0-9a-f]{{64}})"', text, re.M)
        if not m:
            return fail(f"fetch-mediamtx.sh must pin a 64-hex sha256 for {arch}")

    if "sha256sum --check" not in text:
        return fail("fetch-mediamtx.sh must verify the download against its pinned sha256")
    if "exit 1" not in text:
        return fail("fetch-mediamtx.sh must refuse to stage on a checksum mismatch")
    # The upstream checksums file is not an acceptable substitute for the pin.
    if "checksums.sha256" in strip_shell_comments(text):
        return fail(
            "fetch-mediamtx.sh verifies against the release's own checksums file; "
            "pin the hashes in this repo instead"
        )

    for consumer, label in (
        (repo_root / "scripts/build-appimage-local.sh", "the local AppImage"),
    ):
        if "fetch-mediamtx.sh" not in read_text(consumer):
            return fail(f"{label} does not stage mediamtx via scripts/fetch-mediamtx.sh")
    return 0


# Every key the hand-written settings writer emitted at v1.1.8, before the
# descriptor table replaced it. The table may add keys (an old build ignores
# what it does not know) but must never rename or drop one: a file written by
# the new build has to load in the previous one, or a rollback loses settings.
#
# ONE deliberate exception, taken knowingly: the USB reference video, RTSP and
# caption keys were renamed to a `usbref_` namespace when that UI moved into its
# own dialog. They are fork-only -- upstream has no settings table at all and
# knows none of these keys -- so the compatibility this list protects is the
# fork's own, between fork builds. The cost is real and was accepted: a machine
# on an older build loses these settings, and in net mode a renamed build and an
# un-renamed one silently do not exchange them. Deploy wm and cs0 together.
# The entries below carry the new names, so the contract holds from here on.
SETTINGS_KEYS_V1_1_8 = (
    "device_index", "output_path", "auto_names_enabled", "output_base_name",
    "append_timestamp_on_capture_start", "rf_bits_a", "rf_bits_b", "cxadc_tenbit_mode_a",
    "cxadc_tenbit_mode_b", "rf_tag_a", "rf_tag_b", "output_filename_a", "output_filename_b",
    "capture_a", "capture_b", "sample_count", "capture_time", "overwrite_files", "aux_filename",
    "raw_filename", "audio_4ch_filename", "video_filename", "video_output_tag", "ffmpeg_path",
    "audio_2ch_12_filename", "audio_2ch_34_filename", "audio_1ch_1_filename",
    "audio_1ch_2_filename", "audio_1ch_3_filename", "audio_1ch_4_filename", "audio_1ch_1_label",
    "audio_1ch_2_label", "audio_1ch_3_label", "audio_1ch_4_label", "audio_tag_4ch",
    "audio_tag_2ch_12", "audio_tag_2ch_34", "enable_audio_4ch", "video_record_enabled",
    "usbref_codec", "usbref_device_path", "usbref_rtsp_enabled", "usbref_rtsp_lan",
    "usbref_rtsp_port", "usbref_rtsp_encoder", "usbref_rtsp_bitrate_kbps",
    "usbref_rtsp_deinterlace", "usbref_rtsp_lan_acknowledged", "usbref_rtsp_password", "usbref_mediamtx_path",
    "usbref_rtsp_audio_device", "enable_audio_2ch_12", "enable_audio_2ch_34", "audio_monitor_playback",
    "audio_monitor_ch34", "misrc_mode", "misrc_v15_v25_ab_swap", "stop_on_dropout",
    "level_autostop_enabled", "level_autostop_level_str", "level_autostop_duration_str",
    "ingest_project", "ingest_tape_id", "ingest_tape_format", "ingest_tape_size",
    "ingest_tape_speed", "ingest_tape_condition", "ingest_operator", "ingest_location",
    "ingest_notes", "enable_audio_1ch_1", "enable_audio_1ch_2", "enable_audio_1ch_3",
    "enable_audio_1ch_4", "pad_lower_bits", "show_peak_levels", "suppress_clip_a",
    "suppress_clip_b", "reduce_8bit_a", "reduce_8bit_b", "enable_resample_a", "enable_resample_b",
    "resample_rate_a", "resample_rate_b", "resample_quality_a", "resample_quality_b",
    "resample_gain_a", "resample_gain_b", "ddd_decimation", "use_flac", "flac_12bit", "flac_level",
    "flac_verification", "flac_threads", "flac_affinity_enabled", "flac_affinity_cpu_list",
    "show_grid", "time_scale", "amplitude_scale", "ui_scale_percent", "ui_scale_auto",
    "discover_simple_capture", "show_core_pinning_in_settings", "memory_budget_gb",
    "update_last_check_unix_s", "update_last_release_tag", "update_available_cached",
    "rtlsdr_freq_hz", "rtlsdr_gain_mode", "rtlsdr_gain_tenths_db", "rtlsdr_sample_rate_hz",
    "rtlsdr_agc", "rtlsdr_offset_corr", "demod_mode", "demod_bandwidth_hz", "demod_squelch",
    "demod_volume", "demod_output_pair", "net_mode", "net_server_port", "net_server_port_str",
    "net_client_host", "net_client_port", "net_client_port_str", "playback_file_a",
    "playback_file_b",
)

# Keys deliberately RETIRED by the fork, kept out of the "no v1.1.8 key may be
# dropped" rule. SETTINGS_KEYS_V1_1_8 stays the historical record of what that
# release wrote; a key leaves the written set only by being listed here, with
# the reason. A retired key may never come back as a table row (that would
# re-persist what was retired).
#
# Empty since the v1.2.8 sync (Reece, 2026-12-01). The nine ingest_* keys were
# retired here from v1.1.9-era to v1.2.7-gdh, when capture metadata moved out
# of gui_settings_t into core/gui_capture_meta.h; upstream's Ingest metadata
# window returned beside the fork's per-run capture metadata, so they are
# saved again, appended as capture-side GS_S rows.
SETTINGS_KEYS_RETIRED: frozenset = frozenset()

# Fields that describe the machine running this GUI rather than the capture,
# so a net client keeps its own and never sends them to a server.
SETTINGS_CLIENT_LOCAL_KEYS = frozenset((
    "audio_monitor_playback", "audio_monitor_ch34", "show_grid", "time_scale", "amplitude_scale",
    "ui_scale_percent", "ui_scale_auto", "show_core_pinning_in_settings", "memory_budget_gb",
    "update_last_check_unix_s", "update_last_release_tag", "update_available_cached",
    "demod_mode", "demod_bandwidth_hz", "demod_squelch", "demod_volume", "demod_output_pair",
    "net_mode", "net_server_port", "net_server_port_str", "net_client_host", "net_client_port",
    "net_client_port_str", "playback_file_a", "playback_file_b",
    "waveform_scale_mode", "ui_zoom_percent",
    # upstream v1.2.6: this machine's preview CPU budget, CVBS System pick and
    # drag-and-dropped playback monitor file.
    "rf_preview_budget_percent", "video_system", "playback_audio_file",
    # GDH fork: the record path's overflow spill folder, a path on this
    # machine's own local disk.
    "record_spill_dir",
    # upstream v1.2.7: this machine's Test Gen tape format and M-Client Local
    # Save target (upstream never syncs the Local Save pair to a server).
    "gen_tape_format", "monitor_local_save_path", "monitor_local_save_enabled",
    # upstream v1.2.8: this machine's title bar, DdD USB transport, Hi-Fi 3/4
    # decode, pop-out windows, demod region, per-pane view and video decoder.
    "titlebar_app", "ddd_use_winusb", "ddd_libusb_raw_io", "hifi34_source", "hifi34_format",
    "hifi34_enabled", "popout_windows", "demod_region", "panel_view_a", "panel_view_b",
    "video_decoder_a", "video_decoder_b",
    # upstream v1.3.1: the CXADC gain rows act on this machine's cards even on
    # a net client; following another app's stop and the FLAC-Chop location are
    # this machine's too.
    "cxadc_level_a", "cxadc_level_b", "cxadc_sixdb_a", "cxadc_sixdb_b",
    "stop_callout_follow", "flac_chop_path",
))
# net_client_record_local left the set at the v1.2.8 sync: the setting is gone
# (a legacy net client always records locally, as upstream does).

# Struct fields deliberately not persisted (the duration limits are forced to
# 0 on every load; the feature left the UI).
SETTINGS_UNPERSISTED_FIELDS = frozenset(("capture_limit_seconds", "record_limit_seconds"))


def check_settings_table_covers_struct(repo_root: Path) -> int:
    """gui_settings_t is written, read, published and set through the one
    descriptor table in gui_settings_table.c. A field added to the struct but
    not the table is the old failure in a new place: it looks like a setting,
    it is never saved, and it is quietly the default after every restart. So:
    every struct field has a table row (or is in the explicit unpersisted
    list), every row names a real field, keys are unique, the v1.1.8 key set
    is still written (a rename or a drop breaks rollback), the client-local
    set is exactly the agreed one, and the DdD row stays under ENABLE_DDD."""
    header = read_text(repo_root / "misrc_tools/misrc_gui/core/gui_settings.h")
    table = read_text(repo_root / "misrc_tools/misrc_gui/core/gui_settings_table.c")

    m = re.search(r"typedef struct \{(.*?)\} gui_settings_t;", header, re.S)
    if not m:
        return fail("gui_settings.h no longer defines gui_settings_t")
    body = strip_c_comments(m.group(1))
    members = re.findall(
        r"^\s*[A-Za-z_][A-Za-z0-9_]*\s+([A-Za-z_][A-Za-z0-9_]*)\s*(?:\[[^\]]*\]\s*)*;",
        body, re.M)
    if len(members) < 100:
        return fail(f"gui_settings.h: parsed only {len(members)} gui_settings_t fields; the parser is stale")

    rows = []
    for line in strip_c_comments(table).splitlines():
        r = re.match(r'\s*GS_[A-Z0-9]+\s*\(\s*"([a-z0-9_]+)"\s*,\s*([A-Za-z_][A-Za-z0-9_]*)(.*)\)\s*,?\s*$', line)
        if r:
            rows.append((r.group(1), r.group(2), r.group(3)))
    if len(rows) < 100:
        return fail(f"gui_settings_table.c: parsed only {len(rows)} table rows; the parser is stale")

    keys = [k for k, _, _ in rows]
    dups = sorted({k for k in keys if keys.count(k) > 1})
    if dups:
        return fail(f"gui_settings_table.c has duplicate keys: {', '.join(dups)}")

    struct_fields = set(members)
    row_fields = {f for _, f, _ in rows}
    unknown = sorted(row_fields - struct_fields)
    if unknown:
        return fail(f"gui_settings_table.c names fields gui_settings_t does not have: {', '.join(unknown)}")
    missing = sorted(struct_fields - row_fields - SETTINGS_UNPERSISTED_FIELDS)
    if missing:
        return fail(
            f"gui_settings_t fields with no table row: {', '.join(missing)}. Add a GS_* row to "
            "gui_settings_table.c (or, if the field must never persist, to SETTINGS_UNPERSISTED_FIELDS)."
        )

    revived = sorted(SETTINGS_KEYS_RETIRED & set(keys))
    if revived:
        return fail(
            f"retired settings keys are table rows again: {', '.join(revived)}. They were retired on "
            "purpose (see SETTINGS_KEYS_RETIRED)."
        )
    written = {k for k, _, rest in rows if "GS_LOAD_ONLY" not in rest}
    dropped = sorted(set(SETTINGS_KEYS_V1_1_8) - SETTINGS_KEYS_RETIRED - written)
    if dropped:
        return fail(
            f"settings keys written at v1.1.8 are no longer written: {', '.join(dropped)}. "
            "A rename or a drop breaks loading the new file in an older build."
        )

    local = {k for k, _, rest in rows if ("GS_CLIENT_LOCAL" in rest or "GS_LOCAL" in rest)}
    if local != SETTINGS_CLIENT_LOCAL_KEYS:
        extra = sorted(local - SETTINGS_CLIENT_LOCAL_KEYS)
        lost = sorted(SETTINGS_CLIENT_LOCAL_KEYS - local)
        return fail(
            "the client-local key set drifted from the agreed one: "
            f"unexpectedly local: {extra or 'none'}; no longer local: {lost or 'none'}"
        )

    ddd_blocks = re.findall(r"#ifdef ENABLE_DDD(.*?)#endif", table, re.S)
    if not any('"ddd_decimation"' in block for block in ddd_blocks):
        return fail("gui_settings_table.c: the ddd_decimation row must sit inside #ifdef ENABLE_DDD")
    return 0


def check_settings_roundtrip_runtime(repo_root: Path) -> int:
    """Compiles gui_settings_table.c standalone (no raylib) and drives it with
    a settings file in the exact format the hand-written writer produced at
    v1.1.8: load -> save -> load must be a fixed point, every key written once
    (the old writer emitted nine twice), unknown keys dropped, the load-time
    clamps and migrations intact, the JSON snapshot lossless, and the strict
    (network) parser refusing what the raw file dialect cannot hold. This is
    what lets the table replace the writer without an existing settings file
    changing meaning."""
    if not (sys.platform.startswith("linux") or sys.platform == "darwin"):
        print("SKIP: settings round-trip runtime guard (Linux/macOS only)")
        return 0
    cc = shutil.which("cc")
    if cc is None:
        if os.environ.get("GITHUB_ACTIONS", "").lower() == "true":
            return fail("C compiler 'cc' is required for the settings round-trip runtime guard")
        print("SKIP: settings round-trip runtime guard (cc not available)")
        return 0

    harness_path = repo_root / "misrc_tools/test/gui_settings_roundtrip_harness.c"
    table_path = repo_root / "misrc_tools/misrc_gui/core/gui_settings_table.c"
    scale_path = repo_root / "misrc_tools/misrc_gui/ui/gui_ui_scale.c"
    fixture_path = repo_root / "misrc_tools/test/fixtures/settings_v1_1_8.json"
    for required in (harness_path, table_path, scale_path, fixture_path):
        if not required.exists():
            return fail(f"Settings round-trip guard source is missing: {required}")

    with tempfile.TemporaryDirectory(prefix="misrc_settings_rt_guard_") as temp_root:
        exe_path = Path(temp_root) / "settings_roundtrip_guard"
        # No -Werror: the auto-name formatter's snprintf calls are bounded by
        # MAX_FILENAME_LEN on purpose and trip -Wformat-truncation.
        compile_cmd = [
            cc,
            "-std=c11",
            "-Wall",
            "-Wextra",
            "-D_POSIX_C_SOURCE=200809L",
            "-D_DEFAULT_SOURCE",
            f"-I{table_path.parent}",
            f"-I{scale_path.parent}",
            str(harness_path),
            str(table_path),
            str(scale_path),
            "-lm",
            "-o",
            str(exe_path),
        ]
        if sys.platform == "darwin":
            compile_cmd.insert(3, "-D_DARWIN_C_SOURCE")
        built = subprocess.run(compile_cmd, capture_output=True, text=True)
        if built.returncode != 0:
            return fail(f"Settings round-trip harness failed to compile:\n{built.stderr.strip()}")
        ran = subprocess.run([str(exe_path), str(fixture_path)], capture_output=True, text=True)
        if ran.returncode != 0:
            return fail(
                "Settings round-trip harness failed:\n"
                f"{ran.stdout.strip()}\n{ran.stderr.strip()}"
            )
    return 0


def check_rtsp_settings_roundtrip(repo_root: Path) -> int:
    """The settings table (gui_settings_table.c) is what the file writer, the
    file reader and the network snapshot all walk, but a field still needs a
    default and a table row, written in two places. A field with one and not
    the other is silent: the setting appears to work until it is reloaded,
    and then it is quietly the default again. Assert every stream setting has
    both."""
    struct_src = read_text(repo_root / "misrc_tools/misrc_gui/core/gui_settings.h")
    table_src = read_text(repo_root / "misrc_tools/misrc_gui/core/gui_settings_table.c")

    fields = sorted(set(
        re.findall(r"\b(usbref_rtsp_[a-z0-9_]+|usbref_mediamtx_path|usbref_device_path|usbref_device_bus)\b(?:\[\d+\])?\s*;",
                   struct_src)
    ))
    if not fields:
        return fail("gui_settings.h declares no rtsp_* stream settings")

    for field in fields:
        defaulted = re.search(rf"settings->{field}(\[0\])?\s*=", table_src) is not None
        tabled = re.search(rf'GS_[A-Z0-9]+\s*\(\s*"{field}"\s*,\s*{field}\b', table_src) is not None

        missing = [name for name, ok in
                   (("a default", defaulted), ("a table row", tabled)) if not ok]
        if missing:
            return fail(
                f"gui_settings_table.c is missing {' and '.join(missing)} for {field}. "
                "A setting present in only one of the two sites is silent: it "
                "appears to work until it is reloaded as the default."
            )
    return 0


def check_streaming_children_yield_to_rf(repo_root: Path) -> int:
    """RTSP fan-out must yield to RF ingest. This app IS the RF recorder, so an
    encoder and a media server competing for the same cores is not a fair fight
    to leave to chance -- the design calls for a nice(+5) posture on the
    streaming children, and it was missing until the concurrency proof went
    looking for it."""
    for rel, define in (
        ("misrc_tools/misrc_gui/streaming/gui_rtsp_stream.c", "RS_CHILD_NICE"),
        ("misrc_tools/misrc_gui/streaming/gui_mediamtx.c", "MTX_CHILD_NICE"),
        ("misrc_tools/misrc_gui/output/gui_cc_record.c", "CC_CHILD_NICE"),
    ):
        code = strip_c_comments(read_text(repo_root / rel))
        m = re.search(rf"#define\s+{define}\s+(\d+)", code)
        if not m:
            return fail(f"{Path(rel).name} does not define {define}")
        if int(m.group(1)) < 1:
            return fail(
                f"{Path(rel).name} sets {define}={m.group(1)}, so its child competes "
                "with RF ingest on equal terms"
            )
        if f"setpriority(PRIO_PROCESS" not in code or define not in code.split("#define")[-1] + code:
            return fail(f"{Path(rel).name} never applies {define} via setpriority()")
        if "setpriority(PRIO_PROCESS, (id_t)pid" not in code:
            return fail(
                f"{Path(rel).name} must nice the SPAWNED CHILD by pid; a 0 pid would "
                "nice this process instead and slow the RF path it is protecting"
            )
    return 0


def check_gdh_host_installer(repo_root: Path) -> int:
    """scripts/gdh-host/install.sh is what the GDH hosts run as root (from a
    root-owned copy) to grant the scheduling limits the capture path needs. Run
    it in --print mode -- no root, nothing written -- and check what it would
    install: the user-manager drop-in lets the GUI's threads reach SCHED_FIFO 99
    and nice -20; the runner drop-in gives CI exactly what the priority
    harnesses lower to (RTPRIO 5, NICE 25) and no more, so a PR's code cannot
    take FIFO 99 on a runner host; cs0's misrc-server unit runs --net-serve as
    the invoking user with the GUI's limits, top CPU and I/O weight, and room
    for a FLAC finalize on stop. It must refuse to install without root and
    never restart a service: user@ and the runner would take the deploy down
    with them.

    Since capture-node's retirement it also installs the capture-host files at
    the paths capture-node used: the 70-/71- udev rules (the clockgen's ALSA
    card id <host>_cg_audio, which gui_cxadc.c resolves the card by, and the
    /dev/cx aliases), /etc/asound.conf (the clockgen-dsnoop fan-out the GUI opens
    first) and the WirePlumber clockgen policy in the capture user's home, which
    root must never write itself -- a symlink planted there would redirect the
    write -- so it goes through runuser. The 72- nvidia-uvm rule is the
    toolkit's, not a capture file."""
    if not sys.platform.startswith("linux"):
        print("SKIP: GDH host installer guard (Linux only)")
        return 0
    script = repo_root / "scripts/gdh-host/install.sh"
    if not script.exists():
        return fail(f"GDH host installer is missing: {script}")

    def render(host: str):
        ran = subprocess.run(["bash", str(script), "--print", host],
                             capture_output=True, text=True)
        if ran.returncode != 0:
            return None, f"install.sh --print {host} exited {ran.returncode}: {ran.stderr.strip()}"
        sections: Dict[str, List[str]] = {}
        current = None
        for line in ran.stdout.splitlines():
            if line.startswith("== "):
                current = line[3:].strip()
                sections[current] = []
            elif current is not None:
                sections[current].append(line.strip())
        return sections, None

    def settings(lines: List[str]) -> Dict[str, str]:
        out: Dict[str, str] = {}
        for line in lines:
            if "=" in line and not line.startswith("#"):
                key, _, value = line.partition("=")
                out[key.strip()] = value.strip()
        return out

    cs0, err = render("cs0")
    if err:
        return fail(err)
    wm, err = render("wm")
    if err:
        return fail(err)

    user_dropin = "/etc/systemd/system/user@.service.d/misrc-limits.conf"
    unit = "/etc/systemd/system/misrc-server.service"
    for host, sections in (("cs0", cs0), ("wm", wm)):
        got = settings(sections.get(user_dropin, []))
        if got.get("LimitRTPRIO") != "99" or got.get("LimitNICE") != "-20":
            return fail(f"install.sh {host}: {user_dropin} must set LimitRTPRIO=99 and "
                        f"LimitNICE=-20, got {got}")
        runner = [k for k in sections if "actions.runner." in k
                  and k.endswith("/misrc-guard-limits.conf")]
        if not runner:
            return fail(f"install.sh {host} installs no runner drop-in (misrc-guard-limits.conf)")
        for key in runner:
            got = settings(sections[key])
            # Exactly what priority_clamp_harness.c / flac_worker_priority_harness.c
            # lower their soft limits to; anything higher hands PR code more.
            if got.get("LimitRTPRIO") != "5" or got.get("LimitNICE") != "25":
                return fail(f"install.sh {host}: {key} must set LimitRTPRIO=5 and "
                            f"LimitNICE=25, got {got}")
            # 2026-09-15: a global OOM killed one small process inside the wm runner's
            # unit; systemd's default OOMPolicy=stop then took the whole runner down
            # and Restart=no left it there, so every fork PR's CI queued. Measured:
            # OOMPolicy=continue keeps the unit running through a child's kill, and
            # Restart=on-failure brings it back when the listener itself dies.
            if got.get("OOMPolicy") != "continue":
                return fail(f"install.sh {host}: {key} must set OOMPolicy=continue so a "
                            f"child's OOM kill does not stop the runner, got {got.get('OOMPolicy')}")
            if got.get("Restart") != "on-failure" or not got.get("RestartSec", "").rstrip("s").isdigit():
                return fail(f"install.sh {host}: {key} must set Restart=on-failure with a "
                            f"RestartSec, got Restart={got.get('Restart')} "
                            f"RestartSec={got.get('RestartSec')}")
    if unit in wm:
        return fail("install.sh wm installs misrc-server.service; the unit is cs0's only")
    if unit not in cs0:
        return fail("install.sh cs0 does not install misrc-server.service")
    body = cs0[unit]
    got = settings(body)
    who = os.environ.get("SUDO_USER") or getpass.getuser()
    exec_start = got.get("ExecStart", "")
    problems = []
    if "--net-serve" not in exec_start or "--config" not in exec_start:
        problems.append(f"ExecStart must run --config ... --net-serve, got '{exec_start}'")
    if any("%h" in line for line in body if not line.startswith("#")):
        problems.append("uses %h, which is root's home in a system unit even with User=")
    if got.get("User") != who:
        problems.append(f"User={got.get('User')}, want the invoking user {who}")
    for key, want in (("LimitRTPRIO", "99"), ("LimitNICE", "-20"), ("CPUWeight", "10000"),
                      ("IOWeight", "10000"), ("Restart", "on-failure"),
                      ("WantedBy", "multi-user.target")):
        if got.get(key) != want:
            problems.append(f"{key}={got.get(key)}, want {want}")
    stop = got.get("TimeoutStopSec", "")
    if not stop.isdigit() or int(stop) < 600:
        problems.append(f"TimeoutStopSec={stop or 'unset'}; a legacy FLAC rewrite on stop "
                        "takes minutes, give it at least 600")
    if problems:
        return fail("install.sh cs0: misrc-server.service " + "; ".join(problems))

    home = os.path.expanduser(f"~{who}")
    for host, sections in (("cs0", cs0), ("wm", wm)):
        usb = f"/etc/udev/rules.d/70-gdhvc-{host}-usb-capture.rules"
        wp = f"{home}/.config/wireplumber/wireplumber.conf.d/99-gdhvc-clockgen.conf"
        for path in (usb, "/etc/asound.conf", wp):
            if path not in sections:
                return fail(f"install.sh {host} does not install {path}; capture-node "
                            "installed it and nothing else does since its retirement")
        rules = [l for l in sections[usb] if l and not l.startswith("#")]
        if not any(f'ATTR{{id}}:="{host}_cg_audio"' in l and 'ATTRS{idVendor}=="1209"' in l
                   for l in rules):
            return fail(f"install.sh {host}: {usb} must name the clockgen's ALSA card "
                        f"{host}_cg_audio (gui_cxadc.c resolves the card by it)")
        # A CX card captures whatever is cabled to it, so nothing may name one after
        # a signal.
        named = [f"{path}: {l}" for path, lines in sections.items() for l in lines
                 if not l.startswith("#") and 'SUBSYSTEM=="cxadc"' in l and "SYMLINK" in l]
        if named:
            return fail(f"install.sh {host} gives a CX card an alias; the cards keep their "
                        f"driver names (/dev/cxadcN): {named}")
        asound = "\n".join(l for l in sections["/etc/asound.conf"] if not l.startswith("#"))
        dsnoop = re.search(r"pcm\.clockgen-dsnoop\s*\{(.*?)\n\}", asound, re.S)
        if (not dsnoop or "type dsnoop" not in dsnoop.group(1)
                or f'pcm "hw:CARD={host}_cg_audio,0"' not in dsnoop.group(1)):
            return fail(f"install.sh {host}: /etc/asound.conf must define clockgen-dsnoop as "
                        f"a dsnoop on hw:CARD={host}_cg_audio,0; gui_cxadc.c opens it first")
        if not any("device.disabled = true" in l for l in sections[wp]):
            return fail(f"install.sh {host}: the WirePlumber clockgen policy no longer "
                        "disables the card")
        uvm = [k for k in sections if "nvidia-uvm" in k]
        if uvm:
            return fail(f"install.sh {host} installs {uvm}; the decode-GPU rule is the "
                        "toolkit's, not a capture file")
    code = strip_shell_comments(read_text(script))
    put_user = re.search(r"^put_user\(\)\s*\{(.*?)^\}", code, re.S | re.M)
    if not put_user or len(re.findall(r'runuser -u "\$capture_user"', put_user.group(1))) < 2:
        return fail("install.sh: put_user must compare and write the home-directory file "
                    "through runuser -u \"$capture_user\", never as root")
    if not re.search(r'put_user\s+"\$wireplumber"', code):
        return fail("install.sh writes the WirePlumber policy without put_user")

    bad = subprocess.run(["bash", str(script), "--print", "nosuchhost"],
                         capture_output=True, text=True)
    if bad.returncode == 0:
        return fail("install.sh accepts an unknown host; it must take only wm or cs0")
    if os.geteuid() != 0:
        real = subprocess.run(["bash", str(script), "wm"], capture_output=True, text=True)
        if real.returncode == 0:
            return fail("install.sh installed without root; it must refuse")
    source = strip_shell_comments(read_text(script))
    if re.search(r"systemctl\s+(restart|try-restart|reload-or-restart|try-reload-or-restart)\b",
                 source):
        return fail("install.sh restarts a service; it may only enable, start and daemon-reload")
    return 0


def check_capture_children_io_class(repo_root: Path) -> int:
    """Every child process the GUI spawns carries an I/O class chosen for it. It
    is set on the spawning thread right before posix_spawn -- the child inherits
    it at fork, so the child's own threads cannot race it -- and taken back
    right after, because that thread is the render thread. The recorders'
    children (the ffmpeg reference video, the caption recorder) sit one step
    below the RF writers, best-effort level 1; the stream's ffmpeg and mediamtx
    take only idle disk time. The caption recorder and mediamtx also have
    runtime checks; the other two need a V4L2 device to start."""
    for rel, define, want in (
        ("misrc_tools/misrc_gui/output/gui_video_record.c", "VR_CHILD_IOPRIO", (2 << 13) | 1),
        ("misrc_tools/misrc_gui/output/gui_cc_record.c", "CC_CHILD_IOPRIO", (2 << 13) | 1),
        ("misrc_tools/misrc_gui/streaming/gui_rtsp_stream.c", "RS_CHILD_IOPRIO", 3 << 13),
        ("misrc_tools/misrc_gui/streaming/gui_mediamtx.c", "MTX_CHILD_IOPRIO", 3 << 13),
    ):
        code = strip_c_comments(read_text(repo_root / rel))
        name = Path(rel).name
        m = re.search(rf"#define\s+{define}\s+\(([\d\s<|()]+)\)", code)
        if not m:
            return fail(f"{name} does not define {define}")
        # "(class << 13) | level" or "class << 13", the kernel's ioprio encoding.
        parts = re.fullmatch(r"(\d+)<<13(?:\|(\d+))?", re.sub(r"[\s()]", "", m.group(1)))
        if not parts:
            return fail(f"{name} writes {define} as '{m.group(1)}', not (class << 13) | level")
        value = (int(parts.group(1)) << 13) | int(parts.group(2) or 0)
        if value != want:
            return fail(f"{name} sets {define} to {value}, want {want}")
        spawns = [mm.start() for mm in re.finditer(r"\bposix_spawnp?\(", code)]
        if not spawns:
            return fail(f"{name} spawns no child any more; update this guard")
        for at in spawns:
            before, after = code[max(0, at - 400):at], code[at:at + 400]
            if not re.search(rf"SYS_ioprio_set[^;]*{define}", before):
                return fail(
                    f"{name} spawns a child without setting {define} on the spawning "
                    "thread first; the child would inherit the render thread's class"
                )
            if "SYS_ioprio_set" not in after:
                return fail(
                    f"{name} never gives the spawning thread its own I/O class back "
                    "after posix_spawn; the render thread would keep the child's"
                )
    return 0


def check_clay_text_outlives_layout(repo_root: Path) -> int:
    """Clay stores the pointer it is handed and reads it back in Clay_EndLayout(),
    which misrc_gui.c calls after the whole layout function has returned. Anything
    with automatic storage duration is freed by then, so the draw pass reads a dead
    stack frame and raylib substitutes '?' for every byte that is not a glyph. The
    failure is quiet and looks like a font problem, which is why it needs a guard:
    the layout pass measures the real string, so the box is the right size and only
    the text inside it is wrong. gui_ui.c states the rule in a comment; this makes
    it enforceable."""
    # Both Clay-drawing UI files: the USB Reference Video dialog hands Clay the
    # same kind of formatted labels, and a dangling one there fails identically.
    paths = [repo_root / "misrc_tools/misrc_gui/ui/gui_ui.c",
             repo_root / "misrc_tools/misrc_gui/ui/gui_usbref_settings.c",
             repo_root / "misrc_tools/misrc_gui/ui/gui_capture_meta_panel.c"]
    failures_before = 0
    for path in paths:
        rc = _check_clay_text_in_file(path)
        if rc != 0:
            failures_before += rc
    return 1 if failures_before else 0


def _check_clay_text_in_file(path: Path) -> int:
    code = strip_c_comments(read_text(path))

    # Declarations inside a function body, i.e. automatic storage. File-scope
    # declarations are unindented and live for the life of the process. Keyed
    # by the enclosing function (a new unindented definition line starts the
    # next one), so a name only matches a buffer declared in the same function.
    stack_arrays: dict = {}
    stack_structs: dict = {}
    scope_of_line: list = [0]
    scope = 0
    for lineno, raw in enumerate(code.splitlines(), 1):
        if raw[:1] and not raw[:1].isspace() and raw[:1] not in "}#" and "(" in raw:
            scope += 1
        scope_of_line.append(scope)
        if not raw[:1].isspace():
            continue
        stmt = raw.strip()
        if stmt.startswith("static ") or stmt.startswith("extern "):
            continue
        m = re.match(r"(?:const\s+)?char\s+([A-Za-z_]\w*)\s*\[", stmt)
        if m:
            stack_arrays.setdefault((scope, m.group(1)), lineno)
            continue
        # A struct copied onto the stack, e.g. `foo_status_t st = foo_get_status();`
        m = re.match(r"([A-Za-z_]\w*_t)\s+([A-Za-z_]\w*)\s*=", stmt)
        if m:
            stack_structs.setdefault((scope, m.group(2)), lineno)

    offenders = []
    for m in re.finditer(r"make_string\(\s*([^();]*?)\s*\)", code):
        arg = m.group(1)
        base = re.match(r"([A-Za-z_]\w*)", arg)
        if not base:
            continue
        name = base.group(1)
        where = code[: m.start()].count("\n") + 1
        key = (scope_of_line[where], name)
        if key in stack_arrays:
            offenders.append((where, arg, stack_arrays[key], "stack buffer"))
        elif key in stack_structs and arg != name:
            offenders.append((where, arg, stack_structs[key], "field of a stack struct"))

    if offenders:
        lines = [
            f"  gui_ui.c:{where}: make_string({arg}) reads a {kind} declared at line {decl}"
            for where, arg, decl, kind in sorted(offenders)
        ]
        return fail(
            "CLAY_TEXT was handed storage that does not outlive the layout pass:\n"
            + "\n".join(lines)
            + "\nClay keeps the pointer and dereferences it after Clay_EndLayout() in "
            "misrc_gui.c, by which time the frame is gone. Copy the text into a "
            "`static char` buffer first, as every other dynamic string in this file does."
        )
    return 0


def check_lan_requires_acknowledgement(repo_root: Path) -> int:
    """Switching the stream to LAN puts the tape being captured in front of
    everyone on the network. That is a different kind of act from the toggles
    beside it, so the first one asks. The failure this guards against is someone
    later simplifying the handler back to an unconditional flip -- which reads
    like a tidy-up and silently removes the only thing standing between a click
    and a customer's tape on the network.

    Also asserts the shape of the answer: accepting records consent, declining
    does not. Remembering a "no" would mean the warning never returns."""
    # Moved to the USB Reference Video dialog with the rest of the stream UI.
    ui = strip_c_comments(read_text(repo_root / "misrc_tools/misrc_gui/ui/gui_usbref_settings.c"))

    m = re.search(r'Clay_PointerOver\(CLAY_ID\("RtspBindBox"\)\)', ui)
    if not m:
        return fail("the RtspBindBox handler is gone; this guard must move with it")
    handler = ui[m.start():m.start() + 700]

    if "usbref_rtsp_lan_acknowledged" not in handler:
        return fail(
            "the LAN toggle flips without consulting usbref_rtsp_lan_acknowledged, so the "
            "first switch to LAN no longer asks before putting a tape on the network"
        )
    if "s_rtsp_lan_confirm_open" not in handler:
        return fail("the LAN toggle never opens the confirmation")

    # Accepting must set both the consent and the mode.
    accept = re.search(
        r'Clay_PointerOver\(CLAY_ID\("RtspLanConfirmAccept"\)\)\s*\)\s*\{(.*?)\}\s*else',
        ui, re.S)
    if not accept:
        return fail("the confirmation has no Accept branch")
    body = accept.group(1)
    for needed in ("usbref_rtsp_lan_acknowledged = true", "usbref_rtsp_lan = true",
                   "gui_settings_save"):
        if needed not in body:
            return fail(f"the Accept branch does not do `{needed}`")

    # Declining must not be remembered as an answer.
    cancel = re.search(
        r'Clay_PointerOver\(CLAY_ID\("RtspLanConfirmCancel"\)\)\s*\)\s*\{(.*?)\n\s*\}',
        ui, re.S)
    if not cancel:
        return fail("the confirmation has no Cancel branch")
    if "usbref_rtsp_lan_acknowledged" in cancel.group(1):
        return fail(
            "declining the LAN warning writes usbref_rtsp_lan_acknowledged. A refusal is not "
            "consent, and recording it means the warning never comes back."
        )
    if "usbref_rtsp_lan = true" in cancel.group(1):
        return fail("declining the LAN warning still switches to LAN")

    return 0


def check_streaming_writes_are_private(repo_root: Path) -> int:
    """The mediamtx config and ffmpeg's stderr log are written into
    $XDG_RUNTIME_DIR -- or, for a session that has none, into world-writable
    /tmp. Both describe the stream, the config is where a password will live,
    and both were being created 0644 through a path that would follow a symlink.
    Another user could pre-create the directory, read what we wrote, or plant a
    link at our filename and have us truncate a file of their choosing.

    Asserts the two creation sites stay private and refuse to follow links, and
    that the directory is checked rather than assumed to be ours."""
    checks = (
        (
            "misrc_tools/misrc_gui/streaming/gui_mediamtx.c",
            "the generated mediamtx config",
            "mtx.config_path",
        ),
        (
            "misrc_tools/misrc_gui/streaming/gui_rtsp_stream.c",
            "ffmpeg's stderr log",
            "rs.ffmpeg_log",
        ),
    )

    for rel, what, target in checks:
        path = repo_root / rel
        code = strip_c_comments(read_text(path))

        # Find the open() that creates it, and read the flags and mode it passes.
        m = re.search(
            rf"open\w*\([^;]*?{re.escape(target)}\s*,\s*([^;]*?)\)\s*;",
            code,
            re.S,
        )
        if not m:
            return fail(
                f"{Path(rel).name}: could not find the open() that creates {what}; "
                "if it moved, this guard must move with it"
            )
        args = re.sub(r"\s+", " ", m.group(1))

        if "O_NOFOLLOW" not in args:
            return fail(
                f"{Path(rel).name}: {what} is created without O_NOFOLLOW ({args}). "
                "Under /tmp a symlink planted at that filename would redirect the "
                "write to a file the attacker chose and we can reach."
            )
        if "S_IRUSR | S_IWUSR" not in args and "S_IWUSR | S_IRUSR" not in args:
            return fail(
                f"{Path(rel).name}: {what} is not created 0600 ({args}). It describes "
                "the stream, and the config is where the stream password lives."
            )
        for octal in ("0644", "0666", "0640", "0604"):
            if octal in args:
                return fail(f"{Path(rel).name}: {what} is created {octal}")

    # The directory itself has to be verified, not merely mkdir'd.
    mtx = strip_c_comments(read_text(repo_root / "misrc_tools/misrc_gui/streaming/gui_mediamtx.c"))
    if "mtx_dir_is_private" not in mtx:
        return fail(
            "gui_mediamtx.c no longer checks that its runtime directory is private. "
            "mkdir() tolerating EEXIST is not the same as owning what already exists."
        )
    body = re.search(r"static bool mtx_dir_is_private\(const char \*path\)\s*\{(.*?)\n\}",
                     mtx, re.S)
    if not body:
        return fail("mtx_dir_is_private() is missing or its shape changed")
    for needle, why in (
        ("lstat", "must lstat, not stat -- a symlink is not a directory we own"),
        ("S_ISDIR", "must confirm it is a directory"),
        ("geteuid", "must confirm we own it"),
        ("S_IRWXG", "must reject or repair group access"),
        ("S_IRWXO", "must reject or repair world access"),
    ):
        if needle not in body.group(1):
            return fail(f"mtx_dir_is_private() {why}")

    # And it must actually be called by the path that builds the directory.
    dir_fn = re.search(r"static bool mtx_config_dir\(char \*out, size_t cap\)\s*\{(.*?)\n\}",
                       mtx, re.S)
    if not dir_fn:
        return fail("mtx_config_dir() is missing or its shape changed")
    # The result must GATE the return, not merely be mentioned. Naming the
    # function is not calling it: a `(void)mtx_dir_is_private;` satisfies a
    # substring search, keeps -Werror quiet about an unused static, and checks
    # nothing at all. Mutation testing caught exactly that.
    if not re.search(r"return\s+mtx_dir_is_private\s*\(\s*out\s*\)\s*;", dir_fn.group(1)):
        return fail(
            "mtx_config_dir() does not return mtx_dir_is_private(out); the directory "
            "check either is not called or does not decide the outcome"
        )
    return 0


def check_net_controls_publish_effective_mode(repo_root: Path) -> int:
    """A net-mode client runs its own extraction on the raw /rf stream, so its
    A/B swap decision must equal the server's. The server's decision is the
    effective mode (capture_mode_runtime_misrc while recording, else
    user_capture_mode_misrc), which the UI sync and the capture-settings clamp
    force off for CXADC devices while deliberately leaving settings.misrc_mode
    alone. /controls used to publish the setting, so a client of a CXADC server
    swapped channels the server did not. The V1.5/V2.5 wiring flag inverts the
    swap wherever it is applied, so it has to travel with the mode and the
    client has to mirror it."""
    net_c = repo_root / "misrc_tools/misrc_gui/net/gui_net.c"
    if not net_c.exists():
        return fail(f"missing {net_c}")
    code = strip_c_comments(read_text(net_c))

    m = re.search(r"static void server_build_controls\s*\([^)]*\)\s*\{", code)
    if not m:
        return fail("gui_net.c: server_build_controls() not found")
    end = code.find("\n}\n", m.end())
    body = code[m.end():end if end >= 0 else len(code)]
    if "settings.misrc_mode" in body:
        return fail(
            "gui_net.c: server_build_controls() publishes settings.misrc_mode. Publish the "
            "effective mode (capture_mode_runtime_misrc while recording, else "
            "user_capture_mode_misrc); a CXADC server runs with the setting left on."
        )
    for needle in (
        "capture_mode_runtime_misrc",
        "user_capture_mode_misrc",
        '\\"misrc_v15_v25_ab_swap\\"',
        "settings.misrc_v15_v25_ab_swap",
    ):
        if needle not in body:
            return fail(f"gui_net.c: server_build_controls() no longer references {needle}")

    # /settings publishes the same effective mode (server_publish computes it
    # for the published copy the handlers read).
    m_pub = re.search(r"static void server_publish\s*\([^)]*\)\s*\{", code)
    if not m_pub:
        return fail("gui_net.c: server_publish() not found")
    pub_end = code.find("\n}\n", m_pub.end())
    pub_body = code[m_pub.end():pub_end if pub_end >= 0 else len(code)]
    if "capture_mode_runtime_misrc" not in pub_body or "user_capture_mode_misrc" not in pub_body:
        return fail("gui_net.c: server_publish() no longer derives the effective mode for /settings")

    # The client: /settings carries misrc_mode_effective; an older server
    # without /settings still gets mode + swap from /controls. Both land in
    # the STAGED snapshot (never app->settings from the worker), and the
    # main thread feeds the pipeline from it in gui_net_poll_mirror.
    m2 = re.search(r'client_get\s*\([^;]*"/controls"', code)
    if not m2:
        return fail("gui_net.c: the client /controls fallback was not found")
    window = code[m2.end():m2.end() + 1200]
    if not re.search(r'staged_effective_misrc\s*=\s*json_bool\s*\(\s*\w+\s*,\s*"misrc_mode"', window):
        return fail("gui_net.c: the /controls fallback does not stage misrc_mode as the effective mode")
    if not re.search(
        r'staged_settings\.misrc_v15_v25_ab_swap\s*=\s*json_bool\s*\(\s*\w+\s*,\s*"misrc_v15_v25_ab_swap"',
        window,
    ):
        return fail("gui_net.c: the /controls fallback does not stage misrc_v15_v25_ab_swap")
    m3 = re.search(r'json_bool\s*\(\s*\w+\s*,\s*"misrc_mode_effective"', code)
    if not m3:
        return fail("gui_net.c: the client does not read misrc_mode_effective from /settings")
    m4 = re.search(r"void gui_net_poll_mirror\s*\([^)]*\)\s*\{", code)
    if not m4:
        return fail("gui_net.c: gui_net_poll_mirror() not found")
    mirror_body = code[m4.end():code.find("\n}\n", m4.end())]
    if "user_capture_mode_misrc = s_peer_effective_misrc" not in mirror_body or \
       "capture_ab_swap_invert" not in mirror_body:
        return fail("gui_net.c: gui_net_poll_mirror() does not feed the effective mode and the swap flag to the pipeline")

    # The UI's client branch follows that, not a settings field.
    ui = strip_c_comments(read_text(repo_root / "misrc_tools/misrc_gui/ui/gui_ui.c"))
    m5 = re.search(r"void gui_ui_sync_capture_mode_state\s*\([^)]*\)\s*\{", ui)
    if not m5:
        return fail("gui_ui.c: gui_ui_sync_capture_mode_state() not found")
    client_branch = ui[m5.end():ui.find("#ifdef ENABLE_DDD", m5.end())]
    if "gui_net_is_client(app)" not in client_branch or "settings.misrc_mode" in client_branch.split("gui_net_is_client(app)")[1]:
        return fail("gui_ui.c: the client branch of gui_ui_sync_capture_mode_state() reads settings.misrc_mode; "
                    "it must follow user_capture_mode_misrc, which the mirror sets from the server's effective mode")
    return 0


def check_net_settings_protocol(repo_root: Path) -> int:
    """The settings setter is applied on the server's MAIN thread only (the
    HTTP handler validates, queues and waits), the HTTP threads read
    published copies, the client worker never writes app->settings, a client
    never persists a server value, /stats carries the recording relay, the
    extraction reads the main-thread swap flag, the two headless modes
    exist and return before InitWindow, and the overwrite prompt travels
    both ways (/stats publishes its text, the client mirrors the dialog and
    answers with /record?confirm=N, resolved on the server's main thread)."""
    net_c = strip_c_comments(read_text(repo_root / "misrc_tools/misrc_gui/net/gui_net.c"))

    def body_of(name: str, src: str, pattern: str = None) -> str:
        m = re.search(pattern or (r"\b" + re.escape(name) + r"\s*\([^)]*\)\s*\{"), src)
        if not m:
            return ""
        end = src.find("\n}\n", m.end())
        return src[m.end():end if end >= 0 else len(src)]

    dispatch = body_of("server_handle_request", net_c)
    for uri in ("/settings", "/set"):
        if f'strcmp(uri, "{uri}") == 0' not in dispatch:
            return fail(f"gui_net.c: server_handle_request() does not dispatch {uri}")
    rec = dispatch.find('strcmp(uri, "/record") == 0')
    on = dispatch.find('server_parse_arg(query, "on"', rec)
    conf = dispatch.find('server_parse_arg(query, "confirm"', rec)
    if rec < 0 or conf < 0 or on < 0 or conf > on:
        return fail("gui_net.c: /record must parse confirm= before on= (on= defaults to 1 when "
                    "absent, so a confirm query parsed second would start a recording)")
    if "net_cmd_record_confirm" not in dispatch[rec:on]:
        return fail("gui_net.c: /record?confirm= must only raise net_cmd_record_confirm for the main thread")

    setter = body_of("server_handle_set", net_c)
    if not setter:
        return fail("gui_net.c: server_handle_set() not found")
    for status in ("400", "422", "503"):
        if f"server_send_error(fd, {status}" not in setter:
            return fail(f"gui_net.c: server_handle_set() never answers {status}")
    for forbidden in ("gui_settings_save(", "gui_ui_apply_remote_setting(", "gui_settings_apply_key(&app->settings"):
        if forbidden in setter:
            return fail(f"gui_net.c: server_handle_set() runs on an HTTP thread and must not call {forbidden}; "
                        "it validates against the published copy and queues for the main thread")
    if re.search(r"app->settings\.\w+(\[[^\]]*\])*\s*=[^=]", setter):
        return fail("gui_net.c: server_handle_set() assigns app->settings on an HTTP thread")
    if "gui_settings_apply_key(scratch" not in setter:
        return fail("gui_net.c: server_handle_set() no longer dry-runs the value on a scratch copy")

    commands = body_of("gui_net_poll_commands", net_c)
    if "gui_ui_apply_remote_setting(" not in commands or "server_publish(" not in commands:
        return fail("gui_net.c: gui_net_poll_commands() must apply queued /set requests through "
                    "gui_ui_apply_remote_setting() and publish the settings for the HTTP threads")
    if "net_cmd_record_confirm" not in commands or "gui_record_resolve_pending(" not in commands:
        return fail("gui_net.c: gui_net_poll_commands() must resolve a client's /record?confirm= answer "
                    "through gui_record_resolve_pending() on the main thread")

    stats = body_of("server_build_stats", net_c)
    for key in ("rec_elapsed_ms", "rec_bytes", "rec_raw_a", "rec_comp_b", "rec_drops",
                "disk_free", "rec_pending", "rec_pending_text", "rec_finalizing", "status",
                "status_seq", "generation"):
        if f'\\"{key}\\"' not in stats:
            return fail(f"gui_net.c: /stats no longer carries {key}")
    if "published_status" not in stats or "gui_settings_json_escape(" not in stats:
        return fail("gui_net.c: /stats must relay the published (escaped) status line")
    if "published_pending" not in stats:
        return fail("gui_net.c: /stats must relay the published overwrite-prompt text, not read the record module")
    publish = body_of("server_publish", net_c)
    if "gui_record_pending_message(" not in publish or "published_pending" not in publish:
        return fail("gui_net.c: server_publish() must copy gui_record_pending_message() for the HTTP threads")

    a = net_c.find("static void client_apply_stats(")
    b = net_c.find("static int client_discovery_thread(")
    if a < 0 or b < 0 or b < a:
        return fail("gui_net.c: the client worker span was not found")
    worker = net_c[a:b]
    if re.search(r"app->settings\.\w+(\[[^\]]*\])*\s*=[^=]", worker):
        return fail("gui_net.c: the client worker writes app->settings; it must stage the snapshot for the main thread")
    if re.search(r"app->user_capture_mode_misrc\s*=", worker):
        return fail("gui_net.c: the client worker writes user_capture_mode_misrc off the main thread")
    if "gui_settings_save(" in worker:
        return fail("gui_net.c: the client worker saves settings")
    if 'client_get(cli->host, cli->port, "/settings"' not in worker:
        return fail("gui_net.c: the client worker does not poll /settings")
    if '"/record?confirm=%d"' not in worker or "rec_pending_text" not in worker:
        return fail("gui_net.c: the client worker must forward /record?confirm= and parse rec_pending_text")

    mirror = body_of("gui_net_poll_mirror", net_c)
    if "gui_settings_save(" in mirror:
        return fail("gui_net.c: gui_net_poll_mirror() saves settings")
    if "net_peer_state" not in mirror or "net_peer_status" not in mirror:
        return fail("gui_net.c: gui_net_poll_mirror() must wire net_peer_state and net_peer_status")
    if re.search(r"app->status_message\s*[\[=]", mirror) or "gui_app_set_status(" in mirror:
        return fail("gui_net.c: gui_net_poll_mirror() writes the bottom status bar; the relay goes to net_peer_status")
    if "client_mirror_overwrite_prompt(" not in mirror:
        return fail("gui_net.c: gui_net_poll_mirror() must mirror the server's overwrite prompt")
    prompt = body_of("client_mirror_overwrite_prompt", net_c)
    for needed in ("peer_rec_pending", "gui_popup_confirm(", "gui_popup_get_result(", "gui_popup_dismiss(",
                   "net_cmd_record_confirm_value", "net_cmd_record_confirm,"):
        if needed not in prompt:
            return fail(f"gui_net.c: client_mirror_overwrite_prompt() must use {needed}")
    if "gui_record_" in prompt:
        return fail("gui_net.c: the client's prompt mirror must not touch the local record module")
    serve = body_of("gui_net_serve_main", net_c)
    if "gui_record_check_popup(" not in serve:
        return fail("gui_net.c: the --net-serve loop must call gui_record_check_popup() or a confirm never resolves")
    if re.search(r"app->is_recording\s*=", net_c):
        return fail("gui_net.c sets is_recording; a client must never (gui_app_effective_recording is the readout)")

    view_end = body_of("gui_net_client_view_end", net_c)
    if "gui_settings_copy_fields(&app->settings, &s_peer_view, true)" not in view_end or \
       "gui_settings_save(&app->settings)" not in view_end:
        return fail("gui_net.c: gui_net_client_view_end() must restore the client's own settings "
                    "(client-local fields from the view) before it saves anything")

    extract = strip_c_comments(read_text(repo_root / "misrc_tools/misrc_gui/processing/gui_extract.c"))
    if "capture_ab_swap_invert" not in extract or "settings.misrc_v15_v25_ab_swap" in extract:
        return fail("gui_extract.c must read capture_ab_swap_invert (main-thread flag), not the settings field")

    main_c = read_text(repo_root / "misrc_tools/misrc_gui/core/misrc_gui.c")
    usage = body_of("print_usage", main_c)
    for flag in ("--net-serve", "--net-client-probe"):
        if flag not in usage:
            return fail(f"misrc_gui.c: print_usage() does not list {flag}")
        pos = main_c.find(f'strcmp(argv[i], "{flag}") == 0')
        # The call, not a comment that names it (upstream's window-class
        # define near the top says "See the InitWindow() call").
        init = strip_c_comments(main_c).find("InitWindow(")
        if pos < 0 or init < 0 or pos > init:
            return fail(f"misrc_gui.c: {flag} must be dispatched before InitWindow")
    if "gui_net_client_view_begin(&app)" not in main_c or "gui_net_client_view_end(&app)" not in main_c:
        return fail("misrc_gui.c: the main loop must wrap the UI pass in gui_net_client_view_begin/end")
    if main_c.find("gui_net_client_view_end(&app)") < main_c.find("EndDrawing();"):
        return fail("misrc_gui.c: gui_net_client_view_end() must run after EndDrawing(): Clay draws text from pointers into app->settings")
    return 0


def check_pane_menu_contract(repo_root: Path) -> int:
    """Each of the four channel panes has its own data source and a right-click
    menu (view, source, row layout). The menu floats over waveform panes, whose
    click handler grabs the trigger level on any press inside them, so its
    click handler must run before the gear's and before the panel hit tests.
    Panel processing must pick samples by the pane's source, not by its row."""
    base = repo_root / "misrc_tools/misrc_gui"
    try:
        ui = strip_c_comments(read_text(base / "ui/gui_ui.c"))
        registry = strip_c_comments(read_text(base / "visualization/panel_registry.c"))
    except OSError as exc:
        return fail(f"pane menu guard: cannot read a source file: {exc}")
    try:
        interactions = extract_function_body(ui, "void gui_handle_interactions(gui_app_t *app)")
        process = extract_function_body(registry, "static void process_config_panels(channel_panel_config_t *config,\n"
                                                  "                                  int row,\n"
                                                  "                                  const int16_t *samples_a,\n"
                                                  "                                  const int16_t *samples_b,\n"
                                                  "                                  size_t count, uint32_t sample_rate)")
    except RuntimeError as exc:
        return fail(f"pane menu guard: {exc}")
    menu = interactions.find("gui_ui_handle_pane_menu_click(app)")
    gear = interactions.find("gui_ui_handle_channel_gear_click(app)")
    panels = interactions.find("gui_dropdown_handle_click(app)")
    if menu < 0 or gear < 0 or panels < 0:
        return fail("gui_ui.c: gui_handle_interactions() no longer calls the pane menu, gear and dropdown click handlers")
    if not (menu < gear < panels):
        return fail("gui_ui.c: the pane menu click handler must run before the gear and the panel hit tests "
                    "(a click on a menu option would also grab the trigger level)")
    if "MOUSE_BUTTON_RIGHT" not in interactions or "gui_ui_handle_pane_right_click(app)" not in interactions:
        return fail("gui_ui.c: a right press no longer opens the pane menu")
    if "left_source" not in process or "right_source" not in process:
        return fail("panel_registry.c: process_config_panels() no longer feeds each pane from its own source")
    return 0


def check_panel_source_harness_post_build(gui_path: Path) -> int:
    """Build and run the per-pane source harness in the GUI's meson build
    directory. CI runs this suite, not meson test, and compiles only the
    named product targets, so the harness target is compiled here."""
    build_dir = gui_path.parent
    if not (build_dir / "build.ninja").exists():
        print("SKIP: panel source harness (not a meson build directory)")
        return 0
    meson = shutil.which("meson")
    if meson is None:
        if os.environ.get("GITHUB_ACTIONS", "").lower() == "true":
            return fail("meson is required to build the panel source harness")
        print("SKIP: panel source harness (meson not available)")
        return 0
    built = subprocess.run([meson, "compile", "-C", str(build_dir), "gui_panel_source_test"],
                           capture_output=True, text=True)
    if built.returncode != 0:
        return fail("panel source harness failed to build:\n"
                    f"{built.stdout.strip()[-2000:]}\n{built.stderr.strip()[-2000:]}")
    exe = build_dir / ("gui_panel_source_test.exe" if gui_path.suffix == ".exe" else "gui_panel_source_test")
    if not exe.exists():
        return fail(f"panel source harness was not built: {exe}")
    ran = subprocess.run([str(exe)], capture_output=True, text=True)
    if ran.returncode != 0:
        return fail(f"panel source harness failed:\n{ran.stdout.strip()}\n{ran.stderr.strip()}")
    print(ran.stdout.strip())
    return 0


def check_channel_gear_clearance(repo_root: Path) -> int:
    """Each row's gear button floats in its top-left panel right after that
    panel's title (panel_gear_offset_x), and the waveform leaves
    PANEL_GEAR_SLOT after "CH A"/"CH B" before its time/div label and before
    any overlay button. A fixed offset put the gear on top of time/div on
    wide panels. test/gui_waveform_overlay_harness.c checks the geometry
    (meson test gui_waveform_overlay); this pins the wiring."""
    base = repo_root / "misrc_tools/misrc_gui"
    try:
        ui = strip_c_comments(read_text(base / "ui/gui_ui.c"))
        osc = strip_c_comments(read_text(base / "visualization/gui_oscilloscope.c"))
        harness = read_text(repo_root / "misrc_tools/test/gui_waveform_overlay_harness.c")
    except OSError as exc:
        return fail(f"channel gear guard: cannot read a source file: {exc}")
    try:
        gear = extract_function_body(ui, "static void render_channel_gear(gui_app_t *app, int channel)")
    except RuntimeError as exc:
        return fail(f"gui_ui.c: {exc}")
    if "panel_gear_offset_x(" not in gear or ".offset = { gear_x, PANEL_GEAR_Y }" not in gear:
        return fail("gui_ui.c: render_channel_gear() no longer places the gear after the top-left panel's title")
    if not re.search(r"int div_x = ch_label_x \+ ch_label_w \+ PANEL_GEAR_SLOT \+ 8;", osc):
        return fail("gui_oscilloscope.c: time/div no longer leaves room for the channel gear after the label")
    if osc.count("channel_label_w + PANEL_GEAR_SLOT + 8") < 3:
        return fail("gui_oscilloscope.c: the Mode/Trig wrap and the Scale row no longer clear the channel gear")
    if "test_gear_clearance(&state);" not in harness:
        return fail("gui_waveform_overlay_harness.c: the gear clearance test is no longer run")

    # Clay_Raylib_Render wraps the pass in one rlScalef(ui_scale): panel bounds,
    # gui_ui_get_mouse_position() and gui_text_measure() share those units. The
    # overlay used to divide measured widths by the scale, which at 150% put
    # "Scale:"/"Mode:"/"Trig:" under their own buttons and the gear over "CH A".
    if "to_logical_w" in osc or re.search(r"1\.0f\s*/\s*gui_ui_get_scale_factor\(\)", osc):
        return fail("gui_oscilloscope.c: overlay geometry divides measured text by the UI scale again; "
                    "bounds, the mouse and text measurements are already in the same units")
    for test in ("test_scale_independence(&state);", "test_prefix_labels_clear_buttons(&state);"):
        if test not in harness:
            return fail(f"gui_waveform_overlay_harness.c: {test.split('(')[0]} is no longer run")
    return 0


def check_desktop_sized_cursor(repo_root: Path) -> int:
    """Both windows name the arrow cursor right after InitWindow. With raylib's
    default (no cursor) the X11 window inherits XWayland's root cursor, drawn
    at 1x: half the size of every other app on a 2x desktop. GLFW's standard
    cursor loads the theme at Xcursor.size instead."""
    base = repo_root / "misrc_tools/misrc_gui"
    for rel in ("core/misrc_gui.c", "input/gui_preview_v4l2.c"):
        try:
            src = strip_c_comments(read_text(base / rel))
        except OSError as exc:
            return fail(f"desktop-sized cursor guard: cannot read {rel}: {exc}")
        init = src.find("InitWindow(")
        if init < 0:
            return fail(f"{rel}: InitWindow( not found; the cursor guard needs updating")
        cursor = src.find("SetMouseCursor(MOUSE_CURSOR_ARROW);", init)
        if cursor < 0:
            return fail(f"{rel}: no SetMouseCursor(MOUSE_CURSOR_ARROW) after InitWindow; "
                        "the window falls back to the 1x X11 root cursor under XWayland")
        if src.count("SetMouseCursor(") != 1:
            return fail(f"{rel}: SetMouseCursor must be called exactly once "
                        "(raylib allocates a new GLFW cursor per call)")
    return 0


def check_exact_size_ui_text(repo_root: Path) -> int:
    """UI text is drawn from atlases rasterized at its on-screen pixel size and
    placed on whole pixels (gui_font.c), not minified from the 128 px atlas,
    which blurred every stem. Both embedded fonts must be registered, the pen
    must keep the measurement metrics (font_advance) so layout never moves, and
    anything the snapped path cannot draw falls back to the scaled path.
    gui_font_test.c covers the arithmetic; this pins the wiring."""
    base = repo_root / "misrc_tools/misrc_gui"
    try:
        gui_c = strip_c_comments(read_text(base / "core/misrc_gui.c"))
        font_c = strip_c_comments(read_text(base / "ui/gui_font.c"))
    except OSError as exc:
        return fail(f"exact-size UI text guard: cannot read a source file: {exc}")
    for font, data in (("fonts[0]", "inter_font_data"), ("fonts[1]", "space_mono_font_data")):
        if not re.search(r"gui_font_register_scalable\(\s*" + re.escape(font) + r"\s*,\s*" + data + r"\b", gui_c):
            return fail(f"misrc_gui.c: {font} is no longer registered with gui_font_register_scalable({font}, "
                        f"{data}, ...); its text is minified from the 128 px atlas again (blurred)")
    def body(name: str) -> str:
        match = re.search(r"\b" + re.escape(name) + r"\([^)]*\)\s*\{(?P<body>.*?)\n\}", font_c, re.S)
        return match.group("body") if match else ""

    draw = body("void gui_font_draw_text")
    if not draw or "font_draw_snapped(" not in draw:
        return fail("gui_font.c: gui_font_draw_text no longer tries the exact-size path (font_draw_snapped)")
    if "DrawTextEx(" not in draw or "DrawTextCodepoint(" not in draw:
        return fail("gui_font.c: gui_font_draw_text lost its scaled fallback (DrawTextEx / DrawTextCodepoint) "
                    "for unregistered fonts and non-uniform transforms")
    snapped = body("static bool font_draw_snapped")
    if not snapped or "DrawTextCodepoint(" not in snapped:
        return fail("gui_font.c: font_draw_snapped must draw a fallback-font glyph the scaled way (DrawTextCodepoint)")
    step = body("static bool font_snap_next")
    if not step or "font_advance(" not in step or "roundf(" not in step:
        return fail("gui_font.c: font_snap_next must advance the pen with font_advance (the measured metrics) "
                    "and round only the final placement; otherwise text widths no longer match layout")
    sized = body("static Font font_sized")
    if not sized or "rlDrawRenderBatchActive()" not in sized:
        return fail("gui_font.c: font_sized must draw the pending batch before unloading an evicted atlas")
    return 0


def check_ui_zoom_is_desktop_relative(repo_root: Path) -> int:
    """The UI zoom multiplies the desktop's own scale, so 100% is the size of
    every other app. It used to multiply physical pixels: on wm's 2x desktop
    100% was half size, and every zoom switched following off, which is how
    the live settings sat at 150% (three quarters) for weeks.
    gui_ui_scale_harness.c covers the arithmetic; this pins the wiring."""
    base = repo_root / "misrc_tools/misrc_gui"
    try:
        gui_c = strip_c_comments(read_text(base / "core/misrc_gui.c"))
        ui_c = strip_c_comments(read_text(base / "ui/gui_ui.c"))
        table_c = strip_c_comments(read_text(base / "core/gui_settings_table.c"))
    except OSError as exc:
        return fail(f"desktop-relative zoom guard: cannot read a source file: {exc}")

    for name, src in (("misrc_gui.c", gui_c), ("gui_ui.c", ui_c)):
        if re.search(r"ui_scale_auto\s*=\s*false", src):
            return fail(f"{name}: something sets ui_scale_auto = false again; the zoom is relative "
                        "to the desktop, so zooming must never stop following it")
    if "VersionInfoUiScaleMatch" in ui_c:
        return fail("gui_ui.c: the Match now button is back; Follow desktop already applies the desktop scale")

    init = gui_c.find("InitWindow(")
    apply_after_init = gui_c.find("gui_ui_apply_ui_scale(&app.settings);", init)
    detect_after_init = gui_c.find("gui_ui_set_desktop_scale_percent(", init)
    if init < 0 or apply_after_init < 0 or detect_after_init < 0 or detect_after_init > apply_after_init:
        return fail("misrc_gui.c: after InitWindow the desktop scale must be detected, then applied "
                    "with gui_ui_apply_ui_scale(&app.settings), before the window is sized")
    if gui_c.count("gui_ui_apply_ui_scale(&app.settings);") < 3:
        return fail("misrc_gui.c: startup, the zoom shortcuts and desktop following must each apply "
                    "the scale through gui_ui_apply_ui_scale")
    if "gui_ui_zoom_step_percent(app->settings.ui_zoom_percent" not in ui_c:
        return fail("gui_ui.c: the Settings stepper no longer steps ui_zoom_percent")

    try:
        apply_body = extract_function_body(ui_c, "void gui_ui_apply_ui_scale(gui_settings_t *settings)")
    except RuntimeError as exc:
        return fail(f"gui_ui.c: {exc}")
    for snippet, why in (
        ("gui_ui_scale_effective_percent(", "the effective scale is desktop x zoom"),
        ("settings->ui_scale_auto ?", "Follow desktop off counts the desktop as 1x"),
        ("settings->ui_scale_percent = gui_ui_scale_legacy_percent(", "ui_scale_percent is written on the old grid for rollback"),
    ):
        if snippet not in apply_body:
            return fail(f"gui_ui.c: gui_ui_apply_ui_scale lost '{snippet}' ({why})")

    if not re.search(r"if \(settings->ui_zoom_percent == 0\) \{\s*settings->ui_zoom_percent = GUI_UI_ZOOM_DEFAULT_PERCENT;\s*"
                     r"settings->ui_scale_auto = true;", table_c):
        return fail("gui_settings_table.c: gui_settings_post_load no longer starts a pre-zoom file at "
                    "100% of the desktop with Follow desktop on")
    return 0


def check_about_dialog_never_scrolls_sideways(repo_root: Path) -> int:
    """The About/settings window clips vertically only. Clay does not compress
    children along a clipped axis (clay.h, "don't compress children"), so a
    horizontal clip left every hint at its one-line width: the fork's rows
    overflowed the 680 max and a drag or tilt-wheel scrolled the window
    sideways, cutting off the label column."""
    try:
        ui = strip_c_comments(read_text(repo_root / "misrc_tools/misrc_gui/ui/gui_ui.c"))
        body = extract_function_body(ui, "static void render_version_info_window(gui_app_t *app)")
    except (OSError, RuntimeError) as exc:
        return fail(f"About dialog guard: {exc}")
    start = body.find('CLAY_ID("VersionInfoWindow")')
    end = body.find('CLAY_ID("VersionInfoHeader")', start)
    if start < 0 or end < 0:
        return fail("gui_ui.c: VersionInfoWindow/VersionInfoHeader not found; the About dialog guard needs updating")
    window_config = body[start:end]
    if ".vertical = true" not in window_config:
        return fail("gui_ui.c: VersionInfoWindow no longer clips (and scrolls) vertically")
    if re.search(r"\.horizontal\s*=\s*true", window_config):
        return fail("gui_ui.c: VersionInfoWindow clips horizontally again; Clay then never wraps its "
                    "hints and the window scrolls sideways over the label column")
    return 0


def check_net_capture_boundaries(repo_root: Path) -> int:
    """GDH: capture boundaries on the legacy /rf + /baseband streams. Since the
    v1.2.9 sync (Reece, 2026-12-12) the fanout is upstream's
    (net/gui_net_fanout.c: spool, RF-paced audio, per-capture byte counts) and
    the fork keeps three things around it. (1) The feeder: the buffer-manager
    write tap pushes every backend's RF and RF-stamped audio into it (upstream
    feeds it from the hsdaoh callback only). (2) The server's verdict:
    gui_net_end_capture publishes ended_capture_id / ended_capture_lost (source
    loss, or a failure stop noted by gui_net_note_failed_stop) BEFORE it ends
    the fanouts, and /stats carries it beside upstream's byte counts. (3) The
    client: upstream's client_stream_complete accepts a closed stream as
    complete when its bytes are all there, and the fork's hunk also refuses a
    capture the server reports lost (Reece, 2026-12-02: a clean server stop is
    "Session complete", a server-side failure is not). A sync that resolves
    gui_net.c toward upstream must keep all of it."""
    net_c = repo_root / "misrc_tools/misrc_gui/net/gui_net.c"
    capture_c = repo_root / "misrc_tools/misrc_gui/input/gui_capture.c"
    for required in (net_c, capture_c):
        if not required.exists():
            return fail(f"Net capture boundary guard source is missing: {required}")
    src = strip_c_comments(read_text(net_c))
    flat = re.sub(r"\s+", " ", src)

    if 'X-MISRC-Capture-Id: %" PRIu64' not in flat or "info.capture_id" not in flat:
        return fail("gui_net.c: the /rf and /baseband response no longer sends X-MISRC-Capture-Id "
                    "from the fanout subscription; the client then cannot tell one capture from the next")
    if '\\"capture_boundaries\\":true' not in flat or '\\"capture_id\\":%" PRIu64' not in flat:
        return fail("gui_net.c: /stats must advertise \"capture_boundaries\":true and the current "
                    "\"capture_id\"")
    if '\\"rf_ended_capture_bytes\\":%llu' not in flat:
        return fail("gui_net.c: /stats lost upstream's rf_ended_capture_bytes (the client's "
                    "byte-count completeness check reads it)")
    try:
        tap_body = extract_function_body(
            src, "static void server_write_tap(void *ctx, buffer_id_t id, const void *data, size_t bytes)")
    except RuntimeError:
        return fail("gui_net.c: server_write_tap() is missing (the fork's every-backend /rf feeder)")
    for needle in ("net_fanout_push(srv->rf, data, bytes)",
                   "net_fanout_push_stamped(srv->audio, data, bytes, net_fanout_write_pos(srv->rf))"):
        if needle not in tap_body:
            return fail(f"gui_net.c: server_write_tap() lost `{needle}`; every backend's RF and "
                        "RF-paced audio must reach the fanout")
    if "gui_net_tap_rf(" in flat or "gui_net_tap_audio(" in flat:
        return fail("gui_net.c: upstream's gui_net_tap_rf/audio came back; the write tap already "
                    "feeds the fanout, so a second producer would double every byte")
    try:
        end_body = extract_function_body(src, "void gui_net_end_capture(gui_app_t *app)")
    except RuntimeError:
        return fail("gui_net.c: gui_net_end_capture() is missing")
    for needle in ("net_next_capture_id()", "net_fanout_end_capture(srv->rf, capture_id)",
                   "net_fanout_end_capture(srv->audio, capture_id)", "s_tap_inflight"):
        if needle not in end_body:
            return fail(f"gui_net.c: gui_net_end_capture() lost `{needle}`; it must mint one id, end "
                        "both fanouts, and hold the tap in-flight count so server_stop() cannot free "
                        "them under it")
    lost_at = end_body.find("atomic_store(&srv->ended_capture_lost, lost)")
    end_at = end_body.find("net_fanout_end_capture(srv->rf, capture_id)")
    if lost_at < 0 or lost_at > end_at:
        return fail("gui_net.c: gui_net_end_capture() must publish ended_capture_lost before it ends "
                    "the fanouts (the client asks /stats the moment its stream reaches EOF)")
    cap_src = strip_c_comments(read_text(capture_c))
    try:
        stop_body = extract_function_body(cap_src, "void gui_app_stop_capture(gui_app_t *app)")
    except RuntimeError:
        return fail("gui_capture.c: gui_app_stop_capture() is missing")
    if "gui_net_end_capture(app)" not in stop_body:
        return fail("gui_capture.c: gui_app_stop_capture() no longer calls gui_net_end_capture(); "
                    "no stream would ever end at a capture stop")
    if "gui_net_tap_rf(" in cap_src or "gui_net_tap_audio(" in cap_src:
        return fail("gui_capture.c: the hsdaoh callback calls upstream's gui_net_tap_rf/audio again; "
                    "the buffer-manager write tap feeds the fanout")

    if '\\"ended_capture_id\\":%" PRIu64 ",\\"ended_capture_lost\\":%s' not in flat:
        return fail("gui_net.c: /stats no longer publishes ended_capture_id / ended_capture_lost")
    complete_at = src.find("static bool client_stream_complete(")
    if complete_at < 0:
        return fail("gui_net.c: upstream's client_stream_complete() is missing")
    complete_end = src.find("\n}\n", complete_at)
    complete_body = src[complete_at:complete_end if complete_end > 0 else len(src)]
    cflat = re.sub(r"\s+", " ", complete_body)
    if 'json_bool(stats, "ended_capture_lost", false)) return false;' not in cflat or \
            'json_uint64(stats, "ended_capture_id", 0) == capture_id' not in cflat:
        return fail("gui_net.c: client_stream_complete() no longer refuses a capture the server "
                    "reports lost; a server-side failure would record as complete on the client")
    if "ended_bytes != end_bytes" not in cflat:
        return fail("gui_net.c: client_stream_complete() lost upstream's byte-count check")
    for needle in ("bool failed_stop = atomic_exchange(&s_next_end_failed, false);",
                   "bool lost = failed_stop || loss_now != srv->loss_mark;"):
        if needle not in end_body:
            return fail(f"gui_net_end_capture() lost `{needle}`: a failure stop or source loss on the "
                        "server must reach legacy clients as a lost capture")
    gui_c = repo_root / "misrc_tools/misrc_gui/core/misrc_gui.c"
    if not gui_c.exists():
        return fail(f"Net capture boundary guard source is missing: {gui_c}")
    gui_flat = re.sub(r"\s+", " ", strip_c_comments(read_text(gui_c)))
    for anchor in ("gui_net_note_failed_stop(); gui_app_stop_capture(&app); app.reconnect_pending = false;",
                   "gui_net_note_failed_stop(); gui_app_stop_capture(&app); gui_app_clear_display(&app);"):
        if anchor not in gui_flat:
            return fail("misrc_gui.c: a failure stop (dropout/disk-guard/record-output, or the device "
                        f"timeout) no longer calls gui_net_note_failed_stop() first (`{anchor[:60]}...`)")
    if "gui_net_note_failed_stop(); gui_app_stop_capture(app);" not in flat:
        return fail("gui_net.c: the headless server's dropout stop no longer calls gui_net_note_failed_stop()")
    # Upstream's record path also counts a client recording lost whenever its
    # /rf stream is down at stop; the fork's hunk exempts a server capture end.
    rec_src = read_record_c(repo_root)
    try:
        tracking = extract_function_body(strip_c_comments(rec_src),
                                         "static void gui_record_check_source_tracking(const gui_app_t *app)")
    except RuntimeError:
        return fail("gui_record.c: gui_record_check_source_tracking() is missing")
    if "!gui_net_client_capture_ended_clean(app)" not in tracking:
        return fail("gui_record.c: gui_record_check_source_tracking() counts a server-ended capture as "
                    "client source loss again (the GDH `!gui_net_client_capture_ended_clean(app)` hunk is "
                    "gone); keep it on every sync")
    return 0


def check_net_query_runtime(repo_root: Path) -> int:
    """Compiles misrc_gui/net/gui_net_query.c standalone and runs the query,
    percent-decode and percent-encode cases the settings setter depends on: a
    value that decodes wrongly lands in a setting."""
    if not (sys.platform.startswith("linux") or sys.platform == "darwin"):
        print("SKIP: net query runtime guard (Linux/macOS only)")
        return 0
    cc = shutil.which("cc")
    if cc is None:
        if os.environ.get("GITHUB_ACTIONS", "").lower() == "true":
            return fail("C compiler 'cc' is required for the net query runtime guard")
        print("SKIP: net query runtime guard (cc not available)")
        return 0
    harness_path = repo_root / "misrc_tools/test/net_query_harness.c"
    query_path = repo_root / "misrc_tools/misrc_gui/net/gui_net_query.c"
    for required in (harness_path, query_path):
        if not required.exists():
            return fail(f"Net query guard source is missing: {required}")
    with tempfile.TemporaryDirectory(prefix="misrc_net_query_guard_") as temp_root:
        exe_path = Path(temp_root) / "net_query_guard"
        compile_cmd = [
            cc,
            "-std=c11",
            "-Wall",
            "-Wextra",
            "-Werror",
            "-D_POSIX_C_SOURCE=200809L",
            f"-I{query_path.parent}",
            str(harness_path),
            str(query_path),
            "-o",
            str(exe_path),
        ]
        if sys.platform == "darwin":
            compile_cmd.insert(3, "-D_DARWIN_C_SOURCE")
        built = subprocess.run(compile_cmd, capture_output=True, text=True)
        if built.returncode != 0:
            return fail(f"Net query harness failed to compile:\n{built.stderr.strip()}")
        ran = subprocess.run([str(exe_path)], capture_output=True, text=True)
        if ran.returncode != 0:
            return fail(
                "Net query harness failed:\n"
                f"{ran.stdout.strip()}\n{ran.stderr.strip()}"
            )
    return 0


def check_url_open_is_whitelisted(repo_root: Path) -> int:
    """raylib's OpenURL() builds a shell command and runs it through system(),
    rejecting only the single quote. Ctrl+click on a reader URL reaches it, and in
    LAN mode part of that URL is gethostname(), with reader_host a public field a
    future caller could wire to a hand-edited settings string. So every call site
    must sit behind the whitelist rather than trusting one blacklisted character.
    A second, unguarded OpenURL() added later is the regression this exists to
    catch."""
    gui_root = repo_root / "misrc_tools"
    call_sites = []
    for path in sorted(gui_root.rglob("*.c")) + sorted(gui_root.rglob("*.h")):
        if ".deps" in path.parts or "build" in path.parts:
            continue
        code = strip_c_comments(read_text(path))
        for m in re.finditer(r"\bOpenURL\s*\(", code):
            call_sites.append((path, code[: m.start()].count("\n") + 1, code, m.start()))

    if not call_sites:
        return fail(
            "no OpenURL() call site found; the Ctrl+click-to-open affordance is gone "
            "and this guard is guarding nothing"
        )
    if len(call_sites) != 1:
        where = ", ".join(f"{p.name}:{n}" for p, n, _, _ in call_sites)
        return fail(
            f"expected exactly one OpenURL() call site, found {len(call_sites)}: {where}. "
            "Each one hands a string to a shell; route them all through "
            "rtsp_url_is_safe_to_open() and update this guard deliberately."
        )

    path, lineno, code, offset = call_sites[0]
    # The whitelist must be the branch condition guarding this call, not merely
    # present somewhere in the file.
    window = code[max(0, offset - 400):offset]
    if "rtsp_url_is_safe_to_open" not in window:
        return fail(
            f"{path.name}:{lineno}: OpenURL() is not guarded by rtsp_url_is_safe_to_open(). "
            "Unvalidated text reaching OpenURL() reaches system()."
        )

    checker = strip_c_comments(read_text(path))
    m = re.search(r"static bool rtsp_url_is_safe_to_open\(const char \*url\)\s*\{(.*?)\n\}",
                  checker, re.S)
    if not m:
        return fail(f"{path.name}: rtsp_url_is_safe_to_open() is missing or its shape changed")
    body = m.group(1)
    for required, why in (
        ('"rtsp://"', "must require a scheme it built"),
        ('"http://"', "must require a scheme it built"),
        ("return false", "must reject by default rather than allow by default"),
    ):
        if required not in body:
            return fail(f"rtsp_url_is_safe_to_open() {why}; missing {required}")
    # Enumerate what the whitelist actually permits, rather than hunting for
    # specific bad characters. Blacklisting misses what it was not told about --
    # an earlier version of this guard looked for "*p == '\''" and sailed past
    # the escaped form the compiler actually sees.
    ALLOWED_PUNCTUATION = set(".-_:/")
    permitted = re.findall(r"\*p == '(\\.|[^'])'", body)
    if not permitted:
        return fail(
            "rtsp_url_is_safe_to_open() no longer names the punctuation it allows; "
            "this guard can no longer tell a URL from a shell command"
        )
    for ch in permitted:
        if ch not in ALLOWED_PUNCTUATION:
            return fail(
                f"rtsp_url_is_safe_to_open() permits {ch!r} in a URL that OpenURL() "
                f"hands to system(); only {''.join(sorted(ALLOWED_PUNCTUATION))} are safe there"
            )
    # The alphanumeric ranges carry the rest of the hostname and path.
    for rng in ("'a'", "'z'", "'A'", "'Z'", "'0'", "'9'"):
        if rng not in body:
            return fail(f"rtsp_url_is_safe_to_open() no longer bounds its {rng} range")
    return 0


def check_live_stream_readout_cannot_resize_the_panel(repo_root: Path) -> int:
    """The settings panel is CLAY_SIZING_FIT, so it measures itself from its
    contents. A label that changes every frame therefore re-measures the whole
    panel, and since the panel is centre-attached it grows and shrinks around the
    middle -- the window visibly breathes while a stream runs.

    The fix is that the live readout sits in a FIXED box. This pins that, because
    the regression is invisible in a diff: dropping the wrapper leaves working,
    correct-looking code that just happens to make the window pulse."""
    # Moved to the USB Reference Video dialog with the rest of the stream UI.
    ui = strip_c_comments(read_text(repo_root / "misrc_tools/misrc_gui/ui/gui_usbref_settings.c"))

    m = re.search(r'CLAY\(CLAY_ID\("RtspLiveBox"\),\s*\{(.*?)\}\)\s*\{', ui, re.S)
    if not m:
        return fail(
            "the RtspLiveBox wrapper is gone; the live stream readout is free to "
            "resize the settings panel again"
        )
    # The WIDTH specifically. The height is always fixed, so searching the whole
    # sizing clause for CLAY_SIZING_FIXED passes even when the width has been
    # loosened to FIT -- which is the only axis that matters here, and which
    # mutation testing caught this check sailing past.
    sizing = re.search(r"\.sizing\s*=\s*\{\s*([^,]+),", m.group(1))
    if not sizing:
        return fail("RtspLiveBox no longer states a sizing clause this guard can read")
    width = sizing.group(1).strip()
    if not width.startswith("CLAY_SIZING_FIXED"):
        return fail(
            f"RtspLiveBox width is {width}, not CLAY_SIZING_FIXED. Its text width "
            "then feeds back into a CLAY_SIZING_FIT panel and the window breathes "
            "as the numbers change."
        )
    return 0


def check_stream_password_is_strong_and_unleaked(repo_root: Path) -> int:
    """The stream password guards a customer's tape on a shared network, so two
    things must hold and neither is visible in a diff.

    It must be unguessable: rand() is seeded from the clock, and anyone who can
    see the stream exists already knows roughly when it started, so a password
    from rand() is worth very little. It must come from the kernel's CSPRNG.

    And it must not leak. The reader URLs are shown on screen, copied to the
    clipboard and opened with Ctrl+click; the ffmpeg argv is readable from
    /proc/<pid>/cmdline by any local user and is echoed into its log. A password
    in either would defeat the point of having one."""
    stream = strip_c_comments(read_text(repo_root / "misrc_tools/misrc_gui/streaming/gui_rtsp_stream.c"))

    gen = re.search(r"static bool rs_make_password\(char \*out, size_t cap\)\s*\{(.*?)\n\}",
                    stream, re.S)
    if not gen:
        return fail("rs_make_password() is missing or its shape changed")
    body = gen.group(1)

    if "getrandom" not in body:
        return fail("rs_make_password() does not use getrandom(); the stream password "
                    "must come from the kernel CSPRNG")
    if "/dev/urandom" not in body:
        return fail("rs_make_password() has no /dev/urandom fallback for a kernel "
                    "without getrandom()")
    # Word-boundaried: a bare "random(" substring also matches getrandom(),
    # which is the one call we require.
    for banned in ("rand", "srand", "random", "drand48", "lrand48", "GetTime"):
        if re.search(rf"\b{banned}\s*\(", body):
            return fail(
                f"rs_make_password() uses {banned}(). A clock-seeded or otherwise "
                "predictable source makes the password guessable from roughly when "
                "the stream started, which anyone who can see it already knows."
            )

    # Enough of it to be worth having: 16 draws from a 32-symbol alphabet is 80 bits.
    alpha = re.search(r'alphabet\[\]\s*=\s*"([^"]+)"', body)
    if not alpha or len(set(alpha.group(1))) < 32:
        return fail("the stream password alphabet is smaller than 32 distinct symbols")
    draws = re.search(r"unsigned char raw\[(\d+)\]", body)
    if not draws or int(draws.group(1)) < 12:
        return fail("the stream password draws fewer than 12 symbols; too short to "
                    "resist an offline guess")

    # It must not reach the reader URLs...
    urls = re.search(r"static void rs_fill_urls\(const gui_rtsp_stream_opts_t \*opts\)\s*\{(.*?)\n\}",
                     stream, re.S)
    if not urls:
        return fail("rs_fill_urls() is missing or its shape changed")
    for leak in ("password", "read_password"):
        if leak in urls.group(1):
            return fail(
                "rs_fill_urls() mentions the password. Those URLs are shown on "
                "screen, copied to the clipboard and opened via the shell -- a "
                "credential in them is a credential published."
            )

    # ...nor the ffmpeg command line.
    argv = re.search(r"static void rs_build_argv\(char \*argv\[\],(.*?)\n\}", stream, re.S)
    if not argv:
        return fail("rs_build_argv() is missing or its shape changed")
    for leak in ("password", "read_password"):
        if leak in argv.group(1):
            return fail(
                "rs_build_argv() mentions the password. argv is readable from "
                "/proc/<pid>/cmdline by any local user and lands in ffmpeg's log."
            )
    return 0


def check_bitrate_stepper_survives_a_reload(repo_root: Path) -> int:
    """The codec window's bitrate stepper and gui_settings.c's parser have to
    agree on what a legal value is, and they are written five hundred lines apart
    in different files.

    If the stepper can reach a value the parser rejects, the parser quietly
    substitutes the default -- so the setting appears to work, survives until the
    app is restarted, and then is silently something else. That is the same
    failure check_rtsp_settings_roundtrip exists for, one level down: not a
    missing site, but two sites that disagree."""
    # The stepper moved to the USB Reference Video dialog with the rest of the
    # streaming UI; the clamp it must agree with is still in the settings table.
    ui = strip_c_comments(read_text(repo_root / "misrc_tools/misrc_gui/ui/gui_usbref_settings.c"))
    settings = strip_c_comments(read_text(repo_root / "misrc_tools/misrc_gui/core/gui_settings_table.c"))

    bounds = {}
    for name in ("RTSP_BITRATE_MIN_KBPS", "RTSP_BITRATE_MAX_KBPS",
                 "RTSP_BITRATE_STEP_KBPS", "RTSP_BITRATE_DEFAULT_KBPS"):
        m = re.search(rf"#define\s+{name}\s+(\d+)", ui)
        if not m:
            return fail(f"gui_usbref_settings.c no longer defines {name}")
        bounds[name] = int(m.group(1))

    m = re.search(
        r"usbref_rtsp_bitrate_kbps\s*=\s*\(b == 0 \|\| \(b >= (\d+) && b <= (\d+)\)\)",
        settings)
    if not m:
        return fail("could not read the bitrate clamp in gui_settings_table.c; if its shape "
                    "changed, this guard must be updated with it")
    lo, hi = int(m.group(1)), int(m.group(2))

    if bounds["RTSP_BITRATE_MIN_KBPS"] < lo or bounds["RTSP_BITRATE_MAX_KBPS"] > hi:
        return fail(
            f"the bitrate stepper spans {bounds['RTSP_BITRATE_MIN_KBPS']}..."
            f"{bounds['RTSP_BITRATE_MAX_KBPS']} kbit/s but gui_settings.c only accepts "
            f"{lo}...{hi} on reload. A value outside that range is replaced by the "
            "default when the app restarts, so the setting appears to work and then "
            "silently is not what was chosen."
        )
    if bounds["RTSP_BITRATE_MIN_KBPS"] >= bounds["RTSP_BITRATE_MAX_KBPS"]:
        return fail("the bitrate stepper's minimum is not below its maximum")
    if bounds["RTSP_BITRATE_STEP_KBPS"] <= 0:
        return fail("the bitrate step is not positive; the stepper would not move")
    if not (bounds["RTSP_BITRATE_MIN_KBPS"] <= bounds["RTSP_BITRATE_DEFAULT_KBPS"]
            <= bounds["RTSP_BITRATE_MAX_KBPS"]):
        return fail(
            f"the default bitrate ({bounds['RTSP_BITRATE_DEFAULT_KBPS']}) is outside "
            "the stepper's own range, so the first click would jump rather than step"
        )
    return 0


def check_windows_packaging_assertions(workflow_path: Path) -> int:
    workflow_text = read_text(workflow_path)
    required_snippets = [
        "test \"$(find dist -maxdepth 1 -type f | wc -l)\" -eq 1",
        "test \"$(find dist -maxdepth 1 -name '*.exe' | wc -l)\" -eq 1",
        "objdump -p dist/MISRC.exe",
        "test \"$(objdump -p dist/MISRC.exe | awk '/^Subsystem[[:space:]]/ {print $2; exit}')\" = \"00000002\"",
        "assert_no_nonsystem_dlls()",
        "assert_no_nonsystem_dlls \"dist/MISRC.exe\"",
        "$ZipPath = \"Windows_MISRC_GUI_${{ steps.version.outputs.version }}_x86.zip\"",
        "Compress-Archive -Path @(\"dist/MISRC.exe\")",
        "if ($zip.Entries.Count -ne 1)",
        "$entry.FullName.Contains('/') -or $entry.FullName.Contains('\\')",
    ]
    for snippet in required_snippets:
        if snippet not in workflow_text:
            return fail(f"Workflow is missing required Windows packaging assertion: {snippet}")
    return 0

def check_android_packaging_assertions(workflow_path: Path) -> int:
    """Assert the android-apk CI job verifies the APK the same way local build-apk.sh does:
    - apksigner verify (signature integrity)
    - aapt2 dump badging sdkVersion:'30' + targetSdkVersion:'34' + package dev.misrc.gui
    - lib/arm64-v8a/libmisrc_gui.so present in the APK
    - libmisrc_gui.so is ARM aarch64 (not x86_64 host leak)
    - no host /usr/lib/x86_64 or /usr/local/lib leaked into the cross .so
    These mirror the local verification in android/build-apk.sh + the manual
    checks performed during the android-support branch development."""
    workflow_text = read_text(workflow_path)
    required_snippets = [
        "bash android/build-deps-android.sh",
        "bash android/gen-cross-file.sh",
        "meson setup --cross-file android/aarch64-linux-android.ini",
        "meson compile -C build-android misrc_gui",
        "test -f build-android/libmisrc_gui.so",
        "bash android/build-apk.sh",
        # The CI job invokes tools via $ANDROID_HOME variable-prefixed paths,
        # so assert on the tool-name substrings rather than bare "apksigner verify".
        "34.0.0/apksigner",
        "verify \"$APK\"",
        "34.0.0/aapt2",
        "dump badging",
        "sdkVersion:'30'",
        "targetSdkVersion:'34'",
        "package: name='dev.misrc.gui'",
        "lib/arm64-v8a/libmisrc_gui.so",
        "ARM aarch64",
        "/usr/lib/x86_64|/usr/local/lib",
    ]
    for snippet in required_snippets:
        if snippet not in workflow_text:
            return fail(f"Workflow is missing required Android packaging assertion: {snippet}")
    return 0

def check_release_artifact_naming_contract(repo_root: Path, workflow_path: Path) -> int:
    """Assert every release artifact filename follows
    <Platform>_MISRC_GUI_<version>_<arch>.<ext> with the platform name capitalized
    (Linux, Windows, macOS, Android), and that the lowercase v1.1.7 malform
    cannot regress.

    Regression (v1.1.7): Linux + Android release assets shipped as
    linux_MISRC_dev-..._arm64.zip / android_MISRC_dev-..._arm64.apk under tag
    v1.1.7 (lowercase prefix AND dev-named). This guard forbids the lowercase
    platform prefixes on release artifacts so the naming half of the malform is
    caught; check_release_version_resolution_contract covers the dev-name half.
    """
    workflow_text = read_text(workflow_path)
    required_snippets = [
        "workflow_dispatch:",
        "artifact_suffix: x86",
        "artifact_suffix: arm64",
        "APPIMAGE_NAME=\"Linux_MISRC_GUI_${BUILD_VERSION}_${{ matrix.artifact_suffix }}.AppImage\"",
        "ZIP_NAME=\"Linux_MISRC_GUI_${BUILD_VERSION}_${{ matrix.artifact_suffix }}.zip\"",
        "path: Linux_MISRC_GUI_*_${{ matrix.artifact_suffix }}.zip",
        "$ZipPath = \"Windows_MISRC_GUI_${{ steps.version.outputs.version }}_x86.zip\"",
        "path: Windows_MISRC_GUI_*_x86.zip",
        "$ZipPath = \"Windows_MISRC_GUI_${{ steps.version.outputs.version }}_arm64.zip\"",
        "path: Windows_MISRC_GUI_*_arm64.zip",
        "DMG_NAME=\"macOS_MISRC_GUI_${BUILD_VERSION}_universal.dmg\"",
        "path: macOS_MISRC_GUI_*_universal.dmg",
        "release-assets/**/Linux_MISRC_GUI_*_x86.zip",
        "release-assets/**/Linux_MISRC_GUI_*_arm64.zip",
        "release-assets/**/Windows_MISRC_GUI_*_x86.zip",
        "release-assets/**/Windows_MISRC_GUI_*_arm64.zip",
        "release-assets/**/macOS_MISRC_GUI_*_universal.dmg",
        "APK_ARM64=\"Android_MISRC_GUI_${TAG}_arm64.apk\"",
        "release-assets/**/Android_MISRC_GUI_*_arm64.apk",
    ]
    forbidden_snippets = [
        # Legacy pre-convention APK/shapes.
        "misrc_gui-${TAG}-android-arm64.apk",
        "release-assets/**/misrc_gui-*-android-arm64.apk",
        "misrc_gui-*-windows-x86_64.zip",
        "misrc_gui-*-macos-universal-app.tar.gz",
        "MISRC_*_windows_x86.zip",
        "MISRC_*_macos_universal.dmg",
        "MISRC_*_linux_x86.zip",
        "MISRC_*_linux_arm64.zip",
        "release-assets/**/misrc_gui-*-linux-x86_64.AppImage",
        "release-assets/**/misrc_gui-*-linux-arm64.AppImage",
        "release-assets/**/misrc_gui-*-windows-x86_64.zip",
        "release-assets/**/misrc_gui-*-macos-universal-app.tar.gz",
        "release-assets/**/MISRC_*_linux_x86.zip",
        "release-assets/**/MISRC_*_linux_arm64.zip",
        "release-assets/**/MISRC_*_windows_x86.zip",
        "release-assets/**/MISRC_*_macos_universal.dmg",
        "release-assets/**/Linux_MISRC_*_x86.zip",
        "release-assets/**/Linux_MISRC_*_arm64.zip",
        "release-assets/**/Windows_MISRC_*_x86.zip",
        "release-assets/**/Windows_MISRC_*_arm64.zip",
        "release-assets/**/macOS_MISRC_*_universal.dmg",
        "release-assets/**/Android_MISRC_*_arm64.apk",
        # Lowercase platform prefixes on release artifacts (v1.1.7 malform).
        "linux_MISRC_${BUILD_VERSION}",
        "windows_MISRC_${{ steps.version.outputs.version }}",
        "macos_MISRC_${BUILD_VERSION}",
        "android_MISRC_${TAG}",
        "release-assets/**/linux_MISRC_*_x86.zip",
        "release-assets/**/linux_MISRC_*_arm64.zip",
        "release-assets/**/windows_MISRC_*_x86.zip",
        "release-assets/**/windows_MISRC_*_arm64.zip",
        "release-assets/**/macos_MISRC_*_universal.dmg",
        "release-assets/**/android_MISRC_*_arm64.apk",
    ]
    for snippet in required_snippets:
        if snippet not in workflow_text:
            return fail(f"Workflow is missing required release artifact naming snippet: {snippet}")
    for snippet in forbidden_snippets:
        if snippet in workflow_text:
            return fail(f"Workflow still contains forbidden release artifact naming snippet: {snippet}")
    # The Android APK filename is produced by android/build-apk.sh (not the
    # workflow), so assert the capitalized convention there too.
    apk_script = repo_root / "android" / "build-apk.sh"
    if not apk_script.exists():
        return fail(f"android/build-apk.sh is missing: {apk_script}")
    apk_text = read_text(apk_script)
    if "Android_MISRC_GUI_${VERSION}_arm64.apk" not in apk_text:
        return fail(
            "android/build-apk.sh must name the APK Android_MISRC_GUI_${VERSION}_arm64.apk "
            "(capitalized platform prefix, matching the release convention)."
        )
    if "android_MISRC_${VERSION}_arm64.apk" in apk_text:
        return fail(
            "android/build-apk.sh still uses the lowercase android_MISRC_ prefix "
            "(v1.1.7 malform); use Android_MISRC_."
        )
    return 0


def check_release_download_link_contract(repo_root: Path, workflow_path: Path) -> int:
    """Assert the manifest-driven update pipeline wiring + contract.

    History: the updater built per-platform asset URLs from filename patterns
    compiled INTO the binary. v1.2.4 shipped patterns missing the "_GUI"
    infix while the workflow published <Platform>_MISRC_GUI_<tag>_<arch>.<ext>,
    so every platform's Download button 404'd; the class recurred whenever a
    compiled-in mapping drifted, and installed binaries could never be fixed
    retroactively (every fix needed a new release).

    The 2026-10-22 rework makes the failure class impossible by construction:
    - the manual button opens the releases PAGE (a page URL cannot 404 per
      platform),
    - a remote auto-patch manifest (update_manifest.json at the repo root,
      served from a fixed raw URL on main) defines the releases page, tag
      lookup, download base and per-platform asset patterns for EVERY
      installed app: a fix is a commit, not a release,
    - confirmed self-update (two-click) downloads + installs, archiving the
      old binary by RENAME (never deleted), gated off while capturing or
      recording.

    This guard pins: the manifest file + its structural contract, the
    app-side wiring (include, page button, confirm gate, capture gate,
    archive-not-delete rename), the absence of ANY compiled-in asset
    filename pattern, the updater unit test + meson wiring, and the live
    release_link_check.py CI test + its two workflow wirings.
    """
    gui_ui_c = repo_root / "misrc_tools" / "misrc_gui" / "ui" / "gui_ui.c"
    updater_h = repo_root / "misrc_tools" / "misrc_gui" / "core" / "gui_updater.h"
    updater_c = repo_root / "misrc_tools" / "misrc_gui" / "core" / "gui_updater.c"
    manifest_path = repo_root / "update_manifest.json"
    link_check = repo_root / "misrc_tools" / "test" / "release_link_check.py"
    updater_test = repo_root / "misrc_tools" / "test" / "gui_updater_test.c"
    meson_path = repo_root / "misrc_tools" / "meson.build"

    for path, label in [
        (gui_ui_c, "gui_ui.c"),
        (updater_h, "gui_updater.h"),
        (updater_c, "gui_updater.c"),
        (manifest_path, "update_manifest.json"),
        (link_check, "release_link_check.py"),
        (updater_test, "gui_updater_test.c"),
    ]:
        if not path.exists():
            return fail(f"Missing {label}: {path}")

    # 1. Repo manifest contract (full JSON parse; same acceptance rules as
    #    the app's gui_updater_parse_manifest_text + the live link check).
    try:
        manifest = json.loads(read_text(manifest_path))
    except json.JSONDecodeError as exc:
        return fail(f"update_manifest.json is not valid JSON: {exc}")
    if not isinstance(manifest, dict) or manifest.get("schema") != 1:
        return fail("update_manifest.json schema must be 1")
    for key in [
        "releases_page", "tag_lookup_url", "download_base_url",
        "asset_android", "asset_macos", "asset_windows_x86",
        "asset_windows_arm64", "asset_linux_x86", "asset_linux_arm64",
    ]:
        value = manifest.get(key)
        if not isinstance(value, str) or not value:
            return fail(f"update_manifest.json missing or empty key: {key}")
        if key in ("releases_page", "tag_lookup_url", "download_base_url"):
            if not value.startswith("https://"):
                return fail(f"update_manifest.json {key} must be https: {value}")
    for key in ["asset_android", "asset_macos", "asset_windows_x86",
                "asset_windows_arm64", "asset_linux_x86", "asset_linux_arm64"]:
        pattern = manifest[key]
        if "{tag}" not in pattern:
            return fail(f"update_manifest.json asset pattern must contain {{tag}}: {key}={pattern}")

    # 2. App-side constants + pipeline wiring.
    gui_text = read_text(gui_ui_c)
    updater_h_text = read_text(updater_h)
    updater_c_text = read_text(updater_c)

    for snippet, label in [
        ('#include "../core/gui_updater.h"', "the updater module include"),
        ("Releases Page", "the releases page button label"),
        ("VersionInfoInstallButton", "the install button"),
        ("s_update_install_armed", "the two-click confirm state"),
        ("Confirm install", "the armed confirm label"),
        ("gui_updater_fetch_manifest", "the manifest fetch in the check thread"),
        ("gui_updater_build_asset_url", "manifest-driven asset URL building"),
        ("gui_updater_install_asset", "the confirmed self-update install call"),
        ("Stop capture/recording before installing an update", "the capture/record install gate"),
    ]:
        if snippet not in gui_text:
            return fail(f"gui_ui.c update pipeline missing {label}: {snippet}")

    for snippet, label in [
        ("GUI_UPDATER_MANIFEST_URL", "the manifest URL macro"),
        ("https://raw.githubusercontent.com/harrypm/MISRC-GUI/main/update_manifest.json",
         "the fixed raw manifest URL"),
        ("GUI_UPDATER_RELEASES_PAGE_URL", "the releases page fallback constant"),
        ("https://github.com/harrypm/MISRC-GUI/releases/", "the releases page URL"),
        ("GUI_UPDATER_ARCHIVE_SUFFIX", "the archive suffix constant"),
        ("GUI_UPDATER_TAG_LOOKUP_URL", "the compiled tag-lookup fallback"),
    ]:
        if snippet not in updater_h_text:
            return fail(f"gui_updater.h missing {label}: {snippet}")

    for snippet, label in [
        ("GUI_UPDATER_MANIFEST_URL", "the manifest URL use in the fetch"),
        ("rename(target, archive_path)", "archive the old binary by rename"),
        ("rename(archive_path, target)", "restore the archived old binary on failure"),
        ("gui_updater_build_archive_path", "the archive path builder"),
    ]:
        if snippet not in updater_c_text:
            return fail(f"gui_updater.c missing {label}: {snippet}")

    # 3. Compiled-in asset filename patterns are FORBIDDEN anywhere in the
    #    app: asset naming lives ONLY in the remotely-patchable manifest, so
    #    the v1.2.4-class 404 bug is impossible by construction.
    for text, label in [(gui_text, "gui_ui.c"), (updater_c_text, "gui_updater.c"),
                        (updater_h_text, "gui_updater.h")]:
        for pattern in ["_MISRC_GUI_%s_", "_MISRC_%s_", "%s_arm64.apk",
                        "%s_universal.dmg", "%s_arm64.zip", "%s_x86.zip"]:
            if pattern in text:
                return fail(
                    f"{label} still contains a compiled-in release asset filename "
                    f"pattern ({pattern}) - asset naming must live ONLY in "
                    "update_manifest.json (the remotely-patchable manifest); "
                    "compiled-in patterns are the v1.2.4-class 404 bug"
                )

    # 4. Updater unit test + meson wiring.
    updater_test_text = read_text(updater_test)
    for snippet, label in [
        ("gui_updater_parse_manifest_text", "the manifest parse coverage"),
        ("gui_updater_compare_versions", "the version compare coverage"),
        ("gui_updater_build_archive_path", "the archive path coverage"),
        ("gui_updater_install_asset", "the install pipeline failure coverage"),
    ]:
        if snippet not in updater_test_text:
            return fail(f"gui_updater_test.c missing {label}: {snippet}")
    meson_text = read_text(meson_path)
    for snippet, label in [
        ("'misrc_gui/core/gui_updater.c'", "the updater module in the GUI build"),
        ("test('gui_updater'", "the updater unit test registered as a meson test"),
    ]:
        if snippet not in meson_text:
            return fail(f"misrc_tools/meson.build missing {label}: {snippet}")

    # 5. Live link check CI test + both workflow wirings.
    link_text = read_text(link_check)
    for snippet, label in [
        ("update_manifest.json", "the manifest file name"),
        ("raw.githubusercontent.com", "the live raw manifest fetch"),
        ("tag_lookup_url", "the manifest tag lookup"),
        ("releases_page", "the releases page check"),
        ("{tag}", "the {tag} placeholder"),
        ("--tag", "the release-job tag override"),
    ]:
        if snippet not in link_text:
            return fail(f"release_link_check.py missing {label}: {snippet}")
    workflow_text = read_text(workflow_path)
    for snippet, label in [
        ("release-link-check:", "the every-trigger link check job"),
        ("python3 misrc_tools/test/release_link_check.py", "the job's command"),
        ('release_link_check.py --tag "${{ steps.tag.outputs.tag }}"',
         "the release job's post-publish verification step"),
    ]:
        if snippet not in workflow_text:
            return fail(f"Workflow missing release download link check wiring ({label}): {snippet}")
    return 0


def check_update_cli_contract(repo_root: Path) -> int:
    """Assert the headless update CLI + its end-to-end automated test wiring.

    The updater pipeline (gui_updater.c) must be reachable WITHOUT the GUI
    (--check-update / --update-dry-run / --install-update --yes): the update
    flow has to be automatically testable, so the update_cli meson test drives
    the REAL built binary through every mode against a local test server
    (manifest + releases/latest redirect + asset zip, isolated HOME) -
    including the full confirmed install, the install refusal without --yes,
    and the old binary archived by rename (never deleted).

    Pins: the misrc_gui.c flags + runner + confirmation gate, the gui_updater
    manifest-source load (URL/file) + the loopback-http-only test carve-out,
    the update_cli test's assertions, the meson wiring (the captured
    misrc_gui_exe + test('update_cli')), and the README documentation.
    """
    gui_c_path = repo_root / "misrc_tools" / "misrc_gui" / "core" / "misrc_gui.c"
    updater_h = repo_root / "misrc_tools" / "misrc_gui" / "core" / "gui_updater.h"
    updater_c = repo_root / "misrc_tools" / "misrc_gui" / "core" / "gui_updater.c"
    update_cli_test = repo_root / "misrc_tools" / "test" / "update_cli_test.py"
    meson_path = repo_root / "misrc_tools" / "meson.build"
    readme_path = repo_root / "README.md"

    for path, label in [
        (gui_c_path, "misrc_gui.c"),
        (updater_h, "gui_updater.h"),
        (updater_c, "gui_updater.c"),
        (update_cli_test, "update_cli_test.py"),
        (meson_path, "meson.build"),
        (readme_path, "README.md"),
    ]:
        if not path.exists():
            return fail(f"Missing {label}: {path}")

    gui_text = read_text(gui_c_path)
    for snippet, label in [
        ("--check-update", "the check flag"),
        ("--update-dry-run", "the dry-run flag"),
        ("--install-update", "the install flag"),
        ("--update-manifest", "the manifest source override flag"),
        ("--yes", "the install confirmation flag"),
        ("gui_run_update_cli", "the headless update runner"),
        ("gui_updater_load_manifest_from", "the manifest source load"),
        ("update_available: ", "the update_available output key"),
        ("--install-update requires --yes", "the install confirmation gate"),
    ]:
        if snippet not in gui_text:
            return fail(f"misrc_gui.c headless update CLI missing {label}: {snippet}")

    for snippet, label in [
        ("gui_updater_load_manifest_from", "the manifest-source load declaration"),
    ]:
        if snippet not in read_text(updater_h):
            return fail(f"gui_updater.h missing {label}: {snippet}")

    updater_text = read_text(updater_c)
    for snippet, label in [
        ("gui_updater_load_manifest_from", "the manifest-source load implementation"),
        ("127.0.0.1", "the loopback-http-only test carve-out"),
    ]:
        if snippet not in updater_text:
            return fail(f"gui_updater.c missing {label}: {snippet}")

    test_text = read_text(update_cli_test)
    for snippet, label in [
        ("--check-update", "the check mode"),
        ("--update-dry-run", "the dry-run mode"),
        ("--install-update", "the install mode"),
        ("--yes", "the confirmation flag"),
        ("--update-manifest", "the manifest override"),
        ("releases/latest", "the tag redirect endpoint"),
        ('out["install"] == "ok"', "the install success assertion"),
        ("archived-", "the archive rename assertion"),
        ("never deleted", "the archive-not-delete assertion"),
    ]:
        if snippet not in test_text:
            return fail(f"update_cli_test.py missing {label}: {snippet}")

    meson_text = read_text(meson_path)
    for snippet, label in [
        ("test('update_cli'", "the update_cli meson test registration"),
        ("misrc_gui_exe = executable('misrc_gui'", "the captured misrc_gui exe the test drives"),
    ]:
        if snippet not in meson_text:
            return fail(f"misrc_tools/meson.build missing {label}: {snippet}")

    readme_text = read_text(readme_path)
    for snippet, label in [
        ("Headless update mode", "the README section"),
        ("--check-update", "the README check flag doc"),
        ("--install-update", "the README install flag doc"),
    ]:
        if snippet not in readme_text:
            return fail(f"README.md missing {label}: {snippet}")
    return 0


def check_release_version_resolution_contract(repo_root: Path, workflow_path: Path) -> int:
    """Assert release-context CI runs resolve the tag (never a dev string) and
    that a release can never ship a dev-named artifact under the tag.

    Regression (v1.1.7): the Linux job received an empty release_tag input and
    silently fell through to git-version.sh on a --no-tags --depth=1 shallow
    clone (-> dev-2026-08-25-c991f39), and the android-apk job had no
    version-resolution step and never passed MISRC_TOOLS_VERSION_OVERRIDE to
    build-apk.sh (which calls git-version.sh directly -> always dev-...,
    versionCode 1). Both shipped dev-named assets under tag v1.1.7.

    Requires:
      - misrc_tools/ci-resolve-version.sh exists, is executable, and contains
        the empty-release_tag hard-fail + the release+dev hard-fail.
      - every build job (linux, windows-x86, windows-arm64, macos, android)
        calls the shared resolver.
      - every build job exports MISRC_TOOLS_VERSION_OVERRIDE from the version
        step (Android especially: build-apk.sh reads it via git-version.sh).
      - the release job has the pre-upload 'no dev leak / tag-named' assertion.
    """
    resolver = repo_root / "misrc_tools" / "ci-resolve-version.sh"
    if not resolver.exists():
        return fail(f"Missing shared release/version resolver: {resolver}")
    if not os.access(resolver, os.X_OK):
        return fail("misrc_tools/ci-resolve-version.sh must be executable (chmod +x)")
    rv = read_text(resolver)
    for snippet in [
        "refs/tags/",
        "workflow_dispatch",
        "CI_CREATE_RELEASE",
        "CI_RELEASE_TAG",
        "release_tag input is empty",
        "release run resolved a dev version",
    ]:
        if snippet not in rv:
            return fail(f"misrc_tools/ci-resolve-version.sh is missing required snippet: {snippet}")

    wf = read_text(workflow_path)
    for snippet in [
        "CI_EVENT_NAME: ${{ github.event_name }}",
        "CI_CREATE_RELEASE: ${{ github.event.inputs.create_release }}",
        "CI_RELEASE_TAG: ${{ github.event.inputs.release_tag }}",
    ]:
        if snippet not in wf:
            return fail(f"Workflow is missing release-version-resolution env snippet: {snippet}")

    # The resolver must be invoked by all 5 build jobs (linux, windows-x86,
    # windows-arm64, macos, android).
    call_count = wf.count("misrc_tools/ci-resolve-version.sh")
    if call_count < 5:
        return fail(
            f"ci-resolve-version.sh must be called by all 5 build jobs (linux, "
            f"windows-x86, windows-arm64, macos, android); found {call_count} call(s)."
        )

    # All 5 build jobs must export MISRC_TOOLS_VERSION_OVERRIDE from the version
    # step. Android is the critical one: build-apk.sh calls git-version.sh
    # directly, so without the override it always yields dev-... on the shallow
    # clone (the v1.1.7 APK regression).
    override_count = wf.count("MISRC_TOOLS_VERSION_OVERRIDE: ${{ steps.version.outputs.version }}")
    if override_count < 5:
        return fail(
            f"All 5 build jobs must export MISRC_TOOLS_VERSION_OVERRIDE from the "
            f"version step (Android was missing this in the v1.1.7 regression); "
            f"found {override_count}."
        )

    # The release job must have the pre-upload assertion.
    if "Assert release assets are tag-named" not in wf:
        return fail(
            "Release job is missing the pre-upload 'Assert release assets are "
            "tag-named (no dev leak)' step."
        )
    if "*_MISRC_GUI_dev-*" not in wf:
        return fail("Release pre-upload assertion must match '*_MISRC_GUI_dev-*' dev-named artifacts.")
    return 0


def check_ci_only_tier_contract(deploy_workflow_path: Path) -> int:
    """The CI-only tier must stay wired, and must stay fail-closed.

    A change under .github/ alone produces a bit-identical binary, so since 2026-09-08 it
    runs this guard suite instead of the four-machine build. Two ways that goes wrong
    silently: the `guards` job is dropped or renamed, leaving such a change with NO check
    at all; or the fail-closed arm is lost, so an unclassifiable change (dispatch, force
    push, API error) takes the narrow path and skips the build it needed.
    """
    if not deploy_workflow_path.exists():
        return fail(f"Fork deploy workflow is missing: {deploy_workflow_path}")
    text = read_text(deploy_workflow_path)
    required = [
        # The classifier emits the tier, and run_everything forces it off.
        "ci_only=true",
        "ci_only=false",
        # The job that IS the tier's only check.
        "  guards:",
        "ci_guard_tests.py --static-only",
        "needs.changes.outputs.ci_only == 'true'",
        # The build and the tag bump must both stand down for it.
        "needs.changes.outputs.ci_only != 'true'",
    ]
    for snippet in required:
        if snippet not in text:
            return fail(f"CI-only tier contract is missing required snippet: {snippet}")
    # run_everything is the fail-closed path. Slice to the closing brace at its own
    # indentation, not the first "}" -- the body is full of "${GITHUB_OUTPUT}".
    body = text[text.index("run_everything() {") :]
    run_everything = body[: body.index("\n          }")]
    if 'echo "ci_only=false"' not in run_everything:
        return fail(
            "run_everything must force ci_only=false: an unclassifiable change may "
            "never take the narrow path and skip the build"
        )
    return 0


def check_promote_build_contract(repo_root: Path) -> int:
    """A tree is built and tested once: the PR keeps it, the merge run promotes it.

    Two ways it goes wrong silently. The workflow drops a gate, so a promoted build is
    rebuilt anyway (the duplicate this exists to remove) or, worse, a miss skips the build
    and installs nothing tested. Or promote-build.sh stops failing closed, so a stale or
    tampered entry is installed. The script half runs it against a scratch repository.
    """
    wf_path = repo_root / ".github/workflows/selfhosted-deploy.yml"
    script = repo_root / "scripts/gdh-ci/promote-build.sh"
    if not wf_path.exists() or not script.exists():
        return fail("promote-build contract: deploy workflow or scripts/gdh-ci/promote-build.sh is missing")
    text = read_text(wf_path)
    required = [
        # Only a push to main promotes: never a tag push or a redeploy dispatch, whose
        # whole point is a host whose libraries changed under the old build.
        "github.event_name == 'push' && github.ref == 'refs/heads/main'",
        "promote-build.sh restore",
        "promote-build.sh save",
        'echo "PROMOTED=true" >> "$GITHUB_ENV"',
        # The re-stamp and its proof that it took.
        "Re-stamp the promoted build",
        "Verify the promoted build's version",
        "git-version.sh",
        # A PR saves only after everything passed.
        "if: github.event_name == 'pull_request'",
    ]
    for snippet in required:
        if snippet not in text:
            return fail(f"promote-build contract: workflow is missing: {snippet}")
    # Every step that builds or tests the tree must stand down for a promoted build,
    # and none that the promoted build needs may.
    gated = [
        "Build vendored deps (hsdaoh + raylib)",
        "Build misrc_gui + CLI tools",
        "Build vendored deps (hsdaoh + libuvc + raylib, MSYS2)",
        "Build misrc_gui + CLI tools (MSYS2)",
        "Guard tests",
        "Guard tests (MSYS2)",
    ]
    for name in gated:
        m = re.search(r"- name: " + re.escape(name) + r"\n(?:.*\n){0,6}?\s+if: ([^\n]*)\n", text)
        if not m or "env.PROMOTED != 'true'" not in m.group(1):
            return fail(f"promote-build contract: step '{name}' is not gated on env.PROMOTED != 'true'")
    for name in ("Smoke test", "Static-link contract (MSYS2)"):
        start = text.find("- name: " + name + "\n")
        block = text[start : text.find("\n      - name:", start + 1)] if start >= 0 else ""
        if not block or "PROMOTED" in block:
            return fail(f"promote-build contract: step '{name}' must still run on a promoted build")

    bash = shutil.which("bash")
    git = shutil.which("git")
    if not bash or not git:
        print("promote-build contract: bash/git not found; skipped the script half")
        return 0
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        work = root / "w"
        work.mkdir()
        env = dict(os.environ, PROMOTE_STORE=str(root / "store"), PROMOTE_RUNNER="wm",
                   MISRC_DEPS_PREFIX=str(root / "deps"), GIT_CONFIG_GLOBAL=os.devnull,
                   GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t",
                   GIT_COMMITTER_EMAIL="t@t", EXE="")  # CI exports EXE=.exe on win0
        (root / "deps").mkdir()
        (root / "deps/.build-stamp").write_text("a")

        last_out = [""]

        def run(*cmd: str, **kw: str) -> int:
            e = dict(env, **kw)
            r = subprocess.run(list(cmd), cwd=work, env=e, stdout=subprocess.PIPE,
                               stderr=subprocess.STDOUT, universal_newlines=True)
            last_out[0] = r.stdout.strip()[-400:]
            return r.returncode

        def why() -> str:
            return f"[last output: {last_out[0]!r}] "

        def promote(*args: str, **kw: str) -> int:
            return run(bash, str(script), *args, **kw)

        run(git, "init", "-q")
        (work / "a.c").write_text("x")
        run(git, "add", ".")
        run(git, "commit", "-qm", "i")

        def make_build() -> None:
            (work / "b").mkdir(exist_ok=True)
            for n in ("misrc_gui", "misrc_capture", "misrc_extract"):
                (work / "b" / n).write_text(n)

        make_build()
        if promote("restore", "b") != 1:
            return fail(why() + "promote-build contract: restore hit with nothing saved")
        if promote("save", "b") != 0:
            return fail(why() + "promote-build contract: save failed")
        shutil.rmtree(work / "b")
        if promote("restore", "b") != 0 or not (work / "b/misrc_gui").exists():
            return fail(why() + "promote-build contract: restore missed a build saved for the same tree")
        if promote("restore", "b", PROMOTE_RUNNER="win0") != 1:
            return fail(why() + "promote-build contract: restore served another runner's build")
        (root / "deps/.build-stamp").write_text("b")
        if promote("restore", "b") != 1:
            return fail(why() + "promote-build contract: restore ignored a deps rebuild")
        (root / "deps/.build-stamp").write_text("a")
        stored = next((root / "store").glob("*/wm/build/misrc_gui"))
        stored.write_text("tampered")
        if promote("restore", "b") != 1:
            return fail(why() + "promote-build contract: restore served a build whose checksum changed")
        make_build()
        promote("save", "b")
        (work / "a.c").write_text("y")
        run(git, "commit", "-qam", "n")
        if promote("restore", "b") != 1:
            return fail(why() + "promote-build contract: restore served a build of a different tree")
    return 0


def check_build_workflow_entrypoint_contract(build_workflow_path: Path) -> int:
    if not build_workflow_path.exists():
        return fail(f"Build workflow entrypoint is missing: {build_workflow_path}")
    workflow_text = read_text(build_workflow_path)
    required_snippets = [
        "name: Build and release binary",
        "workflow_dispatch:",
        "create_release:",
        "release_tag:",
        "push:",
        # CI must also run on direct pushes to main (regression e34dce9: a
        # guard break was pushed straight to main and ran no CI for a day;
        # the tags-only push trigger never fired).
        "push:\n    branches:\n      - main\n",
        "    tags:\n      - 'v*'",
        "preflight-guard-tests:",
        "linux-appimage:",
        "windows-exe:",
        "macos-app-universal:",
        "android-apk:",
        "release:",
    ]
    for snippet in required_snippets:
        if snippet not in workflow_text:
            return fail(f"Build workflow entrypoint is missing required snippet: {snippet}")
    forbidden_snippets = [
        "uses: ./.github/workflows/release-sanity-build.yml",
    ]
    for snippet in forbidden_snippets:
        if snippet in workflow_text:
            return fail(f"Build workflow entrypoint still contains legacy reusable wrapper snippet: {snippet}")
    return 0


def check_no_capture_stability_clutter(workflow_path: Path) -> int:
    workflow_text = read_text(workflow_path)
    forbidden_workflow_snippets = [
        "bash misrc_tools/test/capture_stability_ci.sh",
        "capture-stability-${{ matrix.arch }}",
        "capture-stability-linux-${{ matrix.arch }}",
        "capture-stability-linux-x86_64",
        "capture-stability-linux-arm64",
        "capture-stability-windows",
        "capture-stability-macos-universal",
        "Upload capture stability logs",
        "Upload macOS capture stability logs",
        "Run capture stability loops",
    ]
    for snippet in forbidden_workflow_snippets:
        if snippet in workflow_text:
            return fail(f"Workflow still contains capture-stability Actions clutter snippet: {snippet}")
    return 0
def check_local_build_bootstrap_contract(repo_root: Path,
                                         dev_notes_path: Path,
                                         installation_md_path: Path) -> int:
    script_path = repo_root / "scripts/build-local.ps1"
    if not script_path.exists():
        return fail(f"Missing Windows local-build bootstrap script: {script_path}")
    script_text = read_text(script_path)
    required_script_snippets = [
        "param(",
        "BootstrapOnly",
        "NoAutoInstall",
        "python -m mesonbuild.mesonmain --version",
        "python -m pip install --user --upgrade meson ninja",
        "Add-PythonUserScriptsToPath",
    ]
    for snippet in required_script_snippets:
        if snippet not in script_text:
            return fail(f"build-local.ps1 is missing required bootstrap snippet: {snippet}")

    if not dev_notes_path.exists():
        return fail(f"Missing dev notes file for bootstrap contract: {dev_notes_path}")
    dev_notes_text = read_text(dev_notes_path)
    required_dev_notes_snippets = [
        "Windows local build bootstrap note",
        "pwsh -File scripts/build-local.ps1 -BootstrapOnly",
        "pwsh -File scripts/build-local.ps1",
        "python misrc_tools/test/ci_guard_tests.py --static-only",
    ]
    for snippet in required_dev_notes_snippets:
        if snippet not in dev_notes_text:
            return fail(f"Dev notes are missing local build bootstrap guidance: {snippet}")

    # The build/installation snippets live in INSTALLATION.md at the repo root
    # (the main README.md is app-use-only). misrc_tools/README.md points here.
    if not installation_md_path.exists():
        return fail(f"Missing INSTALLATION.md for bootstrap contract: {installation_md_path}")
    installation_text = read_text(installation_md_path)
    required_installation_snippets = [
        "scripts/build-local.ps1 -BootstrapOnly",
        "scripts/build-local.ps1",
    ]
    for snippet in required_installation_snippets:
        if snippet not in installation_text:
            return fail(f"INSTALLATION.md is missing local-build bootstrap snippet: {snippet}")
    return 0


def check_local_deps_cache_contract(repo_root: Path,
                                     workflow_path: Path,
                                     dev_notes_path: Path,
                                     installation_md_path: Path) -> int:
    """Assert the local==CI deps caching path is present and wired.

    Prevents silent removal of the deps scripts, stamp gate, build-local
    auto-invocation, CI actions/cache, or docs that describe the model.
    """
    deps_win = repo_root / "scripts/build-deps-windows.sh"
    deps_unix = repo_root / "scripts/build-deps-unix.sh"
    publish = repo_root / "scripts/publish-deps-cache.sh"
    build_local_ps1 = repo_root / "scripts/build-local.ps1"
    build_local_sh = repo_root / "scripts/build-local.sh"

    for path, label in [(deps_win, "build-deps-windows.sh"),
                        (deps_unix, "build-deps-unix.sh"),
                        (publish, "publish-deps-cache.sh"),
                        (build_local_sh, "build-local.sh")]:
        if not path.exists():
            return fail(f"Missing deps-cache contract script: {label} ({path})")

    deps_win_text = read_text(deps_win)
    deps_unix_text = read_text(deps_unix)
    for label, text in [("build-deps-windows.sh", deps_win_text),
                        ("build-deps-unix.sh", deps_unix_text)]:
        if "compute_stamp" not in text:
            return fail(f"{label} is missing the stamp-gate function 'compute_stamp'")
        if ".build-stamp" not in text:
            return fail(f"{label} is missing the stamp file path '.build-stamp'")
    if "v0.0.7" not in deps_win_text:
        return fail("build-deps-windows.sh is missing the pinned LIBUVC_REF v0.0.7")

    ps1_text = read_text(build_local_ps1)
    if "Invoke-DepsBuild" not in ps1_text:
        return fail("build-local.ps1 must auto-invoke the deps script via Invoke-DepsBuild (not bail at the deps gate)")
    if "build-deps-windows.sh" not in ps1_text:
        return fail("build-local.ps1 must reference build-deps-windows.sh")

    sh_text = read_text(build_local_sh)
    if "build-deps-unix.sh" not in sh_text:
        return fail("build-local.sh must reference build-deps-unix.sh")

    workflow_text = read_text(workflow_path)
    if "actions/cache@v6" not in workflow_text:
        return fail("build.yml is missing actions/cache@v6 for deps caching")
    if "deps cache hit" not in workflow_text:
        return fail("build.yml is missing the deps cache-hit guard ('deps cache hit')")
    if "v0.0.7" not in workflow_text:
        return fail("build.yml must pin libuvc to v0.0.7 (parity with build-deps-windows.sh)")

    dev_notes_text = read_text(dev_notes_path)
    required_dev_snippets = [
        "Vendored deps caching",
        "build-deps-windows.sh",
        "actions/cache@v4",
        "publish-deps-cache.sh",
    ]
    for snippet in required_dev_snippets:
        if snippet not in dev_notes_text:
            return fail(f"Dev notes are missing deps-cache contract snippet: {snippet}")

    # The Vendored deps caching model section lives in the repo-root
    # INSTALLATION.md (misrc_tools/README.md only points here); the
    # parameter is named for the file it actually receives.
    installation_text = read_text(installation_md_path)
    required_installation_snippets = [
        "Vendored deps caching model",
        "build-deps-windows.sh",
        "build-deps-unix.sh",
        "publish-deps-cache.sh",
    ]
    for snippet in required_installation_snippets:
        if snippet not in installation_text:
            return fail(f"INSTALLATION.md is missing deps-cache contract snippet: {snippet}")
    return 0


def check_local_guard_gate_contract(repo_root: Path) -> int:
    """The local build scripts must run the static CI guard tests before any
    build work, and direct pushes to main must run CI. Regression e34dce9:
    guarded libFLAC struct members (decoder_a/b, io_a/b) were referenced
    outside the guard in gui_playback.c; local builds passed because the
    guard tests were never run locally, and the direct push to main ran no
    CI (the push trigger was tags-only), so the break surfaced only when a
    manually dispatched workflow run failed a day later."""
    ps1_path = repo_root / "scripts/build-local.ps1"
    sh_path = repo_root / "scripts/build-local.sh"
    workflow_path = repo_root / ".github/workflows/build.yml"
    for path in (ps1_path, sh_path, workflow_path):
        if not path.exists():
            return fail(f"Missing local guard-gate contract file: {path}")
    for label, script_path in [("build-local.ps1", ps1_path), ("build-local.sh", sh_path)]:
        text = read_text(script_path)
        if "misrc_tools/test/ci_guard_tests.py" not in text:
            return fail(f"{label} must run the static CI guard tests before building")
        if "--static-only" not in text:
            return fail(f"{label} must run the guard in --static-only mode (the documented local mode)")
        if "CI guard tests failed" not in text:
            return fail(f"{label} must FAIL the build when the CI guard tests fail ('CI guard tests failed')")
    workflow_text = read_text(workflow_path)
    push_main = "push:\n    branches:\n      - main\n"
    tags = "    tags:\n      - 'v*'"
    if push_main not in workflow_text or tags not in workflow_text:
        return fail(
            "build.yml must run CI on direct pushes to main (push: branches: [main] "
            "alongside the v* tags trigger); a tags-only push trigger let a guard "
            "break reach main with no CI (regression e34dce9)"
        )
    return 0


def check_playback_drag_drop_contract(repo_root: Path) -> int:
    """The playback drag-and-drop wiring (2026-10-20, the full-capture-set
    loading feature: RF per channel zone + clockgen audio in one drop).

    - The main loop polls the raylib drop event exactly once and routes it
      through the logical pointer wrapper (never a second raw
      GetMousePosition call - the UI scale integration contract allows
      exactly one call site, in gui_ui.c).
    - gui_playback owns the drop handler + the position-synced audio feed
      (the monitor queue push + the seek/loop flush + the prepare-time open
      + the release).
    - gui_audio implements the playback push/flush queue API.
    - The audio file setting persists (save + load) and the settings panel
      shows + clears it.
    """
    gui_c_path = repo_root / "misrc_tools/misrc_gui/core/misrc_gui.c"
    gui_c = read_text(gui_c_path)
    for snippet, label in [
        ("IsFileDropped()", "the per-frame drop poll"),
        ("LoadDroppedFiles()", "the dropped-files load"),
        ("UnloadDroppedFiles(", "the dropped-files unload"),
        ("gui_playback_handle_dropped_files(", "the drop handler call"),
        ("gui_ui_get_mouse_position()", "the logical drop point (wrapper)"),
    ]:
        if snippet not in gui_c:
            return fail(f"misrc_gui.c drag-and-drop wiring is missing {label}: {snippet}")
    if "GetMousePosition()" in gui_c:
        return fail(
            "misrc_gui.c must not call GetMousePosition() directly (the UI scale "
            "integration contract allows exactly one call site, in gui_ui.c)"
        )
    pb_h = read_text(repo_root / "misrc_tools/misrc_gui/input/gui_playback.h")
    if "gui_playback_handle_dropped_files" not in pb_h:
        return fail("gui_playback.h must declare gui_playback_handle_dropped_files")
    pb_c = read_text(repo_root / "misrc_tools/misrc_gui/input/gui_playback.c")
    for snippet, label in [
        ("gui_playback_audio_feed(", "the position-synced audio feed"),
        ("gui_audio_push_playback(", "the monitor queue push"),
        ("gui_audio_reset_playback_queue()", "the seek/loop queue flush"),
        ("gui_playback_audio_open(", "the prepare-time audio source open"),
        ("gui_playback_audio_destroy(", "the audio source release"),
        ("PLAYBACK_AUDIO_FEED_LOOKAHEAD_MS", "the feed lookahead contract"),
        ("gui_playback_drop_zone(", "the panel-zone mapping"),
        ("gui_playback_classify_drop(", "the content classifier"),
        # Kept-slot self-heal (2026-12-12): a stale saved channel file must
        # never veto a fresh drop; the worker re-validates kept slots with the
        # same classifier and apply clears the unreadable ones.
        ("drop_stale_cleared", "the kept-slot stale clear"),
        ("drop_remote", "the remote-mode kept-path exemption"),
    ]:
        if snippet not in pb_c:
            return fail(f"gui_playback.c drag-and-drop is missing {label}: {snippet}")
    audio_c = read_text(repo_root / "misrc_tools/misrc_gui/output/gui_audio.c")
    audio_h = read_text(repo_root / "misrc_tools/misrc_gui/output/gui_audio.h")
    if "gui_audio_push_playback" not in audio_h:
        return fail("gui_audio.h must declare gui_audio_push_playback")
    if "gui_audio_reset_playback_queue" not in audio_h:
        return fail("gui_audio.h must declare gui_audio_reset_playback_queue")
    if "void gui_audio_push_playback(" not in audio_c:
        return fail("gui_audio.c must implement gui_audio_push_playback")
    if "void gui_audio_reset_playback_queue(void)" not in audio_c:
        return fail("gui_audio.c must implement gui_audio_reset_playback_queue")
    app_h = read_text(repo_root / "misrc_tools/misrc_gui/core/gui_app.h")
    # GDH fork: gui_settings_t lives in gui_settings.h (included by gui_app.h)
    # and persists through one descriptor-table row, which is both the save
    # and the load path. Upstream's layout keeps its own two-reference rule.
    table_path = repo_root / "misrc_tools/misrc_gui/core/gui_settings_table.c"
    settings_h_path = repo_root / "misrc_tools/misrc_gui/core/gui_settings.h"
    if table_path.exists() and '#include "gui_settings.h"' in app_h:
        if "playback_audio_file[" not in read_text(settings_h_path):
            return fail("gui_settings.h settings must carry playback_audio_file")
        rows = re.findall(r'GS_\w+\s*\(\s*"playback_audio_file"', read_text(table_path))
        if len(rows) != 1:
            return fail(
                "gui_settings_table.c must persist playback_audio_file in exactly one "
                f"row (the save and the load path; found {len(rows)})"
            )
    else:
        if "playback_audio_file[" not in app_h:
            return fail("gui_app.h settings must carry playback_audio_file")
        settings_c = read_text(repo_root / "misrc_tools/misrc_gui/core/gui_settings.c")
        if settings_c.count('"playback_audio_file"') != 2:
            return fail(
                "gui_settings.c must persist playback_audio_file in BOTH the save "
                "and the load paths (found "
                + str(settings_c.count('"playback_audio_file"'))
                + " of 2 key references)"
            )
    ui_c = read_text(repo_root / "misrc_tools/misrc_gui/ui/gui_ui.c")
    if "PlaybackFileClearAudio" not in ui_c:
        return fail("gui_ui.c must show + clear the playback audio file row")
    return 0


def check_drop_obeys_recording_locks(repo_root: Path) -> int:
    """A playback drag-and-drop stops whatever is running and starts
    playback, so it obeys the Disconnect locks (v1.2.6 sync, 2026-10-21):
    refused while this machine records or finalizes and on a net client
    (whose stop goes to the server), and the handler stops the capture with
    the CURRENT device still selected. gui_app_stop_capture picks its backend
    from app->selected_device, so selecting Playback first ended the
    recording and left a live CXADC/MISRC capture running that neither
    Disconnect nor exit could stop."""
    gui_c = strip_c_comments(read_text(repo_root / "misrc_tools/misrc_gui/core/misrc_gui.c"))
    at = gui_c.find("IsFileDropped()")
    call = gui_c.find("gui_playback_handle_dropped_files(", at)
    if at < 0 or call < 0:
        return fail("misrc_gui.c: the drop poll or the drop handler call was not found")
    site = gui_c[at:call]
    if "app.is_recording" not in site or "gui_record_is_finalizing()" not in site:
        return fail("misrc_gui.c: a file drop is not refused while recording or finalizing")
    if "gui_net_is_client(&app)" not in site:
        return fail("misrc_gui.c: a file drop is not refused on a net client")
    pb_c = strip_c_comments(read_text(repo_root / "misrc_tools/misrc_gui/input/gui_playback.c"))
    start = pb_c.find("bool gui_playback_handle_dropped_files(")
    end = pb_c.find("\n}", start)
    if start < 0 or end < 0:
        return fail("gui_playback.c: gui_playback_handle_dropped_files not found")
    body = pb_c[start:end]
    # Upstream v1.2.8 loads a drop asynchronously: the handler queues a load
    # job and gui_playback_apply_drop (run when the load finishes) does the
    # stop + select. Check whichever function holds them.
    if "gui_app_stop_capture(app)" not in body:
        start = pb_c.find("static bool gui_playback_apply_drop(")
        end = pb_c.find("\n}", start)
        if start < 0 or end < 0:
            return fail("gui_playback.c: the drop handler no longer stops the capture, and "
                        "gui_playback_apply_drop (where v1.2.8 moved it) was not found")
        body = pb_c[start:end]
    stop = body.find("gui_app_stop_capture(app)")
    select = body.find("app->selected_device = ")
    if stop < 0 or select < 0:
        return fail("gui_playback.c: the drop handler no longer stops the capture or selects Playback")
    if select < stop:
        return fail(
            "gui_playback.c: the drop handler selects Playback before stopping the capture, so "
            "gui_app_stop_capture dispatches to the Playback backend and the live capture keeps running"
        )
    return 0


def check_windows_modal_resize_contract(repo_root: Path) -> int:
    """The Windows modal move/size render driver (2026-10-20, backlog item
    2: the window froze during move/resize because DefWindowProc's modal
    loop blocked raylib's event poll for the whole drag).

    - The Windows-only module subclasses the GLFW window proc, drives a
      WM_TIMER render frame between WM_ENTERSIZEMOVE and WM_EXITSIZEMOVE,
      and passes everything to the original proc (CallWindowProcW). The
      module itself never polls events.
    - misrc_gui.c registers the render-only modal frame + installs the
      driver before the main loop and shuts it down before cleanup; the
      modal frame body is the frame tail core WITHOUT event polling or the
      normal frame tail (a nested PeekMessage inside DefWindowProc's modal
      loop is reentrancy).
    - meson compiles the module only on windows/cygwin; the header provides
      no-op stubs for the other platforms (no modal loop there).
    """
    modal_c_path = repo_root / "misrc_tools/misrc_gui/core/gui_win32_modal.c"
    modal_h_path = repo_root / "misrc_tools/misrc_gui/core/gui_win32_modal.h"
    for path in (modal_c_path, modal_h_path):
        if not path.exists():
            return fail(f"Missing the Windows modal render driver file: {path}")
    modal_c = read_text(modal_c_path)
    for snippet, label in [
        ("WM_ENTERSIZEMOVE", "the modal-loop entry"),
        ("WM_EXITSIZEMOVE", "the modal-loop exit"),
        ("WM_TIMER", "the timer-driven frame"),
        ("SetTimer(", "the timer start"),
        ("KillTimer(", "the timer stop"),
        ("CallWindowProcW(", "the original-proc passthrough"),
        ("SetWindowLongPtrW(", "the window-proc subclass"),
        ("GetWindowHandle()", "the raylib window handle"),
    ]:
        if snippet not in modal_c:
            return fail(f"gui_win32_modal.c is missing {label}: {snippet}")
    if "PollInputEvents" in modal_c or "glfwPollEvents" in modal_c:
        return fail(
            "gui_win32_modal.c must never poll events itself (the modal frame "
            "callback renders only - a nested PeekMessage inside DefWindowProc's "
            "modal loop is reentrancy)"
        )
    gui_c = read_text(repo_root / "misrc_tools/misrc_gui/core/misrc_gui.c")
    for snippet, label in [
        ("gui_win32_modal_set_frame(app_modal_frame", "the modal frame registration"),
        ("gui_win32_modal_install()", "the driver install"),
        ("gui_win32_modal_shutdown()", "the driver shutdown"),
        ("app_build_render_commands(", "the shared Clay layout build"),
    ]:
        if snippet not in gui_c:
            return fail(f"misrc_gui.c modal-loop wiring is missing {label}: {snippet}")
    frame_body = func_body_from(gui_c, "static void app_modal_frame(void *ctx)")
    for snippet in [
        "rlDrawRenderBatchActive()",
        "SwapScreenBuffer()",
        "Clay_SetLayoutDimensions",
        "gui_audio_update_playback",
        "app_build_render_commands",
    ]:
        if snippet not in frame_body:
            return fail(
                f"the modal frame body is missing {snippet} "
                "(render core without polling)"
            )
    for forbidden in ["EndDrawing()", "PollInputEvents"]:
        if forbidden in frame_body:
            return fail(
                f"the modal frame must NOT contain {forbidden} "
                "(no event polling / FPS wait inside the modal loop)"
            )
    modal_h = read_text(modal_h_path)
    if "static inline bool gui_win32_modal_install" not in modal_h:
        return fail(
            "gui_win32_modal.h must provide no-op stubs for non-Windows platforms"
        )
    meson = read_text(repo_root / "misrc_tools/meson.build")
    if "misrc_gui/core/gui_win32_modal.c" not in meson:
        return fail(
            "meson.build must compile gui_win32_modal.c on the windows/cygwin "
            "source list"
        )
    return 0


def check_secam_mode_contract(repo_root: Path) -> int:
    """The SECAM FM-chroma mode (2026-10-20, backlog item 4): the tbc-tools
    secamdecoder pipeline (libchromadec v0.1.0 parameters) ported to the
    streaming real-time per-line decode.

    - Parameters VERBATIM from the reference (pinned below): the nominal
      carriers (272/282 fH), deviations, scales, bell centre, LF break,
      combined band, calibration gates, the exact 10*fH pair split, the
      deviation rails, the killer ratio, the colour-diff LPF.
    - The pipeline stages + the field-commit + the ident ladder + the
      concealment are wired in gui_cvbs.c; the mode is user-selectable
      through the CVBS System dropdown's SECAM entry (2026-10-20, the
      same 0/1/2 value space as gui_cvbs_set_format) and the dormant
      tape-format selection, gated on colour AUTO + PLL lock.
    - The harness carries the numeric port contract (the time-domain
      filters vs the reference closed forms) + synthetic SECAM decode
      contracts (studio block, converter offset, LF pre-correction).
    """
    cvbs_c = read_text(repo_root / "misrc_tools/misrc_gui/signal/gui_cvbs.c")
    verbatim = [
        ("4250000.0", "the D'b rest carrier (272 fH)"),
        ("4406250.0", "the D'r rest carrier (282 fH)"),
        ("230000.0", "the D'B deviation"),
        ("280000.0", "the D'R deviation"),
        ("1.505", "the D'B scale"),
        ("-1.902", "the D'R scale"),
        ("4286000.0", "the bell centre"),
        ("85000.0", "the LF pre-correction break"),
        ("450000.0", "the combined band flat"),
        ("580000.0", "the combined band stop"),
        ("78125.0", "the exact 10*fH pair split"),
        ("90000.0", "the calibration min separation"),
        ("230000.0", "the calibration max separation"),
        ("350000.0", "the calibration max carrier offset"),
        ("10000.0", "the recentre threshold"),
        ("0.25", "the colour killer ratio"),
        ("1600000.0", "the colour-diff LPF pass"),
        ("1950000.0", "the colour-diff LPF stop"),
        ("4.0/5.0", "the discriminator tap 4/5"),
        ("-1.0/280.0", "the discriminator tap -1/280"),
        ("2.032062", "the D'B->U matrix constant"),
        ("1.139883", "the D'R->V matrix constant"),
    ]
    for value, label in verbatim:
        if value not in cvbs_c:
            return fail(f"gui_cvbs.c SECAM parameters: missing {label} ({value})")
    wiring = [
        ("cvbs_secam_decode_line(", "the per-line FM decode"),
        ("cvbs_secam_field_commit(decoder)", "the field-boundary commit"),
        ("cvbs_secam_bell_apply", "the cloche application"),
        ("cvbs_secam_build_filters", "the filter builder"),
        ("g_secam_diff_taps", "the discriminator taps"),
        ("CVBS_FORMAT_SECAM", "the SECAM format gate"),
        ("dr_on_even", "the identification state"),
        ("bottle", "the bottles ident cross-check"),
        ("noise_mad", "the concealment noise term"),
        ("one-line hold", "the causal hold"),
        ("\"PAL\", \"NTSC\", \"SECAM\"", "the System selector options"),
        ("gui_cvbs_set_format(decoder, i)", "the System dropdown click wiring"),
        ("gui_cvbs_get_secam_diag(decoder", "the OSD Stats SECAM diag readout"),
    ]
    for snippet, label in wiring:
        if snippet.lower() not in cvbs_c.lower():
            return fail(f"gui_cvbs.c SECAM wiring: missing {label} ({snippet})")
    cvbs_h = read_text(repo_root / "misrc_tools/misrc_gui/signal/gui_cvbs.h")
    if "cvbs_secam_state_t" not in cvbs_h:
        return fail("gui_cvbs.h must declare the SECAM state struct")
    if "gui_cvbs_get_secam_diag" not in cvbs_h:
        return fail("gui_cvbs.h must declare gui_cvbs_get_secam_diag")
    if "system_options_rect[3]" not in cvbs_h:
        return fail("gui_cvbs.h must size the System selector dropdown for the three PAL/NTSC/SECAM options")
    test_c = read_text(repo_root / "misrc_tools/test/gui_cvbs_test.c")
    for snippet, label in [
        ("ref_bell_mag", "the reference bell closed form"),
        ("ref_inverse_lf_mag", "the reference de-emphasis closed form"),
        ("run_secam_numeric_match", "the numeric port contract"),
        ("run_secam_bars", "the synthetic decode contracts"),
        ("gen_secam(", "the synthetic SECAM generator"),
        ("105000.0", "the converter-offset variant"),
        ("pre_correct", "the LF pre-correction variant"),
    ]:
        if snippet not in test_c:
            return fail(f"gui_cvbs_test.c SECAM harness: missing {label} ({snippet})")
    return 0


def func_body_from(source: str, signature: str) -> str:
    """Return the text of the function whose definition starts at
    `signature`, from the signature up to the next column-0 closing brace.
    All target functions keep nested braces indented, so this is exact."""
    start = source.find(signature)
    if start < 0:
        raise RuntimeError(f"Function signature not found: {signature!r}")
    end = source.find("\n}", start)
    if end < 0:
        raise RuntimeError(f"Function end not found for: {signature!r}")
    return source[start:end]


def check_raw_direct_passthrough_contract(repo_root: Path) -> int:
    """Static contract for the direct native RAW passthrough path (CXADC,
    FLAC off, no resampling): tap placement before the A/B pairing
    truncation, shared eligibility predicate, naming by content
    (.u8/.u16 direct, .s8/.s16 converted), single producer per record
    ring, and the start/stop tap handshakes."""
    record_c = read_record_c(repo_root)
    record_h = read_text(repo_root / "misrc_tools/misrc_gui/output/gui_record.h")
    direct_c = read_text(repo_root / "misrc_tools/misrc_gui/output/gui_record_direct.c")
    cxadc_c = read_text(repo_root / "misrc_tools/misrc_gui/input/gui_cxadc.c")
    cxadc_h = read_text(repo_root / "misrc_tools/misrc_gui/input/gui_cxadc.h")
    extract_c = read_text(repo_root / "misrc_tools/misrc_gui/processing/gui_extract.c")
    extract_h = read_text(repo_root / "misrc_tools/misrc_gui/processing/gui_extract.h")
    settings_c = read_text(repo_root / "misrc_tools/misrc_gui/core/gui_settings_table.c")
    meson = read_text(repo_root / "misrc_tools/meson.build")
    harness_c = read_text(repo_root / "misrc_tools/test/gui_record_direct_harness.c")

    required_snippets = [
        (direct_c, "atomic_fetch_add(&ctx->tap_inflight, 1);", "producer marks in-flight"),
        (direct_c, "atomic_load(&ctx->tap_enabled)", "producer checks the enabled flag"),
        (direct_c, "bufmgr_fill_level(ctx->bufmgr, (buffer_id_t)ctx->buf_id)", "writer reads variable lengths"),
        (direct_c, "GUI_RECORD_DIRECT_MAX_BLOCK_BYTES", "writer read granularity cap"),
        (cxadc_c, "gui_record_direct_tap_push_latched(0, true, card_buf_a", "card A latched native tap"),
        (cxadc_c, "gui_record_direct_tap_push_latched(1, true, card_buf_b", "card B latched native tap"),
        (cxadc_c, "gui_record_tap_iteration_enter(0)", "iteration gate enter (A)"),
        (cxadc_c, "gui_record_tap_iteration_enter(1)", "iteration gate enter (B)"),
        (cxadc_c, "gui_record_tap_iteration_leave(0)", "iteration gate leave (A)"),
        (cxadc_c, "gui_record_tap_iteration_leave(1)", "iteration gate leave (B)"),
        (cxadc_c, "bool tap_this_iter = a_on && b_on;", "per-iteration latched record decision (A/B chunk symmetry)"),
        (record_h, "gui_record_direct_tap_push_latched", "latched tap wrapper declaration"),
        (direct_c, "gui_record_direct_push_latched(", "latched push in the record-direct module"),
        (cxadc_h, "gui_cxadc_direct_record_available", "CXADC direct availability query"),
        (record_h, "gui_record_direct_tap_push", "tap entry point declaration"),
        (record_h, "gui_record_spill_read_block", "public spill read"),
        (record_h, "gui_record_spill_backlog_bytes", "public spill backlog query"),
        (record_c, '"Recording (RAW direct)..."', "direct status text"),
        (record_c, "RAW direct native passthrough", "capture_format log line"),
        (record_c, "gui_record_direct_channel_eligible", "shared eligibility predicate"),
        (record_c, "Direct RAW channel A: bytes_read=", "end summary read vs written"),
        (extract_h, "gui_extract_set_recording(bool enabled, bool use_flac, uint8_t rf_bits_a, uint8_t rf_bits_b,", "set_recording carries the direct mask"),
        (meson, "'misrc_gui/output/gui_record_direct.c'", "module in the GUI build"),
        (meson, "test('gui_record_direct'", "harness registered as a meson test"),
        (harness_c, "gui_record_direct_push(", "harness drives the real push"),
        (harness_c, "gui_record_direct_writer_thread", "harness drives the real writer"),
    ]
    for text, snippet, label in required_snippets:
        if snippet not in text:
            return fail(f"Direct RAW passthrough contract missing {label}: {snippet}")

    # Tap placement: latch once after the reads and push the newly completed
    # native samples before pairing can hold or consume them. Enter both
    # channels' taps before either push and leave only after both pushes.
    # A record start/stop handshake landing between the per-channel pushes
    # then cannot split the channels by one chunk.
    worker = func_body_from(cxadc_c, "static int cxadc_capture_thread(void *ctx_ptr)")
    ordered = [worker.find(snippet) for snippet in (
        "direct_bytes[card] = queued[card] - queued[card] % sample_bytes[card]",
        "gui_record_tap_iteration_enter(0)",
        "gui_record_tap_iteration_enter(1)",
        "bool tap_this_iter = a_on && b_on;",
        "gui_record_direct_tap_push_latched(0, true, card_buf_a",
        "gui_record_direct_tap_push_latched(1, true, card_buf_b",
        "gui_record_tap_iteration_leave(0)",
        "gui_record_tap_iteration_leave(1)",
        "size_t output_samples = queued[0] / sample_bytes[0]",
        "bufmgr_write_begin(&app->buffers, BUF_CAPTURE_RF",
    )]
    if min(ordered) < 0:
        return fail("Direct RAW tap gate placement anchors not found in gui_cxadc.c")
    if ordered != sorted(ordered):
        return fail("Direct RAW tap must latch once after the reads and publish both native chunks before RF pairing")

    # Producer handshake: mark in-flight, THEN read enabled.
    push_body = func_body_from(direct_c, "gui_record_direct_push_result_t gui_record_direct_push")
    if push_body.find("atomic_fetch_add(&ctx->tap_inflight, 1);") > push_body.find("atomic_load(&ctx->tap_enabled)"):
        return fail("Direct RAW push must mark in-flight before reading tap_enabled")

    # Producer ordering rule: while the spill backlog is non-zero, pushes go
    # to the spill (never into the ring ahead of older spill data).
    if "backlog > 0" not in push_body:
        return fail("Direct RAW push must key its spill-vs-ring decision on the spill backlog")

    # Writer drain order: ringbuffer before spill (oldest data first).
    writer_body = func_body_from(direct_c, "int gui_record_direct_writer_thread(void *ctx_ptr)")
    if writer_body.find("bufmgr_read_begin") > writer_body.find("ctx->cb.spill_read"):
        return fail("Direct RAW writer must drain the ringbuffer before the spill backlog")

    # Naming by content: direct -> .u8/.u16, converted -> .s8/.s16.
    ext_body = func_body_from(record_c, "static const char *raw_ext_for_bits")
    for snippet in ['"u8"', '"u16"', '"s8"', '"s16"']:
        if snippet not in ext_body:
            return fail(f"gui_record.c raw_ext_for_bits must map direct/converted to u8/u16/s8/s16: missing {snippet}")
    settings_ext_body = func_body_from(settings_c, "static const char *raw_ext_for_bits")
    for snippet in ['"s8"', '"s16"']:
        if snippet not in settings_ext_body:
            return fail(f"gui_settings_table.c raw_ext_for_bits (converted preview) missing {snippet}")
    for snippet in ['"u8"', '"u16"']:
        if snippet in settings_ext_body:
            return fail(f"gui_settings_table.c load-time preview must not claim native naming: {snippet}")


    # Predicate gates on: CXADC device, FLAC off, per-channel resample off,
    # running capture, live card sample-width match.
    pred_body = func_body_from(record_c, "static bool gui_record_direct_channel_eligible")
    for snippet in ["DEVICE_TYPE_CXADC", "app->settings.use_flac", "enable_resample_a", "enable_resample_b",
                    "gui_cxadc_is_running", "gui_cxadc_direct_record_available"]:
        if snippet not in pred_body:
            return fail(f"Direct RAW eligibility predicate missing required condition: {snippet}")

    # Single producer per record ring: extraction skips direct channels.
    extract_body = func_body_from(extract_c, "static int extraction_thread(void *ctx)")
    for snippet in ["!atomic_load(&s_direct_channel_a)", "!atomic_load(&s_direct_channel_b)"]:
        if snippet not in extract_body:
            return fail(f"Extraction must skip record writes for direct channels: {snippet}")
    set_rec_body = func_body_from(extract_c, "void gui_extract_set_recording")
    for snippet in ["s_direct_channel_a", "s_direct_channel_b"]:
        if snippet not in set_rec_body:
            return fail(f"gui_extract_set_recording must carry the direct mask: {snippet}")

    # UI closes producer admission without joining. The finalizer waits for
    # accepted pushes and the RF tail before publishing writer drain.
    # gui_record_stop() is a wrapper; the stop itself (with its reason) is here.
    stop_body = func_body_from(record_c, "void gui_record_stop_for(gui_app_t *app, gui_stop_reason_t reason)")
    finalizer = func_body_from(record_c, "static void gui_record_finalize_stop_sync")
    tap_disable_pos = stop_body.find("gui_record_direct_tap_disable")
    extract_stop_pos = stop_body.find("gui_extract_request_record_stop")
    is_recording_pos = stop_body.find("app->is_recording = false;")
    tap_idle_pos = finalizer.find("gui_record_direct_tap_wait_idle")
    extract_idle_pos = finalizer.find("gui_extract_wait_recording_idle")
    drain_pos = finalizer.find("atomic_store(&s_record_writer_draining, true)")
    if min(tap_disable_pos, extract_stop_pos, is_recording_pos,
           tap_idle_pos, extract_idle_pos, drain_pos) < 0:
        return fail("Direct RAW stop handshake anchors not found")
    if not (tap_disable_pos < is_recording_pos and extract_stop_pos < is_recording_pos and
            tap_idle_pos < drain_pos and extract_idle_pos < drain_pos):
        return fail("Record stop must disarm producers and wait in the finalizer before writer drain")

    # Start order: writers, then taps, then extraction recording (skip mask).
    start_writer = record_c.find("gui_record_direct_writer_thread")
    start_tap = record_c.find("gui_record_direct_tap_enable(&s_direct_ctx_a)")
    start_extract = record_c.find("gui_extract_set_recording(true, false, bits_a, bits_b, direct_a, direct_b)")
    if min(start_writer, start_tap, start_extract) < 0:
        return fail("Direct RAW start-order anchors not found in gui_record.c")
    if not (start_writer < start_tap < start_extract):
        return fail("Record start must start writers, then enable taps, then extraction recording")
    return 0


def check_gui_auto_test_flags(repo_root: Path) -> int:
    """Static contract for the unattended local test flags
    (--select-device / --auto-capture / --auto-record) and the
    overwrite_files popup bypass that unattended runs depend on."""
    gui_c = read_text(repo_root / "misrc_tools/misrc_gui/core/misrc_gui.c")
    record_c = read_record_c(repo_root)

    required_snippets = [
        (gui_c, 'strcmp(a, "--select-device")', "--select-device parsed as a GUI flag"),
        (gui_c, 'strcmp(a, "--auto-capture")', "--auto-capture parsed as a GUI flag"),
        (gui_c, 'strcmp(a, "--auto-record")', "--auto-record parsed as a GUI flag"),
        (gui_c, "[AUTO] --select-device: no device matches", "--select-device fails fast on no match"),
        (gui_c, "gui_strcasestr_local", "portable case-insensitive device name match"),
    ]
    for text, snippet, label in required_snippets:
        if snippet not in text:
            return fail(f"GUI auto-test flags contract missing {label}: {snippet}")

    # The unattended record cycle must report each phase and exit nonzero on failure.
    for marker in ["[AUTO] auto-capture armed", "[AUTO] recording started", "[AUTO] recording stopped",
                   "[AUTO] record cycle complete", "return auto_rec_failed ? 1 : 0;"]:
        if marker not in gui_c:
            return fail(f"GUI auto-record cycle missing required marker: {marker}")

    # usage text documents all three flags
    for flag in ["--select-device", "--auto-capture", "--auto-record <seconds>"]:
        if flag not in gui_c:
            return fail(f"GUI usage text missing auto-test flag: {flag}")

    # overwrite_files must bypass the overwrite confirmation popup so
    # unattended runs cannot stall on it.
    start_body = func_body_from(record_c, "int gui_record_start(gui_app_t *app)")
    if "!app->settings.overwrite_files" not in start_body:
        return fail("gui_record_start must skip the overwrite popup when overwrite_files is on")
    return 0


def check_cxadc_rate_probe_contract(repo_root: Path) -> int:
    """Static contract for the CXADC measured feed-rate check: probe at
    startup enumeration and capture start, tier snapping via the shared
    dependency-free header, effective rate preferred by the UI/settings
    rate getters, and the env opt-out."""
    cxadc_c = read_text(repo_root / "misrc_tools/misrc_gui/input/gui_cxadc.c")
    cxadc_h = read_text(repo_root / "misrc_tools/misrc_gui/input/gui_cxadc.h")
    capture_c = read_text(repo_root / "misrc_tools/misrc_gui/input/gui_capture.c")
    ui_c = read_text(repo_root / "misrc_tools/misrc_gui/ui/gui_ui.c")
    tiers_h = read_text(repo_root / "misrc_tools/common/cxadc_rate_tiers.h")
    tiers_test_c = read_text(repo_root / "misrc_tools/test/cxadc_rate_tiers_test.c")
    meson = read_text(repo_root / "misrc_tools/meson.build")

    required_snippets = [
        (cxadc_c, "cxadc_measure_card_rate_hz", "timed blocking-read measurement"),
        (cxadc_c, "cxadc_probe_and_cache_card_rate", "probe + cache + sysfs comparison"),
        (cxadc_c, "MISRC_GUI_NO_CXADC_RATE_PROBE", "probe env opt-out"),
        (cxadc_c, "CXADC_RATE_PROBE_START_BYTES", "capture-start probe window"),
        (cxadc_c, "gui_cxadc_get_effective_rate_hz", "effective-rate API"),
        (cxadc_c, "cxadc_snap_rate_tier_hz", "tier snapping from the shared header"),
        (cxadc_c, "s_cxadc_measured_rate_state", "measured-rate cache"),
        (cxadc_c, "CXADC_RATE_PROBE_DRAIN_CHUNK_MIN_US", "backlog drain phase before the timed window"),
        (cxadc_h, "gui_cxadc_get_effective_rate_hz", "effective-rate declaration"),
        (cxadc_h, "gui_cxadc_probe_card_rates", "probe entry point declaration"),
        (capture_c, "gui_cxadc_probe_card_rates(cxadc_card_count", "startup enumeration probe"),
        (capture_c, "gui_cxadc_get_effective_rate_hz(0, tenbit_mode_a", "CXADC profile sync uses the effective rate"),
        # The UI's one CXADC rate getter, gui_ui_cxadc_hw_rate_for_tenbit. The
        # old base-rate getter had no caller after 34535bd and was removed in
        # f6667d5.
        (ui_c, "gui_cxadc_get_effective_rate_hz(card_idx, tenbit", "UI hw rate uses the effective rate"),
        (tiers_h, "cxadc_snap_rate_tier_hz", "tier snap helper"),
        (tiers_h, "35795454", "upsampled 35.8 exclusion documented/absent as tier"),
        (tiers_test_c, "cxadc_snap_rate_tier_hz", "tier snap unit test drives the real helper"),
        (meson, "test('cxadc_rate_tiers'", "tier snap test registered"),
    ]
    for text, snippet, label in required_snippets:
        if snippet not in text:
            return fail(f"CXADC rate probe contract missing {label}: {snippet}")

    # The tier table must NOT contain the upsampled 35.8 feed (35795454 /
    # 35800000 must appear only in comments, never as a tier value).
    tiers_body = tiers_h[tiers_h.find("CXADC_RATE_TIER_HZ[] = {"):tiers_h.find("};")]
    for forbidden in ("35795454U,", "35800000U,"):
        if forbidden in tiers_body:
            return fail(f"35.8 MHz upsampled feed must not be a snap tier: {forbidden}")

    # The measured rate must override the sysfs belief when they disagree
    # (the reported stale-crystal case), at every capture start.
    start_body = func_body_from(cxadc_c, "int gui_cxadc_start(gui_app_t *app, int card_count, bool misrc_clockgen_mode)")
    probe_pos = start_body.find("cxadc_probe_and_cache_card_rate")
    override_pos = start_body.find("s_cxadc.card_sample_rate_hz[i] = s_cxadc_measured_rate_hz[i][t]")
    # rfind: the probe block's re-assignment is the LAST occurrence (the
    # original sysfs-derived assignment earlier in the function stays).
    rf_pos = start_body.rfind("s_cxadc.rf_sample_rate_hz = s_cxadc.card_sample_rate_hz[0]")
    if min(probe_pos, override_pos, rf_pos) < 0:
        return fail("Capture-start rate-probe anchors not found in gui_cxadc_start")
    if not (probe_pos < override_pos < rf_pos):
        return fail("gui_cxadc_start must probe, apply the measured rate, then set rf_sample_rate_hz")
    return 0


def check_raw_direct_writer_runtime(repo_root: Path) -> int:
    if not (sys.platform.startswith("linux") or sys.platform == "darwin"):
        print("SKIP: direct RAW writer runtime guard (Linux/macOS only)")
        return 0
    cc = shutil.which("cc")
    if cc is None:
        if os.environ.get("GITHUB_ACTIONS", "").lower() == "true":
            return fail("C compiler 'cc' is required for direct RAW writer runtime guard")
        print("SKIP: direct RAW writer runtime guard (cc not available)")
        return 0

    sources = [
        repo_root / "misrc_tools/test/gui_record_direct_harness.c",
        repo_root / "misrc_tools/misrc_gui/output/gui_record_direct.c",
        repo_root / "misrc_tools/common/buffer_manager.c",
        repo_root / "misrc_tools/common/ringbuffer.c",
        repo_root / "misrc_tools/common/rb_event.c",
    ]
    for path in sources:
        if not path.exists():
            return fail(f"Direct RAW writer runtime source is missing: {path}")

    with tempfile.TemporaryDirectory(prefix="misrc_direct_raw_guard_") as temp_root:
        exe_name = "gui_record_direct_guard.exe" if os.name == "nt" else "gui_record_direct_guard"
        exe_path = Path(temp_root) / exe_name
        compile_cmd = [
            cc,
            "-std=c11",
            "-Wall",
            "-Wextra",
            "-D_POSIX_C_SOURCE=200809L",
            "-D_DEFAULT_SOURCE",
        ]
        if sys.platform == "darwin":
            compile_cmd.insert(3, "-D_DARWIN_C_SOURCE")
        compile_cmd += [str(p) for p in sources]
        if sys.platform.startswith("linux"):
            compile_cmd += ["-lpthread"]
        compile_cmd += ["-o", str(exe_path)]
        try:
            run_checked(compile_cmd)
        except subprocess.CalledProcessError as exc:
            return fail(
                "Failed to compile direct RAW writer runtime harness\n"
                f"stdout:\n{exc.stdout}\n"
                f"stderr:\n{exc.stderr}"
            )
        try:
            run_checked([str(exe_path)])
        except subprocess.CalledProcessError as exc:
            return fail(
                "Direct RAW writer runtime harness failed\n"
                f"stdout:\n{exc.stdout}\n"
                f"stderr:\n{exc.stderr}"
            )
    return 0


def check_record_ringbuffer_fallback_runtime(repo_root: Path) -> int:
    if not (sys.platform.startswith("linux") or sys.platform == "darwin"):
        print("SKIP: record ringbuffer fallback runtime guard (Linux/macOS only)")
        return 0
    cc = shutil.which("cc")
    if cc is None:
        if os.environ.get("GITHUB_ACTIONS", "").lower() == "true":
            return fail("C compiler 'cc' is required for record ringbuffer fallback runtime guard")
        print("SKIP: record ringbuffer fallback runtime guard (cc not available)")
        return 0

    harness_path = repo_root / "misrc_tools/test/bufmgr_record_fallback_harness.c"
    buffer_manager_path = repo_root / "misrc_tools/common/buffer_manager.c"
    include_dir = repo_root / "misrc_tools/common"

    if not harness_path.exists():
        return fail(f"Record fallback harness source is missing: {harness_path}")
    if not buffer_manager_path.exists():
        return fail(f"buffer_manager.c is missing: {buffer_manager_path}")

    with tempfile.TemporaryDirectory(prefix="misrc_bufmgr_guard_") as temp_root:
        exe_name = "bufmgr_record_fallback_guard.exe" if os.name == "nt" else "bufmgr_record_fallback_guard"
        exe_path = Path(temp_root) / exe_name
        compile_cmd = [
            cc,
            "-std=c11",
            "-Wall",
            "-Wextra",
            "-D_POSIX_C_SOURCE=200809L",
            "-D_DEFAULT_SOURCE",
            f"-I{include_dir}",
            str(harness_path),
            str(buffer_manager_path),
            "-o",
            str(exe_path),
        ]
        if sys.platform == "darwin":
            compile_cmd.insert(3, "-D_DARWIN_C_SOURCE")
        try:
            run_checked(compile_cmd)
        except subprocess.CalledProcessError as exc:
            return fail(
                "Failed to compile record ringbuffer fallback runtime harness\n"
                f"stdout:\n{exc.stdout}\n"
                f"stderr:\n{exc.stderr}"
            )

        try:
            run_checked([str(exe_path)])
        except subprocess.CalledProcessError as exc:
            return fail(
                "Record ringbuffer fallback runtime harness failed\n"
                f"stdout:\n{exc.stdout}\n"
                f"stderr:\n{exc.stderr}"
            )
    return 0


def check_bufmgr_write_tap_runtime(repo_root: Path) -> int:
    """The network server's /rf and /baseband streams are fed by a producer-side
    tap on the buffer manager (bufmgr_set_write_tap): bufmgr_write_end() hands
    the committed region to the tap on the writer's thread, so every capture
    backend (hsdaoh, CXADC, DdD, FX3, RTL-SDR, playback, simulated) streams
    without calling into the net module. Before the tap existed only the hsdaoh
    callback fed the fanout and a CXADC server streamed nothing. Compiles
    buffer_manager.c against a harness with flat ringbuffer stubs and checks
    the tap sees the right region, after commit, and only when installed."""
    if not (sys.platform.startswith("linux") or sys.platform == "darwin"):
        print("SKIP: buffer manager write tap runtime guard (Linux/macOS only)")
        return 0
    cc = shutil.which("cc")
    if cc is None:
        if os.environ.get("GITHUB_ACTIONS", "").lower() == "true":
            return fail("C compiler 'cc' is required for the buffer manager write tap runtime guard")
        print("SKIP: buffer manager write tap runtime guard (cc not available)")
        return 0

    harness_path = repo_root / "misrc_tools/test/bufmgr_write_tap_harness.c"
    buffer_manager_path = repo_root / "misrc_tools/common/buffer_manager.c"
    include_dir = repo_root / "misrc_tools/common"

    for required in (harness_path, buffer_manager_path):
        if not required.exists():
            return fail(f"Buffer manager write tap guard source is missing: {required}")

    with tempfile.TemporaryDirectory(prefix="misrc_bufmgr_tap_guard_") as temp_root:
        exe_path = Path(temp_root) / "bufmgr_write_tap_guard"
        compile_cmd = [
            cc,
            "-std=c11",
            "-Wall",
            "-Wextra",
            "-D_POSIX_C_SOURCE=200809L",
            "-D_DEFAULT_SOURCE",
            f"-I{include_dir}",
            str(harness_path),
            str(buffer_manager_path),
            "-o",
            str(exe_path),
        ]
        if sys.platform == "darwin":
            compile_cmd.insert(3, "-D_DARWIN_C_SOURCE")
        built = subprocess.run(compile_cmd, capture_output=True, text=True)
        if built.returncode != 0:
            return fail(f"Buffer manager write tap harness failed to compile:\n{built.stderr.strip()}")
        ran = subprocess.run([str(exe_path)], capture_output=True, text=True)
        if ran.returncode != 0:
            return fail(
                "Buffer manager write tap harness failed:\n"
                f"{ran.stdout.strip()}\n{ran.stderr.strip()}"
            )
    return 0


def check_preview_sdtv_geometry_runtime(repo_root: Path) -> int:
    """The SDTV preview geometry arithmetic, proved on every build.

    This is the only proof the 625-line answers ever get: there is one NTSC
    dongle on this site and no PAL or SECAM source at all, so PAL's 720x576
    raster and its 16:15 sample aspect cannot be checked against hardware here.
    """
    cc = shutil.which("cc")
    if cc is None:
        if os.environ.get("GITHUB_ACTIONS", "").lower() == "true":
            return fail("C compiler 'cc' is required for the SDTV preview geometry guard")
        print("SKIP: SDTV preview geometry guard (cc not available)")
        return 0

    harness_path = repo_root / "misrc_tools/test/preview_sdtv_harness.c"
    policy_path = repo_root / "misrc_tools/misrc_gui/input/gui_preview_sdtv.c"
    include_dir = repo_root / "misrc_tools/misrc_gui/input"

    for path, label in [(harness_path, "SDTV preview harness"),
                        (policy_path, "SDTV preview geometry")]:
        if not path.exists():
            return fail(f"{label} source is missing: {path}")

    with tempfile.TemporaryDirectory(prefix="misrc_preview_sdtv_guard_") as temp_root:
        exe_name = "preview_sdtv_guard.exe" if os.name == "nt" else "preview_sdtv_guard"
        exe_path = Path(temp_root) / exe_name
        compile_cmd = [
            cc,
            "-std=c11",
            "-Wall",
            "-Wextra",
            f"-I{include_dir}",
            str(harness_path),
            str(policy_path),
            "-lm",
            "-o",
            str(exe_path),
        ]
        try:
            run_checked(compile_cmd)
            run_checked([str(exe_path)])
        except subprocess.CalledProcessError as exc:
            return fail(
                "SDTV preview geometry guard failed\n"
                f"stdout:\n{exc.stdout}\n"
                f"stderr:\n{exc.stderr}"
            )
    return 0


def check_text_field_caret_font(repo_root: Path) -> int:
    """A click in an edited text field places the caret by measuring the text
    with gui_ui_text_field_font()'s size and font id. The field is drawn by
    gui_ui_render_active_text(field, text, size, id, ...). If the two disagree,
    the caret lands on the wrong character: 5e55bee (2026-10-02) dropped the
    FONT_SIZE_STATS/id 1 block together with the retired ingest_* cases, and
    every tag field measured in the normal font while drawing in the mono
    stats font. Every literal-field draw call must match the font map; the
    metadata fields are mapped by gui_ui_is_meta_field() and drawn in the
    capture-metadata panel, outside this check."""
    ui_dir = repo_root / "misrc_tools/misrc_gui/ui"
    try:
        gui_ui = strip_c_comments(read_text(ui_dir / "gui_ui.c"))
        sources = {p.name: strip_c_comments(read_text(p)) for p in sorted(ui_dir.glob("*.c"))}
    except OSError as exc:
        return fail(f"caret font guard: cannot read the UI sources: {exc}")
    try:
        body = extract_function_body(
            gui_ui, "static void gui_ui_text_field_font(ui_text_field_t field, int *font_size, int *font_id)")
    except RuntimeError as exc:
        return fail(f"gui_ui.c: {exc}")
    mapping = {}
    default = None
    pending = []
    size = font_id = None
    for tok in re.finditer(r"case\s+(UI_TEXT_FIELD_\w+)\s*:|(default)\s*:|size\s*=\s*(\w+)\s*;|"
                           r"\bid\s*=\s*(\d+)\s*;|(break)\s*;", body):
        if tok.group(1) or tok.group(2):
            if size is not None and font_id is not None and not pending:
                size = font_id = None
            pending.append(tok.group(1) or "default")
        elif tok.group(3):
            size = tok.group(3)
        elif tok.group(4):
            font_id = int(tok.group(4))
        elif tok.group(5):
            for label in pending:
                if label == "default":
                    default = (size, font_id)
                else:
                    mapping[label] = (size, font_id)
            pending = []
            size = font_id = None
    if default is None or not mapping:
        return fail("gui_ui.c: gui_ui_text_field_font() no longer has a parseable switch "
                    "(case labels -> size = X; id = N; break;) with a default")
    draws = 0
    for name, text in sources.items():
        for call in re.finditer(r"gui_ui_render_active_text\(\s*(UI_TEXT_FIELD_\w+)\s*,[^,]+,\s*(\w+)\s*,\s*(\d+)\s*,",
                                text):
            field, size, fid = call.group(1), call.group(2), int(call.group(3))
            draws += 1
            want = mapping.get(field, default)
            if want != (size, fid):
                return fail(f"{name}: {field} is drawn with ({size}, font {fid}) but "
                            f"gui_ui_text_field_font() measures it with ({want[0]}, font {want[1]}); "
                            "a click would put the caret on the wrong character. Add the field to the "
                            "matching case group.")
    if draws < 10:
        return fail(f"caret font guard found only {draws} gui_ui_render_active_text() calls with a literal field; "
                    "the call shape changed, update the guard")
    return 0


def check_usbref_ui_stays_out_of_gui_ui(repo_root: Path) -> int:
    """The USB reference video UI must stay in its own file.

    ui/gui_ui.c is upstream's. Roughly 930 lines of this fork's reference-video
    and streaming UI used to live in it, and every one was a conflict on every
    upstream sync. Moving them out only helps for as long as they stay out, and
    a new row is always easier to add where the other rows already are -- which
    is exactly how it accumulated the first time.

    gui_ui.c keeps the handful of wiring lines that raise the dialog. Anything
    that draws or handles one of its controls belongs in
    ui/gui_usbref_settings.c."""
    ui = strip_c_comments(read_text(repo_root / "misrc_tools/misrc_gui/ui/gui_ui.c"))

    # Clay ids this fork's dialog owns. The wiring lines name the window itself,
    # never a control inside it.
    banned = ("RtspCodec", "RtspLanConfirm", "RtspBindBox", "RtspEncoderBox",
              "RtspUrl", "RtspPassword", "RtspLiveBox", "ToggleRtsp",
              "PreviewDeviceBox", "PreviewRescanBtn", "PreviewConnectBtn",
              "PreviewAspectBox", "PreviewCrop", "ToggleCcRecord", "CcTagField",
              "VideoCodecBox", "RecCodec", "UsbRefRec", "UsbRefAudio")
    found = [b for b in banned if b in ui]
    if found:
        return fail(
            "gui_ui.c draws or handles USB reference video controls again: "
            + ", ".join(found) + ".\n"
            "That file is upstream's. These belong in ui/gui_usbref_settings.c; "
            "gui_ui.c keeps only the gear that opens the dialog and its five "
            "wiring lines."
        )

    # Reading a usbref_* setting here is NOT banned, deliberately. Three
    # legitimate readers remain and would be worse anywhere else:
    #   - the text-field buffer map, because the edit machinery is gui_ui.c's;
    #   - gui_ui_apply_remote_setting(), the server side of the net setter,
    #     which gates by key string and must keep refusing stream changes
    #     mid-stream;
    #   - the Capture hint line, which names the codec in force for the
    #     Reference video row that stays there.
    # What must not come back is a CONTROL, which the ids above catch.
    return 0


def check_preview_crop_never_reaches_a_recording(repo_root: Path) -> int:
    """The preview crop is a viewing aid and must stay one.

    The reference MKV exists to be compared frame-for-frame against a
    tbc-video-export of the same tape, so it has to keep the full active
    raster. A crop filter in either encoder argv builder would silently break
    that comparison, and it would look like a feature while doing it.
    """
    for rel in ("misrc_tools/misrc_gui/output/gui_video_record.c",
                "misrc_tools/misrc_gui/streaming/gui_rtsp_stream.c"):
        path = repo_root / rel
        if not path.exists():
            return fail(f"encoder source is missing: {path}")
        text = strip_c_comments(path.read_text(encoding="utf-8", errors="replace"))
        for needle in ("crop=", "\"crop\"", "drawbox"):
            if needle in text:
                return fail(
                    f"{rel} builds an ffmpeg crop/mask filter ({needle}).\n"
                    "The preview crop is preview-only by design: the reference "
                    "recording keeps the full active raster so it stays "
                    "frame-comparable with a tbc-video-export. Crop at the "
                    "render path in gui_preview_v4l2.c instead."
                )
    return 0


def check_ui_scale_policy_runtime(repo_root: Path) -> int:
    cc = shutil.which("cc")
    if cc is None:
        if os.environ.get("GITHUB_ACTIONS", "").lower() == "true":
            return fail("C compiler 'cc' is required for UI scale policy runtime guard")
        print("SKIP: UI scale policy runtime guard (cc not available)")
        return 0

    harness_path = repo_root / "misrc_tools/test/gui_ui_scale_harness.c"
    policy_path = repo_root / "misrc_tools/misrc_gui/ui/gui_ui_scale.c"
    include_dir = repo_root / "misrc_tools/misrc_gui/ui"

    for path, label in [(harness_path, "UI scale harness"),
                        (policy_path, "UI scale policy")]:
        if not path.exists():
            return fail(f"{label} source is missing: {path}")

    with tempfile.TemporaryDirectory(prefix="misrc_ui_scale_guard_") as temp_root:
        exe_name = "gui_ui_scale_guard.exe" if os.name == "nt" else "gui_ui_scale_guard"
        exe_path = Path(temp_root) / exe_name
        compile_cmd = [
            cc,
            "-std=c11",
            "-Wall",
            "-Wextra",
            f"-I{include_dir}",
            str(harness_path),
            str(policy_path),
            "-lm",
            "-o",
            str(exe_path),
        ]
        try:
            run_checked(compile_cmd)
            run_checked([str(exe_path)])
        except subprocess.CalledProcessError as exc:
            return fail(
                "UI scale policy runtime guard failed\n"
                f"stdout:\n{exc.stdout}\n"
                f"stderr:\n{exc.stderr}"
            )
    return 0


def check_flac_streaminfo_total_samples_runtime(repo_root: Path) -> int:
    """Encode a real FLAC via flac_writer and assert the STREAMINFO
    total_samples contract: exact count below 2^36, 0 (unknown) above.
    Guards against reintroducing the /1000 "duration scaling" that made
    libsndfile readers (hifi-decode) silently truncate decodes."""
    if not (sys.platform.startswith("linux") or sys.platform == "darwin"):
        print("SKIP: FLAC STREAMINFO runtime guard (Linux/macOS only)")
        return 0
    cc = shutil.which("cc")
    pkg_config = shutil.which("pkg-config")
    if cc is None or pkg_config is None:
        print("SKIP: FLAC STREAMINFO runtime guard (cc/pkg-config not available)")
        return 0
    flac_flags = subprocess.run(
        [pkg_config, "--cflags", "--libs", "flac"], capture_output=True, text=True
    )
    if flac_flags.returncode != 0:
        print("SKIP: FLAC STREAMINFO runtime guard (libFLAC not available)")
        return 0

    harness_path = repo_root / "misrc_tools/test/flac_writer_streaminfo_test.c"
    flac_writer_path = repo_root / "misrc_tools/common/flac_writer.c"
    include_dir = repo_root / "misrc_tools/common"
    if not harness_path.exists():
        return fail(f"FLAC STREAMINFO harness source is missing: {harness_path}")
    if not flac_writer_path.exists():
        return fail(f"flac_writer.c is missing: {flac_writer_path}")

    with tempfile.TemporaryDirectory(prefix="misrc_flac_streaminfo_guard_") as temp_root:
        exe_path = Path(temp_root) / "flac_writer_streaminfo_guard"
        compile_cmd = [
            cc,
            "-std=c11",
            "-Wall",
            "-Wextra",
            "-DLIBFLAC_ENABLED=1",
            f"-I{include_dir}",
            str(harness_path),
            str(flac_writer_path),
        ] + flac_flags.stdout.split() + [
            "-lpthread",
            "-o",
            str(exe_path),
        ]
        try:
            run_checked(compile_cmd)
        except subprocess.CalledProcessError as exc:
            return fail(
                "Failed to compile FLAC STREAMINFO runtime harness\n"
                f"stdout:\n{exc.stdout}\n"
                f"stderr:\n{exc.stderr}"
            )
        try:
            run_checked([str(exe_path), str(Path(temp_root) / "guard.flac")])
        except subprocess.CalledProcessError as exc:
            return fail(
                "FLAC STREAMINFO runtime harness failed\n"
                f"stdout:\n{exc.stdout}\n"
                f"stderr:\n{exc.stderr}"
            )
    return 0


def check_macos_cxadc_client_opt_out(repo_root: Path) -> int:
    """GDH: upstream's build-local.sh downloads and builds the macOS CXADC client
    library. The fork's CI opts out (air0 has no CX card) through
    MISRC_SKIP_CXADC_CLIENT; the default stays upstream's. A sync that takes
    upstream's side of either file would silently bring the download back."""
    script = read_text(repo_root / "scripts/build-local.sh")
    if not re.search(
        r'if \[\[ "\$\{MISRC_SKIP_CXADC_CLIENT:-0\}" == 1 \]\]; then\n[^\n]*\n\s*else\n'
        r'\s*"\$SCRIPT_DIR/build-cxadc-client-macos\.sh"',
        script,
    ):
        return fail("build-local.sh: the CXADC client build is no longer behind MISRC_SKIP_CXADC_CLIENT")
    if script.count("build-cxadc-client-macos.sh") != 1:
        return fail("build-local.sh: build-cxadc-client-macos.sh is called outside the opt-out")
    workflow = read_text(repo_root / ".github/workflows/selfhosted-deploy.yml")
    if not re.search(
        r'MISRC_SKIP_CXADC_CLIENT: "1"\n\s*run: bash scripts/build-local\.sh --all', workflow
    ):
        return fail("selfhosted-deploy.yml: the POSIX build step no longer sets MISRC_SKIP_CXADC_CLIENT")
    return 0


def check_priority_clamp_runtime(repo_root: Path) -> int:
    """threading.h's realtime and nice requests must degrade to what
    RLIMIT_RTPRIO / RLIMIT_NICE allow instead of failing outright. On hosts
    capped at LimitRTPRIO=20 / LimitNICE=-11 the all-or-nothing request left
    every capture thread SCHED_OTHER -- "[THREAD] Thread priority request 3
    could not be elevated (rt_err=1, nice_err=13)" in the journal. Also covers
    the per-thread I/O priority helper: set, restore, inherited by a spawned
    child.

    The clamp cases need a non-root user with a nonzero hard RLIMIT_RTPRIO /
    RLIMIT_NICE. A runner service on systemd's defaults (both 0) or a root
    container has neither, so those cases report SKIP and only the I/O case
    runs -- the skips are printed so a green run never hides them."""
    if not sys.platform.startswith("linux"):
        print("SKIP: priority clamp guard (Linux only)")
        return 0
    cc = shutil.which("cc")
    if cc is None:
        if os.environ.get("GITHUB_ACTIONS", "").lower() == "true":
            return fail("C compiler 'cc' is required for the priority clamp guard")
        print("SKIP: priority clamp guard (cc not available)")
        return 0

    harness_path = repo_root / "misrc_tools/test/priority_clamp_harness.c"
    include_dir = repo_root / "misrc_tools/common"
    if not harness_path.exists():
        return fail(f"Priority clamp harness source is missing: {harness_path}")

    with tempfile.TemporaryDirectory(prefix="misrc_priority_clamp_guard_") as temp_root:
        exe_path = Path(temp_root) / "priority_clamp_guard"
        compile_cmd = [
            cc,
            "-std=c11",
            "-Wall",
            "-Wextra",
            "-Werror",
            # threading.h's thrd_create casts int(*)(void*) to pthread's
            # void*(*)(void*); -Wextra flags that, and it is not this guard's concern.
            "-Wno-cast-function-type",
            "-D_GNU_SOURCE",
            f"-I{include_dir}",
            str(harness_path),
            # threading.h's core-policy sysfs readers open through file_utils.c.
            str(repo_root / "misrc_tools/common/file_utils.c"),
            "-lpthread",
            "-o",
            str(exe_path),
        ]
        built = subprocess.run(compile_cmd, capture_output=True, text=True)
        if built.returncode != 0:
            return fail(f"Priority clamp harness failed to compile:\n{built.stderr.strip()}")
        ran = subprocess.run([str(exe_path)], capture_output=True, text=True)
        if ran.returncode != 0:
            return fail(
                "Priority clamp harness failed:\n"
                f"{ran.stdout.strip()}\n{ran.stderr.strip()}"
            )
        for line in ran.stdout.splitlines():
            if line.startswith("SKIP:"):
                print(f"SKIP: priority clamp case -{line[len('SKIP:'):]}")
    return 0


def check_flac_worker_priority_runtime(repo_root: Path) -> int:
    """libFLAC starts its encoder workers lazily from inside
    FLAC__stream_encoder_process(), on the calling thread, and a new thread
    copies its creator's policy -- so the SCHED_FIFO RF writer would hand up to
    eight CPU-bound workers per channel SCHED_FIFO, and with RT throttling off a
    lagging encode starves the host. flac_writer must run every worker in the
    strongest normal class and put the writer back on SCHED_FIFO afterwards.

    Needs a writer that may become SCHED_FIFO (nonzero RLIMIT_RTPRIO, or root)
    and libFLAC built with threads; otherwise it reports SKIP."""
    if not sys.platform.startswith("linux"):
        print("SKIP: FLAC worker priority guard (Linux only)")
        return 0
    cc = shutil.which("cc")
    pkg_config = shutil.which("pkg-config")
    if cc is None or pkg_config is None:
        print("SKIP: FLAC worker priority guard (cc/pkg-config not available)")
        return 0
    flac_flags = subprocess.run(
        [pkg_config, "--cflags", "--libs", "flac"], capture_output=True, text=True
    )
    if flac_flags.returncode != 0:
        print("SKIP: FLAC worker priority guard (libFLAC not available)")
        return 0

    harness_path = repo_root / "misrc_tools/test/flac_worker_priority_harness.c"
    flac_writer_path = repo_root / "misrc_tools/common/flac_writer.c"
    include_dir = repo_root / "misrc_tools/common"
    for required in (harness_path, flac_writer_path):
        if not required.exists():
            return fail(f"FLAC worker priority guard source is missing: {required}")

    with tempfile.TemporaryDirectory(prefix="misrc_flac_worker_priority_guard_") as temp_root:
        exe_path = Path(temp_root) / "flac_worker_priority_guard"
        compile_cmd = [
            cc,
            "-std=c11",
            "-Wall",
            "-Wextra",
            "-D_GNU_SOURCE",
            "-DLIBFLAC_ENABLED=1",
            "-DHAVE_FLAC_THREADING=1",
            f"-I{include_dir}",
            str(harness_path),
            # threading.h's core-policy sysfs readers open through file_utils.c.
            str(repo_root / "misrc_tools/common/file_utils.c"),
            str(flac_writer_path),
        ] + flac_flags.stdout.split() + [
            "-lpthread",
            "-o",
            str(exe_path),
        ]
        built = subprocess.run(compile_cmd, capture_output=True, text=True)
        if built.returncode != 0:
            return fail(f"FLAC worker priority harness failed to compile:\n{built.stderr.strip()}")
        ran = subprocess.run([str(exe_path)], capture_output=True, text=True)
        if ran.returncode == 2:
            print(f"SKIP: FLAC worker priority guard -{ran.stdout.strip()[len('SKIP:'):]}")
            return 0
        if ran.returncode != 0:
            return fail(
                "FLAC worker priority harness failed:\n"
                f"{ran.stdout.strip()}\n{ran.stderr.strip()}"
            )
    return 0


def check_ui_scale_integration_contract(repo_root: Path, gui_c_path: Path,
                                        gui_settings_c_path: Path,
                                        meson_path: Path) -> int:
    gui_c = read_text(gui_c_path)
    settings_c = read_text(gui_settings_c_path)
    # The struct and the table moved out of gui_app.h / gui_settings.c so the
    # settings code compiles without raylib; the contract follows them.
    settings_table_c = read_text(gui_settings_c_path.with_name("gui_settings_table.c"))
    gui_settings_h = read_text(gui_settings_c_path.with_name("gui_settings.h"))
    gui_ui_h = read_text(repo_root / "misrc_tools/misrc_gui/ui/gui_ui.h")
    gui_ui_c = read_text(repo_root / "misrc_tools/misrc_gui/ui/gui_ui.c")
    popup_c = read_text(repo_root / "misrc_tools/misrc_gui/ui/gui_popup.c")
    renderer_c = read_text(repo_root / "misrc_tools/misrc_gui/ui/clay_renderer_raylib.c")
    oscilloscope_c = read_text(repo_root / "misrc_tools/misrc_gui/visualization/gui_oscilloscope.c")
    fft_c = read_text(repo_root / "misrc_tools/misrc_gui/visualization/gui_fft.c")
    phosphor_h = read_text(repo_root / "misrc_tools/misrc_gui/visualization/gui_phosphor_rt.h")
    phosphor_c = read_text(repo_root / "misrc_tools/misrc_gui/visualization/gui_phosphor_rt.c")
    meson = read_text(meson_path)

    required_snippets = [
        (gui_settings_h, "int ui_scale_percent;", "persisted settings field"),
        (settings_table_c, "settings->ui_scale_percent = GUI_UI_SCALE_DEFAULT_PERCENT;", "100% default"),
        (settings_table_c, '"ui_scale_percent",', "settings table key"),
        (settings_table_c, "gui_ui_scale_parse_percent(value)", "validated settings load"),
        (settings_c, "GUI_SETTINGS_MAX_FILE_BYTES", "settings file written through the table"),
        (meson, "'misrc_gui/ui/gui_ui_scale.c'", "UI scale policy product source"),
        (gui_c, "gui_ui_zoom_process(&ui_zoom_state", "single wheel routing policy"),
        (gui_c, "IsKeyPressed(KEY_ZERO) || IsKeyPressed(KEY_KP_0)", "100% reset shortcut"),
        (gui_c, "IsKeyPressed(KEY_EQUAL) || IsKeyPressed(KEY_KP_ADD)", "keyboard zoom-in shortcut"),
        (gui_c, "IsKeyPressed(KEY_MINUS) || IsKeyPressed(KEY_KP_SUBTRACT)", "keyboard zoom-out shortcut"),
        # The keyboard steps the desktop-relative zoom, the same value the wheel does.
        (gui_c, "gui_ui_zoom_step_percent(app.settings.ui_zoom_percent", "shared keyboard zoom-step policy"),
        (gui_c, "ui_zoom_result.step_attempted || keyboard_zoom_pressed", "zoom HUD attempt feedback"),
        (gui_c, "gui_ui_show_scale_hud(ui_zoom_result.percent);", "zoom HUD trigger"),
        (gui_c, "ui_zoom_result.passthrough_x * 20.0f", "Clay horizontal wheel routing"),
        (gui_c, "ui_zoom_result.passthrough_y * 20.0f", "Clay vertical wheel routing"),
        (gui_ui_h, "Vector2 gui_ui_get_mouse_position(void);", "logical pointer API"),
        (gui_ui_c, "position.x /= scale;", "pointer inverse transform"),
        (gui_ui_c, "CLAY_POINTER_CAPTURE_MODE_PASSTHROUGH", "pointer-transparent zoom HUD"),
        (gui_ui_c, "gui_ui_scale_hud_opacity(remaining_s)", "zoom HUD fade policy"),
        (gui_ui_c, "render_ui_scale_hud();", "zoom HUD render integration"),
        (gui_ui_c, "Cmd+0 to reset to 100%", "macOS zoom reset hint"),
        (gui_ui_c, "Ctrl+0 to reset to 100%", "desktop zoom reset hint"),
        (gui_ui_c, "gui_ui_toolbar_uses_two_rows(toolbar_width,", "content-aware toolbar policy"),
        (gui_ui_c, "gui_ui_get_status_layout_mode(status_width, status_height,", "responsive status policy"),
        (gui_ui_c, 'strstr(raw_status_gate, "Capture stopped:")', "critical stop reason priority"),
        (gui_ui_c, "gui_ui_modal_max_extent(gui_ui_get_layout_width()", "viewport-clamped modals"),
        (popup_c, "gui_ui_modal_max_extent(gui_ui_get_layout_width()", "viewport-clamped generic popup"),
        (popup_c, 'CLAY_ID("PopupContentScroll")', "scrollable popup content"),
        (popup_c, "CLAY_SIZING_FIT(.max = popup_message_max_width)", "viewport-bounded popup text"),
        (renderer_c, "Matrix outer_modelview = rlGetMatrixModelview();", "outer render transform capture"),
        (renderer_c, "rlScalef(ui_scale, ui_scale, 1.0f);", "global render transform"),
        (renderer_c, "box.x * ui_scale", "scaled scissor transform"),
        (renderer_c, "rlSetMatrixModelview(outer_modelview);", "balanced render transform"),
        (phosphor_h, "Matrix outer_modelview;", "saved phosphor model-view"),
        (phosphor_c, "rlGetMatrixModelview()", "phosphor transform capture"),
        (phosphor_c, "rlSetMatrixModelview", "phosphor transform restore"),
        (phosphor_c, "DrawTexturePro", "logical-size phosphor composite"),
        (gui_ui_h, "Vector2 gui_ui_get_render_scale(void);", "framebuffer-density API"),
        (oscilloscope_c, "gui_ui_get_render_scale();", "scale-aware waveform texture"),
        (fft_c, "gui_ui_get_render_scale();", "scale-aware FFT texture"),
    ]
    for source, snippet, label in required_snippets:
        if snippet not in source:
            return fail(f"Missing UI scale integration contract ({label}): {snippet}")

    if gui_c.count("GetMouseWheelMoveV(") != 1:
        return fail("misrc_gui.c must snapshot GetMouseWheelMoveV() exactly once per frame")
    if re.search(r"\bGetMouseWheelMove\(", gui_c):
        return fail("misrc_gui.c must not re-read scalar GetMouseWheelMove()")

    ordered = [
        gui_c.find("GetMouseWheelMoveV("),
        gui_c.find("gui_ui_zoom_process(&ui_zoom_state"),
        gui_c.find("Clay_UpdateScrollContainers"),
        gui_c.find("panel_handle_all_scrolls"),
    ]
    if any(pos < 0 for pos in ordered) or ordered != sorted(ordered):
        return fail("UI scale wheel routing must occur before Clay and panel consumers")

    modifier_snippets = [
        "KEY_LEFT_CONTROL", "KEY_RIGHT_CONTROL",
        "KEY_LEFT_SUPER", "KEY_RIGHT_SUPER",
    ]
    for snippet in modifier_snippets:
        if snippet not in gui_c:
            return fail(f"UI scale primary modifier mapping is missing {snippet}")

    direct_mouse_calls = []
    gui_root = repo_root / "misrc_tools/misrc_gui"
    for source_path in gui_root.rglob("*.c"):
        source = read_text(source_path)
        count = source.count("GetMousePosition(")
        if count:
            direct_mouse_calls.append((source_path, count))
    expected_pointer_source = repo_root / "misrc_tools/misrc_gui/ui/gui_ui.c"
    if direct_mouse_calls != [(expected_pointer_source, 1)]:
        details = ", ".join(f"{path.relative_to(repo_root)}:{count}"
                            for path, count in direct_mouse_calls)
        return fail(f"Raw GetMousePosition() escaped the logical pointer wrapper: {details}")

    return 0


def check_session_launch_file_contract(repo_root: Path) -> int:
    """--session <path.json> pre-fills one capture from a caller's file. It
    must stay a GUI flag (an unrecognised arg routes the whole process into
    headless CLI capture), its overlay must never reach the settings file
    (gui_settings_save runs the persist filter on a copy), and its "asset"
    links the capture through the capture-metadata store, which lives
    outside gui_settings_t. (Upstream's ingest_* settings returned at the
    v1.2.8 sync as a separate, saved feature; the session asset never writes
    them.)"""
    base = repo_root / "misrc_tools/misrc_gui"
    try:
        gui_c = strip_c_comments(read_text(base / "core/misrc_gui.c"))
        settings_c = strip_c_comments(read_text(base / "core/gui_settings.c"))
        record_c = strip_c_comments(read_record_c(base))
        meson = read_text(repo_root / "misrc_tools/meson.build")
    except OSError as exc:
        return fail(f"session launch file guard: cannot read a source file: {exc}")
    if "'misrc_gui/core/gui_session.c'" not in meson:
        return fail("meson.build: misrc_gui/core/gui_session.c is not in the GUI sources")
    session_pos = gui_c.find('strcmp(a, "--session") == 0')
    capture_pos = gui_c.find("has_capture_arg = true;")
    if session_pos < 0 or capture_pos < 0 or session_pos > capture_pos:
        return fail("misrc_gui.c: --session must be classified as a GUI flag before the "
                    "capture-arg fallthrough, or it routes into headless CLI capture mode")
    if '"--session-selftest"' not in gui_c or "gui_session_selftest_main()" not in gui_c:
        return fail("misrc_gui.c: --session-selftest no longer runs gui_session_selftest_main()")
    load_pos = gui_c.find("gui_settings_load(&app.settings);")
    apply_pos = gui_c.find("gui_session_apply_file(session_path, &app.settings")
    if load_pos < 0 or apply_pos < 0 or apply_pos < load_pos:
        return fail("misrc_gui.c: the --session overlay must be applied after gui_settings_load()")
    if "[--session <path.json>]" not in gui_c:
        return fail("misrc_gui.c: --help no longer lists [--session <path.json>] "
                    "(callers detect support by grepping --help)")
    try:
        save_body = extract_function_body(settings_c, "void gui_settings_save(const gui_settings_t *settings)")
    except RuntimeError as exc:
        return fail(f"gui_settings.c: {exc}")
    filter_pos = save_body.find("s_persist_filter(filtered)")
    format_pos = save_body.find("gui_settings_format_file(")
    if filter_pos < 0 or format_pos < 0 or filter_pos > format_pos:
        return fail("gui_settings.c: gui_settings_save() must run the persist filter on a copy "
                    "before formatting, or a --session overlay is saved over the operator's settings")
    session_c = strip_c_comments(read_text(base / "core/gui_session.c"))
    apply_pos = session_c.find("bool gui_session_apply(")
    apply_body = session_c[apply_pos:session_c.find("\n}", apply_pos)] if apply_pos >= 0 else ""
    if "gui_capture_meta_set_linked(" not in apply_body:
        return fail("gui_session.c: gui_session_apply() must link the asset through "
                    "gui_capture_meta_set_linked() (capture metadata lives outside the settings)")
    if not all(n in apply_body for n in ('"capture_a"', '"capture_b"', "gui_capture_meta_set_rf_request(")):
        return fail("gui_session.c: gui_session_apply() must overlay rf_channels onto capture_a/capture_b "
                    "(run-only, restored on save) and keep the request through "
                    "gui_capture_meta_set_rf_request()")
    if "Session tag" in record_c:
        return fail("gui_record.c: the retired \"Session tag\" log lines are back; a session's asset "
                    "reaches the log as \"Capture metadata <key>: <value>\"")
    if "gui_capture_meta_init()" not in gui_c or gui_c.find("gui_capture_meta_init()") > gui_c.find(
            "gui_session_apply_file(session_path, &app.settings"):
        return fail("misrc_gui.c: gui_capture_meta_init() must run before the --session file is applied")
    settings_h = strip_c_comments(read_text(base / "core/gui_settings.h"))
    if re.search(r"\bcapture_meta|\bmeta_(asset|client|title|label)", settings_h):
        return fail("gui_settings.h: a capture-metadata field is in gui_settings_t. Capture metadata "
                    "lives in core/gui_capture_meta.h and is never saved")
    if "ingest_" in apply_body:
        return fail("gui_session.c: gui_session_apply() writes upstream's ingest_* settings; a "
                    "--session asset links through gui_capture_meta only and is never saved")
    return 0


def check_cc_ffmpeg_resolution_post_build(gui_path: Path) -> int:
    """Captions use the v4l2vbi build installed as ffmpeg-gdh; video uses plain
    ffmpeg; an explicit choice (MISRC_FFMPEG, like the ffmpeg_path setting)
    governs both.

    Fedora 45 broke the old layout, where the private v4l2vbi build was on PATH
    as plain `ffmpeg`: an OS upgrade bumped sonames under it and every ffmpeg
    caller died. The build now lives beside the distro's ffmpeg as ffmpeg-gdh
    (named ffmpeg-vbi until 2026-11-24), and only the caption recorder should
    prefer it. Drives the built binary's
    --cc-probe and --video-probe (neither reads the settings file) with PATH set
    to a scratch dir of stub scripts, and reads the "ffmpeg:" line each prints."""
    if not sys.platform.startswith("linux"):
        print("SKIP: caption ffmpeg resolution (post-build): video/caption recording is Linux-only")
        return 0

    def stub(path: Path, devices: str) -> None:
        path.write_text(
            "#!/bin/sh\n"
            "case \"$*\" in\n"
            "  *-encoders*) echo ' V..... libx264              H.264 stub'; exit 0 ;;\n"
            f"  *-devices*) echo '{devices}'; exit 0 ;;\n"
            "  *-muxers*) echo ' E  scc             Scenarist stub'; exit 0 ;;\n"
            "  *-version*) echo 'ffmpeg version stub'; exit 0 ;;\n"
            "esac\n"
            "exit 0\n",
            encoding="utf-8",
        )
        path.chmod(0o755)

    def probed(mode: str, env: dict) -> Optional[str]:
        try:
            ran = subprocess.run([str(gui_path), mode], capture_output=True, text=True,
                                 timeout=60, env=env)
        except subprocess.TimeoutExpired:
            return None
        for line in ran.stdout.splitlines():
            if line.startswith("ffmpeg:"):
                return line.split(":", 1)[1].strip()
        return ""

    with tempfile.TemporaryDirectory(prefix="misrc_cc_ffmpeg_guard_") as temp_root:
        both = Path(temp_root) / "both"
        plain = Path(temp_root) / "plain"
        both.mkdir()
        plain.mkdir()
        stub(both / "ffmpeg", " D  v4l2          stub")
        stub(both / "ffmpeg-gdh", " D  v4l2vbi       stub")
        stub(plain / "ffmpeg", " D  v4l2          stub")
        base_env = {k: v for k, v in os.environ.items() if k != "MISRC_FFMPEG"}

        cases = [
            ("ffmpeg-gdh installed", dict(base_env, PATH=str(both)),
             both / "ffmpeg", both / "ffmpeg-gdh"),
            ("no ffmpeg-gdh: captions fall back to the video ffmpeg", dict(base_env, PATH=str(plain)),
             plain / "ffmpeg", plain / "ffmpeg"),
            ("MISRC_FFMPEG governs both", dict(base_env, PATH=str(both), MISRC_FFMPEG=str(plain / "ffmpeg")),
             plain / "ffmpeg", plain / "ffmpeg"),
        ]
        for name, env, want_video, want_cc in cases:
            video = probed("--video-probe", env)
            cc = probed("--cc-probe", env)
            if video is None or cc is None:
                return fail(f"caption ffmpeg resolution ({name}): a probe timed out")
            if video != str(want_video):
                return fail(f"caption ffmpeg resolution ({name}): --video-probe chose {video!r}, "
                            f"expected {str(want_video)!r}")
            if cc != str(want_cc):
                return fail(f"caption ffmpeg resolution ({name}): --cc-probe chose {cc!r}, "
                            f"expected {str(want_cc)!r} (gui_video_record_cc_ffmpeg_path)")
    return 0


def check_record_gate_post_build(gui_path: Path) -> int:
    """Run the built GUI's --record-gate-selftest: with a finalize in flight
    gui_record_start refuses, and with none it gets past the gate."""
    try:
        ran = subprocess.run([str(gui_path), "--record-gate-selftest"], capture_output=True,
                             text=True, timeout=60)
    except subprocess.TimeoutExpired:
        return fail("misrc_gui --record-gate-selftest timed out")
    if ran.returncode != 0 or "record gate selftest passed" not in ran.stdout:
        return fail(f"misrc_gui --record-gate-selftest failed (rc={ran.returncode}):\n"
                    f"{ran.stdout.strip()}\n{ran.stderr.strip()}")
    print("record gate selftest passed")
    return 0


def check_session_launch_file_post_build(gui_path: Path) -> int:
    """Run the built GUI's --session-selftest (overlay applied, never saved,
    bad files refused) and confirm --help advertises --session."""
    if gui_path.suffix != ".exe":
        helped = subprocess.run([str(gui_path), "--help"], capture_output=True, text=True, timeout=60)
        if "--session <path.json>" not in helped.stdout:
            return fail("misrc_gui --help does not list --session <path.json>")
    try:
        ran = subprocess.run([str(gui_path), "--session-selftest"], capture_output=True,
                             text=True, timeout=120)
    except subprocess.TimeoutExpired:
        return fail("misrc_gui --session-selftest timed out")
    if ran.returncode != 0:
        return fail(f"misrc_gui --session-selftest failed (rc={ran.returncode}):\n"
                    f"{ran.stdout.strip()}\n{ran.stderr.strip()}")
    print(ran.stdout.strip().splitlines()[-1] if ran.stdout.strip() else "session selftest passed")
    return 0


# The capture-metadata descriptor order. The session parser, the capture-log
# block, the sidecar's asset object and the panel's rows all walk this one
# table, so its order is the log's line order and the sidecar's key order --
# what downstream readers (the toolkit) see. Change it deliberately or not at all.
CAPTURE_META_FIELD_ORDER = (
    "client_name", "display_name", "index", "label", "format", "tape_speed",
    "video_system", "hifi_audio_equipped", "black_and_white", "notes",
    "asset_id", "client_id", "operator",
)
CAPTURE_META_ASSET_KEYS = CAPTURE_META_FIELD_ORDER[:-1]   # operator is top-level
CAPTURE_META_SIDECAR_KEYS = (
    "schema", "state", "linked", "asset", "operator", "operator_source", "session_file",
    "misrc_gui_version", "computer_name", "device", "capture_format", "started_at",
    "ended_at", "capture_seconds", "output_path", "base_name", "log_file", "rf_channels", "files",
    "stream_sync", "result",
)
# "stream_sync": the audio-vs-RF start skew (gui_stream_sync.h), or null.
CAPTURE_META_STREAM_SYNC_KEYS = (
    "audio_minus_rf_ns", "audio_minus_rf_audio_samples", "rf_method", "audio_method",
    "anchors", "jitter_ns", "usable", "reason",
)
# The two capture-log lines a --session "rf_channels" request adds (only then).
CAPTURE_META_RF_LOG_KEYS = ("rf_channels_requested", "rf_channels_recorded")
CAPTURE_META_AUDIO_KEYS = (
    "audio_4ch", "audio_2ch_12", "audio_2ch_34",
    "audio_1ch_1", "audio_1ch_2", "audio_1ch_3", "audio_1ch_4",
)


def check_capture_metadata_contract(repo_root: Path) -> int:
    """Capture metadata (what a capture is OF) lives outside the settings, in
    core/gui_capture_meta.c, and reaches three outputs that other programs
    read: the capture log's "Capture metadata <key>: <value>" block, the
    {base}_{dateTag}_capture_meta.json sidecar next to it, and the RF FLAC
    tags written at encoder init. This pins the parts a reader depends on --
    the descriptor order, the literals, the tag names, the shared stem -- and
    the panel lock that keeps a linked capture honest: no edit while linked,
    while recording, or on a seat whose files are written elsewhere (an
    M-Client records on the server). Since the v1.2.8 sync upstream's saved
    Ingest metadata (its window and its "Ingest metadata ..." log block) sits
    beside this per-run block; both must be present, neither replaces the
    other. The legacy net client records locally since that sync, so its old
    "refuse to forward a linked Record to the server" check is retired."""
    base = repo_root / "misrc_tools/misrc_gui"
    try:
        meta_c = strip_c_comments(read_text(base / "core/gui_capture_meta.c"))
        record_c = strip_c_comments(read_record_c(base))
        sidecar_h = read_text(base / "output/gui_capture_sidecar.h")
        sidecar_c = strip_c_comments(read_text(base / "output/gui_capture_sidecar.c"))
        capture_c =strip_c_comments(read_text(base / "input/gui_capture.c"))
        panel_c = strip_c_comments(read_text(base / "ui/gui_capture_meta_panel.c"))
        ui_c = strip_c_comments(read_text(base / "ui/gui_ui.c"))
        flac_c = strip_c_comments(read_text(repo_root / "misrc_tools/common/flac_writer.c"))
        meson = read_text(repo_root / "misrc_tools/meson.build")
    except OSError as exc:
        return fail(f"capture metadata guard: cannot read a source file: {exc}")

    table = meta_c[meta_c.find("s_fields[] = {"):]
    table = table[:table.find("};")]
    keys = re.findall(r'(?:META_STR_FIELD\(|\{)\s*"([a-z_]+)"', table)
    if tuple(keys) != CAPTURE_META_FIELD_ORDER:
        return fail("gui_capture_meta.c: the descriptor order changed:\n"
                    f"  now:    {', '.join(keys)}\n  pinned: {', '.join(CAPTURE_META_FIELD_ORDER)}\n"
                    "It is the capture log's line order and the sidecar's key order; downstream "
                    "readers see it. Update CAPTURE_META_FIELD_ORDER only on purpose.")

    for needle, why in (
        ('"Capture metadata %s: %s"', "the log block's line format"),
        ('_misrc_capture.log', "the capture log's name (the sidecar shares its stem)"),
        ('"MISRC_ASSET_ID"', "the RF FLAC asset tag"),
        ('"MISRC_RF_CHANNEL"', "the RF FLAC channel tag"),
        ('"MISRC_CAPTURE_META"', "the RF FLAC tag naming the sidecar"),
        ("gui_record_gdh_build_stem(", "the sidecar's stem, derived like the log's"),
        ("initial_tags", "FLAC tags written at encoder init"),
    ):
        if needle not in record_c:
            return fail(f"gui_record.c: {needle} is gone ({why})")
    # The sidecar's stem must be the capture log's: upstream names the log
    # {base}_{dateTag}_misrc_capture.log in gui_record_open_session_log, so the
    # fork's stem builder derives base and dateTag from the same sources in the
    # same order (--capture-meta-selftest proves the shared stem at runtime).
    stem_at = record_c.find("static void gui_record_gdh_build_stem(")
    stem_body = record_c[stem_at:record_c.find("\n}", stem_at)] if stem_at >= 0 else ""
    order = [stem_body.find(n) for n in (
        "sanitize_tag(", "gui_record_extract_timestamp_token(", "app->capture_timestamp",
        "gui_record_build_system_timestamp(", '"session"')]
    if min(order) < 0 or order != sorted(order):
        return fail("gui_record_gdh.c: gui_record_gdh_build_stem no longer derives base and dateTag "
                    "the way gui_record_open_session_log names the capture log (sanitize_tag, "
                    "path timestamp token, capture_timestamp, system timestamp, \"session\"); the "
                    "sidecar would stop sharing the log's stem")
    # Both metadata blocks: upstream's saved Ingest metadata and the fork's
    # per-run Capture metadata.
    if not re.search(r'"Ingest metadata [a-z_]+: %s"', record_c):
        return fail("gui_record.c: upstream's \"Ingest metadata <key>: <value>\" log block is gone; "
                    "since the v1.2.8 sync it stays beside the fork's Capture metadata block")
    for needle in ('"_capture_meta.json"', '"misrc-gui.capture-meta/1"'):
        if needle not in sidecar_h:
            return fail(f"gui_capture_sidecar.h: {needle} is gone (the sidecar's name/schema)")
    # rf_channels: a --session's request beside what the recording used.
    for key in CAPTURE_META_RF_LOG_KEYS:
        if f'"Capture metadata %s: A=%s B=%s", "{key}"' not in record_c:
            return fail(f"gui_record.c: the \"Capture metadata {key}: A=on|off B=on|off\" log line is "
                        "gone (the toolkit reads the rf_channels request against what was recorded)")
    for needle in ('"rf_channels"', '{\\"requested\\": ', '\\"recorded\\": {\\"a\\": '):
        if needle not in sidecar_c:
            return fail(f"gui_capture_sidecar.c: {needle} is gone (the sidecar's rf_channels key: "
                        "requested {a, b} | null, recorded {a, b})")
    # stream_sync: the audio-vs-RF start skew, filled only by the complete write.
    for needle in ('sk_key(&k, 1, "stream_sync");', '{\\"audio_minus_rf_ns\\": ',
                   '\\"anchors\\": {\\"rf\\": %u, \\"audio\\": %u}'):
        if needle not in sidecar_c:
            return fail(f"gui_capture_sidecar.c: {needle} is gone (the sidecar's stream_sync key)")
    gdh_c = read_text(repo_root / "misrc_tools/misrc_gui/output/gui_record_gdh.c")
    write = func_body_from(gdh_c, "static bool gui_record_gdh_write_sidecar(")
    complete_at = write.find("if (complete) {")
    sync_at = write.find("gui_stream_sync_result(&sync_result);")
    if complete_at < 0 or sync_at < complete_at or "s.have_stream_sync = true;" not in write:
        return fail("gui_record_gdh_write_sidecar: stream_sync must be filled from "
                    "gui_stream_sync_result() in the complete write only")
    if "initial_tags" not in flac_c or "initial_tags_dropped" not in flac_c:
        return fail("common/flac_writer.c: the initial_tags hunk is gone -- the capture-metadata FLAC "
                    "tags would only be written at finalize, and a crash would lose the link. Keep "
                    "the fork's hunk on upstream syncs.")

    start = panel_c.find("bool gui_capture_meta_panel_can_edit(")
    can_edit = panel_c[start:panel_c.find("\n}", start)] if start >= 0 else ""
    if "gui_app_effective_recording(" not in can_edit or "linked" not in can_edit:
        return fail("gui_capture_meta_panel.c: can_edit must lock while linked and while "
                    "gui_app_effective_recording() (the snapshot taken at start is what the files carry)")
    start = panel_c.find("static bool meta_seat_records_elsewhere(")
    elsewhere = panel_c[start:panel_c.find("\n}", start)] if start >= 0 else ""
    if ("meta_seat_records_elsewhere(" not in can_edit
            or "GUI_NET_MODE_MONITOR_CLIENT" not in elsewhere):
        return fail("gui_capture_meta_panel.c: can_edit must lock on a seat that records elsewhere "
                    "(meta_seat_records_elsewhere: an M-Client, whose files the server writes)")

    start = ui_c.find("static void gui_ui_commit_text_edit(")
    commit = ui_c[start:ui_c.find("\n}", start)] if start >= 0 else ""
    meta_at = commit.find("gui_ui_is_meta_field(")
    ret_at = commit.find("return;", meta_at)
    save_at = commit.find("gui_settings_save(")
    if meta_at < 0 or ret_at < 0 or save_at < 0 or not (meta_at < ret_at < save_at):
        return fail("gui_ui.c: a capture-metadata edit must return before gui_settings_save() in "
                    "gui_ui_commit_text_edit -- the values are per-run and never saved")
    for needle, what in (('CLAY_ID("IngestButton")', "upstream's Ingest metadata toolbar button"),
                         ('CLAY_ID("MetadataIconButton")', "the fork's capture-metadata panel button"),
                         ("render_metadata_window(app)", "upstream's Ingest metadata window")):
        if needle not in ui_c:
            return fail(f"gui_ui.c: {what} is gone ({needle}); since the v1.2.8 sync both metadata "
                        "surfaces exist side by side")

    for src in ("'misrc_gui/core/gui_capture_meta.c'", "'misrc_gui/output/gui_capture_sidecar.c'",
                "'misrc_gui/ui/gui_capture_meta_panel.c'"):
        if src not in meson:
            return fail(f"meson.build: {src} is not built")
    return 0


def _check_sidecar_json(path: Path, data: object) -> Optional[str]:
    """Key set and types of one capture-meta sidecar; None when it is valid."""
    if not isinstance(data, dict):
        return "not a JSON object"
    if tuple(data.keys()) != CAPTURE_META_SIDECAR_KEYS:
        return f"top-level keys {list(data.keys())} != {list(CAPTURE_META_SIDECAR_KEYS)}"
    if data["schema"] != "misrc-gui.capture-meta/1":
        return f"schema {data['schema']!r}"
    if data["state"] not in ("recording", "complete"):
        return f"state {data['state']!r}"
    if not isinstance(data["linked"], bool):
        return "linked is not a bool"
    asset = data["asset"]
    if not isinstance(asset, dict) or tuple(asset.keys()) != CAPTURE_META_ASSET_KEYS:
        return f"asset keys {list(asset.keys()) if isinstance(asset, dict) else asset!r}"
    for k, v in asset.items():
        if k == "index":
            ok = v is None or (isinstance(v, int) and not isinstance(v, bool) and v >= 0)
        elif k in ("hifi_audio_equipped", "black_and_white"):
            ok = v is None or isinstance(v, bool)
        else:
            ok = isinstance(v, str)
        if not ok:
            return f"asset.{k} has the wrong type: {v!r}"
    if data["linked"] and not all(asset[k] for k in ("asset_id", "client_id", "client_name",
                                                      "display_name", "label", "format")):
        return "linked but a required asset field is empty"
    if not isinstance(data["operator"], str) or not data["operator"]:
        return "operator is not a non-empty string"
    if data["operator_source"] not in ("session", "os_login"):
        return f"operator_source {data['operator_source']!r}"
    for k in ("session_file",):
        if data[k] is not None and not isinstance(data[k], str):
            return f"{k} is not a string or null"
    for k in ("misrc_gui_version", "computer_name", "capture_format", "output_path", "base_name", "log_file"):
        if not isinstance(data[k], str):
            return f"{k} is not a string"
    rf = data["rf_channels"]
    if not isinstance(rf, dict) or tuple(rf.keys()) != ("requested", "recorded"):
        return f"rf_channels {rf!r}"
    for k in ("requested", "recorded"):
        pair = rf[k]
        if k == "requested" and pair is None:
            continue
        if not isinstance(pair, dict) or tuple(pair.keys()) != ("a", "b") or \
                not all(isinstance(v, bool) for v in pair.values()):
            return f"rf_channels.{k} {pair!r}"
    if data["capture_format"] not in ("FLAC", "RAW"):
        return f"capture_format {data['capture_format']!r}"
    dev = data["device"]
    if not isinstance(dev, dict) or set(dev) != {"name", "type"} or not all(isinstance(x, str) for x in dev.values()):
        return f"device {dev!r}"
    stamp = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
    if not isinstance(data["started_at"], str) or not stamp.match(data["started_at"]):
        return f"started_at {data['started_at']!r}"
    complete = data["state"] == "complete"
    if complete:
        if not isinstance(data["ended_at"], str) or not stamp.match(data["ended_at"]):
            return f"complete but ended_at {data['ended_at']!r}"
        if not isinstance(data["capture_seconds"], (int, float)) or isinstance(data["capture_seconds"], bool):
            return f"complete but capture_seconds {data['capture_seconds']!r}"
    files = data["files"]
    if not isinstance(files, dict) or tuple(files.keys()) != ("rf_a", "rf_b", "video", "closed_captions", "audio"):
        return f"files keys {list(files.keys()) if isinstance(files, dict) else files!r}"
    names = [data["log_file"]]
    for ch in ("rf_a", "rf_b"):
        rf = files[ch]
        if rf is None:
            continue
        if not isinstance(rf, dict) or tuple(rf.keys()) != ("name", "bits", "sample_rate_hz", "samples", "bytes"):
            return f"files.{ch} keys {rf!r}"
        if not isinstance(rf["name"], str) or not isinstance(rf["bits"], int) or not isinstance(rf["sample_rate_hz"], int):
            return f"files.{ch} types {rf!r}"
        for k in ("samples", "bytes"):
            if rf[k] is not None and not isinstance(rf[k], int):
                return f"files.{ch}.{k} {rf[k]!r}"
            if complete and rf[k] is None:
                return f"complete but files.{ch}.{k} is null"
        names.append(rf["name"])
        if complete and not (path.parent / rf["name"]).is_file():
            return f"files.{ch}.name {rf['name']!r} is not a file next to the sidecar"
        if complete and (path.parent / rf["name"]).stat().st_size != rf["bytes"]:
            return f"files.{ch}.bytes does not match the file on disk"
    for k in ("video", "closed_captions"):
        if files[k] is not None and not isinstance(files[k], str):
            return f"files.{k} {files[k]!r}"
        names.append(files[k])
    audio = files["audio"]
    if not isinstance(audio, dict) or tuple(audio.keys()) != CAPTURE_META_AUDIO_KEYS:
        return f"files.audio keys {audio!r}"
    for k, v in audio.items():
        if v is not None and not isinstance(v, str):
            return f"files.audio.{k} {v!r}"
        names.append(v)
    for n in names:
        if n is not None and ("/" in n or "\\" in n):
            return f"{n!r} is not a basename"
    if not (path.parent / data["log_file"]).is_file():
        return f"log_file {data['log_file']!r} is not next to the sidecar"
    if not path.name.endswith("_capture_meta.json") or \
            data["log_file"][:-len("_misrc_capture.log")] != path.name[:-len("_capture_meta.json")]:
        return "the sidecar and the log do not share a stem"
    sync = data["stream_sync"]
    if sync is not None:
        # Only the "complete" write measures it, and only on cxadc with its
        # clockgen audio (Linux); every other sidecar says null.
        if not complete:
            return f"recording but stream_sync {sync!r}"
        if not isinstance(sync, dict) or tuple(sync.keys()) != CAPTURE_META_STREAM_SYNC_KEYS:
            return f"stream_sync keys {list(sync.keys()) if isinstance(sync, dict) else sync!r}"
        if not isinstance(sync["usable"], bool):
            return f"stream_sync.usable {sync['usable']!r}"
        for k in ("audio_minus_rf_ns", "audio_minus_rf_audio_samples"):
            v = sync[k]
            if sync["usable"] != (isinstance(v, int) and not isinstance(v, bool)) or \
                    (not sync["usable"] and v is not None):
                return f"stream_sync.{k} {v!r} with usable={sync['usable']}"
        if sync["rf_method"] != "release_crossing" or \
                sync["audio_method"] not in ("alsa_htstamp", "clock", "mixed", "none"):
            return f"stream_sync methods {sync['rf_method']!r}/{sync['audio_method']!r}"
        for k in ("anchors", "jitter_ns"):
            pair = sync[k]
            if not isinstance(pair, dict) or tuple(pair.keys()) != ("rf", "audio") or \
                    not all(isinstance(v, int) and not isinstance(v, bool) and v >= 0 for v in pair.values()):
                return f"stream_sync.{k} {pair!r}"
        if sync["usable"] != (sync["reason"] is None) or \
                (sync["reason"] is not None and not isinstance(sync["reason"], str)):
            return f"stream_sync.reason {sync['reason']!r} with usable={sync['usable']}"
    result = data["result"]
    if complete:
        # drops/waits counts, plus the recording verdict (fork, 2026-11-17:
        # upstream's "Recording incomplete", written for the toolkit too).
        if not isinstance(result, dict) or set(result) != {"drops", "waits", "complete", "source_loss"} or \
                not all(isinstance(result[k], int) and not isinstance(result[k], bool)
                        for k in ("drops", "waits", "source_loss")) or \
                not isinstance(result["complete"], bool):
            return f"complete but result {result!r}"
    elif result is not None:
        return f"recording but result {result!r}"
    return None


def check_cli_flac_true_total_samples(repo_root: Path) -> int:
    """GDH fork: the CLI's RF FLAC finalize keeps STREAMINFO total_samples the
    true count, like the GUI's (guard "FLAC STREAMINFO total_samples runtime").
    Upstream v1.2.7's cli_finalize_rf_flac_metadata() writes total/1000, which
    truncates decodes in readers that trust the field."""
    src = strip_c_comments(read_text(repo_root / "misrc_tools/misrc_capture/misrc_capture.c"))
    start = src.find("static bool cli_finalize_rf_flac_metadata(")
    if start < 0:
        return 0  # upstream dropped the pass: nothing scales the count any more
    body = src[start:src.find("\n}\n", start)]
    if not re.search(r"stored_samples\s*=\s*total_samples\s*;", body):
        return fail("misrc_capture.c: cli_finalize_rf_flac_metadata() no longer writes the true "
                    "total_samples into STREAMINFO (upstream scales it by 1/1000)")
    if re.search(r"total_samples\s*/\s*1000", body):
        return fail("misrc_capture.c: cli_finalize_rf_flac_metadata() divides total_samples by 1000 again")
    return 0


def check_no_self_install(repo_root: Path) -> int:
    """GDH fork: a GDH build never replaces itself with harrypm's release.

    Upstream v1.2.7's updater downloads its platform asset and swaps it in for
    the running binary after two clicks (or --install-update --yes). On a
    capture host that would drop the fork's record path, streaming and capture
    metadata. gui_updater_install_asset() is the one install path (the GUI's
    Install button and the CLI both call it): it must refuse any asset that is
    not on a loopback host (the update_cli meson test's local server) before
    it locates or touches the running executable."""
    src = strip_c_comments(read_text(repo_root / "misrc_tools/misrc_gui/core/gui_updater.c"))
    start = src.find("bool gui_updater_install_asset(")
    if start < 0:
        return fail("gui_updater.c: gui_updater_install_asset() not found; the self-install guard needs updating")
    body = src[start:src.find("\n}\n", start)]
    refuse = body.find("self-update is disabled in GDH builds")
    if refuse < 0:
        return fail("gui_updater.c: gui_updater_install_asset() no longer refuses a real release; "
                    "a GDH build could replace itself with upstream's")
    gate = body.rfind("gui_updater_url_scheme_ok(asset_url)", 0, refuse)
    if gate < 0 or "!gui_updater_ci_starts_with(asset_url, \"http://\")" not in body[:refuse]:
        return fail("gui_updater.c: the self-install refusal is no longer limited to non-loopback assets")
    exe = body.find("gui_updater_get_executable_path(")
    if exe >= 0 and exe < refuse:
        return fail("gui_updater.c: the install pipeline locates the executable before the GDH refusal")
    return 0


def check_usbref_device_match_post_build(gui_path: Path) -> int:
    """Run the built GUI's --preview-match-selftest: the remembered USB
    reference dongle is found by its USB port, not by /dev/videoN, which
    follows probe order (wm's two dongles swapped numbers across the F45
    reboot, and a path match then opened the wrong one). A saved port that
    matches nothing must open nothing rather than fall back to the path."""
    try:
        ran = subprocess.run([str(gui_path), "--preview-match-selftest"],
                             capture_output=True, text=True, timeout=60)
    except subprocess.TimeoutExpired:
        return fail("misrc_gui --preview-match-selftest timed out")
    if ran.returncode != 0 or "preview match selftest: PASS" not in ran.stdout:
        return fail(f"misrc_gui --preview-match-selftest failed (rc={ran.returncode}):\n"
                    f"{ran.stdout.strip()[-3000:]}\n{ran.stderr.strip()[-1000:]}")
    return 0


def check_audio_level_post_build(gui_path: Path) -> int:
    """Run the built GUI's --audio-level-selftest (the ametadata line parser and
    the meter fill) and, when ffmpeg is on PATH, --audio-level-test against a
    synthetic 440 Hz source: the child must start, report a peak through the
    stderr pipe and be reaped, with no sound card involved."""
    try:
        ran = subprocess.run([str(gui_path), "--audio-level-selftest"],
                             capture_output=True, text=True, timeout=60)
    except subprocess.TimeoutExpired:
        return fail("misrc_gui --audio-level-selftest timed out")
    if ran.returncode != 0 or "audio level selftest: PASS" not in ran.stdout:
        return fail(f"misrc_gui --audio-level-selftest failed (rc={ran.returncode}):\n"
                    f"{ran.stdout.strip()[-2000:]}")
    if sys.platform.startswith("linux") and shutil.which("ffmpeg"):
        try:
            live = subprocess.run([str(gui_path), "--audio-level-test",
                                   "lavfi:sine=frequency=440:sample_rate=48000,volume=0.25", "3"],
                                  capture_output=True, text=True, timeout=60)
        except subprocess.TimeoutExpired:
            return fail("misrc_gui --audio-level-test timed out")
        if live.returncode != 0 or "[AUTO] level:" not in live.stdout:
            return fail(f"misrc_gui --audio-level-test produced no reading (rc={live.returncode}):\n"
                        f"{live.stdout.strip()[-1500:]}\n{live.stderr.strip()[-1000:]}")
    return 0


def check_video_timeline_post_build(gui_path: Path) -> int:
    """Run the built GUI's --video-timeline-selftest: frames placed on the
    reference MKV's fixed-rate timeline by their own timestamps stay within one
    slot of ideal over 2 h at +-50 ppm with USB jitter, never flip-flop between
    a repeat and a skip, and fill lost fields."""
    try:
        ran = subprocess.run([str(gui_path), "--video-timeline-selftest"],
                             capture_output=True, text=True, timeout=120)
    except subprocess.TimeoutExpired:
        return fail("misrc_gui --video-timeline-selftest timed out")
    if ran.returncode != 0 or "video timeline selftest: PASS" not in ran.stdout:
        return fail(f"misrc_gui --video-timeline-selftest failed (rc={ran.returncode}):\n"
                    f"{ran.stdout.strip()[-3000:]}\n{ran.stderr.strip()[-1000:]}")
    return 0


def check_video_encode_post_build(gui_path: Path) -> int:
    """Run the built GUI's --video-encode-selftest: the reference MKV's ffmpeg
    argv for a matrix of encode options -- pixel format, profile, per-field
    chroma, CRF/preset/keyframe, zerolatency only with audio, clamping. The
    recorder is Linux-only; elsewhere the mode reports a skip."""
    try:
        ran = subprocess.run([str(gui_path), "--video-encode-selftest"],
                             capture_output=True, text=True, timeout=60)
    except subprocess.TimeoutExpired:
        return fail("misrc_gui --video-encode-selftest timed out")
    if not sys.platform.startswith("linux") and "skipped (Linux only)" in ran.stdout and ran.returncode == 0:
        print("  (video encode selftest skipped: the recorder is Linux-only)")
        return 0
    if ran.returncode != 0 or "video encode selftest: PASS" not in ran.stdout:
        return fail(f"misrc_gui --video-encode-selftest failed (rc={ran.returncode}):\n"
                    f"{ran.stdout.strip()[-3000:]}\n{ran.stderr.strip()[-1000:]}")
    return 0


def check_capture_metadata_post_build(gui_path: Path) -> int:
    """Run the built GUI's --capture-meta-selftest (a linked FLAC A+B and an
    unlinked RAW recording from the Simulated device; it asserts the sidecar,
    the log block and the FLAC tags itself), then json.loads every sidecar it
    left and checks the key set and every type -- the contract a downstream
    reader parses against."""
    if gui_path.suffix == ".exe":
        print("SKIP: capture metadata selftest (post-build) on Windows")
        return 0
    with tempfile.TemporaryDirectory(prefix="misrc_capture_meta_guard_") as temp_root:
        out = Path(temp_root) / "out"
        env = dict(os.environ, TMPDIR=temp_root)
        try:
            ran = subprocess.run([str(gui_path), "--capture-meta-selftest", str(out)],
                                 capture_output=True, text=True, timeout=240, env=env)
        except subprocess.TimeoutExpired:
            return fail("misrc_gui --capture-meta-selftest timed out")
        if ran.returncode == 2 or "no simulated device" in ran.stderr:
            print("SKIP: capture metadata selftest (post-build): the Simulated device did not run "
                  f"headless here (rc={ran.returncode}): {ran.stderr.strip().splitlines()[-1:]}")
            return 0
        if ran.returncode != 0:
            return fail(f"misrc_gui --capture-meta-selftest failed (rc={ran.returncode}):\n"
                        f"{ran.stdout.strip()}")
        sidecars = sorted(out.rglob("*_capture_meta.json"))
        if len(sidecars) != 3:
            return fail(f"--capture-meta-selftest left {len(sidecars)} sidecar(s), expected 3 "
                        "(linked + unlinked + source_loss)")
        for sidecar in sidecars:
            try:
                data = json.loads(sidecar.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                return fail(f"{sidecar.name} is not valid JSON: {exc}")
            problem = _check_sidecar_json(sidecar, data)
            if problem:
                return fail(f"{sidecar.parent.name}/{sidecar.name}: {problem}")
        loaded = [json.loads(p.read_text(encoding="utf-8")) for p in sidecars]
        # The recording verdict: the source_loss run reported input loss and
        # must be incomplete; the others are complete unless they dropped.
        for path, d in zip(sidecars, loaded):
            res = d["result"]
            lossy = path.parent.name == "source_loss"
            if lossy and (res["complete"] is not False or res["source_loss"] != 1):
                return fail(f"source_loss sidecar result {res!r}: expected complete false, source_loss 1")
            if not lossy and res["drops"] == 0 and res["complete"] is not True:
                return fail(f"{path.parent.name} sidecar result {res!r}: no drops but not complete")
        linked = [d["linked"] for d in loaded]
        if sorted(linked) != [False, False, True]:
            return fail(f"expected one linked and two unlinked sidecars, got linked={linked}")
        # The linked run's session asked for A only and the run recorded A+B;
        # the unlinked run had no request.
        for d in loaded:
            want = ({"requested": {"a": True, "b": False}, "recorded": {"a": True, "b": True}}
                    if d["linked"] else {"requested": None, "recorded": {"a": True, "b": True}})
            if d["rf_channels"] != want:
                return fail(f"{'linked' if d['linked'] else 'unlinked'} sidecar rf_channels "
                            f"{d['rf_channels']!r} != {want!r}")
        leftovers = [p.name for p in out.rglob("*.tmp.*")]
        if leftovers:
            return fail(f"sidecar temp files left behind: {leftovers}")
    print(ran.stdout.strip().splitlines()[-1] if ran.stdout.strip() else "capture-meta selftest passed")
    return 0


def check_audio_record_alignment_contract(repo_root: Path) -> int:
    """Start discards through its producer cursor; Stop flushes through its own."""
    audio_c = read_text(repo_root / "misrc_tools/misrc_gui/output/gui_audio.c")
    buffer_manager_c = read_text(repo_root / "misrc_tools/common/buffer_manager.c")

    required_snippets = [
        (audio_c, "static uint64_t audio_discard_ring_to_start(", "discard to the producer cursor captured at Start"),
        (audio_c, "static uint64_t audio_flush_ring_to_files(", "flush to the producer cursor captured at Stop"),
        (audio_c, "s_audio_record_start_tail = atomic_load_explicit(", "latched Start cursor"),
        (audio_c, "s_audio_record_stop_tail = atomic_load_explicit(", "latched Stop cursor"),
        (audio_c, "static void audio_write_recorded_block(", "shared block-write helper"),
        # Boundary reads wait (bounded) only when a cut cursor lies ahead of the
        # producer: the Magewell line-in (PR #34) trails its RF by up to a
        # frame. Every other source has the data in the ring already, so the
        # read returns at once, as the timeout-0 reads before it did.
        (audio_c, "bufmgr_read_begin(a->bufmgr, BUF_CAPTURE_AUDIO, take, AUDIO_RECORD_CURSOR_WAIT_MS)", "bounded waits at the recorded boundaries"),
        (audio_c, "[AUDIO] Record start aligned", "start-alignment log line"),
        (audio_c, "[AUDIO] Record stop aligned", "stop-alignment log line"),
        (audio_c, "file_open_utf8(s_audio_record_paths[i]", "recording opens latched WAV output paths"),
        (audio_c, "bufmgr_read_begin(a->bufmgr, BUF_CAPTURE_AUDIO, len, 2);", "2 ms read timeout keeps the transition observation at ~2-4 ms"),
        (buffer_manager_c, "if (timeout_ms == 0) return NULL;", "timeout-0 read returns only full available chunks"),
    ]
    for text, snippet, label in required_snippets:
        if snippet not in text:
            return fail(f"Audio record alignment contract missing {label}: {snippet}")
    wait_match = re.search(r"#define AUDIO_RECORD_CURSOR_WAIT_MS (\d+)", audio_c)
    if not wait_match or int(wait_match.group(1)) > 1000:
        return fail("AUDIO_RECORD_CURSOR_WAIT_MS must be defined and at most 1000 ms "
                    "(the audio thread holds the meters and monitor while it waits)")

    # The transition handler must sit at the TOP of the audio loop, before
    # the main full-block read, so transitions are observed within the
    # short read-timeout spin instead of only at the next full block.
    thread_body = func_body_from(audio_c, "static int audio_thread_main(void *ctx)")
    loop_pos = thread_body.find("while (1) {")
    transition_pos = thread_body.find("int record_state = atomic_load(&s_audio_record_state);")
    read_pos = thread_body.find("bufmgr_read_begin(a->bufmgr, BUF_CAPTURE_AUDIO, len, 2);")
    if min(loop_pos, transition_pos, read_pos) < 0:
        return fail("Audio record alignment anchors not found in audio_thread_main")
    if not (loop_pos < transition_pos < read_pos):
        return fail("Audio record transition handler must sit at the top of the audio loop, before the main full-block read")

    # Start and Stop process their captured cursors before the full-block read.
    start_discard_pos = thread_body.find("audio_discard_ring_to_start(a);", transition_pos)
    stop_flush_pos = thread_body.find("audio_flush_ring_to_files(a)", transition_pos)
    if start_discard_pos < 0 or stop_flush_pos < 0:
        return fail("Audio record transitions must call the discard/flush helpers")
    if not (start_discard_pos < read_pos and stop_flush_pos < read_pos):
        return fail("Audio record transition handlers must run before the main full-block read")

    # The flush must write through the same conversion path (peaks + block
    # writer) rather than dropping the tail.
    flush_body = func_body_from(audio_c, "static uint64_t audio_flush_ring_to_files")
    for snippet in ["audio_update_peaks", "audio_write_recorded_block", "bufmgr_read_end"]:
        if snippet not in flush_body:
            return fail(f"audio_flush_ring_to_files must use the shared write path: missing {snippet}")
    return 0


def check_cxadc_sync_start_contract(repo_root: Path) -> int:
    """Static contract for the F1b synchronized card starts: after the
    sequential capture-start rate probes (which leave card 0's stream ~one
    probe duration behind card 1's in wall-clock content time), both cards
    are drained to their current 2 MiB release boundary and skipped to a
    common content instant T_ref BEFORE the RF lockstep thread starts, so
    the recorded A/B content offset is bounded by read granularity and
    measurement slop instead of the probe skew (~114 ms measured)."""
    cxadc_c = read_text(repo_root / "misrc_tools/misrc_gui/input/gui_cxadc.c")

    required_snippets = [
        (cxadc_c, "static void cxadc_sync_card_starts(", "synchronized-start routine"),
        (cxadc_c, "#define CXADC_SYNC_CHUNK_BYTES", "sync chunk granularity"),
        (cxadc_c, "#define CXADC_SYNC_LIVE_CHUNK_MIN_US", "live-detection threshold"),
        (cxadc_c, "#define CXADC_SYNC_GRID_LIVE_MIN_US", "grid-read live-detection threshold"),
        (cxadc_c, "#define CXADC_SYNC_TREF_MARGIN_US", "T_ref margin"),
        (cxadc_c, "#define CXADC_SYNC_MAX_DRAIN_BYTES", "drain byte cap"),
        (cxadc_c, "#define CXADC_SYNC_MAX_TOTAL_US", "total sync budget"),
        (cxadc_c, "static size_t s_cxadc_probe_consumed_bytes[CXADC_MAX_CARDS];", "per-session consumed grid reference"),
        (cxadc_c, "[CXADC] sync-start:", "sync-start log line"),
    ]
    for text, snippet, label in required_snippets:
        if snippet not in text:
            return fail(f"CXADC synchronized start contract missing {label}: {snippet}")

    sync_body = func_body_from(cxadc_c, "static void cxadc_sync_card_starts")
    for snippet in [
        "CXADC_SYNC_LIVE_CHUNK_MIN_US",          # phase-1 drain live heuristic
        "% CXADC_SYNC_RELEASE_BYTES",           # grid-align to the 2 MiB boundary grid
        "rem - (size_t)got",                    # exact-remainder consumption (no overshoot)
        "CXADC_SYNC_GRID_LIVE_MIN_US",          # grid-read full-period wait detection
        "cxadc_sync_read_card(ctx, i, buf, 1)",  # 1-byte boundary-crossing probe
        "probe_us >= 1000",                     # probe must truly block (crossing measured)
        "t_ref += CXADC_SYNC_TREF_MARGIN_US",   # common target with margin
        "delta_us * byte_rate",                 # skip bytes from content-time delta
        "card_sample_rate_hz[i]",               # per-card measured rate
        "tenbit_mode[i]",                       # per-card sample width
        "s_cxadc_probe_consumed_bytes[i]",       # grid reference from the probe's consumed count
    ]:
        if snippet not in sync_body:
            return fail(f"cxadc_sync_card_starts missing required logic: {snippet}")

    # The sync must run AFTER the capture-start probe loop and BEFORE the RF
    # capture thread is created, gated on two or more cards.
    start_body = func_body_from(
        cxadc_c, "int gui_cxadc_start(gui_app_t *app, int card_count, bool misrc_clockgen_mode)")
    probe_pos = start_body.find("cxadc_probe_and_cache_card_rate(app, i, s_cxadc.tenbit_mode[i],")
    sync_call_pos = start_body.find("cxadc_sync_card_starts(&s_cxadc, card_count);")
    gate_pos = start_body.find("if (card_count > 1) {")
    rf_thread_pos = start_body.find("thrd_create_with_priority(&s_cxadc.rf_thread,")
    if min(probe_pos, sync_call_pos, gate_pos, rf_thread_pos) < 0:
        return fail("CXADC sync-start ordering anchors not found in gui_cxadc_start")
    if not (probe_pos < sync_call_pos < rf_thread_pos):
        return fail("cxadc_sync_card_starts must run after the capture-start probes and before the RF thread starts")
    if not (gate_pos < sync_call_pos):
        return fail("cxadc_sync_card_starts must be gated on card_count > 1")
    return 0


def check_ci_regression_suite_contract(repo_root: Path) -> int:
    """The regression test suite (meson test: the loading/playback harnesses,
    the capture watchdog, the drag-and-drop pipeline, ...) must RUN in CI on
    every push/PR. A green build with unexecuted tests let three regressions
    sit latent from 2026-11-17 to 2026-12-12 (the gui_capture_watchdog_test
    duplicate-symbol link break, the threading.h sysfs unregistered-fclose
    abort in gui_rf_playback_start_test, and the stale-file drop veto):
    CI built binaries + smoke-tested them, and the local gate runs static
    guards + the main binary only - nothing ever executed the suite."""
    workflow = read_text(repo_root / ".github/workflows/build.yml")
    for snippet, label in [
        (
            'meson test -C "$BUILD_DIR" --print-errorlogs --timeout-multiplier',
            "the full regression suite run",
        ),
        ("if: matrix.arch == 'x86_64'", "the suite's single-arch gating"),
    ]:
        if snippet not in workflow:
            return fail(f"build.yml regression suite is missing {label}: {snippet}")
    return 0


def check_hifi34_per_channel_contract(repo_root: Path) -> int:
    """Hi-Fi decode on CH3/4 (gui_hifi34.c): PER-CHANNEL decoders
    (harrypm 2026-12-12: "the decoder is not channel isolated" - the panel
    decodes the channel it is opened on), and the monitor-cycle invariant:
    while a hifi34 worker exists its audio decode stays enabled (a CH1/2 <->
    CH3/4 or Audio Mon cycle used to disable the outgoing monitor source and
    nothing re-enabled it, killing the whole decode - the HiFi panel shares
    the audio path)."""
    h34_c = read_text(repo_root / "misrc_tools/misrc_gui/processing/gui_hifi34.c")
    for snippet, label in [
        ("gui_hifi34_get_status_channel", "the per-channel status"),
        ("gui_hifi34_copy_recent_channel", "the per-channel history ring"),
        ("panel_has_view(&app->panel_config_a, PANEL_VIEW_HIFI)", "the panel-driven decode candidates"),
        ("gui_rf_preview_worker_set_audio_enabled(w, true)", "the audio-enable invariant re-assert"),
    ]:
        if snippet not in h34_c:
            return fail(f"gui_hifi34.c per-channel decode is missing {label}: {snippet}")
    cvbs_c = read_text(repo_root / "misrc_tools/misrc_gui/signal/gui_cvbs.c")
    if "rf_routes_own_worker(s_rf_audio_source)" not in cvbs_c:
        return fail(
            "gui_cvbs.c must not audio-disable the gui_hifi34 override worker on a monitor "
            "source change (rf_routes_own_worker guard: only route-owned workers are "
            "re-enabled by the routes loop)"
        )
    panel_c = read_text(repo_root / "misrc_tools/misrc_gui/visualization/gui_hifi_panel.c")
    if "gui_hifi34_copy_recent_channel(channel," not in panel_c:
        return fail("gui_hifi_panel.c must render the channel it is opened on (per-channel ring)")
    return 0


def check_stream_sync_contract(repo_root: Path) -> int:
    """Static contract for the audio-vs-RF start skew (gui_stream_sync.h).
    The record press latches the RF and audio ring cursors together, but the
    newest RF byte is up to one 2 MiB driver release (~52 ms) old while the
    newest audio frame is ~1 ms old, so the RF and WAV files start up to a
    release apart in content time (52.7 ms measured on one capture,
    2026-12-08). Each producer logs (ring index, CLOCK_MONOTONIC) anchors;
    each record start marks both files' first ring index; finalize logs the
    skew. Pinned: the anchor sources, the marks, and the ring-index domains
    they share."""
    root = repo_root / "misrc_tools"
    cxadc_c = read_text(root / "misrc_gui/input/gui_cxadc.c")
    extract_c = read_text(root / "misrc_gui/processing/gui_extract.c")
    audio_c = read_text(root / "misrc_gui/output/gui_audio.c")
    record_c = read_text(root / "misrc_gui/output/gui_record.c")
    sync_h = read_text(root / "misrc_gui/output/gui_stream_sync.h")
    meson = read_text(root / "meson.build")

    for snippet in ("void gui_stream_sync_mark_rf_start(bool from_ring, uint64_t first_ring_sample);",
                    "void gui_stream_sync_mark_audio_start(size_t ring_tail, uint64_t bytes_written_before_tail);",
                    "void gui_stream_sync_result(gui_stream_sync_result_t *out);"):
        if snippet not in sync_h:
            return fail(f"gui_stream_sync.h: {snippet} is gone")
    for src in ("'misrc_gui/output/gui_stream_sync.c'", "'test/gui_stream_sync_harness.c'"):
        if src not in meson:
            return fail(f"meson.build: {src} is not built")

    # RF anchors: a card-0 read that waited at a 2 MiB grid boundary.
    rf_body = func_body_from(cxadc_c, "static int cxadc_capture_thread")
    for snippet in ("const uint64_t sync_fd_start = s_cxadc_probe_consumed_bytes[0];",
                    "gui_stream_sync_release_frontier(sync_fd_total, (uint64_t)count,",
                    "count == CXADC_READ_CHUNK_BYTES",
                    "CXADC_STREAM_SYNC_BLOCKED_NS",
                    "gui_stream_sync_note_anchor(GUI_STREAM_SYNC_RF,",
                    "sync_dropped_samples += output_samples;",
                    "gui_stream_sync_note_discontinuity(GUI_STREAM_SYNC_RF);"):
        if snippet not in rf_body:
            return fail(f"cxadc_capture_thread: stream-sync RF anchor logic missing: {snippet}")
    # cxadc_char_read fills the whole request, waiting at the grid boundary
    # inside it: the read that waits starts off the grid, so a test for
    # "starts on the grid" never fires (0 RF anchors on the first rig
    # capture, 2026-12-08).
    if "% CXADC_STREAM_SYNC_RELEASE_BYTES == 0" in rf_body:
        return fail("cxadc_capture_thread: RF anchors must not require the read to start on the "
                    "2 MiB grid; use gui_stream_sync_release_frontier")
    # The two-card sync moves the fd: its byte counts must reach the RF thread.
    sync_body = func_body_from(cxadc_c, "static void cxadc_sync_card_starts")
    if sync_body.count("cxadc_sync_store_consumed(card_count, consumed_total);") != 2:
        return fail("cxadc_sync_card_starts: both exits must store the fd positions "
                    "(cxadc_sync_store_consumed) or the RF anchors leave the release grid")

    # Audio anchors: ALSA's monotonic status timestamps.
    for snippet in ("snd_pcm_sw_params_set_tstamp_mode(pcm, sw_params, SND_PCM_TSTAMP_ENABLE)",
                    "snd_pcm_sw_params_set_tstamp_type(pcm, sw_params, SND_PCM_TSTAMP_TYPE_MONOTONIC)"):
        if snippet not in cxadc_c:
            return fail(f"gui_cxadc.c: ALSA timestamp setup missing: {snippet}")
    for snippet in ("snd_pcm_status(ctx->audio_pcm, sync_status)",
                    "sync_frames_committed + (uint64_t)snd_pcm_status_get_avail(sync_status)",
                    "gui_stream_sync_note_discontinuity(GUI_STREAM_SYNC_AUDIO);"):
        if snippet not in cxadc_c:
            return fail(f"gui_cxadc.c: stream-sync audio anchor logic missing: {snippet}")
    start_body = func_body_from(
        cxadc_c, "int gui_cxadc_start(gui_app_t *app, int card_count, bool misrc_clockgen_mode)")
    tail_pos = start_body.find("const size_t sync_audio_tail0 = atomic_load_explicit(")
    rf_thread_pos = start_body.find("thrd_create_with_priority(&s_cxadc.rf_thread,")
    audio_thread_pos = start_body.find("thrd_create_with_priority(&s_cxadc.audio_thread,")
    begin_pos = start_body.find("gui_stream_sync_begin_capture(")
    if min(tail_pos, rf_thread_pos, audio_thread_pos, begin_pos) < 0 or \
            not (tail_pos < rf_thread_pos < audio_thread_pos < begin_pos):
        return fail("gui_cxadc_start: read the audio ring tail before any producer starts, and "
                    "begin the stream-sync capture after both threads started")
    if "gui_stream_sync_end_capture();" not in func_body_from(cxadc_c, "void gui_cxadc_stop(gui_app_t *app)"):
        return fail("gui_cxadc_stop: gui_stream_sync_end_capture() is gone")

    # Marks: the RF files' first ring sample, the WAV files' first frame.
    if "gui_stream_sync_mark_rf_start(bounded, start_byte / sizeof(uint32_t));" not in extract_c:
        return fail("gui_extract_set_recording: the RF stream-sync mark is gone")
    begin = func_body_from(audio_c, "void gui_audio_begin_recording(")
    bw_pos = begin.find("written_before_tail = atomic_load(")
    tail_pos = begin.find("s_audio_record_start_tail = atomic_load_explicit(")
    mark_pos = begin.find("gui_stream_sync_mark_audio_start(s_audio_record_start_tail, written_before_tail);")
    if min(bw_pos, tail_pos, mark_pos) < 0 or not (bw_pos < tail_pos < mark_pos):
        return fail("gui_audio_begin_recording: read bytes_written, then the tail, then mark the "
                    "audio stream-sync start (a commit moves the tail before the count)")
    if '"Stream sync: audio_minus_rf_ns=%lld' not in record_c:
        return fail("gui_record.c: the \"Stream sync: audio_minus_rf_ns=...\" log line is gone")
    return 0


def check_docs_layout_contract(repo_root: Path) -> int:
    """HARD rule (misrc_tools/misrc_gui/dev/docs_folder_rules.md):
    user-facing sub-docs live in docs/.

    The repository root may keep only the primary entry documents
    (README/CONTRIBUTING/INSTALLATION/TECHNICAL/UPDATE/LICENSE*). Any other
    loose .md file in the root belongs in docs/, which must exist together
    with its README.md index. Dev notes/prompt logs are governed by their own
    rule and live under misrc_tools/misrc_gui/dev/ (prompt_logs/ holds
    in-session logs as a tracked folder, not loose root files).
    """
    allowed = {
        "README.md",
        "CONTRIBUTING.md",
        "INSTALLATION.md",
        "TECHNICAL.md",
        "UPDATE.md",
    }
    loose = []
    for entry in sorted(repo_root.iterdir()):
        if not entry.is_file() or entry.suffix.lower() != ".md":
            continue
        if entry.name in allowed or entry.name.startswith("LICENSE"):
            continue
        loose.append(entry.name)
    if loose:
        return fail(
            "Documentation lives in docs/ (HARD rule, "
            "misrc_tools/misrc_gui/dev/docs_folder_rules.md): move loose root "
            "sub-doc(s) into docs/ and index them in docs/README.md: "
            + ", ".join(loose)
        )
    docs_dir = repo_root / "docs"
    if not docs_dir.is_dir():
        return fail(
            "docs/ folder is missing: user-facing sub-documents must live in "
            "docs/ (HARD rule, misrc_tools/misrc_gui/dev/docs_folder_rules.md)"
        )
    if not (docs_dir / "README.md").is_file():
        return fail("docs/README.md index is missing (docs folder HARD rule)")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="MISRC CI guard tests")
    parser.add_argument(
        "--static-only",
        action="store_true",
        help="Run static/text invariants only (skip runtime AppRun simulation)",
    )
    parser.add_argument(
        "--post-build",
        action="store_true",
        help="Post-build mode: also run binary-introspection guards (hsdaoh linkage, "
             "FX3 symbols) against --gui-path. Used by CI build jobs after misrc_gui is built.",
    )
    parser.add_argument(
        "--gui-path",
        type=Path,
        default=None,
        help="Path to the built misrc_gui binary for --post-build binary-introspection checks.",
    )
    args = parser.parse_args()

    repo_root = Path(__file__).resolve().parents[2]
    workflow_path = repo_root / ".github/workflows/build.yml"
    legacy_workflow_path = repo_root / ".github/workflows/release-sanity-build.yml"
    gui_c_path = repo_root / "misrc_tools/misrc_gui/core/misrc_gui.c"
    gui_settings_c_path = repo_root / "misrc_tools/misrc_gui/core/gui_settings.c"
    gui_ui_c_path = repo_root / "misrc_tools/misrc_gui/ui/gui_ui.c"
    flac_writer_c_path = repo_root / "misrc_tools/common/flac_writer.c"
    meson_path = repo_root / "misrc_tools/meson.build"
    installation_md_path = repo_root / "INSTALLATION.md"
    dev_notes_path = repo_root / "misrc_tools/misrc_gui/dev/dev_notes_README.md"
    icon_path = repo_root / "assets/Icons/MISRC_Icon.png"

    checks: List[Tuple[str, Callable[[], int]]] = [
        ("cross-platform workflow coverage", lambda: check_cross_platform_workflow_coverage(workflow_path)),
        ("shell script Git executable modes", lambda: check_shell_script_git_modes(repo_root)),
        ("actions runtime policy", lambda: check_actions_runtime_policy(workflow_path)),
        ("macOS brew install policy", lambda: check_macos_brew_install_policy(workflow_path)),
        ("macOS Intel FFmpeg policy", lambda: check_macos_intel_ffmpeg_policy(repo_root, workflow_path)),
        ("CI network retries", lambda: check_ci_network_retries(repo_root, workflow_path)),
        ("Linux raylib OpenGL policy", lambda: check_linux_raylib_gl_policy(meson_path, workflow_path)),
        ("macOS entitlement policy", lambda: check_macos_entitlement_policy(repo_root, workflow_path)),
        ("Windows mwadc_ffi.dll bundle policy", lambda: check_windows_mwadc_bundle_policy(workflow_path)),
        ("workflow FFT dependency policy", lambda: check_workflow_fft_dependency_policy(workflow_path)),
        ("MSYS2 toolchain policy", lambda: check_msys2_toolchain_policy(workflow_path)),
        ("libc direct-include contract", lambda: check_libc_direct_include_contract(repo_root)),
        ("meson FFT policy", lambda: check_meson_fft_policy(meson_path)),
        ("meson vendored hsdaoh policy", lambda: check_meson_vendored_hsdaoh_policy(meson_path)),
        ("meson FX3 native-build policy", lambda: check_meson_fx3_policy(meson_path)),
        ("cross-platform smoke tests", lambda: check_cross_platform_smoke_tests(workflow_path)),
        ("linux desktop metadata", lambda: check_linux_desktop_metadata(repo_root, workflow_path)),
        ("window identity contract", lambda: check_window_identity_contract(repo_root)),
        ("WM_CLASS matches GUI window class", lambda: check_wm_class_consistency(gui_c_path, repo_root)),
        ("native Wayland build and window platform", lambda: check_native_wayland_contract(repo_root)),
        ("macOS layout policy", lambda: check_macos_layout_policy(gui_ui_c_path)),
        ("macOS startup admin elevation contract", lambda: check_macos_admin_elevation_contract(gui_c_path)),
        ("Windows meson subsystem contract", lambda: check_windows_meson_subsystem_contract(meson_path)),
        ("dev version naming", lambda: check_dev_version_naming(repo_root, meson_path, workflow_path)),
        ("no tracked generated dirty sources", lambda: check_no_tracked_generated_dirty_sources(repo_root)),
        ("Windows GUI link no DLL import libs", lambda: check_windows_gui_link_no_dll_import_libs(meson_path)),
        ("optional-dep guard consistency", lambda: check_optional_dep_guard_consistency(repo_root)),
        ("debug-view runtime contract", lambda: check_debug_view_contract(gui_c_path)),
        ("debug mode contract (--debug / --debug-log)", lambda: check_debug_mode_contract(repo_root)),
        ("cut marker command contract (always a position)", lambda: check_cut_marker_command_contract(repo_root)),
        ("settings persistence contract", lambda: check_settings_persistence_contract(gui_settings_c_path)),
        ("UI scale integration contract", lambda: check_ui_scale_integration_contract(
            repo_root, gui_c_path, gui_settings_c_path, meson_path)),
        ("FLAC large-file offsets contract", lambda: check_flac_large_file_offsets_contract(flac_writer_c_path)),
        ("preview tap single-slot contract", lambda: check_preview_tap_single_slot_contract(repo_root)),
        ("alsa never stores a card index", lambda: check_alsa_never_stores_a_card_index(repo_root)),
        ("cxadc audio probe prefers a stable card id",
         lambda: check_cxadc_audio_probe_prefers_stable_card_id(repo_root)),
        ("bundled mediamtx contract", lambda: check_bundled_mediamtx_contract(repo_root)),
        ("rtsp settings round-trip", lambda: check_rtsp_settings_roundtrip(repo_root)),
        ("bitrate stepper survives a reload", lambda: check_bitrate_stepper_survives_a_reload(repo_root)),
        ("stream password is strong and unleaked", lambda: check_stream_password_is_strong_and_unleaked(repo_root)),
        ("LAN requires acknowledgement", lambda: check_lan_requires_acknowledgement(repo_root)),
        ("live readout cannot resize the panel", lambda: check_live_stream_readout_cannot_resize_the_panel(repo_root)),
        ("streaming children yield to RF", lambda: check_streaming_children_yield_to_rf(repo_root)),
        ("capture children I/O class", lambda: check_capture_children_io_class(repo_root)),
        ("GDH host installer", lambda: check_gdh_host_installer(repo_root)),
        ("streaming writes are private", lambda: check_streaming_writes_are_private(repo_root)),
        ("Clay text outlives the layout pass", lambda: check_clay_text_outlives_layout(repo_root)),
        ("URL opening is whitelisted", lambda: check_url_open_is_whitelisted(repo_root)),
        ("net controls publish the effective mode", lambda: check_net_controls_publish_effective_mode(repo_root)),
        ("caption recorder is a subprocess and nothing else", lambda: check_cc_record_is_subprocess_only(repo_root)),
        ("v4l2vbi is probed, never assumed", lambda: check_cc_record_probes_never_assumes(repo_root)),
        ("optional-output preflights refuse before any file is opened", lambda: check_cc_preflight_refuses_before_files(repo_root)),
        ("caption sidecar is in the overwrite set", lambda: check_cc_sidecar_in_overwrite_set(repo_root)),
        ("no record start while finalizing", lambda: check_record_start_refuses_while_finalizing(repo_root)),
        ("caption settings have defaults and table rows", lambda: check_cc_settings_have_defaults_and_rows(repo_root)),
        ("every settings field is in the table", lambda: check_settings_table_covers_struct(repo_root)),
        ("net settings protocol contract", lambda: check_net_settings_protocol(repo_root)),
        ("AppRun static contract", lambda: check_apprun_static_contract(repo_root)),
        ("Windows packaging assertions", lambda: check_windows_packaging_assertions(workflow_path)),
        ("Android packaging assertions", lambda: check_android_packaging_assertions(workflow_path)),
        ("release artifact naming contract", lambda: check_release_artifact_naming_contract(repo_root, workflow_path)),
        ("release download link contract", lambda: check_release_download_link_contract(repo_root, workflow_path)),
        ("update CLI contract", lambda: check_update_cli_contract(repo_root)),
        ("release version resolution contract", lambda: check_release_version_resolution_contract(repo_root, workflow_path)),
        ("build workflow entrypoint contract", lambda: check_build_workflow_entrypoint_contract(workflow_path)),
        ("CI-only tier contract",
         lambda: check_ci_only_tier_contract(repo_root / ".github/workflows/selfhosted-deploy.yml")),
        ("build once, promote on merge contract", lambda: check_promote_build_contract(repo_root)),
        ("legacy release-sanity workflow removed", lambda: check_no_legacy_release_sanity_workflow(legacy_workflow_path)),
        ("no capture-stability Actions clutter", lambda: check_no_capture_stability_clutter(workflow_path)),
        ("local build bootstrap contract", lambda: check_local_build_bootstrap_contract(repo_root, dev_notes_path, installation_md_path)),
        ("local deps cache contract", lambda: check_local_deps_cache_contract(repo_root, workflow_path, dev_notes_path, installation_md_path)),
        ("local CI guard gate contract", lambda: check_local_guard_gate_contract(repo_root)),
        ("CI regression suite contract", lambda: check_ci_regression_suite_contract(repo_root)),
        ("playback drag-and-drop contract", lambda: check_playback_drag_drop_contract(repo_root)),
        ("Hi-Fi CH3/4 per-channel decode contract", lambda: check_hifi34_per_channel_contract(repo_root)),
        ("Windows modal move/size render contract", lambda: check_windows_modal_resize_contract(repo_root)),
        ("SECAM FM-chroma mode contract", lambda: check_secam_mode_contract(repo_root)),
        ("raw direct passthrough contract", lambda: check_raw_direct_passthrough_contract(repo_root)),
        ("GUI auto-test flags contract", lambda: check_gui_auto_test_flags(repo_root)),
        ("CXADC rate probe contract", lambda: check_cxadc_rate_probe_contract(repo_root)),
        ("audio record alignment contract", lambda: check_audio_record_alignment_contract(repo_root)),
        ("CXADC synchronized start contract", lambda: check_cxadc_sync_start_contract(repo_root)),
        ("audio-vs-RF start skew contract", lambda: check_stream_sync_contract(repo_root)),
        ("pane menu and per-pane source", lambda: check_pane_menu_contract(repo_root)),
        ("channel gear clears the panel labels", lambda: check_channel_gear_clearance(repo_root)),
        ("preview crop never reaches a recording", lambda: check_preview_crop_never_reaches_a_recording(repo_root)),
        ("USB reference video UI stays out of gui_ui.c", lambda: check_usbref_ui_stays_out_of_gui_ui(repo_root)),
        ("desktop-sized cursor", lambda: check_desktop_sized_cursor(repo_root)),
        ("UI zoom is relative to the desktop", lambda: check_ui_zoom_is_desktop_relative(repo_root)),
        ("About dialog never scrolls sideways", lambda: check_about_dialog_never_scrolls_sideways(repo_root)),
        ("session launch file contract", lambda: check_session_launch_file_contract(repo_root)),
        ("capture metadata contract", lambda: check_capture_metadata_contract(repo_root)),
        ("file drop obeys the recording locks", lambda: check_drop_obeys_recording_locks(repo_root)),
        ("no self-install over a GDH build", lambda: check_no_self_install(repo_root)),
        ("CLI FLAC keeps the true total_samples", lambda: check_cli_flac_true_total_samples(repo_root)),
        ("USB reference audio contract", lambda: check_usbref_audio_contract(repo_root)),
        ("USB reference audio level probe", lambda: check_usbref_audio_level_probe(repo_root)),
        ("USB reference encode options", lambda: check_usbref_encode_options(repo_root)),
        ("text field caret font matches its draw font", lambda: check_text_field_caret_font(repo_root)),
        ("docs folder layout contract", lambda: check_docs_layout_contract(repo_root)),
        ("macOS CXADC client opt-out", lambda: check_macos_cxadc_client_opt_out(repo_root)),
        ("net capture boundaries", lambda: check_net_capture_boundaries(repo_root)),
        ("exact-size UI text", lambda: check_exact_size_ui_text(repo_root)),
        ("dongle hold wiring", lambda: check_dongle_hold_wiring(repo_root)),
    ]
    if not args.static_only:
        checks.insert(7, ("AppRun runtime behavior", lambda: check_apprun_runtime_behavior(repo_root, icon_path)))
        checks.insert(8, ("record ringbuffer fallback runtime", lambda: check_record_ringbuffer_fallback_runtime(repo_root)))
        checks.insert(11, ("buffer manager write tap runtime", lambda: check_bufmgr_write_tap_runtime(repo_root)))
        checks.insert(12, ("settings round-trip runtime", lambda: check_settings_roundtrip_runtime(repo_root)))
        checks.insert(13, ("net query runtime", lambda: check_net_query_runtime(repo_root)))
        checks.insert(9, ("UI scale policy runtime", lambda: check_ui_scale_policy_runtime(repo_root)))
        checks.insert(10, ("FLAC STREAMINFO total_samples runtime", lambda: check_flac_streaminfo_total_samples_runtime(repo_root)))
        checks.insert(11, ("preview tap mux runtime", lambda: check_preview_tap_mux_runtime(repo_root)))
        checks.insert(12, ("mediamtx config runtime", lambda: check_mediamtx_config_runtime(repo_root)))
        checks.insert(13, ("alsa device resolution", lambda: check_alsa_device_resolution(repo_root)))
        checks.insert(14, ("closed-caption argv contract", lambda: check_cc_record_argv_runtime(repo_root)))
        checks.insert(15, ("closed-caption child I/O class", lambda: check_cc_record_ioprio_runtime(repo_root)))
        checks.insert(16, ("closed-caption stop reaps on one thread", lambda: check_cc_record_stop_runtime(repo_root)))
        checks.insert(17, ("dongle hold runtime", lambda: check_dongle_hold_runtime(repo_root)))
        checks.insert(15, ("priority clamp runtime", lambda: check_priority_clamp_runtime(repo_root)))
        checks.insert(16, ("FLAC worker priority runtime", lambda: check_flac_worker_priority_runtime(repo_root)))
        checks.insert(17, ("SDTV preview geometry runtime", lambda: check_preview_sdtv_geometry_runtime(repo_root)))
        checks.insert(10, ("direct RAW writer runtime", lambda: check_raw_direct_writer_runtime(repo_root)))
        checks.insert(12, ("built GUI links vendored hsdaoh", lambda: check_built_gui_links_vendored_hsdaoh(repo_root, args.gui_path)))
    # --post-build: always run the binary-introspection guards against the real
    # built misrc_gui (passed via --gui-path by CI build jobs). This is the mode
    # that catches vendored-dep shadowing and silent FX3-disable on every build.
    if args.post_build:
        if args.gui_path is None:
            return fail("--post-build requires --gui-path pointing at the built misrc_gui")
        # In post-build mode the binary MUST exist: a missing misrc_gui means the
        # build step failed or the path is wrong, and silently skipping would let
        # CI pass without ever validating vendored-dep linkage or FX3 compilation.
        # (Preflight mode above still skips gracefully when no local build exists.)
        if not args.gui_path.exists():
            return fail(f"--post-build --gui-path does not exist (build did not produce misrc_gui?): {args.gui_path}")
        checks.append(("built GUI links vendored hsdaoh (post-build)", lambda: check_built_gui_links_vendored_hsdaoh(repo_root, args.gui_path)))
        checks.append(("built GUI has FX3 symbols (post-build)", lambda: check_built_gui_has_fx3_symbols(repo_root, args.gui_path)))
        checks.append(("per-pane source routing harness (post-build)", lambda: check_panel_source_harness_post_build(args.gui_path)))
        checks.append(("session launch file selftest (post-build)", lambda: check_session_launch_file_post_build(args.gui_path)))
        checks.append(("capture metadata selftest (post-build)", lambda: check_capture_metadata_post_build(args.gui_path)))
        checks.append(("USB reference dongle matched by port (post-build)", lambda: check_usbref_device_match_post_build(args.gui_path)))
        checks.append(("USB reference audio level probe (post-build)", lambda: check_audio_level_post_build(args.gui_path)))
        checks.append(("video timeline selftest (post-build)", lambda: check_video_timeline_post_build(args.gui_path)))
        checks.append(("video encode selftest (post-build)", lambda: check_video_encode_post_build(args.gui_path)))
        checks.append(("record gate selftest (post-build)", lambda: check_record_gate_post_build(args.gui_path)))
        checks.append(("caption ffmpeg resolution (post-build)", lambda: check_cc_ffmpeg_resolution_post_build(args.gui_path)))

    for name, check in checks:
        rc = check()
        if rc is None:
            # A check that falls off its end returns None, and SystemExit(None)
            # is a SUCCESSFUL exit -- so the suite would print FAILED and still
            # go green. Treat it as the bug it is.
            print(f"FAILED: {name} (check returned None; it is missing a return)",
                  file=sys.stderr)
            return 1
        if rc != 0:
            print(f"FAILED: {name}", file=sys.stderr)
            return rc if isinstance(rc, int) and rc != 0 else 1
        print(f"PASS: {name}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
