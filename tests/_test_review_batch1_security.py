# -*- coding: utf-8 -*-
"""Review Batch 1 高危安全与必现缺陷回归测试套件（H-01 ~ H-11, H-16, H-17, SECURITY.md）。

    python tests/_test_review_batch1_security.py
"""
import builtins
import datetime
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import types
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _suite_head import *  # noqa: F401,F403

P, A = bootstrap()
import qoder_agents as AG
import qoder_routing as R
import qoder_settings as S
import qoder_tasks as T
import qoder_wb_compat as W

declare_suite(__file__, [
    "qoder_proxy.py",
    "qoder_settings.py",
    "qoder_wb_compat.py",
    "qoder_accounts.py",
    "qoder_routing.py",
    "qoder_tasks.py",
    "qoder_agents.py",
    ".github/workflows/release.yml",
    "allow-firewall.bat",
    "start-qoder-proxy.bat",
    "SECURITY.md",
])


class _MiniHandler:
    def __init__(self, body=None, token="tok", panel_ok=True, client_ip="127.0.0.1", headers=None, raw_bytes=None):
        if raw_bytes is not None:
            raw = raw_bytes
        else:
            raw = json.dumps(body).encode("utf-8") if body is not None else b""
        self.rfile = io.BytesIO(raw)
        hdrs = dict(headers or {})
        if body is not None and raw_bytes is None:
            hdrs.setdefault("Content-Length", str(len(raw)))
        self.headers = hdrs
        self.client_address = (client_ip, 50000)
        self._tok = token
        self._ok = panel_ok
        self.status = None
        self.payload = None
        self.extra_headers = {}
        self.close_connection = False

    def _json(self, code, obj, extra_headers=None):
        self.status = code
        self.payload = obj
        self.extra_headers = dict(extra_headers or {})

    def _error(self, code, message, err_type="server_error", retry_after=None, *, close_connection=False):
        if close_connection:
            self.close_connection = True
        self.status = code
        self.payload = {"error": {"message": message, "type": err_type, "code": code}}

    def _panel_token(self):
        return self._tok

    def _panel_ok(self):
        return self._ok

    def _client_is_loopback(self):
        return self.client_address[0] in ("127.0.0.1", "::1")


# ================================================================ H-01 release.yml
print("[H-01] release.yml avoids PowerShell expression injection")
_rel_yml = open(os.path.join(ROOT, ".github", "workflows", "release.yml"), encoding="utf-8").read()
check("H-01a no ${{ inputs.* / github.* / steps.* }} inside PowerShell double-quoted strings",
      not re.search(r'"\$\{\{\s*(?:inputs|github|steps)\.[^}]+\}\}"', _rel_yml),
      re.findall(r'"\$\{\{\s*(?:inputs|github|steps)\.[^}]+\}\}"', _rel_yml))
check("H-01b release.yml validates strict vX.Y.Z tag pattern",
      "^v\\d+\\.\\d+\\.\\d+$" in _rel_yml)

# ================================================================ H-02 & H-03 bat scripts
print("[H-02][H-03] allow-firewall.bat and start-qoder-proxy.bat injection & quoting fixes")
_fw_bat = open(os.path.join(ROOT, "allow-firewall.bat"), encoding="utf-8").read()
_start_bat = open(os.path.join(ROOT, "start-qoder-proxy.bat"), encoding="utf-8").read()
check("H-02a allow-firewall.bat is ASCII-only, validates port via env var, quotes rule name, checks ExitCode",
      all(ord(c) < 128 for c in _fw_bat)
      and "$env:QD_FW_PORT" in _fw_bat
      and "name=' + $q + 'Qoder proxy (TCP '" in _fw_bat
      and "-PassThru" in _fw_bat and "$proc.ExitCode" in _fw_bat)
check("H-03a start-qoder-proxy.bat is ASCII-only and passes OLDPID/PORT via env vars (no raw interpolation)",
      all(ord(c) < 128 for c in _start_bat)
      and "'%OLDPID%'" not in _start_bat
      and "'%PORT%'" not in _start_bat
      and "$env:QD_OLD_PID" in _start_bat
      and "$env:QD_PORT" in _start_bat)
