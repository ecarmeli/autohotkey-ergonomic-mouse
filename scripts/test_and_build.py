#!/usr/bin/env python3
r"""Validates and builds a complete ErgonomicMouse Windows release locally.

Reads the required Go version from go.mod (supporting both `toolchain` and `go`
directives) and requires the locally installed Go toolchain to be an exact,
final-release match. Optionally checks https://go.dev/dl/?mode=json for newer
stable Go releases and prompts to install them interactively. Runs pre-flight
checks on all required tools and files, updates and verifies module metadata,
formats Go source files, runs tests and static/security analysis, builds both
Windows binaries, verifies their embedded Go build metadata, stages the pinned
AutoHotkey runtime from the GitHub Actions workflow, and compiles the Inno
Setup installer.

This script does not run git add, git commit, git push, create a tag, or
publish a release. Review and commit any go.mod or go.sum changes manually.

Usage:
    python .\scripts\test_and_build.py [VERSION] [options]

Examples:
    # Build an explicit release version (1.2.3 or v1.2.3)
    python .\scripts\test_and_build.py 1.2.3
    python .\scripts\test_and_build.py -v v1.2.3

    # Interactive mode: detect latest GitHub release via gh and bump patch
    python .\scripts\test_and_build.py

    # Custom output directory and sequential execution with live tool output
    python .\scripts\test_and_build.py 1.2.3 -o dist --no-parallel

    # Specify a custom Inno Setup compiler path
    python .\scripts\test_and_build.py 1.2.3 --iscc-path "D:\Tools\Inno Setup 6\ISCC.exe"

    # Display full CLI help and requirements
    python .\scripts\test_and_build.py --help

Requirements:
    - Windows (Python 3.10+, standard library only)
    - Git
    - GitHub CLI (gh), authenticated, when VERSION is omitted (interactive install/login offered if missing)
    - Exact final-release Go version declared in go.mod (GOTOOLCHAIN=local)
    - Repository-managed staticcheck and govulncheck tools
    - Inno Setup 6 (ISCC.exe)
    - .github/workflows/build-and-release.yml and installer.iss
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import ctypes
from ctypes import wintypes
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import textwrap
import time
import urllib.error
import urllib.request
import zipfile

if os.name == "nt":
    import winreg

SEMVER_RE = re.compile(r"^[vV]?(\d+)\.(\d+)\.(\d+)$")
GO_DIRECTIVE_RE = re.compile(r"^go\s+(\S+)\s*$")
TOOLCHAIN_DIRECTIVE_RE = re.compile(r"^toolchain\s+go(\S+)\s*$")
FINAL_GO_VERSION_RE = re.compile(r"^(?P<major>\d+)\.(?P<minor>\d+)(?:\.(?P<patch>\d+))?$")
GO_VERSION_RE = re.compile(r"^go version go([^\s]+) windows/")
WORKFLOW_STEP_RE = re.compile(r'^(\s*)-\s+name:\s*["\']?(.+?)["\']?\s*$')
RUN_BLOCK_RE = re.compile(r"^\s*run:\s*\|[+-]?\s*$")
AHK_URL_RE = re.compile(
    r'^\s*\$url\s*=\s*"(?P<url>https://github\.com/AutoHotkey/AutoHotkey/'
    r'releases/download/v(?P<url_version>\d+\.\d+\.\d+)/'
    r'AutoHotkey_(?P<asset_version>\d+\.\d+\.\d+)\.zip)"\s*$'
)
AHK_HASH_RE = re.compile(r'^\s*\$expectedHash\s*=\s*"(?P<hash>[A-Fa-f0-9]+)"\s*$')

AHK_STEP_NAME = "Download and Verify AutoHotkey Core"
WORKFLOW_REL_PATH = Path(".github/workflows/build-and-release.yml")
GO_RELEASES_JSON_URL = "https://go.dev/dl/?mode=json"


class BuildError(Exception):
    """Raised when a validation, pre-flight, or build step fails."""


class Console:
    """Minimal ANSI-aware console printer with Windows VT support."""

    RESET = "\033[0m"
    CYAN = "\033[36m"
    GREEN = "\033[32m"
    YELLOW = "\033[33m"
    RED = "\033[31m"
    DIM = "\033[2m"

    def __init__(self, use_color: bool = True) -> None:
        self.use_color = (
            use_color
            and sys.stdout.isatty()
            and "NO_COLOR" not in os.environ
            and self._enable_windows_vt()
        )

    @staticmethod
    def _enable_windows_vt() -> bool:
        if os.name != "nt":
            return True
        try:
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            handle = kernel32.GetStdHandle(-11)  # STD_OUTPUT_HANDLE
            mode = wintypes.DWORD()
            if not kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
                return False
            # ENABLE_VIRTUAL_TERMINAL_PROCESSING = 0x0004
            if not (mode.value & 0x0004):
                kernel32.SetConsoleMode(handle, mode.value | 0x0004)
            return True
        except OSError:
            return False

    def _fmt(self, text: str, color: str) -> str:
        return f"{color}{text}{self.RESET}" if self.use_color else text

    def step(self, message: str) -> None:
        print(self._fmt(f"\n==> {message}", self.CYAN), flush=True)

    def ok(self, message: str) -> None:
        print(self._fmt(message, self.GREEN), flush=True)

    def warn(self, message: str) -> None:
        print(self._fmt(f"WARNING: {message}", self.YELLOW), flush=True)

    def err(self, message: str) -> None:
        print(self._fmt(f"ERROR: {message}", self.RED), file=sys.stderr, flush=True)

    def info(self, message: str) -> None:
        print(message, flush=True)

    def dim(self, message: str) -> None:
        print(self._fmt(message, self.DIM), flush=True)


def run_cmd(
    args: list[str],
    *,
    capture: bool = False,
    check: bool = True,
    cwd: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run a native command with consistent error handling."""
    try:
        result = subprocess.run(
            args,
            cwd=cwd,
            text=True,
            stdout=subprocess.PIPE if capture else None,
            stderr=subprocess.STDOUT if capture else None,
            encoding="utf-8",
            errors="replace",
        )
    except FileNotFoundError as exc:
        raise BuildError(f"Required executable not found: {args[0]}") from exc

    if check and result.returncode != 0:
        cmd_str = " ".join(args)
        detail = f"\n{result.stdout.strip()}" if capture and result.stdout else ""
        raise BuildError(
            f"Command failed with exit code {result.returncode}: {cmd_str}{detail}"
        )
    return result


