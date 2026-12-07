# -*- coding: utf-8 -*-
"""Batch 5 regressions: streaming/Anthropic/proxy-bypass protocol edges, Docker/scripts/CI/docs hardening."""
import io
import json
import os
import re
import socket
import sys
import threading
import time
import types
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _suite_head import ROOT, bootstrap, check, declare_suite, finish

P, A = bootstrap()
import qoder_anthropic as AN       # noqa: E402
import qoder_external_web as EW    # noqa: E402

declare_suite(__file__, [
    "qoder_proxy.py",
    "qoder_anthropic.py",
    "qoder_external_web.py",
    "Dockerfile",
    "start-qoder-proxy.bat",
    "stop-qoder-proxy.bat",
    "start-qoder-proxy.sh",
    ".github/workflows/tests.yml",
    ".github/workflows/release.yml",
    "docs/deployment.md",
    "web/.env.example",
    "WEBUI.md",
])


def _sse_frame(obj):
    return ("data: " + json.dumps(obj, ensure_ascii=False) + "\n\n").encode("utf-8")


# ---------------------------------------------------------------- 1) _sse_recover_tool_tags finish_reason & reasoning preservation
print("[1] _sse_recover_tool_tags: preserve finish_reason and co-located reasoning_content")
_single_failopen = _sse_frame({
    "id": "c1", "model": "m1", "created": 1,
    "choices": [{"index": 0, "delta": {
        "reasoning_content": "thinking...",
        "content": "<tool_call>not_declared {\"a\": 1}</tool_call>",
    }, "finish_reason": "stop"}],
})
_out_fo = [json.loads(P.strip_data_prefix(f.decode("utf-8")))
           for f in P._sse_recover_tool_tags([_single_failopen], allowed_names={"run_cmd"})]
_has_reasoning = any((c.get("delta") or {}).get("reasoning_content") == "thinking..."
                     for fr in _out_fo for c in (fr.get("choices") or []))
_has_stop = any(c.get("finish_reason") == "stop"
                for fr in _out_fo for c in (fr.get("choices") or []))
_has_text = any("<tool_call>" in str((c.get("delta") or {}).get("content") or "")
                for fr in _out_fo for c in (fr.get("choices") or []))
check("fail-open single chunk with <tool_call>+finish_reason keeps reasoning, text, and finish_reason=stop",
      _has_reasoning and _has_text and _has_stop, _out_fo)

_single_rec = _sse_frame({
    "id": "c2", "model": "m1", "created": 1,
    "choices": [{"index": 0, "delta": {
        "reasoning_content": "plan...",
        "content": "<tool_call>run_cmd {\"cmd\": \"ls\"}</tool_call>",
    }, "finish_reason": "stop"}],
})
_out_rec = [json.loads(P.strip_data_prefix(f.decode("utf-8")))
            for f in P._sse_recover_tool_tags([_single_rec], allowed_names={"run_cmd"})]
_rec_reasoning = any((c.get("delta") or {}).get("reasoning_content") == "plan..."
                     for fr in _out_rec for c in (fr.get("choices") or []))
_rec_tool = any((c.get("delta") or {}).get("tool_calls")
                for fr in _out_rec for c in (fr.get("choices") or []))
_rec_fin = any(c.get("finish_reason") == "tool_calls"
               for fr in _out_rec for c in (fr.get("choices") or []))
check("recovered single chunk with <tool_call>+finish_reason keeps reasoning, tool_calls, and finish_reason=tool_calls",
      _rec_reasoning and _rec_tool and _rec_fin, _out_rec)


# ---------------------------------------------------------------- 2) UpstreamStreamError does not penalize healthy account
print("[2] UpstreamStreamError: mid-stream transport failure does not cool down healthy account")
_acc = A.Account({"uid": "u-stream-ok", "realm": "cn", "accessToken": "dt-ok"})
_orig_cool = _acc.cooldown_until
P._handle_envelope_account_cooldown(_acc, P.UpstreamStreamError("read timeout"), model="qmodel")
check("UpstreamStreamError skips account cooldown and leaves account enabled",
      _acc.cooldown_until == _orig_cool and _acc.enabled is True and _acc.fails == 0,
      (_acc.cooldown_until, _acc.enabled, _acc.fails))


# ---------------------------------------------------------------- 3) qoder_anthropic missing-index tool_call deltas coalesce
print("[3] qoder_anthropic: missing tool_call index coalesces onto active tool slot")
_an_frames = [
    _sse_frame({"choices": [{"delta": {"tool_calls": [
        {"id": "call_1", "type": "function", "function": {"name": "read_file", "arguments": '{"path":'}}
    ]}, "finish_reason": None}]}),
    _sse_frame({"choices": [{"delta": {"tool_calls": [
        {"type": "function", "function": {"arguments": ' "a.txt"}'}}
    ]}, "finish_reason": None}]}),
    _sse_frame({"choices": [{"delta": {}, "finish_reason": "tool_calls"}]}),
]
_an_events = [f.decode("utf-8") for f in AN.stream_anthropic_events(_an_frames, model="m", holder={})]
_tool_starts = [e for e in _an_events if '"type": "tool_use"' in e]
_json_deltas = [e for e in _an_events if '"type": "input_json_delta"' in e]
_joined_args = "".join(
    json.loads(line.split("data:", 1)[1])["delta"]["partial_json"]
    for ev in _json_deltas for line in ev.splitlines() if line.startswith("data:")
)
check("missing-index tool_call continuation chunks stay on single tool_use block with full JSON",
      len(_tool_starts) == 1 and json.loads(_joined_args) == {"path": "a.txt"},
      (len(_tool_starts), _joined_args))


