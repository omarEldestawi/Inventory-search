# -*- coding: utf-8 -*-
"""
Auto-Update Manager for Egyptian Pharma Procurement Optimizer.
Handles background checking, verified downloading from GitHub Releases,
and safe in-place installation using Inno Setup switches.
"""
from __future__ import annotations

import ctypes
import hashlib
import hmac
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
from typing import Callable, Optional
from urllib.parse import urlparse
from urllib.request import HTTPRedirectHandler, Request, build_opener, urlopen

logger = logging.getLogger("AutoUpdater")

GITHUB_REPO = "omarEldestawi/Inventory-search"
API_URL = f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest"
SETUP_FILENAME_PATTERN = re.compile(r"EgyptianPharmaOptimizer_Setup_v?([\d\.]+)\.exe$", re.IGNORECASE)
SAFE_VERSION_PATTERN = re.compile(r"^\d+(?:\.\d+){0,3}$")
SHA256_HEX_PATTERN = re.compile(r"^[0-9a-f]{64}$")

ALLOWED_API_HOSTS = frozenset({"api.github.com"})
ALLOWED_DOWNLOAD_HOSTS = frozenset({
    "github.com",
    "objects.githubusercontent.com",
    "release-assets.githubusercontent.com",
    "github-releases.githubusercontent.com",
})
ALLOWED_HTML_HOSTS = frozenset({"github.com"})
MAX_INSTALLER_BYTES = 200 * 1024 * 1024  # 200 MiB safety cap
MAX_CHECKSUM_BYTES = 64 * 1024           # 64 KiB cap for checksum text assets

APP_MUTEX_NAME = "EgyptianPharmaOptimizer_AppMutex"
_APP_MUTEX_HANDLE = None


def acquire_app_mutex() -> bool:
    """Acquires the Windows named mutex used by Inno Setup AppMutex to detect running instances."""
    global _APP_MUTEX_HANDLE
    if sys.platform != "win32":
        return False
    if _APP_MUTEX_HANDLE is not None:
        return True
    try:
        handle = ctypes.windll.kernel32.CreateMutexW(None, False, APP_MUTEX_NAME)
        if handle:
            _APP_MUTEX_HANDLE = handle
            return True
        return False
    except Exception as exc:
        logger.warning(f"Failed to acquire application mutex: {exc}")
        return False


def release_app_mutex() -> None:
    """Releases the Windows named application mutex if currently held."""
    global _APP_MUTEX_HANDLE
    handle = _APP_MUTEX_HANDLE
    if handle is None:
        return
    try:
        if sys.platform == "win32":
            ctypes.windll.kernel32.CloseHandle(handle)
    except Exception as exc:
        logger.warning(f"Failed to release application mutex: {exc}")
    finally:
        _APP_MUTEX_HANDLE = None


def _shutdown_child_workers() -> None:
    """
    Safely tears down persistent OCR and review child processes and releases the app mutex
    before os._exit(0) (which bypasses atexit handlers).
    """
    box_mod = sys.modules.get("src.box_ocr_service") or sys.modules.get("box_ocr_service")
    if box_mod is not None:
        fn = getattr(box_mod, "shutdown_review_workers", None)
        if callable(fn):
            try:
                fn()
            except Exception as exc:
                logger.warning(f"Error shutting down review workers: {exc}")

    native_mod = sys.modules.get("src.native_ocr.win_context_ocr") or sys.modules.get("native_ocr.win_context_ocr")
    if native_mod is not None:
        fn = getattr(native_mod, "_shutdown_native_worker", None)
        if callable(fn):
            try:
                fn()
            except Exception as exc:
                logger.warning(f"Error shutting down native OCR worker: {exc}")

    ocr_mod = sys.modules.get("src.ocr_engine") or sys.modules.get("ocr_engine")
    if ocr_mod is not None:
        fn = getattr(ocr_mod, "_shutdown_windows_worker", None)
        if callable(fn):
            try:
                fn()
            except Exception as exc:
                logger.warning(f"Error shutting down Windows OCR worker: {exc}")

    try:
        release_app_mutex()
    except Exception as exc:
        logger.warning(f"Error releasing app mutex during shutdown: {exc}")