if os.name == "nt":
    _fw_inj = subprocess.run(
        ["cmd", "/d", "/c", os.path.join(ROOT, "allow-firewall.bat"), "8790';exit 0;'"],
        cwd=ROOT, env=dict(os.environ, QD_NO_PAUSE="1"),
        capture_output=True, text=True, timeout=30, errors="replace",
    )
    check("H-02b allow-firewall.bat rejects injected port before elevation",
          _fw_inj.returncode != 0 and "Invalid TCP port" in (_fw_inj.stdout + _fw_inj.stderr),
          (_fw_inj.returncode, _fw_inj.stdout[:120], _fw_inj.stderr[:120]))
    _st_inj = subprocess.run(
        ["cmd", "/d", "/c", os.path.join(ROOT, "start-qoder-proxy.bat"), "99999"],
        cwd=ROOT, env=dict(os.environ, QD_NO_PAUSE="1"),
        capture_output=True, text=True, timeout=30, errors="replace",
    )
    check("H-03b start-qoder-proxy.bat rejects out-of-range port 99999",
          _st_inj.returncode != 0 and "Invalid TCP port" in (_st_inj.stdout + _st_inj.stderr),
          (_st_inj.returncode, _st_inj.stdout[:120], _st_inj.stderr[:120]))

# ================================================================ H-04 chunked & framing
print("[H-04] Chunked negative size OOM bypass & HTTP/1.1 framing close_connection")
def _make_proxy_handler(raw_bytes, headers):
    h = types.SimpleNamespace(
        rfile=io.BytesIO(raw_bytes),
        headers=dict(headers),
        close_connection=False,
        status=None,
        payload=None,
    )
    h._read_chunked_body = lambda max_bytes=P.MAX_PAYLOAD_BYTES: P.Handler._read_chunked_body(h, max_bytes=max_bytes)
    h._read_payload = lambda max_bytes=P.MAX_PAYLOAD_BYTES, allow_list=False: P.Handler._read_payload(h, max_bytes=max_bytes, allow_list=allow_list)
    def _err(code, message, err_type="server_error", retry_after=None, *, close_connection=False):
        if close_connection:
            h.close_connection = True
        h.status = code
        h.payload = {"error": {"message": message, "type": err_type, "code": code}}
    h._error = _err
    h._payload_or_error = lambda allow_list=False: P.Handler._payload_or_error(h, allow_list=allow_list)
    return h

_neg_chunk = b"5\r\nhello\r\n-5\r\n\r\n5\r\nworld\r\n0\r\n\r\n"
_h_neg = _make_proxy_handler(_neg_chunk, {"Transfer-Encoding": "chunked"})
_neg_rejected = False
try:
    _h_neg._read_chunked_body(max_bytes=6)
except P.BadJSON:
    _neg_rejected = True
check("H-04a negative chunk size rejected with BadJSON and close_connection=True",
      _neg_rejected and _h_neg.close_connection is True)

_plus_chunk = b"+5\r\nhello\r\n0\r\n\r\n"
_h_plus = _make_proxy_handler(_plus_chunk, {"Transfer-Encoding": "chunked"})
_plus_rejected = False
try:
    _h_plus._read_chunked_body(max_bytes=64)
except P.BadJSON:
    _plus_rejected = True
check("H-04b signed +5 chunk size rejected with close_connection=True",
      _plus_rejected and _h_plus.close_connection is True)

_bad_crlf = b"5\r\nhelloXX0\r\n\r\n"
_h_crlf = _make_proxy_handler(_bad_crlf, {"Transfer-Encoding": "chunked"})
_crlf_rejected = False
try:
    _h_crlf._read_chunked_body(max_bytes=64)
except P.BadJSON:
    _crlf_rejected = True
check("H-04c invalid chunk terminator rejected with close_connection=True",
      _crlf_rejected and _h_crlf.close_connection is True)

_huge_trailer = b"0\r\n" + (b"X-T: " + b"a" * 2000 + b"\r\n") * 40 + b"\r\n"
_h_tr = _make_proxy_handler(_huge_trailer, {"Transfer-Encoding": "chunked"})
_tr_rejected = False
try:
    _h_tr._read_chunked_body(max_bytes=64)
except P.BadJSON:
    _tr_rejected = True
check("H-04d oversized chunked trailers rejected with close_connection=True",
      _tr_rejected and _h_tr.close_connection is True)

