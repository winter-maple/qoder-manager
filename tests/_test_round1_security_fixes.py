# -*- coding: utf-8 -*-
"""第 1 轮安全审计 11 项发现的回归测试套件。

    python tests/_test_round1_security_fixes.py

覆盖：
  #1  (P1) 模型前缀（如 qwen/deepseek-v4-pro）及 unknown->auto 回退不能绕过 Key 通配符白名单
  #2  (P1) 未认证 POST /api/logout 拒绝且不写入撤销表；非法/伪造 token 不入表
  #3  (P1) 校验层、Probe、opener 与连接池在建连前全部拒绝 https:// 代理（防明文 CONNECT/密码）
  #4  (P2) 停用或删除最后一个管理 Key 不会静默关闭本地推理鉴权
  #5  (P2) 退出登录跨重启保持失效；revoke_all 跨进程/跨实例立即同步；写盘失败不报成功
  #6  (P2) 跨进程并发写入 settings.json（代理配置 vs 改密）不丢更新、不复活旧会话
  #7  (P2) 16 并发登录请求受临界区预占槽位约束，最多 5 个进入 PBKDF2，其余立即 429
  #8  (P2) /api/accounts 脱敏代理密码；/api/keys 对短 Key（4/6/10 位）绝不返原文
  #9  (P2) HTTPS 部署开关（QD_COOKIE_SECURE / settings.cookie_secure）为全部面板 Cookie 加 Secure
  #10 (P2) apply_update 失败回滚会删除本次新增文件与空目录，且仅在完全恢复时置 rolled_back=True
  #11 (P2) apply_update 拒绝跟随安装目录内已存在的符号链接/目录 junction，保护外部哨兵文件
"""
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import types
import urllib.error
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _suite_head import *  # noqa: F401,F403

P, A = bootstrap()
import qoder_http_pool as HP
import qoder_settings as S
import qoder_updater as U
import qoder_wb_compat as W

declare_suite(__file__, [
    "qoder_proxy.py",
    "qoder_settings.py",
    "qoder_wb_compat.py",
    "qoder_accounts.py",
    "qoder_http_pool.py",
    "qoder_updater.py",
])


class _MiniHandler:
    def __init__(self, body=None, token="", panel_ok=True, client_ip="127.0.0.1", headers=None):
        raw = json.dumps(body).encode("utf-8") if body is not None else b""
        self.rfile = io.BytesIO(raw)
        hdrs = dict(headers or {})
        if body is not None:
            hdrs.setdefault("Content-Length", str(len(raw)))
        self.headers = hdrs
        self.client_address = (client_ip, 50000)
        self._tok = token
        self._ok = panel_ok
        self.status = None
        self.payload = None
        self.extra_headers = {}

    def _json(self, code, obj, extra_headers=None):
        self.status = code
        self.payload = obj
        self.extra_headers = dict(extra_headers or {})

    def _panel_token(self):
        return self._tok

    def _panel_ok(self):
        return self._ok

    def _client_is_loopback(self):
        return self.client_address[0] in ("127.0.0.1", "::1")


# ================================================================ #1 Model prefix bypass
print("[1] Model prefix whitelist bypass & unknown->auto fallback re-check")
_h_gate = types.SimpleNamespace(
    key_entry={"id": "k-qwen", "name": "QwenOnly", "key": "sk-qwen-only-1234",
               "realm": "intl", "enabled": True, "models": ["qwen*"]},
)
_h_gate._cross_realm_error = lambda m, r: P.Handler._cross_realm_error(_h_gate, m, r)
_h_gate._banned_model_error = lambda m, r=None: P.Handler._banned_model_error(_h_gate, m, r)
_h_gate._key_model_error = lambda m, r=None: P.Handler._key_model_error(_h_gate, m, r)
_h_gate._model_precheck = lambda m, r: P.Handler._model_precheck(_h_gate, m, r)

