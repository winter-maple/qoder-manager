# -*- coding: utf-8 -*-
"""Round 3 deep audit regression suite (all 4 P1 + 5 P2 findings).

    python tests/_test_round3_audit_fixes.py
"""
import io
import json
import math
import os
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time
try:
    import tomllib
except ImportError:
    tomllib = None
import types
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _suite_head import *  # noqa: F401,F403

P, A = bootstrap()
import qoder_agents as AG
import qoder_anthropic as AN
import qoder_pricing as PR
import qoder_wb_compat as WB

declare_suite(
    __file__,
    [
        "qoder_proxy.py",
        "qoder_accounts.py",
        "qoder_anthropic.py",
        "qoder_wb_compat.py",
        "qoder_pricing.py",
        "qoder_agents.py",
        "windows/installer/QoderManagerSetup.cs",
    ],
)


def _chat_chunk(delta, finish=None, **top):
    obj = {
        "id": "chatcmpl-r3",
        "object": "chat.completion.chunk",
        "created": 1,
        "model": "ultimate",
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
    }
    obj.update(top)
    return ("data: " + json.dumps(obj, ensure_ascii=False) + "\n\n").encode("utf-8")


def _envelope(raw_frame):
    body = P.strip_data_prefix(raw_frame.decode("utf-8"))
    return ("data: " + json.dumps({"statusCodeValue": 200, "body": body}, ensure_ascii=False) + "\n\n").encode("utf-8")


# ----------------------------------------------------------------------------
# [P1-1] Multi-tool calls with empty id and wire_index=0
# ----------------------------------------------------------------------------
print("[P1-1] Multi-tool calls with empty id and wire_index=0")
_two_noid = [
    _chat_chunk({"tool_calls": [{"index": 0, "id": "", "type": "function",
                                 "function": {"name": "search", "arguments": '{"q":"a"}'}}]}),
    _chat_chunk({"tool_calls": [{"index": 0, "id": "", "type": "function",
                                 "function": {"name": "fetch", "arguments": '{"u":"b"}'}}]}),
    _chat_chunk({}, finish="tool_calls"),
    b"data: [DONE]\n\n",
]

# Stream pipeline (recover_leaked_tool_calls)
_stream_calls = {}
_stream_err = None
try:
    for _raw in P.recover_leaked_tool_calls(iter(_two_noid)):
        _d = P.strip_data_prefix(_raw.decode("utf-8"))
        if not _d or _d == "[DONE]":
            continue
        _o = json.loads(_d)
        for _ch in _o.get("choices") or []:
            for _tc in (_ch.get("delta") or {}).get("tool_calls") or []:
                _idx = _tc["index"]
                _slot = _stream_calls.setdefault(_idx, {"id": "", "name": "", "args": []})
                if _tc.get("id"):
                    _slot["id"] = _tc["id"]
                _fn = _tc.get("function") or {}
                if _fn.get("name"):
                    _slot["name"] += _fn["name"]
                if _fn.get("arguments"):
                    _slot["args"].append(_fn["arguments"])
except Exception as exc:
    _stream_err = exc

check("P1-1a streaming two index=0 id='' calls succeed without EmptyToolEcho",
      _stream_err is None and len(_stream_calls) == 2, (_stream_err, _stream_calls))
check("P1-1b streaming preserves both names, distinct IDs, and valid JSON args",
      len(_stream_calls) == 2
      and _stream_calls[0]["name"] == "search"
      and _stream_calls[1]["name"] == "fetch"
      and _stream_calls[0]["id"] and _stream_calls[1]["id"]
      and _stream_calls[0]["id"] != _stream_calls[1]["id"]
      and json.loads("".join(_stream_calls[0]["args"])) == {"q": "a"}
      and json.loads("".join(_stream_calls[1]["args"])) == {"u": "b"},
      _stream_calls)

# Non-streaming aggregate_stream
_agg_err = None
_agg_calls = []
try:
    _comp = P.aggregate_stream([_envelope(f) for f in _two_noid], model="ultimate")
    _agg_calls = _comp["choices"][0]["message"].get("tool_calls") or []
except Exception as exc:
    _agg_err = exc