def parse_final_go_version(version_str: str, source_label: str) -> tuple[int, int, int]:
    """Parse a final Go release version (e.g. 1.23 or 1.23.4) and reject pre-releases."""
    match = FINAL_GO_VERSION_RE.match(version_str.strip())
    if not match:
        raise BuildError(
            f"Unsupported Go version '{version_str}' ({source_label}). "
            "Only final Go releases (e.g. 1.23.4) are permitted; "
            "pre-release builds (alpha, beta, rc) are not allowed."
        )

    return (
        int(match.group("major")),
        int(match.group("minor")),
        int(match.group("patch") or 0),
    )


def sha256_file(path: Path) -> str:
    """Compute lowercase SHA-256 hex digest of a file in 1 MB chunks."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest().lower()


def get_pe_product_version(exe_path: Path) -> str:
    """Read the numeric ProductVersion from a Windows PE file's VS_FIXEDFILEINFO."""
    version_dll = ctypes.WinDLL("version", use_last_error=True)
    version_dll.GetFileVersionInfoSizeW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(wintypes.DWORD)]
    version_dll.GetFileVersionInfoSizeW.restype = wintypes.DWORD
    version_dll.GetFileVersionInfoW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p]
    version_dll.GetFileVersionInfoW.restype = wintypes.BOOL
    version_dll.VerQueryValueW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wintypes.UINT)]
    version_dll.VerQueryValueW.restype = wintypes.BOOL

    path_str = str(exe_path.resolve())
    dummy = wintypes.DWORD(0)
    size = version_dll.GetFileVersionInfoSizeW(path_str, ctypes.byref(dummy))
    if size == 0:
        return ""

    buf = ctypes.create_string_buffer(size)
    val_ptr = ctypes.c_void_p()
    val_len = wintypes.UINT(0)
    if not (
        version_dll.GetFileVersionInfoW(path_str, 0, size, buf)
        and version_dll.VerQueryValueW(buf, "\\", ctypes.byref(val_ptr), ctypes.byref(val_len))
        and val_len.value >= 24
    ):
        return ""

    sig, _, _, _, prod_ms, prod_ls = struct.unpack("<6I", ctypes.string_at(val_ptr.value, 24))
    if sig != 0xFEEF04BD:
        return ""

    return f"{prod_ms >> 16}.{prod_ms & 0xFFFF}.{prod_ls >> 16}.{prod_ls & 0xFFFF}"


def safe_extract_zip(archive_path: Path, destination: Path) -> None:
    """Extract a ZIP archive while guarding against Zip Slip path traversal."""
    dest_resolved = destination.resolve()
    with zipfile.ZipFile(archive_path, "r") as zf:
        for member in zf.infolist():
            target = (destination / member.filename).resolve()
            if not target.is_relative_to(dest_resolved):
                raise BuildError(
                    f"Unsafe path detected inside archive '{archive_path.name}': {member.filename}"
                )
        zf.extractall(destination)


def find_iscc(explicit_path: Path | None) -> Path:
    """Locate Inno Setup 6 compiler (ISCC.exe)."""
    if explicit_path:
        if explicit_path.is_file():
            return explicit_path
        raise BuildError(f"Specified ISCC.exe not found: {explicit_path}")

    candidates: list[Path] = []
    for env_var in ("ProgramFiles(x86)", "ProgramFiles"):
        base = os.environ.get(env_var)
        if base:
            candidates.append(Path(base) / "Inno Setup 6" / "ISCC.exe")

    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        candidates.append(
            Path(local_app_data) / "Programs" / "Inno Setup 6" / "ISCC.exe"
        )

    from_path = shutil.which("ISCC.exe") or shutil.which("iscc")
    if from_path:
        candidates.append(Path(from_path))

    for candidate in candidates:
        if candidate.is_file():
            return candidate

    searched = "\n".join(f"  - {c}" for c in candidates)
    raise BuildError(
        "Inno Setup compiler (ISCC.exe) was not found. Checked:\n"
        f"{searched}\n"
        "Install Inno Setup 6 or pass --iscc-path."
    )


def find_gh() -> str | None:
    """Locate GitHub CLI (gh), refreshing PATH from the registry if needed."""
    gh_path = shutil.which("gh")
    if gh_path:
        return gh_path

    # Terminal session may have a stale PATH after gh was installed externally.
    refresh_windows_process_path()
    gh_path = shutil.which("gh")
    if gh_path:
        return gh_path

    candidates: list[Path] = []
    for env_var in ("ProgramFiles", "ProgramFiles(x86)"):
        base = os.environ.get(env_var)
        if base:
            candidates.append(Path(base) / "GitHub CLI" / "gh.exe")

    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        candidates.append(Path(local_app_data) / "Programs" / "GitHub CLI" / "gh.exe")

    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)

    return None