def _validate_https_url(url: str, allowed_hosts: frozenset[str], path_prefix: Optional[str] = None) -> str:
    """Validates that a URL uses HTTPS and points to an allowlisted host (and optional path prefix)."""
    if not url or not isinstance(url, str):
        raise ValueError("URL must be a non-empty string")
    parsed = urlparse(url.strip())
    if parsed.scheme.lower() != "https":
        raise ValueError(f"Insecure or unsupported URL scheme: {parsed.scheme!r}")
    host = (parsed.hostname or "").lower()
    if host not in allowed_hosts:
        raise ValueError(f"Untrusted host: {host!r}")
    if parsed.username or parsed.password:
        raise ValueError("Credentials in URL are not allowed")
    if path_prefix and not parsed.path.startswith(path_prefix):
        raise ValueError(f"Unexpected URL path: {parsed.path!r}")
    return url.strip()


def _sanitize_version(version_str: str) -> str:
    """Validates and normalizes a release version tag to digits and dots only (prevents traversal/injection)."""
    if not version_str or not isinstance(version_str, str):
        raise ValueError("Version string is empty")
    cleaned = version_str.strip().lstrip("vV")
    if not SAFE_VERSION_PATTERN.fullmatch(cleaned):
        raise ValueError(f"Unsafe or invalid version format: {version_str!r}")
    return cleaned


def _normalize_sha256(digest_value: Optional[str]) -> Optional[str]:
    """Normalizes a 'sha256:<hex>' or raw '<hex>' digest string; returns lowercase 64-char hex or None."""
    if not digest_value or not isinstance(digest_value, str):
        return None
    val = digest_value.strip().lower()
    if val.startswith("sha256:"):
        val = val[len("sha256:"):].strip()
    if SHA256_HEX_PATTERN.fullmatch(val):
        return val
    return None


def _compute_file_sha256(file_path: str) -> str:
    """Computes lowercase hex SHA-256 digest of a file."""
    hasher = hashlib.sha256()
    with open(file_path, "rb") as f:
        while True:
            chunk = f.read(64 * 1024)
            if not chunk:
                break
            hasher.update(chunk)
    return hasher.hexdigest().lower()


def _parse_checksum_text(text: str, asset_name: str) -> Optional[str]:
    """Extracts the SHA-256 hex digest for asset_name from a SHA256SUMS.txt or .sha256 file."""
    target_lower = asset_name.lower()
    lines = [line.strip() for line in text.splitlines() if line.strip() and not line.strip().startswith("#")]
    if len(lines) == 1:
        single = _normalize_sha256(lines[0].split()[0])
        if single and (len(lines[0].split()) == 1 or target_lower in lines[0].lower()):
            return single
    for line in lines:
        parts = line.split()
        if len(parts) >= 2:
            digest = _normalize_sha256(parts[0])
            fname = parts[-1].lstrip("*").strip().lower()
            if digest and (fname == target_lower or fname.endswith("/" + target_lower) or fname.endswith("\\" + target_lower)):
                return digest
    return None