check("P1-1c aggregate_stream preserves both index=0 id='' calls",
      _agg_err is None
      and len(_agg_calls) == 2
      and [c["function"]["name"] for c in _agg_calls] == ["search", "fetch"]
      and _agg_calls[0]["id"] != _agg_calls[1]["id"]
      and json.loads(_agg_calls[0]["function"]["arguments"]) == {"q": "a"}
      and json.loads(_agg_calls[1]["function"]["arguments"]) == {"u": "b"},
      (_agg_err, _agg_calls))

# Direct call to _sse_guard_nameless_tool_calls with colliding index=0 and distinct IDs
_direct_guard_frames = [
    _chat_chunk({"tool_calls": [{"index": 0, "id": "call_1", "type": "function",
                                 "function": {"name": "search", "arguments": '{"q":"a"}'}}]}),
    _chat_chunk({"tool_calls": [{"index": 0, "id": "call_2", "type": "function",
                                 "function": {"name": "fetch", "arguments": '{"u":'}}]}),
    _chat_chunk({"tool_calls": [{"index": 0, "id": "call_2", "type": "function",
                                 "function": {"arguments": '"b"}'}}]}, finish="tool_calls"),
]
_dg_out = {}
for _raw in P._sse_guard_nameless_tool_calls(iter(_direct_guard_frames)):
    _o = json.loads(P.strip_data_prefix(_raw.decode("utf-8")))
    for _tc in (_o["choices"][0].get("delta") or {}).get("tool_calls") or []:
        _slot = _dg_out.setdefault(_tc["index"], {"id": "", "name": "", "args": ""})
        if _tc.get("id"):
            _slot["id"] = _tc["id"]
        _fn = _tc.get("function") or {}
        if _fn.get("name"):
            _slot["name"] += _fn["name"]
        if _fn.get("arguments"):
            _slot["args"] += _fn["arguments"]
check("P1-1d direct _sse_guard_nameless_tool_calls splits distinct IDs on same wire index",
      len(_dg_out) == 2
      and _dg_out[0]["name"] == "search" and _dg_out[1]["name"] == "fetch"
      and json.loads(_dg_out[1]["args"]) == {"u": "b"},
      _dg_out)


# ----------------------------------------------------------------------------
# [P1-2] _sse_recover_dsml preserves finish_reason / reasoning_content / tool_calls
# ----------------------------------------------------------------------------
print("[P1-2] _sse_recover_dsml preserves finish_reason and non-content delta fields")
_dsml_plain = [
    _chat_chunk({"content": "Explain DSML: "}),
    _chat_chunk({"content": "end.", "reasoning_content": "thought-tail"}, finish="length"),
]
_dsml_out1 = [json.loads(P.strip_data_prefix(r.decode("utf-8")))
              for r in P._sse_recover_dsml(iter(_dsml_plain))]
_fins1 = [c["choices"][0].get("finish_reason") for c in _dsml_out1 if c["choices"][0].get("finish_reason")]
_reas1 = [c["choices"][0].get("delta", {}).get("reasoning_content")
          for c in _dsml_out1 if c["choices"][0].get("delta", {}).get("reasoning_content")]
_txt1 = "".join(c["choices"][0].get("delta", {}).get("content") or "" for c in _dsml_out1)
check("P1-2a plain DSML mention preserves finish_reason=length",
      _fins1 == ["length"], (_fins1, _dsml_out1))
check("P1-2b plain DSML mention preserves reasoning_content exactly once",
      _reas1 == ["thought-tail"] and _txt1 == "Explain DSML: end.", (_reas1, _txt1))

_dsml_first_fin = [
    _chat_chunk({"content": "About DSML only", "reasoning_content": "think-1"}, finish="length"),
]
_dsml_out2 = [json.loads(P.strip_data_prefix(r.decode("utf-8")))
              for r in P._sse_recover_dsml(iter(_dsml_first_fin))]
_fins2 = [c["choices"][0].get("finish_reason") for c in _dsml_out2 if c["choices"][0].get("finish_reason")]
_reas2 = [c["choices"][0].get("delta", {}).get("reasoning_content")
          for c in _dsml_out2 if c["choices"][0].get("delta", {}).get("reasoning_content")]
check("P1-2c single-chunk DSML frame preserves reasoning_content (once) and finish_reason",
      _fins2 == ["length"] and _reas2 == ["think-1"], (_fins2, _reas2))