# ---------------------------------------------------------------- 4) qoder_external_web DNS-aware _bypass_proxy
print("[4] qoder_external_web: _bypass_proxy detects private/internal DNS targets")
with EW._BYPASS_LOCK:
    EW._BYPASS_CACHE.clear()
check("_bypass_proxy returns True for literal private/loopback IPs and .local/.internal",
      EW._bypass_proxy("127.0.0.1") is True
      and EW._bypass_proxy("10.0.0.8") is True
      and EW._bypass_proxy("searxng") is True
      and EW._bypass_proxy("search.local") is True
      and EW._bypass_proxy("search.corp.internal") is True)
check("_bypass_proxy returns False for literal public IP",
      EW._bypass_proxy("93.184.216.34") is False)

with mock.patch.object(socket, "getaddrinfo",
                       return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.20.30.40", 0))]):
    check("_bypass_proxy returns True when multi-label domain resolves to RFC1918 IP",
          EW._bypass_proxy("search.corp.example") is True)

with mock.patch.object(socket, "getaddrinfo",
                       return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))]):
    check("_bypass_proxy returns False when domain resolves to public IP",
          EW._bypass_proxy("api.tavily.com") is False)

with mock.patch.object(socket, "getaddrinfo", side_effect=socket.gaierror("offline")):
    check("_bypass_proxy returns False when local DNS cannot resolve (allows proxy-side DNS)",
          EW._bypass_proxy("unresolvable.public.example") is False)


# ---------------------------------------------------------------- 5) Dockerfile, scripts, CI & cross-file version sync
print("[5] Dockerfile, launcher scripts, CI workflows & docs invariants")
_docker = open(os.path.join(ROOT, "Dockerfile"), encoding="utf-8").read()
check("Dockerfile runs as non-root appuser (via su-exec entrypoint) and excludes _test_qoder.py",
      ("USER appuser" in _docker or ("docker-entrypoint.sh" in _docker and "su-exec" in _docker))
      and "adduser" in _docker and "_test_qoder.py" not in _docker)

_start_bat = open(os.path.join(ROOT, "start-qoder-proxy.bat"), encoding="ascii").read()
_stop_bat = open(os.path.join(ROOT, "stop-qoder-proxy.bat"), encoding="ascii").read()
_start_sh = open(os.path.join(ROOT, "start-qoder-proxy.sh"), encoding="utf-8").read()
check("start-qoder-proxy.bat removes stale qoder-proxy.err.log hints and stays ASCII",
      "qoder-proxy.err.log" not in _start_bat and "$env:QD_ERRFILE" in _start_bat and "%ERRFILE%" in _start_bat)
check("stop-qoder-proxy.bat validates PID via TryParse from env var (no raw %PID% interpolation)",
      "$id=%PID%" not in _stop_bat and "[int]::TryParse" in _stop_bat and "QD_STOP_PID" in _stop_bat)
check("start-qoder-proxy.sh aligns default safety guards with start-qoder-proxy.bat",
      "QD_IDENTITY_GUARD" in _start_sh and "QD_TRAFFIC_GUARD" in _start_sh and "QD_SESSION_CACHE" in _start_sh)

_tests_yml = open(os.path.join(ROOT, ".github", "workflows", "tests.yml"), encoding="utf-8").read()
_rel_yml = open(os.path.join(ROOT, ".github", "workflows", "release.yml"), encoding="utf-8").read()
check("tests.yml includes tsc, eslint, desktop-compile, and manifest/package.json version-assert",
      "tsc --noEmit" in _tests_yml and "npx eslint ." in _tests_yml
      and "desktop-compile:" in _tests_yml and "QoderManager.manifest" in _tests_yml
      and "web/package.json" in _tests_yml)
check("release.yml pins pywebview and validates manifest + web/package.json versions",
      ("pywebview==5.4" in _rel_yml or "pywebview>=5.3,<6" in _rel_yml)
      and "QoderManager.manifest" in _rel_yml
      and "web\\package.json" in _rel_yml)