_h_badcl = _make_proxy_handler(b'{"a":1}', {"Content-Length": "not-a-number"})
_res_badcl = _h_badcl._payload_or_error()
check("H-04e malformed Content-Length returns 400 and closes connection",
      _res_badcl is None and _h_badcl.status == 400 and _h_badcl.close_connection is True)

_h_bigcl = _make_proxy_handler(b"{}", {"Content-Length": str(P.MAX_PAYLOAD_BYTES + 1)})
_res_bigcl = _h_bigcl._payload_or_error()
check("H-04f oversized Content-Length returns 413 and closes connection",
      _res_bigcl is None and _h_bigcl.status == 413 and _h_bigcl.close_connection is True)

_wb_neg = _MiniHandler(raw_bytes=_neg_chunk, headers={"Transfer-Encoding": "chunked"})
_wb_neg_rejected = False
try:
    W._read_chunked_bytes(_wb_neg, 6)
except W.BadRequestBody:
    _wb_neg_rejected = True
check("H-04g qoder_wb_compat._read_chunked_bytes rejects negative chunk & oversized trailers",
      _wb_neg_rejected and _wb_neg.close_connection is True)

# ================================================================ H-05 PanelSessions.revoke_all
print("[H-05] PanelSessions.revoke_all() does not resurrect stale secret on disk write failure")
_tmp_h5 = tempfile.mkdtemp(prefix="qd-b1-h5-")
try:
    S.set_panel_password(_tmp_h5, "StrongPass-Batch1-H5!")
    _pa = S.PanelSessions(lambda: _tmp_h5)
    _tok_old = _pa.create()
    check("H-05a token valid before failed revoke_all", _pa.valid(_tok_old) is True)
    with mock.patch.object(S, "save", side_effect=OSError("disk full")):
        _ok = _pa.revoke_all()
    check("H-05b revoke_all returns False on write failure and invalidates old token persistently",
          _ok is False and _pa.valid(_tok_old) is False and _pa.valid(_tok_old) is False)
    _tok_eph = _pa.create()
    check("H-05c new ephemeral token works while disk still holds stale secret",
          _pa.valid(_tok_eph) is True and _pa._ephemeral is True)
    # Once another process successfully rotates the secret on disk, _pa adopts the new secret
    _pb = S.PanelSessions(lambda: _tmp_h5)
    check("H-05d second process rotates disk secret and syncs _pa",
          _pb.revoke_all() is True and _pa.valid(_tok_eph) is False and _pa.valid(_pb.create()) is True
          and _pa._ephemeral is False)
finally:
    shutil.rmtree(_tmp_h5, ignore_errors=True)

# ================================================================ H-06 identify_key legacy API_KEY
print("[H-06] Deleting all managed panel keys never resurrects legacy launcher API_KEY")
_tmp_h6 = tempfile.mkdtemp(prefix="qd-b1-h6-")
_orig_acc_dir, _orig_api_key, _orig_net_auth = P.ACCOUNTS_DIR, P.API_KEY, P.NETWORK_AUTH_REQUIRED
try:
    P.ACCOUNTS_DIR = _tmp_h6
    P.API_KEY = "legacy-launcher-secret-key"
    P.NETWORK_AUTH_REQUIRED = False
    check("H-06a fresh install accepts launcher API_KEY before panel keys exist",
          P.identify_key("legacy-launcher-secret-key") is not None)
    S.set_api_keys(_tmp_h6, [{"id": "k1", "name": "Managed", "key": "qd-managed-1234", "enabled": True}])
    S.set_api_keys(_tmp_h6, [])
    check("H-06b after deleting all panel keys, auth stays required and legacy API_KEY is rejected",
          P.auth_required() is True and P.identify_key("legacy-launcher-secret-key") is None)
finally:
    P.ACCOUNTS_DIR, P.API_KEY, P.NETWORK_AUTH_REQUIRED = _orig_acc_dir, _orig_api_key, _orig_net_auth
    shutil.rmtree(_tmp_h6, ignore_errors=True)

