# -*- coding: utf-8 -*-
import hashlib
import io
import json
import os
import sys
import types
import pytest
from unittest.mock import patch, MagicMock

import src.updater as updater_mod
from src.updater import (
    API_URL,
    APP_MUTEX_NAME,
    parse_version,
    is_newer_version,
    check_for_updates,
    download_installer,
    apply_update_and_restart,
    acquire_app_mutex,
    release_app_mutex,
    _shutdown_child_workers,
    UpdateCheckResult,
    AutoUpdateManager,
    _sanitize_version,
    _validate_https_url,
    ALLOWED_DOWNLOAD_HOSTS,
)


SAMPLE_SHA256 = hashlib.sha256(b"fake-installer-binary-payload").hexdigest()


def test_parse_version():
    assert parse_version("1.8") == (1, 8)
    assert parse_version("v1.8.1") == (1, 8, 1)
    assert parse_version("v2.0-beta") == (2, 0)
    assert parse_version("invalid") == (0,)


def test_is_newer_version():
    assert is_newer_version("1.9", "1.8") is True
    assert is_newer_version("1.8.1", "1.8") is True
    assert is_newer_version("2.0.0", "1.8") is True
    assert is_newer_version("1.8", "1.8") is False
    assert is_newer_version("1.7", "1.8") is False


@patch("src.updater.urlopen")
def test_check_for_updates_available(mock_urlopen):
    mock_resp = MagicMock()
    mock_resp.status = 200
    mock_data = {
        "tag_name": "v1.9",
        "body": "Bug fixes and improvements",
        "html_url": "https://github.com/omarEldestawi/Inventory-search/releases/tag/v1.9",
        "assets": [
            {
                "name": "EgyptianPharmaOptimizer_Setup_v1.9.exe",
                "browser_download_url": "https://github.com/omarEldestawi/Inventory-search/releases/download/v1.9/EgyptianPharmaOptimizer_Setup_v1.9.exe",
                "size": 140000000,
                "digest": f"sha256:{SAMPLE_SHA256}",
            }
        ],
    }
    mock_resp.read.return_value = json.dumps(mock_data).encode("utf-8")
    mock_resp.__enter__.return_value = mock_resp
    mock_urlopen.return_value = mock_resp

    res = check_for_updates("1.8")
    assert res.has_update is True
    assert res.latest_version == "1.9"
    assert "Setup_v1.9.exe" in res.download_url
    assert res.expected_sha256 == SAMPLE_SHA256
    assert res.error is None


@patch("src.updater.urlopen")
def test_check_for_updates_same_version(mock_urlopen):
    mock_resp = MagicMock()
    mock_resp.status = 200
    mock_data = {
        "tag_name": "v1.9",
        "body": "Current release",
        "html_url": "https://github.com/omarEldestawi/Inventory-search/releases/tag/v1.9",
        "assets": [
            {
                "name": "EgyptianPharmaOptimizer_Setup_v1.9.exe",
                "browser_download_url": "https://github.com/omarEldestawi/Inventory-search/releases/download/v1.9/EgyptianPharmaOptimizer_Setup_v1.9.exe",
                "size": 140000000,
                "digest": f"sha256:{SAMPLE_SHA256}",
            }
        ],
    }
    mock_resp.read.return_value = json.dumps(mock_data).encode("utf-8")
    mock_resp.__enter__.return_value = mock_resp
    mock_urlopen.return_value = mock_resp

    res = check_for_updates("1.9")
    assert res.has_update is False
    assert res.latest_version == "1.9"


@patch("src.updater.urlopen")
def test_env_api_url_override_is_ignored(mock_urlopen, monkeypatch):
    monkeypatch.setenv("EPO_UPDATE_API_URL", "http://evil.example.com/fake.json")
    mock_resp = MagicMock()
    mock_resp.status = 200
    mock_resp.read.return_value = json.dumps({
        "tag_name": "v2.0",
        "assets": [{
            "name": "EgyptianPharmaOptimizer_Setup_v2.0.exe",
            "browser_download_url": "https://github.com/omarEldestawi/Inventory-search/releases/download/v2.0/EgyptianPharmaOptimizer_Setup_v2.0.exe",
            "size": 1024,
            "digest": f"sha256:{SAMPLE_SHA256}",
        }],
    }).encode("utf-8")
    mock_resp.__enter__.return_value = mock_resp
    mock_urlopen.return_value = mock_resp

    res = check_for_updates("1.8")
    assert res.error is None
    called_req = mock_urlopen.call_args[0][0]
    assert called_req.full_url == API_URL


