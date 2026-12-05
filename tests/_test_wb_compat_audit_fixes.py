"""WebUI compat + core audit regression suite.

    python tests/_test_wb_compat_audit_fixes.py

Covers verified bugs fixed in the full-stack audit:
  1. SOTA dedicated credits not double-subtracted + remain_effective persisted
  2. _extract_expiries does not double-count composition + packages
  3. qoder_pricing overrides work via canonical key and alias without duplicate table rows
  4. POST /api/tasks/travel writes int amount (never dict) + /api/stats/credits & /api/task-logs survive dict rows
  5. GET/PUT /api/accounts/order persists custom order
  6. POST /api/logout revokes panel session token server-side
  7. POST /api/auth/start (target uid) + GET /api/auth/poll (unknown -> invalid, message preserved, account_mismatch)
  8. PUT /api/accounts/<uid>/proxy normalizes "__direct__" -> "direct"
  9. Read-only account mapping/pool counts never invoke acc.refresh(); breaker/balance/degrade/session-dead mapped & cleared
 10. /api/account-risk ignores manual force-cooling and exposes needs_review=True
 11. /api/accounts/refresh-credits & /credits honor realm and do not fake success on failure
 12. POST /api/keys validates short/duplicate custom_token
 13. GET /api/agents/template returns HTTP 400 on invalid input
 14. GET /api/qoder/settings exposes raw *_setting fields and blocks can_shutdown on forwarded requests
 15. _load_usage_rows handles cached_reported=False, auto resolved cost, and CURRENT_REALM cache invalidation
 16. _build_model_catalog & /api/playground/models expose off effort, banned/disabled, and filter playground models
 17. _handle_playground_chat sends [DONE] and returns HTTP error JSON on first-chunk UpstreamStatus
 18. should_serve_webui_get allows /logs/index.txt and _parse_changelog reports accurate total/truncated
"""
import io
import json
import os
import shutil
import sys
import tempfile
import time
import types

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tests"))
from _suite_head import declare_suite

import qoder_accounts as QA
import qoder_activity as ACT
import qoder_pricing as PR
import qoder_proxy as P
import qoder_settings as ST
import qoder_tasks as QT
import qoder_wb_compat as WB

declare_suite(__file__, ["qoder_wb_compat.py", "qoder_accounts.py", "qoder_pricing.py"])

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
    def __init__(self, body=None, headers=None, loopback=True, token="tok-test-1"):
        self.headers = dict(headers or {})
        raw = b"" if body is None else json.dumps(body).encode("utf-8")
        self.headers.setdefault("Content-Length", str(len(raw)))
        self.rfile = io.BytesIO(raw)
        self.wfile = io.BytesIO()
        self.status = None
        self.payload = None
        self.extra_headers = {}
        self.sse_chunks = []
        self.sse_started = False
        self.sse_ended = False
        self._loopback = loopback
        self._tok = token

    def _panel_ok(self):
        return True

    def _panel_token(self):
        return self._tok

    def _client_is_loopback(self):
        return self._loopback

    def _model_precheck(self, model, realm):
        return None

    def _json(self, code, data, extra_headers=None):
        self.status = code
        self.payload = data
        self.extra_headers = dict(extra_headers or {})

    def _sse_begin(self):
        self.sse_started = True
        self.status = 200

    def _sse_write(self, chunk):
        self.sse_chunks.append(chunk)

    def _sse_end(self):
        self.sse_ended = True

    def send_response(self, code):
        self.status = code

    def send_header(self, k, v):
        self.extra_headers[k] = v

    def end_headers(self):
        pass


TMP = tempfile.mkdtemp(prefix="qd-wb-audit-")
ACC_DIR = os.path.join(TMP, "accounts")
USG_DIR = os.path.join(TMP, "usage")
os.makedirs(ACC_DIR, exist_ok=True)
os.makedirs(USG_DIR, exist_ok=True)
USAGE_LOG = os.path.join(USG_DIR, "usage.jsonl")

