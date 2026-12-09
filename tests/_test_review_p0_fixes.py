# -*- coding: utf-8 -*-
"""Review Batch 1 (P0) 回归测试套件。

覆盖 8 项 P0 修复：
  P0-1: open_upstream() 使用无副作用 representative()，偶数号池不饿死
  P0-2: expiring_credit_summary() 不双计、保留 composition 模型范围、动态计算 expires_at
  P0-3: Webhook 代理 SSRF 拦截（非规范 IP / 内网域名 / 私网解析 / Clash Fake-IP 放行）、脱敏与错误体防泄露
  P0-4: DPAPI 加密落盘防静默降级 + HTTP 导入拒绝 dpapi:v1: + CRYPTPROTECT_UI_FORBIDDEN / memset
  P0-5: Prompt Cache keepalive 在 memory session cache 下精确保持原 session_id
  P0-6: run_batch_checkin() 返回 failed_count 且定时签到 Webhook 上报真实失败数与 warning
  P0-7: SystemUpdateCard 消除轮询过期闭包、防假阳性重连、超时解锁与 lookup_failed 横幅
  P0-8: 桌面端热更新防 409 卡死、旧 /update/apply 护栏、tarball 与安装器清理已删旧文件
"""
import io
import json
import os
import shutil
import socket
import sys
import tarfile
import tempfile
import time
import types
import urllib.request
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _suite_head import *  # noqa: F401,F403

P, A = bootstrap()
import qoder_net_policy as NP
import qoder_scheduler as SCH
import qoder_sign as SG
import qoder_tasks as TK
import qoder_updater as UP
import qoder_wb_compat as WB
import qoder_webhooks as WH

declare_suite(__file__, [
    "qoder_proxy.py",
    "qoder_accounts.py",
    "qoder_sign.py",
    "qoder_net_policy.py",
    "qoder_webhooks.py",
    "qoder_tasks.py",
    "qoder_scheduler.py",
    "qoder_updater.py",
    "qoder_wb_compat.py",
    "windows/installer/qoder2apiSetup.cs",
    "web/components/common/settings/SystemUpdateCard.tsx",
])

TMP = tempfile.mkdtemp(prefix="qd-p0-fixes-")