_blocked_direct = _h_gate._key_model_error("deepseek-v4-pro", "intl")
_blocked_spoof1 = _h_gate._key_model_error("qwen/deepseek-v4-pro", "intl")
_blocked_spoof2 = _h_gate._key_model_error("qwen-DECOY/deepseek-v4-pro", "intl")
_blocked_spoof3 = _h_gate._key_model_error("qwen/DeepSeek-V4-Pro", "intl")
_allow_qwen = _h_gate._key_model_error("qwen3.8-max", "intl")
_allow_qwen_pref = _h_gate._key_model_error("qwen/qwen3.8-max", "intl")

check("#1a direct & prefix-spoofed deepseek-v4-pro are all rejected for qwen* key",
      bool(_blocked_direct) and bool(_blocked_spoof1) and bool(_blocked_spoof2) and bool(_blocked_spoof3),
      (_blocked_direct, _blocked_spoof1, _blocked_spoof2, _blocked_spoof3))
check("#1b genuine qwen3.8-max (with or without qwen/ prefix) stays allowed",
      _allow_qwen == "" and _allow_qwen_pref == "",
      (_allow_qwen, _allow_qwen_pref))

_old_unk_env = os.environ.get("QD_UNKNOWN_MODEL")
os.environ["QD_UNKNOWN_MODEL"] = "auto"
try:
    _blocked_auto_fb = _h_gate._model_precheck("qwen-unknown-decoy-9999", "intl")
finally:
    if _old_unk_env is None:
        os.environ.pop("QD_UNKNOWN_MODEL", None)
    else:
        os.environ["QD_UNKNOWN_MODEL"] = _old_unk_env
check("#1c unknown model falling back to auto is re-checked and rejected for qwen* key",
      bool(_blocked_auto_fb), _blocked_auto_fb)


# ================================================================ #2 & #5 Logout DoS + Session persistence & cross-process sync
print("[2][5] Unauthenticated logout DoS, restart persistence, and cross-process revoke_all")
_tmp_sess = tempfile.mkdtemp(prefix="qd-r1-sess-")
_orig_acc_dir = P.ACCOUNTS_DIR
_orig_panel = P.PANEL
try:
    S.set_panel_password(_tmp_sess, "StrongPass-2026-R1!")
    P.ACCOUNTS_DIR = _tmp_sess
    P.PANEL = S.PanelSessions(lambda: P.ACCOUNTS_DIR)

    # 600 unauthenticated logout requests with forged tokens must all be 401 and leave _revoked empty
    _all_401 = True
    for i in range(600):
        _hl = _MiniHandler(token="invalid-forged-token-%d" % i, panel_ok=False)
        W.handle_api(P, _hl, "POST", "/api/logout", {})
        if _hl.status != 401:
            _all_401 = False
            break
    check("#2a unauthenticated /api/logout rejects 600 forged tokens with 401", _all_401)
    check("#2b revocation table stays completely empty after forged logout flood",
          len(P.PANEL._revoked) == 0 and not S.load(_tmp_sess).get(S.PANEL_REVOKED_KEY),
          (len(P.PANEL._revoked), S.load(_tmp_sess).get(S.PANEL_REVOKED_KEY)))
    check("#2c PanelSessions.revoke directly rejects unsigned/malformed tokens",
          P.PANEL.revoke("not-a-valid-token") is False and len(P.PANEL._revoked) == 0)

    # Authenticated logout persists across restart (new PanelSessions instance)
    _t_drop = P.PANEL.create()
    _t_keep = P.PANEL.create()
    _h_out = _MiniHandler(token=_t_drop, panel_ok=True)
    W.handle_api(P, _h_out, "POST", "/api/logout", {})
    _restarted = S.PanelSessions(lambda: _tmp_sess)
    check("#5a authenticated /api/logout persists revocation across restart without killing other session",
          _h_out.status == 200 and not P.PANEL.valid(_t_drop)
          and not _restarted.valid(_t_drop) and _restarted.valid(_t_keep),
          (_h_out.status, P.PANEL.valid(_t_drop), _restarted.valid(_t_drop), _restarted.valid(_t_keep)))

    # Cross-process / two-instance revoke_all syncs even when instance B already cached _secret
    _proc_a = S.PanelSessions(lambda: _tmp_sess)
    _proc_b = S.PanelSessions(lambda: _tmp_sess)
    _shared_tok = _proc_a.create()
    _b_before = _proc_b.valid(_shared_tok)
    _rev_ok = _proc_a.revoke_all()
    _b_after = _proc_b.valid(_shared_tok)
    check("#5b revoke_all on instance A immediately invalidates token on already-warmed instance B",
          _b_before is True and _rev_ok is True and _b_after is False,
          (_b_before, _rev_ok, _b_after))

    # Persist failure on revoke_all reports False and /api/sessions/revoke returns 500
    with mock.patch.object(S, "save", side_effect=OSError("disk full")):
        _h_rev_fail = _MiniHandler(token=_proc_a.create(), panel_ok=True)
        W.handle_api(P, _h_rev_fail, "POST", "/api/sessions/revoke", {})
    check("#5c /api/sessions/revoke returns 500 when persistence fails",
          _h_rev_fail.status == 500, (_h_rev_fail.status, _h_rev_fail.payload))