def parse_pinned_autohotkey(repo_root: Path) -> tuple[str, str, str]:
    """Parse pinned AutoHotkey URL, version, and SHA-256 from the GH workflow."""
    workflow_path = repo_root / WORKFLOW_REL_PATH
    if not workflow_path.is_file():
        raise BuildError(f"Build workflow not found: {workflow_path}")

    lines = workflow_path.read_text(encoding="utf-8").splitlines()
    step_start = -1
    step_end = len(lines)
    step_indent: int | None = None

    for idx, line in enumerate(lines):
        match = WORKFLOW_STEP_RE.match(line)
        if not match:
            continue
        indent, name = len(match.group(1)), match.group(2)
        if name == AHK_STEP_NAME:
            if step_start >= 0:
                raise BuildError(
                    f"Workflow step '{AHK_STEP_NAME}' appears more than once in '{workflow_path}'."
                )
            step_start = idx
            step_indent = indent
        elif step_start >= 0 and indent == step_indent:
            step_end = idx
            break

    if step_start < 0:
        raise BuildError(
            f"Workflow step '{AHK_STEP_NAME}' was not found in '{workflow_path}'."
        )

    step_lines = lines[step_start:step_end]
    if not any(RUN_BLOCK_RE.match(line) for line in step_lines):
        raise BuildError(
            f"Workflow step '{AHK_STEP_NAME}' does not contain a literal run block."
        )

    url_matches = [m for line in step_lines if (m := AHK_URL_RE.match(line))]
    hash_matches = [m for line in step_lines if (m := AHK_HASH_RE.match(line))]

    if len(url_matches) != 1:
        reason = "Unable to find" if not url_matches else "Multiple"
        raise BuildError(
            f"{reason} AutoHotkey URL(s) in workflow step '{AHK_STEP_NAME}'."
        )

    if len(hash_matches) != 1:
        reason = "Unable to find" if not hash_matches else "Multiple"
        raise BuildError(
            f"{reason} AutoHotkey SHA-256 value(s) in workflow step '{AHK_STEP_NAME}'."
        )

    url_match = url_matches[0]
    parsed_hash = hash_matches[0].group("hash")
    if len(parsed_hash) != 64:
        raise BuildError(
            f"The AutoHotkey SHA-256 in workflow step '{AHK_STEP_NAME}' "
            f"contains {len(parsed_hash)} characters instead of 64."
        )

    url_version = url_match.group("url_version")
    asset_version = url_match.group("asset_version")
    if url_version != asset_version:
        raise BuildError(
            "AutoHotkey version mismatch in the build workflow.\n"
            f"Release URL version: {url_version}\n"
            f"ZIP asset version:   {asset_version}"
        )

    return url_match.group("url"), url_version, parsed_hash.lower()


def read_go_mod_directives(repo_root: Path) -> tuple[str | None, str | None]:
    """Return (go_directive, toolchain_directive) from go.mod."""
    go_mod = repo_root / "go.mod"
    go_directive: str | None = None
    toolchain_directive: str | None = None

    for line in go_mod.read_text(encoding="utf-8").splitlines():
        if m := GO_DIRECTIVE_RE.match(line):
            go_directive = m.group(1)
        elif m := TOOLCHAIN_DIRECTIVE_RE.match(line):
            toolchain_directive = m.group(1)

    return go_directive, toolchain_directive


def get_installed_go_version() -> str:
    """Return the locally installed Go version string (e.g. '1.27.4')."""
    res = run_cmd(["go", "version"], capture=True)
    go_version_output = res.stdout.strip().splitlines()[-1].strip()
    match = GO_VERSION_RE.match(go_version_output)
    if not match:
        raise BuildError(f"Unexpected Go version output: {go_version_output}")
    return match.group(1)


def detect_windows_go_arch() -> str:
    """Map the Windows host architecture to Go's arch identifier."""
    raw_arch = (
        os.environ.get("PROCESSOR_ARCHITEW6432")
        or os.environ.get("PROCESSOR_ARCHITECTURE")
        or platform.machine()
    ).lower()
    if raw_arch in {"amd64", "x86_64"}:
        return "amd64"
    if raw_arch in {"arm64", "aarch64"}:
        return "arm64"
    raise BuildError(f"Unsupported Windows architecture for Go installer: {raw_arch}")


def fetch_latest_stable_go_windows_msi() -> tuple[str, str, str, str] | None:
    """Query go.dev/dl/?mode=json for the latest stable Windows MSI installer.

    Returns (version, download_url, filename, sha256) or None if unavailable.
    """
    target_arch = detect_windows_go_arch()
    req = urllib.request.Request(
        GO_RELEASES_JSON_URL,
        headers={"User-Agent": "ErgonomicMouse-BuildScript/1.0"},
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            releases = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError):
        return None

    best_release: tuple[tuple[int, int, int], str, str, str, str] | None = None

    for release in releases:
        if not release.get("stable"):
            continue
        raw_ver = str(release.get("version", "")).removeprefix("go")
        match = FINAL_GO_VERSION_RE.match(raw_ver)
        if not match:
            continue

        ver_tuple = (
            int(match.group("major")),
            int(match.group("minor")),
            int(match.group("patch") or 0),
        )

        for file_info in release.get("files", []):
            if (
                file_info.get("os") == "windows"
                and file_info.get("arch") == target_arch
                and file_info.get("kind") == "installer"
                and str(file_info.get("filename", "")).endswith(".msi")
            ):
                filename = file_info["filename"]
                sha256 = str(file_info.get("sha256", "")).lower()
                if len(sha256) != 64:
                    continue
                url = f"https://go.dev/dl/{filename}"
                if best_release is None or ver_tuple > best_release[0]:
                    best_release = (ver_tuple, raw_ver, url, filename, sha256)
                break

    if best_release is None:
        return None

    _, version, url, filename, sha256 = best_release
    return version, url, filename, sha256


def refresh_windows_process_path() -> None:
    """Merge Machine and User PATH from the Windows registry into os.environ."""
    if os.name != "nt":
        return

    segments: list[str] = []
    seen: set[str] = set()

    def _add_entries(raw_path: str) -> None:
        expanded = os.path.expandvars(raw_path)
        for entry in expanded.split(";"):
            cleaned = entry.strip()
            key_norm = cleaned.lower()
            if cleaned and key_norm not in seen:
                seen.add(key_norm)
                segments.append(cleaned)

    # Preserve existing session-only PATH entries and their precedence first.
    _add_entries(os.environ.get("PATH", ""))

    locations = [
        (
            winreg.HKEY_LOCAL_MACHINE,
            r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment",
        ),
        (winreg.HKEY_CURRENT_USER, r"Environment"),
    ]
    for hive, subkey in locations:
        try:
            with winreg.OpenKey(hive, subkey) as key:
                value, _ = winreg.QueryValueEx(key, "Path")
                _add_entries(str(value))
        except OSError:
            continue

    if segments:
        os.environ["PATH"] = ";".join(segments)


