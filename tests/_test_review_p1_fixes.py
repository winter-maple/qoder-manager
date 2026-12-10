"""P1 review fixes regression suite (Batch 2: concurrency, webhooks, security,
incremental usage log parsing, routing, updater, installer & CI gates).
"""
import http.client
import io
import json
import os
import pathlib
import re
import socket
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _suite_head import *  # noqa: F401,F403

P, A = bootstrap()
import qoder_http_pool as HP
import qoder_routing as R
import qoder_settings as S
import qoder_traffic_guard as TG
import qoder_updater as U
import qoder_wb_compat as WB
import qoder_webhooks as WH

declare_suite(
    __file__,
    [
        "qoder_proxy.py",
        "qoder_wb_compat.py",
        "qoder_webhooks.py",
        "qoder_http_pool.py",
        "qoder_routing.py",
        "qoder_updater.py",
        "windows/installer/qoder2apiSetup.cs",
        "CHANGELOG.md",
        "Dockerfile",
        ".github/workflows/release.yml",
        ".github/workflows/docker-publish.yml",
        ".github/workflows/tests.yml",
    ],
)


class _DummyResp:
    def __init__(self, body=b'data: {"statusCodeValue": 200, "body": "[DONE]"}\n\n'):
        self._lines = [body]
        self.closed = False
        self.aborted = False

    def __iter__(self):
        return iter(self._lines)

    def abort(self):
        self.aborted = True

    def close(self):
        self.closed = True


# ==========================================================================
# 1) TrafficGuardRejected rotates to next healthy account in open_upstream()
# ==========================================================================
print("[P1-1] TrafficGuardRejected rotates to next account instead of immediate 429")
with tempfile.TemporaryDirectory(prefix="p1-rot-") as td:
    pool = A.AccountPool(td, log=lambda *a, **k: None)
    a1 = A.Account({"uid": "acct-full-001", "realm": "cn", "accessToken": "t1", "expiresAt": 9999999999})
    a2 = A.Account({"uid": "acct-free-002", "realm": "cn", "accessToken": "t2", "expiresAt": 9999999999})
    pool.accounts = [a1, a2]
    called_uids = []

    def _fake_acquire(account, model):
        called_uids.append(account.uid)
        if account.uid == a1.uid:
            raise TG.TrafficGuardRejected(retry_after=3, detail="account busy")
        return None

    fake_resp = _DummyResp()
    usage_ctx = {}
    with mock.patch.object(P, "POOL", pool), \
         mock.patch.object(P, "_team_acquire", side_effect=_fake_acquire), \
         mock.patch.object(P.urllib.request, "urlopen", return_value=fake_resp):
        resp, chosen, _ = P.open_upstream(
            {"model": "qfmodel", "messages": [{"role": "user", "content": "hi"}], "stream": False},
            target_realm="cn",
            usage_ctx=usage_ctx,
        )
    check("open_upstream rotated from full account to healthy second account",
          chosen is not None and chosen.uid == a2.uid and called_uids == [a1.uid, a2.uid],
          {"chosen": getattr(chosen, "uid", None), "called": called_uids})
    attempts = usage_ctx.get("attempts") or []
    check("open_upstream recorded concurrency_limit attempt before succeeding",
          any(at.get("outcome") == "concurrency_limit" and at.get("uid") == a1.uid[:8] for at in attempts)
          and any(at.get("outcome") == "ok" and at.get("uid") == a2.uid[:8] for at in attempts),
          attempts)
    if hasattr(resp, "close"):
        resp.close()

# Verify _TeamLeaseResp.abort() aborts underlying response without prematurely releasing lease
_released = []


class _FakeLease:
    def release(self):
        _released.append(True)


_inner = _DummyResp()
_acct_lease = A.Account({"uid": "lease-test-1", "realm": "cn"})
with mock.patch.object(P, "_team_release", side_effect=lambda a, l: _released.append((a.uid, l))):
    _wrapped = P._TeamLeaseResp(_inner, _acct_lease, "lease-tok-1")
    _wrapped.abort()
    check("_TeamLeaseResp.abort() aborts inner response while keeping lease until close()",
          _inner.aborted is True and not _released)
    _wrapped.close()
    check("_TeamLeaseResp.close() releases lease once",
          _inner.closed is True and _released == [("lease-test-1", "lease-tok-1")])


