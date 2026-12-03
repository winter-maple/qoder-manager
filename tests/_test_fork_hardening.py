"""Fork 综合优化测试套件：
1. Windows .bat 代理变量保留 + Claude Code 启动脚本契约
2. 本机 Qoder CLI 版本自动探测与对齐（QD_COSY_VERSION=auto）
3. 本机安装盐（machine_salt）与 QD_NO_MACHINE_SALT 兼容开关
4. 并发租约心跳续租、有上限软放行、全局滑动窗口自适应节流、签到稳定错峰
5. 上游 Keep-Alive 连接池复用、断连自愈与代理键隔离
6. 按账号独立代理与非法代理 fail-closed 拒选 + 密码脱敏
7. Windows DPAPI 本地凭证落盘加密与明文向后兼容
"""
import http.server
import io
import json
import os
import shutil
import socketserver
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _suite_head import *          # noqa: F401,F403

P, A = bootstrap()
declare_suite(__file__, [
    "start-qoder-proxy.bat",
    "start-claude-code-gateway.bat",
    "qoder_sign.py",
    "qoder_fingerprint.py",
    "qoder_settings.py",
    "qoder_traffic_guard.py",
    "qoder_http_pool.py",
    "qoder_accounts.py",
    "qoder_proxy.py",
])
import qoder_fingerprint as FP     # noqa: E402
import qoder_http_pool as HP       # noqa: E402
import qoder_settings as ST        # noqa: E402
import qoder_sign as S             # noqa: E402
import qoder_traffic_guard as TG   # noqa: E402

TMP = tempfile.mkdtemp(prefix="qd-fork-hardening-")