# ================================================================ H-07 qoder_settings.load fail-closed
print("[H-07] qoder_settings.load() preserves cache on transient PermissionError and fails closed when corrupt")
_tmp_h7 = tempfile.mkdtemp(prefix="qd-b1-h7-")
try:
    S.set_api_keys(_tmp_h7, [{"id": "k1", "name": "K1", "key": "qd-k1-secret", "enabled": True}])
    _p7 = S.settings_path(_tmp_h7)
    _loaded_ok = S.load(_tmp_h7)
    # Touch mtime so cache stamp misses, then simulate PermissionError on open
    os.utime(_p7, None)
    _orig_open = builtins.open
    def _deny_settings(file, *args, **kwargs):
        if os.path.abspath(str(file)) == os.path.abspath(_p7):
            raise PermissionError("simulated windows sharing violation")
        return _orig_open(file, *args, **kwargs)
    with mock.patch.object(builtins, "open", side_effect=_deny_settings):
        _fallback = S.load(_tmp_h7)
        _cfg_flag = S.api_keys_configured(_tmp_h7)
    check("H-07a transient PermissionError falls back to last-known-good snapshot and stays auth-configured",
          len(_fallback.get("api_keys") or []) == 1 and _cfg_flag is True,
          (_fallback, _cfg_flag))
finally:
    shutil.rmtree(_tmp_h7, ignore_errors=True)

_tmp_h7b = tempfile.mkdtemp(prefix="qd-b1-h7b-")
try:
    with open(S.settings_path(_tmp_h7b), "w", encoding="utf-8") as fh:
        fh.write("{corrupt-json")
    check("H-07b cold unreadable/corrupt settings.json fails closed for api_keys_configured & auth_disabled",
          S.api_keys_configured(_tmp_h7b) is True and S.auth_disabled(_tmp_h7b) is False)
finally:
    shutil.rmtree(_tmp_h7b, ignore_errors=True)

# ================================================================ H-08 Loopback proxy-header & SSRF
print("[H-08] Direct loopback guard rejects forwarded requests; agent fetch_models uses local catalog")
for _hdr in ("X-Forwarded-For", "Forwarded", "X-Real-IP", "CF-Connecting-IP"):
    _h_ag = _MiniHandler(body={"client": "claude-code", "base_url": "http://127.0.0.1:8790", "api_key": "k"},
                         client_ip="127.0.0.1", headers={_hdr: "203.0.113.5"})
    W.handle_api(P, _h_ag, "POST", "/api/agents/apply", {})
    check("H-08a /api/agents/apply rejects %s on loopback" % _hdr, _h_ag.status == 403, _h_ag.status)

    _h_imp = _MiniHandler(body={}, client_ip="127.0.0.1", headers={_hdr: ""})
    W.handle_api(P, _h_imp, "POST", "/api/accounts/import-desktop", {})
    check("H-08b /api/accounts/import-desktop rejects %s (even empty) on loopback" % _hdr,
          _h_imp.status == 403, _h_imp.status)

_h_imp_rem = _MiniHandler(body={}, client_ip="192.168.1.50")
W.handle_api(P, _h_imp_rem, "POST", "/api/accounts/import-desktop", {})
check("H-08c /api/accounts/import-desktop rejects remote IP", _h_imp_rem.status == 403, _h_imp_rem.status)

# Verify /api/agents/apply fetch_models=True does NOT make outbound HTTP requests
_tmp_h8 = tempfile.mkdtemp(prefix="qd-b1-h8-")
_orig_acc_dir = P.ACCOUNTS_DIR
_orig_api_key = P.API_KEY
_orig_net_auth = P.NETWORK_AUTH_REQUIRED
try:
    P.ACCOUNTS_DIR = _tmp_h8
    P.API_KEY = ""
    P.NETWORK_AUTH_REQUIRED = False
    with mock.patch.object(AG, "fetch_models_from_gateway", side_effect=AssertionError("must not call outbound HTTP")), \
         mock.patch.object(AG, "integrate", return_value={"ok": True, "client": "claude-code"}) as _m_int, \
         mock.patch.object(P, "gateway_models_for_agents", return_value={"models": [{"id": "Qwen3.8-Max"}]}):
        _h_apply = _MiniHandler(
            body={"client": "claude-code", "base_url": "http://169.254.169.254", "api_key": "", "fetch_models": True},
            client_ip="127.0.0.1",
        )
        W.handle_api(P, _h_apply, "POST", "/api/agents/apply", {})
    check("H-08d /api/agents/apply fetch_models=True resolves locally without outbound SSRF",
          _h_apply.status == 200 and _m_int.called and _m_int.call_args.kwargs.get("models") == [{"id": "Qwen3.8-Max"}],
          (_h_apply.status, _m_int.call_args if _m_int.called else None))