# ----------------------------------------------------------------------------
# [P1-3] Real-time daily quota updates & canonical model alias normalization
# ----------------------------------------------------------------------------
print("[P1-3] Real-time daily quota updates & model alias normalization")
with tempfile.TemporaryDirectory(prefix="r3-quota-") as _qtmp:
    _acc = A.Account({"uid": "u-quota-r3", "realm": "intl", "accessToken": "dt-x"})
    _acc.enabled = True
    _acc.expires_at = time.time() + 3600
    _acc.model_daily_token_limit = 50000
    _acc.daily_token_limit = 100000
    _acc.daily_credit_limit = 20.0

    _orig_pool = P.POOL
    _orig_usage_dir = P.USAGE_DIR
    _orig_usage_log = P.USAGE_LOG
    _orig_usage_sum = P.USAGE_SUMMARY
    try:
        P.POOL = types.SimpleNamespace(get=lambda uid: _acc if uid == _acc.uid else None)
        P.USAGE_DIR = _qtmp
        P.USAGE_LOG = os.path.join(_qtmp, "usage.jsonl")
        P.USAGE_SUMMARY = os.path.join(_qtmp, "usage-summary.json")

        P.record_usage(
            "Qwen3.8-Max",
            {"prompt_tokens": 55000, "completion_tokens": 5000, "total_tokens": 60000, "credits": 5.0},
            account=_acc.uid,
        )

        check("P1-3a record_usage updates daily_tokens_today & daily_credits_today immediately",
              _acc.daily_tokens_today == 60000 and _acc.daily_credits_today == 5.0,
              (_acc.daily_tokens_today, _acc.daily_credits_today))
        check("P1-3b model_daily_token_limit immediately blocks original name and aliases/case/prefix",
              all(
                  _acc.model_token_limit_blocked(m) is True and _acc.ready(model=m) is False
                  for m in (
                      "Qwen3.8-Max",
                      "qwen3.8-max-preview",
                      "qmodel_preview",
                      "QWEN3.8-MAX",
                      "qwen/qwen3.8-max",
                      "qmodel_38max",
                  )
              ),
              _acc.model_daily_tokens)

        # Unrelated model is not blocked
        check("P1-3c unrelated model remains allowed under model_daily_token_limit",
              _acc.model_token_limit_blocked("cmodel") is False
              and _acc.ready(model="cmodel") is True)

        # fold_daily_usage aggregates across alias spellings in usage.jsonl
        P.record_usage(
            "qwen3.8-max-preview",
            {"prompt_tokens": 35000, "completion_tokens": 5000, "total_tokens": 40000, "credits": 16.0},
            account=_acc.uid,
        )
        _folded = A.fold_daily_usage(P.USAGE_LOG)
        check("P1-3d fold_daily_usage merges aliases into canonical key",
              _folded["model_tokens"].get(_acc.uid, {}).get("qmodel_38max") == 100000
              and _folded["tokens"].get(_acc.uid) == 100000,
              _folded)
        check("P1-3e daily_token_limit and daily_credit_limit fire immediately via record_usage",
              _acc.daily_limit_blocked() is True and _acc.credit_limit_reached() is True,
              (_acc.daily_tokens_today, _acc.daily_credits_today))

        # Unknown/custom model still normalizes case and provider prefix
        _acc2 = A.Account({"uid": "u-quota-r3-custom", "realm": "intl", "accessToken": "dt-x"})
        _acc2.enabled = True
        _acc2.expires_at = time.time() + 3600
        _acc2.model_daily_token_limit = 50000
        _acc2.note_daily_usage(tokens=60000, credit=0.0, model="claude-sonnet-4-6")
        check("P1-3e2 custom/BYOK model normalizes case & provider prefix",
              _acc2.model_token_limit_blocked("CLAUDE-SONNET-4-6") is True
              and _acc2.model_token_limit_blocked("anthropic/claude-sonnet-4-6") is True,
              _acc2.model_daily_tokens)

        # Midnight rollover: yesterday's counters do not block today
        _acc._daily_usage_day = "2020-01-01"
        check("P1-3f stale yesterday usage does not block today",
              _acc.daily_limit_blocked() is False
              and _acc.credit_limit_reached() is False
              and _acc.model_token_limit_blocked("Qwen3.8-Max") is False)
        _acc.note_daily_usage(tokens=100, credit=0.5, model="Qwen3.8-Max")
        check("P1-3g note_daily_usage resets counters on date rollover",
              _acc.daily_tokens_today == 100 and _acc.daily_credits_today == 0.5,
              (_acc.daily_tokens_today, _acc.daily_credits_today))
    finally:
        P.POOL = _orig_pool
        P.USAGE_DIR = _orig_usage_dir
        P.USAGE_LOG = _orig_usage_log
        P.USAGE_SUMMARY = _orig_usage_sum


