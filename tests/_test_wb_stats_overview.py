"""WebUI /api/stats/overview and /api/logs filter regression suite.

    python tests/_test_wb_stats_overview.py
"""
import datetime
import io
import json
import os
import shutil
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tests"))
from _suite_head import declare_suite

import qoder_proxy as P
import qoder_wb_compat as WB
import qoder_wb_telemetry as WT

declare_suite(__file__, ["qoder_wb_telemetry.py", "qoder_wb_compat.py"])

PASS = FAIL = 0


def check(label, ok, extra=None):
    global PASS, FAIL
    if ok:
        PASS += 1
        print("  [PASS] " + label)
    else:
        FAIL += 1
        print("  [FAIL] %s  %r" % (label, extra))


class DummyHandler:
    def __init__(self):
        self.headers = {}
        self.rfile = io.BytesIO(b"")
        self.wfile = io.BytesIO()
        self.status = None
        self.payload = None

    def _panel_ok(self):
        return True

    def _panel_token(self):
        return "tok-stats"

    def _is_loopback(self):
        return True

    def _json(self, code, data, extra_headers=None):
        self.status = code
        self.payload = data


def _dispatch(path, query=None):
    h = DummyHandler()
    handled = WB.handle_api(P, h, "GET", path, query or {})
    return handled, h.status, h.payload


tmp = tempfile.mkdtemp(prefix="wb-stats-ov-")
orig_usage = P.USAGE_LOG
orig_usage_dir = P.USAGE_DIR
orig_keys = P.configured_keys
orig_pool = WB._pool_accounts