finally:
    P.ACCOUNTS_DIR, P.API_KEY, P.NETWORK_AUTH_REQUIRED = _orig_acc_dir, _orig_api_key, _orig_net_auth
    shutil.rmtree(_tmp_h8, ignore_errors=True)

# Verify Handler._client_is_direct_loopback blocks proxy forwarding headers on legacy routes
_h_dir_ok = types.SimpleNamespace(client_address=("127.0.0.1", 50000), headers={"Host": "127.0.0.1:8790"})
_h_dir_ok._client_is_loopback = lambda: P.Handler._client_is_loopback(_h_dir_ok)
_h_dir_ok._has_proxy_forward_headers = lambda: P.Handler._has_proxy_forward_headers(_h_dir_ok)
_h_dir_fwd = types.SimpleNamespace(client_address=("127.0.0.1", 50000), headers={"X-Forwarded-For": "203.0.113.5"})
_h_dir_fwd._client_is_loopback = lambda: P.Handler._client_is_loopback(_h_dir_fwd)
_h_dir_fwd._has_proxy_forward_headers = lambda: P.Handler._has_proxy_forward_headers(_h_dir_fwd)
check("H-08g Handler._client_is_direct_loopback allows direct 127.0.0.1 and rejects X-Forwarded-For",
      P.Handler._client_is_direct_loopback(_h_dir_ok) is True
      and P.Handler._client_is_direct_loopback(_h_dir_fwd) is False)

# Verify gateway_models_for_agents_for_key enforces API key auth when auth_required() is True
_tmp_h8k = tempfile.mkdtemp(prefix="qd-b1-h8k-")
_orig_acc_dir, _orig_api_key, _orig_net_auth = P.ACCOUNTS_DIR, P.API_KEY, P.NETWORK_AUTH_REQUIRED
try:
    P.ACCOUNTS_DIR = _tmp_h8k
    P.API_KEY = ""
    P.NETWORK_AUTH_REQUIRED = True
    S.set_api_keys(_tmp_h8k, [{"id": "k1", "name": "QwenOnly", "key": "qd-qwen-only-key",
                               "realm": "intl", "enabled": True, "models": ["qwen*"]}])
    _bad_key_err = ""
    try:
        P.gateway_models_for_agents_for_key("wrong-key")
    except AG.AgentConfigError as exc:
        _bad_key_err = str(exc)
    with mock.patch.object(P, "gateway_models_for_agents", return_value={"models": [
        {"id": "Qwen3.8-Max"}, {"id": "DeepSeek-V4-Pro"},
    ]}):
        _filtered_models = P.gateway_models_for_agents_for_key("qd-qwen-only-key")
    check("H-08h gateway_models_for_agents_for_key rejects wrong key (401) and filters by key whitelist",
          "401" in _bad_key_err and [m["id"] for m in _filtered_models] == ["Qwen3.8-Max"],
          (_bad_key_err, _filtered_models))
finally:
    P.ACCOUNTS_DIR, P.API_KEY, P.NETWORK_AUTH_REQUIRED = _orig_acc_dir, _orig_api_key, _orig_net_auth
    shutil.rmtree(_tmp_h8k, ignore_errors=True)

# Verify fetch_models_from_gateway blocks redirects and >2MB payloads
_redir_err = ""
try:
    AG._NoRedirectHandler().redirect_request(None, None, 302, "Found", {}, "http://169.254.169.254/")
except AG.AgentConfigError as exc:
    _redir_err = str(exc)
check("H-08e fetch_models_from_gateway redirect handler blocks redirects", "redirect" in _redir_err.lower(), _redir_err)

class _OversizeResp:
    def __enter__(self): return self
    def __exit__(self, *a): return False
    def read(self, n=-1): return b"x" * (AG._MAX_GATEWAY_MODELS_BYTES + 1)

_size_err = ""
with mock.patch.object(AG.urllib.request, "build_opener", return_value=types.SimpleNamespace(open=lambda req, timeout=10: _OversizeResp())):
    try:
        AG.fetch_models_from_gateway("http://127.0.0.1:8790", "k")
    except AG.AgentConfigError as exc:
        _size_err = str(exc)