# ----------------------------------------------------------------------------
# [P1-4] Windows installer directory guard & manifest-driven uninstaller
# ----------------------------------------------------------------------------
print("[P1-4] Windows installer & uninstaller path boundary + manifest safety")
_setup_path = os.path.join(ROOT, "windows", "installer", "QoderManagerSetup.cs")
_setup_src = open(_setup_path, encoding="utf-8").read()
_ps_match = re.search(r'string psScript = @"([\s\S]*?)";', _setup_src)
check("P1-4a extracted embedded uninstall.ps1 template", _ps_match is not None)
_ps_script = _ps_match.group(1).replace('""', '"') if _ps_match else ""

check("P1-4b installer validates directory in both RunInstall and OnInstallClick",
      "ValidateInstallDir(" in _setup_src
      and _setup_src.count("ValidateInstallDir(") >= 3)
check("P1-4c installer writes install-manifest.txt",
      "WriteInstallManifest(" in _setup_src and "install-manifest.txt" in _ps_script)
check("P1-4d uninstall.ps1 removes unbounded StartsWith($norm)/IndexOf($norm), recursive Get-ChildItem wipe, and rmdir /s /q",
      "StartsWith($norm," not in _ps_script
      and "IndexOf($norm," not in _ps_script
      and "Get-ChildItem -LiteralPath $InstallDir -Force | ForEach-Object" not in _ps_script
      and "rmdir /s /q" not in _ps_script
      and "StartsWith($normPrefix," in _ps_script
      and "Test-PathBoundaryMatch" in _ps_script)

if sys.platform == "win32":
    _ps_check = (
        "$src = Get-Content -Raw -Encoding UTF8 '" + _setup_path.replace("'", "''") + "'; "
        "$m = [regex]::Match($src, 'string psScript = @\"([\\s\\S]*?)\";'); "
        "$ps = $m.Groups[1].Value.Replace('\"\"', '\"'); "
        "$t=$null; $e=$null; "
        "[void][System.Management.Automation.Language.Parser]::ParseInput($ps, [ref]$t, [ref]$e); "
        "$fn = [regex]::Match($ps, 'function Test-PathBoundaryMatch[\\s\\S]*?\\r?\\n\\}').Value; "
        "Invoke-Expression $fn; "
        "$r = @("
        "$e.Count, "
        "(Test-PathBoundaryMatch 'C:\\Qoder-dev\\python.exe' 'C:\\Qoder'), "
        "(Test-PathBoundaryMatch 'C:\\Qoder\\python\\python.exe' 'C:\\Qoder'), "
        "(Test-PathBoundaryMatch 'python.exe \"C:\\Qoder\\qoder_proxy.py\"' 'C:\\Qoder'), "
        "(Test-PathBoundaryMatch 'python.exe C:\\Qoder2\\app.py' 'C:\\Qoder')"
        "); "
        "Write-Output ($r -join ',')"
    )
    _proc = subprocess.run(
        ["powershell.exe", "-NoProfile", "-Command", _ps_check],
        capture_output=True, text=True, timeout=15,
    )
    check("P1-4e PowerShell AST parse clean & boundary matcher rejects sibling dirs",
          _proc.returncode == 0 and _proc.stdout.strip() == "0,False,True,True,False",
          (_proc.returncode, _proc.stdout.strip(), _proc.stderr.strip()))


