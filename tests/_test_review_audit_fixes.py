# -*- coding: utf-8 -*-
"""Comprehensive review audit regression suite (High 1-3, Medium 4-8, Low 9-11).

    python tests/_test_review_audit_fixes.py
"""
import http.client
import io
import json
import os
import re
import socket
import sys
import tempfile
import threading
import time
import types
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _suite_head import *  # noqa: F401,F403

P, A = bootstrap()
import qoder_cache as QC
import qoder_machine_identity as MI
import qoder_net_policy as NP
import qoder_session_cache as SC
import qoder_settings as S
import qoder_updater as U
import qoder_wb_admin as WBA
import qoder_wb_compat as WB
import qoder_wb_telemetry as WBT

declare_suite(__file__, [
    "qoder_proxy.py",
    "qoder_wb_compat.py",
    "qoder_wb_admin.py",
    "qoder_wb_accounts.py",
    "qoder_wb_telemetry.py",
    "qoder_cache.py",
    "qoder_updater.py",
    "qoder_session_cache.py",
    "qoder_settings.py",
    "qoder_admin_routes.py",
    "qoder_inference_routes.py",
    "qoder_machine_identity.py",
    "qoder_net_policy.py",
    "allow-firewall.bat",
    ".github/workflows/tests.yml",
    ".github/workflows/release.yml",
    ".github/workflows/docker-publish.yml",
])


# ===================================================================== 1) HTTP/1.1 Keep-Alive unread body & _detail_error
print("[1] HTTP/1.1 Keep-Alive unread body framing on /api/* early rejections")


class _SilentHandler(P.Handler):
    def log_message(self, *args):
        pass


with tempfile.TemporaryDirectory(prefix="audit-http-") as _tmp:
    S.set_panel_password(_tmp, "StrongAuditPass!2026")
    _panel = S.PanelSessions(_tmp)
    _panel_tok = _panel.create(S.panel_password_binding(_tmp))
    _pool = A.AccountPool(_tmp, log=lambda *a, **k: None)
    with mock.patch.object(P, "ACCOUNTS_DIR", _tmp), \
         mock.patch.object(P, "PANEL", _panel), \
         mock.patch.object(P, "POOL", _pool):
        _srv = P.ThreadingHTTPServer(("127.0.0.1", 0), _SilentHandler)
        _th = threading.Thread(target=_srv.serve_forever, daemon=True)
        _th.start()
        try:
            # 1a. Unauthenticated POST /api/keys with body -> 401 + Connection: close
            _c = http.client.HTTPConnection("127.0.0.1", _srv.server_port, timeout=10)
            _c.request("POST", "/api/keys", b'{"name":"demo"}',
                       {"Content-Type": "application/json"})
            _r = _c.getresponse()
            _r.read()
            check("H1a unauthenticated POST /api/keys closes connection cleanly",
                  _r.status == 401 and (_r.getheader("Connection") or "").lower() == "close",
                  (_r.status, _r.getheader("Connection")))
            _c.close()

            # 1b. Authenticated POST to unknown /api/ endpoint with body -> 404 + Connection: close
            _c = http.client.HTTPConnection("127.0.0.1", _srv.server_port, timeout=10)
            _c.request("POST", "/api/nonexistent-endpoint", b'{"x":1}',
                       {"Content-Type": "application/json", "X-Panel-Token": _panel_tok})
            _r = _c.getresponse()
            _r.read()
            check("H1b unknown POST /api/* closes connection cleanly",
                  _r.status == 404 and (_r.getheader("Connection") or "").lower() == "close",
                  (_r.status, _r.getheader("Connection")))
            _c.close()

            # 1c. Non-direct-loopback (forwarded) POST /api/accounts/import-desktop -> 403 + Connection: close
            _c = http.client.HTTPConnection("127.0.0.1", _srv.server_port, timeout=10)
            _c.request("POST", "/api/accounts/import-desktop", b'{"all":true}',
                       {"Content-Type": "application/json",
                        "X-Panel-Token": _panel_tok,
                        "X-Forwarded-For": "203.0.113.5"})
            _r = _c.getresponse()
            _r.read()
            check("H1c forwarded POST /api/accounts/import-desktop closes connection cleanly",
                  _r.status == 403 and (_r.getheader("Connection") or "").lower() == "close",
                  (_r.status, _r.getheader("Connection")))
            _c.close()

            # 1d. Rate-limited POST /api/settings/webhooks/test -> 429 + Retry-After + Connection: close
            with WBA._WEBHOOK_TEST_RATE_LOCK:
                _orig_hits = dict(WBA._WEBHOOK_TEST_RATE_HITS)
                WBA._WEBHOOK_TEST_RATE_HITS["127.0.0.1"] = [time.monotonic()] * WBA._WEBHOOK_TEST_MAX_PER_MIN
            try:
                _c = http.client.HTTPConnection("127.0.0.1", _srv.server_port, timeout=10)
                _c.request("POST", "/api/settings/webhooks/test", b'{"target_id":"x"}',
                           {"Content-Type": "application/json", "X-Panel-Token": _panel_tok})
                _r = _c.getresponse()
                _r.read()
                check("H1d rate-limited POST /api/settings/webhooks/test returns 429 + Retry-After + Connection: close",
                      _r.status == 429 and bool(_r.getheader("Retry-After"))
                      and (_r.getheader("Connection") or "").lower() == "close",
                      (_r.status, _r.getheader("Retry-After"), _r.getheader("Connection")))
                _c.close()
            finally:
                with WBA._WEBHOOK_TEST_RATE_LOCK:
                    WBA._WEBHOOK_TEST_RATE_HITS.clear()
                    WBA._WEBHOOK_TEST_RATE_HITS.update(_orig_hits)

            # 1e. GET /api/accounts/export includes security headers
            _c = http.client.HTTPConnection("127.0.0.1", _srv.server_port, timeout=10)
            _c.request("GET", "/api/accounts/export", headers={"X-Panel-Token": _panel_tok})
            _r = _c.getresponse()
            _r.read()
            check("L9c GET /api/accounts/export sends nosniff, DENY and no-store headers",
                  _r.status == 200
                  and (_r.getheader("X-Content-Type-Options") or "").lower() == "nosniff"
                  and (_r.getheader("X-Frame-Options") or "").upper() == "DENY"
                  and (_r.getheader("Cache-Control") or "").lower() == "no-store",
                  (_r.status, _r.getheader("X-Content-Type-Options"),
                   _r.getheader("X-Frame-Options"), _r.getheader("Cache-Control")))
            _c.close()
        finally:
            _srv.shutdown()
            _srv.server_close()
            _th.join(3)