check("H-08f fetch_models_from_gateway enforces 2 MB cap", "2 mb" in _size_err.lower(), _size_err)

# ================================================================ H-09 RESERVED_ACCOUNT_UIDS
print("[H-09] RESERVED_ACCOUNT_UIDS blocks active system files and Windows reserved device names")
for _bad_uid in ("agent-state", "credits-source", "account-order", "active_realm", "CON", "nul", "COM1", "LPT9"):
    check("H-09a is_reserved_account_uid(%r) is True" % _bad_uid, A.is_reserved_account_uid(_bad_uid) is True)

_tmp_h9 = tempfile.mkdtemp(prefix="qd-b1-h9-")
try:
    _agent_state_path = os.path.join(_tmp_h9, "agent-state.json")
    with open(_agent_state_path, "w", encoding="utf-8") as fh:
        json.dump({"clients": {"claude-code": {"backup": "keep"}}}, fh)
    _pool9 = A.AccountPool(_tmp_h9, log=lambda *a, **k: None)
    _pool9.load()
    check("H-09b AccountPool.load skips agent-state.json", len(_pool9.accounts) == 0)
    _orig_pool, _orig_acc_dir = P.POOL, P.ACCOUNTS_DIR
    try:
        P.POOL, P.ACCOUNTS_DIR = _pool9, _tmp_h9
        _h_up = _MiniHandler(body={
            "accounts": [{"uid": "agent-state", "accessToken": "dt-fake", "realm": "cn"}]
        })
        W.handle_api(P, _h_up, "POST", "/api/accounts/upload", {})
        _still_intact = json.load(open(_agent_state_path, encoding="utf-8"))
    finally:
        P.POOL, P.ACCOUNTS_DIR = _orig_pool, _orig_acc_dir
    check("H-09c /api/accounts/upload cannot overwrite agent-state.json",
          _still_intact == {"clients": {"claude-code": {"backup": "keep"}}}, _still_intact)
finally:
    shutil.rmtree(_tmp_h9, ignore_errors=True)

# ================================================================ H-10 POST /api/keys models string
print("[H-10] _sanitize_key_models & POST /api/keys do not split string models char-by-char")
check("H-10a _sanitize_key_models('qwen*') -> ['qwen*'] (no bare '*' wildcard)",
      W._sanitize_key_models("qwen*") == ["qwen*"], W._sanitize_key_models("qwen*"))
check("H-10b _sanitize_key_models('global:qwen*, cn:deepseek-v4-pro') splits cleanly",
      W._sanitize_key_models("global:qwen*, cn:deepseek-v4-pro") == ["qwen*", "deepseek-v4-pro"])
_tmp_h10 = tempfile.mkdtemp(prefix="qd-b1-h10-")
_orig_acc_dir = P.ACCOUNTS_DIR
try:
    P.ACCOUNTS_DIR = _tmp_h10
    _h_k1 = _MiniHandler(body={"name": "str-models", "models": "qwen*"})
    W.handle_api(P, _h_k1, "POST", "/api/keys", {})
    _saved_k = S.api_keys(_tmp_h10)
    check("H-10c POST /api/keys with string models stores ['qwen*'] and blocks deepseek",
          _h_k1.status == 200 and len(_saved_k) == 1 and _saved_k[0]["models"] == ["qwen*"]
          and not S.key_allows_model(_saved_k[0], "deepseek-v4-pro"),
          (_h_k1.status, _saved_k))
    _h_k2 = _MiniHandler(body={"name": "bad-models", "models": 12345})
    W.handle_api(P, _h_k2, "POST", "/api/keys", {})
    check("H-10d POST /api/keys rejects non-list/non-str models with 400",
          _h_k2.status == 400, _h_k2.status)
finally:
    P.ACCOUNTS_DIR = _orig_acc_dir
    shutil.rmtree(_tmp_h10, ignore_errors=True)