# Live cross-file version check across all 4 sources
_cs = open(os.path.join(ROOT, "windows", "desktop", "QoderManager.cs"), encoding="utf-8").read()
_man = open(os.path.join(ROOT, "windows", "desktop", "QoderManager.manifest"), encoding="utf-8").read()
_wpkg = json.load(open(os.path.join(ROOT, "web", "package.json"), encoding="utf-8"))
_m_cs = re.search(r'AssemblyVersion\("([^"]+)"\)', _cs)
_m_man = re.search(r'assemblyIdentity\s+version="([^"]+)"', _man)
check("all 4 version sources match (qoder_proxy.VERSION, QoderManager.cs, manifest, web/package.json)",
      _m_cs and _m_man and _m_cs.group(1) == P.VERSION + ".0"
      and _m_man.group(1) == P.VERSION + ".0" and _wpkg["version"] == P.VERSION,
      (P.VERSION, _m_cs and _m_cs.group(1), _m_man and _m_man.group(1), _wpkg.get("version")))

_deploy_doc = open(os.path.join(ROOT, "docs", "deployment.md"), encoding="utf-8").read()
_env_ex = open(os.path.join(ROOT, "web", ".env.example"), encoding="utf-8").read()
_webui_md = open(os.path.join(ROOT, "WEBUI.md"), encoding="utf-8").read()
_desk_md = open(os.path.join(ROOT, "windows", "desktop", "README.md"), encoding="utf-8").read()
check("documentation & template drift fixed (no start-qoder-proxy-lan.bat, port 8790, Python 3.9+, desktop icon/devtools)",
      "start-qoder-proxy-lan.bat" not in _deploy_doc
      and "8790" in _env_ex and "7864" not in _env_ex and "FastAPI" not in _env_ex
      and "Python 3.9+" in _webui_md and "原创双环 Q 图标" in _desk_md and "--devtools" in _desk_md)

# ---------------------------------------------------------------- 6) DNS transient failover & aligned INTL default gateway
print("[6] DNS transient failover, launcher INTL gateway default & SSRF preservation")
check("QoderManager.cs and start-qoder-proxy.bat default QD_INTL_GATEWAY to https://api.qoder.sh",
      'SetEnvDefault(envMap, "QD_INTL_GATEWAY", "https://api.qoder.sh");' in _cs
      and 'QD_INTL_GATEWAY=https://api.qoder.sh' in _start_bat
      and "api1.qoder.sh" not in _cs and "api1.qoder.sh" not in _start_bat)

_dns_err = ValueError("cannot resolve URL host 'api.qoder.sh': [Errno 11001] getaddrinfo failed")
_dns_err.__cause__ = socket.gaierror(11001, "getaddrinfo failed")
_ssrf_err = ValueError("requests to private/reserved address 10.0.0.1 are not allowed")
check("_is_transient_transport treats DNS resolve ValueError as transient and keeps SSRF/generic ValueError non-transient",
      P._is_transient_transport(_dns_err) is True
      and P._is_transient_transport(ValueError("cannot resolve URL host 'api1.qoder.sh': fail")) is True
      and P._is_transient_transport(_ssrf_err) is False
      and P._is_transient_transport(ValueError("nope")) is False)
check("qoder_accounts._retryable treats DNS resolve ValueError as retryable and SSRF ValueError as non-retryable",
      A._retryable(_dns_err) is True and A._retryable(_ssrf_err) is False)

# Real open_upstream DNS failover: hosts[0] raises gaierror -> switches to hosts[1] and returns 200
_acc_dns = A.Account({"uid": "dns-failover-1", "nickname": "dns", "realm": "intl", "accessToken": "tok"})
_acc_dns.enabled = True
_dns_seen_hosts = []


def _fake_validate_dns(url):
    host = P.urllib.parse.urlsplit(url).hostname
    _dns_seen_hosts.append(host)
    if host == "api.qoder.sh":
        raise ValueError("cannot resolve URL host 'api.qoder.sh': [Errno 11001] getaddrinfo failed") from socket.gaierror(11001, "getaddrinfo failed")
    return url


class _FakeSess:
    def headers(self, encoded, url, model_key="", sse=True):
        return {"Authorization": "Bearer tok"}


class _FakeResp(io.BytesIO):
    status = 200


