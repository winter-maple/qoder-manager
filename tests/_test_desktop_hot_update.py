# -*- coding: utf-8 -*-
"""Regression tests for Pillar 1: Windows Desktop One-Click Hot Update."""
import hashlib
import io
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import qoder_updater
import qoder_wb_compat


class _FakeResp(io.BytesIO):
    def __init__(self, data, headers=None):
        super().__init__(data)
        self.headers = headers or {"Content-Length": str(len(data))}

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class _FakeHandler:
    def __init__(self, client_ip="127.0.0.1", headers=None, body=b""):
        self.client_address = (client_ip, 54321)
        self.headers = headers or {}
        self.rfile = io.BytesIO(body)
        self.status = None
        self.payload = None
        self.extra_headers = None
        self.close_connection = False

    def _panel_ok(self):
        return True

    def _json(self, code, data, extra_headers=None):
        self.status = code
        self.payload = data
        self.extra_headers = extra_headers or {}


class TestDesktopHotUpdate(unittest.TestCase):
    def test_parse_release_payload_extracts_installer_and_sha_and_notes(self):
        payload = {
            "tag_name": "v1.1.0",
            "html_url": "https://github.com/winter-maple/qoder2api/releases/tag/v1.1.0",
            "body": "## Highlights\n- Desktop hot update",
            "assets": [
                {
                    "name": "qoder2api-v1.1.0-update.tar.gz",
                    "browser_download_url": "https://github.com/winter-maple/qoder2api/releases/download/v1.1.0/qoder2api-v1.1.0-update.tar.gz",
                },
                {
                    "name": "qoder2apiSetup.exe",
                    "browser_download_url": "https://github.com/winter-maple/qoder2api/releases/download/v1.1.0/qoder2apiSetup.exe",
                },
                {
                    "name": "qoder2apiSetup.exe.sha256",
                    "browser_download_url": "https://github.com/winter-maple/qoder2api/releases/download/v1.1.0/qoder2apiSetup.exe.sha256",
                },
                {
                    "name": "SHA256SUMS.txt",
                    "browser_download_url": "https://github.com/winter-maple/qoder2api/releases/download/v1.1.0/SHA256SUMS.txt",
                },
            ],
        }
        rel = qoder_updater._parse_release_payload(payload)
        self.assertEqual(rel["version"], "1.1.0")
        self.assertEqual(rel["installer_name"], "qoder2apiSetup.exe")
        self.assertTrue(rel["installer_url"].endswith("/qoder2apiSetup.exe"))
        self.assertTrue(rel["installer_sha256_url"].endswith("/qoder2apiSetup.exe.sha256"))
        self.assertIn("Desktop hot update", rel["release_notes"])
        self.assertNotIn(".exe", qoder_updater.COPY_SUFFIXES)

    def test_detect_install_mode_variants(self):
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.object(qoder_updater, "_in_container", return_value=True):
                self.assertEqual(qoder_updater.detect_install_mode(td), "docker")
            with mock.patch.object(qoder_updater, "_in_container", return_value=False):
                with mock.patch.object(qoder_updater.os, "name", "nt"):
                    self.assertEqual(qoder_updater.detect_install_mode(td), "source")
                    open(os.path.join(td, "qoder2api.exe"), "wb").close()
                    self.assertEqual(qoder_updater.detect_install_mode(td), "windows_portable")
                    open(os.path.join(td, "install-manifest.txt"), "w", encoding="utf-8").close()
                    self.assertEqual(qoder_updater.detect_install_mode(td), "windows_installer")

    def test_sanitize_launch_args_whitelist(self):
        self.assertEqual(
            qoder_updater._sanitize_launch_args("--tray --port 8799 --evil cmd.exe & calc"),
            "--tray --port 8799",
        )
        self.assertEqual(qoder_updater._sanitize_launch_args("--port 80"), "")

    def test_windows_installer_update_fail_closed_without_sha256(self):
        with tempfile.TemporaryDirectory() as td:
            with open(os.path.join(td, "qoder_proxy.py"), "w", encoding="utf-8") as fh:
                fh.write('VERSION = "1.0.16"\n')
            rel = {
                "tag": "v1.1.0",
                "version": "1.1.0",
                "url": "https://github.com/winter-maple/qoder2api/releases/tag/v1.1.0",
                "installer_url": "https://github.com/winter-maple/qoder2api/releases/download/v1.1.0/qoder2apiSetup.exe",
                "installer_name": "qoder2apiSetup.exe",
                "checksums_url": "",
                "installer_sha256_url": "",
            }
            with mock.patch.object(qoder_updater, "_in_container", return_value=False), \
                 mock.patch.object(qoder_updater, "latest_release", return_value=rel), \
                 mock.patch.object(qoder_updater, "_download") as m_dl:
                res = qoder_updater.apply_windows_installer_update(td)
            self.assertFalse(res["ok"])
            self.assertIn("SHA-256", res["error"])
            m_dl.assert_not_called()

    def test_windows_installer_update_rejects_sha_mismatch_before_exec(self):
        with tempfile.TemporaryDirectory() as td:
            with open(os.path.join(td, "qoder_proxy.py"), "w", encoding="utf-8") as fh:
                fh.write('VERSION = "1.0.16"\n')
            rel = {
                "tag": "v1.1.0",
                "version": "1.1.0",
                "url": "https://github.com/winter-maple/qoder2api/releases/tag/v1.1.0",
                "installer_url": "https://github.com/winter-maple/qoder2api/releases/download/v1.1.0/qoder2apiSetup.exe",
                "installer_name": "qoder2apiSetup.exe",
                "checksums_url": "",
                "installer_sha256_url": "",
            }

            def _fake_dl(url, dest, timeout=180):
                with open(dest, "wb") as fh:
                    fh.write(b"MZ-tampered-installer")
                return dest

            with mock.patch.object(qoder_updater, "_in_container", return_value=False), \
                 mock.patch.object(qoder_updater, "latest_release", return_value=rel), \
                 mock.patch.object(qoder_updater, "_download", side_effect=_fake_dl), \
                 mock.patch.object(qoder_updater.subprocess, "Popen") as m_popen:
                res = qoder_updater.apply_windows_installer_update(td, expected_sha256="a" * 64)
            self.assertFalse(res["ok"])
            self.assertIn("mismatch", res["error"])
            m_popen.assert_not_called()

    def test_windows_installer_update_verifies_and_spawns_silent_installer(self):
        with tempfile.TemporaryDirectory() as td:
            with open(os.path.join(td, "qoder_proxy.py"), "w", encoding="utf-8") as fh:
                fh.write('VERSION = "1.0.16"\n')
            payload_bytes = b"MZ-valid-setup-payload"
            good_sha = hashlib.sha256(payload_bytes).hexdigest()
            rel = {
                "tag": "v1.1.0",
                "version": "1.1.0",
                "url": "https://github.com/winter-maple/qoder2api/releases/tag/v1.1.0",
                "installer_url": "https://github.com/winter-maple/qoder2api/releases/download/v1.1.0/qoder2apiSetup.exe",
                "installer_name": "qoder2apiSetup.exe",
                "checksums_url": "",
                "installer_sha256_url": "",
            }
            status_path = os.path.join(td, "logs", "update-status.json")
            spawned = {}

            def _fake_dl(url, dest, timeout=180):
                with open(dest, "wb") as fh:
                    fh.write(payload_bytes)
                return dest

            class _FakeProc:
                pid = 42424

            def _fake_popen(cmd, **kw):
                spawned["cmd"] = list(cmd)
                spawned["kw"] = dict(kw)
                return _FakeProc()

            with mock.patch.object(qoder_updater, "_in_container", return_value=False), \
                 mock.patch.object(qoder_updater, "latest_release", return_value=rel), \
                 mock.patch.object(qoder_updater, "_download", side_effect=_fake_dl), \
                 mock.patch.object(qoder_updater.subprocess, "Popen", side_effect=_fake_popen):
                res = qoder_updater.apply_windows_installer_update(
                    td,
                    expected_sha256=good_sha,
                    status_file=status_path,
                    launch_args="--tray --port 8799",
                    wait_pid=9999,
                )
            self.assertTrue(res["ok"], res)
            self.assertTrue(res["restarting"])
            self.assertEqual(res["pid"], 42424)
            cmd = spawned["cmd"]
            self.assertTrue(cmd[0].endswith("qoder2apiSetup.exe"))
            self.assertIn("--silent", cmd)
            self.assertIn("--no-shortcuts", cmd)
            self.assertIn("--wait-pid", cmd)
            self.assertIn("9999", cmd)
            self.assertIn("--launch-args", cmd)
            self.assertIn("--tray --port 8799", cmd)
            self.assertIn("--status-file", cmd)
            self.assertTrue(os.path.isfile(status_path))
            persisted = qoder_updater.read_persisted_status(status_path)
            self.assertEqual(persisted["step"], "launching_installer")
            self.assertTrue(persisted["restarting"])

    def test_wb_compat_system_update_security_gates_and_persisted_done(self):
        with tempfile.TemporaryDirectory() as td:
            import qoder_proxy as px
            status_file = os.path.join(td, "update-status.json")
            qoder_updater.write_persisted_status(status_file, {
                "ok": None, "running": True, "step": "launching_installer",
                "mode": "windows_installer", "from": "1.0.15", "to": px.VERSION,
                "version": px.VERSION, "started_at": 1700000000, "restarting": True,
                "error": "", "logs": ["Installer finished"],
            })
            with qoder_wb_compat._UPDATE_JOB_LOCK:
                qoder_wb_compat._UPDATE_JOB["touched"] = False
                qoder_wb_compat._UPDATE_JOB["running"] = False

            # Persisted running status whose target == current VERSION auto-resolves to done
            with mock.patch.object(px, "LOG_DIR", td, create=True):
                h = _FakeHandler()
                qoder_wb_compat.handle_api(px, h, "GET", "/api/system/update-status", {})
                self.assertEqual(h.status, 200)
                self.assertFalse(h.payload["running"])
                self.assertTrue(h.payload["ok"])
                self.assertEqual(h.payload["step"], "done")

                # Remote client rejected (403)
                h_rem = _FakeHandler(client_ip="192.168.1.50", headers={"Origin": "http://127.0.0.1:8790", "Host": "127.0.0.1:8790"})
                with mock.patch.object(px, "_update_allow_remote", return_value=False), \
                     mock.patch.object(px, "UPDATE_DISABLED", False), \
                     mock.patch.object(qoder_updater, "_in_container", return_value=False):
                    qoder_wb_compat.handle_api(px, h_rem, "POST", "/api/system/update", {})
                self.assertEqual(h_rem.status, 403)

                # Forwarded header rejected (403)
                h_fwd = _FakeHandler(
                    client_ip="127.0.0.1",
                    headers={"Origin": "http://127.0.0.1:8790", "Host": "127.0.0.1:8790", "X-Forwarded-For": "1.2.3.4"},
                )
                with mock.patch.object(px, "_update_allow_remote", return_value=False), \
                     mock.patch.object(px, "UPDATE_DISABLED", False), \
                     mock.patch.object(qoder_updater, "_in_container", return_value=False):
                    qoder_wb_compat.handle_api(px, h_fwd, "POST", "/api/system/update", {})
                self.assertEqual(h_fwd.status, 403)

                # Docker rejected (409)
                h_doc = _FakeHandler(client_ip="127.0.0.1", headers={"Origin": "http://127.0.0.1:8790", "Host": "127.0.0.1:8790"})
                with mock.patch.object(px, "UPDATE_DISABLED", False), \
                     mock.patch.object(qoder_updater, "_in_container", return_value=True):
                    qoder_wb_compat.handle_api(px, h_doc, "POST", "/api/system/update", {})
                self.assertEqual(h_doc.status, 409)

                # Clear status works
                h_del = _FakeHandler(client_ip="127.0.0.1", headers={"Origin": "http://127.0.0.1:8790", "Host": "127.0.0.1:8790"})
                qoder_wb_compat.handle_api(px, h_del, "DELETE", "/api/system/update-status", {})
                self.assertEqual(h_del.status, 200)
                self.assertFalse(os.path.exists(status_file))

    def test_csharp_desktop_and_installer_hot_update_hooks(self):
        with open(os.path.join(ROOT, "windows", "desktop", "qoder2api.cs"), encoding="utf-8") as fh:
            desk = fh.read()
        for needle in ("QD_DESKTOP_APP", "QD_DESKTOP_PID", "QD_DESKTOP_PORT", "QD_DESKTOP_TRAY"):
            self.assertIn(needle, desk)
        with open(os.path.join(ROOT, "windows", "installer", "qoder2apiSetup.cs"), encoding="utf-8") as fh:
            setup = fh.read()
        for needle in ("--wait-pid", "--launch-args", "--status-file", "CopyFileWithRetry", "SanitizeLaunchArgs", "WriteSilentStatus"):
            self.assertIn(needle, setup)

    def test_desktop_tray_webview_release_and_native_polish(self):
        with open(os.path.join(ROOT, "windows", "desktop", "qoder2api.cs"), encoding="utf-8") as fh:
            desk = fh.read()
        for needle in (
            "ReleaseWebViewForTray",
            "TrayWebViewReleaseDelayMs",
            "TrimProcessMemory",
            "SnapshotCurrentPanelUrl",
            "GetTargetPanelUrl",
            "DWMWA_CAPTION_COLOR",
            "core.Settings.IsZoomControlEnabled = false;",
            "core.Settings.IsPinchZoomEnabled = false;",
            "core.Settings.IsSwipeNavigationEnabled = false;",
            "core.Settings.AreBrowserAcceleratorKeysEnabled = allowDevTools;",
            "core.ContextMenuRequested += OnContextMenuRequested;",
            "NativeFeelInitScript",
        ):
            self.assertIn(needle, desk)


if __name__ == "__main__":
    unittest.main()