finally:
    P.ACCOUNTS_DIR = _orig_acc_dir
    P.PANEL = _orig_panel
    shutil.rmtree(_tmp_sess, ignore_errors=True)


# ================================================================ #3 HTTPS proxy rejection before socket connect
print("[3] Reject https:// proxy at validation, probe, opener, and HTTPConnectionPool before socket connect")
_tmp_px = tempfile.mkdtemp(prefix="qd-r1-px-")
_orig_acc_dir = P.ACCOUNTS_DIR
try:
    P.ACCOUNTS_DIR = _tmp_px
    _https_url = "https://alice:topsecret@proxy.example:8443"
    _, _err_set = S._validate_http_proxy_url(_https_url)
    _, _err_acc = A.validate_proxy_url(_https_url)
    _save_rejected = False
    try:
        S.set_outbound_proxy(_tmp_px, "custom", _https_url)
    except ValueError:
        _save_rejected = True
    check("#3a settings & account validators reject https:// proxy",
          bool(_err_set) and bool(_err_acc) and _save_rejected,
          (_err_set, _err_acc, _save_rejected))

    # Legacy settings.json containing https:// proxy is dropped on load and cannot be re-saved via masked URL
    S.save(_tmp_px, {"outbound_proxy": {"mode": "custom", "url": _https_url}})
    _legacy_loaded = S.outbound_proxy(_tmp_px)
    _masked_resave_rejected = False
    try:
        S.set_outbound_proxy(_tmp_px, "custom", S._mask_proxy_url(_https_url))
    except ValueError:
        _masked_resave_rejected = True
    check("#3b legacy https:// proxy in settings.json is ignored on load and rejected on masked re-save",
          _legacy_loaded == {"mode": "env", "url": ""} and _masked_resave_rejected,
          (_legacy_loaded, _masked_resave_rejected))

    # Probe route rejects https:// before any socket is created
    with mock.patch("socket.create_connection", side_effect=AssertionError("socket must not open")):
        _h_probe = _MiniHandler(body={"mode": "custom", "url": _https_url}, panel_ok=True)
        W.handle_api(P, _h_probe, "POST", "/api/settings/proxy/probe", {})
    check("#3c /api/settings/proxy/probe rejects https:// proxy with 400 before opening socket",
          _h_probe.status == 400, (_h_probe.status, _h_probe.payload))

    # Low-level transport guards (opener + pool) reject https:// even if injected via env or direct map
    _opener_err = ""
    with mock.patch("socket.create_connection", side_effect=AssertionError("socket must not open")):
        try:
            A._opener_for_request(proxy_map={"https": _https_url})
        except urllib.error.URLError as exc:
            _opener_err = str(exc)
    _pool_err = ""
    _pool = HP.UpstreamHTTPPool()
    with mock.patch("socket.create_connection", side_effect=AssertionError("socket must not open")):
        try:
            _pool._make_conn("https", "api.qoder.sh", 443, _https_url, 5)
        except urllib.error.URLError as exc:
            _pool_err = str(exc)
    check("#3d _opener_for_request and UpstreamHTTPPool._make_conn both reject https:// before connect",
          "https" in _opener_err.lower() and "https" in _pool_err.lower(),
          (_opener_err, _pool_err))