try:
    usage_path = os.path.join(tmp, "usage.jsonl")
    now = time.time()
    lt = time.localtime(now)
    midnight = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1))
    today_str = datetime.date.fromtimestamp(midnight).isoformat()
    yday_ts = midnight - 3600  # yesterday 23:00
    yday_str = datetime.date.fromtimestamp(yday_ts).isoformat()

    rows = [
        # Row 1: today 09:10, claude-cli, gpt-5, cached_reported=True (800 hit / 1000 prompt => 80%), credit=1.5
        {
            "at": midnight + 9 * 3600 + 600,
            "model": "gpt-5",
            "prompt_tokens": 1000,
            "completion_tokens": 200,
            "total_tokens": 1200,
            "cached_tokens": 800,
            "cached_reported": True,
            "credit": 1.5,
            "elapsed_ms": 2000,
            "ttft_ms": 500,
            "tokens_per_sec": 100.0,
            "ua": "claude-cli/2.1.0",
            "account": "uid-alpha-0001",
            "key_id": "k1",
            "status": 200,
            "realm": "intl",
        },
        # Row 2: today 09:20, codex, gpt-5-mini, cached_reported=False (excluded from cache_hit_rate denom!)
        {
            "at": midnight + 9 * 3600 + 1200,
            "model": "gpt-5-mini",
            "prompt_tokens": 2000,
            "completion_tokens": 100,
            "total_tokens": 2100,
            "cached_tokens": 0,
            "cached_reported": False,
            "credit": 0.5,
            "elapsed_ms": 1000,
            "ttft_ms": 300,
            "tokens_per_sec": 50.0,
            "ua": "codex_cli_rs/0.30.0",
            "account": "uid-beta-0002",
            "key_id": "k2",
            "status": 200,
            "realm": "intl",
        },
        # Row 3: today 10:05, claude-cli, gpt-5, HTTP 429 error
        {
            "at": midnight + 10 * 3600 + 300,
            "model": "gpt-5",
            "error": "rate_limit",
            "status": 429,
            "ua": "claude-cli/2.1.0",
            "account": "uid-alpha-0001",
            "key_id": "k1",
            "realm": "intl",
        },
        # Row 4: yesterday 23:00, cursor, claude-4-sonnet, cached_reported=True (400 hit / 500 prompt)
        {
            "at": yday_ts,
            "model": "claude-4-sonnet",
            "prompt_tokens": 500,
            "completion_tokens": 150,
            "total_tokens": 650,
            "cached_tokens": 400,
            "cached_reported": True,
            "credit": 2.0,
            "elapsed_ms": 1500,
            "ttft_ms": 400,
            "tokens_per_sec": 80.0,
            "ua": "Cursor/0.50.0",
            "account": "uid-alpha-0001",
            "key_id": "k1",
            "status": 200,
            "realm": "intl",
        },
        # Row 5: today CN realm (should be excluded when realm=global)
        {
            "at": midnight + 11 * 3600,
            "model": "qwen3-max",
            "prompt_tokens": 300,
            "completion_tokens": 50,
            "total_tokens": 350,
            "cached_tokens": 100,
            "cached_reported": True,
            "credit": 0.25,
            "ua": "OpenCode/1.0",
            "account": "uid-cn-0003",
            "key_id": "k3",
            "status": 200,
            "realm": "cn",
        },
    ]

    with io.open(usage_path, "w", encoding="utf-8") as fh:
        for r in rows:
            fh.write(json.dumps(r) + "\n")

    P.USAGE_LOG = usage_path
    P.USAGE_DIR = tmp
    P.configured_keys = lambda: [
        {"id": "k1", "name": "Prod Key"},
        {"id": "k2", "name": "Dev Key"},
        {"id": "k3", "name": "CN Key"},
    ]

    class _FakeAcc:
        def __init__(self, uid, nick, realm):
            self.uid = uid
            self.nickname = nick
            self.realm = realm

    WB._pool_accounts = lambda px: [
        _FakeAcc("uid-alpha-0001", "Alpha", "intl"),
        _FakeAcc("uid-beta-0002", "Beta", "intl"),
        _FakeAcc("uid-cn-0003", "Gamma", "cn"),
    ]
    with WT._USAGE_CACHE_LOCK:
        WT._USAGE_CACHE["size"] = -1

    print("[overview] single-day hourly aggregation & cache hit exclusion")
    ok, code, data = _dispatch("/api/stats/overview", {"days": ["1"], "realm": ["global"]})
    check("GET /api/stats/overview returns 200", ok and code == 200, (ok, code))
    check("single-day granularity is hour with 24 points",
          data["granularity"] == "hour" and len(data["series"]) == 24,
          (data["granularity"], len(data["series"])))
    s = data["summary"]
    check("today global summary counts 2 ok + 1 failed",
          s["requests"] == 2 and s["failed"] == 1, (s["requests"], s["failed"]))
    check("new_input_tokens = (1000-800) + 2000 = 2200",
          s["new_input_tokens"] == 2200 and s["cache_hit_tokens"] == 800,
          (s["new_input_tokens"], s["cache_hit_tokens"]))
    check("cache_hit_rate ignores cached_reported=False row -> 80.0%",
          s["cache_hit_rate"] == 80.0 and s["cache_reported_prompt_tokens"] == 1000,
          (s["cache_hit_rate"], s["cache_reported_prompt_tokens"]))
    check("credit sums 1.5 + 0.5 = 2.0", s["credit"] == 2.0, s["credit"])
    check("avg_ttft_ms=(500+300)/2=400, tps=75.0",
          s["avg_ttft_ms"] == 400 and s["tokens_per_sec"] == 75.0,
          (s["avg_ttft_ms"], s["tokens_per_sec"]))
    check("hour 09 bucket has 2 requests, hour 10 has 1 failed",
          data["series"][9]["requests"] == 2 and data["series"][10]["failed"] == 1,
          (data["series"][9], data["series"][10]))
    check("usage_health logs_today == 2",
          data["usage_health"]["ok"] is True and data["usage_health"]["logs_today"] == 2,
          data["usage_health"])

    print("[overview] sub-filtering preserves facets")
    ok2, code2, d_ch = _dispatch("/api/stats/overview", {
        "days": ["1"], "realm": ["global"], "channel": ["claude"],
    })
    check("channel=claude filters summary to 1 ok + 1 failed",
          ok2 and code2 == 200 and d_ch["summary"]["requests"] == 1 and d_ch["summary"]["failed"] == 1,
          d_ch["summary"])
    facet_channels = {x["value"] for x in d_ch["facets"]["channels"]}
    check("facets still expose both claude and codex channels",
          facet_channels == {"claude", "codex"}, facet_channels)
    check("by_model filtered to gpt-5 only",
          [m["name"] for m in d_ch["by_model"]] == ["gpt-5"], d_ch["by_model"])
    check("by_key resolves configured name Prod Key",
          len(d_ch["by_key"]) == 1 and d_ch["by_key"][0]["name"] == "Prod Key", d_ch["by_key"])
    check("by_account resolves nickname Alpha",
          len(d_ch["by_account"]) == 1 and d_ch["by_account"][0]["name"] == "Alpha", d_ch["by_account"])

    print("[overview] multi-day & all-time granularity")
    ok3, code3, d_all = _dispatch("/api/stats/overview", {"days": ["0"], "realm": ["global"]})
    check("days=0 uses day granularity and spans yesterday..today",
          ok3 and code3 == 200 and d_all["granularity"] == "day"
          and d_all["from"] == yday_str and d_all["to"] == today_str
          and d_all["summary"]["requests"] == 3,
          (d_all["granularity"], d_all["from"], d_all["to"], d_all["summary"]["requests"]))

    ok_bad, code_bad, _ = _dispatch("/api/stats/overview", {"days": ["abc"]})
    check("days=abc returns 400", ok_bad and code_bad == 400, (ok_bad, code_bad))

    print("[logs] start/end, channel, model_exact, and status filters")
    ok_l1, code_l1, l_today = _dispatch("/api/logs", {
        "start": [today_str], "end": [today_str], "realm": ["global"], "size": ["50"],
    })
    check("/api/logs start..end returns 3 today global items",
          ok_l1 and code_l1 == 200 and l_today["total"] == 3, (code_l1, l_today["total"]))

    ok_l2, code_l2, l_ch = _dispatch("/api/logs", {
        "start": [today_str], "end": [today_str], "realm": ["global"], "channel": ["codex"],
    })
    check("/api/logs channel=codex returns 1 item",
          ok_l2 and code_l2 == 200 and l_ch["total"] == 1 and l_ch["items"][0]["model"] == "gpt-5-mini",
          l_ch)

    ok_l3, code_l3, l_exact = _dispatch("/api/logs", {
        "start": [today_str], "end": [today_str], "realm": ["global"],
        "model": ["gpt-5"], "model_exact": ["1"],
    })
    check("/api/logs model=gpt-5&model_exact=1 excludes gpt-5-mini",
          ok_l3 and code_l3 == 200 and l_exact["total"] == 2
          and all(it["model"] == "gpt-5" for it in l_exact["items"]),
          [it["model"] for it in l_exact["items"]])

    ok_l4, code_l4, l_429 = _dispatch("/api/logs", {
        "start": [today_str], "end": [today_str], "realm": ["global"], "status": ["429"],
    })
    check("/api/logs status=429 returns exact HTTP 429 row",
          ok_l4 and code_l4 == 200 and l_429["total"] == 1 and l_429["items"][0]["status"] == 429,
          l_429["items"])

    ok_l5, code_l5, l_4xx = _dispatch("/api/logs", {
        "start": [today_str], "end": [today_str], "realm": ["global"], "status": ["4xx"],
    })
    check("/api/logs status=4xx returns 1 row",
          ok_l5 and code_l5 == 200 and l_4xx["total"] == 1, l_4xx["total"])

    ok_l6, code_l6, l_2xx = _dispatch("/api/logs", {
        "start": [today_str], "end": [today_str], "realm": ["global"], "status": ["2xx"],
    })
    check("/api/logs status=2xx returns 2 rows",
          ok_l6 and code_l6 == 200 and l_2xx["total"] == 2, l_2xx["total"])

finally:
    P.USAGE_LOG = orig_usage
    P.USAGE_DIR = orig_usage_dir
    P.configured_keys = orig_keys
    WB._pool_accounts = orig_pool
    with WT._USAGE_CACHE_LOCK:
        WT._USAGE_CACHE["size"] = -1
    shutil.rmtree(tmp, ignore_errors=True)

print("SUMMARY: TOTAL %d checks, %d passed, %d failed" % (PASS + FAIL, PASS, FAIL))
if FAIL:
    sys.exit(1)
print("RESULT: GREEN (exit 0)")