@patch("src.updater.urlopen")
def test_untrusted_download_host_rejected(mock_urlopen):
    mock_resp = MagicMock()
    mock_resp.status = 200
    mock_resp.read.return_value = json.dumps({
        "tag_name": "v2.0",
        "assets": [{
            "name": "EgyptianPharmaOptimizer_Setup_v2.0.exe",
            "browser_download_url": "https://evil.example.com/Setup_v2.0.exe",
            "size": 1024,
            "digest": f"sha256:{SAMPLE_SHA256}",
        }],
    }).encode("utf-8")
    mock_resp.__enter__.return_value = mock_resp
    mock_urlopen.return_value = mock_resp

    res = check_for_updates("1.8")
    assert res.has_update is False
    assert res.error is not None
    assert "Untrusted" in res.error


@pytest.mark.parametrize("bad_tag", [
    "v1.0 & calc.exe",
    "..\\..\\evil",
    '1.0" /c whoami',
    "v1.0/../../x",
    "",
])
def test_unsafe_version_tags_rejected(bad_tag):
    with pytest.raises(ValueError):
        _sanitize_version(bad_tag)


@pytest.mark.parametrize("bad_url", [
    "http://github.com/omarEldestawi/Inventory-search/releases/download/v1.0/setup.exe",
    "file:///C:/Windows/System32/calc.exe",
    "https://evil.com/setup.exe",
    "https://github.com.evil.com/setup.exe",
    "https://user:pass@github.com/setup.exe",
])
def test_validate_https_url_rejects_untrusted(bad_url):
    with pytest.raises(ValueError):
        _validate_https_url(bad_url, ALLOWED_DOWNLOAD_HOSTS)


@patch("src.updater.urlopen")
def test_download_installer_verifies_sha256_and_uses_isolated_dir(mock_urlopen):
    payload = b"fake-installer-binary-payload"
    expected = hashlib.sha256(payload).hexdigest()

    mock_resp = MagicMock()
    mock_resp.headers = {"content-length": str(len(payload))}
    stream = io.BytesIO(payload)
    mock_resp.read.side_effect = stream.read
    mock_resp.__enter__.return_value = mock_resp
    mock_urlopen.return_value = mock_resp

    path = download_installer(
        "https://github.com/omarEldestawi/Inventory-search/releases/download/v2.0/EgyptianPharmaOptimizer_Setup_v2.0.exe",
        "2.0",
        expected_sha256=expected,
    )
    try:
        assert os.path.isfile(path)
        assert os.path.basename(os.path.dirname(path)).startswith("epo_update_")
        assert os.path.basename(path) == "EgyptianPharmaOptimizer_Setup_v2.0.exe"
    finally:
        import shutil
        shutil.rmtree(os.path.dirname(path), ignore_errors=True)


@patch("src.updater.urlopen")
def test_download_installer_deletes_file_on_sha256_mismatch(mock_urlopen):
    payload = b"tampered-installer-payload"
    wrong_sha = hashlib.sha256(b"expected-clean-payload").hexdigest()

    mock_resp = MagicMock()
    mock_resp.headers = {"content-length": str(len(payload))}
    stream = io.BytesIO(payload)
    mock_resp.read.side_effect = stream.read
    mock_resp.__enter__.return_value = mock_resp
    mock_urlopen.return_value = mock_resp

    with pytest.raises(RuntimeError, match="integrity verification failed"):
        download_installer(
            "https://github.com/omarEldestawi/Inventory-search/releases/download/v2.0/EgyptianPharmaOptimizer_Setup_v2.0.exe",
            "2.0",
            expected_sha256=wrong_sha,
        )


def test_apply_update_rechecks_sha256_before_launch(tmp_path):
    installer = tmp_path / "EgyptianPharmaOptimizer_Setup_v2.0.exe"
    installer.write_bytes(b"original-content")
    expected = hashlib.sha256(b"original-content").hexdigest()

    # Simulate TOCTOU tampering after download
    installer.write_bytes(b"tampered-after-download")

    with patch("src.updater.subprocess.Popen") as mock_popen, patch("src.updater.os._exit") as mock_exit:
        with pytest.raises(RuntimeError, match="SHA-256 mismatch at launch time"):
            apply_update_and_restart(str(installer), expected_sha256=expected)
        mock_popen.assert_not_called()
        mock_exit.assert_not_called()