# ----------------------------------------------------------------------------
# [P2-1] validate_public_http_url blocks RFC 6598 CGNAT 100.64.0.0/10
# ----------------------------------------------------------------------------
print("[P2-1] validate_public_http_url blocks RFC 6598 CGNAT 100.64.0.0/10")
for _label, _fn in (("qoder_proxy", P.validate_public_http_url),
                    ("qoder_accounts", A.validate_public_http_url)):
    for _bad_url in (
        "http://100.64.0.1/",
        "https://100.127.255.254/api",
        "http://[::ffff:100.64.0.1]/",
        "http://[64:ff9b::100.64.0.1]/",
    ):
        _blocked = False
        try:
            _fn(_bad_url)
        except ValueError:
            _blocked = True
        check("P2-1 %s rejects %s" % (_label, _bad_url), _blocked)

    # DNS resolving to CGNAT IP must also be rejected
    with mock.patch.object(socket, "getaddrinfo",
                           return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("100.64.10.20", 80))]):
        _dns_blocked = False
        try:
            _fn("http://cgnat.example.test/")
        except ValueError:
            _dns_blocked = True
        check("P2-1 %s rejects DNS resolving to 100.64.10.20" % _label, _dns_blocked)

    # Legitimate public literal and allow_local loopback remain allowed
    check("P2-1 %s allows public literal 1.1.1.1" % _label,
          _fn("https://1.1.1.1/") == "https://1.1.1.1/")
    check("P2-1 %s allows ::ffff:127.0.0.1 when allow_local=True" % _label,
          _fn("http://[::ffff:127.0.0.1]/", allow_local=True) == "http://[::ffff:127.0.0.1]/")


# ----------------------------------------------------------------------------
# [P2-2] ?realm= query parameter blocks cross-realm queue failover
# ----------------------------------------------------------------------------
print("[P2-2] ?realm= query parameter respected on queue failover")
_QUEUE_BODY = '{"code":"403","message":"{\\"code\\":\\"10605\\",\\"isQueued\\":true,\\"retryAfterSeconds\\":30}"}'


class _QueueResp:
    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()
        return False

    def close(self):
        pass


def _run_chat_stream_failover(req_path, headers=None):
    calls = []

    def _fake_open(payload, session_key=None, target_realm=None, usage_ctx=None, **kw):
        calls.append(target_realm)
        if usage_ctx is not None:
            usage_ctx["realm"] = target_realm or "cn"
        acc = types.SimpleNamespace(uid="u-q", realm=target_realm or "cn",
                                    note_error=lambda *a, **k: 0,
                                    note_unknown_failure=lambda *a, **k: None)
        return _QueueResp(), acc, None

    def _fake_sse(resp, holder=None, **kw):
        raise P.UpstreamStatus(403, _QUEUE_BODY)
        yield  # pragma: no cover

    body = json.dumps({"model": "DeepSeek-Flash", "stream": True,
                       "messages": [{"role": "user", "content": "hi"}]}).encode("utf-8")
    h = P.Handler.__new__(P.Handler)
    h.path = req_path
    h.command = "POST"
    h.headers = dict(headers or {})
    h.headers["Content-Length"] = str(len(body))
    h.rfile = io.BytesIO(body)
    h.wfile = io.BytesIO()
    h.client_address = ("127.0.0.1", 55555)
    h.key_entry = None
    h.realm_used = None
    h.realm_reason = ""
    h._chunked = False
    h._authorized = lambda: True
    h._model_precheck = lambda m, r: None
    h._key_id_for_usage = lambda: "k-test"
    h._key_realm = lambda: None
    h._error = lambda *a, **k: None
    h._rate_limited = lambda *a, **k: None
    h._sse_begin = lambda: None
    h._sse_write = lambda chunk: None
    h._sse_end = lambda: None

    fake_pool = types.SimpleNamespace(count_ready=lambda realm, model=None: 2 if realm == "intl" else 0)
    with mock.patch.object(P, "open_upstream", side_effect=_fake_open), \
         mock.patch.object(P, "iter_inner_sse", side_effect=_fake_sse), \
         mock.patch.object(P, "POOL", fake_pool), \
         mock.patch.object(P, "record_error", lambda *a, **k: None), \
         mock.patch.object(P, "CURRENT_REALM", "cn"), \
         mock.patch.object(P.time, "sleep", lambda _s: None):
        h._do_POST()
    return calls


_calls_query = _run_chat_stream_failover("/v1/chat/completions?realm=cn")
check("P2-2a ?realm=cn without X-Realm NEVER fails over to intl",
      bool(_calls_query) and all(r == "cn" for r in _calls_query) and "intl" not in _calls_query,
      _calls_query)

