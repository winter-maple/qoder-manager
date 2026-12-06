# -*- coding: utf-8 -*-
"""Batch 4 regressions: concurrency locks, proxy isolation, and hot-path disk I/O optimization."""
import builtins
import io
import json
import os
import ssl
import sys
import tempfile
import threading
import time
import types
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _suite_head import ROOT, bootstrap, check, declare_suite, finish

P, A = bootstrap()
import qoder_activity as ACT       # noqa: E402
import qoder_admin as ADM          # noqa: E402
import qoder_http_pool as HP       # noqa: E402
import qoder_keepalive as KA       # noqa: E402
import qoder_scheduler as SCH      # noqa: E402
import qoder_settings as ST        # noqa: E402
import qoder_tasks as TSK          # noqa: E402
import qoder_traffic_guard as TG   # noqa: E402
import qoder_wb_compat as WB       # noqa: E402
import qoder_webtools as WT        # noqa: E402

declare_suite(__file__, [
    "qoder_accounts.py",
    "qoder_keepalive.py",
    "qoder_webtools.py",
    "qoder_traffic_guard.py",
    "qoder_settings.py",
    "qoder_activity.py",
    "qoder_admin.py",
    "qoder_scheduler.py",
    "qoder_tasks.py",
    "qoder_http_pool.py",
    "qoder_wb_compat.py",
    "qoder_proxy.py",
])


# ---------------------------------------------------------------- 1) Account refresh lock, ready/count_ready, proxy scope, save & 404 cap
print("[1] qoder_accounts: refresh lock coalescing, read-only count_ready, proxy isolation & 404 cap")
_acc = A.Account({
    "uid": "u-refresh-race",
    "realm": "cn",
    "accessToken": "dt-old",
    "refreshToken": "drt-1",
    "expiresAt": int(time.time()) + 60,  # <= 240s triggers proactive refresh
})
_refresh_calls = []
_refresh_gate = threading.Event()


def _fake_refresh_http(url, data=None, method="POST", headers=None, timeout=30, retries=0):
    _refresh_calls.append(url)
    time.sleep(0.05)
    return {"token": "dt-fresh", "refresh_token": "drt-2", "expires_in": 86400000}


with mock.patch.object(A, "http_json", side_effect=_fake_refresh_http):
    _results = []

    def _worker():
        _results.append(_acc.ready())

    _threads = [threading.Thread(target=_worker) for _ in range(8)]
    for _t in _threads:
        _t.start()
    for _t in _threads:
        _t.join(5.0)

check("8 concurrent near-expiry Account.ready() calls coalesce into exactly 1 refresh()",
      len(_refresh_calls) == 1 and all(_results) and _acc.access_token == "dt-fresh",
      (len(_refresh_calls), _results, _acc.access_token))

# ready() must return False when proactive refresh gets session_dead (401 TOKEN_EXPIRE)
_acc_dead = A.Account({
    "uid": "u-dead-refresh",
    "realm": "cn",
    "accessToken": "dt-old",
    "refreshToken": "drt-dead",
    "expiresAt": int(time.time()) + 60,
})


def _fake_dead_refresh(url, **kw):
    raise A.urllib.error.HTTPError(
        url, 401, "Unauthorized", {}, io.BytesIO(b'{"code":"TOKEN_EXPIRE"}'))


with mock.patch.object(A, "http_json", side_effect=_fake_dead_refresh):
    _dead_ready = _acc_dead.ready()
check("Account.ready() returns False when proactive refresh marks account session_dead",
      _dead_ready is False and _acc_dead.enabled is False, (_dead_ready, _acc_dead.enabled))

# count_ready() defaults to allow_refresh=False (never blocks /health on network refresh)
with tempfile.TemporaryDirectory(prefix="p4-pool-") as _tmp:
    _pool = A.AccountPool(_tmp, log=lambda *a, **k: None)
    _near = A.Account({
        "uid": "u-near", "realm": "cn", "accessToken": "dt-1",
        "refreshToken": "drt-1", "expiresAt": int(time.time()) + 60,
    })
    _exp = A.Account({
        "uid": "u-exp", "realm": "cn", "accessToken": "dt-2",
        "refreshToken": "drt-2", "expiresAt": int(time.time()) - 60,
    })
    _pool.accounts.extend([_near, _exp])
    with mock.patch.object(A, "http_json", side_effect=AssertionError("count_ready must not call network")):
        _cr = _pool.count_ready("cn")
        _gv = ADM.groups_view(_pool.accounts)
        _ov = ADM.build_overview([], _pool.accounts)
    check("count_ready() / qoder_admin read-only views never trigger network refresh",
          _cr == 1 and _gv[0]["ready"] == 1
          and sum(1 for r in _ov["accounts"] if r["ready"]) == 1,
          (_cr, _gv, _ov["accounts"]))