def notify_windows_environment_changed() -> None:
    """Notify Windows applications that environment settings changed."""
    if os.name != "nt":
        return

    HWND_BROADCAST = 0xFFFF
    WM_SETTINGCHANGE = 0x001A
    SMTO_ABORTIFHUNG = 0x0002

    result = ctypes.c_size_t()

    ctypes.windll.user32.SendMessageTimeoutW(
        HWND_BROADCAST,
        WM_SETTINGCHANGE,
        0,
        "Environment",
        SMTO_ABORTIFHUNG,
        5000,
        ctypes.byref(result),
    )


def ensure_gh_system_path(gh_executable: str, console: Console) -> None:
    """Ensure GitHub CLI is registered in the Windows Machine PATH."""
    gh_dir = str(Path(gh_executable).resolve().parent)

    registry_key = (
        r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment"
    )

    # Read first without requiring administrator privileges.
    with winreg.OpenKey(
        winreg.HKEY_LOCAL_MACHINE,
        registry_key,
        0,
        winreg.KEY_READ,
    ) as key:
        machine_path, value_type = winreg.QueryValueEx(key, "Path")

    existing = [
        os.path.normcase(os.path.normpath(os.path.expandvars(p.strip())))
        for p in machine_path.split(";")
        if p.strip()
    ]

    normalized_gh_dir = os.path.normcase(os.path.normpath(gh_dir))

    if normalized_gh_dir in existing:
        console.ok("GitHub CLI already exists in system PATH.")
        refresh_windows_process_path()
        return

    # Request write access only when an update is necessary.
    try:
        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE,
            registry_key,
            0,
            winreg.KEY_READ | winreg.KEY_SET_VALUE,
        ) as key:
            updated_path = machine_path.rstrip(";") + ";" + gh_dir

            winreg.SetValueEx(
                key,
                "Path",
                0,
                value_type,
                updated_path,
            )

        console.ok(f"Added GitHub CLI to system PATH: {gh_dir}")

        notify_windows_environment_changed()

    except PermissionError:
        console.warn(
            "GitHub CLI is installed, but adding it to the "
            "Machine PATH requires administrator privileges."
        )

    refresh_windows_process_path()

    
def install_go_msi_and_sync_mod(
    repo_root: Path,
    release_info: tuple[str, str, str, str],
    toolchain_directive: str | None,
    console: Console,
) -> None:
    """Download, verify, install a Go MSI release, and update go.mod if needed."""
    new_version, url, filename, expected_hash = release_info
    msi_path = Path(tempfile.gettempdir()) / filename

    console.step(f"Downloading Go {new_version} installer")
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "ErgonomicMouse-BuildScript/1.0"},
    )
    try:
        with urllib.request.urlopen(req, timeout=120) as resp, msi_path.open("wb") as out:
            shutil.copyfileobj(resp, out)
    except (urllib.error.URLError, OSError) as exc:
        msi_path.unlink(missing_ok=True)
        raise BuildError(f"Failed to download {filename}: {exc}") from exc

    try:
        console.step(f"Verifying {filename} SHA-256")
        actual_hash = sha256_file(msi_path)
        if actual_hash != expected_hash:
            raise BuildError(
                f"Go installer checksum verification failed.\n"
                f"Expected: {expected_hash}\n"
                f"Actual:   {actual_hash}"
            )
        console.ok("Go installer SHA-256 verified.")

        console.step(f"Installing Go {new_version} (accept UAC prompt if shown)")
        install_proc = run_cmd(
            ["msiexec.exe", "/i", str(msi_path), "/passive"],
            check=False,
        )
        if install_proc.returncode == 1602:
            raise BuildError("Go installation cancelled by user.")
        if install_proc.returncode != 0:
            raise BuildError(
                f"Go installer failed with exit code {install_proc.returncode}."
            )
    finally:
        msi_path.unlink(missing_ok=True)

    refresh_windows_process_path()

    installed_after = get_installed_go_version()
    if installed_after != new_version:
        raise BuildError(
            f"Expected Go {new_version} after installation, but 'go version' reports {installed_after}."
        )
    console.ok(f"Updated local Go toolchain to {installed_after}.")

    go_directive, current_toolchain = read_go_mod_directives(repo_root)
    current_mod_go = current_toolchain or go_directive
    if current_mod_go and parse_final_go_version(new_version, "installed Go") > parse_final_go_version(
        current_mod_go, "go.mod"
    ):
        console.step(f"Updating go.mod to Go {new_version}")
        run_cmd(["go", "mod", "edit", f"-go={new_version}"], cwd=repo_root)
        if toolchain_directive is not None:
            run_cmd(
                ["go", "mod", "edit", f"-toolchain=go{new_version}"],
                cwd=repo_root,
            )
        run_cmd(["go", "mod", "tidy"], cwd=repo_root)
        console.ok(f"Updated go.mod to Go {new_version}.")


def maybe_prompt_go_update(repo_root: Path, console: Console) -> None:
    """Check go.dev for a newer stable Go release and offer to install it interactively."""
    if not sys.stdin.isatty():
        return

    installed_go = get_installed_go_version()
    installed_tuple = parse_final_go_version(installed_go, "local Go toolchain")

    latest = fetch_latest_stable_go_windows_msi()
    if latest is None:
        console.dim("  [INFO] Could not check go.dev for newer Go releases (continuing)")
        return

    latest_version, _, _, _ = latest
    latest_tuple = parse_final_go_version(latest_version, "go.dev")

    if latest_tuple <= installed_tuple:
        return

    _, toolchain_directive = read_go_mod_directives(repo_root)
    console.warn(
        f"A newer stable Go release is available: Go {latest_version} "
        f"(currently installed: Go {installed_go})."
    )
    answer = input(
        f"Download and install Go {latest_version} (and update go.mod if needed)? [y/N] "
    ).strip()
    if answer.lower() in {"y", "yes"}:
        install_go_msi_and_sync_mod(repo_root, latest, toolchain_directive, console)