def test_apply_update_launches_directly_without_batch_or_shell(tmp_path):
    installer = tmp_path / "EgyptianPharmaOptimizer_Setup_v2.0.exe"
    installer.write_bytes(b"verified-installer")
    expected = hashlib.sha256(b"verified-installer").hexdigest()

    with patch("src.updater.subprocess.Popen") as mock_popen, patch("src.updater.os._exit") as mock_exit:
        apply_update_and_restart(str(installer), expected_sha256=expected)
        mock_popen.assert_called_once()
        cmd = mock_popen.call_args[0][0]
        kwargs = mock_popen.call_args[1]
        assert cmd[0] == os.path.realpath(str(installer))
        assert "/SILENT" in cmd
        assert kwargs.get("shell") is False
        assert "cmd.exe" not in str(cmd[0]).lower()
        mock_exit.assert_called_once_with(0)


def test_apply_update_shuts_down_workers_before_launch_and_exit(tmp_path):
    installer = tmp_path / "EgyptianPharmaOptimizer_Setup_v2.1.exe"
    installer.write_bytes(b"verified-installer-payload")
    expected = hashlib.sha256(b"verified-installer-payload").hexdigest()

    call_order = []

    def _record_shutdown():
        call_order.append("shutdown")

    def _record_popen(*args, **kwargs):
        call_order.append("popen")
        return MagicMock()

    def _record_exit(code):
        call_order.append(("exit", code))

    with (
        patch("src.updater._shutdown_child_workers", side_effect=_record_shutdown) as mock_shutdown,
        patch("src.updater.subprocess.Popen", side_effect=_record_popen) as mock_popen,
        patch("src.updater.os._exit", side_effect=_record_exit) as mock_exit,
    ):
        apply_update_and_restart(str(installer), expected_sha256=expected)
        mock_shutdown.assert_called_once()
        mock_popen.assert_called_once()
        mock_exit.assert_called_once_with(0)
        assert call_order == ["shutdown", "popen", ("exit", 0)]


def test_apply_update_does_not_shutdown_workers_on_sha256_failure(tmp_path):
    installer = tmp_path / "EgyptianPharmaOptimizer_Setup_v2.1.exe"
    installer.write_bytes(b"tampered-payload")
    expected = hashlib.sha256(b"clean-payload").hexdigest()

    with (
        patch("src.updater._shutdown_child_workers") as mock_shutdown,
        patch("src.updater.subprocess.Popen") as mock_popen,
        patch("src.updater.os._exit") as mock_exit,
    ):
        with pytest.raises(RuntimeError, match="SHA-256 mismatch at launch time"):
            apply_update_and_restart(str(installer), expected_sha256=expected)
        mock_shutdown.assert_not_called()
        mock_popen.assert_not_called()
        mock_exit.assert_not_called()


def test_shutdown_child_workers_invokes_loaded_modules_and_swallows_exceptions():
    fake_box = types.ModuleType("src.box_ocr_service")
    fake_box.shutdown_review_workers = MagicMock(side_effect=RuntimeError("review boom"))

    fake_native = types.ModuleType("src.native_ocr.win_context_ocr")
    fake_native._shutdown_native_worker = MagicMock(side_effect=OSError("native boom"))

    fake_ocr = types.ModuleType("src.ocr_engine")
    fake_ocr._shutdown_windows_worker = MagicMock()

    with (
        patch.dict(
            sys.modules,
            {
                "src.box_ocr_service": fake_box,
                "src.native_ocr.win_context_ocr": fake_native,
                "src.ocr_engine": fake_ocr,
            },
        ),
        patch("src.updater.release_app_mutex") as mock_release,
    ):
        _shutdown_child_workers()
        fake_box.shutdown_review_workers.assert_called_once()
        fake_native._shutdown_native_worker.assert_called_once()
        fake_ocr._shutdown_windows_worker.assert_called_once()
        mock_release.assert_called_once()


def test_acquire_and_release_app_mutex():
    assert APP_MUTEX_NAME == "EgyptianPharmaOptimizer_AppMutex"
    release_app_mutex()
    try:
        acquired = acquire_app_mutex()
        if sys.platform == "win32":
            assert acquired is True
            assert updater_mod._APP_MUTEX_HANDLE is not None
            # Second acquire while held is idempotent
            assert acquire_app_mutex() is True
        else:
            assert acquired is False
    finally:
        release_app_mutex()
        assert updater_mod._APP_MUTEX_HANDLE is None
        # Releasing when not held is a safe no-op
        release_app_mutex()