_calls_auto = _run_chat_stream_failover("/v1/chat/completions")
check("P2-2b unspecified realm still fails over to intl when cn queues",
      "intl" in _calls_auto, _calls_auto)


# ----------------------------------------------------------------------------
# [P2-3] stream_anthropic_events & chat_to_messages stop_reason with mixed tools
# ----------------------------------------------------------------------------
print("[P2-3] Anthropic stop_reason with mixed dropped nameless + valid tool")
def _an_events(chunks):
    out = []
    for raw in AN.stream_anthropic_events(chunks, model="claude-sonnet-4-6", holder={}):
        for part in raw.decode("utf-8").split("\n\n"):
            if "data: " in part:
                out.append(json.loads(part.split("data: ", 1)[1]))
    return out


_mixed_chunks = [
    _chat_chunk({"tool_calls": [{"index": 0, "id": "c0", "function": {"arguments": '{"a":1}'}}]}),
    _chat_chunk({"tool_calls": [{"index": 1, "id": "c1", "function": {"name": "search", "arguments": '{"q":"x"}'}}]},
                finish="tool_calls"),
    b"data: [DONE]\n\n",
]
_ev_mixed = _an_events(_mixed_chunks)
_starts_mixed = [e for e in _ev_mixed if e.get("type") == "content_block_start"]
_md_mixed = [e for e in _ev_mixed if e.get("type") == "message_delta"]
check("P2-3a streaming mixed nameless + valid tool emits tool_use and keeps stop_reason=tool_use",
      len(_starts_mixed) == 1
      and _starts_mixed[0]["content_block"]["name"] == "search"
      and _md_mixed[-1]["delta"]["stop_reason"] == "tool_use",
      (_starts_mixed, _md_mixed))

_text_plus_nameless = [
    _chat_chunk({"content": "trying tool..."}),
    _chat_chunk({"tool_calls": [{"index": 0, "id": "c0", "function": {"arguments": '{"a":1}'}}]},
                finish="tool_calls"),
    b"data: [DONE]\n\n",
]
_ev_tn = _an_events(_text_plus_nameless)
_md_tn = [e for e in _ev_tn if e.get("type") == "message_delta"]
check("P2-3b streaming text + only-nameless tool downgrades stop_reason to end_turn",
      _md_tn[-1]["delta"]["stop_reason"] == "end_turn", _md_tn)

_nonstream_nameless = AN.chat_to_messages(
    {"model": "claude-sonnet-4-6",
     "choices": [{"finish_reason": "tool_calls",
                  "message": {"role": "assistant", "content": "hi",
                              "tool_calls": [{"id": "c0", "function": {"name": "", "arguments": "{}"}}]}}]},
    model="claude-sonnet-4-6",
)
check("P2-3c non-streaming all-nameless tools downgrades stop_reason to end_turn",
      _nonstream_nameless["stop_reason"] == "end_turn", _nonstream_nameless)


# ----------------------------------------------------------------------------
# [P2-4] qoder_wb_compat & qoder_pricing boundary fixes
# ----------------------------------------------------------------------------
print("[P2-4] qoder_wb_compat upload limit, chunked JSON, NaN pricing, logs clear lock")
class _StubHandler:
    def __init__(self, raw=b"", headers=None):
        self.headers = dict(headers or {})
        self.rfile = io.BytesIO(raw)
        self.wfile = io.BytesIO()
        self.close_connection = False
        self.status = None
        self.payload = None
        self.extra_headers = {}

    def _panel_ok(self):
        return True

    def _json(self, code, data, extra_headers=None):
        self.status = code
        self.payload = data
        self.extra_headers = dict(extra_headers or {})


# 1) Upload > 20MB -> 413 + close_connection=True (does not silently truncate)
_oversized_h = _StubHandler(b"x" * 64, headers={"Content-Length": str(20 * 1024 * 1024 + 50),
                                                 "Content-Type": "application/json"})
_up_exc = None
try:
    WB._parse_multipart_files(_oversized_h)
except WB.BadRequestBody as exc:
    _up_exc = exc
check("P2-4a _parse_multipart_files >20MB raises 413 BadRequestBody & closes connection",
      isinstance(_up_exc, WB.BadRequestBody)
      and _up_exc.status == 413
      and _up_exc.close_connection is True
      and _oversized_h.close_connection is True,
      (_up_exc, getattr(_up_exc, "status", None), _oversized_h.close_connection))