def verify_go_toolchain(repo_root: Path) -> str:
    """Validate that installed Go is a final release matching go.mod exactly."""
    go_directive, toolchain_directive = read_go_mod_directives(repo_root)

    required_go = toolchain_directive or go_directive
    if not required_go:
        raise BuildError("Unable to read the Go or toolchain version from go.mod.")

    source_directive = (
        f"toolchain go{toolchain_directive}"
        if toolchain_directive
        else f"go {go_directive}"
    )

    installed_go = get_installed_go_version()

    # Validate both versions first so pre-releases (e.g. 1.24rc1) are rejected immediately
    required_tuple = parse_final_go_version(required_go, f"go.mod: {source_directive}")
    installed_tuple = parse_final_go_version(installed_go, "local Go toolchain")

    if installed_go != required_go:
        go_exe = shutil.which("go") or "go"
        if installed_tuple > required_tuple:
            toolchain_cmd = (
                f"  go mod edit -toolchain=go{installed_go}\n"
                if toolchain_directive
                else ""
            )
            guidance = (
                "The installed Go version is newer than the version declared by the repository.\n\n"
                f"If the repository should be upgraded to Go {installed_go}, run:\n"
                f"  go mod edit -go={installed_go}\n"
                f"{toolchain_cmd}"
                "  go mod tidy\n\n"
                "Then review the changes:\n"
                "  git diff -- go.mod go.sum"
            )
        else:
            guidance = (
                "The installed Go version is older than the version required by the repository.\n\n"
                f"Install Go {required_go} from:\n"
                "  https://go.dev/dl/\n\n"
                "Or, if installed through WinGet:\n"
                "  winget upgrade --id GoLang.Go --exact\n\n"
                "After installation, open a new terminal session and run:\n"
                "  go version\n"
                "  where.exe go"
            )

        raise BuildError(
            "Go version mismatch.\n\n"
            f"Required by go.mod:  {required_go} ({source_directive})\n"
            f"Currently installed: {installed_go}\n"
            f"Active executable:   {go_exe}\n\n"
            f"{guidance}"
        )

    return installed_go


def preflight_checks(
    raw_version: str | None,
    explicit_iscc: Path | None,
    console: Console,
) -> tuple[Path, str, Path, tuple[str, str, str], str | None]:
    """Verify OS, repository layout, and all required toolchains before building."""
    console.step("Running pre-flight checks")

    if os.name != "nt":
        raise BuildError("This build script must run on Windows.")

    os.environ["GOTOOLCHAIN"] = "local"

    # 1. Core CLI executables
    for tool in ("git", "go", "gofmt"):
        if shutil.which(tool) is None:
            raise BuildError(f"Required tool '{tool}' was not found on PATH.")

    git_ver = run_cmd(["git", "--version"], capture=True).stdout.strip()
    console.info(f"  [OK] {git_ver}")

    # 2. Repository root & required project files
    repo_root = Path(
        run_cmd(["git", "rev-parse", "--show-toplevel"], capture=True)
        .stdout.strip()
        .splitlines()[-1]
        .strip()
    )
    os.chdir(repo_root)

    required_files = [
        repo_root / "go.mod",
        repo_root / "installer.iss",
        repo_root / WORKFLOW_REL_PATH,
    ]
    for req_file in required_files:
        if not req_file.is_file():
            raise BuildError(f"Required repository file not found: {req_file}")

    # 3. Validate workflow AutoHotkey pin early
    ahk_pin = parse_pinned_autohotkey(repo_root)
    console.info(f"  [OK] Workflow AutoHotkey pin: v{ahk_pin[1]}")

    # 4. Offer interactive Go update if go.dev has a newer stable release, then enforce exact match
    maybe_prompt_go_update(repo_root, console)
    required_go = verify_go_toolchain(repo_root)
    console.info(f"  [OK] Go {required_go} (matches go.mod, GOTOOLCHAIN=local)")

    # 5. Repository-managed Go analysis tools
    for go_tool in ("staticcheck", "govulncheck"):
        probe = run_cmd(["go", "tool", "-n", go_tool], capture=True, check=False)
        if probe.returncode != 0:
            raise BuildError(
                f"Repository-managed Go tool '{go_tool}' is not available.\n"
                "Ensure it is declared in go.mod (tool directive) or run: go mod download"
            )
    console.info("  [OK] Go tools: staticcheck, govulncheck")



    # 6. GitHub CLI (required when version is omitted; informational otherwise)
    gh_path = find_gh()

    if raw_version is None:
        if not sys.stdin.isatty():
            raise BuildError(
                "Version is required in a non-interactive session. "
                "Pass --version, for example: --version 1.0.8."
            )

        # Offer to install GitHub CLI if it is missing.
        if gh_path is None:
            console.warn("GitHub CLI (gh) was not found on PATH.")

            answer = input(
                "Would you like to install GitHub CLI using WinGet? [y/N] "
            ).strip()

            if answer.lower() not in {"y", "yes"}:
                raise BuildError(
                    "GitHub CLI installation declined. "
                    "Install gh manually, or pass --version explicitly."
                )

            winget_path = shutil.which("winget")
            if winget_path is None:
                raise BuildError(
                    "WinGet was not found on PATH. "
                    "Install GitHub CLI manually or install WinGet first."
                )

            console.step("Installing GitHub CLI via WinGet")

            install_proc = run_cmd(
                [
                    winget_path,
                    "install",
                    "--id",
                    "GitHub.cli",
                    "--source",
                    "winget",
                ],
                check=False,
            )

            if install_proc.returncode != 0:
                raise BuildError(
                    "GitHub CLI installation failed with exit code "
                    f"{install_proc.returncode}."
                )

            # Refresh PATH for this Python process.
            gh_path = find_gh()
            if gh_path is None:
                raise BuildError(
                    "GitHub CLI installation completed, but 'gh' was not "
                    "found on PATH. Open a new terminal session and try again."
                )

            console.ok(f"GitHub CLI installed successfully: {gh_path}")

            ensure_gh_system_path(gh_path, console)

            console.info(
                " NOTE: Restart PowerShell or VS Code to use gh globally "
                "if the system PATH was updated."
            )

        if gh_path:
            ensure_gh_system_path(gh_path, console)

        # Verify GitHub CLI authentication.
        auth_check = run_cmd(
            [gh_path, "auth", "status"],
            capture=True,
            check=False,
        )

        if auth_check.returncode != 0:
            console.warn("GitHub CLI is installed but not authenticated.")

            answer = input(
                "Would you like to authenticate with GitHub now? [Y/n] "
            ).strip().lower()

            if answer in {"", "y", "yes"}:
                console.step("Starting GitHub CLI authentication")
                login_proc = run_cmd([gh_path, "auth", "login"], check=False)
                if login_proc.returncode != 0:
                    raise BuildError(
                        "GitHub authentication was cancelled or failed "
                        f"(exit code {login_proc.returncode}). "
                        "Run 'gh auth login' manually and try again."
                    )

                # Verify authentication again.
                auth_check = run_cmd(
                    [gh_path, "auth", "status"],
                    capture=True,
                    check=False,
                )

                if auth_check.returncode != 0:
                    raise BuildError(
                        "GitHub authentication was unsuccessful. "
                        "Run 'gh auth login' manually and try again."
                    )
            else:
                raise BuildError(
                    "GitHub authentication skipped. "
                    "Authenticate with 'gh auth login' or pass "
                    "--version explicitly."
                )

        gh_ver = run_cmd(
            [gh_path, "--version"],
            capture=True,
        ).stdout.splitlines()[0].strip()

        console.info(f"  [OK] {gh_ver} (authenticated)")

    else:
        if not SEMVER_RE.match(raw_version):
            raise BuildError(
                f"Invalid version '{raw_version}'. Expected semantic version "
                "like 1.2.3 or v1.2.3."
            )

        if gh_path:
            gh_ver = run_cmd(
                [gh_path, "--version"],
                capture=True,
            ).stdout.splitlines()[0].strip()

            console.info(
                f"  [OK] {gh_ver} (not needed; explicit version supplied)"
            )
        else:
            console.info(
                "  [OK] gh CLI not installed (not needed; explicit version supplied)"
            )


    # 7. Inno Setup 6 compiler
    iscc_path = find_iscc(explicit_iscc)
    console.info(f"  [OK] Inno Setup compiler: {iscc_path}")

    console.ok("All pre-flight checks passed.")
    return repo_root, required_go, iscc_path, ahk_pin, gh_path