# ==========================================================================
# 2) Agent trace: genuine account_switches count (not same-account retries)
# ==========================================================================
print("[P1-2] Agent trace counts genuine account switches only")
_row = {}
P._apply_agent_trace_fields(_row, {
    "attempts": [
        {"uid": "u1", "outcome": "retry"},
        {"uid": "u1", "outcome": "ok"},
    ],
})
check("same-account retries do not increment account_switches",
      "account_switches" not in _row, _row)

_row2 = {}
P._apply_agent_trace_fields(_row2, {
    "attempts": [
        {"uid": "u1", "outcome": "concurrency_limit"},
        {"uid": "u2", "outcome": "retry"},
        {"uid": "u2", "outcome": "ok"},
        {"uid": "u3", "outcome": "ok"},
    ],
})
check("distinct account transitions counted accurately",
      _row2.get("account_switches") == 2 and WB._count_attempt_switches(_row2["attempts"]) == 2,
      _row2)


# ==========================================================================
# 3) Webhook multi-IP failover, per-account risk subject, credit hysteresis
# ==========================================================================
print("[P1-3] Webhook multi-IP failover, per-account risk cooldown & credit hysteresis")
check("webhook worker pool runs multiple workers", WH._WORKER_COUNT >= 4, WH._WORKER_COUNT)

_emitted_subjects = []
with mock.patch.object(P.qoder_webhooks, "emit",
                       side_effect=lambda *a, **kw: _emitted_subjects.append(kw.get("subject"))):
    P.note_risk("rejected", "err A", account=A.Account({"uid": "acct-alpha-111", "realm": "cn"}))
    P.note_risk("rejected", "err B", account=A.Account({"uid": "acct-beta-222", "realm": "cn"}))
check("note_risk scopes cooldown subject per account",
      _emitted_subjects == ["risk:rejected:acct-alpha-111", "risk:rejected:acct-beta-222"],
      _emitted_subjects)

# Credit low-balance hysteresis deadband
with tempfile.TemporaryDirectory(prefix="p1-wh-hys-") as td:
    cfg = {
        "enabled": True,
        "low_credit_threshold": 100,
        "cooldown_secs": 0,
        "targets": [{"id": "t1", "enabled": True, "type": "custom", "url": "https://example.com/hook", "events": ["low_credit"]}],
    }
    sent_events = []
    with WH._COOLDOWN_LOCK:
        WH._LOW_CREDIT_ARMED.pop("uid-hys-1", None)
    with mock.patch.object(S, "webhooks_config", return_value=cfg), \
         mock.patch.object(WH, "emit", side_effect=lambda *a, **kw: sent_events.append((a[1], kw.get("subject")))):
        # Drop below 100 -> alert fires (#1)
        WH.evaluate_account_credits(td, uid="uid-hys-1", nickname="nick", realm="cn", effective_remain=95)
        # Recover slightly to 105 (< rearm 110) then drop to 98 -> must NOT spam
        WH.evaluate_account_credits(td, uid="uid-hys-1", nickname="nick", realm="cn", effective_remain=105)
        WH.evaluate_account_credits(td, uid="uid-hys-1", nickname="nick", realm="cn", effective_remain=98)
        # Recover to 115 (>= rearm 110) then drop to 90 -> re-armed, fires (#2)
        WH.evaluate_account_credits(td, uid="uid-hys-1", nickname="nick", realm="cn", effective_remain=115)
        WH.evaluate_account_credits(td, uid="uid-hys-1", nickname="nick", realm="cn", effective_remain=90)
    with WH._COOLDOWN_LOCK:
        WH._LOW_CREDIT_ARMED.pop("uid-hys-1", None)
    check("low_credit hysteresis prevents flapping inside deadband and re-arms above deadband",
          len(sent_events) == 2, sent_events)

# Multi-IP candidate failover in _post_pinned (first IP fails to connect -> falls back to second)
_attempted_ips = []


class _FailFirstConn:
    def __init__(self, ip, server_hostname, port=443, timeout=None, context=None):
        self._ip = ip
        self._hostname = server_hostname
        self.sock = None

    def connect(self):
        _attempted_ips.append(self._ip)
        if self._ip == "2001:db8::1":
            raise OSError("Network is unreachable")

    def request(self, method, path, body=None, headers=None):
        pass

    def getresponse(self):
        class _R:
            status = 200

            def read(self, n=-1):
                return b'{"ok":true}'

        return _R()

    def close(self):
        pass