# probe_credits_endpoints & _other_realm_quota_hint must run inside account_proxy_scope(self)
_proxied = A.Account({
    "uid": "u-proxy", "realm": "intl", "accessToken": "dt-p",
    "proxyUrl": "http://127.0.0.1:18080",
})
_seen_scopes = []


def _capture_proxy_http(url, **kw):
    _seen_scopes.append(getattr(A._ACCOUNT_PROXY_CTX, "proxy_map", None))
    return {"userQuota": {"used": 1, "total": 100}}


with mock.patch.object(A, "http_json", side_effect=_capture_proxy_http):
    _proxied.probe_credits_endpoints(limit=1)
    _proxied._other_realm_quota_hint()
check("probe_credits_endpoints and _other_realm_quota_hint both honor account_proxy_scope",
      len(_seen_scopes) == 2
      and all(isinstance(s, dict) and s.get("https") == "http://127.0.0.1:18080" for s in _seen_scopes),
      _seen_scopes)

# Account.save() atomic write leaves no .tmp artifacts
with tempfile.TemporaryDirectory(prefix="p4-save-") as _tmp:
    _saved_path = _proxied.save(_tmp)
    _files = os.listdir(_tmp)
    check("Account.save() writes valid JSON atomically with no lingering temp files",
          os.path.isfile(_saved_path) and _files == ["u-proxy.json"]
          and json.loads(open(_saved_path, encoding="utf-8").read())["uid"] == "u-proxy",
          _files)

# _OPENAPI_404 bounded cap
with A._OPENAPI_404_LOCK:
    _orig_404 = dict(A._OPENAPI_404)
    A._OPENAPI_404.clear()
try:
    for _i in range(A._OPENAPI_404_MAX + 40):
        A.mark_openapi_missing("intl", "/p/%d" % _i)
    check("_OPENAPI_404 stays bounded at <= _OPENAPI_404_MAX",
          len(A._OPENAPI_404) <= A._OPENAPI_404_MAX, len(A._OPENAPI_404))
finally:
    with A._OPENAPI_404_LOCK:
        A._OPENAPI_404.clear()
        A._OPENAPI_404.update(_orig_404)


# ---------------------------------------------------------------- 2) qoder_keepalive releases _LOCK during network send
print("[2] qoder_keepalive: tick() releases _LOCK before calling _SENDER")
with mock.patch.dict(os.environ, {"QD_CACHE_KEEPALIVE": "1",
                                  "QD_CACHE_KEEPALIVE_INTERVAL": "30",
                                  "QD_CACHE_KEEPALIVE_MAX_AGE": "600",
                                  "QD_CACHE_KEEPALIVE_MAX_CONVS": "4"}):
    KA.stop_loop()
    with KA._LOCK:
        KA._ENTRIES.clear()
    KA.observe({"model": "m", "messages": [{"role": "user", "content": "hi"}]}, "sid-1", "u1", "cn", "m")
    _at1 = KA._ENTRIES["sid-1"]["at"]
    _in_sender = threading.Event()
    _release_sender = threading.Event()

    def _blocking_sender(entry):
        _in_sender.set()
        _release_sender.wait(timeout=3.0)
        return {"prompt_tokens": 1}

    KA.configure(_blocking_sender)
    _tick_out = {}

    def _run_tick():
        _tick_out.update(KA.tick(now=_at1 + 45))

    _t_ka = threading.Thread(target=_run_tick)
    _t_ka.start()
    _entered = _in_sender.wait(timeout=2.0)
    _t0 = time.monotonic()
    _obs_ok = KA.observe({"model": "m", "messages": []}, "sid-2", "u2", "cn", "m")
    _obs_fresh = KA.observe({"model": "m", "messages": [{"role": "user", "content": "fresh"}]}, "sid-1", "u1", "cn", "m")
    _obs_elapsed = time.monotonic() - _t0
    _release_sender.set()
    _t_ka.join(3.0)
    check("observe() does not block while keepalive _SENDER is running",
          _entered and _obs_ok and _obs_fresh and _obs_elapsed < 0.2,
          (_entered, _obs_ok, _obs_elapsed))
    check("fresh observe() during in-flight ping is not clobbered by stale ping entry",
          _tick_out.get("sent") == 1
          and KA._ENTRIES["sid-1"]["payload"]["messages"][0]["content"] == "fresh",
          (_tick_out, KA._ENTRIES.get("sid-1")))


