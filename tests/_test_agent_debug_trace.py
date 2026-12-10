# -*- coding: utf-8 -*-
"""Agent 调试视图追踪回归测试（换号/重试时间线、工具与思考摘要、缓存命中对比、日志筛选 API）。

    python tests/_test_agent_debug_trace.py
"""
import io
import json
import os
import shutil
import sys
import tempfile
import time
import types
import unittest
import urllib.error
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import qoder_accounts as A
import qoder_proxy as P
import qoder_wb_compat as WB


def _sse_chunk(delta, finish_reason=None):
    payload = {"choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}]}
    return ("data: %s\n\n" % json.dumps(payload)).encode("utf-8")


class AgentDebugTraceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="qd-trace-test-")
        self.usage_log = os.path.join(self.tmp, "usage.jsonl")
        self._orig_usage_log = P.USAGE_LOG
        self._orig_usage_dir = P.USAGE_DIR
        self._orig_accounts_dir = P.ACCOUNTS_DIR
        self._orig_pool = P.POOL
        P.USAGE_LOG = self.usage_log
        P.USAGE_DIR = self.tmp
        P.ACCOUNTS_DIR = self.tmp
        with WB._USAGE_CACHE_LOCK:
            WB._USAGE_CACHE["size"] = -1

    def tearDown(self):
        P.USAGE_LOG = self._orig_usage_log
        P.USAGE_DIR = self._orig_usage_dir
        P.ACCOUNTS_DIR = self._orig_accounts_dir
        P.POOL = self._orig_pool
        with WB._USAGE_CACHE_LOCK:
            WB._USAGE_CACHE["size"] = -1
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_sse_trace_observes_tools_and_reasoning_without_prompt_leak(self):
        audit = {}
        frames = [
            _sse_chunk({"reasoning_content": "Let me inspect the file carefully."}),
            _sse_chunk({"tool_calls": [{"index": 0, "id": "call_1", "function": {"name": "Read", "arguments": '{"path":"/secret/key.pem"}'}}]}),
            _sse_chunk({"tool_calls": [{"index": 1, "id": "call_2", "function": {"name": "Bash", "arguments": '{"cmd":"ls"}'}}]}),
            _sse_chunk({"content": "Done."}, finish_reason="tool_calls"),
            b"data: [DONE]\n\n",
        ]
        out = list(P._sse_guard_empty_tool_turn(iter(frames), allowed_names={"Read", "Bash"}, audit=audit))
        self.assertEqual(len(out), 5)
        self.assertTrue(audit["output_has_tool_call"])
        self.assertEqual(audit["tool_call_count"], 2)
        self.assertEqual(audit["tool_names"], ["Read", "Bash"])
        self.assertEqual(audit["output_reasoning_chars"], len("Let me inspect the file carefully."))
        self.assertEqual(audit["output_content_chars"], len("Done."))
        self.assertEqual(audit["output_finish_reason"], "tool_calls")
        # Never leaks secret arguments or reasoning text
        self.assertNotIn("secret/key.pem", json.dumps(audit))
        self.assertNotIn("inspect the file", json.dumps(audit))

        # Non-tool turn still collects reasoning/content counts without raising EmptyToolEcho
        audit2 = {}
        frames2 = [
            _sse_chunk({"reasoning_content": "Thinking..."}),
            _sse_chunk({"content": ""}, finish_reason="stop"),
            b"data: [DONE]\n\n",
        ]
        out2 = list(P._sse_guard_empty_tool_turn(iter(frames2), allowed_names=None, audit=audit2))
        self.assertEqual(len(out2), 3)
        self.assertEqual(audit2["output_reasoning_chars"], len("Thinking..."))
        self.assertEqual(audit2["output_finish_reason"], "stop")

    def test_non_streaming_chat_obj_trace(self):
        audit = {}
        chat_obj = {
            "choices": [{
                "finish_reason": "tool_calls",
                "message": {
                    "content": "Checking files",
                    "reasoning_content": "Step 1: read config",
                    "tool_calls": [
                        {"id": "c1", "function": {"name": "Grep", "arguments": '{"q":"secret"}'}},
                        {"id": "c2", "function": {"name": "Read", "arguments": '{"p":"a.py"}'}},
                        {"id": "c3", "function": {"name": "Grep", "arguments": '{"q":"other"}'}},
                    ],
                },
            }]
        }
        P._capture_chat_obj_trace(chat_obj, audit)
        self.assertEqual(audit["tool_call_count"], 3)
        self.assertEqual(audit["tool_names"], ["Grep", "Read"])
        self.assertEqual(audit["output_reasoning_chars"], len("Step 1: read config"))
        self.assertEqual(audit["output_content_chars"], len("Checking files"))
        self.assertEqual(audit["output_finish_reason"], "tool_calls")

    def test_open_upstream_records_account_switch_timeline(self):
        pool = A.AccountPool(self.tmp, log=lambda *a, **k: None)
        a1 = A.Account({"uid": "acct1111", "nickname": "Alpha", "realm": "cn", "accessToken": "FAKE1", "expiresAt": time.time() + 3600})
        a2 = A.Account({"uid": "acct2222", "nickname": "Beta", "realm": "cn", "accessToken": "FAKE2", "expiresAt": time.time() + 3600})
        pool.accounts.extend([a1, a2])
        P.POOL = pool

        calls = {"n": 0}
        def fake_urlopen(req, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                raise urllib.error.HTTPError(req.full_url, 429, "Too Many Requests", {}, io.BytesIO(b"rate limited"))
            return io.BytesIO(b"")

        fake_sessions = types.SimpleNamespace(
            get=lambda acc: types.SimpleNamespace(headers=lambda *a, **k: {"X-Test-Uid": acc.uid})
        )
        ctx = {}
        with mock.patch.object(P, "SESSIONS", fake_sessions), \
             mock.patch.object(P, "validate_public_http_url", side_effect=lambda x: x), \
             mock.patch.object(P.urllib.request, "urlopen", side_effect=fake_urlopen):
            resp, used, _ = P.open_upstream(
                {"model": "Qwen3.8-Flash", "messages": [{"role": "user", "content": "hi"}]},
                target_realm="cn",
                usage_ctx=ctx,
            )
            resp.close()

        attempts = ctx.get("attempts") or []
        self.assertEqual(len(attempts), 2, attempts)
        self.assertEqual({attempts[0]["uid"], attempts[1]["uid"]}, {"acct1111", "acct2222"})
        self.assertEqual(attempts[0]["outcome"], "rate_429")
        self.assertEqual(attempts[0]["status"], 429)
        self.assertEqual(attempts[1]["outcome"], "ok")
        self.assertEqual(attempts[1]["status"], 200)
        self.assertEqual(attempts[1]["uid"], used.uid[:8])

    def test_logs_api_returns_trace_filters_and_cache_invalidation_summary(self):
        pool = A.AccountPool(self.tmp, log=lambda *a, **k: None)
        a1 = A.Account({"uid": "acct1111", "nickname": "Alpha", "realm": "cn", "accessToken": "FAKE1", "expiresAt": time.time() + 3600})
        a2 = A.Account({"uid": "acct2222", "nickname": "Beta", "realm": "cn", "accessToken": "FAKE2", "expiresAt": time.time() + 3600})
        pool.accounts.extend([a1, a2])
        P.POOL = pool

        # Row 1: sticky hit (90% cache hit) + tools + thinking
        P.record_usage(
            "claude-sonnet-4-5",
            {"prompt_tokens": 1000, "cached_tokens": 900, "completion_tokens": 120, "total_tokens": 1120},
            stream=True, elapsed_ms=1500, ttft_ms=300, gen_ms=1200,
            account="acct1111",
            session_trace={
                "protocol": "anthropic",
                "route_strategy": "expiring-first",
                "attempts": [{"uid": "acct1111", "nickname": "Alpha", "realm": "cn", "host": "api.qoder.sh", "outcome": "ok", "status": 200, "ms": 280}],
                "output_has_tool_call": True,
                "tool_call_count": 2,
                "tool_names": ["Read", "Edit"],
                "output_reasoning_chars": 420,
                "output_content_chars": 150,
                "output_finish_reason": "tool_calls",
            },
        )
        # Row 2: account switch happened -> cache miss (10% cache hit)
        P.record_usage(
            "claude-sonnet-4-5",
            {"prompt_tokens": 1000, "cached_tokens": 100, "completion_tokens": 80, "total_tokens": 1080},
            stream=True, elapsed_ms=2400, ttft_ms=900, gen_ms=1500,
            account="acct2222",
            session_trace={
                "protocol": "anthropic",
                "route_strategy": "expiring-first",
                "attempts": [
                    {"uid": "acct1111", "nickname": "Alpha", "realm": "cn", "host": "api.qoder.sh", "outcome": "rate_429", "status": 429, "ms": 200, "reason": "throttled"},
                    {"uid": "acct2222", "nickname": "Beta", "realm": "cn", "host": "api.qoder.sh", "outcome": "ok", "status": 200, "ms": 650},
                ],
                "output_has_tool_call": False,
                "output_reasoning_chars": 0,
                "output_content_chars": 300,
                "output_finish_reason": "stop",
            },
        )

        with WB._USAGE_CACHE_LOCK:
            WB._USAGE_CACHE["size"] = -1

        page_all = WB._build_logs_page(P, {"page": ["1"], "size": ["20"]})
        self.assertEqual(page_all["total"], 2)
        summary = page_all["agent_summary"]
        self.assertEqual(summary["cache_hit_rate"], 50.0)
        self.assertEqual(summary["sticky_cache_hit_rate"], 90.0)
        self.assertEqual(summary["switched_cache_hit_rate"], 10.0)
        self.assertEqual(summary["switched_requests"], 1)
        self.assertEqual(summary["tool_requests"], 1)
        self.assertEqual(summary["thinking_requests"], 1)
        self.assertEqual(summary["avg_ttft_ms"], 600)

        # Newest first: item[0] is switched turn, item[1] is tool+thinking turn
        self.assertEqual(page_all["items"][0]["trace"]["account_switches"], 1)
        self.assertEqual(len(page_all["items"][0]["trace"]["attempts"]), 2)
        self.assertEqual(page_all["items"][1]["trace"]["tool_names"], ["Read", "Edit"])
        self.assertEqual(page_all["items"][1]["trace"]["output_reasoning_chars"], 420)

        # Trace filters
        only_sw = WB._build_logs_page(P, {"trace": ["switched"]})
        self.assertEqual(only_sw["total"], 1)
        self.assertEqual(only_sw["items"][0]["trace"]["account_switches"], 1)

        only_tools = WB._build_logs_page(P, {"trace": ["tools"]})
        self.assertEqual(only_tools["total"], 1)
        self.assertEqual(only_tools["items"][0]["trace"]["tool_names"], ["Read", "Edit"])

        only_think = WB._build_logs_page(P, {"trace": ["thinking"]})
        self.assertEqual(only_think["total"], 1)
        self.assertGreater(only_think["items"][0]["trace"]["output_reasoning_chars"], 0)
        # Summary counts must remain stable across trace facets so clicking a 0-count facet never hides the strip
        self.assertEqual(only_think["agent_summary"]["total_requests"], 2)
        self.assertEqual(only_think["agent_summary"]["switched_requests"], 1)
        self.assertEqual(only_think["agent_summary"]["tool_requests"], 1)

        # Even when trace filter matches 0 rows (e.g. model=nonexistent vs trace=switched on non-switched model),
        # summary preserves base query totals so the insight strip stays visible and toggleable.
        empty_sw = WB._build_logs_page(P, {"account": ["acct1111"], "trace": ["switched"]})
        self.assertEqual(empty_sw["total"], 0)
        self.assertEqual(empty_sw["agent_summary"]["total_requests"], 1)
        self.assertEqual(empty_sw["agent_summary"]["switched_requests"], 0)
        self.assertEqual(empty_sw["agent_summary"]["tool_requests"], 1)

    def test_reasoning_tokens_fallback_for_historical_rows(self):
        """Rows with reasoning_tokens > 0 (e.g. legacy logs before output_reasoning_chars)
        must count toward thinking_requests and match trace=thinking."""
        now = time.time()
        rows = [
            {
                "at": now - 10,
                "model": "DeepSeek-Flash",
                "status": 200,
                "stream": True,
                "prompt_tokens": 1000,
                "completion_tokens": 200,
                "reasoning_tokens": 120,
                "total_tokens": 1200,
                "elapsed_ms": 1500,
                "account": "acct1111",
                "realm": "intl",
            },
            {
                "at": now - 5,
                "model": "DeepSeek-Flash",
                "status": 200,
                "stream": True,
                "prompt_tokens": 500,
                "completion_tokens": 50,
                "reasoning_tokens": 0,
                "total_tokens": 550,
                "elapsed_ms": 800,
                "account": "acct1111",
                "realm": "intl",
            },
        ]
        with open(self.usage_log, "w", encoding="utf-8") as f:
            for r in rows:
                f.write(json.dumps(r) + "\n")
        with WB._USAGE_CACHE_LOCK:
            WB._USAGE_CACHE["size"] = -1

        page_all = WB._build_logs_page(P, {})
        self.assertEqual(page_all["agent_summary"]["total_requests"], 2)
        self.assertEqual(page_all["agent_summary"]["thinking_requests"], 1)

        only_think = WB._build_logs_page(P, {"trace": ["thinking"]})
        self.assertEqual(only_think["total"], 1)
        self.assertEqual(only_think["items"][0]["trace"]["reasoning_tokens"], 120)
        self.assertEqual(only_think["items"][0]["trace"]["output_reasoning_chars"], 0)

    def test_all_streaming_protocols_wire_audit_trace(self):
        """Anthropic /v1/messages, OpenAI /v1/responses, and OpenAI /v1/chat/completions
        streaming paths must all pass audit=usage_ctx to recover_leaked_tool_calls."""
        parts = []
        for _f in ("qoder_proxy.py", "qoder_chat_routes.py", "qoder_inference_routes.py", "qoder_web_tools.py"):
            with open(os.path.join(ROOT, _f), encoding="utf-8") as f:
                parts.append(f.read())
        src = "\n".join(parts)
        import re as _re
        self.assertIn(
            "iter_inner_sse(upstream, holder=holder),\n"
            "                            allowed_names=_tool_names_from_payload(chat_req), audit=usage_ctx)",
            src,
        )
        self.assertIn(
            "iter_inner_sse(cur, holder=holder),\n"
            "                                        allowed_names=_tool_names_from_payload(chat_req), audit=usage_ctx)",
            src,
        )
        self.assertRegex(
            src,
            _re.compile(
                r"iter_inner_sse\(cur,\s*holder=holder,\s*chat_display=True\),\s*"
                r"allowed_names=(?:r\.)?_tool_names_from_payload\(payload\),\s*"
                r"audit=usage_ctx",
                _re.S,
            ),
        )
        self.assertIn("_capture_chat_obj_trace(obj, round_trace)", src)


if __name__ == "__main__":
    unittest.main(verbosity=2)