# ===================================================================== 2) usage-summary.json revision race, interval=0 & forced-exit hook
print("[2] usage-summary.json revision dirty tracking, interval=0 & on_exit hook")

with tempfile.TemporaryDirectory(prefix="audit-usage-") as _tmp:
    _orig = (
        P.USAGE_DIR, P.USAGE_LOG, P.USAGE_SUMMARY,
        P._USAGE_SUMMARY_LAST_FLUSH, P._USAGE_SUMMARY_FLUSH_INTERVAL,
        P._USAGE_SUMMARY_DIRTY, P._USAGE_SUMMARY_REV, P._USAGE_SUMMARY_FLUSHED_REV,
    )
    P.USAGE_DIR = _tmp
    P.USAGE_LOG = os.path.join(_tmp, "usage.jsonl")
    P.USAGE_SUMMARY = os.path.join(_tmp, "usage-summary.json")
    try:
        # 2a. Stale snapshot write does NOT clear dirty flag when a newer revision exists
        with P._lock:
            P._usage.clear()
            P._usage.update(P._empty_stats())
            P._USAGE_SUMMARY_FLUSH_INTERVAL = 1.0
            P._USAGE_SUMMARY_LAST_FLUSH = 0.0
            P._USAGE_SUMMARY_REV = 10
            P._USAGE_SUMMARY_FLUSHED_REV = 0
            P._USAGE_SUMMARY_DIRTY = True
            _stale_snap = dict(P._usage, requests=10)
            # Simulate concurrent update bumping rev to 11 before rev 10 hits disk
            P._usage["requests"] = 11
            P._USAGE_SUMMARY_REV = 11
        P._persist_usage({"at": time.time(), "model": "auto"}, _stale_snap, "test", summary_rev=10)
        check("H2a stale rev=10 flush keeps _USAGE_SUMMARY_DIRTY=True when rev=11 is pending",
              P._USAGE_SUMMARY_DIRTY is True and P._USAGE_SUMMARY_FLUSHED_REV == 10,
              (P._USAGE_SUMMARY_DIRTY, P._USAGE_SUMMARY_FLUSHED_REV, P._USAGE_SUMMARY_REV))

        # 2b. Even older snapshot (rev=9 < flushed_rev=10) does NOT overwrite rev=10 on disk
        with P._lock:
            P._USAGE_SUMMARY_LAST_FLUSH = 0.0
        _even_older = dict(P._usage, requests=9)
        P._persist_usage({"at": time.time(), "model": "auto"}, _even_older, "test", summary_rev=9)
        _on_disk = json.loads(open(P.USAGE_SUMMARY, encoding="utf-8").read())
        check("H2b older rev=9 snapshot never overwrites already-flushed rev=10",
              _on_disk.get("requests") == 10, _on_disk)

        # 2c. flush_usage_summary(force=False) flushes remaining rev=11 even when interval=0
        P._USAGE_SUMMARY_FLUSH_INTERVAL = 0.0
        _did_flush = P.flush_usage_summary(force=False)
        _on_disk2 = json.loads(open(P.USAGE_SUMMARY, encoding="utf-8").read())
        check("H2c flush_usage_summary(force=False) flushes pending rev=11 even when interval=0",
              _did_flush is True and _on_disk2.get("requests") == 11 and P._USAGE_SUMMARY_DIRTY is False,
              (_did_flush, _on_disk2.get("requests"), P._USAGE_SUMMARY_DIRTY))
    finally:
        (
            P.USAGE_DIR, P.USAGE_LOG, P.USAGE_SUMMARY,
            P._USAGE_SUMMARY_LAST_FLUSH, P._USAGE_SUMMARY_FLUSH_INTERVAL,
            P._USAGE_SUMMARY_DIRTY, P._USAGE_SUMMARY_REV, P._USAGE_SUMMARY_FLUSHED_REV,
        ) = _orig