def resolve_version(
    raw_version: str | None,
    console: Console,
    gh_path: str | None,
) -> str:
    """Normalize an explicit version or detect/confirm the next patch via gh CLI."""
    if raw_version:
        return raw_version.lstrip("vV")

    console.step("Detecting latest published GitHub release")
    if gh_path is None:
        raise BuildError(
            "GitHub CLI executable is unavailable for release detection."
        )

    res = run_cmd(
        [
            gh_path,
            "release",
            "view",
            "--json",
            "tagName",
            "--jq",
            ".tagName",
        ],
        capture=True,
    )
    latest_tag = res.stdout.strip().splitlines()[-1].strip()
    match = SEMVER_RE.match(latest_tag)
    if not match:
        raise BuildError(
            f"Latest release tag '{latest_tag}' is not a supported semantic version "
            "such as v1.0.7. Pass --version explicitly."
        )

    major, minor, patch = (int(match.group(i)) for i in (1, 2, 3))
    suggested = f"{major}.{minor}.{patch + 1}"
    answer = input(
        f"Latest release is {latest_tag}. Build patch release v{suggested}? [y/N] "
    ).strip()
    if answer.lower() not in {"y", "yes"}:
        raise BuildError(
            "Build cancelled. Run again and pass --version to choose a different release version."
        )
    return suggested


def check_and_apply_formatting(console: Console) -> None:
    """Check Go formatting and apply gofmt -w when needed."""
    console.step("Checking and applying Go formatting")
    res = run_cmd(["gofmt", "-l", "."], capture=True)
    unformatted = [line.strip() for line in res.stdout.splitlines() if line.strip()]

    if not unformatted:
        console.ok("All Go files are correctly formatted.")
        return

    console.warn("Formatting the following files:")
    for f in unformatted:
        console.info(f"  {f}")

    run_cmd(["gofmt", "-w", *unformatted])

    recheck = run_cmd(["gofmt", "-l", "."], capture=True)
    still_unformatted = [line.strip() for line in recheck.stdout.splitlines() if line.strip()]
    if still_unformatted:
        raise BuildError(
            f"Files remain unformatted after running gofmt: {', '.join(still_unformatted)}"
        )
    console.ok("Go formatting applied successfully.")