# 2) Chunked JSON body decoded cleanly
_chunk_payload = b'{"hello":"chunked"}'
_chunk_wire = ("%x\r\n" % len(_chunk_payload)).encode("ascii") + _chunk_payload + b"\r\n0\r\n\r\n"
_chunk_h = _StubHandler(_chunk_wire, headers={"Transfer-Encoding": "chunked"})
_parsed_chunk = WB._read_json_body(_chunk_h)
check("P2-4b _read_json_body decodes Transfer-Encoding: chunked",
      _parsed_chunk == {"hello": "chunked"}, _parsed_chunk)

# 3) PUT /api/settings/pricing rejects NaN / Infinity / negative / bool and writes atomically on valid input
with tempfile.TemporaryDirectory(prefix="r3-wb-") as _wbtmp:
    _io_lock_used = []

    class _SpyLock:
        def __init__(self, tag):
            self._lock = threading.Lock()
            self.tag = tag

        def __enter__(self):
            self._lock.acquire()
            _io_lock_used.append(self.tag)
            return self

        def __exit__(self, *a):
            self._lock.release()

    _usage_log = os.path.join(_wbtmp, "usage.jsonl")
    open(_usage_log, "w", encoding="utf-8").write('{"total_tokens":1}\n')
    _px_stub = types.SimpleNamespace(
        USAGE_DIR=_wbtmp,
        USAGE_LOG=_usage_log,
        _USAGE_IO_LOCK=_SpyLock("io"),
        _lock=_SpyLock("mem"),
        _usage={"requests": 5},
        _empty_stats=lambda: {"requests": 0},
        _same_origin_request_ok=lambda hdrs: True,
        qoder_pricing=PR,
        _atomic_write_text=P._atomic_write_text,
    )

    for _bad_label, _bad_body in (
        ("NaN", b'{"cmodel": {"in": NaN, "cached": 0.5, "out": 1.0}}'),
        ("Infinity", b'{"cmodel": {"in": Infinity, "cached": 0.5, "out": 1.0}}'),
        ("negative", b'{"cmodel": {"in": -1.0, "cached": 0.5, "out": 1.0}}'),
        ("bool", b'{"cmodel": {"in": true, "cached": 0.5, "out": 1.0}}'),
    ):
        _ph = _StubHandler(_bad_body, headers={"Content-Length": str(len(_bad_body))})
        WB.handle_api(_px_stub, _ph, "PUT", "/api/settings/pricing", {})
        check("P2-4c PUT /api/settings/pricing rejects %s with 400" % _bad_label,
              _ph.status == 400 and not os.path.exists(os.path.join(_wbtmp, "pricing-overrides.json")),
              (_ph.status, _ph.payload))

    # Valid pricing write succeeds and produces strict JSON
    _good_body = b'{"cmodel": {"in": 2.5, "cached": 0.5, "out": 10.0}}'
    _ph_ok = _StubHandler(_good_body, headers={"Content-Length": str(len(_good_body))})
    WB.handle_api(_px_stub, _ph_ok, "PUT", "/api/settings/pricing", {})
    check("P2-4d PUT /api/settings/pricing writes valid finite prices",
          _ph_ok.status == 200 and os.path.isfile(os.path.join(_wbtmp, "pricing-overrides.json")),
          (_ph_ok.status, _ph_ok.payload))

    # load_overrides ignores NaN/negative if manually corrupted on disk
    with open(os.path.join(_wbtmp, "pricing-overrides.json"), "w", encoding="utf-8") as _fh:
        _fh.write('{"bad_nan": [NaN, 1, 2], "bad_neg": [-1, 1, 2], "good": [1.0, 0.2, 3.0]}')
    _ov_loaded = PR.load_overrides(_wbtmp)
    check("P2-4e qoder_pricing.load_overrides drops NaN/negative entries",
          "bad_nan" not in _ov_loaded and "bad_neg" not in _ov_loaded and _ov_loaded.get("good") == (1.0, 0.2, 3.0),
          _ov_loaded)

    # 4) POST /api/logs/clear acquires _USAGE_IO_LOCK before _lock
    _ch = _StubHandler(b"{}", headers={"Content-Length": "2"})
    WB.handle_api(_px_stub, _ch, "POST", "/api/logs/clear", {})
    check("P2-4f POST /api/logs/clear acquires _USAGE_IO_LOCK + _lock and clears log/stats",
          _ch.status == 200
          and _io_lock_used == ["io", "mem"]
          and _px_stub._usage["requests"] == 0
          and os.path.getsize(_usage_log) == 0,
          (_ch.status, _io_lock_used, _px_stub._usage))