with mock.patch.object(WH, "_PinnedHTTPSConnection", _FailFirstConn):
    st, rb = WH._post_pinned(
        "https://hooks.example.com/notify",
        {"Content-Type": "application/json"},
        b"{}",
        ["2001:db8::1", "93.184.216.34"],
        timeout=5,
    )
check("_post_pinned falls back from unreachable IPv6 to second IPv4 candidate",
      st == 200 and _attempted_ips == ["2001:db8::1", "93.184.216.34"],
      {"status": st, "ips": _attempted_ips})


# ==========================================================================
# 4) Usage log rotation + incremental byte-offset parsing
# ==========================================================================
print("[P1-4] Usage log incremental append parsing & size rotation")
with tempfile.TemporaryDirectory(prefix="p1-usage-") as td:
    log_path = pathlib.Path(td) / "usage.jsonl"
    rec1 = json.dumps({"at": 1700000001, "model": "qmodel", "prompt_tokens": 10, "completion_tokens": 5, "realm": "cn"})
    rec2 = json.dumps({"at": 1700000002, "model": "qmodel", "prompt_tokens": 20, "completion_tokens": 8, "realm": "cn"})
    rec3 = json.dumps({"at": 1700000003, "model": "qmodel", "prompt_tokens": 30, "completion_tokens": 9, "realm": "cn"})
    log_path.write_text(rec1 + "\n" + rec2 + "\n", encoding="utf-8")

    # Reset cache cleanly around test
    with WB._USAGE_CACHE_LOCK:
        _saved_cache = dict(WB._USAGE_CACHE)
        WB._USAGE_CACHE.update({"path": "", "mtime": 0.0, "size": -1, "offset": 0, "head_sig": b""})
    try:
        with mock.patch.object(P, "USAGE_LOG", str(log_path)), \
             mock.patch.object(P, "USAGE_DIR", td), \
             mock.patch.object(P, "CURRENT_REALM", "cn"):
            rows1 = WB._load_usage_rows(P)
            check("initial parse returns 2 rows", len(rows1) == 2 and rows1[1]["prompt_tokens"] == 20, len(rows1))
            # Append 3rd record and verify only new byte range is parsed
            orig_parse_range = WB._parse_jsonl_range
            seen_offsets = []

            def _spy_range(fp, start_offset, *args, **kwargs):
                seen_offsets.append(start_offset)
                return orig_parse_range(fp, start_offset, *args, **kwargs)

            with open(log_path, "a", encoding="utf-8") as fh:
                fh.write(rec3 + "\n")
            with mock.patch.object(WB, "_parse_jsonl_range", side_effect=_spy_range):
                rows2 = WB._load_usage_rows(P)
            check("incremental append parses from previous byte offset (> 0) and yields 3 unique-id rows",
                  len(rows2) == 3
                  and len(seen_offsets) == 1 and seen_offsets[0] > 0
                  and len({r["id"] for r in rows2}) == 3,
                  {"count": len(rows2), "offsets": seen_offsets})

            # Size rotation preserves records across archive + new live file
            with mock.patch.object(P, "_USAGE_ROTATE_BYTES", 50):
                P._maybe_rotate_usage_log(pathlib.Path(td), log_path)
            archives = list(pathlib.Path(td).glob("usage.*.jsonl"))
            check("oversized usage.jsonl rotated to timestamped archive",
                  len(archives) == 1 and not log_path.exists(), [p.name for p in archives])
            rec4 = json.dumps({"at": 1700000004, "model": "qmodel", "prompt_tokens": 40, "completion_tokens": 11, "realm": "cn"})
            log_path.write_text(rec4 + "\n", encoding="utf-8")
            rows3 = WB._load_usage_rows(P)
            check("_load_usage_rows seamlessly merges rotated archive + new live file",
                  len(rows3) == 4 and rows3[-1]["prompt_tokens"] == 40,
                  {"count": len(rows3)})
    finally:
        with WB._USAGE_CACHE_LOCK:
            WB._USAGE_CACHE.clear()
            WB._USAGE_CACHE.update(_saved_cache)


