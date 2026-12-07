"""Review Batch 2 regression suite: Concurrency, Reliability, Protocol & Compat API.

    python tests/_test_review_batch2_reliability.py
"""
import http.client
import http.server
import io
import json
import os
import shutil
import socket
import sys
import tempfile
import threading
import time
import types
import urllib.error
import urllib.request
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _suite_head import *  # noqa: F401,F403

P, A = bootstrap()
import qoder_agents as AG
import qoder_anthropic as AN
import qoder_anthropic_web as AW
import qoder_catalog as CAT
import qoder_http_pool as HP
import qoder_images as IMG
import qoder_logpaths as LP
import qoder_pricing as PR
import qoder_routing as RT
import qoder_scheduler as SC
import qoder_settings as ST
import qoder_tasks as TK
import qoder_traffic_guard as TG
import qoder_wb_compat as WB
import qoder_web_response as WR
import qoder_webtools as WT

declare_suite(__file__, [
    "qoder_settings.py", "qoder_http_pool.py", "qoder_traffic_guard.py",
    "qoder_logpaths.py", "qoder_proxy.py", "qoder_accounts.py",
    "qoder_routing.py", "qoder_scheduler.py", "qoder_tasks.py",
    "qoder_pricing.py", "qoder_images.py", "qoder_agents.py",
    "qoder_webtools.py", "qoder_anthropic.py", "qoder_anthropic_web.py",
    "qoder_web_response.py", "qoder_wb_compat.py",
])

TMP = tempfile.mkdtemp(prefix="batch2-rel-")