# 2d. schedule_restart invokes on_exit before os._exit(0)
_exit_seq = []
_done_ev = threading.Event()


def _fake_os_exit(code):
    _exit_seq.append(("exit", code))
    _done_ev.set()


with mock.patch.object(U.time, "sleep", lambda _s: None), \
     mock.patch.object(U.subprocess, "Popen", lambda *a, **k: _exit_seq.append(("popen", True))), \
     mock.patch.object(U.os, "_exit", _fake_os_exit):
    _ok_rs = U.schedule_restart(
        ["qoder_proxy.py", "--port", "8790"],
        delay=0.0,
        on_exit=lambda: _exit_seq.append(("on_exit", True)),
    )
    _done_ev.wait(3.0)
check("H2d schedule_restart invokes on_exit after Popen and before os._exit(0)",
      _ok_rs is True and _exit_seq == [("popen", True), ("on_exit", True), ("exit", 0)],
      _exit_seq)


# ===================================================================== 3) POST /api/logs/clear removes rotated archives, summary & report cache
print("[3] POST /api/logs/clear removes rotated usage archives, usage-summary.json & report cache")

with tempfile.TemporaryDirectory(prefix="audit-clear-") as _tmp:
    _active = os.path.join(_tmp, "usage.jsonl")
    _arch1 = os.path.join(_tmp, "usage.20260101-000000.jsonl")
    _summary = os.path.join(_tmp, "usage-summary.json")
    open(_active, "w", encoding="utf-8").write(json.dumps({"at": time.time(), "model": "auto", "total_tokens": 10}) + "\n")
    open(_arch1, "w", encoding="utf-8").write(json.dumps({"at": time.time() - 60, "model": "auto", "total_tokens": 20}) + "\n")
    open(_summary, "w", encoding="utf-8").write('{"requests": 2}')

    _rcache = QC.JsonResultCache()
    _rcache.get("k1", lambda: {"ok": True}, ttl=60.0)
    _px_stub = types.SimpleNamespace(
        USAGE_DIR=_tmp,
        USAGE_LOG=_active,
        USAGE_SUMMARY=_summary,
        CURRENT_REALM="cn",
        _USAGE_IO_LOCK=threading.Lock(),
        _lock=threading.Lock(),
        _usage={"requests": 2},
        _empty_stats=lambda: {"requests": 0},
        _USAGE_SUMMARY_REV=5,
        _USAGE_SUMMARY_FLUSHED_REV=2,
        _USAGE_SUMMARY_DIRTY=True,
        _USAGE_REPORT_CACHE=_rcache,
        _same_origin_request_ok=lambda hdrs: True,
        qoder_pricing=P.qoder_pricing,
        qoder_catalog=P.qoder_catalog,
    )

    class _ClearHandler:
        headers = {}
        command = "POST"
        close_connection = False

        def _panel_ok(self):
            return True

        def _json(self, code, data, extra_headers=None):
            self.status = code
            self.payload = data

    _rows_before = WBT._load_usage_rows(_px_stub)
    _ch = _ClearHandler()
    WB.handle_api(_px_stub, _ch, "POST", "/api/logs/clear", {})
    _rows_after = WBT._load_usage_rows(_px_stub)
    check("H3 POST /api/logs/clear removes archives, summary, report cache and yields 0 rows",
          len(_rows_before) == 2
          and _ch.status == 200
          and not os.path.exists(_arch1)
          and not os.path.exists(_summary)
          and os.path.getsize(_active) == 0
          and len(_rows_after) == 0
          and _rcache.status()["entries"] == 0
          and _px_stub._USAGE_SUMMARY_DIRTY is False,
          (len(_rows_before), len(_rows_after), os.path.exists(_arch1),
           os.path.exists(_summary), _rcache.status()))


