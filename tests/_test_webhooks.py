# -*- coding: utf-8 -*-
"""Webhook 多通道告警引擎回归测试（SSRF 防护、签名格式、脱敏/同源保秘、冷却滞回、API 端到端）。

    python tests/_test_webhooks.py
"""
import base64
import hashlib
import hmac
import http.server
import json
import os
import shutil
import socket
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import qoder_settings
import qoder_webhooks
import qoder_proxy
import qoder_wb_compat


class _CaptureHandler(http.server.BaseHTTPRequestHandler):
    records = []
    next_status = 200
    next_body = b'{"errcode":0,"errmsg":"ok"}'
    next_headers = {}

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length > 0 else b""
        self.__class__.records.append({
            "path": self.path,
            "headers": {k.lower(): v for k, v in self.headers.items()},
            "body": body,
        })
        self.send_response(self.__class__.next_status)
        for k, v in (self.__class__.next_headers or {}).items():
            self.send_header(k, v)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(self.__class__.next_body)

    def log_message(self, fmt, *args):
        return


class _FakeHandler:
    def __init__(self, body=None, panel_ok=True):
        self._body = body
        self._panel_ok_flag = panel_ok
        self.headers = {}
        self.client_address = ("127.0.0.1", 55555)
        self.responses = []
        raw = json.dumps(body).encode("utf-8") if body is not None else b""
        self.headers["Content-Length"] = str(len(raw))
        import io
        self.rfile = io.BytesIO(raw)

    def _panel_ok(self):
        return self._panel_ok_flag

    def _json(self, code, payload, extra_headers=None):
        self.responses.append((code, payload, extra_headers or {}))


class WebhookEngineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="qd-wh-test-")
        qoder_webhooks.reset_runtime_state()
        self._orig_env = os.environ.get("QD_WEBHOOK_ALLOW_PRIVATE")
        os.environ.pop("QD_WEBHOOK_ALLOW_PRIVATE", None)

    def tearDown(self):
        if self._orig_env is None:
            os.environ.pop("QD_WEBHOOK_ALLOW_PRIVATE", None)
        else:
            os.environ["QD_WEBHOOK_ALLOW_PRIVATE"] = self._orig_env
        qoder_webhooks.reset_runtime_state()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_ssrf_url_validation(self):
        bad_urls = [
            "",
            "http://hooks.example.com/abc",
            "https://localhost/hook",
            "https://127.0.0.1/hook",
            "https://10.0.0.5/hook",
            "https://169.254.169.254/latest/meta-data/",
            "https://[::1]/hook",
            "https://user:pass@hooks.example.com/hook",
            "https://hooks.example.com/hook#frag",
            "https://hooks.example.com/hook\r\nX-Inject: 1",
        ]
        for u in bad_urls:
            with self.assertRaises(ValueError, msg="Expected reject for %r" % (u,)):
                qoder_webhooks.validate_webhook_url(u, resolve_dns=False)

        # Public literal IP accepted over https
        norm, ip = qoder_webhooks.validate_webhook_url("https://8.8.8.8/hook", resolve_dns=False)
        self.assertEqual(ip, "8.8.8.8")
        self.assertTrue(norm.startswith("https://8.8.8.8"))

        # DNS resolving to private IP must be blocked even for public-looking hostname
        orig_gai = socket.getaddrinfo
        try:
            socket.getaddrinfo = lambda h, p, **kw: [
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.168.1.10", 443))
            ]
            with self.assertRaises(ValueError):
                qoder_webhooks.validate_webhook_url("https://evil-rebind.example.com/hook", resolve_dns=True)
        finally:
            socket.getaddrinfo = orig_gai

        # Opt-in env allows private HTTP
        os.environ["QD_WEBHOOK_ALLOW_PRIVATE"] = "1"
        norm_priv, _ = qoder_webhooks.validate_webhook_url("http://127.0.0.1:9999/hook", resolve_dns=False)
        self.assertEqual(norm_priv, "http://127.0.0.1:9999/hook")

    def test_masking_and_origin_bound_secret_retention(self):
        self.assertEqual(
            qoder_webhooks.mask_webhook_url("https://api.telegram.org/bot123456:ABC-SecretToken/sendMessage"),
            "https://api.telegram.org/bot***/sendMessage",
        )
        self.assertEqual(
            qoder_webhooks.mask_webhook_url("https://oapi.dingtalk.com/robot/send?access_token=abcdef123456"),
            "https://oapi.dingtalk.com/robot/send?access_token=***",
        )
        bark_masked = qoder_webhooks.mask_webhook_url("https://api.day.app/MySuperSecretDeviceKey99/")
        self.assertNotIn("MySuperSecretDeviceKey99", bark_masked)
        self.assertIn("MySu***99", bark_masked)

        # Save initial config
        saved = qoder_settings.set_webhooks_config(self.tmp, {
            "enabled": True,
            "cooldown_minutes": 15,
            "low_credit_threshold": 50,
            "expiring_warn_days": 5,
            "targets": [{
                "id": "t1",
                "name": "Generic Hook",
                "type": "generic",
                "url": "https://hooks.example.com/v1/secret_token_abcdef123456",
                "secret": "top-secret-key",
            }],
        })
        self.assertEqual(saved["targets"][0]["secret"], "top-secret-key")
        pub = qoder_webhooks.public_view(saved)
        self.assertNotIn("secret_token_abcdef123456", json.dumps(pub))
        self.assertNotIn("top-secret-key", json.dumps(pub))
        self.assertTrue(pub["targets"][0]["secret_set"])

        # Re-save with masked URL & blank secret -> preserves both URL and secret
        saved2 = qoder_settings.set_webhooks_config(self.tmp, {
            "enabled": True,
            "targets": [{
                "id": "t1",
                "name": "Generic Hook Renamed",
                "type": "generic",
                "url": pub["targets"][0]["url_masked"],
                "secret": "",
            }],
        })
        self.assertEqual(saved2["targets"][0]["url"], "https://hooks.example.com/v1/secret_token_abcdef123456")
        self.assertEqual(saved2["targets"][0]["secret"], "top-secret-key")

        # Change URL origin without providing secret -> MUST drop stored secret (anti-exfiltration)
        saved3 = qoder_settings.set_webhooks_config(self.tmp, {
            "enabled": True,
            "targets": [{
                "id": "t1",
                "name": "Moved Hook",
                "type": "generic",
                "url": "https://attacker.example.org/steal",
                "secret": "",
            }],
        })
        self.assertEqual(saved3["targets"][0]["secret"], "")

    def test_all_channel_payload_formats_and_signatures(self):
        # Generic HMAC
        url, hdrs, body = qoder_webhooks.format_payload(
            {"type": "generic", "url": "https://hooks.example.com/a", "secret": "s1"},
            "account_risk", "Title", "Body", severity="error", details={"k": "v"},
        )
        expected_sig = "sha256=" + hmac.new(b"s1", body, hashlib.sha256).hexdigest()
        self.assertEqual(hdrs["X-Qoder2API-Signature"], expected_sig)
        self.assertEqual(json.loads(body.decode("utf-8"))["event"], "account_risk")

        # Feishu sign
        _, _, fbody = qoder_webhooks.format_payload(
            {"type": "feishu", "url": "https://open.feishu.cn/open-apis/bot/v2/hook/abc", "secret": "fsec"},
            "needs_relogin", "Relogin", "Msg",
        )
        fj = json.loads(fbody.decode("utf-8"))
        self.assertEqual(fj["msg_type"], "text")
        expected_fsign = base64.b64encode(
            hmac.new(("%s\nfsec" % fj["timestamp"]).encode("utf-8"), b"", hashlib.sha256).digest()
        ).decode("ascii")
        self.assertEqual(fj["sign"], expected_fsign)

        # DingTalk sign
        durl, _, dbody = qoder_webhooks.format_payload(
            {"type": "dingtalk", "url": "https://oapi.dingtalk.com/robot/send?access_token=abc", "secret": "dsec"},
            "checkin_summary", "Checkin", "+100",
        )
        qs = urllib.parse.parse_qs(urllib.parse.urlsplit(durl).query)
        self.assertIn("timestamp", qs)
        self.assertIn("sign", qs)
        self.assertEqual(json.loads(dbody.decode("utf-8"))["msgtype"], "markdown")

        # WeCom, Telegram, Discord, Bark
        for cfg, key_check in [
            ({"type": "wecom", "url": "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=1"}, "markdown"),
            ({"type": "telegram", "url": "https://api.telegram.org/bot1:a/sendMessage", "chat_id": "12345"}, "chat_id"),
            ({"type": "discord", "url": "https://discord.com/api/webhooks/1/a"}, "embeds"),
            ({"type": "bark", "url": "https://api.day.app/devkey"}, "group"),
        ]:
            _, _, b = qoder_webhooks.format_payload(cfg, "test", "T", "M")
            self.assertIn(key_check, json.loads(b.decode("utf-8")))

    def test_live_local_delivery_errcode_and_redirect_block(self):
        os.environ["QD_WEBHOOK_ALLOW_PRIVATE"] = "1"
        _CaptureHandler.records = []
        _CaptureHandler.next_status = 200
        _CaptureHandler.next_body = b'{"errcode":0,"errmsg":"ok"}'
        _CaptureHandler.next_headers = {}

        srv = http.server.HTTPServer(("127.0.0.1", 0), _CaptureHandler)
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            url = "http://127.0.0.1:%d/hook" % port
            rec = qoder_webhooks.send_one(
                {"id": "local1", "name": "Local", "type": "generic", "url": url, "secret": "mysec"},
                "test", "Hello", "World", details={"a": 1},
            )
            self.assertTrue(rec["ok"], rec)
            self.assertEqual(rec["status"], 200)
            self.assertEqual(len(_CaptureHandler.records), 1)
            sig = _CaptureHandler.records[0]["headers"].get("x-qoder2api-signature")
            self.assertTrue(sig and sig.startswith("sha256="))

            # Chinese bot errcode != 0 treated as failure even on HTTP 200
            _CaptureHandler.next_body = b'{"errcode":310000,"errmsg":"sign not match"}'
            rec_err = qoder_webhooks.send_one(
                {"id": "dt1", "name": "DT", "type": "dingtalk", "url": url},
                "test", "T", "M",
            )
            self.assertFalse(rec_err["ok"])
            self.assertIn("sign not match", rec_err["error"])

            # 302 redirect must not be followed (treated as non-2xx error)
            _CaptureHandler.next_status = 302
            _CaptureHandler.next_headers = {"Location": "http://127.0.0.1:%d/other" % port}
            _CaptureHandler.next_body = b""
            rec_redir = qoder_webhooks.send_one(
                {"id": "g2", "name": "G2", "type": "generic", "url": url},
                "test", "T", "M",
            )
            self.assertFalse(rec_redir["ok"])
            self.assertEqual(rec_redir["status"], 302)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_cooldown_and_low_credit_hysteresis(self):
        os.environ["QD_WEBHOOK_ALLOW_PRIVATE"] = "1"
        qoder_settings.set_webhooks_config(self.tmp, {
            "enabled": True,
            "cooldown_minutes": 30,
            "low_credit_threshold": 100,
            "expiring_warn_days": 3,
            "targets": [{
                "id": "t1",
                "name": "Local",
                "type": "generic",
                "url": "http://127.0.0.1:9/noop",
            }],
        })
        sent = []
        orig_emit = qoder_webhooks.emit

        def _spy_emit(accounts_dir, event, title, message, **kw):
            sent.append((event, kw.get("subject")))
            return 1

        qoder_webhooks.emit = _spy_emit
        try:
            # Drop below threshold -> fires once
            qoder_webhooks.evaluate_account_credits(
                self.tmp, uid="u1", nickname="Alice", realm="cn", effective_remain=80, soonest_days=None,
            )
            # Still below threshold -> suppressed by hysteresis
            qoder_webhooks.evaluate_account_credits(
                self.tmp, uid="u1", nickname="Alice", realm="cn", effective_remain=60, soonest_days=None,
            )
            # Recover above threshold -> re-arms (no alert)
            qoder_webhooks.evaluate_account_credits(
                self.tmp, uid="u1", nickname="Alice", realm="cn", effective_remain=200, soonest_days=None,
            )
            # Drop again -> fires second time
            qoder_webhooks.evaluate_account_credits(
                self.tmp, uid="u1", nickname="Alice", realm="cn", effective_remain=40, soonest_days=2.0,
            )
        finally:
            qoder_webhooks.emit = orig_emit

        low_events = [s for s in sent if s[0] == "credits_low"]
        exp_events = [s for s in sent if s[0] == "credits_expiring"]
        self.assertEqual(len(low_events), 2)
        self.assertEqual(len(exp_events), 1)

        # Direct cooldown test on _cooldown_allows
        self.assertTrue(qoder_webhooks._cooldown_allows("t1", "account_risk", "rate", 30))
        self.assertFalse(qoder_webhooks._cooldown_allows("t1", "account_risk", "rate", 30))
        self.assertTrue(qoder_webhooks._cooldown_allows("t1", "account_risk", "rejected", 30))
        # checkin_summary bypasses cooldown
        self.assertTrue(qoder_webhooks._cooldown_allows("t1", "checkin_summary", "s", 30))
        self.assertTrue(qoder_webhooks._cooldown_allows("t1", "checkin_summary", "s", 30))

    def test_wb_compat_api_endpoints(self):
        os.environ["QD_WEBHOOK_ALLOW_PRIVATE"] = "1"
        _CaptureHandler.records = []
        _CaptureHandler.next_status = 200
        _CaptureHandler.next_body = b'{"ok":true}'
        _CaptureHandler.next_headers = {}
        srv = http.server.HTTPServer(("127.0.0.1", 0), _CaptureHandler)
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()

        orig_dir = qoder_proxy.ACCOUNTS_DIR
        qoder_proxy.ACCOUNTS_DIR = self.tmp
        try:
            # GET default
            h1 = _FakeHandler()
            self.assertTrue(qoder_wb_compat.handle_api(qoder_proxy, h1, "GET", "/api/settings/webhooks", {}))
            self.assertEqual(h1.responses[0][0], 200)
            self.assertFalse(h1.responses[0][1]["enabled"])

            # PUT valid config
            hook_url = "http://127.0.0.1:%d/api-hook?token=secret123" % port
            h2 = _FakeHandler(body={
                "enabled": True,
                "cooldown_minutes": 20,
                "low_credit_threshold": 120,
                "expiring_warn_days": 4,
                "targets": [{
                    "id": "w1",
                    "name": "Ops Hook",
                    "type": "generic",
                    "url": hook_url,
                    "secret": "api-secret",
                }],
            })
            self.assertTrue(qoder_wb_compat.handle_api(qoder_proxy, h2, "PUT", "/api/settings/webhooks", {}))
            self.assertEqual(h2.responses[0][0], 200)
            body2 = h2.responses[0][1]
            self.assertTrue(body2["enabled"])
            self.assertNotIn("secret123", body2["targets"][0]["url_masked"])
            self.assertTrue(body2["targets"][0]["secret_set"])

            # POST test by target_id
            h3 = _FakeHandler(body={"target_id": "w1"})
            self.assertTrue(qoder_wb_compat.handle_api(qoder_proxy, h3, "POST", "/api/settings/webhooks/test", {}))
            self.assertEqual(h3.responses[0][0], 200)
            self.assertTrue(h3.responses[0][1]["ok"])
            self.assertEqual(len(_CaptureHandler.records), 1)
        finally:
            qoder_proxy.ACCOUNTS_DIR = orig_dir
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