class _SafeGitHubRedirectHandler(HTTPRedirectHandler):
    """Validates every HTTP redirect target against the HTTPS + GitHub host allowlist."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _validate_https_url(newurl, ALLOWED_DOWNLOAD_HOSTS)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _open_verified_url(req: Request, timeout: int, allowed_hosts: frozenset[str], path_prefix: Optional[str] = None):
    """Opens an HTTPS URL after validating the host, with redirect-host enforcement."""
    _validate_https_url(req.full_url, allowed_hosts, path_prefix=path_prefix)
    # Use urlopen directly if patched in tests, otherwise enforce redirect handler via opener
    if urlopen is not _DEFAULT_URLOPEN:
        return urlopen(req, timeout=timeout)
    opener = build_opener(_SafeGitHubRedirectHandler())
    return opener.open(req, timeout=timeout)


_DEFAULT_URLOPEN = urlopen


def parse_version(v_str: str) -> tuple[int, ...]:
    """Extracts integer version tuple from string (e.g. 'v1.8.1' -> (1, 8, 1))."""
    clean = re.sub(r"^[^\d]*", "", v_str.strip())
    parts = re.split(r"[^\d]+", clean)
    nums = [int(p) for p in parts if p.isdigit()]
    return tuple(nums) if nums else (0,)


def is_newer_version(remote_ver: str, current_ver: str) -> bool:
    """Returns True if remote_ver is strictly newer than current_ver."""
    return parse_version(remote_ver) > parse_version(current_ver)


class UpdateCheckResult:
    def __init__(
        self,
        has_update: bool,
        latest_version: str,
        download_url: Optional[str] = None,
        release_notes: Optional[str] = None,
        html_url: Optional[str] = None,
        file_size: int = 0,
        expected_sha256: Optional[str] = None,
        error: Optional[str] = None,
    ):
        self.has_update = has_update
        self.latest_version = latest_version
        self.download_url = download_url
        self.release_notes = release_notes
        self.html_url = html_url
        self.file_size = file_size
        self.expected_sha256 = expected_sha256
        self.error = error


def _fetch_checksum_from_release_assets(
    assets: list[dict],
    installer_asset_name: str,
    timeout: int = 10,
) -> Optional[str]:
    """Looks for a companion .sha256 or SHA256SUMS.txt asset in the release and extracts the digest."""
    checksum_candidates = []
    target_sha_name = f"{installer_asset_name}.sha256".lower()
    for asset in assets:
        name = str(asset.get("name", ""))
        low = name.lower()
        if low == target_sha_name or low in ("sha256sums.txt", "checksums.txt", "sha256sums"):
            url = asset.get("browser_download_url")
            if url:
                checksum_candidates.append((name, url))

    for _name, url in checksum_candidates:
        try:
            _validate_https_url(url, ALLOWED_DOWNLOAD_HOSTS)
            req = Request(url, headers={"User-Agent": "EgyptianPharmaOptimizer-Updater"})
            with _open_verified_url(req, timeout=timeout, allowed_hosts=ALLOWED_DOWNLOAD_HOSTS) as resp:
                raw = resp.read(MAX_CHECKSUM_BYTES + 1)
                if len(raw) > MAX_CHECKSUM_BYTES:
                    continue
                digest = _parse_checksum_text(raw.decode("utf-8", errors="replace"), installer_asset_name)
                if digest:
                    return digest
        except Exception as exc:
            logger.warning(f"Failed to read checksum asset {_name}: {exc}")
    return None


def check_for_updates(current_version: str, timeout: int = 10) -> UpdateCheckResult:
    """
    Queries the hardcoded GitHub Releases API for the latest release.
    Validates version tag, download URL host/scheme, and SHA-256 digest.
    """
    headers = {
        "User-Agent": f"EgyptianPharmaOptimizer-Updater/{current_version}",
        "Accept": "application/vnd.github.v3+json",
    }
    api_path_prefix = f"/repos/{GITHUB_REPO}/releases"
    req = Request(API_URL, headers=headers)
    try:
        with _open_verified_url(
            req,
            timeout=timeout,
            allowed_hosts=ALLOWED_API_HOSTS,
            path_prefix=api_path_prefix,
        ) as response:
            if response.status != 200:
                return UpdateCheckResult(
                    False, current_version, error=f"GitHub HTTP {response.status}"
                )
            data = json.loads(response.read().decode("utf-8"))
            raw_tag = str(data.get("tag_name", ""))
            try:
                tag = _sanitize_version(raw_tag)
            except ValueError as ve:
                return UpdateCheckResult(False, current_version, error=str(ve))

            notes = str(data.get("body", "") or "")
            default_html_url = f"https://github.com/{GITHUB_REPO}/releases"
            raw_html_url = str(data.get("html_url", default_html_url) or default_html_url)
            try:
                html_url = _validate_https_url(raw_html_url, ALLOWED_HTML_HOSTS)
            except ValueError:
                html_url = default_html_url

            # Find the Windows setup .exe asset
            assets = data.get("assets", []) or []
            download_url = None
            asset_name = None
            file_size = 0
            expected_sha256 = None
            for asset in assets:
                name = str(asset.get("name", ""))
                if name.endswith(".exe") and ("setup" in name.lower() or "optimizer" in name.lower()):
                    download_url = asset.get("browser_download_url")
                    asset_name = name
                    file_size = int(asset.get("size", 0) or 0)
                    expected_sha256 = _normalize_sha256(asset.get("digest"))
                    break

            if not download_url or not asset_name:
                return UpdateCheckResult(
                    False, current_version, html_url=html_url, error="No setup installer asset found in release"
                )

            try:
                download_url = _validate_https_url(download_url, ALLOWED_DOWNLOAD_HOSTS)
            except ValueError as ve:
                return UpdateCheckResult(
                    False, current_version, html_url=html_url, error=f"Untrusted download URL: {ve}"
                )

            if file_size > MAX_INSTALLER_BYTES:
                return UpdateCheckResult(
                    False, current_version, html_url=html_url, error="Release installer exceeds maximum allowed size"
                )

            has_update = is_newer_version(tag, current_version)
            if has_update and not expected_sha256:
                expected_sha256 = _fetch_checksum_from_release_assets(assets, asset_name, timeout=timeout)

            return UpdateCheckResult(
                has_update=has_update,
                latest_version=tag,
                download_url=download_url,
                release_notes=notes,
                html_url=html_url,
                file_size=file_size,
                expected_sha256=expected_sha256,
            )
    except Exception as e:
        logger.warning(f"Update check failed (offline or unreachable): {e}")
        return UpdateCheckResult(False, current_version, error=str(e))


def download_installer(
    download_url: str,
    target_version: str,
    expected_sha256: str,
    progress_callback: Optional[Callable[[float, int, int], None]] = None,
    cancel_event: Optional[threading.Event] = None,
) -> str:
    """
    Downloads the installer executable into an isolated, randomly named temp directory
    and verifies its SHA-256 digest before returning its path.
    """
    safe_version = _sanitize_version(target_version)
    validated_url = _validate_https_url(download_url, ALLOWED_DOWNLOAD_HOSTS)
    norm_expected = _normalize_sha256(expected_sha256)
    if not norm_expected:
        raise ValueError("A valid SHA-256 checksum is required to download and verify the installer")

    temp_dir = tempfile.mkdtemp(prefix="epo_update_")
    dest_path = os.path.join(temp_dir, f"EgyptianPharmaOptimizer_Setup_v{safe_version}.exe")

    headers = {"User-Agent": "EgyptianPharmaOptimizer-Updater"}
    req = Request(validated_url, headers=headers)
    hasher = hashlib.sha256()

    try:
        with _open_verified_url(req, timeout=30, allowed_hosts=ALLOWED_DOWNLOAD_HOSTS) as response:
            total_size = int(response.headers.get("content-length", 0) or 0)
            if total_size > MAX_INSTALLER_BYTES:
                raise RuntimeError(f"Installer size ({total_size} bytes) exceeds allowed limit")

            downloaded = 0
            chunk_size = 64 * 1024  # 64 KB

            with open(dest_path, "wb") as f:
                while True:
                    if cancel_event and cancel_event.is_set():
                        raise RuntimeError("Download cancelled by user")

                    chunk = response.read(chunk_size)
                    if not chunk:
                        break
                    downloaded += len(chunk)
                    if downloaded > MAX_INSTALLER_BYTES:
                        raise RuntimeError("Downloaded installer exceeded maximum allowed size")
                    f.write(chunk)
                    hasher.update(chunk)

                    if progress_callback and total_size > 0:
                        fraction = downloaded / total_size
                        progress_callback(fraction, downloaded, total_size)

        if total_size > 0 and downloaded < total_size:
            raise RuntimeError(f"Incomplete download: received {downloaded} of {total_size} bytes")

        if not os.path.isfile(dest_path) or os.path.getsize(dest_path) == 0:
            raise RuntimeError("Downloaded installer is empty or missing")

        actual_sha256 = hasher.hexdigest().lower()
        if not hmac.compare_digest(actual_sha256, norm_expected):
            raise RuntimeError(
                f"Installer integrity verification failed (expected {norm_expected[:12]}..., got {actual_sha256[:12]}...)"
            )

        return dest_path
    except Exception:
        shutil.rmtree(temp_dir, ignore_errors=True)
        raise


def apply_update_and_restart(installer_path: str, expected_sha256: str):
    """
    Re-verifies the downloaded installer's SHA-256 digest immediately before execution
    (preventing TOCTOU tampering) and launches Inno Setup directly without any .bat wrapper
    or cmd.exe shell invocation.
    """
    norm_expected = _normalize_sha256(expected_sha256)
    if not norm_expected:
        raise ValueError("A valid SHA-256 checksum is required before executing the installer")

    if not installer_path or not os.path.isfile(installer_path) or os.path.islink(installer_path):
        raise FileNotFoundError(f"Installer not found or invalid at {installer_path}")

    resolved_path = os.path.realpath(installer_path)
    if not resolved_path.lower().endswith(".exe"):
        raise ValueError("Installer path must point to an .exe file")

    # Re-verify SHA-256 right before execution to close the TOCTOU window
    actual_sha256 = _compute_file_sha256(resolved_path)
    if not hmac.compare_digest(actual_sha256, norm_expected):
        raise RuntimeError("Installer SHA-256 mismatch at launch time; aborting update for security")

    cmd = [
        resolved_path,
        "/SILENT",
        "/SUPPRESSMSGBOXES",
        "/FORCECLOSEAPPLICATIONS",
    ]
    logger.info(f"Launching verified installer directly: {os.path.basename(resolved_path)}")
    _shutdown_child_workers()
    DETACHED_PROCESS = 0x00000008
    flags = DETACHED_PROCESS if sys.platform == "win32" else 0
    subprocess.Popen(cmd, shell=False, creationflags=flags, close_fds=True)

    os._exit(0)


class AutoUpdateManager:
    """
    Manages update lifecycle:
    Checking -> Downloading -> ReadyToInstall -> Restart
    Thread-safe and async.
    """
    STATUS_IDLE = "IDLE"
    STATUS_CHECKING = "CHECKING"
    STATUS_NO_UPDATE = "NO_UPDATE"
    STATUS_UPDATE_AVAILABLE = "UPDATE_AVAILABLE"
    STATUS_DOWNLOADING = "DOWNLOADING"
    STATUS_READY = "READY"
    STATUS_ERROR = "ERROR"

    def __init__(self, current_version: str):
        self.current_version = current_version
        self.status = self.STATUS_IDLE
        self.check_result: Optional[UpdateCheckResult] = None
        self.downloaded_installer_path: Optional[str] = None
        self.downloaded_installer_sha256: Optional[str] = None
        self.download_progress: float = 0.0
        self.error_message: Optional[str] = None
        self._cancel_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self.on_status_change: Optional[Callable[[str], None]] = None

    def _set_status(self, new_status: str, error: Optional[str] = None):
        self.status = new_status
        if error:
            self.error_message = error
        if self.on_status_change:
            try:
                self.on_status_change(new_status)
            except Exception as e:
                logger.error(f"Error in on_status_change callback: {e}")

    def start_background_check_and_download(self):
        """Checks for update, and if found with a verified checksum, downloads it in background."""
        if self.status in (self.STATUS_CHECKING, self.STATUS_DOWNLOADING, self.STATUS_READY):
            return

        def _worker():
            self._set_status(self.STATUS_CHECKING)
            res = check_for_updates(self.current_version)
            self.check_result = res

            if res.error:
                self._set_status(self.STATUS_ERROR, error=res.error)
                return

            if not res.has_update:
                self._set_status(self.STATUS_NO_UPDATE)
                return

            if not res.expected_sha256:
                self._set_status(
                    self.STATUS_ERROR,
                    error="Missing SHA-256 checksum for release installer; please update manually from GitHub",
                )
                return

            # Update available -> start verified download
            self._set_status(self.STATUS_DOWNLOADING)
            try:
                def _prog(fraction, done, total):
                    self.download_progress = fraction

                path = download_installer(
                    res.download_url,
                    res.latest_version,
                    expected_sha256=res.expected_sha256,
                    progress_callback=_prog,
                    cancel_event=self._cancel_event,
                )
                self.downloaded_installer_path = path
                self.downloaded_installer_sha256 = res.expected_sha256
                self._set_status(self.STATUS_READY)
            except Exception as e:
                self._set_status(self.STATUS_ERROR, error=f"Download failed: {e}")

        self._cancel_event.clear()
        self._thread = threading.Thread(target=_worker, daemon=True, name="AutoUpdateWorker")
        self._thread.start()

    def apply_update(self):
        """Applies the downloaded update after re-verifying its SHA-256 checksum."""
        if (
            self.status == self.STATUS_READY
            and self.downloaded_installer_path
            and self.downloaded_installer_sha256
        ):
            apply_update_and_restart(
                self.downloaded_installer_path,
                self.downloaded_installer_sha256,
            )