# ===================================================================== 4) Responses flavor queue notice & session_trace
print("[4] Responses visible queue notice & session_trace parity")

_emitted = []


class _FakeNoticeHandler:
    _chunked = True
    _queue_notice = P.Handler._queue_notice
    _wait_for_upstream_retry = P.Handler._wait_for_upstream_retry

    def _sse_write(self, data):
        _emitted.append(data)


_fh = _FakeNoticeHandler()
with mock.patch.object(P.time, "sleep", lambda _s: None):
    _ok_w = _fh._wait_for_upstream_retry(0.0, info={"queued": True, "waited_seconds": 1}, flavor="responses")
_joined = b"".join(_emitted).decode("utf-8", "replace")
check("M4 _wait_for_upstream_retry(flavor='responses') emits response.qoder_queue event",
      _ok_w is True and "event: response.qoder_queue" in _joined,
      _joined[:200])

_inf_src = open(os.path.join(ROOT, "qoder_inference_routes.py"), encoding="utf-8").read()
check("M4b Responses queue disconnect record_error includes session_trace=usage_ctx",
      'client disconnected while waiting in queue' in _inf_src
      and "session_trace=usage_ctx" in _inf_src.split('client disconnected while waiting in queue', 1)[1].split("return", 1)[0])


# ===================================================================== 5) Updater ctypes HANDLE signature, locking & local_vm_status copy
print("[5] Updater HANDLE typing/locking & local_vm_status defensive copy")

check("M5a _RESTART_TRAMPOLINE declares Win32 OpenProcess restype=wintypes.HANDLE & argtypes",
      "k32.OpenProcess.restype = wintypes.HANDLE" in U._RESTART_TRAMPOLINE
      and "k32.WaitForSingleObject.argtypes" in U._RESTART_TRAMPOLINE
      and "k32.CloseHandle.argtypes" in U._RESTART_TRAMPOLINE)

with U._LOCK:
    _orig_proc = U._STATE.get("installer_proc")
    U._STATE["installer_proc"] = "sentinel-proc"
try:
    check("M5b qoder_updater.installer_proc() and clear_installer_proc() work under _LOCK",
          U.installer_proc() == "sentinel-proc"
          and (U.clear_installer_proc() is None)
          and U.installer_proc() is None)
finally:
    with U._LOCK:
        U._STATE["installer_proc"] = _orig_proc

with mock.patch.object(MI, "run_runtime_info", return_value={}), \
     mock.patch.object(MI, "runtime_info_exe", return_value=""):
    _vm1 = MI.local_vm_status("cn", force=True)
    _vm1["injected_key"] = "mutated"
    _vm2 = MI.local_vm_status("cn", force=False)
check("M5c local_vm_status returns defensive copy (caller mutation does not pollute cache)",
      "injected_key" not in _vm2, _vm2)