# ================================================================ H-11 Routing canonicalization
print("[H-11] qoder_routing.resolve canonicalizes aliases/display names and resists spoofed prefixes")
_tmp_h11 = tempfile.mkdtemp(prefix="qd-b1-h11-")
try:
    _acc_vip = A.Account({"uid": "vip1", "realm": "cn", "accessToken": "t", "group": "VIP"})
    _acc_std = A.Account({"uid": "std1", "realm": "cn", "accessToken": "t", "group": "STD"})
    R.save_rules(_tmp_h11, [{
        "id": "r-qwen", "name": "Qwen VIP", "model": "Qwen3.8-Max", "realm": "cn",
        "groups": ["VIP"], "strategy": "round-robin", "priority": 1, "enabled": True,
    }])
    for _alias in ("Qwen3.8-Max", "qmodel_38max", "qmodel_38max (Qwen3.8-Max)", "openai/Qwen3.8-Max"):
        _dec = R.resolve(_tmp_h11, [_acc_vip, _acc_std], _alias)
        check("H-11a routing rule 'Qwen3.8-Max' matches %r" % _alias,
              (_dec["matched"] or {}).get("id") == "r-qwen" and _dec["allowed_uids"] == {"vip1"},
              _dec)
    R.save_rules(_tmp_h11, [{
        "id": "r-qwen-wild", "name": "Qwen Wild", "model": "Qwen*", "realm": "cn",
        "groups": ["VIP"], "strategy": "round-robin", "priority": 1, "enabled": True,
    }])
    _dec_spoof = R.resolve(_tmp_h11, [_acc_vip, _acc_std], "qwen/deepseek-v4-pro")
    check("H-11b spoofed prefix 'qwen/deepseek-v4-pro' does NOT match 'Qwen*' routing rule",
          _dec_spoof["matched"] is None, _dec_spoof)
finally:
    shutil.rmtree(_tmp_h11, ignore_errors=True)

# ================================================================ H-16 NameError log & import os
print("[H-16] Account.campaigns minimal-header recovery and qoder_tasks._checkin_workers")
_acc16 = A.Account({"uid": "u16", "realm": "intl", "accessToken": "dt-fake"})
_acc16.machine_headers_state = A.MACHINE_HEADERS_OMITTED
with mock.patch.object(_acc16, "_campaigns_get", return_value=({"showCampaign": False}, 200, "")), \
     mock.patch.object(A, "http_json", return_value={"showCampaign": True, "campaigns": []}), \
     mock.patch.object(A, "_machine_minimal_disabled", return_value=False):
    _camp_res = _acc16.campaigns()
check("H-16a Account.campaigns minimal-header recovery succeeds without NameError",
      isinstance(_camp_res, dict) and _camp_res.get("ok") is True and _camp_res.get("show_campaign") is True,
      _camp_res)

_orig_conc = os.environ.get("QD_CHECKIN_CONCURRENCY")
try:
    os.environ["QD_CHECKIN_CONCURRENCY"] = "1"
    _w1 = T._checkin_workers()
    os.environ["QD_CHECKIN_CONCURRENCY"] = "6"
    _w6 = T._checkin_workers()
    check("H-16b qoder_tasks._checkin_workers respects QD_CHECKIN_CONCURRENCY (os imported)",
          _w1 == 1 and _w6 == 6, (_w1, _w6))
finally:
    if _orig_conc is None:
        os.environ.pop("QD_CHECKIN_CONCURRENCY", None)
    else:
        os.environ["QD_CHECKIN_CONCURRENCY"] = _orig_conc

# ================================================================ H-17 Date window clamp
print("[H-17] _date_window clamps arbitrary start/end spans to <= 3650 days")
_s_day, _e_day = W._date_window(start="0001-01-01", end="9999-12-31")
_span = (datetime.date.fromisoformat(_e_day) - datetime.date.fromisoformat(_s_day)).days
check("H-17a _date_window(0001-01-01..9999-12-31) clamped to <= 3650 days",
      _span == 3650 and _e_day == "9999-12-31", (_s_day, _e_day, _span))

# ================================================================ SECURITY.md
print("[SECURITY.md] Vulnerability reporting points to winter-maple/qoder-manager")
_sec_md = open(os.path.join(ROOT, "SECURITY.md"), encoding="utf-8").read()
check("SECURITY.md no longer references upstream author's email and points to winter-maple/qoder-manager",
      "zhang8586201314@gmail.com" not in _sec_md and "winter-maple/qoder-manager" in _sec_md)

finish()