try:
    # ------------------------------------------------------------------
    # 1. 启动脚本检查
    # ------------------------------------------------------------------
    print("[1] 启动脚本与代理保留")
    _bat = io.open(os.path.join(ROOT, "start-qoder-proxy.bat"), encoding="ascii").read()
    check("start-qoder-proxy.bat 保存并恢复大写代理变量",
          "$saved = @{}" in _bat and "SetEnvironmentVariable($k, $saved[$k], 'Process')" in _bat)
    _cc_bat_path = os.path.join(ROOT, "start-claude-code-gateway.bat")
    check("start-claude-code-gateway.bat 存在且纯 ASCII", os.path.isfile(_cc_bat_path))
    _cc_bat = io.open(_cc_bat_path, encoding="ascii").read()
    check("Claude Code 启动脚本开启四大推荐保护",
          "QD_IDENTITY_GUARD=1" in _cc_bat
          and "QD_TRAFFIC_GUARD=on" in _cc_bat
          and "QD_STRUCTURED_TOOL_HISTORY_REALMS=cn,intl" in _cc_bat
          and "QD_COSY_VERSION=auto" in _cc_bat)
    check("Claude Code 启动脚本委托 start-qoder-proxy.bat",
          'call "%~dp0start-qoder-proxy.bat"' in _cc_bat)

    # ------------------------------------------------------------------
    # 2. 本机 CLI 版本自动探测与对齐
    # ------------------------------------------------------------------
    print("[2] 本机 Qoder CLI 版本探测")
    _cli_a = os.path.join(TMP, "cli_a")
    _cli_b = os.path.join(TMP, "cli_b")
    _cli_old = os.path.join(TMP, "cli_old")
    os.makedirs(_cli_a)
    os.makedirs(_cli_b)
    os.makedirs(_cli_old)
    io.open(os.path.join(_cli_a, "version.txt"), "w", encoding="utf-8").write("1.1.104\n")
    io.open(os.path.join(_cli_b, "package.json"), "w", encoding="utf-8").write(
        json.dumps({"name": "@qoder-ai/qodercli", "version": "1.1.90"}))
    io.open(os.path.join(_cli_old, "version.txt"), "w", encoding="utf-8").write("1.0.10\n")

    check("取多个本地安装中的最高合法版本",
          S.detect_local_cli_version([_cli_old, _cli_b, _cli_a]) == "1.1.104")
    check("低于内置默认版本被忽略",
          S.detect_local_cli_version([_cli_old]) is None)
    check("QD_COSY_VERSION 显式值优先于 auto",
          S.resolve_cosy_version("1.2.3", auto_env="1", search_roots=[_cli_a]) == ("1.2.3", "env"))
    check("QD_COSY_VERSION=auto 对齐本机 CLI",
          S.resolve_cosy_version("auto", search_roots=[_cli_a]) == ("1.1.104", "local_cli"))
    check("未设置环境变量时保持默认基线",
          S.resolve_cosy_version("", auto_env="", search_roots=[_cli_a]) == (S.DEFAULT_COSY_VERSION, "default"))

    # ------------------------------------------------------------------
    # 3. 本机指纹安装盐 machine_salt
    # ------------------------------------------------------------------
    print("[3] 指纹本机安装盐 machine_salt")
    _salt_dir = os.path.join(TMP, "salt_acc")
    os.makedirs(_salt_dir)
    _orig_salt = FP.get_install_salt()
    _orig_no_salt = os.environ.get("QD_NO_MACHINE_SALT")
    os.environ.pop("QD_NO_MACHINE_SALT", None)
    try:
        FP.set_install_salt("")
        base_mid = FP.derive_id("uid-salt-1", "machine")
        base_tok = FP.derive_machine_token("uid-salt-1")
        base_host = S._machine_hostname("uid-salt-1")

        s1 = ST.ensure_machine_salt(_salt_dir)
        s2 = ST.ensure_machine_salt(_salt_dir)
        check("ensure_machine_salt 幂等且为 32 位 hex", len(s1) == 32 and s1 == s2, s1)

        FP.set_install_salt(s1)
        salted_mid = FP.derive_id("uid-salt-1", "machine")
        salted_tok = FP.derive_machine_token("uid-salt-1")
        salted_host = S._machine_hostname("uid-salt-1")
        check("启用本机盐后 machineId / machineToken / hostname 均与无盐基准隔离",
              salted_mid != base_mid and salted_tok != base_tok and salted_host != base_host)
        check("同一本机盐下派生保持稳定幂等",
              FP.derive_id("uid-salt-1", "machine") == salted_mid)

        os.environ["QD_NO_MACHINE_SALT"] = "1"
        check("QD_NO_MACHINE_SALT=1 立刻回退无盐基准逐字节一致",
              FP.derive_id("uid-salt-1", "machine") == base_mid
              and FP.derive_machine_token("uid-salt-1") == base_tok
              and S._machine_hostname("uid-salt-1") == base_host)
    finally:
        if _orig_no_salt is None:
            os.environ.pop("QD_NO_MACHINE_SALT", None)
        else:
            os.environ["QD_NO_MACHINE_SALT"] = _orig_no_salt
        FP.set_install_salt(_orig_salt)

    # ------------------------------------------------------------------
    # 4. 并发租约心跳 + 有上限软放行 + 自适应节流 + 签到稳定错峰
    # ------------------------------------------------------------------
    print("[4] 并发租约、自适应节流与签到错峰")

    class _FakeAcc(object):
        def __init__(self):
            self.uid = "uid-guard-test"
            self._team_lock = threading.RLock()
            self.team_leases = {}
            self.team_soft_leases = {}
            self.team_last_start = 0.0

    _fa = _FakeAcc()
    lid1, soft1 = TG.acquire_lease(_fa, base_limit=1, base_gap=0.0, wait_secs=0.0, soft_mult=2)
    check("首个请求拿到主租约", bool(lid1) and not soft1)

    # 模拟时间推移，touch_lease 刷新心跳保活
    _fa.team_leases[lid1] = time.time() - 590.0
    check("touch_lease 成功刷新活跃租约时间戳", TG.touch_lease(_fa, lid1))
    check("刷新后的时间戳接近当前时间", time.time() - _fa.team_leases[lid1] < 5.0)

    # 第二个并发在 wait=0 下进入有上限软放行（1/2 -> 2/2）
    lid2, soft2 = TG.acquire_lease(_fa, base_limit=1, base_gap=0.0, wait_secs=0.0, soft_mult=2)
    check("超时后允许进入软放行配额", bool(lid2) and soft2)

    # 第三个并发触及硬上限 2/2 -> 必须拒绝抛 TrafficGuardRejected
    _rejected = False
    try:
        TG.acquire_lease(_fa, base_limit=1, base_gap=0.0, wait_secs=0.0, soft_mult=2)
    except TG.TrafficGuardRejected as exc:
        _rejected = exc.retry_after >= 1
    check("软放行上限满后硬拒流（TrafficGuardRejected）", _rejected)

    TG.release_lease(_fa, lid1)
    TG.release_lease(_fa, lid2)
    check("释放后主/软租约均归零", len(_fa.team_leases) == 0 and len(_fa.team_soft_leases) == 0)

    # 自适应节流（可控虚拟时钟）
    _clk = [1000.0]
    _thr = TG.AdaptiveThrottle(window_sec=60, hold_ms=1500, clock=lambda: _clk[0])
    check("初始档位为 normal", _thr.level() == TG.THROTTLE_NORMAL)
    check("normal 不收紧基础并发/间隔", _thr.effective_limits(4, 0.4) == (4, 0.4))
    for _ in range(3):
        _thr.note_request()
        _thr.note_queue()
    check("连续 3 次排队触发 tight 降档", _thr.level() == TG.THROTTLE_TIGHT)
    check("tight 只紧不松（并发减半、间隔拉到 hold_sec）",
          _thr.effective_limits(4, 0.4) == (2, 1.5))
    for _ in range(3):
        _thr.note_request()
        _thr.note_rate()
    check("连续 429 触发 strict 最严档位", _thr.level() == TG.THROTTLE_STRICT)
    check("strict 并发收紧到 1、间隔 3.0s", _thr.effective_limits(4, 0.4) == (1, 3.0))
    # 推进时间 2 个干净窗口 -> 逐级恢复（strict -> tight，不一步跳回 normal）
    _clk[0] += 130.0
    _thr.note_request()
    _thr.note_success()
    check("2 个干净窗口后逐级恢复一级（strict -> tight）", _thr.level() == TG.THROTTLE_TIGHT)
    _clk[0] += 130.0
    _thr.note_request()
    _thr.note_success()
    check("再过 2 个干净窗口恢复到 normal", _thr.level() == TG.THROTTLE_NORMAL)

    # 签到稳定错峰
    o1 = TG.checkin_stagger_offset("acct-alpha", 60)
    o1b = TG.checkin_stagger_offset("acct-alpha", 60)
    o2 = TG.checkin_stagger_offset("acct-beta", 60)
    check("签到错峰对同一账号跨天幂等且落在 [0, 60]", o1 == o1b and 0.0 <= o1 <= 60.0)
    check("不同账号分配不同错峰偏移", o1 != o2, (o1, o2))

    # ------------------------------------------------------------------
    # 5. 上游 Keep-Alive HTTP 连接池
    # ------------------------------------------------------------------
    print("[5] 上游 Keep-Alive 连接池")
    _conn_count = [0]
    _drop_next = [False]

    class _KeepAliveServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
        daemon_threads = True

    class _KAH(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def setup(self):
            _conn_count[0] += 1
            super().setup()

        def do_POST(self):
            cl = int(self.headers.get("Content-Length") or 0)
            if cl:
                self.rfile.read(cl)
            if _drop_next[0]:
                _drop_next[0] = False
                self.close_connection = True
                self.connection.close()
                return
            if self.path == "/err429":
                body = b'{"error":"throttled"}'
                self.send_response(429)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            body = b'data:{"statusCodeValue":200,"body":"ok"}\n'
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    _srv = _KeepAliveServer(("127.0.0.1", 0), _KAH)
    threading.Thread(target=_srv.serve_forever, daemon=True).start()
    _port = _srv.server_address[1]
    _pool = HP.UpstreamHTTPPool(max_idle_per_key=4, idle_ttl=30.0)
    try:
        req1 = urllib.request.Request("http://127.0.0.1:%d/chat" % _port, data=b"a", method="POST")
        with _pool.open_request(req1, timeout=5, proxy_map={}) as r1:
            lines1 = list(r1)
        req2 = urllib.request.Request("http://127.0.0.1:%d/chat" % _port, data=b"b", method="POST")
        with _pool.open_request(req2, timeout=5, proxy_map={}) as r2:
            lines2 = list(r2)
        st = _pool.status()
        check("连续两次流式请求复用同一底层 TCP 连接",
              len(lines1) == 1 and len(lines2) == 1 and _conn_count[0] == 1 and st["hits"] == 1,
              (_conn_count[0], st))

        # HTTP 429 正确转成 urllib.error.HTTPError 且归还连接
        req_err = urllib.request.Request("http://127.0.0.1:%d/err429" % _port, data=b"e", method="POST")
        _got_429 = None
        try:
            _pool.open_request(req_err, timeout=5, proxy_map={})
        except urllib.error.HTTPError as exc:
            _got_429 = (exc.code, exc.read())
        check("HTTP >= 400 抛出标准 HTTPError 并保留响应体",
              _got_429 == (429, b'{"error":"throttled"}'), _got_429)

        # 陈旧连接断开 -> 自动丢弃并透明重试一次成功
        _drop_next[0] = True
        req3 = urllib.request.Request("http://127.0.0.1:%d/chat" % _port, data=b"c", method="POST")
        with _pool.open_request(req3, timeout=5, proxy_map={}) as r3:
            lines3 = list(r3)
        st2 = _pool.status()
        check("复用连接被对端断开时透明重建一次并成功",
              len(lines3) == 1 and st2["stale_retries"] >= 1, st2)
    finally:
        _pool.clear()
        _srv.shutdown()

    # ------------------------------------------------------------------
    # 6. 按账号独立代理 + fail-closed 校验 + 密码脱敏
    # ------------------------------------------------------------------
    print("[6] 按账号独立代理与 fail-closed")
    check("合法 http 代理通过", A.validate_proxy_url("http://127.0.0.1:7890")[1] == "")
    check("direct 模式通过", A.validate_proxy_url("direct") == ("direct", ""))
    check("不支持的 socks5 拒绝", bool(A.validate_proxy_url("socks5://127.0.0.1:1080")[1]))
    check("缺主机代理拒绝", bool(A.validate_proxy_url("http://:7890")[1]))
    check("脱敏隐藏代理认证信息与路径",
          A.sanitize_proxy_url("http://alice:supersecret@127.0.0.1:7890/p?x=1")
          == "http://***@127.0.0.1:7890")

    _bad_acc = A.Account({
        "uid": "uid-bad-proxy", "realm": "intl",
        "accessToken": "dt-valid", "proxyUrl": "socks5://127.0.0.1:1080",
    })
    check("非法代理账号标记 proxy_error 且 fail-closed 不可用",
          bool(_bad_acc.proxy_error)
          and not _bad_acc.ready()
          and not _bad_acc.inference_eligible()
          and not _bad_acc.checkin_eligible())
    _fc_raised = False
    try:
        _bad_acc.effective_proxy_map()
    except ValueError:
        _fc_raised = True
    check("非法代理账号 effective_proxy_map 抛错（绝不静默直连）", _fc_raised)

    _orig_https_proxy = os.environ.get("HTTPS_PROXY")
    os.environ["HTTPS_PROXY"] = "http://127.0.0.1:9999"
    try:
        _direct_acc = A.Account({
            "uid": "uid-direct", "realm": "intl",
            "accessToken": "dt-valid", "proxyUrl": "direct",
        })
        _custom_acc = A.Account({
            "uid": "uid-custom", "realm": "intl",
            "accessToken": "dt-valid", "proxyUrl": "http://127.0.0.1:7890",
        })
        check("proxyUrl=direct 绕过全局环境变量代理", _direct_acc.effective_proxy_map() == {})
        check("账号级代理优先于全局环境变量",
              _custom_acc.effective_proxy_map() == {
                  "http": "http://127.0.0.1:7890",
                  "https": "http://127.0.0.1:7890",
              })
    finally:
        if _orig_https_proxy is None:
            os.environ.pop("HTTPS_PROXY", None)
        else:
            os.environ["HTTPS_PROXY"] = _orig_https_proxy

    # ------------------------------------------------------------------
    # 7. Windows DPAPI 本地凭证落盘加密
    # ------------------------------------------------------------------
    print("[7] Windows DPAPI 凭证落盘加密")
    check("unprotect_secret_str 对普通明文原样兼容",
          S.unprotect_secret_str("dt-plain-token") == "dt-plain-token")
    if os.name == "nt":
        _enc_tok = S.protect_secret_str("dt-secret-token-123")
        check("DPAPI 加密输出带 dpapi:v1: 前缀且不含明文",
              _enc_tok.startswith(S.DPAPI_SECRET_PREFIX) and "dt-secret-token-123" not in _enc_tok)
        check("DPAPI 加密幂等（重复加密不套娃）", S.protect_secret_str(_enc_tok) == _enc_tok)
        check("DPAPI 解密还原原文", S.unprotect_secret_str(_enc_tok) == "dt-secret-token-123")

        _enc_dir = os.path.join(TMP, "dpapi_acc")
        os.makedirs(_enc_dir)
        _ea = A.Account({
            "uid": "uid-dpapi-1", "realm": "intl",
            "accessToken": "dt-top-secret",
            "refreshToken": "drt-top-secret",
            "personalToken": "pt-top-secret",
        })
        _saved = _ea.save(_enc_dir, encrypt=True)
        _raw_file = io.open(_saved, encoding="utf-8").read()
        check("加密落盘文件不含任何明文 Token",
              "dt-top-secret" not in _raw_file
              and "drt-top-secret" not in _raw_file
              and "pt-top-secret" not in _raw_file
              and S.DPAPI_SECRET_PREFIX in _raw_file)
        _reloaded_pool = A.AccountPool(_enc_dir)
        _reloaded_pool.load()
        _ra = _reloaded_pool.get("uid-dpapi-1")
        check("AccountPool.load 透明解密还原全部 Token",
              _ra is not None
              and _ra.access_token == "dt-top-secret"
              and _ra.refresh_token == "drt-top-secret"
              and _ra.personal_token == "pt-top-secret")

        _dec_cnt = A.decrypt_accounts_in_dir(_enc_dir)
        _plain_file = io.open(_saved, encoding="utf-8").read()
        check("decrypt_accounts_in_dir 还原为明文便于迁移",
              _dec_cnt == 1 and "dt-top-secret" in _plain_file)
        _enc_cnt = A.encrypt_accounts_in_dir(_enc_dir)
        _enc_file2 = io.open(_saved, encoding="utf-8").read()
        check("encrypt_accounts_in_dir 原地加密成功",
              _enc_cnt == 1 and "dt-top-secret" not in _enc_file2 and S.DPAPI_SECRET_PREFIX in _enc_file2)
    else:
        print("  [SKIP] 非 Windows 平台跳过实时 DPAPI 往返测试")

finally:
    shutil.rmtree(TMP, ignore_errors=True)

finish()