# ===================================================================== 6) RedisClient connection pool & stale reconnect
print("[6] RedisClient connection pooling & stale-socket recovery")

_accept_count = [0]
_drop_after_first = [False]
_srv_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
_srv_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
_srv_sock.bind(("127.0.0.1", 0))
_srv_port = _srv_sock.getsockname()[1]
_srv_sock.listen(8)
_srv_stop = threading.Event()


def _mock_redis_loop():
    _srv_sock.settimeout(0.2)
    while not _srv_stop.is_set():
        try:
            conn, _ = _srv_sock.accept()
        except socket.timeout:
            continue
        except OSError:
            break
        _accept_count[0] += 1
        conn.settimeout(2.0)
        try:
            f = conn.makefile("rb")
            while True:
                line = f.readline()
                if not line:
                    break
                if line.startswith(b"*"):
                    argc = int(line[1:].strip())
                    for _ in range(argc):
                        blen = int(f.readline()[1:].strip())
                        f.read(blen + 2)
                    conn.sendall(b"+PONG\r\n")
                    if _drop_after_first[0]:
                        _drop_after_first[0] = False
                        break
        except Exception:
            pass
        finally:
            try:
                conn.close()
            except Exception:
                pass


_rth = threading.Thread(target=_mock_redis_loop, daemon=True)
_rth.start()
try:
    _rc = SC.RedisClient("redis://127.0.0.1:%d/0" % _srv_port, timeout=2.0, max_idle=4)
    _p1 = _rc.execute("PING")
    _p2 = _rc.execute("PING")
    check("M6a RedisClient reuses pooled TCP connection across requests",
          _p1 == "PONG" and _p2 == "PONG" and _accept_count[0] == 1,
          (_p1, _p2, _accept_count[0]))
    # Trigger server-side close after next response, then verify automatic stale-socket retry
    _drop_after_first[0] = True
    _p3 = _rc.execute("PING")
    time.sleep(0.05)  # let server close the idle socket
    _p4 = _rc.execute("PING")
    _rc.close()
    check("M6b RedisClient transparently reconnects when pooled socket is closed by server",
          _p3 == "PONG" and _p4 == "PONG" and _accept_count[0] == 2,
          (_p3, _p4, _accept_count[0]))
finally:
    _srv_stop.set()
    _srv_sock.close()
    _rth.join(3)


# ===================================================================== 7) Atomic pre-validation on /settings/save & /api/qoder/settings
print("[7] Validate-before-write on /settings/save and /api/qoder/settings")

with tempfile.TemporaryDirectory(prefix="audit-cfg-") as _tmp:
    S.set_panel_password(_tmp, "StrongAuditPass!2026")
    _panel = S.PanelSessions(_tmp)
    _panel_tok = _panel.create(S.panel_password_binding(_tmp))
    _pool = A.AccountPool(_tmp, log=lambda *a, **k: None)
    with mock.patch.object(P, "ACCOUNTS_DIR", _tmp), \
         mock.patch.object(P, "PANEL", _panel), \
         mock.patch.object(P, "POOL", _pool):
        _srv = P.ThreadingHTTPServer(("127.0.0.1", 0), _SilentHandler)
        _th = threading.Thread(target=_srv.serve_forever, daemon=True)
        _th.start()
        try:
            # 7a. /settings/save with valid banned_models + invalid limits -> 400 and banned_models NOT persisted
            _c = http.client.HTTPConnection("127.0.0.1", _srv.server_port, timeout=10)
            _bad_payload = json.dumps({
                "banned_models": ["gpt-4*"],
                "limits": {"unknown_limit_key": {"global": 100}},
            }).encode("utf-8")
            _c.request("POST", "/settings/save", _bad_payload,
                       {"Content-Type": "application/json", "X-Panel-Token": _panel_tok})
            _r = _c.getresponse()
            _r.read()
            _c.close()
            check("M7a /settings/save rejects invalid limits without partially writing banned_models",
                  _r.status == 400 and S.banned_models(_tmp) == [],
                  (_r.status, S.banned_models(_tmp)))

            # 7b. /api/qoder/settings with valid identity_guard + invalid team_max_concurrency -> 400 & no write
            _c = http.client.HTTPConnection("127.0.0.1", _srv.server_port, timeout=10)
            _bad_wb = json.dumps({
                "identity_guard": True,
                "team_max_concurrency": 999,
            }).encode("utf-8")
            _c.request("POST", "/api/qoder/settings", _bad_wb,
                       {"Content-Type": "application/json", "X-Panel-Token": _panel_tok})
            _r = _c.getresponse()
            _r.read()
            _c.close()
            check("M7b /api/qoder/settings rejects invalid team_max_concurrency without writing identity_guard",
                  _r.status == 400 and S.identity_guard(_tmp) is False,
                  (_r.status, S.identity_guard(_tmp)))
        finally:
            _srv.shutdown()
            _srv.server_close()
            _th.join(3)