finally:
    P.ACCOUNTS_DIR = _orig_acc_dir
    shutil.rmtree(_tmp_px, ignore_errors=True)


# ================================================================ #4 Disabling all keys keeps auth required
print("[4] Disabling or deleting all managed API keys never silently opens anonymous inference")
_tmp_auth = tempfile.mkdtemp(prefix="qd-r1-auth-")
_orig_acc_dir = P.ACCOUNTS_DIR
_orig_api_key = P.API_KEY
_orig_net_auth = P.NETWORK_AUTH_REQUIRED
try:
    P.ACCOUNTS_DIR = _tmp_auth
    P.API_KEY = ""
    P.NETWORK_AUTH_REQUIRED = False

    check("#4a fresh install with no keys ever configured has auth_required=False",
          P.auth_required() is False)

    S.set_api_keys(_tmp_auth, [{"id": "k1", "name": "only", "key": "qd-only-key-1234", "enabled": True}])
    check("#4b enabled management key sets auth_required=True", P.auth_required() is True)

    S.set_api_keys(_tmp_auth, [{"id": "k1", "name": "only", "key": "qd-only-key-1234", "enabled": False}])
    check("#4c disabling the last key keeps auth_required=True", P.auth_required() is True)

    # Verify _key_ok rejects anonymous caller when last key is disabled
    _fake_req = types.SimpleNamespace(
        headers={},
        key_entry=None,
        _supplied_key=lambda: "",
        _panel_ok=lambda: False,
    )
    _anon_ok = P.Handler._key_ok(_fake_req)
    check("#4d anonymous inference is rejected (_key_ok=False) when all keys are disabled",
          _anon_ok is False)

    # Deleting last key also keeps auth_required=True until explicit auth_disabled=True
    S.set_api_keys(_tmp_auth, [])
    check("#4e deleting the last key keeps auth_required=True", P.auth_required() is True)

    S.set_auth_disabled(_tmp_auth, True)
    check("#4f explicit auth_disabled=True turns local auth off", P.auth_required() is False)
finally:
    P.ACCOUNTS_DIR = _orig_acc_dir
    P.API_KEY = _orig_api_key
    P.NETWORK_AUTH_REQUIRED = _orig_net_auth
    shutil.rmtree(_tmp_auth, ignore_errors=True)


# ================================================================ #6 Cross-process settings lock prevents lost password update
print("[6] Cross-process settings lock prevents proxy update from reverting panel password change")
_tmp_mp = tempfile.mkdtemp(prefix="qd-r1-mp-")
try:
    _b0 = S.set_panel_password(_tmp_mp, "InitialPass-2026-A!")
    _sess_mp = S.PanelSessions(lambda: _tmp_mp)
    _old_tok = _sess_mp.create(_b0)
    check("#6a old token valid before password change", _sess_mp.valid(_old_tok))

    # Child process holds cross-process _file_lock during set_outbound_proxy while parent waits to change password
    _ready_file = os.path.join(_tmp_mp, "ready.flag")
    _worker_code = (
        "import os, sys, time\n"
        "sys.path.insert(0, %r)\n"
        "import qoder_settings as S\n"
        "orig_load = S._load_for_update\n"
        "def slow_load(d):\n"
        "    data = orig_load(d)\n"
        "    open(%r, 'w').write('1')\n"
        "    time.sleep(0.35)\n"
        "    return data\n"
        "S._load_for_update = slow_load\n"
        "S.set_outbound_proxy(%r, 'custom', 'http://127.0.0.1:7890')\n"
    ) % (ROOT, _ready_file, _tmp_mp)
    _proc = subprocess.Popen([sys.executable, "-c", _worker_code])
    _t_wait = time.monotonic() + 5.0
    while not os.path.exists(_ready_file) and time.monotonic() < _t_wait:
        time.sleep(0.02)
    # Now attempt password change concurrently: must block on cross-process lock until child finishes,
    # so child NEVER overwrites the new password hash.
    _b1 = S.set_panel_password(_tmp_mp, "UpdatedPass-2026-B!", expected_binding=_b0)
    _rc = _proc.wait(timeout=10)
    _after_data = S.load(_tmp_mp)
    check("#6b concurrent cross-process proxy save & password change preserve both updates",
          _rc == 0
          and _after_data.get("panel_password_hash") == _b1
          and (_after_data.get("outbound_proxy") or {}).get("url") == "http://127.0.0.1:7890"
          and not _sess_mp.valid(_old_tok),
          (_rc, _after_data.get("panel_password_hash") == _b1, _after_data.get("outbound_proxy"), _sess_mp.valid(_old_tok)))