try:
    # =========================================================================
    # P0-1: Even-sized pool round-robin does not starve half the accounts
    # =========================================================================
    print("[P0-1] open_upstream uses representative() without double-advancing POOL._cursor")
    _pool_dir = os.path.join(TMP, "pool1")
    os.makedirs(_pool_dir, exist_ok=True)
    _pool = A.AccountPool(_pool_dir)
    _a1 = A.Account({"uid": "acc-even-1", "realm": "cn", "accessToken": "tok-1", "enabled": True})
    _a2 = A.Account({"uid": "acc-even-2", "realm": "cn", "accessToken": "tok-2", "enabled": True})
    _pool.accounts = [_a1, _a2]
    _picked_uids = []

    class _FakeResp:
        status = 200
        headers = {}
        def close(self):
            pass

    _orig_pool = P.POOL
    _orig_realm = P.CURRENT_REALM
    try:
        P.POOL = _pool
        P.CURRENT_REALM = "cn"
        with mock.patch.object(urllib.request, "urlopen", side_effect=lambda *a, **kw: _FakeResp()), \
             mock.patch.object(P, "validate_public_http_url", side_effect=lambda u: u), \
             mock.patch.object(P, "fetch_models", return_value=[]):
            for _i in range(4):
                _r, _u, _ = P.open_upstream(
                    {"model": "Qwen3.8-Max", "messages": [{"role": "user", "content": "hi %d" % _i}]},
                    target_realm="cn",
                )
                _picked_uids.append(_u.uid)
    finally:
        P.POOL = _orig_pool
        P.CURRENT_REALM = _orig_realm

    check("P0-1 2-account pool rotates cleanly across both accounts (no cursor +2 starvation)",
          _picked_uids == ["acc-even-1", "acc-even-2", "acc-even-1", "acc-even-2"],
          _picked_uids)

    # =========================================================================
    # P0-2: expiring_credit_summary no double-count, preserves models, dynamic expiry
    # =========================================================================
    print("[P0-2] expiring_credit_summary dedup, model scoping & dynamic expires_at")
    _now = 1_800_000_000.0
    _acc2 = A.Account({"uid": "exp-1", "realm": "intl", "accessToken": "tok-e"})
    _acc2.credits = {
        "remain": 1500,
        "packages": [
            # Legacy packages with Chinese display names (same underlying buckets as composition)
            {"name": "基础额度", "remain": 1000, "expires_at": _now + 2 * 86400, "days_left": 10.0},
            {"name": "赠送/签到额度", "remain": 500, "expires_at": _now + 3 * 86400, "days_left": 10.0},
        ],
        "composition": [
            # Real normalized composition with different Chinese names + SOTA exclusive + expired pack
            {"name": "套餐内 Credits", "kind": "plan", "remain": 1000,
             "expires_at": _now + 2 * 86400, "days_left": 10.0, "available": True},
            {"name": "SOTA 专属积分", "kind": "sota", "remain": 500,
             "expires_at": _now + 1.5 * 86400, "days_left": 9.0, "models": ["claude-*"], "available": True},
            {"name": "已过期包", "kind": "pack", "remain": 999,
             "expires_at": _now - 3600, "days_left": 5.0, "available": True},
        ],
    }
    _sum_claude = _acc2.expiring_credit_summary(now=_now, model="claude-sonnet-4-5")
    _sum_qwen = _acc2.expiring_credit_summary(now=_now, model="Qwen3.8-Max")
    check("P0-2a composition takes precedence without double-counting legacy packages",
          _sum_claude["expiring_remain"] == 1500 and len(_sum_claude["packages"]) == 2,
          _sum_claude)
    check("P0-2b dynamic expires_at overrides frozen snapshot days_left and drops expired packs",
          _sum_claude["soonest_days"] == 1.5 and _sum_claude["exclusive_remain"] == 500,
          _sum_claude)
    check("P0-2c non-matching model excludes model-scoped SOTA composition pack",
          _sum_qwen["expiring_remain"] == 1000 and _sum_qwen["exclusive_remain"] == 0
          and _sum_qwen["soonest_days"] == 2.0,
          _sum_qwen)

    # =========================================================================
    # P0-3: Webhook SSRF (non-canonical IPs, proxy DNS check, fakeip) + masking + no body oracle
    # =========================================================================
    print("[P0-3] Webhook SSRF hardening, URL redaction & error body scrubbing")
    _orig_priv = os.environ.pop("QD_WEBHOOK_ALLOW_PRIVATE", None)
    try:
        for _bad_url in (
            "https://127.1/hook",
            "https://2130706433/hook",
            "https://0x7f000001/hook",
            "https://0177.0.0.1/hook",
            "https://metadata.google.internal/computeMetadata/v1/",
            "https://redis/hook",
            "https://127.0.0.1.nip.io/hook",
        ):
            _rejected = False
            try:
                WH.validate_webhook_url(_bad_url, resolve_dns=False, allow_proxy_fakeip=True)
            except ValueError:
                _rejected = True
            check("P0-3a rejects SSRF URL %s even with proxy/resolve_dns=False" % _bad_url, _rejected)

        # Proxy mode still blocks domains resolving to private/loopback IPs
        with mock.patch.object(socket, "getaddrinfo",
                               return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", 443))]):
            _blocked_priv = False
            try:
                WH.validate_webhook_url("https://rebind.example.com/hook", resolve_dns=True, allow_proxy_fakeip=True)
            except ValueError:
                _blocked_priv = True
            check("P0-3b proxy DNS check blocks private/metadata IP resolution", _blocked_priv)

        # Proxy mode allows Clash Fake-IP (198.18.0.0/15) for valid public domains
        with mock.patch.object(socket, "getaddrinfo",
                               return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("198.18.0.15", 443))]):
            _ok_url, _ok_ip = WH.validate_webhook_url(
                "https://api.telegram.org/bot123:abc/sendMessage",
                resolve_dns=True, allow_proxy_fakeip=True,
            )
            check("P0-3c proxy DNS check allows Clash Fake-IP for public domain",
                  _ok_url.startswith("https://api.telegram.org/") and _ok_ip is None,
                  (_ok_url, _ok_ip))

        # URL redaction for mid-path tokens & bare query tokens
        _m_disc = WH.mask_webhook_url("https://discord.com/api/webhooks/123456789012345/SuperSecretDiscordTokenXYZ/slack")
        _m_bark = WH.mask_webhook_url("https://api.day.app/MySuperSecretDeviceKey99/push")
        _m_bare = WH.mask_webhook_url("https://hooks.example.com/notify?raw_secret_token_999")
        check("P0-3d mask_webhook_url redacts Discord /slack, Bark /push, and bare query tokens",
              "SuperSecretDiscordTokenXYZ" not in _m_disc
              and "MySuperSecretDeviceKey99" not in _m_bark
              and "raw_secret_token_999" not in _m_bare
              and _m_bare.endswith("?***"),
              (_m_disc, _m_bark, _m_bare))

        # HTTP error does not leak arbitrary upstream HTML/secrets into rec["error"]
        with mock.patch.object(WH, "validate_webhook_url_candidates", return_value=("https://hooks.example.com/ok", ["93.184.216.34"])), \
             mock.patch.object(WH, "_post_pinned", return_value=(500, "SECRET_INTERNAL_STACKTRACE_XYZ")):
            _rec = WH.send_one(
                {"id": "t1", "type": "generic", "name": "G", "url": "https://hooks.example.com/ok"},
                "test", "T", "M",
            )
            check("P0-3e non-2xx webhook error does not echo raw response body",
                  _rec["ok"] is False and _rec["error"] == "HTTP 500"
                  and "SECRET_INTERNAL" not in _rec["error"],
                  _rec)
    finally:
        if _orig_priv is not None:
            os.environ["QD_WEBHOOK_ALLOW_PRIVATE"] = _orig_priv

    # =========================================================================
    # P0-4: DPAPI persistence (no plaintext downgrade) & import oracle rejection
    # =========================================================================
    print("[P0-4] DPAPI encryption persistence & HTTP import oracle block")
    _dpapi_dir = os.path.join(TMP, "dpapi")
    os.makedirs(_dpapi_dir, exist_ok=True)
    _orig_enc_env = os.environ.pop("QD_ENCRYPT_ACCOUNTS", None)
    try:
        with mock.patch.object(SG, "protect_secret_str", side_effect=lambda s: SG.DPAPI_SECRET_PREFIX + "ENC_" + s), \
             mock.patch.object(SG, "unprotect_secret_str", side_effect=lambda s: s[len(SG.DPAPI_SECRET_PREFIX) + 4:] if s.startswith(SG.DPAPI_SECRET_PREFIX + "ENC_") else s):
            _acc_enc = A.Account({
                "uid": "dpapi-1",
                "realm": "cn",
                "accessToken": SG.DPAPI_SECRET_PREFIX + "ENC_my-secret-at",
                "refreshToken": SG.DPAPI_SECRET_PREFIX + "ENC_my-secret-rt",
            })
            check("P0-4a Account loaded from dpapi:v1 sets _encrypted_on_disk=True and decrypts in memory",
                  _acc_enc._encrypted_on_disk is True and _acc_enc.access_token == "my-secret-at")
            _saved_path = _acc_enc.save(_dpapi_dir)
            _disk_doc = json.loads(open(_saved_path, encoding="utf-8").read())
            check("P0-4b automatic save() without QD_ENCRYPT_ACCOUNTS preserves DPAPI encryption",
                  _disk_doc["accessToken"].startswith(SG.DPAPI_SECRET_PREFIX)
                  and "my-secret-at" not in _disk_doc["accessToken"].replace("ENC_my-secret-at", ""),
                  _disk_doc["accessToken"])
            _acc_enc.save(_dpapi_dir, encrypt=False)
            _disk_plain = json.loads(open(_saved_path, encoding="utf-8").read())
            check("P0-4c explicit save(encrypt=False) decrypts and clears _encrypted_on_disk",
                  _disk_plain["accessToken"] == "my-secret-at" and _acc_enc._encrypted_on_disk is False)

        # normalise_import_row rejects dpapi:v1:
        _imp_rejected = False
        try:
            A.normalise_import_row({"uid": "imp-1", "accessToken": SG.DPAPI_SECRET_PREFIX + "AAAA"})
        except ValueError as _exc:
            _imp_rejected = "dpapi" in str(_exc).lower()
        check("P0-4d normalise_import_row rejects dpapi:v1: secrets on import", _imp_rejected)

        _sign_src = open(os.path.join(ROOT, "qoder_sign.py"), encoding="utf-8").read()
        check("P0-4e qoder_sign dpapi_unprotect passes CRYPTPROTECT_UI_FORBIDDEN (0x01) and zeroes buffers",
              "ctypes.memset(out_blob.pbData, 0, out_blob.cbData)" in _sign_src
              and _sign_src.count("None, None, None, None, 0x01") >= 1
              and "None, None, None, None, 0," not in _sign_src)
    finally:
        if _orig_enc_env is not None:
            os.environ["QD_ENCRYPT_ACCOUNTS"] = _orig_enc_env

    # =========================================================================
    # P0-5: Prompt Cache keepalive pins original session_id under memory cache
    # =========================================================================
    print("[P0-5] assign_prefix_session honors _keepalive_session_id even with memory cache")
    _orig_sc = os.environ.get("QD_SESSION_CACHE")
    try:
        os.environ["QD_SESSION_CACHE"] = "memory"
        _body5 = {"messages": [{"role": "user", "content": "hello"}], "parameters": {"max_tokens": 1}}
        _ctx5 = {"_keepalive_session_id": "sid-orig-12345"}
        P.assign_prefix_session(_body5, _a1, "dfmodel", client_session_key="sid-orig-12345", usage_ctx=_ctx5)
        check("P0-5 keepalive preserves exact recorded upstream session_id under QD_SESSION_CACHE=memory",
              _body5["session_id"] == "sid-orig-12345"
              and _ctx5.get("upstream_session_id") == "sid-orig-12345"
              and _ctx5.get("session_affinity") == "keepalive-pinned",
              (_body5["session_id"], _ctx5))
    finally:
        if _orig_sc is None:
            os.environ.pop("QD_SESSION_CACHE", None)
        else:
            os.environ["QD_SESSION_CACHE"] = _orig_sc

    # =========================================================================
    # P0-6: run_batch_checkin returns failed_count & scheduler emits warning
    # =========================================================================
    print("[P0-6] run_batch_checkin failed_count & scheduler webhook severity")
    _t_ok = A.Account({"uid": "chk-ok", "realm": "cn", "accessToken": "t1"})
    _t_bad = A.Account({"uid": "chk-bad", "realm": "cn", "accessToken": "t2"})
    def _fake_checkin(acc, **kw):
        if acc.uid == "chk-ok":
            return {"ok": True, "uid": acc.uid, "nickname": "OK", "realm": "cn",
                    "state": "claimed", "earned_credit": 50, "detail": "ok", "logs": []}
        return {"ok": False, "uid": acc.uid, "nickname": "BAD", "realm": "cn",
                "state": "failed", "earned_credit": 0, "detail": "token expired", "logs": []}

    with mock.patch.object(TK, "run_checkin", side_effect=_fake_checkin):
        _batch = TK.run_batch_checkin([_t_ok, _t_bad], gap=0)
    check("P0-6a run_batch_checkin reports failed_count=1 and succeeded=1",
          _batch.get("failed_count") == 1 and _batch.get("failed") == 1 and _batch.get("succeeded") == 1,
          {k: _batch.get(k) for k in ("ok", "failed_count", "failed", "succeeded", "credit_added")})

    _sch_src = open(os.path.join(ROOT, "qoder_scheduler.py"), encoding="utf-8").read()
    check("P0-6b scheduler falls back to counting failed entries in res['results']",
          'not item.get("ok")' in _sch_src)

    # =========================================================================
    # P0-7: SystemUpdateCard polling refs, reconnect guard & lookup_failed banner
    # =========================================================================
    print("[P0-7] SystemUpdateCard stale closure, false-positive reconnect & lookup_failed checks")
    _card_src = open(
        os.path.join(ROOT, "web", "components", "common", "settings", "SystemUpdateCard.tsx"),
        encoding="utf-8",
    ).read()
    check("P0-7a SystemUpdateCard uses refs for recursive polling with zero eslint-disable",
          "eslint-disable" not in _card_src
          and "pollStatusRef.current()" in _card_src
          and "statusRef.current?.running" in _card_src)
    check("P0-7b SystemUpdateCard handles failed/rolled-back status on reconnect with notify.err",
          "nextStatus.ok === false || nextStatus.step === 'failed' || nextStatus.rolled_back" in _card_src
          and "notify.err(nextStatus.error || t('settings.sysUpdateStepFailed'))" in _card_src)
    check("P0-7c SystemUpdateCard clears running on reconnect timeout & shows lookup_failed banner",
          "running: false, restarting: false" in _card_src
          and "blockedRaw.includes('lookup_failed')" in _card_src)

    # =========================================================================
    # P0-8: Hot-update anti-wedge sync, obsolete file cleanup & C# status order
    # =========================================================================
    print("[P0-8] Hot-update anti-wedge, tarball obsolete cleanup & installer fixes")
    _upd_dir = os.path.join(TMP, "upd_app")
    os.makedirs(os.path.join(_upd_dir, "logs"), exist_ok=True)
    _status_file = os.path.join(_upd_dir, "logs", "update-status.json")
    UP.write_persisted_status(_status_file, {
        "ok": False, "running": False, "step": "failed", "mode": "windows_installer",
        "error": "disk full", "rolled_back": True, "finished_at": int(time.time()),
        "logs": ["Install failed: disk full"],
    })
    _px_stub = types.SimpleNamespace(
        VERSION="1.1.4",
        APP_ROOT=_upd_dir,
        ACCOUNTS_DIR=os.path.join(_upd_dir, "accounts"),
        USAGE_DIR=os.path.join(_upd_dir, "logs", "usage"),
        UPDATE_DISABLED=False,
        qoder_updater=UP,
        env_report=lambda: {"container": False},
    )
    with WB._UPDATE_JOB_LOCK:
        WB._UPDATE_JOB.update({
            "running": True, "ok": None, "step": "launching_installer",
            "mode": "windows_installer", "from_version": "1.1.4", "to_version": "1.1.5",
            "logs": [], "started_at": int(time.time()), "finished_at": None,
            "duration": None, "pid": 99999, "error": "", "restarting": True,
            "rolled_back": False, "touched": True,
        })
    _st_payload = WB._build_update_status_payload(_px_stub)
    check("P0-8a _build_update_status_payload reconciles persisted installer failure (no permanent 409 wedge)",
          _st_payload["running"] is False and _st_payload["ok"] is False
          and _st_payload["step"] == "failed" and _st_payload["error"] == "disk full"
          and WB._UPDATE_JOB["running"] is False,
          _st_payload)

    # Tarball apply_update removes obsolete qoder_*.py & stale web/out/* files
    _tar_app = os.path.join(TMP, "tar_app")
    os.makedirs(os.path.join(_tar_app, "web", "out", "agents"), exist_ok=True)
    open(os.path.join(_tar_app, "qoder_proxy.py"), "w", encoding="utf-8").write('VERSION = "1.1.4"\n')
    open(os.path.join(_tar_app, "qoder_obsolete.py"), "w", encoding="utf-8").write("# old\n")
    open(os.path.join(_tar_app, "web", "out", "index.html"), "w", encoding="utf-8").write("old")
    open(os.path.join(_tar_app, "web", "out", "agents", "index.html"), "w", encoding="utf-8").write("gone")

    _tar_path = os.path.join(TMP, "rel-1.1.5.tar.gz")
    with tarfile.open(_tar_path, "w:gz") as tf:
        for _rel, _body in (
            ("qoder2api-1.1.5/qoder_proxy.py", b'VERSION = "1.1.5"\n'),
            ("qoder2api-1.1.5/web/out/index.html", b"new"),
        ):
            _ti = tarfile.TarInfo(_rel)
            _ti.size = len(_body)
            tf.addfile(_ti, io.BytesIO(_body))

    _orig_unver = os.environ.get("QD_UPDATE_ALLOW_UNVERIFIED")
    try:
        os.environ["QD_UPDATE_ALLOW_UNVERIFIED"] = "1"
        def _fake_dl(_url, dst):
            shutil.copy2(_tar_path, dst)
            return dst

        with mock.patch.object(UP, "latest_release", return_value={
            "tag": "v1.1.5", "version": "1.1.5",
            "tarball": "https://github.com/winter-maple/qoder2api/archive/refs/tags/v1.1.5.tar.gz",
            "tarball_name": "v1.1.5.tar.gz",
            "checksums_url": "",
        }), mock.patch.object(UP, "_download", side_effect=_fake_dl), \
            mock.patch.object(UP, "verify_release_manifest", return_value=""):
            _res_up = UP.apply_update(_tar_app, tag="v1.1.5")
        check("P0-8b tarball apply_update removes obsolete qoder_*.py and stale web/out/* files",
              _res_up.get("ok") is True
              and not os.path.exists(os.path.join(_tar_app, "qoder_obsolete.py"))
              and not os.path.exists(os.path.join(_tar_app, "web", "out", "agents", "index.html"))
              and open(os.path.join(_tar_app, "web", "out", "index.html"), encoding="utf-8").read() == "new",
              _res_up)
    finally:
        if _orig_unver is None:
            os.environ.pop("QD_UPDATE_ALLOW_UNVERIFIED", None)
        else:
            os.environ["QD_UPDATE_ALLOW_UNVERIFIED"] = _orig_unver

    # Legacy POST /update/apply rejects windows_installer & does not restart on noop
    _px_src = open(os.path.join(ROOT, "qoder_proxy.py"), encoding="utf-8").read()
    check("P0-8c legacy POST /update/apply blocks windows_installer and skips restart on noop",
          'detect_install_mode(APP_ROOT) == "windows_installer"' in _px_src
          and 'if res.get("noop"):' in _px_src)

    # C# installer writes status before launching & prunes prior manifest obsolete files
    _cs_src = open(os.path.join(ROOT, "windows", "installer", "qoder2apiSetup.cs"), encoding="utf-8").read()
    _idx_write = _cs_src.find("WriteSilentStatus(opts.StatusFile, true, dir,")
    _idx_launch = _cs_src.find("if (opts.LaunchAfterInstall && File.Exists(exePath))")
    check("P0-8d qoder2apiSetup.cs writes terminal status BEFORE launching new exe, uses File.Replace, and prunes obsolete manifest files",
          _idx_write > 0 and _idx_launch > _idx_write
          and "File.Replace(tmp, full, null, true)" in _cs_src
          and "ReadPriorLooseManifestEntries" in _cs_src)

finally:
    shutil.rmtree(TMP, ignore_errors=True)

finish()