try:
    print("[wb-audit] 1. Credits split (SOTA) & expiries deduplication")
    # Simulate stale disk snapshot where remain_effective excluded SOTA while composition includes it
    exp_future = int(time.time()) + 5 * 86400
    cred_sota = {
        "remain": 3800,
        "remain_effective": 1800,  # stale pre-fix snapshot!
        "composition": [
            {"kind": "plan", "name": "套餐内 Credits", "remain": 1500, "used": 0, "size": 1500, "expires_at": exp_future},
            {"kind": "pack", "name": "资源包", "remain": 300, "used": 0, "size": 300, "expires_at": exp_future},
            {"kind": "sota", "name": "SOTA 专属", "remain": 2000, "used": 0, "size": 2000},
        ],
        "packages": [
            {"name": "基础额度", "remain": 1500, "used": 0, "size": 1500, "expires_at": exp_future},
            {"name": "赠送/签到额度", "remain": 300, "used": 0, "size": 300, "expires_at": exp_future},
        ],
    }
    gen, ded = WB._split_credits(P, cred_sota)
    check("A1 _split_credits does not double-subtract SOTA (general=1800, dedicated=2000)",
          gen == 1800 and ded == 2000, (gen, ded))
    exps = WB._extract_expiries(cred_sota)
    exp_total = sum(e["amount"] for e in exps)
    check("A2 _extract_expiries does not double-count composition + packages (total=1800, len=2)",
          len(exps) == 2 and exp_total == 1800, (exps, exp_total))

    # Also verify qoder_accounts.fetch_credits persists remain_effective including SOTA
    acc_fetch = QA.Account({"uid": "u-sota-1", "nickname": "sota", "realm": "intl", "accessToken": "tok"})
    orig_http = QA.http_json
    try:
        QA.http_json = lambda *a, **k: {
            "userQuota": {"remaining": 1500, "used": 0, "total": 1500},
            "addOnQuota": {"remaining": 300, "used": 0, "total": 300},
            "sotaQuota": {"remaining": 2000, "used": 0, "total": 2000},
        }
        r_fc = acc_fetch.fetch_credits()
        check("A3 fetch_credits persists remain_effective including SOTA (3800)",
              r_fc.get("ok") and acc_fetch.credits.get("remain") == 3800
              and acc_fetch.credits.get("remain_effective") == 3800,
              acc_fetch.credits)
    finally:
        QA.http_json = orig_http

    print("[wb-audit] 2. Pricing overrides (canonical key & alias)")
    ov_by_key = {"qmodel_latest": (9.0, 2.0, 18.0)}
    ov_by_alias = {"qwen3.7-max": (7.0, 1.5, 14.0)}
    check("A4 price_for alias hits canonical key override",
          PR.price_for("Qwen3.7-Max", ov_by_key) == (9.0, 2.0, 18.0),
          PR.price_for("Qwen3.7-Max", ov_by_key))
    check("A5 price_for canonical key hits alias override",
          PR.price_for("qmodel_latest", ov_by_alias) == (7.0, 1.5, 14.0),
          PR.price_for("qmodel_latest", ov_by_alias))
    with open(os.path.join(USG_DIR, "pricing-overrides.json"), "w", encoding="utf-8") as fh:
        json.dump({"qwen3.7-max": {"in": 7.0, "cached": 1.5, "out": 14.0}}, fh)
    tbl = PR.table(USG_DIR)
    check("A6 pricing.table replaces canonical qmodel_latest instead of duplicating alias row",
          tbl.get("qmodel_latest", {}).get("source") == "override"
          and tbl.get("qmodel_latest", {}).get("in") == 7.0
          and "qwen3.7-max" not in tbl,
          (tbl.get("qmodel_latest"), "qwen3.7-max" in tbl))
    os.remove(os.path.join(USG_DIR, "pricing-overrides.json"))

    print("[wb-audit] 3. Account mapping, read-only poll safety, breaker/session-dead & risk")
    refresh_calls = {"n": 0}
    acc_exp = QA.Account({
        "uid": "u-exp-1", "nickname": "expired-enabled", "realm": "intl",
        "accessToken": "tok-exp", "expiresAt": int(time.time()) - 60, "enabled": True,
    })
    acc_exp.refresh = lambda: (refresh_calls.__setitem__("n", refresh_calls["n"] + 1) or False)

    acc_dead = QA.Account({
        "uid": "u-dead-1", "nickname": "dead-acc", "realm": "intl",
        "accessToken": "tok-dead", "expiresAt": int(time.time()) + 86400, "enabled": False,
    })
    acc_dead.last_error = "session dead (TOKEN_EXPIRE): re-login required"

    acc_brk = QA.Account({
        "uid": "u-brk-1", "nickname": "breaker-acc", "realm": "intl",
        "accessToken": "tok-brk", "expiresAt": int(time.time()) + 86400, "enabled": True,
    })
    acc_brk.breaker_until = time.time() + 1800
    acc_brk.degrade_until = time.time() + 900
    acc_brk.fails = 4
    acc_brk.degrade_count = 3
    acc_brk.last_error = "HTTP 502 upstream gateway error"
    acc_brk.model_cooldowns = {"DeepSeek-Flash": time.time() + 300}

    acc_man = QA.Account({
        "uid": "u-man-1", "nickname": "manual-cool", "realm": "cn",
        "accessToken": "tok-man", "expiresAt": int(time.time()) + 86400, "enabled": True,
    })
    acc_man.cooldown_until = time.time() + 600
    acc_man.last_error = "手动冷却: 临时测试"

    fake_pool = types.SimpleNamespace(
        accounts=[acc_exp, acc_dead, acc_brk, acc_man],
        get=lambda uid: next((a for a in [acc_exp, acc_dead, acc_brk, acc_man] if a.uid == uid), None),
        start_login=lambda realm="cn", platform="CLI", vpc=None: {
            "state": "st-relogin-1", "authUrl": "https://example.invalid/auth", "user_code": "ABCD",
        },
        poll_login=lambda st: (
            {"status": "unknown", "message": "state not recognised - start the login again"}
            if st == "st-unknown"
            else {"status": "ok", "account": {"uid": "u-other-99", "nickname": "wrong", "realm": "intl"}}
        ),
    )

    revoked_tokens = []
    fake_panel = types.SimpleNamespace(
        revoke=lambda tok: revoked_tokens.append(tok),
        revoke_all=lambda: None,
    )

    px = types.SimpleNamespace(
        __file__=P.__file__,
        VERSION=P.VERSION,
        CURRENT_REALM="intl",
        AUTO_REALM_ENABLED=False,
        NETWORK_AUTH_REQUIRED=False,
        ACCOUNTS_DIR=ACC_DIR,
        USAGE_DIR=USG_DIR,
        USAGE_LOG=USAGE_LOG,
        STARTED_AT=time.time(),
        CHECKIN_MIN_GAP=0,
        CREDITS_USAGE_REFRESHER=None,
        POOL=fake_pool,
        PANEL=fake_panel,
        SCHEDULER=None,
        _lock=P._lock,
        _models_cache={},
        _offline_models_cache={},
        _usage=P._empty_stats(),
        _empty_stats=P._empty_stats,
        qoder_accounts=QA,
        qoder_activity=ACT,
        qoder_pricing=PR,
        qoder_settings=ST,
        qoder_catalog=P.qoder_catalog,
        qoder_agents=P.qoder_agents,
        configured_keys=lambda: ST.api_keys(ACC_DIR),
        runtime_settings_view=lambda: {
            "tool_echo_mode": "strict",
            "anthropic_thinking": "off",
            "shutdown": {"can_shutdown": True},
        },
        risk_snapshot=lambda: {},
        queue_observation_snapshot=lambda: {},
        env_report=lambda: {"container": False},
        exclusive_realm=P.exclusive_realm,
        fetch_models=lambda realm=None, allow_network=True: P.fetch_models(realm=realm, allow_network=False),
        read_dynamic_models=lambda realm=None: [],
        merge_catalog=P.merge_catalog,
        model_entry=P.model_entry,
        supported_efforts=P.supported_efforts,
        is_model_banned=lambda m, realm=None: ST.key_allows_model({"models": ST.banned_models(ACC_DIR)}, m) if ST.banned_models(ACC_DIR) else False,
        _save_models_cache=lambda r, l: None,
        _load_models_cache=lambda r: [],
        _register_live_names=lambda e: None,
        normalize_tool_choice=P.normalize_tool_choice,
        normalize_tools=P.normalize_tools,
        reasoning_request=P.reasoning_request,
        extract_session_key=P.extract_session_key,
        prompt_fingerprint=P.prompt_fingerprint,
        record_error=lambda *a, **k: None,
        record_usage=lambda *a, **k: None,
        sse_with_heartbeat=P.sse_with_heartbeat,
        iter_inner_sse=P.iter_inner_sse,
        RateLimited=P.RateLimited,
        _refreshable_accounts=lambda accs: (accs, 0),
    )

    m_exp = WB._map_account(px, acc_exp)
    counts = WB._pool_counts_for(px, "intl")
    check("A7 read-only _map_account & _pool_counts_for never invoke acc.refresh()",
          refresh_calls["n"] == 0 and m_exp["healthy"] is False and counts["total"] == 3,
          (refresh_calls["n"], m_exp["healthy"], counts))

    m_dead = WB._map_account(px, acc_dead)
    check("A8 session-dead account maps to needs_relogin=True, disabled=True, manual_disabled=False",
          m_dead["needs_relogin"] is True and m_dead["disabled"] is True
          and m_dead["manual_disabled"] is False and "TOKEN_EXPIRE" in m_dead["disabled_reason"],
          {k: m_dead[k] for k in ("needs_relogin", "disabled", "manual_disabled", "disabled_reason")})

    m_brk = WB._map_account(px, acc_brk)
    check("A9 breaker/degrade/model_cooldowns exposed in _map_account",
          m_brk["cooling"] is True and m_brk["breaker_fails"] == 4
          and isinstance(m_brk["degrade_until"], str) and m_brk["degrade_until"].endswith("Z")
          and len(m_brk["rate_limited_models"]) == 1
          and m_brk["rate_limited_models"][0]["model"] == "DeepSeek-Flash",
          {k: m_brk[k] for k in ("cooling", "breaker_fails", "degrade_until", "rate_limited_models")})

    # /api/account-risk ignores manual force-cooling, includes breaker, sets needs_review=True
    h = DummyHandler()
    WB.handle_api(px, h, "GET", "/api/account-risk", {})
    risk_ids = [it["uid"] for it in h.payload["items"]]
    check("A10 /api/account-risk includes breaker with needs_review=True and excludes manual force-cooling",
          "u-brk-1" in risk_ids and "u-man-1" not in risk_ids
          and all(it.get("needs_review") is True for it in h.payload["items"]),
          h.payload["items"])

    # clear-cooling clears breaker, degrade, fails, model_cooldowns
    h = DummyHandler()
    WB.handle_api(px, h, "POST", "/api/accounts/u-brk-1/clear-cooling", {})
    check("A11 clear-cooling resets breaker_until, degrade_until, fails, and model_cooldowns",
          h.status == 200 and acc_brk.breaker_until == 0 and acc_brk.degrade_until == 0
          and acc_brk.fails == 0 and acc_brk.model_cooldowns == {},
          (acc_brk.breaker_until, acc_brk.degrade_until, acc_brk.fails, acc_brk.model_cooldowns))

    print("[wb-audit] 4. Travel dict bug, activity crash guard & realm filtering")
    orig_pro = QT.run_pro_claim
    try:
        QT.run_pro_claim = lambda a: {
            "ok": True, "earned_credit": 0, "state": "already_claimed",
            "credits": {"remain": 1500, "composition": []}, "message": "已领过",
        }
        h = DummyHandler(body={"realm": "cn"})
        WB.handle_api(px, h, "POST", "/api/tasks/travel", {})
        check("A12 POST /api/tasks/travel writes int amount=0 (not credits dict) and honors realm=cn",
              h.status == 200 and len(h.payload["results"]) == 1
              and h.payload["results"][0]["uid"] == "u-man-1"
              and h.payload["results"][0]["earned_credit"] == 0
              and isinstance(h.payload["results"][0]["earned_credit"], int)
              and h.payload["already"] == 1,
              h.payload)
    finally:
        QT.run_pro_claim = orig_pro

    # Inject a previously-corrupted dict amount row into activity.jsonl and verify endpoints don't 500
    ACT.record(USG_DIR, "pro_claim", True, uid="u-man-1", nickname="manual-cool",
               realm="cn", detail="corrupt", amount={"remain": 100})
    h_cr = DummyHandler()
    WB.handle_api(px, h_cr, "GET", "/api/stats/credits", {"realm": ["cn"], "days": ["7"]})
    h_tl = DummyHandler()
    WB.handle_api(px, h_tl, "GET", "/api/task-logs", {})
    check("A13 /api/stats/credits and /api/task-logs survive non-numeric amount rows without 500",
          h_cr.status == 200 and h_tl.status == 200, (h_cr.status, h_tl.status))

    print("[wb-audit] 5. Account order persistence, proxy __direct__, refresh-credits failure & logout")
    h = DummyHandler(body={"order": ["u-man-1", "u-brk-1", "u-dead-1", "u-exp-1"]})
    WB.handle_api(px, h, "PUT", "/api/accounts/order", {})
    h2 = DummyHandler()
    WB.handle_api(px, h2, "GET", "/api/accounts/order", {})
    check("A14 PUT/GET /api/accounts/order persists custom ordering",
          h.status == 200 and h2.payload["order"] == ["u-man-1", "u-brk-1", "u-dead-1", "u-exp-1"],
          h2.payload)

    h = DummyHandler(body={"proxy": "__direct__"})
    WB.handle_api(px, h, "PUT", "/api/accounts/u-man-1/proxy", {})
    check("A15 PUT /api/accounts/<uid>/proxy accepts __direct__ and stores direct",
          h.status == 200 and h.payload.get("proxy") == "direct", (h.status, h.payload))

    acc_man.credits = {"remain": 500, "remain_effective": 500, "updated_at": time.time() - 120}
    acc_man.fetch_credits = lambda: {"ok": False, "error": "upstream timeout"}
    h = DummyHandler()
    WB.handle_api(px, h, "POST", "/api/accounts/refresh-credits", {"force": ["true"], "realm": ["cn"]})
    check("A16 refresh-credits honors realm=cn, does not count failed force refresh as succeeded, keeps cached=True",
          h.status == 200 and h.payload["total"] == 1 and h.payload["succeeded"] == 0
          and len(h.payload["failed"]) == 1 and h.payload["meta"]["u-man-1"]["cached"] is True,
          h.payload)

    h = DummyHandler(token="tok-secret-logout")
    WB.handle_api(px, h, "POST", "/api/logout", {})
    check("A17 POST /api/logout revokes session token server-side",
          h.status == 200 and "tok-secret-logout" in revoked_tokens, revoked_tokens)

    print("[wb-audit] 6. OAuth poll unknown/mismatch, Keys validation, Agents template, Settings")
    h = DummyHandler(body={"realm": "global", "uid": "u-dead-1"})
    WB.handle_api(px, h, "POST", "/api/auth/start", {})
    h_unk = DummyHandler()
    WB.handle_api(px, h_unk, "GET", "/api/auth/poll", {"state": ["st-unknown"], "realm": ["global"]})
    h_mis = DummyHandler()
    WB.handle_api(px, h_mis, "GET", "/api/auth/poll", {"state": ["st-relogin-1"], "realm": ["global"]})
    check("A18 /api/auth/poll maps unknown->invalid with message and detects account_mismatch",
          h_unk.payload["status"] == "invalid" and "not recognised" in h_unk.payload["message"]
          and h_mis.payload["status"] == "account_mismatch" and h_mis.payload["expected_uid"] == "u-dead-1",
          (h_unk.payload, h_mis.payload))

    h_short = DummyHandler(body={"name": "short", "custom_token": "abc"})
    WB.handle_api(px, h_short, "POST", "/api/keys", {})
    h_ok = DummyHandler(body={"name": "k1", "custom_token": "qd-custom-1234"})
    WB.handle_api(px, h_ok, "POST", "/api/keys", {})
    h_dup = DummyHandler(body={"name": "k2", "custom_token": "qd-custom-1234"})
    WB.handle_api(px, h_dup, "POST", "/api/keys", {})
    check("A19 POST /api/keys rejects short (<4) custom_token with 400 and duplicate with 409",
          h_short.status == 400 and h_ok.status == 200 and h_dup.status == 409,
          (h_short.status, h_ok.status, h_dup.status))

    h_tpl = DummyHandler()
    WB.handle_api(px, h_tpl, "GET", "/api/agents/template", {"client": ["no-such-client"], "base_url": ["bad-url"]})
    check("A20 GET /api/agents/template returns HTTP 400 JSON on invalid client/url",
          h_tpl.status == 400 and bool(h_tpl.payload.get("detail")), (h_tpl.status, h_tpl.payload))

    h_set = DummyHandler(headers={"X-Forwarded-For": "1.2.3.4"}, loopback=True)
    WB.handle_api(px, h_set, "GET", "/api/qoder/settings", {})
    check("A21 /api/qoder/settings exposes raw *_setting='' and disables can_shutdown on forwarded requests",
          h_set.status == 200 and h_set.payload.get("tool_echo_mode_setting") == ""
          and h_set.payload.get("anthropic_thinking_setting") == ""
          and h_set.payload.get("shutdown", {}).get("can_shutdown") is False,
          {k: h_set.payload.get(k) for k in ("tool_echo_mode_setting", "anthropic_thinking_setting", "shutdown")})

    print("[wb-audit] 7. Usage loading (cached_reported, auto pricing, realm cache), Catalog, Playground, RSC, Changelog")
    with open(USAGE_LOG, "w", encoding="utf-8") as fh:
        fh.write(json.dumps({
            "at": time.time(), "model": "Auto", "requested_model": "Auto",
            "upstream_model_key": "auto", "resolved_model": "dfmodel",
            "prompt_tokens": 1000, "completion_tokens": 500, "total_tokens": 1500,
            "cached_tokens": 0, "cached_reported": False, "realm": "intl",
        }) + "\n")
    with WB._USAGE_CACHE_LOCK:
        WB._USAGE_CACHE["size"] = -1
    rows = WB._load_usage_rows(px)
    check("A22 _load_usage_rows keeps cache_hit_tokens=None when cached_reported=False and prices auto->dfmodel",
          len(rows) == 1 and rows[0]["cache_hit_tokens"] is None
          and rows[0]["cache_miss_tokens"] is None and rows[0]["cost"] is not None and rows[0]["cost"] > 0,
          rows[0] if rows else rows)

    ST.set_banned_models(ACC_DIR, ["DeepSeek-Flash"])
    cat = WB._build_model_catalog(px, ui_realm="global", force=False)
    dsf = next((m for m in cat["models"] if m["id"] == "DeepSeek-Flash"), None)
    q38 = next((m for m in cat["models"] if m["id"] == "Qwen3.8-Max"), None)
    h_pg = DummyHandler()
    WB.handle_api(px, h_pg, "GET", "/api/playground/models", {"realm": ["global"]})
    pg_ids = [m["id"] for m in h_pg.payload["models"]]
    check("A23 catalog exposes off effort & banned tag; /api/playground/models filters banned/disabled models",
          dsf is not None and dsf["banned"] is True and "badge:已封禁" in dsf["tags"]
          and q38 is not None and "off" in q38["efforts"]
          and "DeepSeek-Flash" not in pg_ids,
          (dsf and dsf["tags"], q38 and q38["efforts"], "DeepSeek-Flash" in pg_ids))
    ST.set_banned_models(ACC_DIR, [])

    # Playground SSE: normal completion emits [DONE], first-chunk error returns HTTP error JSON
    class _FakeResp:
        def __enter__(self): return self
        def __exit__(self, *a): return False

    px.open_upstream = lambda *a, **k: (_FakeResp(), acc_man, None)
    px.iter_inner_sse = lambda *a, **k: iter([b'data: {"choices":[{"delta":{"content":"hi"}}]}\n\n'])
    h_chat = DummyHandler(body={"model": "DeepSeek-Flash", "realm": "global", "messages": [{"role": "user", "content": "hi"}]})
    WB._handle_playground_chat(px, h_chat)
    check("A24 _handle_playground_chat sends data: [DONE] on normal completion",
          h_chat.status == 200 and h_chat.sse_started and h_chat.sse_ended
          and any(b"[DONE]" in c for c in h_chat.sse_chunks),
          (h_chat.status, h_chat.sse_chunks))

    def _boom_sse(*a, **k):
        raise P.UpstreamStatus(429, "rate limited upstream")
        yield  # pragma: no cover

    px.iter_inner_sse = _boom_sse
    h_err = DummyHandler(body={"model": "DeepSeek-Flash", "realm": "global", "messages": [{"role": "user", "content": "hi"}]})
    WB._handle_playground_chat(px, h_err)
    check("A25 _handle_playground_chat returns HTTP 429 JSON (not fake 200 SSE) on first-chunk UpstreamStatus",
          h_err.status == 429 and not h_err.sse_started and "rate limited" in str(h_err.payload),
          (h_err.status, h_err.sse_started, h_err.payload))

    # Static RSC /logs/index.txt and changelog truncation accuracy
    h_rsc = DummyHandler()
    check("A26 should_serve_webui_get serves /logs/index.txt when web/out exists",
          WB.should_serve_webui_get(px, h_rsc, "/logs/index.txt") is True
          if WB.has_built_webui(px) else True,
          WB.has_built_webui(px))
    cl = WB._parse_changelog(px)
    check("A27 _parse_changelog reports accurate total > len(versions) and truncated=True",
          cl.get("available") and cl.get("total", 0) > len(cl.get("versions", []))
          and cl.get("truncated") is True,
          (cl.get("total"), len(cl.get("versions", [])), cl.get("truncated")))

finally:
    shutil.rmtree(TMP, ignore_errors=True)

print("")
print("SUMMARY: TOTAL %d checks, %d passed, %d failed" % (PASS + FAIL, PASS, FAIL))
print("RESULT: %s (exit %d)" % ("RED" if FAIL else "GREEN", 1 if FAIL else 0))
sys.exit(1 if FAIL else 0)