finally:
    shutil.rmtree(_tmp_mp, ignore_errors=True)


# ================================================================ #7 Concurrent login rate limit (16 threads -> max 5 verify)
print("[7] Concurrent login burst cannot bypass 5/min rate limit")
_tmp_rl = tempfile.mkdtemp(prefix="qd-r1-rl-")
_orig_acc_dir = P.ACCOUNTS_DIR
try:
    P.ACCOUNTS_DIR = _tmp_rl
    S.set_panel_password(_tmp_rl, "RateLimitPass-2026!")
    with P._login_lock:
        P._login_attempts.clear()
        P._login_in_flight.clear()

    _entered = {"n": 0}
    _entered_lock = threading.Lock()
    _gate = threading.Event()
    _statuses = []
    _st_lock = threading.Lock()

    def _slow_verify(accounts_dir, password):
        with _entered_lock:
            _entered["n"] += 1
        _gate.wait(timeout=2.0)
        return ""

    def _hit_api_login():
        _h = _MiniHandler(body={"password": "wrong-password-123"}, client_ip="10.9.8.7", panel_ok=False)
        W.handle_api(P, _h, "POST", "/api/login", {})
        with _st_lock:
            _statuses.append(_h.status)

    with mock.patch.object(S, "verified_panel_password_binding", side_effect=_slow_verify), \
         mock.patch("time.sleep", return_value=None):
        _threads = [threading.Thread(target=_hit_api_login) for _ in range(16)]
        for t in _threads:
            t.start()
        time.sleep(0.15)
        _gate.set()
        for t in _threads:
            t.join(timeout=5)

    _cnt_429 = sum(1 for s in _statuses if s == 429)
    _cnt_401 = sum(1 for s in _statuses if s == 401)
    check("#7a 16 concurrent /api/login calls allow at most 5 into PBKDF2 and return 11x 429",
          _entered["n"] == 5 and _cnt_401 == 5 and _cnt_429 == 11,
          (_entered["n"], _cnt_401, _cnt_429))
    with P._login_lock:
        _in_flight_left = P._login_in_flight.get("10.9.8.7", 0)
        P._login_attempts.clear()
        P._login_in_flight.clear()
    check("#7b in-flight counter cleanly returns to 0 after burst", _in_flight_left == 0, _in_flight_left)
finally:
    P.ACCOUNTS_DIR = _orig_acc_dir
    shutil.rmtree(_tmp_rl, ignore_errors=True)


# ================================================================ #8 Credential masking in /api/accounts and /api/keys
print("[8] Mask proxy password in /api/accounts and short API keys in /api/keys")
_acc_with_pw = A.Account({
    "uid": "u-mask-1",
    "realm": "intl",
    "accessToken": "tok-abc",
    "proxyUrl": "http://bob:SuperSecretPw99@127.0.0.1:7890",
})
_mapped_acc = W._map_account(P, _acc_with_pw)
check("#8a _map_account masks proxy password",
      _mapped_acc.get("proxy") == "http://***@127.0.0.1:7890"
      and "SuperSecretPw99" not in json.dumps(_mapped_acc),
      _mapped_acc.get("proxy"))