# ==========================================================================
# 5) UpstreamHTTPPool: never silently replay delayed non-idempotent POST
# ==========================================================================
print("[P1-5] UpstreamHTTPPool does not silently replay delayed non-idempotent POST")


class _DelayedResetConn:
    def __init__(self, exc):
        self._exc = exc
        self.calls = 0

    def request(self, method, target, body=None, headers=None):
        self.calls += 1

    def getresponse(self):
        raise self._exc

    def close(self):
        pass


_pool = HP.UpstreamHTTPPool(max_idle_per_key=2)
_c_reset = _DelayedResetConn(ConnectionResetError("peer reset after processing"))
_make_calls = []
with mock.patch.object(_pool, "_checkout_with_gen", return_value=(_c_reset, True, 0)), \
     mock.patch.object(_pool, "_make_conn", side_effect=lambda *a, **k: (_make_calls.append(1), (_c_reset, False, {}))[1]), \
     mock.patch.object(_pool, "_discard"):
    _raised = False
    try:
        _pool.open_request(
            urllib.request.Request("https://api.example.com/v1/chat", data=b"{}", method="POST"),
            timeout=10,
        )
    except urllib.error.URLError as exc:
        _raised = isinstance(exc.reason, ConnectionResetError)
check("non-idempotent POST with ConnectionResetError after request sent does NOT silently replay",
      _raised and len(_make_calls) == 0 and _c_reset.calls == 1,
      {"raised": _raised, "make_calls": len(_make_calls), "req_calls": _c_reset.calls})


class _InstantEOFConn:
    def __init__(self, fail=False):
        self.fail = fail
        self.calls = 0

    def request(self, method, target, body=None, headers=None):
        self.calls += 1

    def getresponse(self):
        if self.fail:
            raise http.client.RemoteDisconnected("idle socket closed")

        class _R:
            status = 200
            reason = "OK"
            headers = {}

            def getheader(self, k, d=None):
                return d

            def read(self, n=-1):
                return b"ok"

            def close(self):
                pass

        return _R()

    def close(self):
        pass


_c_eof_stale = _InstantEOFConn(fail=True)
_c_eof_fresh = _InstantEOFConn(fail=False)
_fresh_calls = []
with mock.patch.object(_pool, "_checkout_with_gen", return_value=(_c_eof_stale, True, 0)), \
     mock.patch.object(_pool, "_make_conn", side_effect=lambda *a, **k: (_fresh_calls.append(1), (_c_eof_fresh, False, {}))[1]), \
     mock.patch.object(_pool, "_discard"):
    _pr = _pool.open_request(
        urllib.request.Request("https://api.example.com/v1/chat", data=b"{}", method="POST"),
        timeout=10,
    )
check("instant idle RemoteDisconnected on reused socket still retries once cleanly",
      _pr is not None and len(_fresh_calls) == 1 and _c_eof_fresh.calls == 1,
      {"fresh_calls": len(_fresh_calls), "req_calls": _c_eof_fresh.calls})


# ==========================================================================
# 6) Security: updater host allowlist, /health LAN redaction, security headers,
#    /panel/password rate-limit, check-update?force=1 CSRF, webhooks/test RL
# ==========================================================================
print("[P1-6] Security hardening checks (updater hosts, /health LAN, headers, CSRF, rate limits)")
check("updater allows objects.githubusercontent.com & release-assets.githubusercontent.com",
      U._validate_release_url("https://objects.githubusercontent.com/a/b").startswith("https://")
      and U._validate_release_url("https://release-assets.githubusercontent.com/a/b").startswith("https://"))

_blocked_raw = False
try:
    U._validate_release_url("https://raw.githubusercontent.com/attacker/repo/main/evil.tar.gz")
except RuntimeError:
    _blocked_raw = True
check("updater rejects untrusted raw.githubusercontent.com", _blocked_raw)

# Account health parity & full_acc excludes cooled-down accounts
_pt_only = A.Account({"uid": "pt-only-1", "realm": "cn", "personalToken": "pt-abc"})
check("_account_ready_readonly matches Account.ready() (requires access_token)",
      not WB._account_ready_readonly(_pt_only) and not _pt_only.ready())