# ===================================================================== 8) Low edge cases: loopback trailing dot, case-insensitive plan_update, firewall script
print("[8] Trailing-dot loopback, case-insensitive protected dirs & firewall script")

check("L9a is_loopback_host handles trailing dot ('localhost.')",
      NP.is_loopback_host("localhost.") is True and NP.is_loopback_host("LOCALHOST.") is True)

with tempfile.TemporaryDirectory(prefix="audit-upd-") as _tmp:
    os.makedirs(os.path.join(_tmp, "Accounts"), exist_ok=True)
    os.makedirs(os.path.join(_tmp, "Logs"), exist_ok=True)
    open(os.path.join(_tmp, "Accounts", "secret.json"), "w", encoding="utf-8").write("{}")
    open(os.path.join(_tmp, "Logs", "app.json"), "w", encoding="utf-8").write("{}")
    open(os.path.join(_tmp, "qoder_proxy.py"), "w", encoding="utf-8").write("# ok\n")
    _planned = U.plan_update(_tmp)
    check("L9b plan_update skips protected top-level dirs case-insensitively",
          _planned == ["qoder_proxy.py"], _planned)

_fw_src = open(os.path.join(ROOT, "allow-firewall.bat"), encoding="utf-8").read()
check("M8 allow-firewall.bat restricts rule to profile=private and checks existing rule idempotently",
      "profile=private" in _fw_src and "show rule name=" in _fw_src and all(ord(c) < 128 for c in _fw_src))


# ===================================================================== 9) POST /api/keys/<id>/reset-usage real per-key watermark
print("[9] POST /api/keys/<id>/reset-usage non-destructive per-key usage watermark")