_k4 = W._map_key_entry({"id": "k4", "name": "k4", "key": "abcd"}, {})
_k6 = W._map_key_entry({"id": "k6", "name": "k6", "key": "abcdef"}, {})
_k10 = W._map_key_entry({"id": "k10", "name": "k10", "key": "abcdefghij"}, {})
_k20 = W._map_key_entry({"id": "k20", "name": "k20", "key": "qd-1234567890abcdefg"}, {})
check("#8b _map_key_entry never exposes full secret for 4/6/10/20-char keys",
      _k4["prefix"] == "****" and "abcd" not in _k4["prefix"]
      and _k6["prefix"] == "******" and "abcdef" not in _k6["prefix"]
      and _k10["prefix"] == "ab...ij" and "abcdefghij" not in _k10["prefix"]
      and _k20["prefix"] == "qd-12345...defg" and "qd-1234567890abcdefg" not in _k20["prefix"],
      (_k4["prefix"], _k6["prefix"], _k10["prefix"], _k20["prefix"]))


# ================================================================ #9 Secure Cookie under HTTPS deployment config
print("[9] Session cookie includes Secure only under explicit server HTTPS config (not client XFP)")
_tmp_ck = tempfile.mkdtemp(prefix="qd-r1-ck-")
_orig_acc_dir = P.ACCOUNTS_DIR
_orig_panel = P.PANEL
_orig_ck_env = os.environ.get("QD_COOKIE_SECURE")
try:
    os.environ.pop("QD_COOKIE_SECURE", None)
    P.ACCOUNTS_DIR = _tmp_ck
    P.PANEL = S.PanelSessions(lambda: P.ACCOUNTS_DIR)
    S.set_panel_password(_tmp_ck, "CookieSecurePass-2026!")
    with P._login_lock:
        P._login_attempts.clear()
        P._login_in_flight.clear()

    # Default off: even with client X-Forwarded-Proto: https, Secure is NOT blindly toggled
    _h_http = _MiniHandler(
        body={"password": "CookieSecurePass-2026!"},
        panel_ok=False,
        headers={"X-Forwarded-Proto": "https"},
    )
    W.handle_api(P, _h_http, "POST", "/api/login", {})
    _sc_off = _h_http.extra_headers.get("Set-Cookie", "")
    check("#9a default cookie omits Secure and ignores spoofed X-Forwarded-Proto",
          _h_http.status == 200 and "HttpOnly" in _sc_off and "SameSite=Lax" in _sc_off and "; Secure" not in _sc_off,
          _sc_off)

    # Explicit server config on: login, password change, logout, revoke_all all include Secure
    S.set_cookie_secure(_tmp_ck, True)
    _h_https = _MiniHandler(body={"password": "CookieSecurePass-2026!"}, panel_ok=False)
    W.handle_api(P, _h_https, "POST", "/api/login", {})
    _sc_login = _h_https.extra_headers.get("Set-Cookie", "")
    _tok_https = _sc_login.split(";", 1)[0].split("=", 1)[1]

    _h_pwd = _MiniHandler(
        body={"current": "CookieSecurePass-2026!", "new": "CookieSecurePass-2026-New!"},
        token=_tok_https,
        panel_ok=True,
    )
    W.handle_api(P, _h_pwd, "POST", "/api/panel/password", {})
    _sc_pwd = _h_pwd.extra_headers.get("Set-Cookie", "")
    _tok_new = _sc_pwd.split(";", 1)[0].split("=", 1)[1]

    _h_out = _MiniHandler(token=_tok_new, panel_ok=True)
    W.handle_api(P, _h_out, "POST", "/api/logout", {})
    _sc_out = _h_out.extra_headers.get("Set-Cookie", "")

    _h_rev = _MiniHandler(token=P.PANEL.create(), panel_ok=True)
    W.handle_api(P, _h_rev, "POST", "/api/sessions/revoke", {})
    _sc_rev = _h_rev.extra_headers.get("Set-Cookie", "")

    check("#9b explicit cookie_secure=True adds Secure to login, password change, logout, and revoke_all",
          all("; Secure" in hdr for hdr in (_sc_login, _sc_pwd, _sc_out, _sc_rev)),
          (_sc_login, _sc_pwd, _sc_out, _sc_rev))
finally:
    P.ACCOUNTS_DIR = _orig_acc_dir
    P.PANEL = _orig_panel
    if _orig_ck_env is None:
        os.environ.pop("QD_COOKIE_SECURE", None)
    else:
        os.environ["QD_COOKIE_SECURE"] = _orig_ck_env
    shutil.rmtree(_tmp_ck, ignore_errors=True)