def run_checks(parallel: bool, verbose: bool, console: Console) -> None:
    """Run unit tests, go vet, staticcheck, and govulncheck."""
    console.step("Running tests and static checks")
    checks: list[tuple[str, list[str]]] = [
        ("go test", ["go", "test", "./..."]),
        ("go vet", ["go", "vet", "./..."]),
        ("staticcheck", ["go", "tool", "staticcheck", "./..."]),
        ("govulncheck", ["go", "tool", "govulncheck", "./..."]),
    ]

    if not parallel:
        for label, cmd in checks:
            start = time.perf_counter()
            console.dim(f"  Running {label}...")
            run_cmd(cmd)
            console.ok(f"  {label} passed ({time.perf_counter() - start:.1f}s)")
        return

    def _exec(label: str, cmd: list[str]) -> tuple[str, subprocess.CompletedProcess[str], float]:
        start = time.perf_counter()
        proc = run_cmd(cmd, capture=True, check=False)
        return label, proc, time.perf_counter() - start

    failures: list[str] = []
    with ThreadPoolExecutor(max_workers=len(checks)) as pool:
        futures = [pool.submit(_exec, label, cmd) for label, cmd in checks]
        for future in as_completed(futures):
            label, proc, elapsed = future.result()
            if proc.returncode == 0:
                console.ok(f"  [PASS] {label} ({elapsed:.1f}s)")
                if verbose and proc.stdout.strip():
                    console.info(proc.stdout.rstrip())
            else:
                console.err(f"  [FAIL] {label} (exit {proc.returncode}, {elapsed:.1f}s)")
                if proc.stdout.strip():
                    console.info(proc.stdout.rstrip())
                failures.append(label)

    if failures:
        raise BuildError(f"One or more checks failed: {', '.join(failures)}")


def build_binaries(
    output_dir: Path,
    version: str,
    commit: str,
    required_go: str,
    parallel: bool,
    console: Console,
) -> list[Path]:
    """Build Windows binaries and verify embedded Go version metadata."""
    console.step("Building Windows binaries")
    build_time = datetime.now().strftime("%Y-%m-%d_%H:%M:%S")
    ldflags = (
        f"-s -w -H=windowsgui "
        f"-X main.version={version} "
        f"-X main.gitCommit={commit} "
        f"-X main.buildTime={build_time}"
    )

    targets: list[tuple[Path, str]] = [
        (output_dir / "Launcher.exe", "./cmd/launcher/main.go"),
        (output_dir / "DeployManager.exe", "./cmd/deploymanager/main.go"),
    ]

    def _build_one(out_path: Path, entry: str) -> tuple[Path, float]:
        start = time.perf_counter()
        run_cmd(
            ["go", "build", "-trimpath", "-ldflags", ldflags, "-o", str(out_path), entry],
            capture=parallel,
        )
        return out_path, time.perf_counter() - start

    if parallel:
        with ThreadPoolExecutor(max_workers=len(targets)) as pool:
            futures = [pool.submit(_build_one, out, entry) for out, entry in targets]
            for future in as_completed(futures):
                out_path, elapsed = future.result()
                console.ok(f"  Built {out_path} ({elapsed:.1f}s)")
    else:
        for out_path, entry in targets:
            built, elapsed = _build_one(out_path, entry)
            console.ok(f"  Built {built} ({elapsed:.1f}s)")

    console.step("Verifying embedded Go build metadata")
    expected_marker = f"go{required_go}"
    built_paths = [out for out, _ in targets]
    for binary in built_paths:
        if not binary.is_file():
            raise BuildError(f"Expected binary was not created: {binary}")
        meta = run_cmd(["go", "version", "-m", str(binary)], capture=True).stdout
        if expected_marker not in meta:
            raise BuildError(f"{binary} was not built with Go {required_go}.")
        console.ok(f"{binary} OK")

    return built_paths