# ---------------------------------------------------------------- 3) qoder_webtools lock-free throttle sleep & single DNS resolve
print("[3] qoder_webtools: lock-free _throttle() sleep & single DNS lookup per hop")
with WT._LOCK:
    WT._LAST_AT[0] = time.time()
    WT._CACHE.clear()
_orig_min_iv = WT.MIN_INTERVAL
WT.MIN_INTERVAL = 0.25
try:
    _t_thr = threading.Thread(target=WT._throttle)
    _t_thr.start()
    time.sleep(0.03)
    _t0 = time.monotonic()
    WT._cache_put("k-fast", "v-fast")
    _got = WT._cache_get("k-fast")
    _cache_dt = time.monotonic() - _t0
    _t_thr.join(3.0)
    check("cache read/write completes immediately while another thread sleeps in _throttle()",
          _got == "v-fast" and _cache_dt < 0.08, (_got, _cache_dt))
finally:
    WT.MIN_INTERVAL = _orig_min_iv

_dns_calls = []


class _FakeConn:
    def __init__(self, host, port, pinned_ip, timeout=15):
        self.pinned_ip = pinned_ip

    def request(self, *a, **k):
        pass

    def getresponse(self):
        return types.SimpleNamespace(status=200, headers={}, read=lambda n=None: b"ok")

    def close(self):
        pass


def _fake_resolve(host):
    _dns_calls.append(host)
    return "93.184.216.34", ""


with mock.patch.object(WT, "_resolve_public_ip", side_effect=_fake_resolve), \
     mock.patch.object(WT, "_PinnedHTTPSConnection", _FakeConn):
    _resp = WT._pinned_open("https://example.com/hello")
check("_pinned_open resolves DNS once per hop (no duplicate check_url + connect lookup)",
      len(_dns_calls) == 1 and _resp.read() == b"ok", (_dns_calls, _resp.read()))


# ---------------------------------------------------------------- 4) qoder_traffic_guard Condition instant wakeup
print("[4] qoder_traffic_guard: Condition wakeup replaces 50ms busy-poll")
_tg_acc = A.Account({"uid": "u-cond", "realm": "cn", "accessToken": "dt-c"})
_lid1, _soft1 = TG.acquire_lease(_tg_acc, base_limit=1, base_gap=0.0, wait_secs=2.0)
_wake_at = [0.0]
_released_at = [0.0]
_lid2_box = []


def _waiter():
    _lid, _s = TG.acquire_lease(_tg_acc, base_limit=1, base_gap=0.0, wait_secs=2.0)
    _wake_at[0] = time.monotonic()
    _lid2_box.append((_lid, _s))


_tw = threading.Thread(target=_waiter)
_tw.start()
time.sleep(0.06)
_released_at[0] = time.monotonic()
TG.release_lease(_tg_acc, _lid1)
_tw.join(3.0)
_wakeup_ms = (_wake_at[0] - _released_at[0]) * 1000.0
if _lid2_box:
    TG.release_lease(_tg_acc, _lid2_box[0][0])
check("acquire_lease wakes promptly on release_lease via Condition (< 35ms)",
      bool(_lid2_box) and _lid2_box[0][1] is False and _wakeup_ms < 35.0,
      (_lid2_box, round(_wakeup_ms, 2)))


# ---------------------------------------------------------------- 5) qoder_settings stat-keyed load() cache
print("[5] qoder_settings: stat-keyed load() cache avoids redundant disk opens")
with tempfile.TemporaryDirectory(prefix="p4-settings-") as _tmp:
    ST.save(_tmp, {"api_keys": [{"id": "k1", "key": "sk-1"}]})
    ST._LOAD_CACHE.clear()
    _open_count = [0]
    _real_open = builtins.open

    def _counting_open(file, *args, **kwargs):
        if os.path.basename(str(file)) == "settings.json":
            _open_count[0] += 1
        return _real_open(file, *args, **kwargs)

    with mock.patch.object(builtins, "open", side_effect=_counting_open):
        _d1 = ST.load(_tmp)
        _d1["api_keys"].append({"id": "mutated"})
        _d2 = ST.load(_tmp)
        _d3 = ST.load(_tmp)
    check("repeated qoder_settings.load() opens disk only once and returns isolated copies",
          _open_count[0] == 1 and len(_d2["api_keys"]) == 1 and _d2 == _d3,
          (_open_count[0], _d2))

    # save() immediately reflects new data
    ST.save(_tmp, {"api_keys": [{"id": "k1"}, {"id": "k2"}]})
    _d4 = ST.load(_tmp)
    check("qoder_settings.save() immediately refreshes cache for subsequent load()",
          len(_d4["api_keys"]) == 2, _d4)