P._reset_gateway_host_health()
_sleep_calls_failover = []
try:
    with mock.patch.object(P, "POOL", SimpleNamespace(accounts=[_acc_dns], pick=lambda **k: _acc_dns, affinity=SimpleNamespace(unbind=lambda *a: None))), \
         mock.patch.object(P, "gateway_candidates", return_value=["https://api.qoder.sh", "https://api3.qoder.sh"]), \
         mock.patch.object(P, "validate_public_http_url", side_effect=_fake_validate_dns), \
         mock.patch.object(P, "_get_cosy_session", return_value=_FakeSess()), \
         mock.patch.object(P.urllib.request, "urlopen", return_value=_FakeResp(b"data: {}\n\n")), \
         mock.patch.object(P.time, "sleep", side_effect=lambda s: _sleep_calls_failover.append(s)):
        _resp_dns, _acct_dns, _ = P.open_upstream(
            {"model": "DeepSeek-Flash", "messages": [{"role": "user", "content": "hi"}], "stream": True},
            target_realm="intl", only_account=_acc_dns,
        )
        check("open_upstream fails over from DNS-failing api.qoder.sh to api3.qoder.sh without 502 or cooldown",
              _resp_dns is not None and _dns_seen_hosts == ["api.qoder.sh", "api3.qoder.sh"]
              and _acc_dns.cooldown_until == 0,
              (_dns_seen_hosts, _acc_dns.cooldown_until))
        check("switching to a new candidate host skips backoff sleep",
              _sleep_calls_failover == [],
              _sleep_calls_failover)

        # Second request within demotion TTL goes straight to api3.qoder.sh without re-hitting api.qoder.sh
        _dns_seen_hosts.clear()
        _resp_dns2, _, _ = P.open_upstream(
            {"model": "DeepSeek-Flash", "messages": [{"role": "user", "content": "hi2"}], "stream": True},
            target_realm="intl", only_account=_acc_dns,
        )
        check("demoted api.qoder.sh is skipped on subsequent requests within cooldown TTL",
              _resp_dns2 is not None and _dns_seen_hosts == ["api3.qoder.sh"],
              _dns_seen_hosts)

    # Single-host transient retry still applies backoff sleep
    _cn_acc = A.Account({"uid": "cn-retry-1", "nickname": "cn", "realm": "cn", "accessToken": "tok"})
    _cn_acc.enabled = True
    _cn_tries = [0]
    _cn_sleeps = []

    def _fake_cn_open(req, timeout=None):
        _cn_tries[0] += 1
        if _cn_tries[0] == 1:
            raise ConnectionResetError("transient reset")
        return _FakeResp(b"data: {}\n\n")

    with mock.patch.object(P, "POOL", SimpleNamespace(accounts=[_cn_acc], pick=lambda **k: _cn_acc, affinity=SimpleNamespace(unbind=lambda *a: None))), \
         mock.patch.object(P, "gateway_candidates", return_value=["https://gateway.qoder.com.cn"]), \
         mock.patch.object(P, "validate_public_http_url", side_effect=lambda u: u), \
         mock.patch.object(P, "_get_cosy_session", return_value=_FakeSess()), \
         mock.patch.object(P.urllib.request, "urlopen", side_effect=_fake_cn_open), \
         mock.patch.object(P.time, "sleep", side_effect=lambda s: _cn_sleeps.append(s)):
        _resp_cn, _, _ = P.open_upstream(
            {"model": "DeepSeek-Flash", "messages": [{"role": "user", "content": "hi"}], "stream": True},
            target_realm="cn", only_account=_cn_acc,
        )
        check("same-host retry on single-host gateway preserves backoff sleep",
              _resp_cn is not None and _cn_tries[0] == 2 and _cn_sleeps == [1],
              (_cn_tries[0], _cn_sleeps))

    # Host health ordering: TTL expiry recovery + all-demoted earliest-expiry fallback
    P._reset_gateway_host_health()
    _all4 = ["https://api.qoder.sh", "https://api3.qoder.sh", "https://api2.qoder.sh", "https://api1.qoder.sh"]
    P._note_gateway_host_failure("https://api.qoder.sh", ttl=60.0, now=1000.0)
    _ord_demoted = P._order_gateway_hosts(_all4, now=1010.0)
    P._note_gateway_host_failure("https://api3.qoder.sh", ttl=60.0, now=1020.0)
    P._note_gateway_host_failure("https://api2.qoder.sh", ttl=60.0, now=1030.0)
    P._note_gateway_host_failure("https://api1.qoder.sh", ttl=60.0, now=1040.0)
    _ord_all_demoted = P._order_gateway_hosts(_all4, now=1050.0)
    _ord_recovered = P._order_gateway_hosts(_all4, now=1065.0)
    check("host demotion preserves healthy order, falls back to earliest-expiry when all demoted, and recovers on TTL expiry",
          _ord_demoted == ["https://api3.qoder.sh", "https://api2.qoder.sh", "https://api1.qoder.sh", "https://api.qoder.sh"]
          and _ord_all_demoted == ["https://api.qoder.sh", "https://api3.qoder.sh", "https://api2.qoder.sh", "https://api1.qoder.sh"]
          and _ord_recovered[0] == "https://api.qoder.sh",
          (_ord_demoted, _ord_all_demoted, _ord_recovered))

    # Exponential backoff on consecutive failures (no concurrent double-count, capped at max TTL, reset on success)
    P._reset_gateway_host_health()
    with mock.patch.object(P, "_HOST_DEMOTE_TTL", 90.0), \
         mock.patch.object(P, "_HOST_DEMOTE_MAX_TTL", 300.0):
        P._note_gateway_host_failure("https://api.qoder.sh", now=1000.0)
        _exp1 = P._HOST_DEMOTE_UNTIL["https://api.qoder.sh"]
        _str1 = P._HOST_DEMOTE_STREAK["https://api.qoder.sh"]
        # Concurrent failure inside active cooldown window must not escalate streak
        P._note_gateway_host_failure("https://api.qoder.sh", now=1005.0)
        _exp1_dup = P._HOST_DEMOTE_UNTIL["https://api.qoder.sh"]
        _str1_dup = P._HOST_DEMOTE_STREAK["https://api.qoder.sh"]
        # Expiry then second failure escalates 90s -> 180s
        P._note_gateway_host_failure("https://api.qoder.sh", now=1095.0)
        _exp2 = P._HOST_DEMOTE_UNTIL["https://api.qoder.sh"]
        _str2 = P._HOST_DEMOTE_STREAK["https://api.qoder.sh"]
        # Expiry then third failure caps at max TTL (300s)
        P._note_gateway_host_failure("https://api.qoder.sh", now=1280.0)
        _exp3 = P._HOST_DEMOTE_UNTIL["https://api.qoder.sh"]
        _str3 = P._HOST_DEMOTE_STREAK["https://api.qoder.sh"]
        # Success resets streak back to baseline
        P._note_gateway_host_success("https://api.qoder.sh")
        P._note_gateway_host_failure("https://api.qoder.sh", now=2000.0)
        _exp_reset = P._HOST_DEMOTE_UNTIL["https://api.qoder.sh"]
        _str_reset = P._HOST_DEMOTE_STREAK["https://api.qoder.sh"]
    check("gateway host demotion applies exponential backoff, avoids concurrent double-count, caps at max TTL, and resets on success",
          _exp1 == 1090.0 and _str1 == 1
          and _exp1_dup == 1095.0 and _str1_dup == 1
          and _exp2 == 1275.0 and _str2 == 2
          and _exp3 == 1580.0 and _str3 == 3
          and _exp_reset == 2090.0 and _str_reset == 1,
          (_exp1, _str1, _exp1_dup, _str1_dup, _exp2, _str2, _exp3, _str3, _exp_reset, _str_reset))

    # Non-blocking background recovery probe: failing probe silently extends backoff; healthy probe restores host on next request
    P._reset_gateway_host_health()
    _probe_started = threading.Event()
    _probe_release = threading.Event()
    _probe_mode = ["fail"]
    _probe_calls = [0]

    def _fake_bg_validate(url):
        _probe_calls[0] += 1
        _probe_started.set()
        _probe_release.wait(2.0)
        if _probe_mode[0] == "fail":
            raise ValueError("cannot resolve URL host 'api.qoder.sh': [Errno 11001] getaddrinfo failed") from socket.gaierror(11001, "getaddrinfo failed")
        return url

    with mock.patch.object(P, "validate_public_http_url", side_effect=_fake_bg_validate), \
         mock.patch.object(P, "_HOST_DEMOTE_TTL", 90.0), \
         mock.patch.object(P, "_HOST_DEMOTE_MAX_TTL", 1800.0):
        _t_now = time.monotonic()
        # Mark api.qoder.sh already expired from a prior failure (streak=1)
        P._note_gateway_host_failure("https://api.qoder.sh", now=_t_now - 100.0)
        _ord_bg1 = P._order_gateway_hosts(_all4, now=_t_now, background_probe=True)
        _started_ok = _probe_started.wait(1.0)
        # Concurrent caller during in-flight probe stays on healthy fallback and spawns no duplicate probe
        _ord_bg_dup = P._order_gateway_hosts(_all4, now=_t_now, background_probe=True)
        _probe_release.set()
        for _ in range(100):
            with P._HOST_DEMOTE_LOCK:
                if "https://api.qoder.sh" not in P._HOST_PROBE_INFLIGHT:
                    break
            time.sleep(0.01)
        _after_fail_streak = P._HOST_DEMOTE_STREAK.get("https://api.qoder.sh")
        _after_fail_ord = P._order_gateway_hosts(_all4, background_probe=True)

        # Next expiry with healthy probe: current request still goes to api3, then next request restores api.qoder.sh
        _probe_started.clear()
        _probe_release.clear()
        _probe_mode[0] = "ok"
        with P._HOST_DEMOTE_LOCK:
            P._HOST_DEMOTE_UNTIL["https://api.qoder.sh"] = time.monotonic() - 1.0
        _ord_bg2 = P._order_gateway_hosts(_all4, background_probe=True)
        _started_ok2 = _probe_started.wait(1.0)
        _probe_release.set()
        for _ in range(100):
            with P._HOST_DEMOTE_LOCK:
                if "https://api.qoder.sh" not in P._HOST_PROBE_INFLIGHT:
                    break
            time.sleep(0.01)
        _after_ok_ord = P._order_gateway_hosts(_all4, background_probe=True)
        _streak_kept_until_real_ok = P._HOST_DEMOTE_STREAK.get("https://api.qoder.sh")
    check("expired demoted host probes asynchronously without stalling user requests, backs off on failure, and restores on recovery",
          _started_ok and _ord_bg1[0] == "https://api3.qoder.sh"
          and _ord_bg_dup[0] == "https://api3.qoder.sh" and _probe_calls[0] == 2
          and _after_fail_streak == 2 and _after_fail_ord[0] == "https://api3.qoder.sh"
          and _started_ok2 and _ord_bg2[0] == "https://api3.qoder.sh"
          and _after_ok_ord[0] == "https://api.qoder.sh"
          and _streak_kept_until_real_ok == 2,
          (_started_ok, _ord_bg1[:2], _probe_calls[0], _after_fail_streak, _after_fail_ord[:2],
           _started_ok2, _ord_bg2[:2], _after_ok_ord[:2], _streak_kept_until_real_ok))

    # All hosts demoted with background_probe=True: earliest expired host is NOT deferred
    P._reset_gateway_host_health()
    P._note_gateway_host_failure("https://api.qoder.sh", ttl=60.0, now=1000.0)
    P._note_gateway_host_failure("https://api3.qoder.sh", ttl=60.0, now=1020.0)
    P._note_gateway_host_failure("https://api2.qoder.sh", ttl=60.0, now=1030.0)
    P._note_gateway_host_failure("https://api1.qoder.sh", ttl=60.0, now=1040.0)
    _ord_all_bg = P._order_gateway_hosts(_all4, now=1065.0, background_probe=True)
    check("background_probe=True promotes expired primary immediately when no healthy fallback exists",
          _ord_all_bg[0] == "https://api.qoder.sh" and "https://api.qoder.sh" not in P._HOST_PROBE_INFLIGHT,
          (_ord_all_bg, list(P._HOST_PROBE_INFLIGHT)))

    # Bounded DNS timeout on multi-host open_upstream fails over fast instead of hanging on slow OS getaddrinfo
    P._reset_gateway_host_health()
    _slow_dns_release = threading.Event()
    _slow_dns_hosts = []

    def _fake_slow_gai(host, port, *a, **kw):
        _slow_dns_hosts.append(host)
        if host == "api.qoder.sh":
            _slow_dns_release.wait(0.6)
            raise socket.gaierror(11001, "slow timeout")
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.212.20.107", port))]

    try:
        with mock.patch.object(P, "POOL", SimpleNamespace(accounts=[_acc_dns], pick=lambda **k: _acc_dns, affinity=SimpleNamespace(unbind=lambda *a: None))), \
             mock.patch.object(P, "gateway_candidates", return_value=["https://api.qoder.sh", "https://api3.qoder.sh"]), \
             mock.patch.object(P.socket, "getaddrinfo", side_effect=_fake_slow_gai), \
             mock.patch.object(P, "_HOST_DNS_TIMEOUT", 0.08), \
             mock.patch.object(P, "_get_cosy_session", return_value=_FakeSess()), \
             mock.patch.object(P.urllib.request, "urlopen", return_value=_FakeResp(b"data: {}\n\n")):
            with P._DNS_PUBLIC_CACHE_LOCK:
                P._DNS_PUBLIC_CACHE.clear()
            _t0 = time.monotonic()
            _resp_fast, _, _ = P.open_upstream(
                {"model": "DeepSeek-Flash", "messages": [{"role": "user", "content": "hi"}], "stream": True},
                target_realm="intl", only_account=_acc_dns,
            )
            _fast_elapsed = time.monotonic() - _t0
        check("open_upstream bounds slow primary DNS lookup and fails over to fallback quickly",
              _resp_fast is not None and _fast_elapsed < 0.4
              and _slow_dns_hosts == ["api.qoder.sh", "api3.qoder.sh"]
              and "https://api.qoder.sh" in P._HOST_DEMOTE_UNTIL,
              (_fast_elapsed, _slow_dns_hosts, list(P._HOST_DEMOTE_UNTIL.keys())))
    finally:
        _slow_dns_release.set()

    # Deduplication of concurrent slow DNS lookups for the same (host, port)
    _dedupe_gate = threading.Event()
    _dedupe_calls = [0]

    def _fake_dedupe_gai(host, port, *a, **kw):
        _dedupe_calls[0] += 1
        _dedupe_gate.wait(0.5)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.212.20.107", port))]

    _dedupe_errs = []

    def _run_dedupe_lookup():
        try:
            P._resolve_host_addrs("dedupe-test.qoder.invalid", 443, timeout=0.06)
        except socket.gaierror as exc:
            _dedupe_errs.append(exc)

    try:
        with mock.patch.object(P.socket, "getaddrinfo", side_effect=_fake_dedupe_gai):
            _th1 = threading.Thread(target=_run_dedupe_lookup)
            _th2 = threading.Thread(target=_run_dedupe_lookup)
            _th1.start()
            _th2.start()
            _th1.join(1.0)
            _th2.join(1.0)
        check("concurrent timed DNS lookups for the same host share one in-flight resolver thread",
              _dedupe_calls[0] == 1 and len(_dedupe_errs) == 2,
              (_dedupe_calls[0], len(_dedupe_errs)))
    finally:
        _dedupe_gate.set()