try:
    # =========================================================================
    # 1. qoder_settings: AB-BA deadlock stress & atomic mutate_api_keys
    # =========================================================================
    print("[B2-1] qoder_settings: deadlock-free PanelSessions & atomic mutate_api_keys")
    d_set = os.path.join(TMP, "settings")
    os.makedirs(d_set, exist_ok=True)
    b0 = ST.set_panel_password(d_set, "InitialStrongPass!123")
    ps = ST.PanelSessions(d_set)
    errs = []

    def _worker_sessions(idx):
        try:
            for j in range(10):
                b = ST.panel_password_binding(d_set)
                tok = ps.create(b)
                ps.valid(tok)
                if j % 3 == 0:
                    ps.revoke(tok)
        except Exception as exc:
            errs.append(("session", idx, repr(exc)))

    def _worker_pw():
        try:
            for j in range(4):
                cur = ST.panel_password_binding(d_set)
                ST.set_panel_password(d_set, "RotatedPass!%d_abcdef" % j, expected_binding=cur)
        except Exception as exc:
            errs.append(("pw", repr(exc)))

    ths = [threading.Thread(target=_worker_sessions, args=(i,)) for i in range(4)]
    ths.append(threading.Thread(target=_worker_pw))
    for th in ths:
        th.start()
    for th in ths:
        th.join(timeout=15.0)
    check("H-12 concurrent PanelSessions + set_panel_password finishes without AB-BA deadlock",
          all(not th.is_alive() for th in ths) and not errs, (errs, [th.is_alive() for th in ths]))

    d_keys = os.path.join(TMP, "keys")
    os.makedirs(d_keys, exist_ok=True)
    k_errs = []

    def _add_key_worker(i):
        try:
            def _mut(entries):
                out = list(entries)
                out.append({"id": "k_%d" % i, "name": "K%d" % i, "key": "qd-atomic-key-%03d" % i})
                return out, i
            ST.mutate_api_keys(d_keys, _mut)
        except Exception as exc:
            k_errs.append(repr(exc))

    k_ths = [threading.Thread(target=_add_key_worker, args=(i,)) for i in range(8)]
    for th in k_ths:
        th.start()
    for th in k_ths:
        th.join(timeout=15.0)
    stored_keys = ST.api_keys(d_keys)
    check("mutate_api_keys preserves all 8 concurrent key additions without lost update",
          not k_errs and len(stored_keys) == 8, (k_errs, len(stored_keys)))

    # =========================================================================
    # 2. qoder_http_pool: fresh conn on retry, no POST timeout replay, abort()
    # =========================================================================
    print("[B2-2] qoder_http_pool: fresh conn on retry, no POST timeout replay, abort()")
    pool = HP.UpstreamHTTPPool()
    made_conns = []

    class _FakeResp:
        def __init__(self, status=200, body=b"ok"):
            self.status = status
            self.reason = "OK"
            self.headers = http.client.HTTPMessage()
            self._body = io.BytesIO(body)
            self._closed = False
            self.will_close = False

        def read(self, amt=None):
            return self._body.read() if amt is None else self._body.read(amt)

        def readline(self, amt=-1):
            return self._body.readline(amt)

        def close(self):
            self._closed = True

        def isclosed(self):
            return self._closed

    class _FakeConn:
        def __init__(self, behavior):
            self.behavior = behavior
            self.closed = False
            self.sock = mock.Mock()
            self.calls = 0

        def request(self, *a, **kw):
            self.calls += 1
            if self.behavior == "stale":
                raise http.client.RemoteDisconnected("stale")
            if self.behavior == "timeout":
                raise socket.timeout("read timed out")

        def getresponse(self):
            if self.behavior == "ok":
                return _FakeResp(200, b"fresh-ok")
            raise AssertionError("unexpected")

        def close(self):
            self.closed = True

    stale1 = _FakeConn("stale")
    stale2 = _FakeConn("stale")
    key = ("https", "example.test", 443, "")
    pool._idle[key] = [(stale1, time.monotonic()), (stale2, time.monotonic())]
    fresh_conn = _FakeConn("ok")

    def _fake_make_conn(scheme, host, port, proxy_url, timeout):
        made_conns.append(fresh_conn)
        return fresh_conn, False, {}

    req_post = urllib.request.Request("https://example.test/v1/chat", data=b"{}", method="POST")
    with mock.patch.object(pool, "_make_conn", side_effect=_fake_make_conn):
        resp = pool.open_request(req_post, timeout=5)
        body = resp.read()
        resp.close()
    check("H-13a retry after stale conn opens fresh connection instead of popping another stale idle socket",
          body == b"fresh-ok" and len(made_conns) == 1 and (stale1.calls + stale2.calls) == 1,
          (body, len(made_conns), stale1.calls, stale2.calls))

    # POST timeout on pooled idle conn must NOT retry; GET timeout on pooled idle conn MAY retry
    pool2 = HP.UpstreamHTTPPool()
    post_stale = _FakeConn("timeout")
    post_fresh_calls = []
    pool2._idle[key] = [(post_stale, time.monotonic())]
    post_exc = None
    with mock.patch.object(pool2, "_make_conn", side_effect=lambda *a, **kw: (post_fresh_calls.append(1) or _FakeConn("ok"), False, {})):
        try:
            pool2.open_request(req_post, timeout=5)
        except Exception as exc:
            post_exc = exc
    check("H-13b POST TimeoutError is NOT replayed (no second attempt)",
          post_exc is not None and post_stale.calls == 1 and len(post_fresh_calls) == 0,
          (type(post_exc), post_stale.calls, len(post_fresh_calls)))

    pool3 = HP.UpstreamHTTPPool()
    get_stale = _FakeConn("timeout")
    get_fresh_calls = []
    pool3._idle[key] = [(get_stale, time.monotonic())]
    req_get = urllib.request.Request("https://example.test/v1/models", method="GET")
    with mock.patch.object(pool3, "_make_conn", side_effect=lambda *a, **kw: (get_fresh_calls.append(1) or _FakeConn("ok"), False, {})):
        r_get = pool3.open_request(req_get, timeout=5)
        r_body = r_get.read()
        r_get.close()
    check("GET TimeoutError on idle conn still retries safely",
          r_body == b"fresh-ok" and get_stale.calls == 1 and len(get_fresh_calls) == 1,
          (r_body, get_stale.calls, len(get_fresh_calls)))

    # PooledHTTPResponse.abort() safely aborts and prevents drain_eof race
    abort_conn = _FakeConn("ok")
    abort_raw = _FakeResp(200, b"stream")
    pr = HP.PooledHTTPResponse(pool3, key, abort_conn, abort_raw, "https://example.test/v1/chat")
    pr.abort()
    drained = pr.drain_eof()
    check("PooledHTTPResponse.abort() marks broken, shuts down socket, and blocks drain_eof",
          pr._broken is True and drained is False and abort_raw._closed is True
          and abort_conn.sock.shutdown.called and abort_conn.sock.close.called)

    # =========================================================================
    # 3. qoder_traffic_guard & qoder_logpaths
    # =========================================================================
    print("[B2-3] qoder_traffic_guard hysteresis/RLock & qoder_logpaths _LogTee")
    clk = [1000.0]
    thr = TG.AdaptiveThrottle(window_sec=60, recover_clean_windows=2, clock=lambda: clk[0])
    thr.note_rate()
    thr.note_rate()
    thr.note_rate()
    check("AdaptiveThrottle escalates to STRICT on 3 consecutive rate events", thr.level() == TG.THROTTLE_STRICT)
    clk[0] += 130.0
    thr.note_queue()      # dirty event at t=1130 resets clean-window clock
    thr.note_success()
    clk[0] += 65.0        # t=1195: queue bucket rolled off (>60s) so clean=True, but only 65s since dirty (<120s)
    thr.note_success()
    check("AdaptiveThrottle does NOT step down before 2 full clean windows since last dirty event",
          thr.level() == TG.THROTTLE_STRICT, thr.level())
    clk[0] += 60.0        # t=1255: 125s >= 120s since last dirty event
    thr.note_success()
    check("AdaptiveThrottle steps down STRICT -> TIGHT after sustained clean window",
          thr.level() == TG.THROTTLE_TIGHT, thr.level())

    hb = TG._LeaseHeartbeater()
    acquired_twice = False
    with hb._lock:
        if hb._lock.acquire(blocking=False):
            acquired_twice = True
            hb._lock.release()
    check("_LeaseHeartbeater._lock is reentrant (RLock)", acquired_twice)

    log_path = os.path.join(TMP, "tee.log")
    tee = LP._LogTee(None, log_path)
    tee.max_bytes = 64
    tee.write("A" * 50 + "\n")
    tee.write("B" * 50 + "\n")
    tee.flush()
    tee.close()
    check("_LogTee handles original=None and rotates log to .1 when size exceeds limit",
          os.path.isfile(log_path) and os.path.isfile(log_path + ".1"))

    # =========================================================================
    # 4. qoder_proxy: failover, DNS thread fail, CORS, realm, argv, sse, usage, CSRF
    # =========================================================================
    print("[B2-4] qoder_proxy: failover, DNS/probe, CORS, realm, argv, SSE, usage, CSRF")
    dns_err = None
    with mock.patch.object(P.threading.Thread, "start", side_effect=RuntimeError("no threads")), \
            mock.patch.object(P.socket, "getaddrinfo", side_effect=socket.gaierror("boom")):
        try:
            P._resolve_host_addrs("fail-thread.invalid", 443, timeout=0.5)
        except socket.gaierror as exc:
            dns_err = exc
    check("_resolve_host_addrs handles Thread.start() failure, cleans _DNS_INFLIGHT, and never hangs waiters",
          dns_err is not None and not any(k[0] == "fail-thread.invalid" for k in P._DNS_INFLIGHT),
          (dns_err, list(P._DNS_INFLIGHT)))

    # Probe unreachable localhost port raises OSError/TimeoutError
    s_unused = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s_unused.bind(("127.0.0.1", 0))
    unused_port = s_unused.getsockname()[1]
    s_unused.close()
    tcp_err = None
    try:
        P._probe_gateway_tcp("http://127.0.0.1:%d" % unused_port, timeout=0.3)
    except OSError as exc:
        tcp_err = exc
    check("_probe_gateway_tcp raises OSError on closed/unreachable port", tcp_err is not None, tcp_err)

    # CORS control chars & /models/refresh block
    check("cors_allowed_origin rejects control chars",
          P.cors_allowed_origin("/v1/chat/completions", "http://127.0.0.1:8790\r\nX-Injected: 1") == "")
    check("CORS blocks /models/refresh and /v1/models/refresh",
          P.cors_origin_allowed("/models/refresh") is False
          and P.cors_origin_allowed("/v1/models/refresh") is False)

    # Dynamic realm persistence & realm normalization
    d_realm = os.path.join(TMP, "realm_dyn")
    os.makedirs(d_realm, exist_ok=True)
    orig_ad = P.ACCOUNTS_DIR
    orig_cr = P.CURRENT_REALM
    try:
        P.ACCOUNTS_DIR = d_realm
        P.CURRENT_REALM = "cn"
        P.save_persisted_realm("intl")
        P.CURRENT_REALM = "cn"
        P.load_persisted_realm()
        check("save_persisted_realm / load_persisted_realm follow dynamic ACCOUNTS_DIR",
              P.CURRENT_REALM == "intl" and P._realm_state_path().is_file(),
              (P.CURRENT_REALM, str(P._realm_state_path())))
        check("_normalize_realm_name rejects path traversal",
              P._normalize_realm_name("../../etc/passwd") is None
              and P._models_cache_path("../../evil") == os.path.join(d_realm, "models-cache-cn.json"),
              (P._normalize_realm_name("../../etc/passwd"), P._models_cache_path("../../evil")))
    finally:
        P.ACCOUNTS_DIR = orig_ad
        P.CURRENT_REALM = orig_cr

    # _sanitize_restart_argv strips --panel-password
    san = P._sanitize_restart_argv([
        "qoder_proxy.py", "--port", "8790", "--panel-password", "SuperSecret123",
        "--panel-password=AnotherSecret", "--host", "127.0.0.1",
    ])
    check("_sanitize_restart_argv strips --panel-password values",
          "SuperSecret123" not in san and "AnotherSecret" not in san
          and "--panel-password" not in san and "--port" in san and "8790" in san, san)

    # sse_with_heartbeat on_cancel
    cancel_called = []
    block_ev = threading.Event()

    def _slow_gen():
        yield b"data: 1\n\n"
        block_ev.wait(5.0)
        yield b"data: 2\n\n"

    gen = P.sse_with_heartbeat(
        _slow_gen(), lambda b: None, interval=0.05,
        on_cancel=lambda: (cancel_called.append(True), block_ev.set()),
    )
    first = next(gen)
    gen.close()
    check("sse_with_heartbeat calls on_cancel on early consumer abort",
          first == b"data: 1\n\n" and len(cancel_called) == 1, (first, cancel_called))

    # H-14 source check & open_upstream 4th host reachability
    px_src = open(os.path.join(ROOT, "qoder_proxy.py"), encoding="utf-8").read()
    check("H-14 chat streaming sets committed = bool(getattr(self, '_chunked', False))",
          'committed = bool(getattr(self, "_chunked", False))' in px_src)

    # open_upstream reaches 4th host when first 3 fail
    fake_acc = A.Account({"uid": "u-failover", "realm": "intl", "accessToken": "dt-tok",
                          "expiresAt": int(time.time()) + 7200, "enabled": True})
    tried_urls = []

    def _fake_pool_req(req, **kw):
        url = req.full_url if hasattr(req, "full_url") else str(req)
        tried_urls.append(url)
        if len(tried_urls) < 4:
            raise urllib.error.URLError(ConnectionRefusedError("connect refused"))
        return _FakeResp(200, b"ok")

    d_fo = os.path.join(TMP, "failover")
    os.makedirs(d_fo, exist_ok=True)
    fake_pool_fo = A.AccountPool(d_fo, log=lambda *a: None)
    fake_pool_fo.accounts = [fake_acc]
    P._reset_gateway_host_health()
    fake_sess = types.SimpleNamespace(headers=lambda *a, **kw: {"Content-Type": "application/json"})
    with mock.patch.object(P, "POOL", fake_pool_fo), \
            mock.patch.object(P, "_get_cosy_session", lambda acc: fake_sess), \
            mock.patch.object(P.qoder_http_pool, "open_request", side_effect=_fake_pool_req), \
            mock.patch.object(P, "validate_public_http_url", lambda u: u), \
            mock.patch.object(P, "_resolve_host_addrs", lambda h, p, timeout=3.0: [("1.2.3.4", p)]), \
            mock.patch.object(P.time, "sleep", lambda s: None):
        try:
            r_fo, _, _ = P.open_upstream({"model": "auto", "messages": [{"role": "user", "content": "hi"}]}, target_realm="intl")
            r_fo.close()
        except Exception as exc:
            tried_urls.append("EXC:" + repr(exc))
    P._reset_gateway_host_health()
    check("open_upstream reaches all 4 intl hosts on host failover",
          len(tried_urls) == 4 and all(not u.startswith("EXC:") for u in tried_urls), tried_urls)

    # Live loopback HTTP checks: /usage/remaining "at" key, CSRF on side-effecting GET, early 401 body drain
    d_srv = os.path.join(TMP, "srv")
    os.makedirs(d_srv, exist_ok=True)
    usg_log = os.path.join(d_srv, "usage.jsonl")
    with open(usg_log, "w", encoding="utf-8") as fh:
        fh.write(json.dumps({"at": time.time(), "account": "u-rem-01", "total_tokens": 1234, "credit": 10.0, "model": "Auto"}) + "\n")
    pw_b = ST.set_panel_password(d_srv, "ServerPass!Batch2Test")
    srv_panel = ST.PanelSessions(d_srv)
    srv_tok = srv_panel.create(pw_b)
    ST.set_api_keys(d_srv, [{"id": "k1", "name": "k1", "key": "qd-valid-key-9999"}])
    srv_pool = A.AccountPool(d_srv, log=lambda *a: None)
    acc_rem = A.Account({"uid": "u-rem-01", "realm": "cn", "accessToken": "dt-rem", "enabled": True})
    acc_rem.credits = {"remain": 100, "remain_effective": 100}
    srv_pool.accounts = [acc_rem]

    with mock.patch.object(P, "ACCOUNTS_DIR", d_srv), \
            mock.patch.object(P, "USAGE_DIR", d_srv), \
            mock.patch.object(P, "USAGE_LOG", usg_log), \
            mock.patch.object(P, "PANEL", srv_panel), \
            mock.patch.object(P, "POOL", srv_pool):
        httpd = P.ThreadingHTTPServer(("127.0.0.1", 0), P.Handler)
        port = httpd.server_address[1]
        t_srv = threading.Thread(target=httpd.serve_forever, daemon=True)
        t_srv.start()
        try:
            # 1) /usage/remaining reads "at"
            c1 = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            c1.request("GET", "/usage/remaining", headers={"X-Panel-Token": srv_tok})
            r1 = c1.getresponse()
            j1 = json.loads(r1.read().decode("utf-8"))
            c1.close()
            rows_rem = j1.get("rows") or []
            check("GET /usage/remaining reads 'at' timestamps from usage.jsonl",
                  r1.status == 200 and len(rows_rem) == 1
                  and rows_rem[0].get("used_24h_tokens") == 1234
                  and rows_rem[0].get("used_24h_credit") == 10.0, j1)

            # 2) CSRF blocks cross-origin side-effecting GETs
            csrf_ok = True
            for p_csrf in ("/credits/probe", "/accounts/credits/usage", "/update/check?force=1", "/diag/vm?force=1"):
                cc = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                cc.request("GET", p_csrf, headers={
                    "Cookie": "qoder_panel_session=" + srv_tok,
                    "Origin": "https://evil.example",
                    "Sec-Fetch-Site": "cross-site",
                })
                rc = cc.getresponse()
                rc.read()
                cc.close()
                if rc.status != 403:
                    csrf_ok = False
            check("Side-effecting GET endpoints reject cross-origin requests with 403", csrf_ok)

            # 3) Early 401 with unread POST body returns clean 401 JSON (no WinError 10053 reset)
            c3 = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            big_body = json.dumps({"model": "auto", "messages": [{"role": "user", "content": "x" * 16384}]}).encode("utf-8")
            c3.request("POST", "/v1/chat/completions", body=big_body, headers={
                "Content-Type": "application/json",
                "Authorization": "Bearer wrong-key",
            })
            r3 = c3.getresponse()
            b3 = r3.read()
            c3.close()
            check("Early 401 on POST with 16KB body delivers clean 401 JSON without TCP RST",
                  r3.status == 401 and b"error" in b3, (r3.status, b3[:120]))
        finally:
            httpd.shutdown()
            httpd.server_close()

    # =========================================================================
    # 5. qoder_accounts: credits-source, session_dead save, unavailable bucket,
    #    UTC RFC3339, dirty-gen refresher, smooth WRR, expiring-first, OAuth
    # =========================================================================
    print("[B2-5] qoder_accounts: persistence, buckets, UTC, refresher race, WRR, OAuth")
    d_acc = os.path.join(TMP, "accounts")
    os.makedirs(d_acc, exist_ok=True)
    cs_ths = [threading.Thread(target=A.save_credits_source, args=(d_acc, "cn" if i % 2 == 0 else "intl", "https://h%d" % i, "/p"))
              for i in range(10)]
    for th in cs_ths:
        th.start()
    for th in cs_ths:
        th.join(timeout=10.0)
    cs_loaded = A.load_credits_sources(d_acc)
    check("save_credits_source concurrent writes produce valid JSON without .tmp leftovers",
          "cn" in cs_loaded and "intl" in cs_loaded
          and not any(n.endswith(".tmp") for n in os.listdir(d_acc)))

    # session_dead persists enabled=False to disk
    acc_dead = A.Account({"uid": "u-dead-persist", "realm": "cn", "accessToken": "dt-x", "refreshToken": "drt-x", "enabled": True})
    acc_dead.save(d_acc)
    dead_http_err = urllib.error.HTTPError("https://openapi.qoder.com.cn/refresh", 401, "Unauthorized", {}, io.BytesIO(b'{"code":"TOKEN_EXPIRE"}'))
    with mock.patch.object(A, "http_json", side_effect=dead_http_err):
        ok_ref = acc_dead._post_token("https://openapi.qoder.com.cn/refresh", {}, "device")
    reloaded_dead = json.load(open(acc_dead.path, encoding="utf-8"))
    check("_post_token persists enabled=False to disk on session_dead (TOKEN_EXPIRE)",
          ok_ref is False and acc_dead.enabled is False and reloaded_dead.get("enabled") is False, reloaded_dead.get("enabled"))

    # Unavailable quota bucket excluded from fetch_credits remain/size
    acc_bkt = A.Account({"uid": "u-bkt", "realm": "cn", "accessToken": "dt-b", "enabled": True})
    fake_quota_resp = {
        "userQuota": {"used": 100, "total": 1000, "available": True},
        "addOnQuota": {"used": 0, "total": 5000, "available": False},
    }
    with mock.patch.object(A, "http_json", return_value=fake_quota_resp):
        cr_res = acc_bkt.fetch_credits()
    check("fetch_credits excludes unavailable buckets (available=False) from remain/size",
          cr_res.get("ok") and acc_bkt.credits.get("remain") == 900 and acc_bkt.credits.get("size") == 1000,
          acc_bkt.credits)

    # UTC RFC3339 parsing
    ts_utc = A._parse_rfc3339_epoch("2026-01-01T00:00:00Z")
    ts_plus8 = A._parse_rfc3339_epoch("2026-01-01T08:00:00+08:00")
    check("_parse_rfc3339_epoch parses Z as exact UTC epoch (1767225600) and respects offsets",
          ts_utc == 1767225600 and ts_plus8 == 1767225600, (ts_utc, ts_plus8))

    # CreditsUsageRefresher dirty-gen race
    acc_ref = A.Account({"uid": "u-race", "realm": "cn", "accessToken": "dt-r", "enabled": True})
    fake_pool_r = types.SimpleNamespace(accounts=[acc_ref])
    ref_holder = {}

    def _racy_fetcher(a):
        # Simulate another request marking the same account used while fetch is in flight!
        ref_holder["r"].mark_used(a.uid)
        return {"ok": True}

    r_ref = A.CreditsUsageRefresher(fake_pool_r, interval_seconds=30, fetcher=_racy_fetcher)
    ref_holder["r"] = r_ref
    r_ref.mark_used("u-race")
    r_ref.tick_once()
    check("CreditsUsageRefresher keeps credits_pending=True when mark_used arrives mid-fetch",
          acc_ref.credits_pending is True and acc_ref.credits_refresh_state == "pending",
          (acc_ref.credits_pending, acc_ref.credits_refresh_state))

    # Smooth weighted round-robin non-divergence
    pool_w = A.AccountPool(d_acc, log=lambda *a: None)
    now_t = time.time()
    a_soon = A.Account({"uid": "u-soon", "realm": "cn", "accessToken": "t", "enabled": True})
    a_soon.expiring_window_days = 7
    a_soon.credits = {"packages": [{"name": "p", "remain": 100, "expires_at": now_t + 1 * 86400}]}  # weight 7
    a_late = A.Account({"uid": "u-late", "realm": "cn", "accessToken": "t", "enabled": True})
    a_late.expiring_window_days = 7
    a_late.credits = {"packages": [{"name": "p", "remain": 100, "expires_at": now_t + 6 * 86400}]}  # weight 2
    picks = [pool_w._weighted_pick([a_soon, a_late]).uid for _ in range(18)]
    check("_weighted_pick smooth WRR picks both candidates proportionally without starving lower weight",
          picks.count("u-soon") == 14 and picks.count("u-late") == 4, (picks.count("u-soon"), picks.count("u-late")))

    # _pick_expiring_first skips ready() on non-expiring accounts
    ready_calls = []
    a_nonexp = A.Account({"uid": "u-nonexp", "realm": "cn", "accessToken": "t", "enabled": True, "expiringWindowDays": 7})
    a_nonexp.credits = {"packages": [{"name": "p", "remain": 100, "expires_at": now_t + 30 * 86400}]}
    a_nonexp.ready = lambda **kw: (ready_calls.append("nonexp") or True)
    pool_w.accounts = [a_nonexp]
    res_exp = pool_w._pick_expiring_first(realm="cn")
    check("_pick_expiring_first checks in_expiring_window() before ready() (no wasted refresh)",
          res_exp is None and ready_calls == [], (res_exp, ready_calls))

    # OAuth state entropy, pruning & expected_uid non-persistence
    d_oauth = os.path.join(TMP, "oauth")
    os.makedirs(d_oauth, exist_ok=True)
    pool_o = A.AccountPool(d_oauth, log=lambda *a: None)
    pool_o.logins["expired-old"] = {"created": time.time() - 99999}
    s_o = pool_o.start_login(realm="cn")
    check("start_login generates cryptographic state and prunes expired sessions",
          s_o["state"].startswith("qd-") and len(s_o["state"]) >= 20
          and not s_o["state"][3:].isdigit() and "expired-old" not in pool_o.logins, s_o["state"])

    fake_poll_resp = mock.MagicMock()
    fake_poll_resp.__enter__.return_value = fake_poll_resp
    fake_poll_resp.status = 200
    fake_poll_resp.read.return_value = json.dumps({"token": "dt-wrong", "refresh_token": "drt-wrong", "user_id": "u-wrong-99"}).encode("utf-8")
    fake_opener = mock.Mock(open=mock.Mock(return_value=fake_poll_resp))
    with mock.patch.object(A, "_opener_for_request", return_value=fake_opener), \
            mock.patch.object(A, "http_json", return_value={"id": "u-wrong-99", "name": "WrongUser"}):
        pr_o = pool_o.poll_login(s_o["state"], expected_uid="u-target-1")
    check("poll_login(expected_uid=...) rejects mismatched account WITHOUT persisting to pool or disk",
          pr_o.get("status") == "account_mismatch" and pr_o.get("got_uid") == "u-wrong-99"
          and pool_o.get("u-wrong-99") is None
          and not os.path.exists(os.path.join(d_oauth, "u-wrong-99.json")),
          (pr_o, pool_o.get("u-wrong-99"), os.listdir(d_oauth)))

    # =========================================================================
    # 6. qoder_routing, qoder_scheduler, qoder_tasks, qoder_pricing, qoder_images, qoder_agents
    # =========================================================================
    print("[B2-6] routing, scheduler, tasks, pricing, images, agents")
    # Routing preview allow_refresh=False & lazy tier candidates
    preview_flags = []
    tier2_ready_called = []

    class _RtAcc:
        def __init__(self, uid, cb):
            self.uid = uid
            self.nickname = uid
            self.realm = "cn"
            self.group = ""
            self.enabled = True
            self.access_token = "tok"
            self._cb = cb

        def ready(self, model=None, allow_refresh=True):
            self._cb(allow_refresh)
            return True

    r_a1 = _RtAcc("u1", lambda f: preview_flags.append(f))
    r_a2 = _RtAcc("u2", lambda f: tier2_ready_called.append(f))
    rt_cfg = {
        "configured": True, "board_enabled": True, "rules": [],
        "policy": {"strategy": "round-robin", "session_affinity": True},
        "tiers": [
            {"id": "t1", "name": "T1", "accounts": ["u1"], "weights": {}},
            {"id": "t2", "name": "T2", "accounts": ["u2"], "weights": {}},
        ],
    }
    RT.preview(d_acc, [r_a1], "Auto", config=rt_cfg, fallback_realm="cn")
    check("qoder_routing.preview() passes allow_refresh=False", preview_flags == [False], preview_flags)
    dec_rt = RT.resolve(d_acc, [r_a1, r_a2], "Auto", config=rt_cfg)
    rows_rt, tier_rt = RT.candidates(types.SimpleNamespace(accounts=[r_a1, r_a2]), dec_rt, "cn", "Auto")
    check("qoder_routing.candidates() evaluates tiers lazily without calling ready() on standby tier",
          [a.uid for a in rows_rt] == ["u1"] and tier_rt["id"] == "t1" and tier2_ready_called == [],
          ([a.uid for a in rows_rt], tier2_ready_called))

    # Scheduler: cron steps, same-minute coalescing, jitter=0, _fired pruning, set_enabled, next_run_time
    check("cron rejects step<=0", SC.Scheduler._cron_field("*/0", 0, 59) is None and SC.Scheduler._cron_field("*/-2", 0, 59) is None)
    check("cron step offsets relative to range start ('9/6' and '5-20/3')",
          SC.Scheduler._cron_field("9/6", 0, 23) == {9, 15, 21}
          and SC.Scheduler._cron_field("5-20/3", 0, 59) == {5, 8, 11, 14, 17, 20},
          (SC.Scheduler._cron_field("9/6", 0, 23), SC.Scheduler._cron_field("5-20/3", 0, 59)))

    d_sched = os.path.join(TMP, "sched")
    os.makedirs(d_sched, exist_ok=True)
    sc_pool = A.AccountPool(d_sched, log=lambda *a: None)
    sc = SC.Scheduler(sc_pool, state_dir=d_sched)
    st_sc = sc.set_schedule(checkin_times="21:00", keepalive_times="21:00", cron="", jitter_secs=0)
    check("scheduler preserves jitter_secs=0", st_sc["jitter_secs"] == 0, st_sc["jitter_secs"])
    occ_same = sc._occurrences(0)
    check("same-minute checkin+keepalive coalesces into single combined occurrence",
          len(occ_same) == 1 and "签到期 21:00" in occ_same[0][1] and "保活期 21:00" in occ_same[0][1], occ_same)
    stale_fired_ts = time.time() - 10 * 86400
    recent_fired_ts = time.time() - 60
    sc._fired = {stale_fired_ts: True, recent_fired_ts: True}
    sc._next_target()
    check("_next_target prunes expired _fired entries",
          stale_fired_ts not in sc._fired and recent_fired_ts in sc._fired, sc._fired)
    sc.set_enabled(False)
    check("set_enabled updates and persists enabled state", sc.enabled is False)
    sc.next_run_time = None
    sc._run_cycle("test", SC.CYCLE_MANUAL)
    check("_run_cycle refreshes next_run_time", bool(sc.next_run_time), sc.next_run_time)

    # run_keepalive includes disabled account with checkin_when_disabled=True
    ka_calls = []
    a_dis_yes = A.Account({"uid": "u-dy", "realm": "cn", "accessToken": "dt-1", "enabled": False,
                           "checkinWhenDisabled": True, "expiresAt": int(time.time()) + 60})
    a_dis_no = A.Account({"uid": "u-dn", "realm": "cn", "accessToken": "dt-2", "enabled": False,
                          "checkinWhenDisabled": False, "expiresAt": int(time.time()) + 60})
    a_dis_yes.refresh = lambda: (ka_calls.append("dy") or True)
    a_dis_no.refresh = lambda: (ka_calls.append("dn") or True)
    with mock.patch.object(TK.time, "sleep", lambda s: None):
        TK.run_keepalive(types.SimpleNamespace(accounts=[a_dis_yes, a_dis_no]), force=False)
    check("run_keepalive refreshes disabled account with checkin_when_disabled=True and skips False",
          ka_calls == ["dy"], ka_calls)

    # Pricing longest-prefix match
    check("qoder_pricing.price_for prefers longer alias 'deepseek-v4-pro' over 'deepseek'",
          PR.price_for("deepseek-v4-pro-0731") == PR.price_for("deepseek-v4-pro")
          and PR.price_for("deepseek-v4-pro-0731") != PR.price_for("deepseek"),
          (PR.price_for("deepseek-v4-pro-0731"), PR.price_for("deepseek-v4-pro"), PR.price_for("deepseek")))

    # qoder_images does not import/use warnings.catch_warnings
    img_src = open(os.path.join(ROOT, "qoder_images.py"), encoding="utf-8").read()
    check("qoder_images does not mutate global warnings.filters via catch_warnings",
          "catch_warnings" not in img_src)

    # qoder_agents atomic write uses mkstemp (no fixed .qagent.tmp) and has _STATE_LOCK
    d_ag = os.path.join(TMP, "agents")
    os.makedirs(d_ag, exist_ok=True)
    ag_file = os.path.join(d_ag, "cfg.json")
    AG._atomic_write_bytes(ag_file, b'{"ok":true}')
    check("qoder_agents _atomic_write_bytes writes cleanly with no .tmp leftover and _STATE_LOCK exists",
          open(ag_file, "rb").read() == b'{"ok":true}' and hasattr(AG, "_STATE_LOCK")
          and not any(".tmp" in n for n in os.listdir(d_ag)))

    # =========================================================================
    # 7. qoder_webtools, qoder_anthropic, qoder_anthropic_web, qoder_web_response
    # =========================================================================
    print("[B2-7] webtools, anthropic, anthropic_web, web_response")
    # _pinned_open raises HTTPError on >=400
    class _Fake403Conn:
        def __init__(self, host, port, pinned):
            self.sent_headers = None

        def request(self, method, path, body=None, headers=None):
            self.sent_headers = dict(headers or {})

        def getresponse(self):
            r = mock.Mock()
            r.status = 403
            r.headers = http.client.HTTPMessage()
            r.read = lambda n=None: b"Access Denied"
            return r

        def close(self):
            pass

    wt_http_err = None
    with mock.patch.object(WT, "check_url", return_value=(True, "")), \
            mock.patch.object(WT, "_resolve_public_ip", return_value=("93.184.216.34", "")), \
            mock.patch.object(WT, "_PinnedHTTPSConnection", _Fake403Conn):
        try:
            WT._pinned_open("https://example.com/blocked")
        except urllib.error.HTTPError as exc:
            wt_http_err = exc
    check("H-15 _pinned_open raises HTTPError on HTTP 403 instead of returning 200-like response",
          wt_http_err is not None and wt_http_err.code == 403, wt_http_err)

    ddg_hdrs = {}

    def _fake_ddg_open(url, data=None, headers=None):
        ddg_hdrs.update(headers or {})
        m = mock.MagicMock()
        m.__enter__.return_value = m
        m.read.return_value = b""
        return m

    with mock.patch.object(WT, "_open", side_effect=_fake_ddg_open):
        WT._search_duckduckgo("python", 3)
    check("_search_duckduckgo sets Content-Type: application/x-www-form-urlencoded",
          ddg_hdrs.get("Content-Type") == "application/x-www-form-urlencoded", ddg_hdrs)

    # qoder_anthropic validations & streaming edge cases
    base_msg = [{"role": "user", "content": "hi"}]
    check("validate_request rejects bool/float max_tokens and invalid stop_sequences",
          AN.validate_request({"messages": base_msg, "max_tokens": True})[0] is False
          and AN.validate_request({"messages": base_msg, "max_tokens": 1.5})[0] is False
          and AN.validate_request({"messages": base_msg, "max_tokens": 10, "stop_sequences": "END"})[0] is False
          and AN.validate_request({"messages": base_msg, "max_tokens": 10, "stop_sequences": [123]})[0] is False
          and AN.validate_request({"messages": base_msg, "max_tokens": 10, "stop_sequences": ["END"]})[0] is True)

    dict_arg_msg = AN.chat_to_messages({
        "choices": [{
            "finish_reason": "tool_calls",
            "message": {"tool_calls": [{"id": "t1", "function": {"name": "calc", "arguments": {"x": 42}}}]},
        }],
    })
    check("chat_to_messages preserves dict arguments instead of dropping to {}",
          dict_arg_msg["content"][0]["input"] == {"x": 42}, dict_arg_msg["content"])

    # Streaming: 1-based tool index + missing index on 2nd tool does not collide
    stream_lines = [
        b'data: ' + json.dumps({"choices": [{"delta": {"tool_calls": [{"index": 1, "id": "call_1", "function": {"name": "t1", "arguments": "{\"a\":1}"}}]}}]}).encode() + b'\n\n',
        b'data: ' + json.dumps({"choices": [{"delta": {"tool_calls": [{"id": "call_2", "function": {"name": "t2", "arguments": "{\"k\":2}"}}]}}]}).encode() + b'\n\n',
        b'data: ' + json.dumps({"choices": [{"delta": {}, "finish_reason": "tool_calls"}]}).encode() + b'\n\n',
        b'data: [DONE]\n\n',
    ]
    an_events = [json.loads(ev.decode("utf-8").split("\ndata: ", 1)[1])
                 for ev in AN.stream_anthropic_events(stream_lines, model="m")
                 if b"\ndata: " in ev]
    started_tools = [e["content_block"]["name"] for e in an_events
                     if e.get("type") == "content_block_start" and e["content_block"].get("type") == "tool_use"]
    tool_deltas = [e["delta"]["partial_json"] for e in an_events
                   if e.get("type") == "content_block_delta" and e["delta"].get("type") == "input_json_delta"]
    check("stream_anthropic_events avoids 1-based index collision when 2nd tool omits index",
          started_tools == ["t1", "t2"] and '{"a":1}' in "".join(tool_deltas) and '{"k":2}' in "".join(tool_deltas),
          (started_tools, tool_deltas))

    # qoder_anthropic_web accepts client-added cache_control on deferred server_tool_use
    batch_id = AW._DEFERRED_PREFIX + "testbatch"
    stu_block = {"type": "server_tool_use", "id": batch_id + "_0", "name": "web_search", "input": {"query": "hi"}}
    sess = AW.WebRequest({"model": "claude", "tools": [{"type": "web_search_20250305", "name": "web_search"}], "messages": []},
                         scope="k:cn", accounts_dir=d_set)
    fake_batch = types.SimpleNamespace(
        id=batch_id, expires_at=time.monotonic() + 300,
        scope="k:cn", model="claude", limits=dict(sess.limits),
        filters=sess.evidence.tool_filters, client_ids={"toolu_c1"},
        blocks=[stu_block],
    )
    with AW._deferred_lock:
        AW._deferred[batch_id] = fake_batch
    try:
        stu_with_cc = dict(stu_block, cache_control={"type": "ephemeral"})
        msgs_ok = [
            {"role": "assistant", "content": [
                {"type": "tool_use", "id": "toolu_c1", "name": "local_fn", "input": {}},
                stu_with_cc,
            ]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_c1", "content": "ok"}]},
        ]
        _, matched_batch = sess._join_deferred(msgs_ok)
        check("qoder_anthropic_web ignores client-added cache_control on deferred server_tool_use",
              matched_batch is fake_batch)
        stu_tampered = dict(stu_block, input={"query": "evil"})
        msgs_bad = [
            {"role": "assistant", "content": [
                {"type": "tool_use", "id": "toolu_c1", "name": "local_fn", "input": {}},
                stu_tampered,
            ]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_c1", "content": "ok"}]},
        ]
        tamper_rejected = False
        try:
            sess._join_deferred(msgs_bad)
        except ValueError:
            tamper_rejected = True
        check("qoder_anthropic_web still rejects modified input on deferred server_tool_use", tamper_rejected)
    finally:
        with AW._deferred_lock:
            AW._deferred.pop(batch_id, None)

    # ResponsesWebOutput.stream_final skips SSE heartbeat comments
    captured_wr = []
    ev_out = WR.ResponsesWebOutput({"model": "m", "input": "hi"}, "m", types.SimpleNamespace(annotations=lambda t: []),
                                   write=captured_wr.append)
    frames = [
        b": ping\n\n",
        b"\n",
        b'event: response.output_text.delta\ndata: {"type":"response.output_text.delta","output_index":0,"delta":"hi"}\n\n',
    ]
    ev_out.stream_final(frames)
    check("ResponsesWebOutput.stream_final skips ': ping' comments without IndexError",
          len(captured_wr) == 1 and b"response.output_text.delta" in captured_wr[0], captured_wr)

    # =========================================================================
    # 8. qoder_wb_compat: display_map, corrupt usage, heatmap sum, password RL,
    #    poll mismatch, query/body int validation, atomic keys, scheduler toggle
    # =========================================================================
    print("[B2-8] qoder_wb_compat: display_map, usage, heatmap, password RL, ints, keys")
    saved_live = CAT.live_display_names()
    try:
        CAT.register_live_display_names([("Kimi-K9-LiveTest", "kmodel_live_test")])
        dmap = WB._model_display_map(types.SimpleNamespace(qoder_catalog=CAT))
        check("_model_display_map maps upstream key -> display name (not inverted)",
              dmap.get("kmodel_live_test") == "kimi-k9-livetest"
              and dmap.get("kimi-k9-livetest") != "kmodel_live_test",
              (dmap.get("kmodel_live_test"), dmap.get("kimi-k9-livetest")))
    finally:
        CAT.clear_live_display_names()
        if saved_live:
            CAT.register_live_display_names(list(saved_live.items()))

    d_wb = os.path.join(TMP, "wb")
    os.makedirs(d_wb, exist_ok=True)
    wb_usg = os.path.join(d_wb, "usage.jsonl")
    with open(wb_usg, "w", encoding="utf-8") as fh:
        fh.write(json.dumps({
            "at": time.time(), "model": "Auto", "prompt_tokens": "bad",
            "completion_tokens": None, "total_tokens": "oops", "credit": "NaN", "realm": "cn",
        }) + "\n")
        fh.write(json.dumps({
            "at": time.time(), "model": "Auto", "prompt_tokens": 50,
            "completion_tokens": 25, "total_tokens": 75, "credit": 0.5, "realm": "intl",
        }) + "\n")

    today_iso = WB._local_day(time.time())
    acc_cn_h = A.Account({"uid": "u-cn-h", "realm": "cn", "accessToken": "t", "enabled": True})
    acc_cn_h._credit_usage_cache = (time.time(), {"ok": True, "daily": [{"date": today_iso, "value": 10.0}]})
    acc_gl_h = A.Account({"uid": "u-gl-h", "realm": "intl", "accessToken": "t", "enabled": True})
    acc_gl_h._credit_usage_cache = (time.time(), {"ok": True, "daily": [{"date": today_iso, "value": 25.0}]})
    acc_cn_h.save(d_wb)
    acc_gl_h.save(d_wb)

    wb_pool = A.AccountPool(d_wb, log=lambda *a: None)
    wb_pool.load()
    # Attach heatmap cache to loaded pool accounts
    for a_i in wb_pool.accounts:
        if a_i.realm == "cn":
            a_i._credit_usage_cache = (time.time(), {"ok": True, "daily": [{"date": today_iso, "value": 10.0}]})
        else:
            a_i._credit_usage_cache = (time.time(), {"ok": True, "daily": [{"date": today_iso, "value": 25.0}]})

    ST.set_panel_password(d_wb, "CompatStrongPass!999")
    wb_panel = ST.PanelSessions(d_wb)
    wb_sched = SC.Scheduler(wb_pool, state_dir=d_wb)

    wb_px = types.SimpleNamespace(
        __file__=P.__file__, VERSION=P.VERSION, CURRENT_REALM="cn",
        AUTO_REALM_ENABLED=False, NETWORK_AUTH_REQUIRED=False,
        ACCOUNTS_DIR=d_wb, USAGE_DIR=d_wb, USAGE_LOG=wb_usg,
        STARTED_AT=time.time(), CHECKIN_MIN_GAP=0, CREDITS_USAGE_REFRESHER=None,
        POOL=wb_pool, PANEL=wb_panel, SCHEDULER=wb_sched,
        _lock=threading.Lock(), _login_lock=threading.Lock(), _login_attempts={},
        _models_cache={}, _offline_models_cache={},
        _usage=P._empty_stats(), _empty_stats=P._empty_stats,
        qoder_accounts=A, qoder_activity=P.qoder_activity,
        qoder_pricing=PR, qoder_settings=ST, qoder_catalog=CAT, qoder_agents=AG,
        configured_keys=lambda: ST.api_keys(d_wb),
        exclusive_realm=lambda m: "",
        fetch_models=lambda realm="cn", force=False: [],
        model_entry=P.model_entry,
        _traffic_guard_mode=lambda: "off",
        _PREFIX_SESSION_CACHE=None,
    )

    with WB._USAGE_CACHE_LOCK:
        WB._USAGE_CACHE["size"] = -1
    loaded_rows = WB._load_usage_rows(wb_px)
    check("_load_usage_rows tolerates malformed numeric fields without raising",
          len(loaded_rows) == 2 and loaded_rows[0]["prompt_tokens"] == 0 and loaded_rows[0]["credit"] is None
          and loaded_rows[1]["total_tokens"] == 75, loaded_rows)

    with WB._HEATMAP_LOCK:
        WB._HEATMAP_CACHE.clear()
    all_hm = WB._cached_official_daily_credits(wb_px, None)
    check("_cached_official_daily_credits(ui_realm=None) sums BOTH cn and global heatmaps",
          abs(all_hm.get(today_iso, 0.0) - 35.0) < 1e-6, all_hm)

    class _DummyH:
        def __init__(self, body=None, ip="127.0.0.1"):
            self.client_address = (ip, 12345)
            self.headers = {}
            raw = json.dumps(body).encode("utf-8") if body is not None else b""
            if body is not None:
                self.headers["Content-Length"] = str(len(raw))
            self.rfile = io.BytesIO(raw)
            self.status = None
            self.payload = None

        def _panel_ok(self):
            return True

        def _panel_token(self):
            return "tok"

        def _client_is_loopback(self):
            return True

        def _json(self, code, data, extra_headers=None, close_connection=False):
            self.status = code
            self.payload = data

    # Password change rate limiting (5 failures -> 6th returns 429)
    with mock.patch.object(WB.time, "sleep", lambda s: None):
        pw_codes = []
        for _ in range(6):
            hh = _DummyH(body={"current": "WrongPass!123456", "new": "NewStrongPass!12345"}, ip="10.9.9.9")
            WB.handle_api(wb_px, hh, "POST", "/api/panel/password", {})
            pw_codes.append(hh.status)
    check("POST /api/panel/password rate-limits brute force (403 x5 -> 429)",
          pw_codes[:5] == [403] * 5 and pw_codes[5] == 429, pw_codes)

    # Invalid query/body ints return 400 (never 500), huge force-cooling clamps safely
    h_bad_days = _DummyH()
    WB.handle_api(wb_px, h_bad_days, "GET", "/api/stats/daily", {"days": ["not-an-int"]})
    h_bad_page = _DummyH()
    WB.handle_api(wb_px, h_bad_page, "GET", "/api/logs", {"page": ["abc"]})
    h_bad_cool = _DummyH(body={"minutes": "abc"})
    WB.handle_api(wb_px, h_bad_cool, "POST", "/api/accounts/u-cn-h/force-cooling", {})
    h_huge_cool = _DummyH(body={"duration_seconds": 10 ** 15})
    WB.handle_api(wb_px, h_huge_cool, "POST", "/api/accounts/u-cn-h/force-cooling", {})
    check("Invalid query/body ints return 400 and huge force-cooling clamps without OverflowError",
          h_bad_days.status == 400 and h_bad_page.status == 400
          and h_bad_cool.status == 400 and h_huge_cool.status == 200,
          (h_bad_days.status, h_bad_page.status, h_bad_cool.status, h_huge_cool.status))

    # Scheduler toggle uses set_enabled
    set_en_calls = []
    orig_se = wb_sched.set_enabled
    wb_sched.set_enabled = lambda want, **kw: (set_en_calls.append(want) or orig_se(want, **kw))
    h_tog = _DummyH(body={"enabled": False})
    WB.handle_api(wb_px, h_tog, "POST", "/api/scheduler/toggle", {})
    check("POST /api/scheduler/toggle delegates to locked SCHEDULER.set_enabled()",
          h_tog.status == 200 and set_en_calls == [False] and wb_sched.enabled is False,
          (h_tog.status, set_en_calls, wb_sched.enabled))

    # /api/auth/poll with real AccountPool rejects mismatched uid WITHOUT persisting
    h_as = _DummyH(body={"realm": "cn", "uid": "u-cn-h"})
    WB.handle_api(wb_px, h_as, "POST", "/api/auth/start", {})
    st_id = h_as.payload["state"]
    fake_poll2 = mock.MagicMock()
    fake_poll2.__enter__.return_value = fake_poll2
    fake_poll2.status = 200
    fake_poll2.read.return_value = json.dumps({"token": "dt-m2", "refresh_token": "drt-m2", "user_id": "u-intruder-77"}).encode("utf-8")
    with mock.patch.object(A, "_opener_for_request", return_value=mock.Mock(open=mock.Mock(return_value=fake_poll2))), \
            mock.patch.object(A, "http_json", return_value={"id": "u-intruder-77", "name": "Intruder"}):
        h_ap = _DummyH()
        WB.handle_api(wb_px, h_ap, "GET", "/api/auth/poll", {"state": [st_id], "realm": ["cn"]})
    check("/api/auth/poll account_mismatch never writes mismatched account to pool or disk",
          h_ap.status == 200 and h_ap.payload.get("status") == "account_mismatch"
          and wb_pool.get("u-intruder-77") is None
          and not os.path.exists(os.path.join(d_wb, "u-intruder-77.json")),
          (h_ap.payload, wb_pool.get("u-intruder-77")))

finally:
    shutil.rmtree(TMP, ignore_errors=True)

finish()