# ---------------------------------------------------------------- 6) qoder_proxy debounced usage-summary, tail quality_snapshot & atomic writes
print("[6] qoder_proxy: debounced usage-summary.json, O(tail) quality_snapshot & atomic saves")
with tempfile.TemporaryDirectory(prefix="p4-usage-") as _tmp:
    _orig_u = (P.USAGE_DIR, P.USAGE_LOG, P.USAGE_SUMMARY,
               P._USAGE_SUMMARY_LAST_FLUSH, P._USAGE_SUMMARY_FLUSH_INTERVAL,
               P._USAGE_SUMMARY_DIRTY)
    P.USAGE_DIR = _tmp
    P.USAGE_LOG = os.path.join(_tmp, "usage.jsonl")
    P.USAGE_SUMMARY = os.path.join(_tmp, "usage-summary.json")
    P._USAGE_SUMMARY_FLUSH_INTERVAL = 3600.0
    P._USAGE_SUMMARY_LAST_FLUSH = time.time()
    P._USAGE_SUMMARY_DIRTY = False
    try:
        for _i in range(10):
            P.record_usage("auto", {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
                           account="acct-u1", ttft_ms=100 + _i * 10, gen_ms=500)
        _jsonl_lines = [x for x in open(P.USAGE_LOG, encoding="utf-8") if x.strip()]
        _summary_written_immediately = os.path.exists(P.USAGE_SUMMARY)
        _flushed = P.flush_usage_summary(force=True)
        _summary_after_flush = os.path.exists(P.USAGE_SUMMARY)
        check("usage.jsonl writes every row while usage-summary.json is debounced until flush",
              len(_jsonl_lines) == 10 and not _summary_written_immediately
              and _flushed and _summary_after_flush,
              (len(_jsonl_lines), _summary_written_immediately, _flushed, _summary_after_flush))

        # quality_snapshot must use _tail_lines (not full-file readlines())
        with P._QUALITY_LOCK:
            P._QUALITY_CACHE["at"] = 0.0
            P._QUALITY_CACHE["data"] = None
        with mock.patch.object(P, "_tail_lines", wraps=P._tail_lines) as _tail_spy:
            _qs = P.quality_snapshot(limit=5, ttl=0)
        check("quality_snapshot uses _tail_lines and computes bounded tail metrics",
              _tail_spy.call_count == 1 and _qs["requests"] == 5 and _qs["ttft_p50_ms"] is not None,
              (_tail_spy.call_count, _qs))

        # _iter_usage_rows_window reads tail-first
        _win_rows = list(P._iter_usage_rows_window(time.time() - 60))
        check("_iter_usage_rows_window returns all 10 recent rows", len(_win_rows) == 10, len(_win_rows))
    finally:
        (P.USAGE_DIR, P.USAGE_LOG, P.USAGE_SUMMARY,
         P._USAGE_SUMMARY_LAST_FLUSH, P._USAGE_SUMMARY_FLUSH_INTERVAL,
         P._USAGE_SUMMARY_DIRTY) = _orig_u

# _bounded_cache_put enforces cap
_cap_dict = {}
for _i in range(100):
    P._bounded_cache_put(_cap_dict, "k%d" % _i, _i, max_entries=16)
check("_bounded_cache_put enforces max_entries cap", len(_cap_dict) == 16 and "k99" in _cap_dict, len(_cap_dict))


# ---------------------------------------------------------------- 7) Scheduler log_batch & restart race fix
print("[7] qoder_scheduler & qoder_tasks: single-write log_batch & stop()/start() restart safety")
with tempfile.TemporaryDirectory(prefix="p4-sched-") as _tmp:
    _dummy_pool = types.SimpleNamespace(dir=_tmp, accounts=[])
    _sched = SCH.Scheduler(_dummy_pool, state_dir=_tmp)
    with mock.patch.object(_sched, "_save_state", wraps=_sched._save_state) as _save_spy:
        _sched.log_batch(["line-%d" % i for i in range(25)])
    check("Scheduler.log_batch writes state.json once for 25 lines",
          _save_spy.call_count == 1 and len(_sched.logs) >= 25,
          (_save_spy.call_count, len(_sched.logs)))

    # Restart safety: even if old thread is slow to exit, stop()+start() spawns fresh active thread
    _stuck_ev = threading.Event()
    _old_thread = threading.Thread(target=lambda: _stuck_ev.wait(timeout=3.0), daemon=True)
    _old_thread.start()
    _sched._thread = _old_thread
    _sched._stop_event = threading.Event()
    _sched.stop(timeout=0.05)
    _sched.start()
    _new_thread = _sched._thread
    _stuck_ev.set()
    _old_thread.join(2.0)
    _is_new_alive = (_new_thread is not _old_thread and _new_thread.is_alive())
    _sched.stop(timeout=1.0)
    check("Scheduler.stop()+start() launches a fresh active thread even if prior thread lingered",
          _is_new_alive, (_new_thread is not _old_thread, _is_new_alive))


# ---------------------------------------------------------------- 8) qoder_activity concurrent thread-safe rotation
print("[8] qoder_activity: locked concurrent record() & rotation")
with tempfile.TemporaryDirectory(prefix="p4-act-") as _tmp:
    _orig_max = ACT.MAX_BYTES
    ACT.MAX_BYTES = 1024
    try:
        def _act_worker(tid):
            for _j in range(15):
                ACT.record(_tmp, "checkin", True, uid="u%d" % tid, detail="x" * 60, amount=10)

        _ath = [threading.Thread(target=_act_worker, args=(i,)) for i in range(6)]
        for _t in _ath:
            _t.start()
        for _t in _ath:
            _t.join(5.0)
        _act_path = os.path.join(_tmp, "activity.jsonl")
        _bad_json = 0
        _total_lines = 0
        for _fn in (_act_path, _act_path + ".1"):
            if os.path.exists(_fn):
                for _ln in open(_fn, encoding="utf-8"):
                    _ln = _ln.strip()
                    if not _ln:
                        continue
                    _total_lines += 1
                    try:
                        json.loads(_ln)
                    except Exception:
                        _bad_json += 1
        check("concurrent qoder_activity.record() with rotation produces zero corrupt JSON lines",
              _bad_json == 0 and _total_lines > 0, (_bad_json, _total_lines))
    finally:
        ACT.MAX_BYTES = _orig_max


# ---------------------------------------------------------------- 9) qoder_http_pool stale exc + bucket cleanup & wb_compat cached counts
print("[9] qoder_http_pool & qoder_wb_compat: SSLEOFError/TimeoutError stale retry, bucket cleanup & cached usage counts")
check("qoder_http_pool._STALE_EXC includes ssl.SSLEOFError and TimeoutError",
      ssl.SSLEOFError in HP._STALE_EXC and TimeoutError in HP._STALE_EXC, HP._STALE_EXC)

_hp = HP.UpstreamHTTPPool()
_fake_conn = types.SimpleNamespace(sock=object(), close=lambda: None)
_hp._release(("https", "example.invalid", 443, "http://p1:8080"), _fake_conn)
_c_out, _hit = _hp._checkout(("https", "example.invalid", 443, "http://p1:8080"))
check("UpstreamHTTPPool._checkout evicts empty bucket key from _idle",
      _hit is True and _c_out is _fake_conn and len(_hp._idle) == 0,
      (_hit, len(_hp._idle)))

with WB._USAGE_CACHE_LOCK:
    _orig_wb_cache = dict(WB._USAGE_CACHE)
    _sample_rows = [
        {"account_uid": "u1", "error": False, "ts": 100.0},
        {"account_uid": "u1", "error": True, "ts": 200.0},
    ]
    WB._USAGE_CACHE["rows"] = _sample_rows
    WB._USAGE_CACHE["acct_counts"] = None
try:
    _c1 = WB._account_usage_counts(_sample_rows)
    _c2 = WB._account_usage_counts(_sample_rows)
    check("qoder_wb_compat._account_usage_counts caches per-snapshot result (same dict ref)",
          _c1 is _c2 and _c1["u1"]["ok"] == 1 and _c1["u1"]["err"] == 1 and _c1["u1"]["last"] == 200.0,
          (_c1 is _c2, _c1))
finally:
    with WB._USAGE_CACHE_LOCK:
        WB._USAGE_CACHE.clear()
        WB._USAGE_CACHE.update(_orig_wb_cache)

finish()