finally:
    P._reset_gateway_host_health()

# Real http_json DNS retry: fails once with gaierror, succeeds on attempt 2; SSRF rejected immediately
_hj_calls = [0]


def _fake_gai_flaky(host, port, **kw):
    _hj_calls[0] += 1
    if _hj_calls[0] == 1:
        raise socket.gaierror(11001, "transient dns")
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.212.120.142", port))]


class _FakeOpener:
    def open(self, req, timeout=30):
        return io.BytesIO(b'{"ok": true}')


with mock.patch.object(socket, "getaddrinfo", side_effect=_fake_gai_flaky), \
     mock.patch.object(A, "_opener_for_request", return_value=_FakeOpener()), \
     mock.patch.object(A.time, "sleep"):
    _hj_res = A.http_json("https://openapi.qoder.sh/api/v2/user/plan", retries=2, backoff=0)
    check("http_json retries transient DNS gaierror and succeeds on attempt 2",
          _hj_res == {"ok": True} and _hj_calls[0] == 2, (_hj_res, _hj_calls[0]))

_ssrf_calls = [0]


def _fake_gai_priv(host, port, **kw):
    _ssrf_calls[0] += 1
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.5", port))]


_ssrf_blocked = False
with mock.patch.object(socket, "getaddrinfo", side_effect=_fake_gai_priv), \
     mock.patch.object(A.time, "sleep"):
    try:
        A.http_json("https://openapi.qoder.sh/api/v2/user/plan", retries=3, backoff=0)
    except ValueError:
        _ssrf_blocked = True
