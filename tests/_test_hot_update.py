# -*- coding: utf-8 -*-
"""Regression tests for Web Console One-Click Hot Update (tarball + security gates)."""
import io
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


class TestHotUpdate(unittest.TestCase):
    def test_parse_release_payload_extracts_tarball_checksums_and_notes(self):
        payload = {
            "tag_name": "v1.1.0",
            "html_url": "https://github.com/winter-maple/qoder2api/releases/tag/v1.1.0",
            "body": "## Highlights\n- Web console hot update",
            "assets": [
                {
                    "name": "qoder2api-v1.1.0-portable.zip",
                    "browser_download_url": "https://github.com/winter-maple/qoder2api/releases/download/v1.1.0/qoder2api-v1.1.0-portable.zip",
                },
                {
                    "name": "qoder2api-v1.1.0-update.tar.gz",
                    "browser_download_url": "https://github.com/winter-maple/qoder2api/releases/download/v1.1.0/qoder2api-v1.1.0-update.tar.gz",
                },
                {
                    "name": "SHA256SUMS.txt",
                    "browser_download_url": "https://github.com/winter-maple/qoder2api/releases/download/v1.1.0/SHA256SUMS.txt",
                },
            ],
        }
        rel = qoder_updater._parse_release_payload(payload)
        self.assertEqual(rel["version"], "1.1.0")
        self.assertEqual(rel["tarball_name"], "qoder2api-v1.1.0-update.tar.gz")
        self.assertTrue(rel["tarball"].endswith("/qoder2api-v1.1.0-update.tar.gz"))
        self.assertTrue(rel["checksums_url"].endswith("/SHA256SUMS.txt"))
        self.assertIn("Web console hot update", rel["release_notes"])
        self.assertNotIn(".exe", qoder_updater.COPY_SUFFIXES)

    def test_detect_install_mode_variants(self):
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.object(qoder_updater, "_in_container", return_value=True):
                self.assertEqual(qoder_updater.detect_install_mode(td), "docker")
            with mock.patch.object(qoder_updater, "_in_container", return_value=False):
                self.assertEqual(qoder_updater.detect_install_mode(td), "source")

    def test_wb_compat_system_update_security_gates_and_persisted_done(self):
        with tempfile.TemporaryDirectory() as td:
            import qoder_proxy as px
            status_file = os.path.join(td, "update-status.json")
            qoder_updater.write_persisted_status(status_file, {
                "ok": None, "running": True, "step": "restarting",
                "mode": "source", "from": "1.0.15", "to": px.VERSION,
                "version": px.VERSION, "started_at": 1700000000, "restarting": True,
                "error": "", "logs": ["Scheduling gateway restart"],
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


if __name__ == "__main__":
    unittest.main()