# ================================================================ #10 & #11 Updater rollback & pre-existing link defense
print("[10][11] Updater rollback removes newly added files and refuses pre-existing target symlinks/junctions")
_tmp_upd = tempfile.mkdtemp(prefix="qd-r1-upd-")
try:
    def _build_release_tar(tar_path, files_map):
        src_root = os.path.join(_tmp_upd, "relsrc-" + os.path.basename(tar_path))
        os.makedirs(src_root, exist_ok=True)
        with tarfile.open(tar_path, "w:gz") as tf:
            for rel_p, content in files_map.items():
                full_p = os.path.join(src_root, *rel_p.split("/"))
                os.makedirs(os.path.dirname(full_p), exist_ok=True)
                with open(full_p, "w", encoding="utf-8") as fh:
                    fh.write(content)
                tf.add(full_p, arcname="repo-2.0.0/" + rel_p)
        import hashlib
        return hashlib.sha256(open(tar_path, "rb").read()).hexdigest()

    # #10: Update introduces a_new.py + sub/extra.py, then fails while replacing qoder_proxy.py
    _inst10 = os.path.join(_tmp_upd, "inst10")
    os.makedirs(_inst10, exist_ok=True)
    with open(os.path.join(_inst10, "qoder_proxy.py"), "w", encoding="utf-8") as fh:
        fh.write('VERSION = "1.0.0"\n')

    _tar10 = os.path.join(_tmp_upd, "rel10.tar.gz")
    _sha10 = _build_release_tar(_tar10, {
        "a_new.py": "NEW_MOD = 1\n",
        "newpkg/extra.py": "EXTRA = 2\n",
        "qoder_proxy.py": 'VERSION = "2.0.0"\n',
    })

    _orig_copy2 = shutil.copy2
    def _fail_on_proxy(src, dst, *a, **kw):
        if os.path.basename(src) == "qoder_proxy.py" and "backups" not in src and "backups" not in dst:
            raise OSError("injected failure replacing qoder_proxy.py")
        return _orig_copy2(src, dst, *a, **kw)

    with mock.patch.object(U, "latest_release", return_value={
            "tag": "v2.0.0", "version": "2.0.0", "url": "", "tarball": "https://example.invalid/r.tar.gz", "checksums_url": ""}), \
         mock.patch.object(U, "_download", side_effect=lambda url, dst: (_orig_copy2(_tar10, dst), dst)[1]), \
         mock.patch.object(U, "verify_release_manifest", return_value=""), \
         mock.patch.object(U, "_in_container", return_value=False), \
         mock.patch.object(shutil, "copy2", side_effect=_fail_on_proxy):
        _res10 = U.apply_update(_inst10, expected_sha256=_sha10)

    _ver10 = open(os.path.join(_inst10, "qoder_proxy.py"), encoding="utf-8").read().strip()
    check("#10a failed update restores qoder_proxy.py AND removes newly added files/dirs",
          _res10.get("ok") is False
          and _res10.get("rolled_back") is True
          and _ver10 == 'VERSION = "1.0.0"'
          and not os.path.exists(os.path.join(_inst10, "a_new.py"))
          and not os.path.exists(os.path.join(_inst10, "newpkg", "extra.py"))
          and not os.path.exists(os.path.join(_inst10, "newpkg")),
          (_res10, _ver10, os.listdir(_inst10)))

    # #10b: If rollback itself fails (cannot unlink newly added file), rolled_back MUST be False
    _orig_unlink = os.unlink
    def _fail_unlink_new(path, *a, **kw):
        if os.path.basename(str(path)) == "a_new.py":
            raise PermissionError("injected rollback unlink failure")
        return _orig_unlink(path, *a, **kw)

    with mock.patch.object(U, "latest_release", return_value={
            "tag": "v2.0.0", "version": "2.0.0", "url": "", "tarball": "https://example.invalid/r.tar.gz", "checksums_url": ""}), \
         mock.patch.object(U, "_download", side_effect=lambda url, dst: (_orig_copy2(_tar10, dst), dst)[1]), \
         mock.patch.object(U, "verify_release_manifest", return_value=""), \
         mock.patch.object(U, "_in_container", return_value=False), \
         mock.patch.object(shutil, "copy2", side_effect=_fail_on_proxy), \
         mock.patch.object(os, "unlink", side_effect=_fail_unlink_new):
        _res10b = U.apply_update(_inst10, expected_sha256=_sha10)
    check("#10b partial rollback failure reports rolled_back=False with rollback_errors",
          _res10b.get("ok") is False and _res10b.get("rolled_back") is False and bool(_res10b.get("rollback_errors")),
          _res10b)

    # #11: Pre-existing symlink or Windows directory junction pointing outside install root is rejected
    _inst11 = os.path.join(_tmp_upd, "inst11")
    _outside = os.path.join(_tmp_upd, "outside")
    os.makedirs(_inst11, exist_ok=True)
    os.makedirs(_outside, exist_ok=True)
    with open(os.path.join(_inst11, "qoder_proxy.py"), "w", encoding="utf-8") as fh:
        fh.write('VERSION = "1.0.0"\n')
    _sentinel = os.path.join(_outside, "index.html")
    with open(_sentinel, "w", encoding="utf-8") as fh:
        fh.write("SENTINEL-UNTOUCHED")

    _link_created = False
    _target_dir = os.path.join(_inst11, "web")
    os.makedirs(_target_dir, exist_ok=True)
    _link_sub = os.path.join(_target_dir, "out")
    try:
        os.symlink(_outside, _link_sub, target_is_directory=True)
        _link_created = True
    except OSError:
        if os.name == "nt":
            # Windows without Developer Mode / admin still supports NTFS directory junctions via mklink /J
            _mk = subprocess.run(["cmd", "/c", "mklink", "/J", _link_sub, _outside],
                                 capture_output=True, text=True)
            _link_created = (_mk.returncode == 0 and os.path.lexists(_link_sub))

    _tar11 = os.path.join(_tmp_upd, "rel11.tar.gz")
    _sha11 = _build_release_tar(_tar11, {
        "qoder_proxy.py": 'VERSION = "2.0.0"\n',
        "web/out/index.html": "OVERWRITTEN-BY-UPDATE",
    })

    if _link_created:
        with mock.patch.object(U, "latest_release", return_value={
                "tag": "v2.0.0", "version": "2.0.0", "url": "", "tarball": "https://example.invalid/r.tar.gz", "checksums_url": ""}), \
             mock.patch.object(U, "_download", side_effect=lambda url, dst: (_orig_copy2(_tar11, dst), dst)[1]), \
             mock.patch.object(U, "verify_release_manifest", return_value=""), \
             mock.patch.object(U, "_in_container", return_value=False):
            _res11 = U.apply_update(_inst11, expected_sha256=_sha11)
        _sent_after = open(_sentinel, encoding="utf-8").read()
        _ver11 = open(os.path.join(_inst11, "qoder_proxy.py"), encoding="utf-8").read().strip()
        check("#11 pre-existing symlink/junction target is rejected before touching any file",
              _res11.get("ok") is False
              and "symlink" in (_res11.get("error") or "").lower()
              and _sent_after == "SENTINEL-UNTOUCHED"
              and _ver11 == 'VERSION = "1.0.0"',
              (_res11, _sent_after, _ver11))
    else:
        # Fallback mock check if OS disallows both symlink and junction
        with mock.patch.object(U, "_is_link_or_reparse", side_effect=lambda p: p.endswith("out")):
            _err11 = ""
            try:
                U._validate_update_target(_inst11, "web/out/index.html")
            except RuntimeError as exc:
                _err11 = str(exc)
        check("#11 _validate_update_target rejects symlink/reparse point", "symlink" in _err11.lower(), _err11)
finally:
    # Remove junction cleanly on Windows before rmtree so outside files aren't touched
    _j = os.path.join(_tmp_upd, "inst11", "web", "out")
    if os.path.lexists(_j):
        try:
            if os.name == "nt" and not os.path.islink(_j):
                os.rmdir(_j)
            else:
                os.unlink(_j)
        except OSError:
            pass
    shutil.rmtree(_tmp_upd, ignore_errors=True)

finish()