check("http_json does NOT retry SSRF private-IP rejection (fails on attempt 1)",
      _ssrf_blocked and _ssrf_calls[0] == 1, (_ssrf_blocked, _ssrf_calls[0]))

# ---------------------------------------------------------------- 7) Single-file Windows Setup installer invariants
print("[7] Single-file Windows installer (QoderManagerSetup.exe) & CI invariants")
_setup_cs = open(os.path.join(ROOT, "windows", "installer", "QoderManagerSetup.cs"), encoding="utf-8").read()
_setup_man = open(os.path.join(ROOT, "windows", "installer", "QoderManagerSetup.manifest"), encoding="utf-8").read()
_setup_ps1 = open(os.path.join(ROOT, "windows", "installer", "build-setup.ps1"), encoding="utf-8").read()
_m_scs = re.search(r'AssemblyVersion\("([^"]+)"\)', _setup_cs)
_m_sman = re.search(r'assemblyIdentity\s+version="([^"]+)"', _setup_man)
check("QoderManagerSetup.cs and manifest versions match qoder_proxy.VERSION",
      _m_scs and _m_sman and _m_scs.group(1) == P.VERSION + ".0" and _m_sman.group(1) == P.VERSION + ".0",
      (P.VERSION, _m_scs and _m_scs.group(1), _m_sman and _m_sman.group(1)))