# Routing round-robin does not get hijacked by expiring-first when configured
with tempfile.TemporaryDirectory(prefix="p1-rt-") as td:
    rpool = A.AccountPool(td, log=lambda *a, **k: None)
    r1 = A.Account({"uid": "rr-001", "realm": "cn", "accessToken": "t1", "expiresAt": 9999999999})
    r2 = A.Account({"uid": "rr-002", "realm": "cn", "accessToken": "t2", "expiresAt": 9999999999})
    rpool.accounts = [r1, r2]
    rpool.expiring_window_days = 7  # simulate lingering expiry preference
    dec = {"strategy": "round-robin", "configured": True, "tiers": [], "affinity": False}
    picks = [R.pick(rpool, dec, "cn", "qfmodel").uid for _ in range(4)]
    check("configured round-robin rotates evenly even when pool has expiring_window_days",
          picks == ["rr-001", "rr-002", "rr-001", "rr-002"], picks)


# Real HTTP checks against Handler: /health LAN redaction, security headers,
# /panel/password rate-limit, check-update?force=1 CSRF, webhooks/test rate-limit
class _QuietHandler(P.Handler):
    def log_message(self, *args):
        pass


with tempfile.TemporaryDirectory(prefix="p1-http-") as td:
    hpool = A.AccountPool(td, log=lambda *a, **k: None)
    hpool.accounts = [A.Account({"uid": "h1", "realm": "cn", "accessToken": "t1", "expiresAt": 9999999999})]
    srv = P.ThreadingHTTPServer(("127.0.0.1", 0), _QuietHandler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        def _req(method, path, body=None, headers=None):
            c = http.client.HTTPConnection("127.0.0.1", srv.server_port, timeout=10)
            try:
                hdrs = dict(headers or {})
                raw = json.dumps(body).encode("utf-8") if body is not None else None
                if raw is not None and "Content-Type" not in hdrs:
                    hdrs["Content-Type"] = "application/json"
                c.request(method, path, body=raw, headers=hdrs)
                r = c.getresponse()
                return r.status, dict((k.lower(), v) for k, v in r.getheaders()), r.read().decode("utf-8", "replace")
            finally:
                c.close()

        with mock.patch.object(P, "POOL", hpool), \
             mock.patch.object(P, "ACCOUNTS_DIR", td), \
             mock.patch.object(P, "API_KEY", "secret-api-key"), \
             mock.patch.object(P, "NETWORK_AUTH_REQUIRED", True):
            # 6a: LAN unauthenticated /health redacted (simulate non-loopback client)
            with mock.patch.object(P, "_is_loopback", return_value=False):
                st, hdrs, txt = _req("GET", "/health")
                data = json.loads(txt)
                check("LAN unauthenticated /health is redacted (no pid/accounts/errors)",
                      st == 200 and data.get("ok") is True and "pid" not in data and "accounts" not in data,
                      data)
                check("API JSON responses carry X-Content-Type-Options & X-Frame-Options",
                      hdrs.get("x-content-type-options") == "nosniff" and hdrs.get("x-frame-options") == "DENY",
                      hdrs)

            # 6b: Loopback /health still includes pid & accounts
            st2, _, txt2 = _req("GET", "/health")
            data2 = json.loads(txt2)
            check("loopback /health retains pid and accounts",
                  st2 == 200 and "pid" in data2 and "accounts" in data2, data2.keys())

            # 6c: /api/system/check-update?force=1 rejects cross-origin CSRF
            with mock.patch.object(P.Handler, "_panel_ok", return_value=True):
                st3, _, _ = _req(
                    "GET", "/api/system/check-update?force=1",
                    headers={"Origin": "https://evil.example"},
                )
                check("GET /api/system/check-update?force=1 blocks cross-origin Origin with 403",
                      st3 == 403, st3)

            # 6d: /panel/password enforces login rate limit slot
            with mock.patch.object(P.Handler, "_panel_ok", return_value=True), \
                 mock.patch.object(P, "_reserve_login_slot", return_value=(False, 17)):
                st4, hdrs4, _ = _req("POST", "/panel/password", body={"current": "a", "new": "b"})
                check("POST /panel/password returns 429 + Retry-After when rate-limited",
                      st4 == 429 and hdrs4.get("retry-after") == "17", (st4, hdrs4))

            # 6e: POST /api/settings/webhooks/test enforces per-IP rate limit
            with WB._WEBHOOK_TEST_RATE_LOCK:
                WB._WEBHOOK_TEST_RATE_HITS["127.0.0.1"] = [time.monotonic()] * WB._WEBHOOK_TEST_MAX_PER_MIN
            try:
                with mock.patch.object(P.Handler, "_panel_ok", return_value=True):
                    st5, hdrs5, _ = _req("POST", "/api/settings/webhooks/test", body={})
                    check("POST /api/settings/webhooks/test returns 429 + Retry-After when rate-limited",
                          st5 == 429 and int(hdrs5.get("retry-after", "0")) >= 1, (st5, hdrs5))
            finally:
                with WB._WEBHOOK_TEST_RATE_LOCK:
                    WB._WEBHOOK_TEST_RATE_HITS.pop("127.0.0.1", None)
    finally:
        srv.shutdown()
        srv.server_close()
        t.join(3)


# ==========================================================================
# 7) Installer ACL/reparse/legacy cleanup, CHANGELOG dedup & CI workflow gates
# ==========================================================================
print("[P1-7] Installer, CHANGELOG & CI workflow gates")
_setup_cs = io.open(os.path.join(ROOT, "windows", "installer", "qoder2apiSetup.cs"), encoding="utf-8").read()
check("qoder2apiSetup.cs guards reparse points, tightens ACLs & cleans legacy QoderManager files",
      "IsReparsePoint" in _setup_cs
      and "RestrictDirectoryAclToCurrentUser" in _setup_cs
      and "QoderManager.exe" in _setup_cs)

_changelog = io.open(os.path.join(ROOT, "CHANGELOG.md"), encoding="utf-8").read()
_v11_headings = re.findall(r"^##\s+v1\.1\.\d+\b", _changelog, re.M)
check("CHANGELOG.md has no duplicate ## v1.1.x headings",
      len(_v11_headings) == len(set(_v11_headings)), _v11_headings)

_dockerfile = io.open(os.path.join(ROOT, "Dockerfile"), encoding="utf-8").read()
check("Dockerfile upgraded to python:3.12-alpine, node:22-alpine, REQUIRE_UMID & notices",
      "python:3.12-alpine" in _dockerfile
      and "node:22-alpine" in _dockerfile
      and "ARG REQUIRE_UMID=0" in _dockerfile
      and "THIRD_PARTY_NOTICES.md" in _dockerfile)

_rel_yml = io.open(os.path.join(ROOT, ".github", "workflows", "release.yml"), encoding="utf-8").read()
check("release.yml gates on tsc/eslint/Python tests, uses least-privilege publish job & concurrency",
      "npx tsc --noEmit" in _rel_yml
      and "npx eslint ." in _rel_yml
      and "tests/run_all.py" in _rel_yml
      and "publish-release:" in _rel_yml
      and "--repo $repo" in _rel_yml
      and "GH_REPO: ${{ github.repository }}" in _rel_yml
      and "concurrency:" in _rel_yml
      and bool(re.search(r"actions/checkout@(?:v7|[0-9a-f]{40}\s*#\s*v7\b)", _rel_yml)))

_dpub_yml = io.open(os.path.join(ROOT, ".github", "workflows", "docker-publish.yml"), encoding="utf-8").read()
check("docker-publish.yml gates on version/tag + Python tests, AST module scan & REQUIRE_UMID=1",
      "verify:" in _dpub_yml
      and "needs: verify" in _dpub_yml
      and "tests/run_all.py" in _dpub_yml
      and "REQUIRE_UMID=1" in _dpub_yml
      and "concurrency:" in _dpub_yml
      and bool(re.search(r"actions/checkout@(?:v7|[0-9a-f]{40}\s*#\s*v7\b)", _dpub_yml)))

_tests_yml = io.open(os.path.join(ROOT, ".github", "workflows", "tests.yml"), encoding="utf-8").read()
check("tests.yml upgraded to Node 24 actions and Node 22 runtime",
      bool(re.search(r"actions/checkout@(?:v7|[0-9a-f]{40}\s*#\s*v7\b)", _tests_yml))
      and bool(re.search(r"actions/setup-node@(?:v7|[0-9a-f]{40}\s*#\s*v7\b)", _tests_yml))
      and 'node-version: "20"' not in _tests_yml)

finish()