def install_pinned_autohotkey(
    ahk_pin: tuple[str, str, str],
    output_dir: Path,
    console: Console,
) -> None:
    """Download, verify SHA-256, extract, and validate the pinned AutoHotkey runtime."""
    download_url, url_version, expected_hash = ahk_pin
    destination = output_dir / "AutoHotkey"
    archive_path = output_dir / f"AutoHotkey_{url_version}.zip"

    console.step(f"Downloading pinned AutoHotkey {url_version}")
    if destination.exists():
        shutil.rmtree(destination)
    destination.mkdir(parents=True, exist_ok=True)

    req = urllib.request.Request(
        download_url,
        headers={"User-Agent": "ErgonomicMouse-BuildScript/1.0"},
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as resp, archive_path.open("wb") as out:
            shutil.copyfileobj(resp, out)
    except (urllib.error.URLError, OSError) as exc:
        archive_path.unlink(missing_ok=True)
        raise BuildError(f"Failed to download AutoHotkey {url_version}: {exc}") from exc

    try:
        console.step("Verifying AutoHotkey archive")
        actual_hash = sha256_file(archive_path)
        if actual_hash != expected_hash:
            raise BuildError(
                "AutoHotkey archive checksum verification failed.\n"
                f"Version:  {url_version}\n"
                f"Expected: {expected_hash}\n"
                f"Actual:   {actual_hash}"
            )
        console.ok("AutoHotkey SHA-256 verified.")

        console.step(f"Extracting AutoHotkey {url_version}")
        safe_extract_zip(archive_path, destination)

        runtime_path = destination / "AutoHotkey64.exe"
        if not runtime_path.is_file():
            raise BuildError(
                f"Expected runtime was not found after extraction: {runtime_path}"
            )

        runtime_version = get_pe_product_version(runtime_path)
        if not runtime_version or not runtime_version.startswith(url_version):
            raise BuildError(
                f"Extracted AutoHotkey runtime version '{runtime_version}' "
                f"does not match pinned version '{url_version}'."
            )

        console.ok(f"AutoHotkey {url_version} staged successfully:")
        console.info(f"  {runtime_path}")
    finally:
        archive_path.unlink(missing_ok=True)


def print_summary(
    output_dir: Path,
    version: str,
    elapsed_total: float,
    console: Console,
) -> None:
    """Print a formatted summary table of generated artifacts."""
    console.step("Build summary")
    files = sorted(
        (p for p in output_dir.iterdir() if p.is_file()),
        key=lambda p: p.name.lower(),
    )
    if files:
        rows = []
        for f in files:
            stat = f.stat()
            size_str = f"{stat.st_size:,}"
            mtime = datetime.fromtimestamp(stat.st_mtime).strftime("%Y-%m-%d %H:%M:%S")
            rows.append((f.name, size_str, mtime))

        name_w = max(len("Name"), *(len(r[0]) for r in rows))
        size_w = max(len("Length"), *(len(r[1]) for r in rows))
        time_w = max(len("LastWriteTime"), *(len(r[2]) for r in rows))

        console.info(f"{'Name':<{name_w}}  {'Length':>{size_w}}  {'LastWriteTime':<{time_w}}")
        console.info(f"{'-' * name_w}  {'-' * size_w}  {'-' * time_w}")
        for name, size_str, mtime in rows:
            console.info(f"{name:<{name_w}}  {size_str:>{size_w}}  {mtime:<{time_w}}")

    console.ok(
        f"\nChecks and build completed successfully for v{version} in {elapsed_total:.1f}s."
    )


def parse_args(argv: list[str]) -> argparse.Namespace:
    epilog = textwrap.dedent(
        """\
        examples:
          python .\\scripts\\test_and_build.py 1.2.3
              Runs all pre-flight checks, tests, static analysis, binary builds,
              AutoHotkey staging, and Inno Setup compilation for v1.2.3.

          python .\\scripts\\test_and_build.py -v v1.2.3
              Same as above using the explicit -v/--version flag.

          python .\\scripts\\test_and_build.py
              Detects the latest published GitHub release via gh, suggests the
              next patch version, and asks for confirmation before building.

          python .\\scripts\\test_and_build.py 1.2.3 -o dist --no-parallel
              Outputs artifacts to 'dist' and runs checks/builds sequentially
              with live streaming tool output.

        requirements:
          - Windows (Python 3.10+, standard library only)
          - Git
          - GitHub CLI (gh), authenticated, when VERSION is omitted
          - Exact final-release Go version declared in go.mod (GOTOOLCHAIN=local is enforced)
          - Repository-managed staticcheck and govulncheck tools
          - Inno Setup 6 (ISCC.exe)
          - .github/workflows/build-and-release.yml and installer.iss
        """
    )

    parser = argparse.ArgumentParser(
        prog="test_and_build.py",
        description="Validate and build a complete ErgonomicMouse Windows release locally.",
        epilog=epilog,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "version_pos",
        nargs="?",
        metavar="VERSION",
        help="Application release version (e.g. 1.2.3 or v1.2.3). "
        "If omitted interactively, detects the latest GitHub release via gh.",
    )
    parser.add_argument(
        "-v",
        "--version",
        dest="version_opt",
        metavar="VERSION",
        help="Application release version (alternative to positional VERSION).",
    )
    parser.add_argument(
        "-o",
        "--output-directory",
        default="bin",
        metavar="DIR",
        help="Directory for generated binaries (default: bin).",
    )
    parser.add_argument(
        "--iscc-path",
        type=Path,
        default=None,
        metavar="PATH",
        help="Explicit path to Inno Setup's ISCC.exe (auto-detected by default).",
    )
    parser.add_argument(
        "--no-parallel",
        action="store_true",
        help="Run tests/static checks and binary builds sequentially instead of concurrently.",
    )
    parser.add_argument(
        "--no-color",
        action="store_true",
        help="Disable ANSI color output.",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Show full tool output even for passing parallel checks.",
    )

    args = parser.parse_args(argv)
    if args.version_pos and args.version_opt:
        parser.error("Provide version either positionally or with --version, not both.")
    args.version = args.version_opt or args.version_pos
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse_args(sys.argv[1:] if argv is None else argv)
    console = Console(use_color=not args.no_color)
    total_start = time.perf_counter()

    try:
        _, required_go, iscc_path, ahk_pin, gh_path = preflight_checks(
            raw_version=args.version,
            explicit_iscc=args.iscc_path,
            console=console,
        )

        version = resolve_version(args.version, console, gh_path)

        console.step("Checking repository state")
        run_cmd(["git", "diff", "--check"])
        commit = (
            run_cmd(["git", "rev-parse", "--short", "HEAD"], capture=True)
            .stdout.strip()
            .splitlines()[-1]
            .strip()
        )
        console.info(f"Commit: {commit}")

        output_dir = Path(args.output_directory)
        if output_dir.exists():
            console.step(f"Cleaning {output_dir}")
            shutil.rmtree(output_dir)
        output_dir.mkdir(parents=True, exist_ok=True)

        console.step("Updating and verifying module metadata")
        run_cmd(["go", "mod", "tidy"])
        run_cmd(["go", "mod", "verify"])
        mod_status = run_cmd(
            ["git", "status", "--short", "--", "go.mod", "go.sum"], capture=True
        ).stdout.strip()
        if mod_status:
            console.warn(
                "go.mod or go.sum has uncommitted changes. "
                "Review and commit them before merging or tagging."
            )
            run_cmd(["git", "--no-pager", "diff", "--", "go.mod", "go.sum"])

        check_and_apply_formatting(console)
        run_checks(parallel=not args.no_parallel, verbose=args.verbose, console=console)

        build_binaries(
            output_dir=output_dir,
            version=version,
            commit=commit,
            required_go=required_go,
            parallel=not args.no_parallel,
            console=console,
        )

        install_pinned_autohotkey(
            ahk_pin=ahk_pin,
            output_dir=output_dir,
            console=console,
        )

        console.step("Building Inno Setup installer")
        run_cmd(
            [
                str(iscc_path),
                f"/DAppVersion={version}",
                f"/DAppNumericVersion={version}.0",
                r".\installer.iss",
            ]
        )

        installer_path = output_dir / f"ErgonomicMouseSetup-v{version}.exe"
        if not installer_path.is_file():
            raise BuildError(f"Expected installer not found at {installer_path}")

        print_summary(output_dir, version, time.perf_counter() - total_start, console)
        return 0

    except KeyboardInterrupt:
        console.err("Build interrupted by user.")
        return 130
    except BuildError as exc:
        console.err(str(exc))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())