with tempfile.TemporaryDirectory(prefix="audit-reset-usage-") as _tmp:
    S.set_panel_password(_tmp, "StrongAuditPass!2026")
    S.set_api_keys(_tmp, [
        {"id": "k_alpha", "name": "Alpha", "key": "qd-alpha-secret-1111", "enabled": True},
        {"id": "k_beta", "name": "Beta", "key": "qd-beta-secret-2222", "enabled": True},
    ])
    _now = time.time()
    _usage_path = os.path.join(_tmp, "usage.jsonl")
    with open(_usage_path, "w", encoding="utf-8") as _fh:
        _fh.write(json.dumps({"at": _now - 60, "model": "auto", "total_tokens": 500, "credit": 1.5, "key_id": "k_alpha"}) + "\n")
        _fh.write(json.dumps({"at": _now - 30, "model": "auto", "total_tokens": 300, "credit": 0.5, "key_id": "k_beta"}) + "\n")
    _panel = S.PanelSessions(_tmp)
    _panel_tok = _panel.create(S.panel_password_binding(_tmp))
    _pool = A.AccountPool(_tmp, log=lambda *a, **k: None)
    with mock.patch.object(P, "ACCOUNTS_DIR", _tmp), \
         mock.patch.object(P, "USAGE_DIR", _tmp), \
         mock.patch.object(P, "USAGE_LOG", _usage_path), \
         mock.patch.object(P, "PANEL", _panel), \
         mock.patch.object(P, "POOL", _pool):
        _srv = P.ThreadingHTTPServer(("127.0.0.1", 0), _SilentHandler)
        _th = threading.Thread(target=_srv.serve_forever, daemon=True)
        _th.start()
        try:
            # Verify initial usage counts
            _c = http.client.HTTPConnection("127.0.0.1", _srv.server_port, timeout=10)
            _c.request("GET", "/api/keys", headers={"X-Panel-Token": _panel_tok})
            _r = _c.getresponse()
            _before = {x["raw_id"]: x for x in json.loads(_r.read().decode("utf-8"))}
            _c.close()

            # Reset k_alpha usage
            _c = http.client.HTTPConnection("127.0.0.1", _srv.server_port, timeout=10)
            _c.request("POST", "/api/keys/k_alpha/reset-usage", b"{}",
                       {"Content-Type": "application/json", "X-Panel-Token": _panel_tok})
            _r = _c.getresponse()
            _reset_resp = json.loads(_r.read().decode("utf-8"))
            _c.close()

            # Check k_alpha is zeroed while k_beta & usage.jsonl remain intact
            _c = http.client.HTTPConnection("127.0.0.1", _srv.server_port, timeout=10)
            _c.request("GET", "/api/keys", headers={"X-Panel-Token": _panel_tok})
            _r = _c.getresponse()
            _after = {x["raw_id"]: x for x in json.loads(_r.read().decode("utf-8"))}
            _c.close()

            # New usage after reset is counted normally
            with open(_usage_path, "a", encoding="utf-8") as _fh:
                _fh.write(json.dumps({
                    "at": float(_reset_resp["usage_reset_at"]) + 5.0,
                    "model": "auto", "total_tokens": 120, "credit": 0.25, "key_id": "k_alpha",
                }) + "\n")
            _c = http.client.HTTPConnection("127.0.0.1", _srv.server_port, timeout=10)
            _c.request("GET", "/api/keys", headers={"X-Panel-Token": _panel_tok})
            _r = _c.getresponse()
            _after_new = {x["raw_id"]: x for x in json.loads(_r.read().decode("utf-8"))}
            _c.close()

            check("L10a POST /api/keys/<id>/reset-usage zeroes target key without touching other keys or logs",
                  _before["k_alpha"]["used_tokens"] == 500
                  and _reset_resp.get("ok") is True and float(_reset_resp.get("usage_reset_at") or 0) > 0
                  and _after["k_alpha"]["used_tokens"] == 0
                  and _after["k_alpha"]["used_credit"] == 0
                  and _after["k_alpha"]["last_used_at"] is None
                  and _after["k_beta"]["used_tokens"] == 300
                  and len(open(_usage_path, encoding="utf-8").read().splitlines()) == 3,
                  (_before["k_alpha"]["used_tokens"], _after["k_alpha"], _after["k_beta"]))
            check("L10b usage recorded after reset_usage is counted and usage_reset_at survives reload",
                  _after_new["k_alpha"]["used_tokens"] == 120
                  and abs(_after_new["k_alpha"]["used_credit"] - 0.25) < 1e-6
                  and any(k.get("id") == "k_alpha" and k.get("usage_reset_at") for k in S.api_keys(_tmp)),
                  _after_new["k_alpha"])
        finally:
            _srv.shutdown()
            _srv.server_close()
            _th.join(3)


# ===================================================================== 10) GitHub Actions pinned to full 40-char commit SHAs
print("[10] GitHub Actions workflows pinned to full 40-char commit SHAs & least-privilege permissions")

_wf_dir = os.path.join(ROOT, ".github", "workflows")
_unpinned = []
_uses_total = 0
for _fn in sorted(os.listdir(_wf_dir)):
    if not _fn.endswith((".yml", ".yaml")):
        continue
    _text = open(os.path.join(_wf_dir, _fn), encoding="utf-8").read()
    for _m in re.finditer(r"^\s*-?\s*uses:\s*([^\s#]+)", _text, flags=re.MULTILINE):
        _ref = _m.group(1).strip()
        if _ref.startswith("./"):
            continue
        _uses_total += 1
        if not re.match(r"^[^@]+@[0-9a-f]{40}$", _ref):
            _unpinned.append((_fn, _ref))
_tests_wf_src = open(os.path.join(_wf_dir, "tests.yml"), encoding="utf-8").read()
check("L11a all GitHub Actions uses: refs are pinned to 40-char commit SHAs",
      _uses_total >= 15 and not _unpinned,
      (_uses_total, _unpinned))
check("L11b tests.yml declares top-level permissions: contents: read",
      bool(re.search(r"(?m)^permissions:\s*\r?\n\s+contents:\s*read\b", _tests_wf_src)))

finish()