# ----------------------------------------------------------------------------
# [P2-5] qoder_agents.py TOML editor handles multiline strings & quoted headers
# ----------------------------------------------------------------------------
print("[P2-5] qoder_agents TOML editor multiline strings & quoted table headers")
_toml_multiline_trap = '''[codex]
note = """
Example snippet:
[model_providers.qoder-proxy]
base_url = "http://fake.example/v1"
"""

[model_providers.qoder-proxy]
name = "Old"
base_url = "http://old.example/v1"
'''
_res1 = AG.toml_upsert_table(_toml_multiline_trap, "model_providers.qoder-proxy", {
    "name": "Qoder Gateway",
    "base_url": "http://127.0.0.1:8790/v1",
    "wire_api": "responses",
})
if tomllib is not None:
    _parsed1 = tomllib.loads(_res1)
    check("P2-5a multiline string fake header does not hijack toml_upsert_table",
          _parsed1["model_providers"]["qoder-proxy"]["base_url"] == "http://127.0.0.1:8790/v1"
          and _parsed1["model_providers"]["qoder-proxy"]["wire_api"] == "responses"
          and "base_url" not in _parsed1["codex"]
          and "[model_providers.qoder-proxy]" in _parsed1["codex"]["note"],
          _parsed1)
else:
    check("P2-5a multiline string fake header does not hijack toml_upsert_table",
          'http://fake.example/v1' in _res1
          and 'base_url = "http://127.0.0.1:8790/v1"' in _res1
          and 'http://old.example/v1' not in _res1
          and 'wire_api = "responses"' in _res1,
          _res1)

_toml_quoted_header = '''model_provider = "other"

[model_providers."qoder-proxy"]
name = "Existing"
base_url = "http://stale/v1"

[[mcp_servers]]
name = "demo"
'''
_res2 = AG.toml_upsert_top_key(_toml_quoted_header, "model_provider", "qoder-proxy")
_res2 = AG.toml_upsert_table(_res2, "model_providers.qoder-proxy", {
    "name": "Qoder Gateway",
    "base_url": "http://127.0.0.1:8790/v1",
})
if tomllib is not None:
    _parsed2 = tomllib.loads(_res2)
    check("P2-5b quoted table header matched in-place without duplicate table & preserves [[array]]",
          _parsed2["model_provider"] == "qoder-proxy"
          and _parsed2["model_providers"]["qoder-proxy"]["base_url"] == "http://127.0.0.1:8790/v1"
          and _parsed2["mcp_servers"] == [{"name": "demo"}],
          _parsed2)
else:
    check("P2-5b quoted table header matched in-place without duplicate table & preserves [[array]]",
          'model_provider = "qoder-proxy"' in _res2
          and 'base_url = "http://127.0.0.1:8790/v1"' in _res2
          and 'http://stale/v1' not in _res2
          and '[[mcp_servers]]' in _res2
          and _res2.count('qoder-proxy') == 2,
          _res2)

_toml_ml_value = '''[model_providers.qoder-proxy]
base_url = """
http://old-multiline/v1
"""
'''
_res3 = AG.toml_upsert_table(_toml_ml_value, "model_providers.qoder-proxy", {
    "base_url": "http://127.0.0.1:8790/v1",
})
if tomllib is not None:
    _parsed3 = tomllib.loads(_res3)
    check("P2-5c replacing multiline value removes continuation lines cleanly",
          _parsed3["model_providers"]["qoder-proxy"]["base_url"] == "http://127.0.0.1:8790/v1",
          _parsed3)
else:
    check("P2-5c replacing multiline value removes continuation lines cleanly",
          'base_url = "http://127.0.0.1:8790/v1"' in _res3
          and 'http://old-multiline/v1' not in _res3
          and '"""' not in _res3,
          _res3)

finish()