check("QoderManagerSetup.cs enforces Zip-Slip path boundary, stdin password piping & accounts/logs preservation",
      "StartsWith(rootWithSep, StringComparison.OrdinalIgnoreCase)" in _setup_cs
      and "RedirectStandardInput = true" in _setup_cs
      and 'normRel.StartsWith("accounts/"' in _setup_cs
      and "ContainsPathWithBoundary(" in _setup_cs)
check("build-setup.ps1 verifies official Python embeddable SHA-256 and patches python*._pth with '..'",
      "PythonSha256" in _setup_ps1 and "SHA-256 mismatch" in _setup_ps1 and 'python*._pth' in _setup_ps1)
check("release.yml and tests.yml integrate QoderManagerSetup.exe build, compile smoke & version assert",
      "build-setup.ps1" in _rel_yml and "QoderManagerSetup.exe" in _rel_yml
      and "QoderManagerSetup.cs" in _tests_yml and "QoderManagerSetup.manifest" in _tests_yml)

# ---------------------------------------------------------------- 8) Global outbound proxy settings & hot-reload
print("[8] Global outbound proxy settings (direct / system / custom / env) & credential preservation")
import tempfile
import shutil
import qoder_settings as S

_px_tmp = tempfile.mkdtemp(prefix="qd-proxy-cfg-")
_orig_px_cfg = A.get_global_proxy_config()
_env_bak_px = os.environ.get("HTTPS_PROXY")
try:
    check("outbound_proxy defaults to mode='env' on fresh dir",
          S.outbound_proxy(_px_tmp) == {"mode": "env", "url": ""},
          S.outbound_proxy(_px_tmp))

    # Reject socks5 / missing custom URL / invalid port
    _bad_ok = True
    for _bad_mode, _bad_url in [("custom", ""), ("custom", "socks5://127.0.0.1:7890"), ("custom", "http://127.0.0.1:99999"), ("bogus", "")]:
        try:
            S.set_outbound_proxy(_px_tmp, _bad_mode, _bad_url)
            _bad_ok = False
        except ValueError:
            pass
    check("set_outbound_proxy rejects empty custom url, socks5, bad port, and unknown mode", _bad_ok)

    # Credential preservation when saving masked URL
    S.set_outbound_proxy(_px_tmp, "custom", "http://alice:s3cr3t@127.0.0.1:7890")
    _masked = A.sanitize_proxy_url("http://alice:s3cr3t@127.0.0.1:7890")
    S.set_outbound_proxy(_px_tmp, "custom", _masked)
    _stored_px = S.outbound_proxy(_px_tmp)
    check("set_outbound_proxy preserves stored credentials when masked ***@ URL is re-submitted",
          _masked == "http://***@127.0.0.1:7890"
          and _stored_px == {"mode": "custom", "url": "http://alice:s3cr3t@127.0.0.1:7890"},
          (_masked, _stored_px))

    # Runtime effective_global_proxy_map precedence: direct > env; custom; system; account override > global
    os.environ["HTTPS_PROXY"] = "http://127.0.0.1:9999"
    A.set_global_proxy_config("direct", "")
    _map_direct = A.effective_global_proxy_map()
    A.set_global_proxy_config("custom", "http://127.0.0.1:7890")
    _map_custom = A.effective_global_proxy_map()
    _acc_dir = A.Account({"uid": "px-dir", "realm": "intl", "accessToken": "t", "proxyUrl": "direct"})
    _acc_inh = A.Account({"uid": "px-inh", "realm": "intl", "accessToken": "t"})
    with mock.patch.object(A, "read_system_proxy_map", return_value={"http": "http://127.0.0.1:7891", "https": "http://127.0.0.1:7891"}):
        A.set_global_proxy_config("system", "")
        _map_sys = A.effective_global_proxy_map()
    _win_parsed = A._parse_windows_proxy_server("http=127.0.0.1:7890;https=127.0.0.1:7890")
    check("effective_global_proxy_map honors direct/custom/system modes and Windows ProxyServer format",
          _map_direct == {}
          and _map_custom == {"http": "http://127.0.0.1:7890", "https": "http://127.0.0.1:7890"}
          and _map_sys == {"http": "http://127.0.0.1:7891", "https": "http://127.0.0.1:7891"}
          and _win_parsed == {"http": "http://127.0.0.1:7890", "https": "http://127.0.0.1:7890"},
          (_map_direct, _map_custom, _map_sys, _win_parsed))
    A.set_global_proxy_config("custom", "http://127.0.0.1:7890")
    check("account without proxyUrl inherits global custom proxy while account proxyUrl='direct' overrides it",
          _acc_inh.effective_proxy_map() == {"http": "http://127.0.0.1:7890", "https": "http://127.0.0.1:7890"}
          and _acc_dir.effective_proxy_map() == {},
          (_acc_inh.effective_proxy_map(), _acc_dir.effective_proxy_map()))
    # Compat layer GET/PUT /api/settings/proxy masks credentials and applies hot reload
    import qoder_wb_compat as W
    _orig_acc_dir = P.ACCOUNTS_DIR
    P.ACCOUNTS_DIR = _px_tmp
    try:
        class _FakeHandler:
            def __init__(self, body=None):
                raw = json.dumps(body).encode("utf-8") if body is not None else b""
                self.rfile = io.BytesIO(raw)
                self.headers = {"Content-Length": str(len(raw))} if body is not None else {}
                self.resp = None
            def _json(self, code, obj, extra_headers=None):
                self.resp = (code, obj)
            def _panel_ok(self):
                return True
            def _client_is_loopback(self):
                return True
        _h_put = _FakeHandler({"mode": "custom", "url": "http://u:pw123@127.0.0.1:7890"})
        W.handle_api(P, _h_put, "PUT", "/api/settings/proxy", {})
        _h_get = _FakeHandler()
        W.handle_api(P, _h_get, "GET", "/api/settings/proxy", {})
        _h_bad_probe = _FakeHandler({"mode": "custom", "url": "socks5://127.0.0.1:7890"})
        W.handle_api(P, _h_bad_probe, "POST", "/api/settings/proxy/probe", {})
        check("PUT/GET /api/settings/proxy persists, hot-reloads, masks password, and probe rejects socks5",
              _h_put.resp is not None and _h_put.resp[0] == 200
              and _h_get.resp is not None and _h_get.resp[0] == 200
              and _h_get.resp[1].get("mode") == "custom"
              and _h_get.resp[1].get("url") == "http://***@127.0.0.1:7890"
              and "pw123" not in json.dumps(_h_get.resp[1])
              and A.get_global_proxy_config().get("mode") == "custom"
              and _h_bad_probe.resp is not None and _h_bad_probe.resp[0] == 400,
              (_h_put.resp, _h_get.resp, _h_bad_probe.resp, A.get_global_proxy_config()))
    finally:
        P.ACCOUNTS_DIR = _orig_acc_dir
finally:
    A.set_global_proxy_config(_orig_px_cfg.get("mode", "env"), _orig_px_cfg.get("url", ""))
    if _env_bak_px is None:
        os.environ.pop("HTTPS_PROXY", None)
    else:
        os.environ["HTTPS_PROXY"] = _env_bak_px
    shutil.rmtree(_px_tmp, ignore_errors=True)

finish()
