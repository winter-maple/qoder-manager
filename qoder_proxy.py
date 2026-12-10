#!/usr/bin/env python3
"""Qoder -> OpenAI-compatible reverse proxy (CN + Intl dual realm).

把 Qoder 国内版 (qoder.com.cn) 与国际版 (qoder.com) 的原生服务封装为标准
OpenAI 兼容接口。上游链路：

    客户端 OpenAI 请求
      -> build_qoder_body()      (官方 baseprompt 模板 + 会话压平)
      -> qoder_encode()          (Qoder 自定义 Base64 变体)
      -> COSY 签名               (RSA 包裹 AES 会话密钥 + MD5 请求签名)
      -> POST {gateway}/algo/api/v2/service/pro/sse/agent_chat_generation
      -> SSE 信封解包            ({"headers","body","statusCodeValue"} 嵌套帧)
      -> 标准 OpenAI SSE / chat.completion 回给客户端

暴露：
    GET  /v1/models
    POST /v1/chat/completions     (stream=true / false)
    POST /v1/responses            (Responses API 双向转换)
    GET  /health
    以及看板全套管理接口 (accounts / usage / tasks / scheduler / settings / logs)

核心链路仅使用 Python 标准库；可选 Pillow 提供图片预处理（官方镜像内置）。

    python qoder_proxy.py                    # bind 127.0.0.1:8790
    python qoder_proxy.py --port 9000
    python qoder_proxy.py --api-key sk-local  # require a bearer token
"""
import argparse
import getpass
import copy
import atexit
import hashlib
from collections import deque, OrderedDict
import re
import json
import os
MAX_PAYLOAD_BYTES = int(os.environ.get("QD_MAX_PAYLOAD_BYTES", 50 * 1024 * 1024))  # 50MB limit
import ipaddress
import socket
import signal
import ssl
import sys
# Prevent __main__ double-import split-brain when launched via `python qoder_proxy.py`
# (otherwise `import qoder_proxy` in submodules loads a duplicate module with its own
# LOG_BUFFER / _usage / _ACTIVE_SERVER).
if __name__ == "__main__":
    sys.modules.setdefault("qoder_proxy", sys.modules[__name__])
import tempfile
import threading
import fnmatch
import time
import urllib.error
import urllib.parse
import urllib.request
import random
import uuid

import qoder_accounts
import qoder_activity
import qoder_anthropic
import qoder_anthropic_web

# issue #116：把宿主日志注入 anthropic 模块（它自己只 import 标准库）
import qoder_catalog
import qoder_fingerprint
import qoder_http_pool
import qoder_keepalive
import qoder_images
import qoder_cache
import qoder_identity_guard
import qoder_routing
import qoder_admin
import qoder_logpaths
import qoder_net_policy
import qoder_pricing
import qoder_settings
import qoder_session_cache
import qoder_sign
import qoder_traffic_guard
import qoder_updater
import qoder_webhooks
import qoder_webtools
import qoder_web_response
import qoder_wb_compat
from qoder_sign import qoder_encode, SESSIONS
from qoder_accounts import (get_realm_config, gateway_candidates,
                            local_vm_status)
from pathlib import Path

_ORIG_URLOPEN = urllib.request.urlopen

VERSION = "1.1.14"

CURRENT_REALM = os.environ.get("QD_PROXY_DEFAULT_REALM", "cn")


def _model_entry_names(item):
    """Extract canonical names (id / upstream_key / bare aliases) from a model_entry dict."""
    if not isinstance(item, dict):
        return []
    names = []
    seen = set()
    raw_list = [item.get("id"), item.get("upstream_key")]
    for alias in (item.get("aliases") or ()):
        s_alias = str(alias or "").strip()
        if s_alias and " (" not in s_alias:
            raw_list.append(s_alias)
    for raw in raw_list:
        s = str(raw or "").strip()
        low = s.lower()
        if s and low not in seen:
            seen.add(low)
            names.append(s)
    return names


def _model_names_for_gate(model, realm=None, *, include_raw_on_resolve=True):
    """Expand a requested model string to canonical catalog names (no network I/O).

    When ``include_raw_on_resolve`` is False (used by allowlists), a request
    that resolves to a known upstream key is authorized strictly by that key's
    canonical catalog names and aliases — never by an attacker-chosen prefix
    such as ``qwen/deepseek-v4-pro``.
    """
    raw = str(model or "").strip()
    if not raw:
        return []
    try:
        key = resolve_model_key(raw, realm=realm)
    except Exception:
        key = ""
    is_known = bool(key and (qoder_catalog.is_known_upstream_key(key, realm)
                             or qoder_catalog.is_known_upstream_key(key)))
    names = []
    seen = set()
    if include_raw_on_resolve or not is_known:
        names.append(raw)
        seen.add(raw.lower())
    if is_known:
        key_s = str(key).strip()
        key_low = key_s.lower()
        if key_low and key_low not in seen:
            seen.add(key_low)
            names.append(key_s)
        try:
            meta = catalog_meta_for(key, realm=realm)
        except Exception:
            meta = {}
        for field in ("id", "name", "display_name"):
            val = str((meta or {}).get(field) or "").strip()
            if val and val.lower() not in seen:
                seen.add(val.lower())
                names.append(val)
        for ak, av in qoder_catalog.MODEL_ALIASES.items():
            if av == key:
                ak_s = str(ak or "").strip()
                if ak_s and ak_s.lower() not in seen:
                    seen.add(ak_s.lower())
                    names.append(ak_s)
    return names


def is_model_banned(model, realm=None):
    """P1-4：True = 该模型在本机被全局封禁，不送去上游。

    配置源：settings 的 banned_models（fnmatch pattern 列表，默认空 = 不封禁）。
    读配置失败一律 fail-open（不误封）。同时覆盖显示名 / 上游 key / 别名，避免换别名绕过。
    """
    name = str(model or "").strip().lower()
    if not name:
        return False
    try:
        patterns = qoder_settings.banned_models(ACCOUNTS_DIR)
    except Exception:
        return False
    if not patterns:
        return False
    cands = _model_names_for_gate(model, realm=realm)
    return any(fnmatch.fnmatchcase(c.lower(), p) for c in cands for p in patterns)


def banned_model_message(model):
    """封禁模型的本机拒绝文案（完全不碰上游）。"""
    return ("模型 %s 已被本机网关封禁（settings 的 banned_models 配置）。"
            "如需使用，请在设置页或 settings.json 里调整 banned_models。"
            % model)


def key_model_message(entry, model):
    """每 Key 模型限制的拒绝文案（与全局封禁同风格）。"""
    name = (entry or {}).get("name") or "未命名"
    allowed = "、".join((entry or {}).get("models") or []) or "-"
    asked = str(model or "").strip() or "(未指定模型)"
    return ("API Key「%s」的模型限制不允许 %s。该 Key 目前允许：%s。"
            "请在设置页修改该 Key 的模型限制，或改用允许该模型的 Key。"
            % (name, asked, allowed))


_FAKEIP_NETS = qoder_net_policy.FAKEIP_NETS
_FAKEIP_V4_TRANSLATED = qoder_net_policy.FAKEIP_V4_TRANSLATED
_is_fake_ip = qoder_net_policy.is_fake_ip
_host_boundary_violation = qoder_net_policy.host_boundary_violation


_ORIG_GETADDRINFO = socket.getaddrinfo
_OFFICIAL_QODER_HOSTS = frozenset({
    "api.qoder.sh",
    "api1.qoder.sh",
    "api2.qoder.sh",
    "api3.qoder.sh",
    "openapi.qoder.sh",
    "gateway.qoder.com.cn",
    "openapi.qoder.com.cn",
})
_DNS_PUBLIC_CACHE = {}
_DNS_PUBLIC_CACHE_LOCK = threading.Lock()
_DNS_PUBLIC_CACHE_TTL = 60.0
_DNS_INFLIGHT = {}        # (host, port, resolver_id) -> {"event": Event, "infos": None, "err": None}
_DNS_INFLIGHT_LOCK = threading.Lock()
_DNS_RESOLVE_TIMEOUT_LOCAL = threading.local()
try:
    _HOST_DNS_TIMEOUT = max(0.0, float(os.environ.get("QD_HOST_DNS_TIMEOUT") or 2.0))
except (TypeError, ValueError):
    _HOST_DNS_TIMEOUT = 2.0


class _dns_resolve_timeout:
    """线程局部 DNS 校验超时上下文（仅在存在备用候选主机时缩短阻塞上限）。"""

    def __init__(self, timeout):
        self._timeout = timeout
        self._prev = None

    def __enter__(self):
        self._prev = getattr(_DNS_RESOLVE_TIMEOUT_LOCAL, "timeout", None)
        _DNS_RESOLVE_TIMEOUT_LOCAL.timeout = self._timeout
        return self

    def __exit__(self, exc_type, exc, tb):
        _DNS_RESOLVE_TIMEOUT_LOCAL.timeout = self._prev
        return False


def _invalidate_dns_public_cache(host_origin):
    """清除指定主机的公网 DNS 正向校验缓存，避免故障后的恢复探测命中陈旧缓存。"""
    parsed = urllib.parse.urlsplit(str(host_origin or ""))
    host = (parsed.hostname or "").strip().strip("[]").lower()
    if not host:
        return
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    with _DNS_PUBLIC_CACHE_LOCK:
        _DNS_PUBLIC_CACHE.pop((host, port), None)


def _resolve_host_addrs(host, port, timeout=None):
    """解析主机地址；提供正 timeout 时在去重守护线程中限时等待，避免 OS getaddrinfo 长时间卡死热路径。"""
    eff_timeout = getattr(_DNS_RESOLVE_TIMEOUT_LOCAL, "timeout", None) if timeout is None else timeout
    resolver = socket.getaddrinfo
    if eff_timeout is None or eff_timeout <= 0.0:
        return resolver(host, port, type=socket.SOCK_STREAM)
    key = (host, port, id(resolver))
    spawn = False
    with _DNS_INFLIGHT_LOCK:
        slot = _DNS_INFLIGHT.get(key)
        if slot is None:
            slot = {"event": threading.Event(), "infos": None, "err": None}
            _DNS_INFLIGHT[key] = slot
            spawn = True
    if spawn:
        def _worker():
            try:
                slot["infos"] = resolver(host, port, type=socket.SOCK_STREAM)
            except Exception as exc:
                slot["err"] = exc
            finally:
                with _DNS_INFLIGHT_LOCK:
                    if _DNS_INFLIGHT.get(key) is slot:
                        _DNS_INFLIGHT.pop(key, None)
                slot["event"].set()
        try:
            threading.Thread(target=_worker, name="qd-dns-resolve", daemon=True).start()
        except Exception:
            try:
                slot["infos"] = resolver(host, port, type=socket.SOCK_STREAM)
                return slot["infos"]
            except Exception as exc:
                slot["err"] = exc
                raise
            finally:
                with _DNS_INFLIGHT_LOCK:
                    if _DNS_INFLIGHT.get(key) is slot:
                        _DNS_INFLIGHT.pop(key, None)
                slot["event"].set()
    if not slot["event"].wait(float(eff_timeout)):
        raise socket.gaierror(
            getattr(socket, "EAI_AGAIN", 11002),
            "DNS lookup timed out after %.2fs" % float(eff_timeout),
        )
    if slot["err"] is not None:
        raise slot["err"]
    if slot["infos"] is None:
        raise socket.gaierror(getattr(socket, "EAI_AGAIN", 11002), "DNS lookup failed")
    return slot["infos"]


def validate_public_http_url(url, allow_local=False):
    """SSRF 防护：仅允许 http/https，且 host 不得指向本机/私有/保留网段。

    与 qoder_accounts.validate_public_http_url 同逻辑、独立实现防同错：
    本文件的 urlopen 调用点必须经过本文件的边界校验（签名链路上的 URL
    在 sess.headers() 之后再校验一次，确保进入 Request 的字符串是洁净的）。
    allow_local 仅供显式面向本机网关的开发/验证脚本使用。
    """
    parsed = urllib.parse.urlsplit(str(url or ""))
    if parsed.scheme not in ("http", "https"):
        raise ValueError("only http/https URLs are allowed")
    host = (parsed.hostname or "").strip().strip("[]").lower()
    if not host:
        raise ValueError("URL host is required")
    # 企业 VPC 专属域通常解析到公司内网；只放行 QD_CN_VPC_ENDPOINT
    # 推导出的固定主机，普通公网 URL 的校验逻辑保持不变。
    if qoder_accounts.is_configured_vpc_host(host):
        return url
    if host == "localhost" or host.endswith(".localhost") or host.endswith(".local"):
        if not allow_local:
            raise ValueError("requests to localhost are not allowed")
        return url
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    if literal is not None:
        if _host_boundary_violation(literal, allow_local):
            raise ValueError(
                "requests to private/reserved address %s are not allowed" % literal)
        return url
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    use_cache = (not allow_local and host in _OFFICIAL_QODER_HOSTS
                 and socket.getaddrinfo is _ORIG_GETADDRINFO)
    if use_cache:
        with _DNS_PUBLIC_CACHE_LOCK:
            exp_ts = _DNS_PUBLIC_CACHE.get((host, port), 0.0)
        if exp_ts > time.monotonic():
            return url
    try:
        infos = _resolve_host_addrs(host, port)
    except socket.gaierror as exc:
        raise ValueError("cannot resolve URL host %r: %s" % (host, exc)) from exc
    addrs = []
    for info in infos:
        addr = str(info[4][0]).strip("[]")
        try:
            addrs.append(ipaddress.ip_address(addr))
        except ValueError:
            raise ValueError("URL host resolved to a non-IP address: %r" % addr)
    if addrs and all(_is_fake_ip(ip) for ip in addrs):
        if use_cache:
            with _DNS_PUBLIC_CACHE_LOCK:
                _DNS_PUBLIC_CACHE[(host, port)] = time.monotonic() + _DNS_PUBLIC_CACHE_TTL
        return url  # fake-IP DNS：真实 IP 不可见，名称级校验已通过
    for ip in addrs:
        if _host_boundary_violation(ip, allow_local):
            raise ValueError(
                "requests to private/reserved address %s are not allowed" % ip)
    if use_cache and addrs:
        with _DNS_PUBLIC_CACHE_LOCK:
            _DNS_PUBLIC_CACHE[(host, port)] = time.monotonic() + _DNS_PUBLIC_CACHE_TTL
    return url


_ORIG_VALIDATE_PUBLIC_URL = validate_public_http_url


# 双区自动路由（#26 步1/步2）：默认开启。**显式指定永远优先** —— 本开关只作用于
# 「用户没指定区域」时的兜底路径（?realm= / Key 绑定 / X-Realm 任一存在时都不会走到这里）。
AUTO_REALM_ENABLED = os.environ.get("QD_AUTO_REALM", "1").lower() not in (
    "0", "false", "no", "off")


def detect_model_realm(model_id):
    """模型 -> 出口区域（**纯数据判断，不查账号可用性**）。

    优先级：区域独占硬表 > 清单驱动自动路由（步1）> 全局开关。
    清单驱动只在「该模型只在一个区域存在」时换区；双区都有的模型维持当前区
    （判不出就不猜 —— 双区同名模型物理上无法靠名字区分，见评估 §2）。
    账号可用性不在这里判（那会污染 row_matches_realm 等纯统计路径），
    由 fallback_realm_by_accounts() 在选号前单独做（步2）。
    """
    owner = exclusive_realm(model_id)
    if owner:
        return owner
    if not model_id:
        return CURRENT_REALM
    if AUTO_REALM_ENABLED:
        realm, reason = qoder_catalog.auto_realm_for_model(model_id, CURRENT_REALM)
        if realm:
            log("auto realm switch: %s (model=%r, current=%s -> %s)"
                % (reason, model_id, CURRENT_REALM, realm), tag="realm")
            return realm
    return CURRENT_REALM


def auto_realm_reason(model, realm):
    """本次自动换区的**确定性**原因（给面板显示结论，不让它自己推断）。

      model_missing  当前区的官方清单里没有这个模型（独占表与清单驱动都归此类）
      no_account     模型本身在当前区有（或无法判断），是账号可用性把我们推过去的
    用同一份数据源复算（catalog 的 auto_realm_for_model），与 detect_model_realm
    同源，不做二次猜测。
    """
    try:
        hint, _why = qoder_catalog.auto_realm_for_model(model, CURRENT_REALM)
        if hint == realm:
            return "model_missing"
    except Exception:
        pass
    return "no_account"


def fallback_realm_by_accounts(realm, model):
    """步2：当前区**一个可用账号都没有**时回退另一区（判不出就维持现状）。

    只在未显式指定区域时被调用（open_upstream 内）。判据三段：
      当前区 count_ready > 0        -> 不动
      当前区 == 0 且 另一区 > 0     -> 换区（打日志）
      两区都是 0 / 异常 / 无池      -> 不动（交给既有错误路径，不猜）
    """
    if not AUTO_REALM_ENABLED or POOL is None:
        return realm
    if realm != CURRENT_REALM:
        # **模型归属优先于账号可用性**：realm 已被模型规则（独占表/清单驱动）推走，
        # 说明当前区根本没有这个模型；此时再按账号把请求换回去，只会打到
        # 「没有这个模型」的上游。停在目标区、由选号给出「无可用账号」的明确错误
        # 才是正确行为。
        return realm
    try:
        if POOL.count_ready(realm, model=model or None) > 0:
            return realm
        other = "intl" if realm == "cn" else "cn"
        if POOL.count_ready(other, model=model or None) > 0:
            log("auto realm switch (no ready account): realm %s has no usable "
                "account for %r -> %s" % (realm, model or "?", other), tag="realm")
            return other
    except Exception as exc:
        log("auto realm fallback skipped: %s" % exc, level="WARN")
    return realm


# 目前双区模型清单不同（源自官方 catalog 快照差集），独占表给区域特供模型。
INTL_EXCLUSIVE_PREFIXES = getattr(qoder_catalog, "INTL_EXCLUSIVE_PREFIXES", ())
CN_EXCLUSIVE_PREFIXES = getattr(qoder_catalog, "CN_EXCLUSIVE_PREFIXES", ())
INTL_EXCLUSIVE = getattr(qoder_catalog, "INTL_EXCLUSIVE", set())
CN_EXCLUSIVE = getattr(qoder_catalog, "CN_EXCLUSIVE", set())


def exclusive_realm(model_id):
    """"intl"/"cn" when only that exit serves the model, else "".

    先把人类可读别名解析成上游 key 再判独占（glm-5.2 -> gm51model 是国内独占）。
    """
    if not model_id:
        return ""
    m = str(model_id).lower()
    resolved = qoder_catalog.resolve_upstream_key(model_id).lower()
    for cand in (resolved, m):
        if cand in INTL_EXCLUSIVE or cand.startswith(INTL_EXCLUSIVE_PREFIXES):
            return "intl"
        if cand in CN_EXCLUSIVE or cand.startswith(CN_EXCLUSIVE_PREFIXES):
            return "cn"
    return ""


from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs


def install_console_close_handler(on_close=None):
    """Release the port when the console window is closed by the user.

    Windows does not kill child processes when a console window closes, so
    the proxy (started by the .bat as a child of cmd.exe) would survive and
    keep the port bound - the next launch then wrongly reports "another
    proxy is already running". Registering an event-driven handler for
    CTRL_CLOSE_EVENT is the reliable signal. Harmless without a console.
    """
    if os.name != "nt":
        return None
    try:
        import ctypes
        from ctypes import wintypes
        PHANDLER_ROUTINE = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.DWORD)
        CTRL_CLOSE_EVENT = 2
        CTRL_LOGOFF_EVENT = 5
        CTRL_SHUTDOWN_EVENT = 6

        def _handler(event):
            if event in (CTRL_CLOSE_EVENT, CTRL_LOGOFF_EVENT, CTRL_SHUTDOWN_EVENT):
                if on_close is not None:
                    try:
                        on_close()
                    except Exception:
                        pass
                try:
                    sys.stdout.flush()
                except Exception:
                    pass
                os._exit(0)
            return False

        handler = PHANDLER_ROUTINE(_handler)   # keep the callback referenced
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.SetConsoleCtrlHandler.argtypes = [PHANDLER_ROUTINE, wintypes.BOOL]
        kernel32.SetConsoleCtrlHandler.restype = wintypes.BOOL
        if not kernel32.SetConsoleCtrlHandler(handler, True):
            return None
        return handler
    except Exception:
        return None


# Launcher names differ per platform; the messages below are read by whoever
# is staring at the terminal, so point at the file that actually exists there.
IS_WINDOWS = os.name == "nt"
START_SCRIPT = "start-qoder-proxy.bat" if IS_WINDOWS \
    else "start-qoder-proxy.sh"
FIREWALL_SCRIPT = "allow-firewall.bat" if IS_WINDOWS else "allow-firewall.sh"


def port_owner_hint(port):
    """One-liner(s) the user can paste to see which process holds a port."""
    cmds = ["netstat -ano | findstr :%d" % port] if IS_WINDOWS else \
        ["ss -ltnp | grep :%d" % port,
         "lsof -iTCP:%d -sTCP:LISTEN" % port]
    return cmds


class _ExclusiveHTTPServer(ThreadingHTTPServer):
    """端口独占绑定（Windows 双开防护）。

    POSIX 的 SO_REUSEADDR 只允许复用 TIME_WAIT，重启瞬间不会误伤，保持开启；
    Windows 的 SO_REUSEADDR 连「正在被监听的端口」也允许抢绑 —— 升级重启时
    新旧两个实例都能 bind 成功，连接被静默分流，旧实例继续应答 /health，新版本
    永远不生效（1.9.7 实测：看板一直提示「有新版本」）。Windows 改用
    SO_EXCLUSIVEADDRUSE，抢绑直接 WSAEADDRINUSE。
    """
    allow_reuse_address = not IS_WINDOWS
    daemon_threads = True
    request_queue_size = 64

    if IS_WINDOWS:  # pragma: no cover - 平台分支
        def server_bind(self):
            self.socket.setsockopt(socket.SOL_SOCKET,
                                   socket.SO_EXCLUSIVEADDRUSE, 1)
            super().server_bind()


def _register_pid_file(pid_file):
    """Write current PID to pid_file and register an owner-checked cleanup.

    Returns the cleanup callable (or None on write error) so both atexit and
    Windows CTRL_CLOSE_EVENT only remove the file if this process still owns it.
    """
    owner_pid = str(os.getpid())
    try:
        parent = os.path.dirname(os.path.abspath(pid_file))
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(pid_file, "w", encoding="utf-8") as pf:
            pf.write(owner_pid)
    except Exception as exc:
        log("pid file write failed (%s): %s" % (pid_file, exc), level="WARN")
        return None

    def _drop_pid_file(path=pid_file, expected=owner_pid):
        try:
            with open(path, "r", encoding="utf-8") as pf:
                if pf.read().strip() != expected:
                    return
        except OSError:
            return
        try:
            os.remove(path)
        except OSError:
            pass

    atexit.register(_drop_pid_file)
    return _drop_pid_file


def serve_http_server(server):
    """Handle PID 1 SIGTERM without calling shutdown on the serving thread.

    SystemExit unwinds serve_forever into server_close and normal atexit cleanup.
    HTTPServer.shutdown() must not be used in this handler: it waits for the same
    thread's serve_forever loop and deadlocks. Repeated TERM during close is ignored.
    """
    previous = None
    previous_break = None
    installed = False
    installed_break = False
    stopping = False

    def terminate(signum, frame):
        nonlocal stopping
        if not stopping:
            stopping = True
            raise SystemExit(0)

    try:
        if threading.current_thread() is threading.main_thread():
            previous = signal.signal(signal.SIGTERM, terminate)
            installed = True
            if hasattr(signal, "SIGBREAK"):
                previous_break = signal.signal(signal.SIGBREAK, terminate)
                installed_break = True
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            log("bye")
    finally:
        stopping = True
        try:
            server.server_close()
        finally:
            if installed:
                signal.signal(signal.SIGTERM, previous)
            if installed_break:
                signal.signal(signal.SIGBREAK, previous_break)


CHAT_PATH = ("/algo/api/v2/service/pro/sse/agent_chat_generation"
             "?FetchKeys=llm_model_result&AgentId=agent_common&Encode=1")
MODELS_PATH = "/algo/api/v2/model/list?Encode=1"

# 官方 baseprompt 模板（与桌面端一致的请求体骨架）
BASEPROMPT_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                               "baseprompt.json")
try:
    with open(BASEPROMPT_PATH, encoding="utf-8") as _bp_fh:
        BASEPROMPT = json.load(_bp_fh)
except Exception:
    BASEPROMPT = {}

NOISE_KEYS = ("extra_fields", "refusal", "reasoning_content")

# DeepSeek 上游 model key（官方目录：dmodel=DeepSeek-V4-Pro / dfmodel=DeepSeek-Flash）。
# 这族模型的多轮一致性与 reasoning_content 强相关，见 is_deepseek_model。
DEEPSEEK_MODEL_KEYS = ("dmodel", "dfmodel")


class BodyTooLarge(Exception):
    """Raised when a request body exceeds the configured cap."""

    def __init__(self, length):
        super(BodyTooLarge, self).__init__(length)
        self.length = length


class BadJSON(Exception):
    """Raised when a request body is present but not a JSON object."""

# UpstreamStatus, _new_id, strip_data_prefix, RECOVERY_STATS and tool-call recovery
# helpers live in qoder_tool_recovery.py and are re-exported below for compatibility.
from qoder_tool_recovery import (  # noqa: E402,F401
    RECOVERY_STATS,
    UpstreamStatus,
    _new_id,
    strip_data_prefix,
    TAG_START,
    DSML_CALLS_RE,
    DSML_INVOKE_RE,
    DSML_PARAM_RE,
    parse_dsml_tool_calls,
    LEAK_MARKER,
    LEAK_MARKER_ALT,
    _LEAK_MARKER_RE,
    _MARKER_CORE,
    _MARKER_OPEN_RE,
    _MARKER_OPEN_CANON,
    _marker_key,
    _marker_prefix_ok,
    _last_marker_span,
    _normalize_leak_marker,
    _DSML_CLOSE_TAG_RE,
    _strip_dsml_close_tail,
    _dsml_tail_holdable,
    BAD_ARGS_NOTICE,
    BAD_ARGS_ERROR_DETAIL,
    _LEAK_WARN_LOCK,
    _LEAK_WARN_STATE,
    _LEAK_WARN_INTERVAL,
    _log_unrecovered_leak,
    EMPTY_ECHO_ERROR_DETAIL,
    _echo_names_declared,
    _marker_only_echo,
    _leak_residue_present,
    _LEAK_STRUCT_RE,
    _LEAK_TAG_RE,
    _DSML_TOKEN_RE,
    _dsml_residue_present,
    _FENCE_RE,
    _outside_fences,
    _residue_text_only,
    _leak_garbage_only,
    _echo_names_all_undeclared,
    InvalidToolArguments,
    EmptyToolEcho,
    _JSON_FENCE,
    _strip_json_fence,
    _echo_with_bad_args,
    TOOL_RESULT_MARKER,
    TOOL_RESULT_CLOSE,
    _MARKER_HOLD_WINDOW,
    _HOLD_MAX_CHARS,
    _HOLD_MAX_FRAMES,
    _ECHO_LOOSE_RE,
    _repair_json_quotes,
    _repair_args_json,
    _salvage_echo_array,
    TOOL_CALL_OPEN,
    _CALL_TAG_OPEN_RE,
    _CALL_TAG_OPEN_ATTR_RE,
    _CALL_TAG_CLOSE_RE,
    _CALL_TAG_ATTR_NAME_RE,
    _CALL_TAG_NAME_RE,
    _CALL_TAG_LEAD_RE,
    _escape_unescaped_quotes,
    _loads_lenient,
    _make_tool_call,
    _parse_one_call_tag,
    parse_tool_call_tags,
    parse_leaked_tool_calls,
    _leak_body_offset,
    _leak_prefix_hold,
    _tool_names_from_payload,
    _json_array_prefix_ok,
    _find_marker_split,
    _marker_starts_at,
    _tool_tag_candidate,
    _still_leak_candidate,
    _leaked_partial_droppable,
    _tool_echo_head,
    _tool_echo_droppable,
    _tool_echo_prefix_hold,
    _echo_hold_candidate,
    _carry_delta,
    _content_chunk,
    _leak_chunk_frame,
    _frame_without_content,
    _sse_normalize_tool_call_indices,
    _sse_fill_tool_call_ids,
    _recover_leaked_tool_calls_inner,
    _dsml_tail_hold,
    _chunk_with_content,
    _sse_recover_dsml,
    _sse_guard_truncated_tool_args,
    _finish_only_frame,
    _sse_guard_nameless_tool_calls,
    _tool_tag_tail_hold,
    _strip_content_for_finish,
    _strip_content_and_finish,
    _sse_recover_tool_tags,
    _NAMED_TOOL_ECHO_RE,
    _raise_unstructured_tool_echo,
    _sse_guard_unstructured_tool_echo,
    _sse_guard_empty_tool_turn,
    recover_leaked_tool_calls,
)

# CORS is only needed by browser-based chat clients that call the OpenAI-style
# API from another origin. Management routes serve the dashboard (same-origin)
# and get no ACAO header - that keeps a stray LAN page from reading them.
CORS_PATH_PREFIXES = ("/v1", "/chat", "/completions", "/models", "/responses")
MANAGEMENT_PATH_PREFIXES = ("/v1/usage", "/usage", "/accounts", "/settings",
                            "/tasks", "/scheduler", "/panel", "/logs",
                            "/v1/models/refresh", "/models/refresh")


def cors_origin_allowed(path):
    """True when the OpenAI-style API path should advertise CORS."""
    path = (path or "").split("?")[0]
    if path.startswith(MANAGEMENT_PATH_PREFIXES):
        return False
    return path.startswith(CORS_PATH_PREFIXES)


def _normalize_origin(origin):
    """Return canonical scheme://host[:port] for an HTTP(S) Origin header, or ''."""
    raw = str(origin or "").strip()
    if not raw or any(ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        return ""
    try:
        parsed = urlparse(raw)
    except Exception:
        return ""
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").lower()
    if scheme not in ("http", "https") or not host:
        return ""
    if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
        return ""
    try:
        port = parsed.port
    except ValueError:
        return ""
    host_fmt = ("[%s]" % host) if ":" in host else host
    if port is None or (scheme == "http" and port == 80) or (scheme == "https" and port == 443):
        return "%s://%s" % (scheme, host_fmt)
    return "%s://%s:%d" % (scheme, host_fmt, port)


def _is_loopback_origin(origin):
    norm = _normalize_origin(origin)
    if not norm:
        return False
    host = (urlparse(norm).hostname or "").lower()
    return _is_loopback(host)


def cors_allowed_origin(path, origin=""):
    """Resolve Access-Control-Allow-Origin for an API path (fail-closed against untrusted web origins).

    - Management/panel paths never emit CORS headers.
    - Explicit QD_CORS_ORIGINS (comma-separated origins, or '*') takes precedence.
    - By default (QD_CORS_ORIGINS unset), never emit wildcard '*' on unauthenticated
      localhost: only loopback browser origins (http(s)://127.0.0.1 / localhost / [::1])
      are echoed back (normalized), blocking arbitrary internet pages and control-char injection.
    """
    if not cors_origin_allowed(path):
        return ""
    raw_cfg = str(os.environ.get("QD_CORS_ORIGINS") or "").strip()
    req_origin = str(origin or "").strip()
    if raw_cfg:
        entries = [item.strip() for item in raw_cfg.split(",") if item.strip()]
        if "*" in entries:
            return "*"
        norm_req = _normalize_origin(req_origin)
        if not norm_req:
            return ""
        allowed_set = {_normalize_origin(e) for e in entries if _normalize_origin(e)}
        return norm_req if norm_req in allowed_set else ""
    norm_req = _normalize_origin(req_origin)
    if norm_req and _is_loopback_origin(norm_req):
        return norm_req
    return ""


def _same_origin_request_ok(headers):
    """Defense-in-depth CSRF check for cookie-authenticated mutations.

    Allows requests without browser Origin/Sec-Fetch-Site headers (CLI/curl/tests),
    but rejects explicit cross-site Sec-Fetch-Site or mismatched Origin vs Host.
    """
    if not headers:
        return True
    sfs = str(headers.get("Sec-Fetch-Site") or "").strip().lower()
    if sfs == "cross-site":
        return False
    origin = str(headers.get("Origin") or "").strip()
    if not origin:
        return True
    if origin.lower() == "null":
        return False
    norm_origin = _normalize_origin(origin)
    if not norm_origin:
        return False
    host_hdr = str(headers.get("Host") or "").strip()
    if not host_hdr:
        return _is_loopback_origin(norm_origin)
    try:
        o_parsed = urlparse(norm_origin)
        h_parsed = urlparse("http://" + host_hdr)
        o_host = (o_parsed.hostname or "").lower()
        h_host = (h_parsed.hostname or "").lower()
        o_port = o_parsed.port or (443 if o_parsed.scheme == "https" else 80)
        h_port = h_parsed.port or (443 if o_parsed.scheme == "https" else 80)
    except ValueError:
        return False
    if o_port != h_port:
        return False
    if o_host == h_host:
        return True
    # Treat 127.0.0.1 / localhost / ::1 on the same port as same local gateway
    return _is_loopback(o_host) and _is_loopback(h_host)


_lock = threading.Lock()
_login_lock = threading.Lock()
_login_attempts = {}  # ip -> list of timestamp
_login_in_flight = {}  # ip -> count of concurrent PBKDF2 checks in flight
_LOGIN_GLOBAL_MAX_IN_FLIGHT = 16


def _prune_login_attempts(now=None, window=60):
    """Drop stale per-IP entries so the dict cannot grow without bound.

    Caller must hold _login_lock.
    """
    now = now or time.time()
    for ip in list(_login_attempts.keys()):
        recent = [t for t in _login_attempts[ip] if now - t < window]
        if recent:
            _login_attempts[ip] = recent
        else:
            del _login_attempts[ip]


def _reserve_login_slot(client_ip, now=None, limit=5, window=60):
    """Atomically check rate limit AND reserve an in-flight verification slot.

    Prevents concurrent bursts from bypassing the 5/min cap while PBKDF2 runs
    outside _login_lock. Returns (allowed, wait_sec).
    """
    now = time.time() if now is None else now
    with _login_lock:
        _prune_login_attempts(now, window=window)
        failed = _login_attempts.get(client_ip, [])
        in_flight = _login_in_flight.get(client_ip, 0)
        if len(failed) + in_flight >= limit:
            wait_sec = max(1, int(window - (now - failed[0]))) if failed else 1
            return False, wait_sec
        if sum(_login_in_flight.values()) >= _LOGIN_GLOBAL_MAX_IN_FLIGHT:
            return False, 1
        _login_in_flight[client_ip] = in_flight + 1
        return True, 0


def _finish_login_slot(client_ip, succeeded, attempted_at=None, *, record_failure=True):
    """Release a reserved login verification slot and record failure if needed."""
    with _login_lock:
        cur = _login_in_flight.get(client_ip, 0)
        if cur <= 1:
            _login_in_flight.pop(client_ip, None)
        else:
            _login_in_flight[client_ip] = cur - 1
        if succeeded:
            _login_attempts.pop(client_ip, None)
        elif record_failure:
            ts = time.time() if attempted_at is None else attempted_at
            _login_attempts.setdefault(client_ip, []).append(ts)


_models_cache = {"intl": {"at": 0.0, "data": None}, "cn": {"at": 0.0, "data": None}}

# Usage accounting: every upstream response carries a usage block, and the
# proxy also records one JSONL line per request.
LOG_DIR = qoder_logpaths.resolve_log_root(os.path.dirname(os.path.abspath(__file__)))
USAGE_DIR = qoder_logpaths.resolve_usage_dir(os.path.dirname(os.path.abspath(__file__)))
USAGE_LOG = os.path.join(USAGE_DIR, "usage.jsonl")
USAGE_SUMMARY = os.path.join(USAGE_DIR, "usage-summary.json")
USAGE_FIELDS = ("prompt_tokens", "completion_tokens", "reasoning_tokens",
                "cached_tokens", "total_tokens", "credit",
                # issue #22：折扣时段对账要用的原价积分（数值，参与聚合）。
                # billable 是布尔值，**不做聚合**、只写进 JSONL 行（见 _extract_usage）。
                "original_credits")

# Web-panel access control. The panel is gated by its own password (default
# "admin"), independent of the /v1 API key. Sessions are signed tokens whose key
# lives in accounts/settings.json, so a restart no longer forces a re-login.
PANEL = qoder_settings.PanelSessions(lambda: ACCOUNTS_DIR)
API_KEY_FILE_SET = False
NETWORK_AUTH_REQUIRED = False


def configured_keys():
    """Panel-managed API keys, always read fresh so panel edits apply at once."""
    try:
        return qoder_settings.api_keys(ACCOUNTS_DIR)
    except Exception as exc:
        log("could not read api keys: %s" % exc)
        return []


def auth_required():
    """Whether /v1 calls must present a key at all."""
    if NETWORK_AUTH_REQUIRED:
        return True
    if qoder_settings.auth_disabled(ACCOUNTS_DIR):
        return False
    if qoder_settings.api_keys_configured(ACCOUNTS_DIR):
        return True
    if any(entry.get("enabled") for entry in configured_keys()):
        return True
    return bool(API_KEY)


def identify_key(supplied):
    """Return the key entry a caller used, or None when nothing matches.

    Once panel API-key authentication has been provisioned (including after
    disabling or deleting all managed keys), a legacy launcher API_KEY must
    never silently resurrect access.
    """
    extra = () if qoder_settings.api_keys_configured(ACCOUNTS_DIR) else (API_KEY,)
    return qoder_settings.match_api_key(ACCOUNTS_DIR, supplied, extra_keys=extra)


def _empty_stats():
    return {"requests": 0, "errors": 0, "prompt_tokens": 0,
            "completion_tokens": 0, "reasoning_tokens": 0, "cached_tokens": 0,
            "total_tokens": 0, "credit": 0.0, "original_credits": 0.0,
            "cost_usd": 0.0, "unpriced": 0,
            "started": time.time(),
            "by_model": {},
            "ttft_ms_sum": 0, "ttft_samples": 0,
            "gen_ms_sum": 0, "gen_samples": 0,
            "wall_ms_sum": 0, "wall_samples": 0}


_usage = _empty_stats()


_BILLED_WARN_AT = {}


def _extract_usage(usage):
    """Normalize the upstream usage block into the fields we track."""
    if not usage:
        return {}
    details = usage.get("completion_tokens_details") or {}
    prompt_details = usage.get("prompt_tokens_details") or {}
    return {
        "prompt_tokens": usage.get("prompt_tokens") or 0,
        "completion_tokens": usage.get("completion_tokens") or 0,
        "reasoning_tokens": details.get("reasoning_tokens") or 0,
        "cached_tokens": usage.get("cached_tokens")
        or usage.get("prompt_cache_hit_tokens")
        or details.get("cached_tokens") or prompt_details.get("cached_tokens") or 0,
        # issue #129 后续：区分「真的没命中」与「上游没回报缓存字段」；
        # 后者在面板显示成 `?`，且不计入「全价请求」。
        "cached_reported": bool(
            "cached_tokens" in usage or "prompt_cache_hit_tokens" in usage
            or "cached_tokens" in details or "cached_tokens" in prompt_details),
        "total_tokens": usage.get("total_tokens") or 0,
        # issue #22：上游给的是**复数 credits** —— 旧实现只读单数 credit，
        # 恒为 None -> 所有 usage 记录成 0（历史数据无法回填，原始值未落盘）。
        # 保留单数兜底以兼容其它区域/版本的字段差异。
        "credit": usage.get("credits") or usage.get("credit") or 0,
        "original_credits": usage.get("original_credits") or 0,
        # billable 只记录不聚合（布尔求和无意义）：进 JSONL 行，不进
        # USAGE_FIELDS 的累加与 by_model。
        "billable": bool(usage.get("billable")),
    }


def realm_scope(value):
    """面板 realm 取值的归一：显式 "all"（大小写不敏感）= 全部区域 → None（无过滤）。

    只有字面 "all" 被当作通配：None / "" 本来就表示"无过滤"（各路由会先回落到
    CURRENT_REALM 再传进来），"cn" / "intl" / 其它未知值**一律原样保留既有语义**
    （按字面比较；未知值自然过滤出空集 —— 不在这里替面板猜意图）。
    """
    v = str(value if value is not None else "").strip()
    return None if v.lower() in ("", "all") else v


def row_matches_realm(row, realm):
    realm = realm_scope(realm)
    if not realm:
        return True
    r = row.get("realm")
    if r:
        return r == realm
    acct_uid = row.get("account")
    if acct_uid and POOL:
        acc = POOL.get(acct_uid)
        if acc:
            return acc.realm == realm
    model = row.get("model")
    if model:
        return detect_model_realm(model) == realm
    return realm == "cn"


# issue #129 后续：积分三段折算系数（每千 token 的积分）。默认值来自报告者的实测
# 拟合（244 条 DeepSeek-Flash 实扣 + 110 条 Qwen3.8-Flash 名义，残差 <1%）；
# 可用 QD_CREDIT_COEF="非缓存,缓存,输出" 覆盖成自己算出来的系数。
_CREDIT_COEF_DEFAULT = (1.069, 0.086, 4.277)


def credit_coefficients():
    """(非缓存输入, 缓存输入, 输出) 每千 token 积分系数。"""
    raw = str(os.environ.get("QD_CREDIT_COEF") or "").strip()
    if raw:
        try:
            parts = [float(x) for x in raw.replace(",", " ").split()]
            if len(parts) == 3 and all(x >= 0 for x in parts):
                return tuple(parts)
        except Exception:
            pass
    return _CREDIT_COEF_DEFAULT


def split_credit(prompt_tokens, cached_tokens, completion_tokens):
    """按三段折算积分：非缓存输入 / 缓存输入 / 输出（issue #129 后续）。"""
    a, b, c = credit_coefficients()
    try:
        p = max(0, int(prompt_tokens or 0))
        cached = max(0, int(cached_tokens or 0))
        out = max(0, int(completion_tokens or 0))
    except (TypeError, ValueError):
        return {"input": 0.0, "cached": 0.0, "output": 0.0}
    cached = min(cached, p)
    fresh = max(0, p - cached)
    return {"input": round(fresh * a / 1000.0, 4),
            "cached": round(cached * b / 1000.0, 4),
            "output": round(out * c / 1000.0, 4)}


def _apply_agent_trace_fields(row, session_trace):
    """白名单抽取 Agent 调试追踪元数据（绝不记录 prompt/参数/凭证，只记结构化轨迹）。"""
    if not isinstance(session_trace, dict):
        return
    rs = str(session_trace.get("route_strategy") or "").strip()[:40]
    if rs:
        row["route_strategy"] = rs
    proto = str(session_trace.get("protocol") or "").strip()[:32]
    if proto:
        row["protocol"] = proto
    raw_attempts = session_trace.get("attempts")
    if isinstance(raw_attempts, list) and raw_attempts:
        cleaned = []
        for item in raw_attempts[:16]:
            if not isinstance(item, dict):
                continue
            entry = {
                "uid": str(item.get("uid") or "")[:16],
                "nickname": str(item.get("nickname") or "")[:32],
                "realm": str(item.get("realm") or "")[:8],
                "host": str(item.get("host") or "")[:64],
                "outcome": str(item.get("outcome") or "")[:32],
                "ms": int(item.get("ms") or 0),
            }
            if item.get("status"):
                entry["status"] = int(item["status"])
            if item.get("retries"):
                entry["retries"] = int(item["retries"])
            if item.get("round"):
                entry["round"] = int(item["round"])
            if item.get("reason"):
                entry["reason"] = str(item["reason"])[:80]
            cleaned.append(entry)
        if cleaned:
            row["attempts"] = cleaned
            switches = 0
            prev_uid = None
            for entry in cleaned:
                cur_uid = entry.get("uid") or ""
                if cur_uid:
                    if prev_uid is not None and cur_uid != prev_uid:
                        switches += 1
                    prev_uid = cur_uid
            if switches > 0:
                row["account_switches"] = switches
    tc_cnt = session_trace.get("tool_call_count")
    if isinstance(tc_cnt, int) and tc_cnt > 0:
        row["tool_call_count"] = tc_cnt
    raw_tnames = session_trace.get("tool_names")
    if isinstance(raw_tnames, list) and raw_tnames:
        tnames = []
        for nm in raw_tnames:
            s = str(nm or "").strip()[:64]
            if s and s not in tnames:
                tnames.append(s)
            if len(tnames) >= 20:
                break
        if tnames:
            row["tool_names"] = tnames


def _capture_chat_obj_trace(chat_obj, audit):
    """非流式响应完成后补充输出/思考/工具调用摘要到 usage_ctx（零正文内容）。"""
    if not isinstance(audit, dict) or not isinstance(chat_obj, dict):
        return
    choices = chat_obj.get("choices") or []
    if not choices or not isinstance(choices[0], dict):
        return
    ch = choices[0]
    msg = ch.get("message") or {}
    content = msg.get("content")
    if isinstance(content, str):
        audit["output_content_chars"] = len(content)
    elif isinstance(content, list):
        audit["output_content_chars"] = sum(
            len(str(p.get("text") or "")) for p in content if isinstance(p, dict)
        )
    reasoning = msg.get("reasoning_content")
    if not isinstance(reasoning, str) or not reasoning:
        reasoning = msg.get("reasoning")
    audit["output_reasoning_chars"] = len(reasoning) if isinstance(reasoning, str) else 0
    tcs = msg.get("tool_calls") or []
    tnames = []
    tc_cnt = 0
    if isinstance(tcs, list):
        for tc in tcs:
            if not isinstance(tc, dict):
                continue
            fn = tc.get("function") or {}
            nm = str(fn.get("name") or "").strip()[:64]
            if nm:
                tc_cnt += 1
                if nm not in tnames and len(tnames) < 20:
                    tnames.append(nm)
    audit["output_has_tool_call"] = bool(tc_cnt > 0)
    if tc_cnt > 0:
        audit["tool_call_count"] = tc_cnt
        audit["tool_names"] = tnames
    else:
        audit.pop("tool_call_count", None)
        audit.pop("tool_names", None)
    if ch.get("finish_reason"):
        audit["output_finish_reason"] = str(ch["finish_reason"])


def record_usage(model, usage, stream=None, elapsed_ms=None, ttft_ms=None,
                 gen_ms=None, fp=None, account=None, effort=None,
                 effort_requested=None, key_id=None, realm_reason=None,
                 session_trace=None):
    """Accumulate stats, append a JSONL row, and persist the summary.

    P1-3（推理档位审计 + key 归属）：后三个参数都是**可选**的，旧调用路径不传
    就一个键都不写 —— 行格式与改动前逐字节一致。
      effort            实际下发给上游的档位（None = 本次没有下发该参数）
      effort_requested  客户端请求的原始档位（归一化之前）
      key_id            API key 的**标识**（panel id / legacy / launcher），不涉明文
    请求档位与实际档位同时落盘，才能看出归一化有没有把它们改掉/丢掉。
    """
    fields = _extract_usage(usage)
    if not fields:
        return None
    row = {
        "at": time.time(),
        "iso": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "model": model,  # Legacy grouping/limit key; not an upstream identity claim.
        "requested_model": (session_trace or {}).get("requested_model", model),
        "resolved_model": (session_trace or {}).get("resolved_model"),
        "stream": bool(stream),
        "elapsed_ms": elapsed_ms,
        "ttft_ms": ttft_ms,
        "gen_ms": gen_ms,
    }
    row.update(fields)
    if session_trace and "upstream_model_key" in session_trace:
        row["upstream_model_key"] = session_trace["upstream_model_key"]
    if fp:
        row.update(fp)
    if session_trace:
        # Never serialize tenant identifiers, client conversation IDs or prompts.
        for field in ("session_affinity", "upstream_session_id", "route_rule", "reasoning_intent",
                      "resolved_is_generic"):
            if session_trace.get(field):
                row[field] = session_trace[field]
        for field in ("output_content_chars", "output_reasoning_chars", "output_has_tool_call",
                      "output_finish_reason", "output_code_without_tools"):
            if field in session_trace:
                row[field] = session_trace[field]
        _apply_agent_trace_fields(row, session_trace)
    if account:
        row["account"] = account
    # P1-3：推理档位审计（请求档位 vs 实际下发档位）与 API key 归属。
    # 三者都是可选参数：不传则一个键都不写，旧行格式不变。
    if effort_requested:
        row["reasoning_effort_requested"] = str(effort_requested)
    if effort:
        row["reasoning_effort"] = str(effort)
    elif effort_requested:
        # 请求了档位但归一化后不下发（模型无档位表 / 被丢弃）：显式记空串，
        # 便于区分「客户端没请求」与「请求了但没生效」两种情况。
        row["reasoning_effort"] = ""
    if key_id:
        # 只记 key 的**标识**（panel 分配的 id / legacy / launcher），绝无明文 key。
        row["key_id"] = str(key_id)
    _cip = getattr(_CLIENT_CTX, "ip", "")
    if _cip:
        row["client_ip"] = str(_cip)
    _cua = getattr(_CLIENT_CTX, "ua", "")
    if _cua:
        row["ua"] = str(_cua)[:160]
    if realm_reason is not None:
        # #26：本次是否**自动换区**及原因（持久化，面板不依赖响应头即可读到）。
        #   "model_missing" 当前区官方清单里没有这个模型（独占表 / 清单驱动）
        #   "no_account"    模型本区有（或无法判断），是账号可用性把它推走的
        #   ""（空串）      本次**没有换区**（正常路径）
        #   键不存在        该行产生于本字段上线前（旧行）—— 与「没换区」明确区分
        row["realm_reason"] = str(realm_reason)
    acc = POOL.get(account) if (account and POOL) else None
    row["realm"] = acc.realm if acc else CURRENT_REALM
    if gen_ms and gen_ms > 0:
        row["tokens_per_sec"] = round(
            fields["completion_tokens"] / (gen_ms / 1000.0), 2)
    if fields["prompt_tokens"] > 0:
        row["cache_hit_pct"] = round(
            fields["cached_tokens"] * 100.0 / fields["prompt_tokens"], 1)
    with _lock:
        _usage["requests"] += 1
        for k in USAGE_FIELDS:
            if k in fields:
                _usage[k] += fields[k]
        if ttft_ms is not None:
            _usage["ttft_ms_sum"] += ttft_ms
            _usage["ttft_samples"] += 1
        if gen_ms is not None:
            _usage["gen_ms_sum"] += gen_ms
            _usage["gen_samples"] += 1
        if elapsed_ms is not None:
            _usage["wall_ms_sum"] += elapsed_ms
            _usage["wall_samples"] += 1
        per = _usage["by_model"].setdefault(
            model, {"requests": 0, **{k: 0 for k in USAGE_FIELDS}})
        per["requests"] += 1
        for k in USAGE_FIELDS:
            if k in fields:
                per[k] += fields[k]
        now_flush = time.time()
        _mark_usage_summary_dirty()
        summary_rev = _USAGE_SUMMARY_REV
        summary = None
        if (_USAGE_SUMMARY_FLUSH_INTERVAL > 0
                and (now_flush - _USAGE_SUMMARY_LAST_FLUSH) >= _USAGE_SUMMARY_FLUSH_INTERVAL):
            summary = copy.deepcopy(_usage)
    _persist_usage(row, summary, "usage persist failed", summary_rev)
    # 同步更新内存当日计数，使 daily_token/credit/model 护栏立即生效（无需等待 30min 折叠）
    try:
        if acc is not None and callable(getattr(acc, "note_daily_usage", None)):
            _quota_model = row.get("upstream_model_key") or row.get("model") or model
            acc.note_daily_usage(
                tokens=fields.get("total_tokens", 0),
                credit=fields.get("credit", 0.0),
                model=_quota_model,
                day=str(row.get("iso") or "")[:10] or None,
            )
    except Exception:
        pass
    # issue #43：把「这个号刚被用过」告诉余额刷新器（**只打标，不联网**）。
    # 打标失败绝不能影响记账/响应，所以整段吞异常。
    try:
        if account and CREDITS_USAGE_REFRESHER is not None:
            CREDITS_USAGE_REFRESHER.mark_used(account)
    except Exception:
        pass
    try:
        t_tokens = fields.get("total_tokens", 0)
        dur = " %dms" % elapsed_ms if elapsed_ms is not None else ""
        acc_tag = " acct=%s" % account[:8] if account else ""
        speed_tag = " %st/s" % row.get("tokens_per_sec", 0) \
            if row.get("tokens_per_sec") else ""
        log("chat done: model=%r%s%s tokens=%d (in=%d out=%d reasoning_tokens=%d)%s"
            % (str(model)[:120], acc_tag, dur, t_tokens, fields.get("prompt_tokens", 0),
               fields.get("completion_tokens", 0), fields.get("reasoning_tokens", 0), speed_tag), tag="chat")
    except Exception:
        pass
    if session_trace and session_trace.get("output_code_without_tools"):
        log("response observation: model=%s realm=%s code/text output without tool call "
            "(content_chars=%s reasoning_chars=%s finish=%s); no tool was dispatched" %
            (model, row.get("realm", "?"), session_trace.get("output_content_chars", 0),
             session_trace.get("output_reasoning_chars", 0), session_trace.get("output_finish_reason", "?")),
            level="WARN", tag="chat")
    return row


_USAGE_IO_LOCK = threading.Lock()
_USAGE_SUMMARY_LAST_FLUSH = 0.0
_USAGE_SUMMARY_DIRTY = False
_USAGE_SUMMARY_REV = 0
_USAGE_SUMMARY_FLUSHED_REV = 0
try:
    _USAGE_SUMMARY_FLUSH_INTERVAL = max(
        0.0, float(os.environ.get("QD_USAGE_SUMMARY_INTERVAL", "30") or "30"))
except (TypeError, ValueError):
    _USAGE_SUMMARY_FLUSH_INTERVAL = 30.0
try:
    _USAGE_ROTATE_BYTES = max(
        0, int(float(os.environ.get("QD_USAGE_ROTATE_MB", "20") or "20") * 1024 * 1024))
except (TypeError, ValueError):
    _USAGE_ROTATE_BYTES = 20 * 1024 * 1024
try:
    _USAGE_ROTATE_KEEP = max(1, min(36, int(os.environ.get("QD_USAGE_ROTATE_KEEP", "6") or "6")))
except (TypeError, ValueError):
    _USAGE_ROTATE_KEEP = 6


def _maybe_rotate_usage_log(usage_dir, log_path):
    """Rotate usage.jsonl when it reaches _USAGE_ROTATE_BYTES (called under _USAGE_IO_LOCK)."""
    if _USAGE_ROTATE_BYTES <= 0:
        return
    try:
        if not log_path.is_file() or log_path.stat().st_size < _USAGE_ROTATE_BYTES:
            return
        stem = log_path.stem or "usage"
        suffix = log_path.suffix or ".jsonl"
        stamp = time.strftime("%Y%m%d-%H%M%S")
        target = usage_dir / ("%s.%s%s" % (stem, stamp, suffix))
        seq = 1
        while target.exists() and seq < 100:
            target = usage_dir / ("%s.%s-%d%s" % (stem, stamp, seq, suffix))
            seq += 1
        os.replace(str(log_path), str(target))
        archives = sorted(
            p for p in usage_dir.glob("%s.*%s" % (stem, suffix))
            if p.is_file() and p.name != log_path.name
        )
        excess = len(archives) - _USAGE_ROTATE_KEEP
        if excess > 0:
            for old in archives[:excess]:
                try:
                    old.unlink()
                except OSError:
                    pass
    except OSError:
        pass


def _mark_usage_summary_dirty():
    """Increment summary revision and mark dirty. Caller must hold _lock."""
    global _USAGE_SUMMARY_DIRTY, _USAGE_SUMMARY_REV
    _USAGE_SUMMARY_REV += 1
    _USAGE_SUMMARY_DIRTY = True


def _atomic_write_text(path, text, encoding="utf-8"):
    """Write text atomically via a unique mkstemp temp file + fsync + os.replace."""
    target = Path(path).resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(
        prefix="." + target.name + ".", suffix=".tmp", dir=str(target.parent))
    try:
        with os.fdopen(fd, "w", encoding=encoding) as fh:
            fh.write(text)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        os.replace(tmp_path, str(target))
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def _bounded_cache_put(cache, key, value, max_entries=64):
    """Insert into a plain dict/OrderedDict cache with bounded oldest-first eviction."""
    if len(cache) >= max_entries and key not in cache:
        try:
            oldest = next(iter(cache))
            cache.pop(oldest, None)
        except StopIteration:
            pass
    cache[key] = value


def flush_usage_summary(force=False):
    """Flush usage-summary.json atomically if dirty (or when force=True)."""
    global _USAGE_SUMMARY_LAST_FLUSH, _USAGE_SUMMARY_DIRTY, _USAGE_SUMMARY_FLUSHED_REV
    with _lock:
        is_dirty = bool(_USAGE_SUMMARY_DIRTY or _USAGE_SUMMARY_REV > _USAGE_SUMMARY_FLUSHED_REV)
        if not force and not is_dirty:
            return False
        summary = copy.deepcopy(_usage)
        snap_rev = _USAGE_SUMMARY_REV
    try:
        usage_dir = Path(USAGE_DIR).resolve()
        if not force and not usage_dir.exists():
            return False
        usage_dir.mkdir(parents=True, exist_ok=True)
        summary_path = usage_dir / os.path.basename(USAGE_SUMMARY)
        if not summary_path.is_relative_to(usage_dir):
            raise ValueError("usage path escapes base directory")
        with _USAGE_IO_LOCK:
            if not force and snap_rev < _USAGE_SUMMARY_FLUSHED_REV:
                return False
            _atomic_write_text(
                summary_path, json.dumps(summary, ensure_ascii=False, indent=2))
            with _lock:
                _USAGE_SUMMARY_LAST_FLUSH = time.time()
                if snap_rev > _USAGE_SUMMARY_FLUSHED_REV:
                    _USAGE_SUMMARY_FLUSHED_REV = snap_rev
                _USAGE_SUMMARY_DIRTY = (_USAGE_SUMMARY_REV > _USAGE_SUMMARY_FLUSHED_REV)
        return True
    except Exception:
        return False


atexit.register(flush_usage_summary)


def _persist_usage(row, summary, fail_label, summary_rev=None):
    """Append one JSONL row under _USAGE_IO_LOCK and debounce usage-summary.json.

    Serializing appends and summary replaces under _USAGE_IO_LOCK prevents Windows
    WinError 5/32 replace races and stale-snapshot overwrites, while debouncing
    usage-summary.json eliminates a full deep-copy + temp-file + os.replace on
    every single hot-path request.
    """
    global _USAGE_SUMMARY_LAST_FLUSH, _USAGE_SUMMARY_DIRTY, _USAGE_SUMMARY_FLUSHED_REV
    try:
        usage_dir = Path(USAGE_DIR).resolve()
        usage_dir.mkdir(parents=True, exist_ok=True)
        log_path = usage_dir / os.path.basename(USAGE_LOG)
        summary_path = usage_dir / os.path.basename(USAGE_SUMMARY)
        if not (log_path.is_relative_to(usage_dir)
                and summary_path.is_relative_to(usage_dir)):
            raise ValueError("usage path escapes base directory")
        line = json.dumps(row, ensure_ascii=False) + "\n"
        with _USAGE_IO_LOCK:
            _maybe_rotate_usage_log(usage_dir, log_path)
            with open(log_path, "a", encoding="utf-8") as fh:
                fh.write(line)
            if (summary is not None and _USAGE_SUMMARY_FLUSH_INTERVAL > 0
                    and (time.time() - _USAGE_SUMMARY_LAST_FLUSH) >= _USAGE_SUMMARY_FLUSH_INTERVAL
                    and (summary_rev is None or summary_rev > _USAGE_SUMMARY_FLUSHED_REV)):
                _atomic_write_text(
                    summary_path, json.dumps(summary, ensure_ascii=False, indent=2))
                with _lock:
                    _USAGE_SUMMARY_LAST_FLUSH = time.time()
                    if summary_rev is not None:
                        if summary_rev > _USAGE_SUMMARY_FLUSHED_REV:
                            _USAGE_SUMMARY_FLUSHED_REV = summary_rev
                        _USAGE_SUMMARY_DIRTY = (_USAGE_SUMMARY_REV > _USAGE_SUMMARY_FLUSHED_REV)
                    else:
                        _USAGE_SUMMARY_FLUSHED_REV = _USAGE_SUMMARY_REV
                        _USAGE_SUMMARY_DIRTY = False
    except Exception as exc:
        log("%s: %s" % (fail_label, exc))


def record_error(model, status, message, elapsed_ms=None,
                 stream=None, account=None, key_id=None, session_trace=None):
    """Count a failed request and append it to the log so errors are visible.

    后三个参数与 record_usage 同构，全是**可选**：不传就一个键都不写，行格式
    与改动前逐字节一致（老调用路径与历史日志不受影响）。
      stream   是否流式请求
      account  出错的账号 uid（拿得到才传：open_upstream 失败时选号未成功，
               调用点手里没有 account，传 None 即可——不能为了填字段去猜）
      key_id   API key 标识，同 record_usage（不涉明文）
    失败行带上账号/Key，才能看出「是哪个号在失败、是不是某个 Key 的客户端在
    打」；此前失败行这三项恒为空，面板只能显示成「历史行未记录 Key」。
    """
    try:
        # issue #101：从 400 文本里学输出上限（下一次请求直接 clamp）
        learn_max_output_limit(message, model)
    except Exception:
        pass
    row = {
        "at": time.time(),
        "iso": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "model": model,
        "error": True,
        "status": status,
        # 保留更完整的上游错误（provider_error 的内层 details 常在 200+ 字节）
        "message": str(message)[:400],
        "elapsed_ms": elapsed_ms,
    }
    if stream is not None:
        row["stream"] = bool(stream)
    if account:
        row["account"] = account
        try:
            actual = POOL.get(account) if POOL else None
            if actual and getattr(actual, "realm", "") in ("cn", "intl"):
                row["realm"] = actual.realm
        except Exception:
            pass
    if key_id:
        row["key_id"] = key_id
    _cip = getattr(_CLIENT_CTX, "ip", "")
    if _cip:
        row["client_ip"] = str(_cip)
    _cua = getattr(_CLIENT_CTX, "ua", "")
    if _cua:
        row["ua"] = str(_cua)[:160]
    _apply_agent_trace_fields(row, session_trace)
    with _lock:
        _usage["errors"] += 1
        if elapsed_ms is not None:
            _usage["wall_ms_sum"] += elapsed_ms
            _usage["wall_samples"] += 1
        now_flush = time.time()
        _mark_usage_summary_dirty()
        summary_rev = _USAGE_SUMMARY_REV
        summary = None
        if (_USAGE_SUMMARY_FLUSH_INTERVAL > 0
                and (now_flush - _USAGE_SUMMARY_LAST_FLUSH) >= _USAGE_SUMMARY_FLUSH_INTERVAL):
            summary = copy.deepcopy(_usage)
    _persist_usage(row, summary, "error persist failed", summary_rev)
    dur = " %dms" % elapsed_ms if elapsed_ms is not None else ""
    log("request error: model=%s%s status=%s msg=%s"
        % (model, dur, status, str(message)[:360]),
        level="ERROR", tag="chat")
    return row

# Usage log aggregation, time windows and dashboard analytics live in qoder_usage_stats.py.
from qoder_usage_stats import (  # noqa: E402,F401
    _pct,
    _epoch_or_none,
    _local_day_start,
    _local_midnight,
    range_window,
    range_query,
    _row_in_window,
    _perf_cache,
    _perf_lock,
    perf_stats,
    _perf_stats_uncached,
    _snap_cache,
    _snap_lock,
    usage_snapshot,
    _PRICING_LOCK,
    _PRICING_CACHE,
    _PRICING_OVERRIDES,
    _usage_snapshot_uncached,
    _tail_lines,
    count_usage_rows,
    _count_usage_rows_uncached,
    recent_usage,
    usage_by_account,
    _usage_by_account_uncached,
    usage_by_key,
    _usage_by_key_uncached,
    _series_cache,
    _series_lock,
    usage_timeseries,
    _usage_timeseries_uncached,
    DAILY_MAX_DAYS,
    DAILY_GROUPS,
    _daily_cache,
    _daily_lock,
    _iter_usage_rows_since,
    _daily_group_id,
    usage_daily,
    _iter_usage_rows_forward,
    _usage_log_size,
    _usage_log_head_ts,
    _iter_usage_rows_window,
    _usage_daily_uncached,
    _RNG,
    _PROVIDER_RULES,
    provider_of,
    _day_key,
    FULL_PRICE_PROMPT_MIN,
    compute_usage_stats,
    compute_usage_analytics,
    _USAGE_REPORT_CACHE,
    _usage_log_fingerprint,
    cached_usage_report,
)

POOL = None
# issue #43：使用驱动的余额刷新器（main() 里创建；单测/CLI 场景保持 None）
CREDITS_USAGE_REFRESHER = None
SCHEDULER = None
ACCOUNTS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "accounts")
REALM_STATE_FILE = os.path.join(ACCOUNTS_DIR, "active_realm.json")


def _realm_state_path():
    state_dir = Path(ACCOUNTS_DIR).resolve()
    state_file = state_dir / os.path.basename(REALM_STATE_FILE)
    if not state_file.is_relative_to(state_dir):
        raise ValueError("realm state path escapes base directory")
    return state_file


def load_persisted_realm():
    global CURRENT_REALM
    try:
        state_file = _realm_state_path()
    except Exception:
        state_file = Path(REALM_STATE_FILE)
    if state_file.is_file():
        try:
            with open(state_file, "r", encoding="utf-8") as fh:
                d = json.load(fh)
                r = d.get("realm")
                if r in ("intl", "cn"):
                    CURRENT_REALM = r
                    return CURRENT_REALM
        except Exception as e:
            log("could not load active realm: %s" % e)
    return CURRENT_REALM


def save_persisted_realm(realm):
    global CURRENT_REALM
    if realm in ("intl", "cn"):
        CURRENT_REALM = realm
        try:
            state_dir = Path(ACCOUNTS_DIR).resolve()
            state_dir.mkdir(parents=True, exist_ok=True)
            state_file = _realm_state_path()
            _atomic_write_text(
                state_file,
                json.dumps({"realm": realm, "updated_at": time.time(),
                            "updated_iso": time.strftime("%Y-%m-%d %H:%M:%S")},
                           indent=2))
            log("persisted active realm '%s' to disk" % realm)
        except Exception as exc:
            log("failed to persist active realm: %s" % exc)
    return CURRENT_REALM


API_KEY = None
SYSTEM_PROMPT = None


def _refreshable_accounts(accounts):
    """从账号集合里挑出**可以安全打上游**的号（#25 遗留其二）。

    判据与 pick/count_ready 的准入一致：enabled 且有凭证。禁用号 / 坏凭证号
    打上游不但没有意义，还可能被上游回一个**空账本**，把本地账本再零化一次
    （本仓那个 enabled=False 的 intl 号正是这个形态）。

    返回 (targets, skipped)：skipped 是 [{"uid", "reason"}]，调用方**必须**把它
    放进响应里 —— 否则「少刷新了几个号」会变成静默行为，排查时看不见。
    """
    targets, skipped = [], []
    for a in accounts or []:
        if a is None:
            continue
        if not a.enabled:
            skipped.append({"uid": a.uid, "reason": "disabled"})
            continue
        if not a.access_token:
            skipped.append({"uid": a.uid, "reason": "no_credential"})
            continue
        targets.append(a)
    return targets, skipped


def account_views(realm=None):
    """List view of every account, including a live readiness flag."""
    if not POOL:
        return []
    return POOL.list_public(realm=realm)


_CREDITS_SUMMARY_NOTE = ("registered values only; freshness depends on "
                         "check-in and consumption write-back")

# 按**解析后的窗口边界**分键：(since, until) -> (at, data)。week/month 相互重叠，
# 一个"范围标签"键会让一个窗口的数据冒充另一个（见 range_window 的注释）。
_byacct_cache = {}
_byacct_lock = threading.Lock()
# P1-3 收尾：按 key 聚合用**同形状**的缓存（同 key 口径：解析后的窗口边界）
_bykey_cache = {}
_bykey_lock = threading.Lock()


def credits_summary():
    """issue #21：只读积分汇总（**绝不触发上游查询**）。

    数据源是 accounts/*.json 里**已登记**的 credits（fetch_credits 写入 +
    每次消耗回写）；同宿主机轮询方（API Pool 面板）用它替代裸读目录文件。
    与 /accounts/credits 的区别：那个会逐号强刷上游，只适合手动点击 ——
    本函数一次网络调用都不发。

    防御：POOL 为 None / 列表为空 / 账号没有 credits（新号还没登过）/
    credits 结构残缺 —— 都只影响该行取值（None）与它是否计入汇总，
    绝不抛异常、绝不 500。
    """
    by_realm = {}
    rows = []
    total_remain = 0
    seen_orgs = set()        # 已计入过共享池的组织（跨账号去重，issue #67）
    unlimited_orgs = set()   # cap=-1 的组织共享池
    accounts = list(POOL.accounts) if POOL else []
    for a in accounts:
        cred = getattr(a, "credits", None)
        if not isinstance(cred, dict):
            cred = {}
        realm = getattr(a, "realm", "") or ""
        remain = cred.get("remain")
        shared = cred.get("shared") if isinstance(cred.get("shared"), dict) else None
        # issue #67：共享池是**组织级**资源，同一组织下每个账号的 quota 响应都会
        # 回显同一份；逐账号累加会把 1,000,000 乘成 4,000,000。这里按
        # organization_id 去重，没有组织标识的（个人号）才按账号算。
        org = str(getattr(a, "organization_id", "") or "")
        org_key = ("org", org) if org else ("uid", getattr(a, "uid", "") or "")
        unlimited = bool(shared and shared.get("unlimited"))
        plan_remain = remain if isinstance(remain, (int, float)) \
            and not isinstance(remain, bool) else 0
        shared_counted = 0
        if unlimited:
            unlimited_orgs.add(org_key)
        elif shared and shared.get("available", True):
            if org_key not in seen_orgs:
                seen_orgs.add(org_key)
                shared_counted = int(shared.get("remain") or 0)
        # 行内仍保留账号视角的 effective（套餐+共享），另给 counted 便于核对汇总
        eff = qoder_accounts.effective_remain(cred)
        rows.append({
            "uid": getattr(a, "uid", "") or "",
            "nickname": getattr(a, "nickname", "") or "",
            "realm": realm,
            "credits_remain": remain,
            "credits_remain_effective": eff,
            "credits_counted": int(plan_remain) + shared_counted,
            "credits_org": org,
            "credits_shared_unlimited": unlimited,
            "credits_shared_remain": (shared or {}).get("remain"),
            "credits_used": cred.get("used"),
            "credits_size": cred.get("size"),
            # 登记时间：credits.updated_at（fetch_credits 写入），不是文件 mtime。
            "registered_at": cred.get("updated_at"),
            # issue #141：额度构成（套餐内 / 资源包 / SOTA / 共享池）与取数端点，
            # 面板据此把「这些数字是怎么来的」摊开。
            "composition": cred.get("composition") or [],
            # 面板账号表用：四类小计（共享池单独标注，不参与个人合计）
            "composition_sums": {
                k: sum(int(b.get("remain") or 0)
                       for b in (cred.get("composition") or [])
                       if b.get("kind") == k)
                for k in ("plan", "pack", "sota", "shared")
            },
            "source": cred.get("source") or "",
            "expires_at": cred.get("expires_at"),
        })
        total = int(plan_remain) + shared_counted
        by_realm[realm] = by_realm.get(realm, 0) + total
        total_remain += total
    return {
        "by_realm": by_realm,
        "totals": {"remain": total_remain, "accounts": len(rows),
                   "unlimited_orgs": len(unlimited_orgs),
                   "shared_deduped": True},
        "accounts": rows,
        "note": _CREDITS_SUMMARY_NOTE,
    }

def free_model_names(realm=None):
    """目录里 is_free 的模型名集合（含上游 key 与别名）。

    与护栏阈值**同批**推给池（R3）：free 名单为空集时 credit 守卫会拦住
    全部模型，所以只要启用了 daily_credit_limit，名单就必须一起推。
    只读本地目录快照，不联网；失败只记 WARN 并返回已收集部分。
    """
    names = set()
    try:
        for mid, meta in fetch_models(realm=realm or CURRENT_REALM, allow_network=False):
            meta = meta if isinstance(meta, dict) else {}
            if not meta.get("is_free"):
                continue
            vals = [mid, meta.get("key"), meta.get("alias"),
                    meta.get("display_name")]
            extra = meta.get("aliases")
            if isinstance(extra, (list, tuple, set)):
                vals.extend(extra)
            for cand in vals:
                if isinstance(cand, str) and cand.strip():
                    names.add(cand.strip())
    except Exception as exc:
        log("free model list probe failed: %s" % exc, level="WARN")
    return names


def runtime_settings_view():
    """Current panel-visible settings (never returns the password or the key)."""
    key = API_KEY or ""
    if len(key) > 8:
        masked = key[:4] + "*" * 6 + key[-4:]
    else:
        masked = "*" * len(key)
    keys = []
    for entry in configured_keys():
        raw = entry.get("key") or ""
        keys.append({
            "id": entry.get("id") or "",
            "name": entry.get("name") or "",
            "realm": entry.get("realm") or "",
            "enabled": entry.get("enabled", True) is not False,
            "masked": (raw[:4] + "*" * 6 + raw[-4:]) if len(raw) > 8
            else "*" * len(raw),
            "source": entry.get("source") or "panel",
            "created_at": entry.get("created_at") or "",
            # issue #131-1：白名单与备注必须回显 —— 面板「读 → 改 → 存」是一条
            # 全量覆盖链，视图里没有的字段会被前端当成空值写回去（等于放大授权）。
            "models": list(entry.get("models") or []),
            "note": entry.get("note") or "",
            "account_ids": list(entry.get("account_ids") or []),
            "account_groups": list(entry.get("account_groups") or []),
        })
    return {
        "panel_password_is_default":
            qoder_settings.panel_password_is_default(ACCOUNTS_DIR),
        "api_key_set": bool(key),
        "api_key_set_by_panel": API_KEY_FILE_SET,
        "api_key_masked": masked,
        "auth_required": auth_required(),
        "cookie_secure": qoder_settings.cookie_secure(ACCOUNTS_DIR),
        "api_keys": keys,
        "network_auth_required": NETWORK_AUTH_REQUIRED,
        "omit_default_system_prompt": qoder_settings.omit_default_system_prompt(ACCOUNTS_DIR),
        # 出站身份句守卫（默认关）：中和第三方 Agent 品牌身份句，
        # 规避上游 10605 品牌检测硬拒绝（见 qoder_identity_guard）
        "identity_guard": qoder_identity_guard.guard_enabled(ACCOUNTS_DIR),
        # "on" / "off" when QD_IDENTITY_GUARD pins the switch ("" = panel-controlled)
        "identity_guard_env": qoder_identity_guard.env_override(),
        # limits 与保存分支同源：limits_data 返回**完整形状**（每个守卫都补齐
        # global/intl/cn，未设时全为 0/None），面板读到即可安全回显、再保存不会
        # 把已有阈值覆盖成默认值。
        "limits": qoder_settings.limits_data(ACCOUNTS_DIR),
        # 本地 web 工具开关（默认关）：这是唯一由模型驱动出网的能力
        "web_tools": web_tools_enabled(),
        **web_tools_settings_view(),
        # issue #135：工具协议残片收尾策略（面板可切换，立即生效）
        "tool_echo_mode": tool_echo_mode(),
        "tool_echo_mode_env": (os.environ.get("QD_TOOL_ECHO_MODE") or "").strip().lower(),
        # issue #146：Anthropic thinking block 输出策略
        "anthropic_thinking": anthropic_thinking_mode(),
        "anthropic_thinking_env": (os.environ.get("QD_ANTHROPIC_THINKING") or "").strip().lower(),
        # 单账号并发上限（面板热生效覆盖 > QD_TEAM_MAX_CONCURRENCY > 默认 1）
        "team_max_concurrency": _team_max_concurrency(),
        "team_max_concurrency_setting": qoder_settings.team_max_concurrency(ACCOUNTS_DIR),
        "team_max_concurrency_env": qoder_settings.team_max_concurrency_env()[1],
        # issue #106：各模型上下文档（面板回显 + 客户端可查）
        "model_context": _model_context_snapshot(),
        "web_tools_rounds": WEB_TOOLS_MAX_ROUNDS,
        "accounts_dir": ACCOUNTS_DIR,
        "usage_dir": USAGE_DIR,
        "log_dir": LOG_DIR,
        "settings_file": qoder_settings.settings_path(ACCOUNTS_DIR),
        "version": VERSION,
        # 面板「关闭网关」按钮的可执行性（不发请求、不改任何状态）
        "shutdown": shutdown_plan_info(),
    }


def current_account():
    """Account used for display purposes (health / usage summaries)."""
    return POOL.representative() if POOL else None


# ---------------------------------------------------------------------------
# 前缀会话亲和（同一对话固定同一账号，命中上游按账号的 prompt 缓存）
# ---------------------------------------------------------------------------
AFFINITY_BY_PREFIX = os.environ.get("QD_AFFINITY_BY_PREFIX", "1").lower() not in (
    "0", "false", "no", "off")
AFFINITY_DEBUG = os.environ.get("QD_AFFINITY_DEBUG", "0").lower() in (
    "1", "true", "yes", "on")
# P1-6 会话亲和长度上限：对话超过该条数就不再绑定账号（长对话的请求体只会越来越大，
# 钉在同一账号等于让下一轮同样超长）。0 = 关闭上限，**默认关闭**，行为与改动前一致。
# 阈值不照搬参考项目：那张断连率表来自其单一实例的 333 个请求、上游也不同，本仓无
# 自有曲线，因此先给机制、等实测再定值。非数字取值按 0 处理（不在 import 期抛异常）。
try:
    AFFINITY_MAX_MSGS = int(os.environ.get("QD_AFFINITY_MAX_MSGS", "0") or 0)
except (TypeError, ValueError):
    AFFINITY_MAX_MSGS = 0


_PREFIX_SESSION_CACHE = None
_PREFIX_SESSION_CACHE_CONFIG = None
_PREFIX_SESSION_CACHE_LOCK = threading.Lock()


def prefix_session_cache():
    """Select an opt-in memory/Redis session map; no backend means disabled."""
    global _PREFIX_SESSION_CACHE, _PREFIX_SESSION_CACHE_CONFIG
    url = (os.environ.get("QD_SESSION_REDIS_URL") or "").strip()
    mode = (os.environ.get("QD_SESSION_CACHE") or
            ("redis" if url else "off")).strip().lower()
    if mode == "off":
        return None
    if mode not in ("memory", "redis"):
        raise ValueError("QD_SESSION_CACHE must be off, memory or redis")
    ttl = (os.environ.get("QD_SESSION_CACHE_TTL")
           or os.environ.get("QD_SESSION_REDIS_TTL") or 3600)
    timeout = os.environ.get("QD_SESSION_REDIS_TIMEOUT") or 0.4
    max_entries = os.environ.get("QD_SESSION_CACHE_MAX_ENTRIES") or 4096
    config = (mode, url, ttl, timeout, max_entries)
    if _PREFIX_SESSION_CACHE is not None and config == _PREFIX_SESSION_CACHE_CONFIG:
        return _PREFIX_SESSION_CACHE
    with _PREFIX_SESSION_CACHE_LOCK:
        if _PREFIX_SESSION_CACHE is None or config != _PREFIX_SESSION_CACHE_CONFIG:
            secret = qoder_settings.panel_session_secret(ACCOUNTS_DIR)
            if mode == "memory":
                cache = qoder_session_cache.MemorySessionCache(
                    ttl=ttl, max_entries=max_entries, hash_secret=secret)
            else:
                cache = qoder_session_cache.PrefixSessionCache(
                    url, ttl=ttl, timeout=timeout, hash_secret=secret)
            _PREFIX_SESSION_CACHE = cache
            _PREFIX_SESSION_CACHE_CONFIG = config
    return _PREFIX_SESSION_CACHE


def assign_prefix_session(body, account, model_key, client_session_key=None,
                          usage_ctx=None, fallback_session_id=None):
    """Choose a cache-affine ID only within the selected upstream account."""
    # Cache keepalive must reuse the exact recorded upstream session_id rather
    # than hashing modified keepalive parameters (max_tokens=1, empty tenant_scope).
    pinned_ka = str((usage_ctx or {}).get("_keepalive_session_id") or "").strip()
    if pinned_ka:
        body["session_id"] = pinned_ka
        if usage_ctx is not None:
            usage_ctx["session_affinity"] = "keepalive-pinned"
            usage_ctx["upstream_session_id"] = pinned_ka
        return
    # Always reset: a preceding failed account may already have acquired an ID.
    # issue #128：没有前缀缓存命中时用**会话级** id 兜底，保证同一对话的
    # session_id 稳定（上游用量归组用），而不是每请求一个新 uuid。
    body["session_id"] = fallback_session_id or str(uuid.uuid4())
    if usage_ctx is not None:
        usage_ctx["session_affinity"] = "random"
    try:
        cache = prefix_session_cache()
        if cache is not None:
            matched = cache.resolve(
                body.get("messages"), account.uid, account.realm, model_key,
                client_session_key=client_session_key,
                tenant_scope=(usage_ctx or {}).get("tenant_scope", ""),
                context={"tools": body.get("tools"),
                         "parameters": body.get("parameters"),
                         "agent_id": body.get("agent_id")})
            if matched:
                body["session_id"] = matched
                if usage_ctx is not None:
                    usage_ctx["session_affinity"] = cache.backend + "-prefix"
    except Exception as exc:
        # Optional optimization: cache failure must not break inference or
        # log a connection URL, password, message, or raw exception details.
        log("prefix session cache unavailable (%s); random session used"
            % type(exc).__name__, level="WARN", tag="chat")
    if usage_ctx is not None:
        usage_ctx["upstream_session_id"] = body["session_id"]


def derive_affinity_key(messages):
    """Derive a stable affinity key from a conversation's stable prefix.

    前两条消息（system + 首轮 user）在整段对话生命周期内不变，因此同一对话
    每一轮都落到同一上游账号 —— 正是 prompt 缓存需要的；不同对话首轮不同，
    依旧分散到各账号，负载均衡不受影响。
    """
    if not AFFINITY_BY_PREFIX:
        return None
    try:
        msgs = messages or []
        if not msgs:
            return None
        # P1-6：超长对话放弃亲和（== 上限仍绑定，> 上限释放）
        if AFFINITY_MAX_MSGS > 0 and len(msgs) > AFFINITY_MAX_MSGS:
            if AFFINITY_DEBUG:
                log("affinity: skip %d msgs (> %d), letting the pool rotate"
                    % (len(msgs), AFFINITY_MAX_MSGS))
            return None
        # issue #136：只用首条 user 消息做亲和键。system 里常带每轮变化的运行时
        # 上下文，一旦把它算进去，长会话的亲和键会逐轮变化 -> 账号轮换 ->
        # 上游缓存整段丢失（面板上就是 98% ↔ 0% 来回跳）。
        head = [m for m in msgs
                if isinstance(m, dict) and str(m.get("role")) == "user"][:1]
        if not head:
            head = msgs[:1]
        blob = json.dumps(head, ensure_ascii=False,
                          sort_keys=True).encode("utf-8")
        return "pfx-" + hashlib.sha256(blob).hexdigest()[:16]
    except Exception:
        return None


def _anthropic_sys_src(payload):
    """Anthropic 入口的 system 来源标记（issue #55，写进 usage 行）。"""
    has_top = bool(str((payload or {}).get("system") or "").strip())
    n_msg = qoder_anthropic.count_msg_system(payload)
    mode = qoder_anthropic.msg_system_mode()
    if mode == "merge" and n_msg:
        return "top+msg" if has_top else "msg"
    if mode == "inline" and n_msg:
        return "top+inline" if has_top else "inline"
    return "top" if has_top else "none"


def prompt_fingerprint(messages, sys_src=None, n_msg_system=None):
    """Privacy-safe fingerprint of the outgoing prompt.

    Cache hits need a byte-identical prefix, so these hashes answer "is my
    prefix stable / is my conversation continuous?" without storing any text.
    """
    try:
        def h(obj):
            blob = json.dumps(obj, ensure_ascii=False,
                              sort_keys=True).encode("utf-8")
            return hashlib.sha256(blob).hexdigest()[:12]
        msgs = messages or []
        out = {"msgs_sha": h(msgs), "n_msgs": len(msgs)}
        # issue #55：把 system 的来源与条数写进指纹——「顶层 system 稳定、
        # messages 内 system 每轮都在变」这类问题不必再翻代码就能定位。
        if sys_src is not None:
            out["sys_src"] = str(sys_src)
        if n_msg_system is not None:
            out["n_msg_system"] = int(n_msg_system)
        if msgs:
            out["system_sha"] = h(msgs[0]) if msgs[0].get("role") == "system" else ""
            out["prefix_sha"] = h(msgs[:-1]) if len(msgs) > 1 else ""
        return out
    except Exception:
        return {}


LOG_BUFFER = deque(maxlen=2000)
_LOG_LOCK = threading.Lock()
_LOG_COUNTER = 0


def add_log_entry(msg, level=None, tag=None):
    global _LOG_COUNTER
    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    t_short = time.strftime("%H:%M:%S")
    msg_str = str(msg).rstrip()
    if not level:
        lower = msg_str.lower()
        if any(k in lower for k in ("error", "exception", "failed", "traceback",
                                    "errno", "fatal", "token_expire", "12153")):
            level = "ERROR"
        elif any(k in lower for k in ("warn", "warning", "retry", "timeout")):
            level = "WARN"
        else:
            level = "INFO"
    if not tag:
        lower = msg_str.lower()
        if "chat:" in lower or "chat done" in lower or "/v1/chat" in lower \
                or "/chat/completions" in lower or "responses" in lower:
            tag = "chat"
        elif "scheduler" in lower or "调度器" in lower:
            tag = "scheduler"
        elif "task" in lower or "任务" in lower or "签到" in lower \
                or "checkin" in lower or "福利" in lower:
            tag = "tasks"
        elif "account" in lower or "账号" in lower or "pool" in lower \
                or "imported" in lower:
            tag = "accounts"
        elif "model" in lower or "catalog" in lower or "模型" in lower:
            tag = "catalog"
        elif "auth" in lower or "token" in lower or "oauth" in lower:
            tag = "auth"
        elif "settings" in lower or "设置" in lower:
            tag = "settings"
        else:
            tag = "system"
    with _LOG_LOCK:
        _LOG_COUNTER += 1
        entry = {
            "id": _LOG_COUNTER,
            "ts": ts,
            "time": t_short,
            "level": level,
            "tag": tag,
            "msg": msg_str,
        }
        LOG_BUFFER.append(entry)
    return entry


def log(msg, level=None, tag=None):
    sys.stderr.write("[qd-proxy] %s %s\n" % (time.strftime("%H:%M:%S"), msg))
    sys.stderr.flush()
    add_log_entry(msg, level=level, tag=tag)



# issue #116：把宿主日志注入 anthropic 模块（它只 import 标准库，无法反向 import 本模块）
qoder_anthropic._bind_log(log)

def get_logs(limit=200, level="", tag="", search="", since_id=0):
    with _LOG_LOCK:
        items = list(LOG_BUFFER)
    if since_id > 0:
        items = [x for x in items if x["id"] > since_id]
    if level:
        items = [x for x in items if x["level"] == level.upper()]
    if tag:
        items = [x for x in items if x["tag"].lower() == tag.lower()]
    if search:
        s = search.lower()
        items = [x for x in items if s in x["msg"].lower() or s in x["tag"].lower()]
    total = len(items)
    if limit and limit > 0 and since_id == 0:
        items = items[-limit:]
    max_id = items[-1]["id"] if items else since_id
    return {"total": total, "logs": items, "max_id": max_id}


def clear_logs():
    with _LOG_LOCK:
        LOG_BUFFER.clear()

# Dynamic COSY model catalog and model resolution live in qoder_models.py.
from qoder_models import (  # noqa: E402,F401
    NON_CHAT_MODELS,
    NON_CHAT_PREFIXES,
    NON_CHAT_SUFFIXES,
    is_chat_model,
    CN_UI_ORDER,
    INTL_UI_ORDER,
    _LIVE_VOLATILE_FIELDS,
    _GENERATION_SPECIFIC_FIELDS,
    merge_catalog,
    LOCAL_CATALOG_VERSIONS,
    local_catalog_files,
    read_local_models,
    _MODELS_DISK_CACHE_TTL,
    _normalize_realm_name,
    _models_cache_path,
    _save_models_cache,
    _load_models_cache,
    _register_live_names,
    _LIVE_NAMES_SYNC_AT,
    _LIVE_NAMES_LOCK,
    _ensure_live_names,
    resolve_model_key,
    _UNKNOWN_MODEL_WARN_AT,
    _UNKNOWN_MODEL_WARN_LOCK,
    unknown_model_policy,
    resolve_request_model,
    _chat_display_model,
    _capture_model_identity,
    _OFFLINE_MODELS_TTL,
    _offline_models_cache,
    _offline_models_memo_get,
    fetch_models,
    fetch_models_merged,
    _realm_enabled_account_count,
    _get_cosy_session,
    read_dynamic_models,
    _parse_hhmm,
    off_peak_active_now,
    model_entry,
)

# Request/response normalization, sanitization and reasoning effort live in qoder_request_norm.py.
from qoder_request_norm import (  # noqa: E402,F401
    normalize_usage_for_client,
    clean_chunk,
    _strip_empty_fc,
    clean_responses_frame,
    normalize_roles,
    SANITIZE_FEATURES,
    SANITIZE_REWRITES,
    SANITIZE_HDR_RE,
    SANITIZE_BARE_HDR_RE,
    SANITIZE_KV_RE,
    has_fingerprint,
    sanitize_text,
    sanitize_content,
    sanitize_tool_calls,
    sanitize_messages,
    EFFORT_RANK,
    _EFFORT_OFF,
    supported_efforts,
    catalog_meta_for,
    default_effort,
    thinking_can_disable,
    normalize_reasoning_effort,
    reasoning_request,
    requested_effort,
    reasoning_extra_params,
    is_deepseek_model,
    is_kimi_model,
    KIMI_TOOL_PROTOCOL_PROMPT,
    _apply_kimi_tool_protocol,
    backfill_reasoning_content,
    TOOLCHOICE_NONE_DROPS_TOOLS,
    normalize_tool_choice,
    normalize_tools,
    translate_max_completion_tokens,
)

# ---------------------------------------------------------------------------
# 一键更新（面板按钮 -> 下载 release -> 校验 -> 备份 -> 替换 -> 自动重启）
# ---------------------------------------------------------------------------
def _sanitize_restart_argv(argv):
    """Strip one-shot secret bootstrap flags (--panel-password) before self-update restart."""
    out = []
    skip_next = False
    for arg in list(argv or []):
        if skip_next:
            skip_next = False
            continue
        s = str(arg)
        if s == "--panel-password":
            skip_next = True
            continue
        if s.startswith("--panel-password="):
            continue
        out.append(arg)
    return out


_LAUNCH_ARGV = list(sys.argv)                    # 更新后按原参数重启（原地剔除一次性口令参数）
_LAUNCH_ARGV[:] = _sanitize_restart_argv(_LAUNCH_ARGV)
APP_ROOT = os.path.dirname(os.path.abspath(__file__))
UPDATE_DISABLED = str(os.environ.get("QD_UPDATE_DISABLE") or "").strip().lower() \
    in ("1", "on", "true", "yes", "enable", "enabled")
_UPDATE_LOCK = threading.Lock()


def _update_allow_remote():
    return qoder_net_policy.env_bool("QD_UPDATE_ALLOW_REMOTE", default=False)


def _is_loopback(host):
    return qoder_net_policy.is_loopback_host(host)


# ---------------------------------------------------------------------------
# 面板关闭网关（POST /admin/shutdown）
#
# 与 /update/apply 同一套安全模型：面板会话 + 本机（QD_SHUTDOWN_ALLOW_REMOTE=1
# 放开）+ QD_SHUTDOWN_DISABLE=1 一键禁用，并要求请求体显式 confirm，
# 避免误点/脚本裸 POST 把网关关掉。
#
# HTTPServer.shutdown() 不能在运行 serve_forever 的同一线程调用（#156）。
# ThreadingHTTPServer 的请求工作线程并不是该线程，本身不会因此死锁。
# 为避免阻塞响应，仍由单独的 daemon 线程延迟调用
# shutdown()，让 serve_http_server 的 finally 正常走 server_close() 与
# atexit（pid 文件清理），与 SIGTERM 的收尾路径一致。
# ---------------------------------------------------------------------------
SHUTDOWN_DISABLED = str(os.environ.get("QD_SHUTDOWN_DISABLE") or "").strip().lower() \
    in ("1", "on", "true", "yes", "enable", "enabled")
_ACTIVE_SERVER = None                  # main() 里绑定；plan 用它判断可执行性
_ACTIVE_DROP_PID = None                 # main() 里绑定；强制退出/自更新重启前同步清理 PID
_SHUTDOWN_STARTED = False              # 一次进程只关一次（连点/并发去重）
_SHUTDOWN_LOCK = threading.Lock()


def _before_forced_exit():
    """Flush buffered usage summary, remove PID file and close listening socket before os._exit."""
    try:
        flush_usage_summary(force=True)
    except Exception:
        pass
    drop = _ACTIVE_DROP_PID
    if callable(drop):
        try:
            drop()
        except Exception:
            pass
    srv = _ACTIVE_SERVER
    if srv is not None:
        try:
            srv.socket.close()
        except Exception:
            pass


def _shutdown_allow_remote():
    return str(os.environ.get("QD_SHUTDOWN_ALLOW_REMOTE") or "").strip().lower() \
        in ("1", "on", "true", "yes", "enable", "enabled")


def shutdown_plan_info():
    """面板展示用的可执行性（不发请求、不关任何东西）。

    阻断原因同时给 code 与中文 reasons：code 供前端映射成可翻译文案，
    reasons 供 CLI / 直接读接口的调用方（不依赖面板 i18n）。
    """
    codes, reasons = [], []
    if SHUTDOWN_DISABLED:
        codes.append("disabled")
        reasons.append("已禁用（QD_SHUTDOWN_DISABLE=1）")
    if _SHUTDOWN_STARTED:
        codes.append("stopping")
        reasons.append("网关正在关闭")
    if _ACTIVE_SERVER is None:
        codes.append("no_listener")
        reasons.append("当前进程未持有监听器（可能是测试或子进程）")
    return {
        "can_shutdown": not reasons,
        "disabled": SHUTDOWN_DISABLED,
        "allow_remote": _shutdown_allow_remote(),
        "blocked_codes": codes,
        "blocked_reasons": reasons,
        "restart_hint": ("Windows: start-qoder-proxy.bat" if IS_WINDOWS
                         else "Linux/macOS: ./start-qoder-proxy.sh"),
    }


def schedule_shutdown(delay=0.4):
    """延迟关闭监听循环：先让响应的字节发出去，再优雅退出。

    返回 False 表示当前没有可关闭的监听器（调用方应回 409）。
    幂等：重复调用只会有一次关停（第二次起返回 False，避免连点起多个线程）。
    """
    global _SHUTDOWN_STARTED

    def _run():
        global _SHUTDOWN_STARTED
        time.sleep(delay)
        try:
            server.shutdown()
        except Exception as exc:
            # The listener can still be serving: permit an explicit retry.
            with _SHUTDOWN_LOCK:
                _SHUTDOWN_STARTED = False
            log("shutdown: server.shutdown() failed: %s" % exc, level="WARN",
                tag="system")

    with _SHUTDOWN_LOCK:
        if _SHUTDOWN_STARTED:
            return False
        server = _ACTIVE_SERVER
        if server is None:
            return False
        _SHUTDOWN_STARTED = True
        try:
            threading.Thread(target=_run, name="qd-shutdown", daemon=True).start()
        except Exception:
            _SHUTDOWN_STARTED = False
            raise
    return True


def update_plan_info():
    """一键更新的预检信息（不下载、不改文件）。"""
    cur = VERSION
    latest = ""
    err = ""
    lookup_failed = False
    try:
        latest = qoder_updater.latest_release().get("version") or ""
    except Exception as exc:
        err = str(exc)[:160]
        # GitHub 匿名限流 60 次/小时/IP：本函数每次都实时打 API，403 被吞掉后
        # 曾被渲染成「当前已是最新版本」（2026-11-11 看板自相矛盾）。
        # 查不到就回退到 /update/check 的缓存；仍拿不到才标记 lookup_failed。
        try:
            cached = check_for_update()
        except Exception:
            cached = None
        if isinstance(cached, dict):
            latest = str(cached.get("latest") or "").strip().lstrip("vV")
            err = err or str(cached.get("error") or "")
        if not latest:
            lookup_failed = True
    has = bool(latest) and version_tuple(latest) > version_tuple(cur)
    return {
        "ok": True,
        "current": cur,
        "latest": latest,
        "has_update": has,
        "lookup_failed": lookup_failed,
        "container": qoder_updater._in_container(),
        "disabled": UPDATE_DISABLED,
        "can_apply": bool(has) and not UPDATE_DISABLED,
        "state": qoder_updater.state(),
        "error": err,
    }


def apply_update_now(tag=None):
    """执行更新（阻塞）；成功后调用方负责触发重启。"""
    with _UPDATE_LOCK:
        return qoder_updater.apply_update(APP_ROOT, tag=tag)

# 进程级启动时间：/health 回给外部（issue #89：判断「跑的是不是新版本」）
STARTED_AT = time.time()


def _pid_alive(pid):
    """PID 是否还活着（跨平台；权限不足视为活着）。"""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    if pid == os.getpid():
        return True
    if os.name == "nt":
        # Windows 上 signal.CTRL_C_EVENT == 0，os.kill(pid, 0) 会向共享控制台
        # 广播 Ctrl+C 而不是探测存活，必须改用 Win32 OpenProcess + GetExitCodeProcess。
        if pid > 0xFFFFFFFF:
            return False
        try:
            import ctypes
            from ctypes import wintypes
            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            STILL_ACTIVE = 259
            ERROR_ACCESS_DENIED = 5
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            kernel32.OpenProcess.restype = wintypes.HANDLE
            kernel32.GetExitCodeProcess.argtypes = [
                wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD),
            ]
            kernel32.GetExitCodeProcess.restype = wintypes.BOOL
            kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
            kernel32.CloseHandle.restype = wintypes.BOOL
            handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
            if not handle:
                return ctypes.get_last_error() == ERROR_ACCESS_DENIED
            try:
                exit_code = wintypes.DWORD()
                if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                    return True
                return exit_code.value == STILL_ACTIVE
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except OSError:
        return False
    except Exception:
        return False


def classify_existing_instance(existing, pid_alive=None):
    """判断 /health 的应答者属于哪种情况（issue #89）。

    返回 "foreign" / "healthy" / "stale" / "none"：
      · foreign  —— 同端口上是别的服务（service 字段不对或没有 accounts）
      · healthy  —— 真的是一个活着的 qd-proxy
      · stale    —— 应答来自**正在退出**的旧实例（pid 已不存在），不该拦启动
      · none     —— 没人应答
    """
    if not isinstance(existing, dict):
        return "none"
    if existing.get("service") not in (None, "qoder-proxy") \
            or "accounts" not in existing:
        return "foreign"
    alive = pid_alive or _pid_alive
    pid = existing.get("pid")
    if pid and not alive(pid):
        return "stale"
    return "healthy"


# ---------------------------------------------------------------------------
# 项目新版本检测（对比 GitHub 最新 release；结果缓存 6 小时）
# ---------------------------------------------------------------------------
UPDATE_CHECK_URL = ("https://api.github.com/repos/winter-maple/"
                    "qoder2api/releases/latest")
UPDATE_CHECK_TTL = 6 * 3600
_UPDATE_CACHE_LOCK = threading.Lock()
_update_cache = {"at": 0.0, "data": None}


def version_tuple(value):
    """'v1.2.3' -> (1, 2, 3)；容忍前缀与不足位数。"""
    out = []
    for chunk in str(value or "").lstrip("vV").split("."):
        digits = ""
        for ch in chunk:
            if ch.isdigit():
                digits += ch
            else:
                break
        out.append(int(digits or 0))
    while len(out) < 3:
        out.append(0)
    return tuple(out[:3])


def check_for_update(force=False):
    """检查项目是否有新版本（对比当前 VERSION 与 GitHub 最新 release）。

    返回 {ok, current, latest, has_update, url, published_at, name, checked_at, error}
    网络不可用/被墙时 ok=False + error，看板据此显示"检查失败"而不是误报。
    """
    now = time.time()
    with _UPDATE_CACHE_LOCK:
        cached = _update_cache.get("data")
        if cached and not force and now - _update_cache.get("at", 0) < UPDATE_CHECK_TTL:
            return cached
    info = {"ok": False, "current": VERSION, "latest": "", "has_update": False,
            "url": "", "published_at": "", "name": "", "checked_at": int(now),
            "error": ""}
    try:
        url = validate_public_http_url(UPDATE_CHECK_URL)
        req = urllib.request.Request(url, headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": "qoder-proxy-update-check",
        })
        with urllib.request.urlopen(req, timeout=8) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        tag = str(data.get("tag_name") or "").strip()
        info.update({
            "ok": True,
            "latest": tag,
            "url": str(data.get("html_url") or ""),
            "published_at": str(data.get("published_at") or ""),
            "name": str(data.get("name") or ""),
            "has_update": bool(tag) and version_tuple(tag) > version_tuple(VERSION),
        })
    except Exception as exc:
        info["error"] = str(exc)[:160]
    with _UPDATE_CACHE_LOCK:
        _update_cache.update({"at": now, "data": info})
    return info

# Qoder request body construction and tool-history shaping live in qoder_body_builder.py.
from qoder_body_builder import (  # noqa: E402,F401
    MAX_UPSTREAM_BODY_BYTES,
    STRUCTURED_TOOL_HISTORY_WHITELIST,
    TOOL_RESULT_KEEP_DEFAULT,
    _STRUCTURED_LOG_ONCE,
    _TOOL_RESULT_SHRINK_MARGIN,
    _current_turn_start,
    _default_test_model,
    _flatten_content_text,
    _is_complete_json,
    _keep_toplevel_images,
    _quota_hint,
    _shrink_tool_result,
    _structured_mode,
    _structured_realms,
    _tool_ids_ok,
    _tool_result_keep_chars,
    _tool_result_scope,
    build_qoder_body,
    flatten_messages,
    structured_tool_history_enabled,
)


# Upstream error policy, queue/risk/host health, retry and limit caches live in qoder_upstream_policy.py.
from qoder_upstream_policy import (  # noqa: E402,F401
    CHECKIN_MIN_GAP,
    CONVERSATION_SHARE,
    EMPTY_UPSTREAM_STREAM_MESSAGE,
    ERROR_COOLDOWN_WAIT_MAX,
    PayloadTooLarge,
    QUEUE_MAX_ROUNDS,
    QUEUE_MODE,
    QUEUE_MSG_FAIL_ZH,
    QUEUE_MSG_WAIT_ZH,
    QUEUE_WAIT_BUDGET_SECS,
    QUEUE_WAIT_JITTER_SECS,
    QUEUE_WAIT_MAX_SECS,
    RISK_STATS,
    RateLimited,
    TOOL_ECHO_MODE,
    TRANSIENT_HTTP_CODES,
    TRANSIENT_MAX_RETRIES,
    UpstreamQueued,
    _AUTH_LIKE_CODE_RE,
    _BYOK_ENTERPRISE_SCENE,
    _CLIENT_FAULT_MARKERS,
    _CLOCK_SKEW,
    _CLOCK_SKEW_LOCK,
    _CONTENT_POLICY_MARKERS,
    _CONTEXT_LIMIT_MARKERS,
    _CONVERSATIONS,
    _CONV_LOCK,
    _CONV_MAX_ENTRIES,
    _CONV_TTL_SECS,
    _DAILY_CLIENT_HINT,
    _HOST_DEMOTE_GEN,
    _HOST_DEMOTE_MAX_TTL,
    _HOST_DEMOTE_TTL,
    _HOST_DEMOTE_LOCK,
    _HOST_DEMOTE_MAX,
    _HOST_DEMOTE_STREAK,
    _HOST_DEMOTE_UNTIL,
    _HOST_PROBE_INFLIGHT,
    _MAX_OUT_LIMITS,
    _MAX_OUT_LIMITS_LOCK,
    _MAX_OUT_LIMIT_TTL,
    _MAX_TOKENS_RANGE_RE,
    _MODEL_REJECTION_DETAIL,
    _NON_AUTH_ERROR_TYPES,
    _QUALITY_CACHE,
    _QUALITY_LOCK,
    _QUEUED_CLIENT_HINT,
    _QUEUE_OBSERVATIONS,
    _QUEUE_OBSERVATION_GAP,
    _QUEUE_OBSERVATION_LIMIT,
    _QUEUE_OBSERVATION_LOCK,
    _QUEUE_OBSERVATION_TTL,
    _QUOTA_112_COOLDOWN,
    _QUOTA_CLIENT_HINT,
    _REQUEST_FAULT_MARKERS,
    _RISK_LOCK,
    _alt_realm_ready,
    _as_rate_limited_for_queue,
    _catalog_max_output_tokens,
    _client_error_status,
    _context_token_count,
    _conversation_key_from_history,
    _conversation_window_key,
    _envelope_queue_action,
    _envelope_queue_wait,
    _envelope_retry_wait,
    _exc_http_status,
    _friendly_net_error,
    _handle_envelope_account_cooldown,
    _in_container,
    _is_attachment_limit_fault,
    _is_context_limit_fault,
    _is_empty_upstream,
    _is_first_token_timeout,
    _is_image_conversion_timeout,
    _is_paid_confirm_required,
    _is_request_fault,
    _is_transient_transport,
    _is_transient_upstream,
    _is_upstream_model_rejection,
    _load_max_out_limits,
    _max_out_limits_path,
    _measure_clock_skew,
    _model_context_snapshot,
    _neutralize_auth_codes,
    _note_gateway_host_failure,
    _note_gateway_host_failure_locked,
    _note_gateway_host_success,
    _note_quota_cooldown,
    _order_gateway_hosts,
    _passthrough_params_enabled,
    _peek_or_none,
    _prepend,
    _probe_gateway_tcp,
    _queue_budget,
    _queue_observation_prune,
    _queue_scope,
    _queue_wait_seconds,
    _quota_cooldown,
    _realm_ready_total,
    _reset_gateway_host_health,
    _resolve_upstream_key_safe,
    _save_max_out_limits,
    _short_error_cooldown_wait,
    _start_gateway_host_probe,
    _take_image_retry,
    _take_paid_confirm_retry,
    _to_int_status,
    aggregate_with_envelope_retry,
    anthropic_thinking_mode,
    auto_confirm_paid_enabled,
    clamp_max_tokens,
    conversation_identity,
    env_report,
    extract_session_key,
    friendly_upstream_error,
    learn_max_output_limit,
    load_persisted_outbound_proxy,
    max_output_limit,
    model_context_override,
    note_queue_observation,
    note_risk,
    quality_snapshot,
    queue_fields,
    queue_mode,
    queue_observation_snapshot,
    realm_model_throttled,
    retry_after_seconds,
    risk_snapshot,
    should_retry_envelope,
    tool_echo_mode,
    visible_queue_acquire,
)

_ADMIN_JOBS = qoder_admin.JobRegistry()

# Team/enterprise traffic lease guard and open_upstream transport live in qoder_upstream_client.py.
from qoder_upstream_client import (  # noqa: E402,F401
    _ADAPTIVE_THROTTLE,
    _CLIENT_CTX,
    _TEAM_GUARD_LOG,
    _TEAM_GUARD_LOG_LOCK,
    _TeamLeaseResp,
    _abort_upstream,
    _inference_realm,
    _is_team_account,
    _pop_pending_soft_lease,
    _team_acquire,
    _team_guard_mode,
    _team_guard_on,
    _team_max_concurrency,
    _team_min_gap,
    _team_note_client,
    _team_release,
    _traffic_guard_mode,
    open_upstream,
)

# Local hosted web tools helpers and WebToolsRoutesMixin live in qoder_web_tools.py.
from qoder_web_tools import (  # noqa: E402,F401
    WEB_TOOLS_MAX_ROUNDS,
    WebToolsRoutesMixin,
    _chat_chunks,
    _chat_chunks_iter,
    builtin_web_tool_names,
    rewrite_web_tools,
    web_tools_enabled,
    web_tools_settings_view,
)


# Upstream SSE framing, heartbeat pump, inner-error metrics and aggregation live in qoder_stream.py.
from qoder_stream import (  # noqa: E402,F401
    UpstreamStreamError,
    _INNER_ERR_LOCK,
    _INNER_ERR_STATS,
    _SSE_EXCEED_QUOTA_PREFIX,
    _SSE_NOTIFICATIONS_PREFIX,
    _SSE_NOT_EXCEED_QUOTA,
    _handle_sse_control_frame,
    _inner_error_kind,
    _upstream_stream_source,
    aggregate_stream,
    inner_error_snapshot,
    iter_inner_sse,
    note_inner_upstream_error,
    sse_with_heartbeat,
)

def local_ip_addresses():
    """Every non-loopback IPv4 address this machine answers on."""
    found = []
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if ip not in found and not ip.startswith("127."):
                found.append(ip)
    except Exception:
        pass
    if not found:
        try:
            probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            probe.connect(("8.8.8.8", 80))
            found.append(probe.getsockname()[0])
            probe.close()
        except Exception:
            pass
    return found



# Responses API translation and SSE streaming live in qoder_responses.py.
from qoder_responses import (  # noqa: E402,F401
    _clean_cache_control,
    _content_has_cache_control,
    _flatten_content,
    CUSTOM_TOOL_HINT,
    _UNSUPPORTED_TOOL_LOCK,
    _UNSUPPORTED_TOOL_LOG,
    _log_unsupported_tool,
    _is_custom_tool,
    _NS_MAX_DEPTH,
    _NS_CHILD_KEYS,
    _tool_declared_name,
    _is_namespace_tool,
    _flatten_ns_tools,
    _additional_tools_from_input,
    _responses_tool_declarations,
    _stamp_tool_namespace,
    custom_tool_names,
    _downgrade_custom_tool,
    _tools_for_chat,
    _unwrap_custom_input,
    _RESPONSES_IGNORED_ONCE,
    _note_ignored_responses,
    responses_to_chat,
    _responses_usage,
    _response_model_identity,
    _RESPONSES_INCOMPLETE_REASONS,
    chat_to_response,
    stream_responses_events,
    _responses_completed_quiet,
    _responses_failed_frame,
)

# ---------------------------------------------------------------------------
# HTTP layer
# ---------------------------------------------------------------------------
def _http_client_timeout():
    raw = os.environ.get("QD_HTTP_CLIENT_TIMEOUT")
    if raw is None or not str(raw).strip():
        return 60.0
    try:
        val = float(raw)
        return val if val > 0 else None
    except ValueError:
        return 60.0


from qoder_admin_routes import AdminRoutesMixin  # noqa: E402
from qoder_inference_routes import InferenceRoutesMixin  # noqa: E402


class Handler(AdminRoutesMixin, InferenceRoutesMixin, WebToolsRoutesMixin, BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    # Bound idle HTTP/1.1 keep-alive / stalled client sockets so they cannot pin
    # OS worker threads indefinitely.
    timeout = _http_client_timeout()
    # Which configured API key the caller used, set by _key_ok(). Its bound
    # realm decides the upstream exit for this request alone.
    key_entry = None

    def parse_request(self):
        self._idle_keepalive = False
        return super(Handler, self).parse_request()

    def handle(self):
        self._idle_keepalive = False
        try:
            self.close_connection = True
            self.handle_one_request()
            while not self.close_connection:
                self._idle_keepalive = True
                self.handle_one_request()
        except (ConnectionResetError, BrokenPipeError, ConnectionAbortedError,
                socket.timeout, TimeoutError):
            pass

    def finish(self):
        try:
            super(Handler, self).finish()
        except (ConnectionResetError, BrokenPipeError, ConnectionAbortedError,
                socket.timeout, TimeoutError):
            pass

    def log_error(self, fmt, *args):
        # Normal idle HTTP/1.1 keep-alive expiration should not spam gateway logs.
        if fmt == "Request timed out: %r" and getattr(self, "_idle_keepalive", False):
            return
        super(Handler, self).log_error(fmt, *args)

    server_version = "qd-proxy/" + VERSION

    def log_message(self, fmt, *args):
        # 静默看板高频轮询的正常 200 GET，异常状态与业务操作照常记录。
        try:
            req_path = (getattr(self, "path", None)
                        or (args[0] if args else "")).split("?")[0]
            if req_path == "/favicon.ico":
                return           # 浏览器自动请求的 404 不刷屏
            status_code = int(args[1]) if len(args) > 1 \
                and str(args[1]).isdigit() else 200
            if status_code < 400 and getattr(self, "command", "GET") == "GET":
                quiet_prefixes = (
                    "/logs", "/usage", "/accounts", "/scheduler",
                    "/health", "/panel/status", "/realm",
                )
                if any(req_path == p or req_path.startswith(p + "/")
                       for p in quiet_prefixes):
                    return
        except Exception:
            pass
        # Do not log a raw request target: even unsupported credential
        # parameters can contain secrets copied from an older client or script.
        if args and isinstance(args[0], str) and "?" in args[0]:
            first = args[0].split(" ", 2)
            if len(first) == 3:
                first[1] = first[1].split("?", 1)[0]
                args = (" ".join(first), *args[1:])
        log(fmt % args)

    def _send_cors_headers(self, preflight=False):
        origin = (self.headers.get("Origin") or "").strip() if getattr(self, "headers", None) else ""
        allowed = cors_allowed_origin(self.path, origin)
        if not allowed:
            return
        self.send_header("Access-Control-Allow-Origin", allowed)
        if allowed != "*":
            self.send_header("Vary", "Origin")
        if preflight:
            self.send_header(
                "Access-Control-Allow-Headers",
                "Authorization, Content-Type, X-API-Key, X-Realm, X-QD-Context, "
                "anthropic-version, anthropic-beta",
            )
            self.send_header("Access-Control-Allow-Methods",
                             "GET, POST, PUT, PATCH, DELETE, OPTIONS")

    def _sse_begin(self):
        """开始一个 HTTP/1.1 SSE 流：用 chunked 编码，保持连接可复用。

        之前用 `Connection: close` + 裸写字节：客户端（连接池型 harness）
        会把该连接视为可复用，下一次请求落在已半关闭的连接上，表现为
        “一直重连 / 连不上”。改为 chunked 后，流结束发 0 长度的终止块，
        连接保持 keep-alive，可安全复用。
        """
        if getattr(self, "_chunked", False):
            return          # 幂等：排队可视化会提前开流，后续调用不能重复发头
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Transfer-Encoding", "chunked")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        realm_used = getattr(self, "realm_used", "") or ""
        if realm_used:
            # #26：流式响应同样标注实际出口 + 原因
            self.send_header("X-Qoder-Realm", realm_used)
            realm_reason = getattr(self, "realm_reason", "") or ""
            if realm_reason:
                self.send_header("X-Qoder-Realm-Reason", realm_reason)
        self._send_cors_headers()
        self.end_headers()
        self._chunked = True

    def _sse_write(self, data):
        """按 chunked 编码写一段数据（data: bytes）。"""
        if not data:
            return
        if not getattr(self, "_chunked", False):
            # 理论上不会发生；保守回退成裸写
            self.wfile.write(data)
            self.wfile.flush()
            return
        self.wfile.write(("%x\r\n" % len(data)).encode("ascii"))
        self.wfile.write(data)
        self.wfile.write(b"\r\n")
        self.wfile.flush()

    def _sse_end(self):
        """结束 chunked 流（写 0 长度终止块），连接保持可复用。"""
        if not getattr(self, "_chunked", False):
            return
        try:
            self.wfile.write(b"0\r\n\r\n")
            self.wfile.flush()
        except Exception:
            pass
        self._chunked = False

    def _queue_notice(self, flavor, info):
        """排队提示帧（issue #87 visible 模式）。

        先用 SSE 注释心跳保活，再发一条**客户端可读**的排队状态：
        chat 走 `qoder_queue` 字段；responses 走 `response.qoder_queue` 事件；
        anthropic 走 `ping` 事件（带 qoder_queue 附加字段，客户端会忽略未知键）。
        """
        self._sse_write(b": ping\n\n")
        if flavor == "anthropic":
            self._sse_write(("event: ping\ndata: "
                             + json.dumps({"type": "ping", "qoder_queue": info},
                                          ensure_ascii=False) + "\n\n").encode("utf-8"))
        elif flavor == "responses":
            self._sse_write(("event: response.qoder_queue\ndata: "
                             + json.dumps({"type": "response.qoder_queue",
                                           "sequence_number": 0,
                                           "qoder_queue": info},
                                          ensure_ascii=False) + "\n\n").encode("utf-8"))
        else:
            self._sse_write(("data: " + json.dumps(
                {"id": "chatcmpl-qoder-queue",
                 "object": "chat.completion.chunk",
                 "created": int(time.time()),
                 "model": info.get("model") or "",
                 "choices": [{"index": 0, "delta": {"content": ""},
                              "finish_reason": None}],
                 "qoder_queue": info}, ensure_ascii=False) + "\n\n").encode("utf-8"))

    def _queue_error_frame(self, flavor, message, waited, budget):
        """排队超预算（visible 模式）：给明确的中文错误，而不是静默断开。"""
        info = {"message": message, "waited_seconds": int(waited),
                "budget_seconds": int(budget), "code": "upstream_queued"}
        if flavor == "anthropic":
            self._sse_write(("event: error\ndata: " + json.dumps(
                {"type": "error", "error": {"type": "overloaded_error",
                                            "message": message},
                 "qoder_queue": info}, ensure_ascii=False) + "\n\n").encode("utf-8"))
        elif flavor == "responses":
            self._sse_write(("event: response.failed\ndata: " + json.dumps(
                {"type": "response.failed",
                 "response": {"status": "failed",
                              "error": {"code": "upstream_queued",
                                        "message": message}},
                 "qoder_queue": info}, ensure_ascii=False) + "\n\n").encode("utf-8"))
        else:
            self._sse_write(("data: " + json.dumps(
                {"error": {"message": message, "type": "upstream_queued",
                           "code": 503}, "qoder_queue": info},
                ensure_ascii=False) + "\n\n").encode("utf-8"))
            self._sse_write(b"data: [DONE]\n\n")

    def _wait_for_upstream_retry(self, seconds, info=None, flavor="chat"):
        """重开上游前的等待（issue #178）。

        info 为 None：还没向客户端提交响应，静默等一小段（瞬时错误的退避）。
        info 非空：可见模式的排队等待——先把流开起来发一条排队提示，等待期间
        每 5 秒发一次心跳，避免客户端/中间代理因空闲把连接掐断。
        返回 False 表示等待期间客户端已断开，此时不应再发上游请求。
        """
        try:
            seconds = max(0.0, float(seconds))
        except (TypeError, ValueError):
            seconds = 0.0
        try:
            if info is not None:
                self._queue_notice(flavor, info)
            if not getattr(self, "_chunked", False):
                time.sleep(seconds)
                return True
            whole, rest = divmod(seconds, 5.0)
            for _ in range(int(whole)):
                time.sleep(5.0)
                self._sse_write(b": ping\n\n")
            if rest:
                time.sleep(rest)
            return True
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            return False

    def _json(self, code, obj, extra_headers=None):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        for _k, _v in (extra_headers or {}).items():
            self.send_header(str(_k), str(_v))
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        realm_used = getattr(self, "realm_used", "") or ""
        if realm_used:
            # #26：本次**实际出口**（自动路由后可能与请求开始时不同）
            self.send_header("X-Qoder-Realm", realm_used)
            realm_reason = getattr(self, "realm_reason", "") or ""
            if realm_reason:
                self.send_header("X-Qoder-Realm-Reason", realm_reason)
        self._send_cors_headers()
        self.end_headers()
        self.wfile.write(body)

    def _drain_small_unread_body(self, limit=65536):
        """Drain small unread Content-Length body before closing on early error (avoids Windows TCP RST 10053)."""
        if getattr(self, "_body_consumed", False):
            return
        if getattr(self, "command", None) not in ("POST", "PUT", "PATCH", "DELETE"):
            return
        hdrs = getattr(self, "headers", None)
        rfile = getattr(self, "rfile", None)
        if not hdrs or rfile is None:
            return
        te = str(hdrs.get("Transfer-Encoding") or "").lower()
        if "chunked" in te:
            return
        raw_cl = str(hdrs.get("Content-Length") or "").strip()
        if not raw_cl or not re.fullmatch(r"[0-9]+", raw_cl):
            return
        cl = int(raw_cl)
        if 0 < cl <= limit:
            try:
                rfile.read(cl)
                self._body_consumed = True
            except Exception:
                pass

    def _error(self, code, message, err_type="server_error", retry_after=None, *, close_connection=False):
        code = _client_error_status(code, err_type)   # issue #137
        extra = {"Retry-After": int(retry_after)} if retry_after else {}
        if close_connection:
            self._drain_small_unread_body()
            self.close_connection = True
            extra["Connection"] = "close"
        self._json(code, {"error": {"message": message, "type": err_type,
                                    "code": code}}, extra_headers=extra or None)
        if close_connection:
            try:
                if getattr(self, "wfile", None) is not None:
                    self.wfile.flush()
                conn = getattr(self, "connection", None)
                if conn is not None and hasattr(conn, "shutdown"):
                    conn.shutdown(socket.SHUT_WR)
            except Exception:
                pass

    def _unknown_path_error(self, path):
        """404，并针对最常见的「接入地址填错」给出可执行提示。

        聚合网关（new-api / one-api 等）配渠道时最常见的两类错：
          · base URL 里已经带了 /v1，客户端又拼一次 -> /v1/v1/chat/completions；
          · 把 OpenAI 的路径整段填进 base URL -> /v1/chat/completions/v1/chat/completions。
        这两类以前只会得到一句 not found，很难自证；现在直接把原因写进错误体并记 WARN。
        """
        p = str(path or "")
        hint = ""
        if p.count("/v1") > 1:
            hint = ("base URL 里已经带了 /v1，客户端又拼了一次；把渠道地址填成 "
                    "http://<host>:8790（不带 /v1）即可")
        elif p.rstrip("/").endswith("/v1/chat/completions") and p.count("/") > 3:
            hint = "base URL 填成了完整接口路径；只需填 http://<host>:8790"
        try:
            log("404 unknown path: %s%s"
                % (p, (" — " + hint) if hint else ""),
                level="WARN", tag="http")
        except Exception:
            pass
        return self._error(404, "not found: %s%s" % (p, (" — " + hint) if hint else ""),
                           "invalid_request_error",
                           close_connection=(getattr(self, "command", None) in ("POST", "PUT", "PATCH", "DELETE")))

    def _rate_limited(self, exc):
        """429 with Retry-After, so clients back off instead of hammering."""
        wait = max(1, int(getattr(exc, "wait", 60) or 60))
        body = json.dumps({
            "error": {
                "message": ("upstream rate limit reached for this model; "
                            "retry in %ds" % wait)
                + ((" - " + _neutralize_auth_codes(exc.detail[:200]))   # issue #137
                   if getattr(exc, "detail", "") else ""),
                "type": "rate_limit_error",
                "code": 429,
                "retry_after": wait,
            }
        }, ensure_ascii=False).encode("utf-8")
        self.send_response(429)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Retry-After", str(wait))
        self._send_cors_headers()
        self.end_headers()
        self.wfile.write(body)

    def _download(self, filename, obj):
        """Send a JSON document as a browser download.

        Content-Disposition is quoted because the filename is generated from
        user-controlled parts (the realm filter) and could otherwise break the
        header or allow a response-splitting attempt.
        """
        body = json.dumps(obj, ensure_ascii=False, indent=2).encode("utf-8")
        safe = re.sub(r'[^A-Za-z0-9._-]', "_", str(filename))[:120] \
            or "export.json"
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Disposition",
                         'attachment; filename="%s"' % safe)
        self.send_header("Cache-Control", "no-store")
        self._send_cors_headers()
        self.end_headers()
        self.wfile.write(body)

    def _supplied_key(self):
        """Read inference credentials from headers only, never a URL."""
        supplied = (self.headers.get("Authorization") or "").removeprefix(
            "Bearer ").strip()
        if supplied:
            return supplied
        # Anthropic 客户端（Claude Code 等）用 x-api-key 头，而不是
        # Authorization: Bearer —— 漏掉这一路回退会让 /v1/messages 全量 401。
        return (self.headers.get("x-api-key") or "").strip()

    def _key_ok(self):
        """True when the request carries a right key (or no key is needed)."""
        # 面板会话同时解锁管理 API，浏览器无需在 localStorage 存 API key；
        # 若请求显式携带了合法 API Key，则始终绑定其 key_entry 以遵守该 Key 的区域与模型白名单，
        # 同时防止 keep-alive 复用连接时残留上一个请求的 key_entry。
        supplied = self._supplied_key()
        self.key_entry = identify_key(supplied) if supplied else None
        if self._panel_ok():
            return True
        if self.key_entry:
            return True
        if not auth_required():
            return True
        return False

    def _key_realm(self):
        """Realm bound to the key this request used, or "" when unbound."""
        return (self.key_entry or {}).get("realm") or ""

    def _key_id_for_usage(self):
        """usage 行归属用的 API key 标识（panel 分配的 id / legacy / launcher）。

        只取 `key_entry["id"]`——它是 panel 生成的稳定 id，**绝不含明文 key**
        （本仓红线）；无 key（面板会话 / 未开鉴权）时返回空串，调用方据此不写该键。
        """
        return str((self.key_entry or {}).get("id") or "")

    def _cross_realm_error(self, model, realm):
        """解释模型/出口错配，替代上游晦涩的 403。"""
        if not realm or not model:
            return ""
        owner = exclusive_realm(model)
        if not owner or owner == realm:
            return ""
        name = (self.key_entry or {}).get("name") or "当前 Key"
        served = "国内版" if owner == "cn" else "国际版"
        used = "国内版" if realm == "cn" else "国际版"
        return ("模型 %s 只在%s提供，但「%s」绑定的是%s出口。"
                "请改用对应出口的 Key，或把该 Key 的出口改为「跟随面板切换」。"
                % (model, served, name, used))

    def _banned_model_error(self, model, realm=None):
        """P1-4 全局封禁：命中即返回文案（不碰上游、不扣任何点数）。"""
        if not is_model_banned(model, realm=realm):
            return ""
        return banned_model_message(model)

    def _key_model_error(self, model, realm=None):
        """P1-4 每 Key 模型白名单：在请求到达上游之前拒绝。

        未设 models 的 Key 不受限（空列表 = 不限制），因此这是 no-op，
        除非管理员显式配置了限制。与 /v1/models 过滤共享同一套规范名集合
        （原名 / 上游 key / 显示名 / 别名），确保广告出的模型必然可调。
        """
        entry = getattr(self, "key_entry", None)
        if not entry:
            return ""
        if not qoder_settings._clean_model_patterns(entry.get("models")):
            return ""
        cands = _model_names_for_gate(model, realm=realm, include_raw_on_resolve=False)
        if cands and any(qoder_settings.key_allows_model(entry, cand) for cand in cands):
            return ""
        return key_model_message(entry, model)

    def _filter_models_for_request(self, items):
        """按全局 banned_models 与当前 Key 的 models 白名单过滤 /v1/models 清单。"""
        entry = getattr(self, "key_entry", None)
        has_key_limit = bool(entry and qoder_settings._clean_model_patterns(entry.get("models")))
        try:
            banned = qoder_settings.banned_models(ACCOUNTS_DIR)
        except Exception:
            banned = []
        if not has_key_limit and not banned:
            return items
        filtered = []
        for item in items:
            names = _model_entry_names(item)
            if banned and any(fnmatch.fnmatchcase(n.lower(), p) for n in names for p in banned):
                continue
            if has_key_limit and not any(qoder_settings.key_allows_model(entry, n) for n in names):
                continue
            filtered.append(item)
        return filtered

    def _model_precheck(self, model, realm):
        """模型级前置拒绝（统一落点，全部在 open_upstream 之前）。

        顺序：跨区错配[既有] -> 全局封禁[P1-4] -> Key 白名单[P1-4]。
        三处请求入口（chat / responses / anthropic messages）**共用本方法**——
        新增入口必须一并挂上，否则会出现「chat 被拦、别的协议绕过」的缺口。
        """
        blocked = (self._cross_realm_error(model, realm)
                   or self._banned_model_error(model, realm)
                   or self._key_model_error(model, realm))
        if blocked:
            return blocked
        # Fail before opening a billed request, including web-tools/bridges.
        try:
            resolved = resolve_request_model(model, realm=realm)
        except ValueError as exc:
            return str(exc)
        # Re-check permissions if an unknown model fell back (e.g. QD_UNKNOWN_MODEL=auto).
        raw_str = str(model or "").strip()
        if resolved and resolved.lower() != raw_str.lower():
            blocked = (self._cross_realm_error(resolved, realm)
                       or self._banned_model_error(resolved, realm)
                       or self._key_model_error(resolved, realm))
            if blocked:
                return blocked
        return None

    def _apply_context_header(self, target):
        """把 X-QD-Context 请求头写进将传给 build_qoder_body 的 payload（#106）。

        先无条件清掉 body 里的同名键：客户端不能靠伪造 _qd_context 提窗；
        只有 HTTP 头能设置。值可为 1M/400K/200K（对照官方 context_config）
        或正整数 token 数，非法值在 model_context_override 里统一忽略并告警。
        """
        try:
            if isinstance(target, dict):
                target.pop("_qd_context", None)
                hdr = str(self.headers.get("X-QD-Context") or "").strip()[:12]
                if hdr:
                    target["_qd_context"] = hdr
        except Exception:
            pass

    def _request_realm(self, explicit=None):
        """Pick the upstream exit for this request.

        Priority: an explicit ?realm= argument, then the realm bound to the
        API key, then the X-Realm header / ?realm= query, and finally the
        global switch. Returning None lets open_upstream() fall back to
        model-based detection.
        """
        if explicit:
            return _normalize_realm_name(explicit)
        bound = self._key_realm()
        if bound:
            return _normalize_realm_name(bound)
        header = self.headers.get("X-Realm")
        if header:
            return _normalize_realm_name(header)
        try:
            q_val = parse_qs(urlparse(self.path).query).get("realm", [None])[0]
            return _normalize_realm_name(q_val)
        except Exception:
            return None

    def _authorized(self):
        if self._key_ok():
            _CLIENT_CTX.key_entry = getattr(self, "key_entry", None)
            return True
        if getattr(self, "command", None) == "POST":
            # The request body has not been consumed. Do not parse it as the
            # next request line on a persistent connection.
            self._error(401, "invalid api key", "invalid_request_error", close_connection=True)
        else:
            self._error(401, "invalid api key", "invalid_request_error")
        return False

    # ---- web panel access ----
    def _panel_token(self):
        """Session token from the X-Panel-Token header.

        Deliberately header-only: a token in the query string leaks through
        browser history, the Referer header and any reverse-proxy access log.
        """
        tok = (self.headers.get("X-Panel-Token") or "").strip()
        if tok:
            return tok
        return qoder_wb_compat.extract_cookie_token(self.headers)

    def _panel_ok(self):
        token = self._panel_token()
        if not token:
            return False
        binding = qoder_settings.panel_password_binding(ACCOUNTS_DIR)
        return bool(binding and PANEL.valid(token, binding))

    def _client_is_loopback(self):
        """agents 写配置只信 loopback：改的是网关本机的文件。"""
        try:
            host = self.client_address[0]
            return ipaddress.ip_address(host).is_loopback
        except Exception:
            return False

    def _has_proxy_forward_headers(self):
        """True if the request carries any reverse-proxy forwarding provenance header."""
        hdrs = getattr(self, "headers", None)
        if not hdrs:
            return False
        names = ("Forwarded", "X-Forwarded-For", "X-Real-IP", "CF-Connecting-IP")
        if isinstance(hdrs, dict):
            low = {str(k).lower() for k in hdrs.keys()}
            return any(n.lower() in low for n in names)
        return any(name in hdrs for name in names)

    def _client_is_direct_loopback(self):
        """Direct loopback caller with no reverse-proxy forwarding headers."""
        return self._client_is_loopback() and not self._has_proxy_forward_headers()

    @staticmethod
    def _is_panel_route(path):
        """Management endpoints shown in the web panel.

        Model listings stay reachable with the API key alone so that plain
        OpenAI clients can keep discovering models.
        """
        if path.startswith("/admin"):
            return True
        if path.startswith("/accounts"):
            return True
        if path.startswith("/usage") or path.startswith("/v1/usage"):
            return True
        if path.startswith("/tasks") or path.startswith("/scheduler"):
            return True
        if path.startswith("/settings"):
            return True
        if path.startswith("/logs"):
            return True
        if path.startswith("/diag"):
            return True
        if path.startswith("/update"):
            return True
        return False

    def do_OPTIONS(self):
        self.send_response(204)
        self._send_cors_headers(preflight=True)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _dispatch_api_method(self, method):
        self.key_entry = None
        self._body_consumed = False
        _CLIENT_CTX.key_entry = None
        try:
            _CLIENT_CTX.ip = self.client_address[0]
            _CLIENT_CTX.ua = (self.headers.get("User-Agent") or "")[:160]
        except Exception:
            pass
        parsed = urlparse(self.path)
        path = parsed.path
        query = parse_qs(parsed.query)
        if path.startswith("/api/"):
            return qoder_wb_compat.handle_api(sys.modules[__name__], self, method, path, query)
        return self._unknown_path_error(path)

    def do_PUT(self):
        return self._dispatch_api_method("PUT")

    def do_PATCH(self):
        return self._dispatch_api_method("PATCH")

    def do_DELETE(self):
        return self._dispatch_api_method("DELETE")

    def do_GET(self):
        # #26：每个请求入口清空「本次实际出口」标注。self 在 keep-alive 连接上是
        # **复用**的，不清空的话后续非 chat 端点（/v1/models、/usage/*、/realm）
        # 会带回上一次 chat 的残留值 —— 那会让面板把「上一次的出口」当成「本次的」。
        self.realm_used = ""
        self.realm_reason = ""
        self.key_entry = None
        self._body_consumed = False
        _CLIENT_CTX.key_entry = None
        # issue #56：记录客户端 IP（团队账号的「是否被共用」统计用）
        try:
            _CLIENT_CTX.ip = self.client_address[0]
            _CLIENT_CTX.ua = (self.headers.get("User-Agent") or "")[:160]
        except Exception:
            pass
        parsed = urlparse(self.path)
        path = parsed.path
        query = parse_qs(parsed.query)
        if path.startswith("/api/"):
            return qoder_wb_compat.handle_api(sys.modules[__name__], self, "GET", path, query)
        if qoder_wb_compat.should_serve_webui_get(sys.modules[__name__], self, path):
            if qoder_wb_compat.serve_static(sys.modules[__name__], self, path):
                return
        if self._is_panel_route(path) and not self._panel_ok():
            return self._error(401, "panel password required",
                               "invalid_request_error")
        if path.startswith("/admin/"):
            return self._handle_admin_get(path, query)
        if path in ("/", "/dashboard", "/ui"):
            return self._error(
                503,
                "WebUI not built: run 'cd web && npm run build:export'",
                "service_unavailable",
            )
        if path == "/panel/status":
            # 不带 token 也要回答：看板需要先知道是否显示登录页。
            info = {
                "panel_password_required": True,
                "panel_password_is_default":
                    qoder_settings.panel_password_is_default(ACCOUNTS_DIR),
                "authenticated": self._panel_ok(),
            }
            info["api_key_set"] = bool(API_KEY)
            return self._json(200, info, extra_headers={"Cache-Control": "no-store"})
        if path in ("/ping", "/healthz", "/livez", "/readyz"):
            # 极简探活端点：**不需要面板密码/API Key、不查账号池**。
            # 客户端/守护脚本常用 GET /ping 判活，之前返回 404 会被判成
            # “网关不可用” → 反复重连。这里返回纯文本 pong。
            body = b"pong\n"
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self._send_cors_headers()
            self.end_headers()
            return self.wfile.write(body)
        if path == "/update/check":
            # 项目新版本检测（看板「运行信息 · 新版本检测」；结果缓存 6h，force=1 强制刷新）
            _u = parse_qs(urlparse(self.path).query)
            _force = bool(_u.get("force", [None])[0])
            if _force and not _same_origin_request_ok(self.headers):
                return self._error(403, "cross-origin state-changing GET blocked", "permission_error")
            try:
                return self._json(200, check_for_update(force=_force))
            except Exception as exc:
                return self._error(500, "update check failed: %s" % exc)
        if path == "/update/plan":
            # 一键更新前的预检（issue: 一键更新）：能不能更新、当前/目标版本、
            # 是否容器、是否被禁用。不下载任何东西。
            # issue #132：面板只凭 /update/check 的 has_update 就渲染按钮，
            # 在「环境变量禁用 / 容器内 / 非本机访问」三种必然失败的情况下
            # 仍然给出一个按了就报错的动作。这里把**权威可执行性**一并回显。
            if not self._panel_ok():
                return self._error(401, "panel password required",
                                   "invalid_request_error")
            _info = update_plan_info()
            _loopback = self._client_is_direct_loopback()
            _reasons = []
            if _info.get("disabled"):
                _reasons.append("已被环境变量禁用（QD_UPDATE_DISABLE=1）")
            if _info.get("container"):
                _reasons.append("运行在容器里：请改用镜像更新")
            if not _loopback and not _update_allow_remote():
                _reasons.append("仅允许在本机打开面板执行"
                                "（或设置 QD_UPDATE_ALLOW_REMOTE=1）")
            if not _info.get("has_update"):
                if _info.get("lookup_failed"):
                    _reasons.append("无法访问 GitHub（限流或网络不可达），"
                                    "稍后重试或检查代理")
                else:
                    _reasons.append("当前已是最新版本")
            _info["client_is_loopback"] = bool(_loopback)
            _info["can_apply"] = bool(_info.get("can_apply")) and not _reasons
            _info["apply_blocked_reasons"] = _reasons
            return self._json(200, _info)
        if path == "/diag/vm":
            # 本机虚拟化检测（看板「签到与福利中心」展示；中文输出）。
            # 以官方风控桥 runtime-info 的 vmInfo 为准，桥不可用时本机交叉校验。
            # issue #123 后续：把「判定来源」与「桥是否真的可用」一并回显，
            # 否则用户看到「本地：单板计算机」+「官方风控：KVM」会以为是自相矛盾。
            _q = parse_qs(urlparse(self.path).query)
            _force_vm = bool(_q.get("force", [None])[0])
            if _force_vm and not _same_origin_request_ok(self.headers):
                return self._error(403, "cross-origin state-changing GET blocked", "permission_error")
            try:
                _realm = _normalize_realm_name(_q.get("realm", [None])[0], default=CURRENT_REALM)
                _st = local_vm_status(_realm, force=_force_vm)
                _exe = qoder_accounts.runtime_info_exe(_realm)
                _raw = qoder_accounts.run_runtime_info(_realm) or {}
                _vmi = _raw.get("vmInfo") if isinstance(_raw.get("vmInfo"), dict) else {}
                _st["bridge_exe"] = _exe or ""
                _st["bridge_available"] = bool(_exe)
                _st["bridge_vm_info"] = {
                    k: _vmi.get(k) for k in
                    ("isVm", "brand", "percentage", "vmTypeCode")
                    if k in _vmi}
                _st["local_evidence"] = list(_st.get("evidence") or [])
                return self._json(200, _st)
            except Exception as exc:
                return self._error(500, "vm status failed: %s" % exc)
        if path == "/health":
            client_ip = (self.client_address or [""])[0]
            if (NETWORK_AUTH_REQUIRED
                    and not _is_loopback(client_ip)
                    and not self._key_ok()
                    and not self._panel_ok()):
                return self._json(200, {
                    "ok": True,
                    "service": "qoder-proxy",
                    "api_key_required": auth_required(),
                })
            rep = current_account()
            info = {
                "ok": True,
                "service": "qoder-proxy",
                "version": VERSION,
                "pid": os.getpid(),
                "started_at": int(STARTED_AT),
                "started_iso": time.strftime(
                    "%Y-%m-%d %H:%M:%S", time.localtime(STARTED_AT)),
                "realm": CURRENT_REALM,
                "accounts": len(POOL.accounts) if POOL else 0,
                "accounts_ready": POOL.count_ready() if POOL else 0,
                "api_key_required": auth_required(),
                "risk": risk_snapshot(),
                "queue_observation": queue_observation_snapshot(),
                "env": env_report(),
                "quality": quality_snapshot(),
                "image_preflight": qoder_images.status(),
                "analytics_cache": _USAGE_REPORT_CACHE.status(),
                "adaptive_throttle": _ADAPTIVE_THROTTLE.snapshot(
                    enabled=qoder_traffic_guard.adaptive_throttle_enabled(
                        _traffic_guard_mode())),
                "http_pool": qoder_http_pool.status(),
            }
            if self._key_ok():
                info.update({
                    "uid": rep.uid if rep else None,
                    "domain": rep.domain if rep else None,
                    "issuer": "qoder" if rep else None,
                    "credential_file": os.path.basename(rep.path)
                    if rep and rep.path else None,
                    "expires_at": rep.expires_at if rep else None,
                })
            return self._json(200, info)
        if path == "/realm":
            # #26：面板需要知道「自动路由是否开着」——mode 由 auto_enabled + current
            # 推导：自动开 = 未显式指定时会按模型/账号可用性兜底换区；否则恒用 current。
            return self._json(200, {"current": CURRENT_REALM,
                                    "options": ["intl", "cn"],
                                    "auto_enabled": bool(AUTO_REALM_ENABLED),
                                    "auto_env": "QD_AUTO_REALM"})
        if path in ("/models/refresh", "/v1/models/refresh"):
            # issue #58：容器里模型清单陈旧时，不必重启即可重新向上游发现。
            if not self._authorized():
                return
            req_realm = self._request_realm() or CURRENT_REALM
            with _lock:
                _models_cache.pop(req_realm, None)
            try:
                live = read_dynamic_models(realm=req_realm)
            except Exception as exc:
                return self._error(502, "model refresh failed: %s" % exc)
            if not live:
                return self._json(200, {"ok": False, "realm": req_realm,
                                        "error": "upstream returned no models "
                                                 "(check account/network)"})
            _save_models_cache(req_realm, live)
            entries = merge_catalog(live, realm=req_realm)
            # 与 fetch_models 同步注册显示名 + 作废离线 memo：手动刷新后
            # 新显示名立即可解析，不用等节流窗口。
            _register_live_names(entries)
            with _lock:
                _models_cache[req_realm] = {"at": time.time(),
                                            "data": entries}
                _offline_models_cache.pop(req_realm, None)
            visible = self._filter_models_for_request([
                model_entry(mid, meta, realm=req_realm)
                for mid, meta in entries
            ])
            return self._json(200, {"ok": True, "realm": req_realm,
                                    "count": len(visible),
                                    "ids": [item["upstream_key"] for item in visible]})
        if path in ("/v1/models", "/models"):
            if not self._authorized():
                return
            bound_realm = self._key_realm()
            req_realm = self._request_realm() or CURRENT_REALM
            merge = str((query.get("merge_realms") or [""])[0]).lower() in (
                "1", "true", "yes", "on")
            if merge and not bound_realm:
                # #26 步4：两区并集（**opt-in**）。默认必须保持单区视图 ——
                # 否则 _verify_models 与既有客户端会看到「多出来的」别区模型；
                # 绑定区域的 Key 不允许借 merge_realms=1 越区看到另一区模型。
                try:
                    merged = fetch_models_merged()
                except Exception as exc:
                    return self._error(502, str(exc))
                data = self._filter_models_for_request([
                    model_entry(mid, meta, realm=r)
                    for mid, meta, r in merged
                ])
                return self._json(200, {"object": "list", "data": data,
                                        "realm": "all", "merged": True,
                                        "realms": ["cn", "intl"]})
            try:
                entries = fetch_models(realm=req_realm)
            except Exception as exc:
                return self._error(502, str(exc))
            data = self._filter_models_for_request([
                model_entry(mid, meta, realm=req_realm)
                for mid, meta in entries
            ])
            try:
                catalog_source = qoder_catalog.snapshot_source(req_realm)
            except Exception as exc:   # 只读探针：失败也不能拖垮模型列表
                catalog_source = "unknown"
                log("catalog source probe failed: %s" % exc, level="WARN")
            return self._json(200, {"object": "list", "data": data,
                                    "realm": req_realm or CURRENT_REALM,
                                    "catalog_source": catalog_source})
        if path in ("/usage", "/v1/usage"):
            if not self._authorized():
                return
            req_realm = query.get("realm", [None])[0] \
                or self.headers.get("X-Realm") or CURRENT_REALM
            return self._json(200, usage_snapshot(realm=req_realm))

        if path == "/pricing":
            # 参考价目表（跟进 wb 的「OpenRouter 价估算」）：只读，不发网络请求
            if not self._authorized():
                return
            _ov = _PRICING_OVERRIDES()
            _seen = set()
            try:
                with open(USAGE_LOG, encoding="utf-8") as fh:
                    for line in fh:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            _seen.add(json.loads(line).get("model") or "")
                        except Exception:
                            continue
            except Exception:
                pass
            _unpriced = sorted(m for m in _seen if m
                               and qoder_pricing.price_for(m, _ov) is None)
            return self._json(200, {
                "ok": True,
                "table": qoder_pricing.table(USAGE_DIR),
                "unpriced": _unpriced,
                "note": "参考 OpenRouter 公布价折算，仅用于估算，不能用于结算；"
                        "可在 usage/pricing-overrides.json 覆盖单价",
            })
        if path == "/accounts/credits/usage":
            # 官方积分消耗（0.4.3 客户端新增接口）：summary + 近 365 天逐日消耗
            # ?uid= 只看单个账号；不传则汇总全部账号（realm 可选过滤）
            if not self._authorized():
                return
            if not _same_origin_request_ok(self.headers):
                return self._error(403, "cross-origin state-changing GET blocked", "permission_error")
            want_uid = (query.get("uid") or [None])[0]
            want_realm = (query.get("realm") or [None])[0]
            rows = []
            daily_sum = {}
            total = peak = 0.0
            peak_date = ""
            for acc in (POOL.accounts if POOL else []):
                if want_uid and acc.uid != want_uid:
                    continue
                if want_realm and getattr(acc, "realm", "") != want_realm:
                    continue
                try:
                    cu = acc.fetch_credit_usage()
                except Exception as exc:
                    cu = {"ok": False, "error": str(exc)[:120]}
                rows.append({
                    "uid": acc.uid,
                    "nickname": acc.nickname or acc.uid[:8],
                    "realm": getattr(acc, "realm", ""),
                    "ok": bool(cu.get("ok")),
                    "total": cu.get("total") or 0,
                    "peak": cu.get("peak") or 0,
                    "peak_date": cu.get("peak_date") or "",
                    "error": cu.get("error") or "",
                })
                if not cu.get("ok"):
                    continue
                total += float(cu.get("total") or 0)
                if float(cu.get("peak") or 0) >= peak:
                    peak = float(cu.get("peak") or 0)
                    peak_date = cu.get("peak_date") or peak_date
                for item in (cu.get("daily") or []):
                    d = item.get("date") or ""
                    if d:
                        daily_sum[d] = daily_sum.get(d, 0.0) + float(item.get("value") or 0)
            daily = [{"date": k, "value": round(v, 4)}
                     for k, v in sorted(daily_sum.items())]
            return self._json(200, {
                "accounts": rows,
                "total": round(total, 4),
                "peak": round(peak, 4),
                "peak_date": peak_date,
                "daily": daily,
                "unit": "credits",
            })
        if path == "/accounts/credits/grants":
            # 积分获取历史（跟进 wb）：只读内存里的积分快照，不发上游请求
            if not self._authorized():
                return
            rows = []
            snap_at = None
            for acc in (POOL.accounts if POOL else []):
                cred = getattr(acc, "credits", None)
                if not isinstance(cred, dict):
                    continue
                at = cred.get("updated_at")
                if at and (snap_at is None or at > snap_at):
                    snap_at = at
                for pkg in cred.get("packages") or []:
                    if not isinstance(pkg, dict):
                        continue
                    rows.append({
                        "account": (getattr(acc, "nickname", "") or
                                    (getattr(acc, "uid", "") or "")[:8]),
                        "realm": getattr(acc, "realm", "") or "",
                        "name": pkg.get("name") or "",
                        "size": pkg.get("size"),
                        "remain": pkg.get("remain"),
                        "used": pkg.get("used"),
                        "expires_at": pkg.get("expires_at"),
                        "updated_at": at,
                    })
            rows.sort(key=lambda r: (r.get("updated_at") or 0), reverse=True)
            total_size = sum(int(r["size"] or 0) for r in rows)
            total_remain = sum(int(r["remain"] or 0) for r in rows)
            return self._json(200, {
                "ok": True, "rows": rows,
                "summary": {"count": len(rows), "size": total_size,
                            "remain": total_remain,
                            "snapshot_at": snap_at},
                "note": "来自最近一次积分刷新/签到的快照，不是实时上游数据",
            })
        if path == "/accounts/activity":
            # 签到 / 领取动作流水（跟进 wb_activity）：只读本地 jsonl，不发上游请求
            if not self._authorized():
                return
            try:
                limit = int((query.get("limit") or ["200"])[0])
            except Exception:
                limit = 200
            rows = qoder_activity.recent(USAGE_DIR, limit=limit)
            ok_count = sum(1 for r in rows if r.get("ok"))
            earned = sum(int(r.get("amount") or 0) for r in rows
                         if r.get("kind") == "checkin" and r.get("ok"))
            return self._json(200, {
                "ok": True, "rows": rows,
                "summary": {"count": len(rows), "ok": ok_count,
                            "failed": len(rows) - ok_count,
                            "earned_credits": earned},
                "note": "本机动作流水（签到/领取），30 天保留，不代表上游发放明细",
            })
        if path == "/usage/remaining":
            # 剩余用量估算（跟进 wb）：按近 24h 实际消耗速率折算可用天数
            if not self._authorized():
                return
            now = time.time()
            used = {}
            try:
                with open(USAGE_LOG, encoding="utf-8") as fh:
                    for line in fh:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            row = json.loads(line)
                        except Exception:
                            continue
                        ts = row.get("at") or row.get("ts") or row.get("time") or 0
                        try:
                            ts = float(ts)
                        except Exception:
                            continue
                        if now - ts > 86400:
                            continue
                        if row.get("error"):
                            continue
                        uid = row.get("account") or ""
                        slot = used.setdefault(uid[:8], {"credit": 0.0,
                                                         "tokens": 0})
                        slot["credit"] += float(row.get("credit") or 0)
                        slot["tokens"] += int(row.get("total_tokens") or 0)
            except Exception:
                pass
            out = []
            for acc in (POOL.accounts if POOL else []):
                cred = getattr(acc, "credits", None) or {}
                remain = qoder_accounts.effective_remain(cred)
                key = (getattr(acc, "uid", "") or "")[:8]
                day = used.get(key) or {"credit": 0.0, "tokens": 0}
                days = None
                if isinstance(remain, (int, float)) and day["credit"] > 0:
                    days = round(float(remain) / day["credit"], 1)
                out.append({
                    "account": getattr(acc, "nickname", "") or key,
                    "uid": key,
                    "realm": getattr(acc, "realm", "") or "",
                    "remain": remain,
                    "used_24h_credit": round(day["credit"], 2),
                    "used_24h_tokens": day["tokens"],
                    "days_left": days,
                    "unlimited": qoder_accounts.shared_unlimited(cred),
                })
            out.sort(key=lambda r: (r["days_left"] is None, r["days_left"] or 0))
            return self._json(200, {"ok": True, "rows": out,
                                    "window_hours": 24,
                                    "note": "按近 24h 消耗线性外推，仅供参考"})
        if path == "/usage/recent":
            if not self._authorized():
                return
            try:
                limit = max(1, min(1000, int((query.get("limit") or ["100"])[0])))
            except ValueError:
                limit = 100
            try:
                page = max(1, int((query.get("page") or ["1"])[0]))
            except ValueError:
                page = 1
            req_realm = query.get("realm", [None])[0] \
                or self.headers.get("X-Realm") or CURRENT_REALM
            return self._json(200, recent_usage(limit, realm=req_realm, page=page))
        if path == "/credits/probe":
            if not self._panel_ok():
                return self._error(401, "panel password required",
                                   "invalid_request_error")
            if not _same_origin_request_ok(self.headers):
                return self._error(403, "cross-origin state-changing GET blocked", "permission_error")
            _q = parse_qs(urlparse(self.path).query)
            return self._handle_credits_probe({
                "uid": (_q.get("uid") or [""])[0],
                "realm": (_q.get("realm") or [None])[0],
                "limit": (_q.get("limit") or [None])[0]})
        if path == "/credits/summary":
            # issue #21：只读积分汇总。**刻意不放进 _is_panel_route** ——
            # 同宿主机轮询方用 API key 即可拉取；实现内绝不触发上游查询
            # （对照 /accounts/credits 的逐号强刷，那个适合手动点击）。
            if not self._authorized():
                return
            return self._json(200, credits_summary())
        if path == "/accounts/credits":
            if not self._authorized():
                return
            if not _same_origin_request_ok(self.headers):
                return self._error(403, "cross-origin state-changing GET blocked", "permission_error")
            # #25：只强刷 enabled 且有凭证的号 —— 禁用号/坏凭证号打上游会被
            # 回一个空账本，把本地账本再零化一次；被跳过的号在 skipped 里可区分。
            targets, skipped = _refreshable_accounts(POOL.accounts if POOL else [])
            for a in targets:
                res = a.fetch_credits()
                # issue #43：手动查询已经拿到新快照 -> 清掉待刷新，别紧接着重复查
                if (isinstance(res, dict) and res.get("ok")
                        and CREDITS_USAGE_REFRESHER is not None):
                    CREDITS_USAGE_REFRESHER.mark_manual(a.uid)
            return self._json(200, {"accounts": account_views(),
                                    "skipped": skipped,
                                    "refreshed": len(targets)})
        if path == "/accounts":
            if not self._authorized():
                return
            return self._json(200, {
                "accounts": account_views(realm=query.get("realm", [None])[0]
                                          or CURRENT_REALM),
                "storage": ACCOUNTS_DIR,
                "usable": POOL.count_ready() if POOL else 0,
            })
        if path == "/accounts/export":
            if not self._authorized():
                return
            realm = (query.get("realm") or [None])[0] or None
            if realm not in ("intl", "cn"):
                realm = None
            # HTTP exports are metadata-only. A restorable backup belongs on
            # the server filesystem, not behind a transferable browser session.
            if any(value.lower() not in ("0", "false", "no")
                   for value in parse_qs(parsed.query, keep_blank_values=True).get("secrets", [])):
                return self._error(403, "credential export is available only through the local backup command",
                                   "permission_error")
            uids = []
            for raw in query.get("uid") or []:
                uids.extend(part.strip() for part in str(raw).split(",")
                            if part.strip())
            if uids:
                known = {a.uid for a in (POOL.accounts if POOL else [])}
                missing = [u for u in uids if u not in known]
                if missing:
                    return self._error(404, "no such account: %s"
                                       % ", ".join(missing[:5]),
                                       "invalid_request_error")
            doc = qoder_accounts.build_export_document(
                POOL.accounts if POOL else [],
                realm=realm, include_secrets=False, uids=uids or None)
            if (query.get("download") or ["0"])[0] in ("1", "true", "yes"):
                stamp = time.strftime("%Y%m%d-%H%M%S")
                if len(uids) == 1:
                    label = uids[0][:8]
                else:
                    label = realm + "-" if realm else ""
                name = "qoder-accounts-%s%s.json" % (label, stamp)
                return self._download(name, doc)
            return self._json(200, doc, extra_headers={"Cache-Control": "no-store"})
        if path == "/accounts/login/poll":
            if not self._authorized():
                return
            state = (query.get("state") or [""])[0]
            return self._json(200, POOL.poll_login(state))
        if path == "/usage/analytics":
            if not self._authorized():
                return
            # ?range=day|week|month|all|custom&since=&until=（不传 = 历史全量，
            # 输出与改动前逐字节一致；语义见 range_window）
            req_range, req_since, req_until = range_query(query)
            return self._json(200, cached_usage_report("analytics",
                range=req_range, since=req_since, until=req_until))
        if path == "/usage/stats":
            # 统计概览（新版数据看板）：KPI / Top 榜 / 热力图 / 缓存 / 24h 曲线一次取回
            if not self._authorized():
                return
            req_range, req_since, req_until = range_query(query)
            return self._json(200, cached_usage_report("stats",
                range=req_range, since=req_since, until=req_until))
        if path == "/usage/by-account":
            if not self._authorized():
                return
            req_range, req_since, req_until = range_query(query)
            return self._json(200, {"accounts": usage_by_account(
                range=req_range, since=req_since, until=req_until)})
        if path == "/usage/by-key":
            if not self._authorized():
                return
            # P1-3 收尾：按 API key 聚合（key_id 已脱敏；缺失归 "(no-key)"）。
            # 与 /usage/by-account 同源同 range —— 同一窗口下两者合计相等。
            req_range, req_since, req_until = range_query(query)
            return self._json(200, {"keys": usage_by_key(
                range=req_range, since=req_since, until=req_until)})
        if path == "/usage/perf":
            if not self._authorized():
                return
            try:
                sample = max(10, min(20000,
                                     int((query.get("sample") or ["5000"])[0])))
            except ValueError:
                sample = 5000
            req_realm = query.get("realm", [None])[0] \
                or self.headers.get("X-Realm") or CURRENT_REALM
            req_range, req_since, req_until = range_query(query)
            return self._json(200, perf_stats(sample, realm=req_realm,
                                              range=req_range,
                                              since=req_since,
                                              until=req_until))
        if path == "/usage/timeseries":
            if not self._authorized():
                return
            # 时序图：分桶 token/积分序列（桶宽自适应，可 ?bucket= 覆盖）
            req_realm = query.get("realm", [None])[0] \
                or self.headers.get("X-Realm") or CURRENT_REALM
            req_range, req_since, req_until = range_query(query)
            return self._json(200, usage_timeseries(
                realm=req_realm, range=req_range, since=req_since,
                until=req_until,
                bucket_seconds=(query.get("bucket") or [None])[0]))
        if path == "/usage/daily":
            if not self._authorized():
                return
            # 7 天 / 30 天堆叠柱状图：日期 × 分组（模型/区域/Key/账号）
            req_realm = query.get("realm", [None])[0] \
                or self.headers.get("X-Realm") or CURRENT_REALM
            return self._json(200, usage_daily(
                days=(query.get("days") or ["7"])[0],
                group=(query.get("group") or ["model"])[0],
                realm=req_realm))
        if path == "/tasks":
            if not self._authorized():
                return
            import qoder_tasks
            uid = (query.get("uid") or [None])[0]
            # 账号池与积分按视图分区：?realm=cn|intl 时只列该区域账号
            realm_q = (query.get("realm") or [None])[0]
            if realm_q not in ("cn", "intl"):
                realm_q = None
            view = qoder_tasks.fetch_tasks_view(POOL, realm=realm_q, uid=uid)
            if view.get("msg") and not view.get("tasks"):
                return self._json(200, view)
            return self._json(200, view)
        if path == "/scheduler":
            if not self._authorized():
                return
            return self._json(200, SCHEDULER.status() if SCHEDULER
                              else {"enabled": False, "msg": "未运行"})
        if path == "/settings":
            if not self._authorized():
                return
            return self._json(200, runtime_settings_view())
        if path == "/logs":
            if not self._authorized():
                return
            try:
                limit = int(query.get("limit", ["200"])[0])
            except (ValueError, TypeError):
                limit = 200
            level = query.get("level", [""])[0]
            tag = query.get("tag", [""])[0]
            search = query.get("search", [""])[0]
            try:
                since_id = int(query.get("since_id", ["0"])[0])
            except (ValueError, TypeError):
                since_id = 0
            return self._json(200, get_logs(limit=limit, level=level, tag=tag,
                                            search=search, since_id=since_id))
        if path == "/logs/export":
            if not self._authorized():
                return
            log_data = get_logs(limit=5000)
            lines = ["[%s] [%s] [%s] %s" % (item["ts"], item["level"],
                                             item["tag"], item["msg"])
                     for item in log_data["logs"]]
            text_content = "\n".join(lines).encode("utf-8")
            filename = "qd-proxy-%s.log" % time.strftime("%Y%m%d-%H%M%S")
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Disposition",
                             'attachment; filename="%s"' % filename)
            self.send_header("Content-Length", str(len(text_content)))
            self._send_cors_headers()
            self.end_headers()
            self.wfile.write(text_content)
            return
        if path == "/settings/reveal":
            # 看板只画掩码 Key，复制明文需要显式请求；必须面板会话。
            if not self._panel_ok():
                return self._error(401, "panel password required",
                                   "invalid_request_error")
            if qoder_settings.panel_password_is_default(ACCOUNTS_DIR):
                return self._error(403, "panel password must be provisioned locally",
                                   "permission_error")
            wanted = (query.get("id") or [""])[0]
            for entry in configured_keys():
                if entry.get("id") == wanted:
                    return self._json(200, {"id": wanted,
                                            "key": entry.get("key") or ""},
                                      extra_headers={"Cache-Control": "no-store"})
            return self._error(404, "no such key", "invalid_request_error")
        return self._unknown_path_error(path)

    def _read_chunked_body(self, max_bytes=MAX_PAYLOAD_BYTES):
        """Decode a Transfer-Encoding: chunked request body into bytes.

        Some clients (Claude Code / undici in particular) stream large
        /v1/messages bodies with chunked encoding instead of Content-Length.
        Reading only Content-Length made the payload look empty, so the
        Anthropic bridge answered "messages is required" and the unread chunk
        frames were parsed as bogus HTTP requests on the keep-alive socket.
        """
        chunks = []
        total = 0
        empty_lines = 0
        while True:
            line = self.rfile.readline(65536)
            if not line:
                self.close_connection = True
                raise BadJSON()
            size_field = line.split(b";", 1)[0].strip()
            if not size_field:
                empty_lines += 1
                if empty_lines > 8:
                    self.close_connection = True
                    raise BadJSON()
                continue
            empty_lines = 0
            if not re.fullmatch(rb"[0-9A-Fa-f]{1,16}", size_field):
                self.close_connection = True
                raise BadJSON()
            size = int(size_field, 16)
            if size == 0:
                # Consume optional trailers up to the terminating blank line (bounded).
                trailer_bytes = 0
                trailer_lines = 0
                while True:
                    trailer = self.rfile.readline(65536)
                    if not trailer:
                        self.close_connection = True
                        raise BadJSON()
                    if trailer in (b"\r\n", b"\n"):
                        break
                    trailer_lines += 1
                    trailer_bytes += len(trailer)
                    if trailer_lines > 64 or trailer_bytes > 65536:
                        self.close_connection = True
                        raise BadJSON()
                break
            total += size
            if total > max_bytes:
                # The current chunk has not been read; close rather than
                # parsing its data as another chunk header.
                self.close_connection = True
                raise BodyTooLarge(total)
            remaining = size
            while remaining > 0:
                data = self.rfile.read(min(remaining, 65536))
                if not data:
                    self.close_connection = True
                    raise BadJSON()
                chunks.append(data)
                remaining -= len(data)
            crlf = self.rfile.read(2)  # CRLF after the chunk data
            if crlf != b"\r\n":
                self.close_connection = True
                raise BadJSON()
        return b"".join(chunks)

    def _read_payload(self, max_bytes=MAX_PAYLOAD_BYTES, allow_list=False):
        """Parse the request body into a dict (or a list when allow_list)."""
        transfer_encoding = (self.headers.get("Transfer-Encoding") or "").lower()
        if "chunked" in transfer_encoding:
            try:
                raw = self._read_chunked_body(max_bytes=max_bytes)
                self._body_consumed = True
                data = json.loads(raw.decode("utf-8", "replace") or "{}")
            except (BodyTooLarge, BadJSON):
                raise
            except Exception:
                raise BadJSON()
            if isinstance(data, dict):
                return data
            if allow_list and isinstance(data, list):
                return data
            return {}
        raw_cl = self.headers.get("Content-Length")
        if raw_cl is None or not str(raw_cl).strip():
            length = 0
        else:
            cl_str = str(raw_cl).strip()
            if not re.fullmatch(r"[0-9]+", cl_str):
                self.close_connection = True
                raise BadJSON()
            length = int(cl_str)
        if length > max_bytes:
            self.close_connection = True
            raise BodyTooLarge(length)
        if length < 0:
            self.close_connection = True
            raise BadJSON()
        try:
            raw_bytes = self.rfile.read(length) if length else b""
            self._body_consumed = True
            if length and len(raw_bytes) < length:
                self.close_connection = True
                raise BadJSON()
            raw = raw_bytes.decode("utf-8") if length else "{}"
            data = json.loads(raw or "{}")
        except BadJSON:
            raise
        except Exception:
            raise BadJSON()
        if isinstance(data, dict):
            return data
        if allow_list and isinstance(data, list):
            return data
        return {}

    def _payload_or_error(self, allow_list=False):
        """Read the body, replying with the right error and returning None."""
        try:
            return self._read_payload(allow_list=allow_list)
        except BodyTooLarge as exc:
            self._error(413, "payload too large (%d bytes > %d limit)"
                        % (exc.length, MAX_PAYLOAD_BYTES),
                        "invalid_request_error", close_connection=True)
            return None
        except BadJSON:
            self._error(400, "invalid JSON body", "invalid_request_error",
                        close_connection=bool(getattr(self, "close_connection", False)))
            return None

    def do_POST(self):
        try:
            p = self.path.split("?")[0]
            if p in ("/v1/chat/completions", "/chat/completions",
                     "/v1/responses", "/responses", "/v1/messages"):
                with qoder_wb_compat.track_inflight():
                    return self._do_POST()
            return self._do_POST()
        finally:
            # Every streaming return/error path must terminate HTTP chunk framing.
            # Idempotent; a disconnected downstream socket cannot be repaired.
            self._sse_end()

    def _do_POST(self):
        # #26：同 do_GET —— 每次请求入口清空，避免 keep-alive 复用实例时把上一次
        # chat 的出口/原因带到别的响应上。
        self.realm_used = ""
        self.realm_reason = ""
        self.key_entry = None
        self._body_consumed = False
        _CLIENT_CTX.key_entry = None
        # issue #56：记录客户端 IP（团队账号「是否被共用」统计用）
        try:
            _CLIENT_CTX.ip = self.client_address[0]
            _CLIENT_CTX.ua = (self.headers.get("User-Agent") or "")[:160]
        except Exception:
            pass
        parsed = urlparse(self.path)
        path = parsed.path
        if path.startswith("/api/"):
            return qoder_wb_compat.handle_api(
                sys.modules[__name__], self, "POST", path, parse_qs(parsed.query))
        if self._is_panel_route(path) or path == "/credits/probe":
            if not self._panel_ok():
                return self._error(401, "panel password required", "invalid_request_error", close_connection=True)
            if not _same_origin_request_ok(self.headers):
                return self._error(403, "cross-origin panel mutation blocked", "permission_error", close_connection=True)
        elif path in ("/panel/login", "/panel/logout", "/panel/password"):
            if path != "/panel/login" and not self._panel_ok():
                return self._error(401, "panel password required", "invalid_request_error", close_connection=True)
            if not _same_origin_request_ok(self.headers):
                return self._error(403, "cross-origin panel mutation blocked", "permission_error", close_connection=True)
        if path.startswith("/admin/"):
            if not self._panel_ok():
                return self._error(401, "panel password required", "invalid_request_error")
            body = self._payload_or_error()
            if body is None:
                return
            return self._handle_admin(path, body)
        if path == "/accounts/note":
            # issue #69：账号备注（面板内直接编辑；纯展示字段，不参与路由判定）
            if not self._panel_ok():
                return self._error(401, "panel password required",
                                   "invalid_request_error")
            body = self._payload_or_error()
            if body is None:
                return
            uid = str((body or {}).get("uid") or "").strip()
            note = str((body or {}).get("note") or "").strip()[:120]
            if not uid:
                return self._error(400, "uid is required",
                                   "invalid_request_error")
            if not POOL:
                return self._error(503, "account pool not ready",
                                   "invalid_request_error")
            hit = None
            for acc in POOL.accounts:
                if acc.uid == uid:
                    hit = acc
                    break
            if hit is None:
                return self._error(404, "account not found: %s" % uid,
                                   "invalid_request_error")
            hit.note = note
            try:
                hit.save(ACCOUNTS_DIR)
            except Exception as exc:
                return self._error(500, "save failed: %s" % exc)
            return self._json(200, {"ok": True, "uid": uid, "note": note})
        if path == "/accounts/proxy":
            # 按账号独立配置出口代理（空串=继承全局环境变量，"direct"=显式直连，
            # 或合法 http:// / https:// 代理地址；非法配置拒绝保存）。
            if not self._panel_ok():
                return self._error(401, "panel password required",
                                   "invalid_request_error")
            body = self._payload_or_error()
            if body is None:
                return
            uid = str((body or {}).get("uid") or "").strip()
            proxy_raw = (body or {}).get("proxyUrl")
            if proxy_raw is None:
                proxy_raw = (body or {}).get("proxy_url")
            if not uid:
                return self._error(400, "uid is required",
                                   "invalid_request_error")
            if not POOL:
                return self._error(503, "account pool not ready",
                                   "invalid_request_error")
            hit = POOL.get(uid)
            if hit is None:
                return self._error(404, "account not found: %s" % uid,
                                   "invalid_request_error")
            old_proxy = str(getattr(hit, "proxy_url", "") or "").strip()
            try:
                hit.set_proxy(proxy_raw)
            except ValueError as exc:
                return self._error(400, str(exc), "invalid_request_error")
            try:
                hit.save(ACCOUNTS_DIR)
            except Exception as exc:
                return self._error(500, "save failed: %s" % exc)
            if old_proxy and old_proxy != str(getattr(hit, "proxy_url", "") or "").strip():
                try:
                    qoder_http_pool.evict_proxy(old_proxy)
                except Exception:
                    pass
            return self._json(200, {
                "ok": True,
                "uid": uid,
                "proxyUrl": qoder_accounts.sanitize_proxy_url(hit.proxy_url),
                "proxyError": hit.proxy_error,
            })
        if path == "/update/apply":
            # 一键更新：下载官方 release -> 校验 -> 备份 -> 替换 -> 自动重启。
            # 只允许面板会话 + 本机（可用 QD_UPDATE_ALLOW_REMOTE=1 放开）。
            if not self._panel_ok():
                return self._error(401, "panel password required",
                                   "invalid_request_error")
            if UPDATE_DISABLED:
                return self._error(403, "update is disabled (QD_UPDATE_DISABLE=1)",
                                   "invalid_request_error")
            if qoder_updater._in_container():
                return self._error(409,
                                   "运行在容器里：镜像重建会覆盖本地改动，请在宿主机"
                                   "执行 docker compose pull && docker compose up -d",
                                   "invalid_request_error")
            if not _update_allow_remote() and self._has_proxy_forward_headers():
                return self._error(403, "update rejects forwarded requests "
                                        "(set QD_UPDATE_ALLOW_REMOTE=1 to allow)",
                                   "invalid_request_error")
            if not _update_allow_remote() and not self._client_is_loopback():
                return self._error(403, "update is loopback-only "
                                        "(set QD_UPDATE_ALLOW_REMOTE=1 to allow)",
                                   "invalid_request_error")
            if qoder_updater.detect_install_mode(APP_ROOT) == "windows_installer":
                return self._error(409,
                                   "Windows 安装版请通过 POST /api/system/update 执行事务化安装包升级",
                                   "invalid_request_error")
            if getattr(qoder_wb_compat, "_UPDATE_JOB", {}).get("running") or qoder_updater.state().get("running"):
                return self._error(409, "another update is already running", "invalid_request_error")
            try:
                res = apply_update_now()
            except Exception as exc:
                return self._error(500, "update failed: %s" % exc)
            if not res.get("ok"):
                return self._json(200, res)
            if res.get("noop"):
                return self._json(200, dict(res, restarting=False))
            restarted = qoder_updater.schedule_restart(_LAUNCH_ARGV, delay=1.5, on_exit=_before_forced_exit)
            log("update: %s -> %s (%d files, backup=%s), restarting=%s"
                % (res.get("from"), res.get("to"), len(res.get("files") or []),
                   res.get("backup") or "-", restarted), tag="update")
            return self._json(200, dict(res, restarting=restarted))
        if path == "/settings/tool-echo-mode":
            # issue #135：strict / lenient 面板切换（立即生效，无需重启）
            if not self._panel_ok():
                return self._error(401, "panel password required",
                                   "invalid_request_error")
            body = self._payload_or_error()
            if body is None:
                return
            mode = str((body or {}).get("mode") or "").strip().lower()
            if mode not in ("strict", "lenient", ""):
                return self._error(400, "mode must be strict or lenient",
                                   "invalid_request_error")
            try:
                saved = qoder_settings.set_tool_echo_mode(ACCOUNTS_DIR, mode)
            except Exception as exc:
                return self._error(500, "save failed: %s" % exc)
            log("tool echo mode set to %s (panel)" % (saved or "(default)"),
                tag="panel")
            return self._json(200, {"ok": True, "tool_echo_mode": saved,
                                    "effective": tool_echo_mode()})
        if path == "/settings/anthropic-thinking":
            # issue #146：Anthropic thinking block 模式切换（empty / off / "" 清除）
            if not self._panel_ok():
                return self._error(401, "panel password required",
                                   "invalid_request_error")
            body = self._payload_or_error()
            if body is None:
                return
            mode = str((body or {}).get("mode") or "").strip().lower()
            if mode not in ("empty", "off", ""):
                return self._error(400, "mode must be empty, off, or empty string",
                                   "invalid_request_error")
            try:
                saved = qoder_settings.set_anthropic_thinking(ACCOUNTS_DIR, mode)
            except Exception as exc:
                return self._error(500, "save failed: %s" % exc)
            log("anthropic thinking mode set to %s (panel)" % (saved or "(default)"),
                tag="panel")
            return self._json(200, {"ok": True, "anthropic_thinking": saved,
                                    "effective": anthropic_thinking_mode()})
        if path == "/settings/model-context":
            # issue #106：为某个模型设定上下文档（label="" 清除回到官方默认）
            if not self._panel_ok():
                return self._error(401, "panel password required",
                                   "invalid_request_error")
            body = self._payload_or_error()
            if body is None:
                return
            model = str((body or {}).get("model") or "").strip()
            label = (body or {}).get("label")
            if not model:
                return self._error(400, "model required", "invalid_request_error")
            label = str(label).strip() if label not in (None, "") else ""
            if label.isdigit():
                label = int(label)
            try:
                table = qoder_settings.set_model_context(ACCOUNTS_DIR, model, label)
            except Exception as exc:
                return self._error(500, "save failed: %s" % exc)
            log("model context set: %s -> %s" % (model, label or "(default)"),
                tag="panel")
            return self._json(200, {"ok": True, "model_context": table})
        if path == "/settings/web-tools":
            # 本地 web 工具开关（面板 UI）：默认关，开/关都立即生效
            if not self._panel_ok():
                return self._error(401, "panel password required",
                                   "invalid_request_error")
            body = self._payload_or_error()
            if body is None:
                return
            try:
                qoder_settings.set_web_tools_config(ACCOUNTS_DIR, body)
            except (ValueError, TypeError) as exc:
                return self._error(400, str(exc), "invalid_request_error")
            except Exception as exc:
                return self._error(500, "save failed: %s" % exc)
            log("web tools configuration saved (panel)", tag="webtools")
            return self._json(200, {"ok": True, "web_tools": web_tools_enabled(),
                                    **web_tools_settings_view()})
        if path == "/credits/probe":
            if not self._panel_ok():
                return self._error(401, "panel password required",
                                   "invalid_request_error")
            if not _same_origin_request_ok(self.headers):
                return self._error(403, "cross-origin panel mutation blocked", "permission_error")
            payload = self._payload_or_error()
            if payload is None:
                return
            return self._handle_credits_probe(payload)
        if path == "/settings/save":
            if not self._panel_ok():
                return self._error(401, "panel password required",
                                   "invalid_request_error")
            return self._handle_settings_save()
        if path in ("/panel/login", "/panel/logout", "/panel/password"):
            return self._handle_panel(path)
        if self._is_panel_route(path) and not self._panel_ok():
            return self._error(401, "panel password required",
                               "invalid_request_error")
        is_account_route = (
            path.startswith("/accounts/")
            or path == "/realm"
            or path.startswith("/tasks")
            or path.startswith("/scheduler")
            or path.startswith("/logs")
        )
        if not is_account_route and path not in (
                "/v1/chat/completions", "/chat/completions",
                "/v1/responses", "/responses",
                # Anthropic Messages（task-78 接线）：两条都要进白名单，
                # 否则会在 404 分支被拦掉（CORS 无需另加，"/v1" 前缀已覆盖）。
                "/v1/messages", "/v1/messages/count_tokens",
                # issue #123：签到诊断（只读，面板鉴权）
                "/diag/checkin", "/diag/queue", "/credits/probe"):
            if path in ("/v1/completions", "/completions"):
                # legacy Completions（prompt 而非 messages）本网关不实现：
                # 明确 404 优于"接受请求却按空会话转发上游"。
                return self._error(
                    404,
                    "the legacy /v1/completions API is not supported here: "
                    "this gateway speaks Chat Completions and Responses. "
                    "Use /v1/chat/completions with messages=[...] instead.",
                    "invalid_request_error")
            return self._unknown_path_error(path)
        if not self._authorized():
            return
        payload = self._payload_or_error(allow_list=(path == "/accounts/import"))
        if payload is None:
            return
        if path == "/diag/queue":
            if not self._panel_ok():
                return self._error(401, "panel password required",
                                   "invalid_request_error")
            return self._handle_diag_queue(payload)
        if path == "/diag/checkin":
            if not self._panel_ok():
                return self._error(401, "panel password required",
                                   "invalid_request_error")
            return self._handle_diag_checkin(payload)
        if is_account_route:
            if not _same_origin_request_ok(self.headers):
                return self._error(403, "cross-origin panel mutation blocked", "permission_error")
            return self._handle_accounts(path, payload)
        # 本地 web 工具：客户端声明了内置 web_search / web_fetch 时由网关代跑
        if path in ("/v1/chat/completions", "/chat/completions",
                    "/v1/responses", "/responses") and web_tools_enabled():
            _web_names = builtin_web_tool_names(payload.get("tools") or [])
            if path in ("/v1/responses", "/responses"):
                _additional, _ = _flatten_ns_tools(_additional_tools_from_input(payload.get("input")))
                _web_names.update(builtin_web_tool_names(_additional))
            if _web_names:
                return self._handle_web_tools(path, payload, _web_names)
        if path in ("/v1/responses", "/responses"):
            return self._handle_responses(payload)
        if path in ("/v1/messages", "/v1/messages/count_tokens"):
            return self._handle_anthropic(path, payload)

        # ---- Chat Completions 主链路 ----
        normalize_tool_choice(payload)
        normalize_tools(payload)
        translate_max_completion_tokens(payload)
        model = payload.get("model") or "auto"
        payload.setdefault("stream", False)
        # 保持原始终端 stream 意图
        want_stream = bool(payload.get("stream"))
        # 转换统一在 build_qoder_body 内做（压平/清洗/工具）
        session_key = extract_session_key(self.headers, payload)
        fp = prompt_fingerprint(payload.get("messages"))
        t_start = time.time()
        effort, intent = reasoning_request(payload)
        self._apply_context_header(payload)  # issue #106：X-QD-Context 抬窗
        log("chat: model=%r client_effort=%r reasoning_intent=%s stream=%s msgs=%d"
            % (str(model)[:120], effort, intent, want_stream,
               len(payload.get("messages") or [])))
        # account 预置在 try 之外：下面所有 except 里的 record_error 都会引用它，
        # 而选号成功前它就是 None。必须在任何可能抛异常的语句之前。
        account = None
        usage_ctx = {"tenant_scope": self._key_id_for_usage(), "_key_entry": getattr(self, "key_entry", None),
                     "protocol": "openai_chat"}          # P1-3：推理档位审计出参（下传给 open_upstream）
        try:
            req_realm = self._request_realm()
            blocked = self._model_precheck(model, req_realm)
            if blocked:
                return self._error(400, blocked, "invalid_request_error")
            upstream, account, _ = open_upstream(payload, session_key=session_key,
                                                 target_realm=req_realm,
                                                 usage_ctx=usage_ctx)
            # #26：记录实际出口（自动路由后可能与 req_realm 不同）→ 响应头可见
            self.realm_used = usage_ctx.get("realm") or req_realm
            self.realm_reason = usage_ctx.get("realm_reason") or ""
        except qoder_traffic_guard.TrafficGuardRejected as exc:
            return self._error(429, "本地并发保护已达上限，请稍后重试: %s" % exc.detail,
                               "rate_limit_error", retry_after=exc.retry_after)
        except UpstreamQueued as exc:
            # issue #87：排队——visible 在流内等待并持续报告进度；
            # fast / 非流式给 503 + Retry-After + 中文原因。
            _msg, _et = friendly_upstream_error(503, exc.detail)
            if not want_stream or queue_mode() != "visible":
                return self._error(503, _msg, _et, retry_after=exc.retry_after)
            self._sse_begin()
            _q0 = time.time()

            def _emit_q(kind, info):
                info = dict(info or {})
                info["model"] = model
                if kind == "queue":
                    self._queue_notice("chat", info)
                else:
                    self._queue_error_frame(
                        "chat", info.get("message") or _msg,
                        info.get("waited_seconds") or int(time.time() - _q0),
                        info.get("budget_seconds") or QUEUE_WAIT_BUDGET_SECS)

            _got = visible_queue_acquire(
                exc,
                lambda: open_upstream(payload, session_key=session_key,
                                      target_realm=req_realm,
                                      usage_ctx=usage_ctx),
                _emit_q, started=_q0)
            if _got is None:
                self._sse_end()
                return
            upstream, account, _ = _got
            self.realm_used = usage_ctx.get("realm") or req_realm
            self.realm_reason = usage_ctx.get("realm_reason") or ""
        except RateLimited as exc:
            record_error(model, 429, exc.detail[:200],
                         elapsed_ms=int((time.time() - t_start) * 1000),
                         stream=want_stream,
                         account=account.uid if account else None,
                         key_id=self._key_id_for_usage(),
                         session_trace=usage_ctx)
            return self._rate_limited(exc)
        except UpstreamStatus as exc:
            # issue #59：PayloadTooLarge(413) 等**上游未收到**的错误走这里——
            # 明确状态码 + 可读文案，且不进入账号冷却/重试链路。
            _code = _to_int_status(exc.status)
            record_error(model, _code, exc.detail,
                         elapsed_ms=int((time.time() - t_start) * 1000),
                         stream=want_stream,
                         account=account.uid if account else None,
                         key_id=self._key_id_for_usage(),
                         session_trace=usage_ctx)
            _msg, _etype = friendly_upstream_error(_code, exc.detail)
            return self._error(_code, _msg, _etype)
        except urllib.error.HTTPError as exc:
            # 错误体在 open_upstream 中已读过（挂在 qoder_detail），二次 read
            # 会拿到残缺内容——优先取挂载值。
            detail = getattr(exc, "qoder_detail", "")
            if not detail:
                try:
                    detail = exc.read(600).decode("utf-8", "replace")
                except Exception:
                    detail = ""
            record_error(model, exc.code, detail,
                         elapsed_ms=int((time.time() - t_start) * 1000),
                         stream=want_stream,
                         account=account.uid if account else None,
                         key_id=self._key_id_for_usage(),
                         session_trace=usage_ctx)
            msg, etype = friendly_upstream_error(exc.code, detail)
            return self._error(exc.code, msg, etype)
        except Exception as exc:
            message = str(exc)
            record_error(model, 502, message,
                         elapsed_ms=int((time.time() - t_start) * 1000),
                         stream=want_stream,
                         account=account.uid if account else None,
                         key_id=self._key_id_for_usage(),
                         session_trace=usage_ctx)
            if message.startswith("no usable account"):
                return self._error(503, message
                                   + " - add or enable one at the dashboard (/)")
            return self._error(502, "upstream unreachable: %s" % exc)

        with upstream:
            holder = {"usage": None}
            if want_stream:
                # issue #178：响应头**推迟**到第一段真正要写给客户端的数据（或第一次
                # 心跳）再发。
                # 在此之前上游若已经失败（额度耗尽 / 模型拒绝 / 排队快速失败 / 空流），
                # 还能用正常的 HTTP 错误状态码 + JSON 说明返回。一旦先发了 200 响应头，
                # 失败就只能写成流里的错误块，而 ZCode 这类 AI SDK 客户端不会展示它，
                # 只会报「模型没有返回任何内容」，真实原因对用户不可见。
                committed = bool(getattr(self, "_chunked", False))
                emitted = False
                first_ms = None

                def _commit():
                    nonlocal committed
                    if not committed:
                        self._sse_begin()
                        committed = True

                def _heartbeat(data):
                    # 上游迟迟不吐首帧时照常发心跳保活（长上下文首字可达 40–70 秒），
                    # 此时才提交流。上游的应答帧——数据或错误——通常远早于第一次
                    # 心跳到达，所以早到的失败仍然能用 HTTP 错误状态码返回。
                    if not committed:
                        _commit()
                    self._sse_write(data)
                # 流内信封重试（同上：200 建流后信封投 418 的形态），仅在
                # 尚未向客户端写出任何上游字节时重开。
                attempts = 0
                cur = upstream
                pump_exc = None
                fast_queue, fast_wait = False, 0
                # issue #83: cross-realm failover at most once per request
                _switched71 = False
                try:
                    while True:
                        try:
                            for line in sse_with_heartbeat(
                                    recover_leaked_tool_calls(
                                        iter_inner_sse(cur, holder=holder, chat_display=True),
                                        allowed_names=_tool_names_from_payload(payload), audit=usage_ctx),
                                    _heartbeat,
                                    on_cancel=lambda _c=cur: _abort_upstream(_c)):
                                if first_ms is None:
                                    first_ms = int((time.time() - t_start) * 1000)
                                _commit()
                                emitted = True
                                self._sse_write(line)
                            break
                        except (BrokenPipeError, ConnectionResetError,
                                ConnectionAbortedError):
                            record_error(model, 499, "client disconnected while writing SSE",
                                         elapsed_ms=int((time.time() - t_start) * 1000),
                                         stream=True, account=account.uid if account else None,
                                         key_id=self._key_id_for_usage(),
                                         session_trace=usage_ctx)
                            return
                        except UpstreamStatus as exc:
                            _handle_envelope_account_cooldown(account, exc, model=model, session_key=session_key)
                            _q_wait = _envelope_queue_wait(exc)
                            if (_q_wait > 0 and queue_mode() == "fast"
                                    and not committed and not emitted):
                                # fast 的口径是“不等，立即给可重试错误 + Retry-After”，
                                # 对先 200 建流、再投递排队信封的形态同样适用。
                                pump_exc, fast_queue, fast_wait = exc, True, _q_wait
                                break
                            if should_retry_envelope(exc, emitted, attempts, usage_ctx=usage_ctx):
                                attempts += 1
                                log("chat in-stream envelope status %s on "
                                    "model '%s' (try %d/%d), reopening upstream"
                                    % (exc.status, model,
                                       min(attempts + 1, _queue_budget()),
                                       _queue_budget()),
                                    level="WARN", tag="chat")
                                # 决定放弃当前上游后先无条件关闭 cur（含原始 upstream），
                                # 立刻释放旧连接和并发租约，防止退避等待与重开期间自阻塞。
                                try:
                                    cur.close()
                                except Exception:
                                    pass
                                # 排队要按 retryAfterSeconds 等：可见模式下先把流开起来并
                                # 告知客户端，等待期间持续发心跳（否则空闲连接会被掐断）。
                                _notice = None
                                if _q_wait > 0 and queue_mode() == "visible":
                                    _notice = {"queued": True, "waited_seconds": int(time.time() - t_start),
                                               "wait_seconds": int(_q_wait),
                                               "budget_seconds": QUEUE_WAIT_BUDGET_SECS,
                                               "message": QUEUE_MSG_WAIT_ZH % int(time.time() - t_start)}
                                if _notice is not None:
                                    _commit()
                                if not self._wait_for_upstream_retry(
                                        _envelope_retry_wait(exc, attempts), info=_notice):
                                    record_error(model, 499, "client disconnected while waiting in queue",
                                                 elapsed_ms=int((time.time() - t_start) * 1000),
                                                 stream=True, account=account.uid if account else None,
                                                 key_id=self._key_id_for_usage(),
                                                 session_trace=usage_ctx)
                                    return
                                try:
                                    cur2, account, _ = open_upstream(
                                        payload, session_key=session_key,
                                        target_realm=req_realm,
                                        usage_ctx=usage_ctx,
                                        **({"only_account": account} if
                                           _is_image_conversion_timeout(exc.detail) else {}))
                                except Exception as rex:
                                    log("chat reopen failed: %s"
                                        % str(rex)[:160], level="WARN")
                                    pump_exc = exc
                                    break
                                cur = cur2
                                continue
                            # issue #71：排队耗尽 -> 先试另一区（同一模型、区域级排队），
                            # 仍不行再转成 429 + Retry-After，而不是把 403 丢给客户端。
                            _alt71 = ("" if (req_realm or self.headers.get("X-Realm")) else
                                      _alt_realm_ready(usage_ctx.get("realm") or req_realm, model))
                            if (_envelope_queue_wait(exc) > 0 and _alt71
                                    and not _switched71):
                                log("queue exhausted -> failing over to %s (issue #71)"
                                    % _alt71, level="WARN", tag="chat")
                                _switched71 = True
                                try:
                                    cur.close()
                                except Exception:
                                    pass
                                try:
                                    cur2, account, _ = open_upstream(
                                        payload, session_key=session_key,
                                        target_realm=_alt71,
                                        usage_ctx=usage_ctx)
                                except Exception as rex:
                                    log("cross-realm reopen failed: %s"
                                        % str(rex)[:120], level="WARN")
                                    pump_exc = _as_rate_limited_for_queue(exc, model)
                                    break
                                cur = cur2
                                continue
                            pump_exc = _as_rate_limited_for_queue(exc, model)
                            break
                finally:
                    if cur is not upstream:
                        try:
                            cur.close()
                        except Exception:
                            pass
                if pump_exc is not None:
                    exc = pump_exc
                    if fast_queue and not committed:
                        # 与 HTTP 层排队一致：503 + Retry-After + 中文原因，客户端自己重试
                        record_error(model, 503, exc.detail,
                                     elapsed_ms=int((time.time() - t_start) * 1000), stream=True,
                                     account=account.uid if account else None,
                                     key_id=self._key_id_for_usage(),
                                     session_trace=usage_ctx)
                        _msg, _et = friendly_upstream_error(503, exc.detail)
                        return self._error(503, _msg, _et, retry_after=int(fast_wait))
                    # issue #100：同上——RateLimited 没有 .status
                    _cst = _exc_http_status(exc, 429)
                    wall = int((time.time() - t_start) * 1000)
                    record_error(model, _cst, exc.detail,
                                 elapsed_ms=wall, stream=True,
                                 account=account.uid if account else None,
                                 key_id=self._key_id_for_usage(),
                                 session_trace=usage_ctx)
                    msg, etype = friendly_upstream_error(
                        _to_int_status(_cst), exc.detail)
                    if not committed:
                        # 客户端还没收到响应头：按普通 HTTP 错误返回（任何客户端都能
                        # 识别），排队类错误带 Retry-After；不再是 200 流里的错误块。
                        return self._error(_to_int_status(_cst), msg, etype,
                                           retry_after=(getattr(exc, "wait", None)
                                                        or getattr(exc, "retry_after", None)))
                    err = json.dumps({"error": {
                        "message": msg, "type": etype,
                        "code": _client_error_status(_cst, etype)}},   # issue #137
                        ensure_ascii=False)
                    try:
                        self._sse_write(("data: %s\n\n" % err).encode("utf-8"))
                        self._sse_write(b"data: [DONE]\n\n")
                    except Exception:
                        pass
                    self._sse_end()
                    return
                if not emitted:
                    record_error(model, 502, "empty upstream stream",
                                 elapsed_ms=int((time.time() - t_start) * 1000),
                                 stream=True, account=account.uid if account else None,
                                 key_id=self._key_id_for_usage(),
                                 session_trace=usage_ctx)
                    if not committed:
                        return self._error(502, EMPTY_UPSTREAM_STREAM_MESSAGE, "server_error")
                    err = json.dumps({"error": {
                        "message": "empty upstream stream",
                        "type": "server_error"}})
                    self._sse_write(("data: %s\n\n" % err).encode("utf-8"))
                    self._sse_write(b"data: [DONE]\n\n")
                    self._sse_end()
                    return
                self._sse_write(b"data: [DONE]\n\n")
                wall = int((time.time() - t_start) * 1000)
                usage_ctx["protocol"] = "openai_chat"
                record_usage(model, holder.get("usage"), stream=True,
                             elapsed_ms=wall, ttft_ms=first_ms,
                             gen_ms=(wall - first_ms)
                             if first_ms is not None else None,
                             fp=fp, account=account.uid,
                             effort=usage_ctx.get("effort"),
                             effort_requested=usage_ctx.get("effort_requested"),
                             key_id=self._key_id_for_usage(),
                             realm_reason=usage_ctx.get("realm_reason", ""),
                             session_trace=usage_ctx)
                self._sse_end()
                return
            try:
                result, account = aggregate_with_envelope_retry(
                    upstream, payload, session_key, req_realm, model,
                    holder, account, usage_ctx=usage_ctx)
            except RateLimited as exc:
                # issue #71 / #178：排队或限速耗尽 -> 429 + Retry-After + 可读原因。
                # RateLimited 不是 UpstreamStatus 的子类，此前落到通用分支变成
                # 502 "upstream stream error"，客户端既拿不到 Retry-After 也看不懂原因。
                record_error(model, 429, exc.detail,
                             elapsed_ms=int((time.time() - t_start) * 1000),
                             stream=want_stream,
                             account=account.uid if account else None,
                             key_id=self._key_id_for_usage(),
                             session_trace=usage_ctx)
                msg, etype = friendly_upstream_error(429, exc.detail)
                return self._error(429, msg, etype,
                                   retry_after=getattr(exc, "wait", None))
            except UpstreamStatus as exc:
                record_error(model, exc.status, exc.detail,
                             elapsed_ms=int((time.time() - t_start) * 1000),
                             stream=want_stream,
                             account=account.uid if account else None,
                             key_id=self._key_id_for_usage(),
                             session_trace=usage_ctx)
                code = exc.status if str(exc.status).isdigit() else 502
                try:
                    code = int(code)
                except Exception:
                    code = 502
                if code < 400 or code > 599:
                    code = 502
                msg, etype = friendly_upstream_error(
                    _to_int_status(exc.status), exc.detail)
                return self._error(code, msg, etype)
            except Exception as exc:
                record_error(model, 502, str(exc),
                             elapsed_ms=int((time.time() - t_start) * 1000),
                             stream=want_stream,
                             account=account.uid if account else None,
                             key_id=self._key_id_for_usage(),
                             session_trace=usage_ctx)
                return self._error(502, "upstream stream error: %s" % exc)
            if _is_empty_upstream(holder):
                # issue #178：上游一条 chunk 都没有，不能按“成功但没有内容”返回
                record_error(model, 502, "empty upstream stream",
                             elapsed_ms=int((time.time() - t_start) * 1000), stream=False,
                             account=account.uid if account else None,
                             key_id=self._key_id_for_usage(),
                             session_trace=usage_ctx)
                return self._error(502, EMPTY_UPSTREAM_STREAM_MESSAGE, "server_error")
            wall = int((time.time() - t_start) * 1000)
            _capture_chat_obj_trace(result, usage_ctx)
            usage_ctx["protocol"] = "openai_chat"
            first_at = result.get("first_chunk_at")
            first_ms = int((first_at - t_start) * 1000) if first_at else None
            record_usage(model, result.get("usage"), stream=False,
                         elapsed_ms=wall, ttft_ms=first_ms,
                         gen_ms=(wall - first_ms) if first_ms is not None else None,
                         fp=fp, account=account.uid,
                         effort=usage_ctx.get("effort"),
                         effort_requested=usage_ctx.get("effort_requested"),
                         key_id=self._key_id_for_usage(),
                         realm_reason=usage_ctx.get("realm_reason", ""),
                         session_trace=usage_ctx)
            result["model"] = _chat_display_model(result.get("model"), usage_ctx)
            return self._json(200, result)


def acc_realm(account):
    return account.realm if account else CURRENT_REALM


def open_upstream_for_ready_account(payload, account, session_key=None,
                                    target_realm=None, usage_ctx=None):
    """指定账号且必须就绪的独立建流入口（供缓存保活使用，不走诊断绕过语义）。

    校验池内当前对象身份、未失效标记、启用状态以及完整 ready(model) 护栏
    （含冷却、熔断、余额停放与预算护栏）；不就绪则直接抛 LookupError 拒绝建流。
    """
    model = str((payload or {}).get("model") or "")
    live = POOL.get(account.uid) if (POOL is not None and account is not None) else account
    if (account is None
            or live is not account
            or getattr(account, "_superseded", False)
            or not account.enabled
            or not account.ready(model=model, allow_refresh=True)):
        uid_prefix = (getattr(account, "uid", "") or "")[:8]
        raise LookupError("account %s unavailable or not ready" % uid_prefix)
    ctx = {} if usage_ctx is None else usage_ctx
    ctx["_only_account_require_ready"] = True
    try:
        return open_upstream(payload, session_key=session_key,
                             target_realm=target_realm, usage_ctx=ctx,
                             only_account=account)
    finally:
        ctx.pop("_only_account_require_ready", None)


def _keepalive_send(entry):
    """保温一次：同 payload、同账号、同 session_id，stream=False + max_tokens=1。

    由 qoder_keepalive 后台线程在会话闲置超过 QD_CACHE_KEEPALIVE_INTERVAL
    后调用（默认 240s，小于上游 ~5min TTL）。session_key 传登记时的最终
    session_id，open_upstream 会把它当作窗口键原样回填 —— 与原请求同一个
    会话身份；前缀逐字节相同 → 命中上游缓存并续期，消耗 ≈ 一次缓存读。
    记账 key_id=keepalive，面板可见可审计。失败抛异常由 tick 淘汰该会话。
    """
    acc = POOL.get(entry["account_uid"]) if POOL else None
    if (acc is None
            or getattr(acc, "_superseded", False)
            or not acc.enabled
            or not acc.ready(model=entry["model"], allow_refresh=True)):
        raise LookupError("keepalive: account %s unavailable or not ready"
                          % (entry["account_uid"] or "")[:8])
    payload = dict(entry["payload"])
    payload["stream"] = False
    payload["max_tokens"] = 1
    usage_ctx = {"_keepalive_session_id": entry["session_id"]}
    resp, used, _enc = open_upstream_for_ready_account(
        payload, acc, session_key=entry["session_id"],
        target_realm=entry["realm"] or None, usage_ctx=usage_ctx)
    try:
        obj = aggregate_stream(resp, entry["model"], holder={"usage": None})
    finally:
        try:
            resp.close()
        except Exception:
            pass
    usage = obj.get("usage") or {}
    if usage:
        try:
            record_usage(entry["model"], usage, stream=False,
                         account=(used.uid if used else None)
                         or entry["account_uid"],
                         key_id="keepalive",
                         realm_reason=usage_ctx.get("realm_reason", ""),
                         session_trace=usage_ctx)
        except Exception:
            pass
    return usage


def _write_local_account_backup(accounts_dir, destination):
    """Save a restorable backup with exclusive creation and private POSIX mode."""
    base = os.path.realpath(accounts_dir)
    target = os.path.realpath(destination)
    try:
        inside = os.path.normcase(os.path.commonpath((base, target))) == os.path.normcase(base)
    except ValueError:  # Different drive letters on Windows.
        inside = False
    if inside:
        raise ValueError("backup destination must be outside the account directory")
    if not os.path.isdir(base):
        raise ValueError("account directory does not exist")
    failures = []
    accounts = qoder_accounts.AccountPool(base, log=failures.append).load()
    if failures:
        raise OSError("some account files could not be read; no backup written")
    doc = qoder_accounts.build_export_document(accounts, include_secrets=True)
    body = (json.dumps(doc, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    fd = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(body)
    except BaseException:
        try:
            os.unlink(destination)
        except OSError:
            pass
        raise
    return doc["count"]


def main():
    global POOL, ACCOUNTS_DIR, API_KEY, SYSTEM_PROMPT, USAGE_DIR, USAGE_LOG, \
        USAGE_SUMMARY, SCHEDULER, _ACTIVE_SERVER, NETWORK_AUTH_REQUIRED
    ap = argparse.ArgumentParser(
        description="Qoder (qoder.com.cn / qoder.com) -> OpenAI-compatible proxy")
    ap.add_argument("--host", default=os.environ.get("HOST") or "127.0.0.1")
    # 8788 被 mimo-api-proxy.mjs 占用，8789 是 wb-proxy 默认端口；
    # Qoder 网关默认 8790。Docker 显式传 --port 8790。
    ap.add_argument("--port", type=int,
                    default=int(os.environ.get("PORT") or "8790"))
    ap.add_argument("--lan", action="store_true",
                    help="listen on every interface so other devices on the "
                         "LAN can reach it (implies --host 0.0.0.0 and forces "
                         "an api key)")
    ap.add_argument("--api-key",
                    default=os.environ.get("API_KEY")
                    or os.environ.get("QD_PROXY_KEY") or None,
                    help="require this bearer token on /v1/* (optional)")
    ap.add_argument("--system-prompt",
                    help="system message used when the request has none "
                         "(if omitted, follow the panel's template prompt setting)")
    ap.add_argument("--usage-dir", default=None,
                    help="where to store usage.jsonl / usage-summary.json "
                         "(default: ./usage)")
    ap.add_argument("--accounts-dir",
                    default=os.environ.get("ACCOUNTS_DIR") or None,
                    help="where the per-account credential files live "
                         "(default: ./accounts)")
    ap.add_argument("--panel-password", default=None,
                    help="set an explicit panel password on startup (prefer the local prompt)")
    offline = ap.add_mutually_exclusive_group()
    offline.add_argument("--set-panel-password", action="store_true",
                         help="set or reset the panel password interactively, without starting the server")
    offline.add_argument("--backup-accounts", metavar="FILE",
                         help="write a restorable account backup to a new file without starting the server")
    offline.add_argument("--import-local-credential", metavar="FILE",
                         help="import a local credentials file without starting the server")
    offline.add_argument("--encrypt-accounts", action="store_true",
                         help="encrypt stored account tokens on disk using Windows DPAPI without starting the server")
    offline.add_argument("--decrypt-accounts", action="store_true",
                         help="decrypt Windows DPAPI-protected account tokens back to plaintext without starting the server")
    ap.add_argument("--credential-format", choices=("cli", "app"), default=None,
                    help="input format for --import-local-credential (default: cli)")
    ap.add_argument("--credential-realm", choices=("cn", "intl"), default=None,
                    help="required input realm for --import-local-credential")
    ap.add_argument("--pid-file", default=None,
                    help="write the server PID to this file (stop.bat uses it; "
                         "removed on exit)")
    args = ap.parse_args()
    if args.accounts_dir:
        ACCOUNTS_DIR = os.path.abspath(args.accounts_dir)
    if args.import_local_credential is None and (args.credential_realm or args.credential_format):
        ap.error("credential options require --import-local-credential")
    if (args.set_panel_password or args.backup_accounts is not None
            or args.import_local_credential is not None
            or args.encrypt_accounts or args.decrypt_accounts):
        if args.panel_password is not None:
            ap.error("--panel-password is a server startup option")
        try:
            if args.set_panel_password:
                if not sys.stdin.isatty():
                    ap.error("--set-panel-password needs an interactive terminal")
                password = getpass.getpass("New panel password: ")
                if password != getpass.getpass("Confirm panel password: "):
                    ap.error("passwords did not match")
                qoder_settings.set_panel_password(ACCOUNTS_DIR, password)
                print("Panel password set; existing panel sessions are invalidated.")
            elif args.backup_accounts is not None:
                count = _write_local_account_backup(ACCOUNTS_DIR, args.backup_accounts)
                print("Local backup written (%d accounts)." % count)
            elif args.encrypt_accounts:
                count = qoder_accounts.encrypt_accounts_in_dir(ACCOUNTS_DIR)
                print("Encrypted %d account file(s) with Windows DPAPI." % count)
            elif args.decrypt_accounts:
                count = qoder_accounts.decrypt_accounts_in_dir(ACCOUNTS_DIR)
                print("Decrypted %d account file(s) back to plaintext." % count)
            else:
                if not args.credential_realm:
                    ap.error("--import-local-credential requires --credential-realm")
                try:
                    pool = qoder_accounts.AccountPool(ACCOUNTS_DIR)
                    pool.load()
                    qoder_accounts.import_local_credential_file(args.import_local_credential,
                        args.credential_realm, args.credential_format or "cli")
                except Exception:
                    ap.error("local credential import failed: check path, permissions, format and companion files")
                print("Local credential imported. Restart the gateway to reload accounts.")
        except (ValueError, OSError, EOFError) as exc:
            ap.error(str(exc))
        return
    if not qoder_fingerprint.no_machine_salt_env():
        try:
            _msalt = qoder_settings.ensure_machine_salt(ACCOUNTS_DIR)
            qoder_fingerprint.set_install_salt(_msalt)
        except Exception:
            pass
    if qoder_accounts.vpc_config_error():
        sys.stderr.write(
            "[ERROR] invalid QD_CN_VPC_ENDPOINT: %s\n"
            "        expected an instance name (e.g. acme) or one of\n"
            "        acme.vpc.qoder.com.cn / acme-openapi.vpc.qoder.com.cn /\n"
            "        acme-gateway.vpc.qoder.com.cn\n"
            % qoder_accounts.vpc_config_error())
        raise SystemExit(1)
    qoder_logpaths.install_stream_logging(os.path.dirname(os.path.abspath(__file__)))
    if not args.usage_dir and not os.environ.get("QD_PROXY_USAGE_DIR"):
        _migration = qoder_logpaths.migrate_legacy_usage(
            os.path.dirname(os.path.abspath(__file__)), USAGE_DIR)
        if _migration["copied"] or _migration["conflicts"]:
            log("legacy usage preserved: copied=%s conflicts=%s" %
                (_migration["copied"], _migration["conflicts"]), tag="system")

    if args.lan and args.host == "127.0.0.1":
        args.host = "0.0.0.0"
    if args.usage_dir:
        USAGE_DIR = os.path.abspath(args.usage_dir)
        USAGE_LOG = os.path.join(USAGE_DIR, "usage.jsonl")
        USAGE_SUMMARY = os.path.join(USAGE_DIR, "usage-summary.json")

    # 拒绝启动第二份：Windows 上 SO_REUSEADDR 会让两个 socket 绑同一端口，
    # 连接被静默分流，极难诊断。
    #
    # issue #89：只问「有没有人应答 /health」会把「刚收到 SIGTERM、还在收尾的旧
    # 实例」误判成健康双开——升级（kill 后立刻 start）时几乎必撞。现在按 应答者
    # 的 pid 是否还活着 分类，并对「端口尚未释放」做有限重试。
    def _probe_health(timeout=2.0):
        try:
            url = "http://%s:%d/health" % (
                "127.0.0.1" if args.host == "0.0.0.0" else args.host,
                args.port)
            # Bypass any system/env HTTP_PROXY when probing loopback /health.
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with opener.open(url, timeout=timeout) as probe:
                return json.loads(probe.read().decode("utf-8"))
        except Exception:
            return None

    existing = None
    for _attempt in range(3):
        existing = _probe_health()
        if classify_existing_instance(existing) != "stale":
            break
        print()
        print("  [WARN] %d 端口仍有人在应答 /health，但它的进程已经退出"
              % args.port)
        print("         （旧实例正在释放端口）。继续启动新实例：等待 %d/3 ..."
              % (_attempt + 1))
        sys.stdout.flush()
        time.sleep(1.2)
        existing = None
    _kind = classify_existing_instance(existing)
    if _kind == "foreign":
        who = (existing or {}).get("service") or "an unknown HTTP service"
        print()
        print("  [ERROR] port %d is already taken by another program: %s"
              % (args.port, who))
        print("          qd-proxy itself is NOT running - nothing was "
              "started.")
        print()
        print("  Fix: start qoder-proxy on a different port, e.g.")
        print("          %s %d" % (START_SCRIPT, args.port + 1))
        print("          python qoder_proxy.py --port %d" % (args.port + 1))
        print()
        for cmd in port_owner_hint(args.port):
            print("  Check who owns the port:  %s" % cmd)
        print()
        raise SystemExit(1)
    if _kind == "healthy":
        print()
        print("  [已有一个反代在 %d 端口运行，无需重复启动]" % args.port)
        print("  PID: %s · 版本: %s · 启动于: %s"
              % (existing.get("pid") or "?", existing.get("version") or "?",
                 existing.get("started_iso") or "?"))
        print("  账号: %s @ %s" % (existing.get("uid", "?"),
                                   existing.get("domain", "?")))
        print("  看板: http://127.0.0.1:%d/" % args.port)
        print()
        print("  如果要重启: 用 stop 脚本（Windows: stop-qoder-proxy.bat /"
              " Linux·macOS: ./stop-qoder-proxy.sh），再启动本程序。")
        print()
        return

    API_KEY = args.api_key
    SYSTEM_PROMPT = args.system_prompt
    NETWORK_AUTH_REQUIRED = args.lan or not _is_loopback(args.host)
    global API_KEY_FILE_SET
    saved_key, key_from_panel = qoder_settings.api_key_override(ACCOUNTS_DIR)
    if key_from_panel and not args.api_key:
        API_KEY = saved_key
        API_KEY_FILE_SET = True
    # A persisted empty legacy key may disable auth only on a local listener.
    if NETWORK_AUTH_REQUIRED and not API_KEY:
        try:
            API_KEY, _ = qoder_settings.ensure_launcher_key(ACCOUNTS_DIR)
        except OSError:
            ap.error("could not read or save gateway settings; server not started")
    if args.panel_password is not None:
        try:
            qoder_settings.set_panel_password(ACCOUNTS_DIR, args.panel_password)
        except (OSError, ValueError) as exc:
            ap.error(str(exc))
        log("panel      : password set from --panel-password")
    elif qoder_settings.panel_password_is_default(ACCOUNTS_DIR):
        log("panel locked: run python qoder_proxy.py --set-panel-password "
            "locally with the same accounts directory", level="WARN")

    POOL = qoder_accounts.AccountPool(ACCOUNTS_DIR, log=log)
    POOL.load()
    load_persisted_realm()
    load_persisted_outbound_proxy()
    # task-61：把设置里的护栏阈值 + free 名单**同批**推给池（R3）；阈值全 0 时
    # 不产生任何副作用，任一 > 0 则惰性启动后台上新线程（G1 的恢复路径）。
    try:
        POOL.apply_settings(limits_data=qoder_settings.limits_data(ACCOUNTS_DIR),
                            free_models=free_model_names(CURRENT_REALM))
    except Exception as exc:
        log("quota limits apply failed at startup: %s" % exc, level="WARN")
    # issue #43：余额刷新与护栏**解耦**——护栏阈值全 0 时也要能刷新「用过的号」。
    # 默认 5 分钟合并一次，空闲不轮询（QD_CREDITS_USAGE_INTERVAL 可调）。
    global CREDITS_USAGE_REFRESHER
    try:
        CREDITS_USAGE_REFRESHER = qoder_accounts.CreditsUsageRefresher(
            POOL, log=log)
        CREDITS_USAGE_REFRESHER.start()
        log("credits usage refresher started (interval=%ds)"
            % CREDITS_USAGE_REFRESHER.interval_seconds, tag="credits")
    except Exception as exc:
        CREDITS_USAGE_REFRESHER = None
        log("credits usage refresher failed to start: %s" % exc, level="WARN")
    # issue #57：容器出口反代**国际版**容易被上游风控（聊天变排队）。检测到
    # 容器 + intl 账号时给出明确告警——不阻断，只提示换自建出口或改用国内版。
    try:
        _intl = [a for a in (POOL.accounts if POOL else [])
                 if getattr(a, "realm", "") == "intl" and a.enabled]
        if _intl and _in_container():
            log("container egress + intl accounts detected (%d): upstream may "
                "rate-limit or queue the intl gateway from datacenter IPs. "
                "Prefer a residential egress or the CN realm (issue #57)."
                % len(_intl), level="WARN", tag="realm")
    except Exception:
        pass
    # issue #64：容器/部署自检——时钟漂移会让 COSY 签名直接 401，
    # 账户目录不可写会让设备身份无法持久（重建即换设备）。
    # 网络时钟漂移探测放到端口绑定后的后台线程异步执行，避免阻塞本地监听就绪。
    try:
        _env = env_report()
        log("env: container=%s proxy=%s accounts_writable=%s identity_cached=%s "
            "clock_skew=%ss traffic_guard=%s"
            % (_env["container"], _env["proxy"], _env["accounts_writable"],
               _env["identity_cached"],
               "?" if _env["clock_skew_s"] is None else _env["clock_skew_s"],
               _env["traffic_guard"]),
            tag="realm")
        if not _env["accounts_writable"]:
            log("accounts dir is not writable: device identity cannot persist, "
                "container rebuild will look like a new device (issue #18)",
                level="WARN", tag="realm")
    except Exception:
        pass
    from qoder_scheduler import Scheduler
    SCHEDULER = Scheduler(POOL, usage_dir=USAGE_DIR)
    SCHEDULER.start()

    if not POOL.accounts:
        # 永不静默采用本机客户端登录：先报告扫描结果，由用户在看板确认导入。
        try:
            detected = qoder_accounts.scan_desktop_credentials()
        except Exception:
            detected = []
        usable = [d for d in detected if d.get("valid")]
        if usable:
            log("no accounts yet - detected %d local credential(s), NOT importing"
                % len(usable))
            for d in usable:
                log("  available: %s  %s  %s" % (
                    (d.get("uid") or "?")[:8], d.get("nickname") or "(no name)",
                    d.get("realmName") or d.get("realm")))
            log("open the dashboard and click [Scan local credentials] to import")
        else:
            log("no accounts yet - no local Qoder credentials found on this machine")
        # 不在这里退出：看板必须可达，才能通过浏览器完成登录。
    rep = current_account()
    log("accounts   : %d total, %d usable"
        % (len(POOL.accounts), POOL.count_ready()))
    for account in POOL.accounts:
        log("  - %s  %s  %s  %s" % (
            account.uid[:8], account.nickname or "(no name)",
            account.realm, account.domain))
    log("store      : %s" % ACCOUNTS_DIR)
    log("credential : %s" % (rep.path if rep else "-"))
    log("account    : %s @ %s" % (rep.uid if rep else "-",
                                  rep.domain if rep else "-"))
    log("realm      : %s (%s)" % (
        CURRENT_REALM,
        get_realm_config(CURRENT_REALM).get("domain") or "qoder.com.cn"))
    if qoder_accounts.vpc_configured():
        _cn = qoder_accounts.get_realm_config("cn")
        log("vpc        : %s (openapi=%s gateway=%s)"
            % (qoder_accounts.vpc_instance(), _cn["openapi"], _cn["gateway"]),
            tag="realm")
        if CURRENT_REALM != "cn":
            log("VPC endpoint is CN-only, but the current realm is %s - "
                "switch to CN in the dashboard or set QD_PROXY_DEFAULT_REALM=cn"
                % CURRENT_REALM, level="WARN", tag="realm")
    log("catalog    : %s" % (BASEPROMPT_PATH if BASEPROMPT
                             else "baseprompt.json MISSING"))

    if args.host == "0.0.0.0":
        ips = local_ip_addresses() or ["<this-pc-ip>"]
        print()
        print("  " + "=" * 62)
        print("  LAN MODE - reachable from other devices")
        print()
        for ip in ips:
            print("    API       : http://%s:%s/v1" % (ip, args.port))
            print("    Dashboard : http://%s:%s/" % (ip, args.port))
        print()
        print("    Clients: use the API address and a configured API key.")
        print("    Manage keys in the authenticated panel. If auto-generated,")
        print("    the launcher key is stored in the server's accounts/settings.json.")
        print()
        if IS_WINDOWS:
            print("    If nothing can connect, allow python through the")
            print("    firewall: run %s once as administrator." % FIREWALL_SCRIPT)
        else:
            print("    If nothing can connect, open the port in the firewall")
            print("    once:  sudo ./%s %d" % (FIREWALL_SCRIPT, args.port))
        print("  " + "=" * 62)
        print()
        sys.stdout.flush()

    if not POOL.accounts:
        print()
        print("  " + "=" * 62)
        print("  NO ACCOUNTS YET")
        print()
        print("  Open the dashboard and click [+ 添加账号 (OAuth)]:")
        print("      http://127.0.0.1:%d/" % args.port)
        print()
        print("  The browser flow adds the account automatically.")
        print("  This window must stay open.")
        print("  " + "=" * 62)
        print()
        sys.stdout.flush()

    # issue #89：旧实例刚退出时端口可能还没释放——有限重试，并在此期间复查
    # /health：如果是**健康**实例起来了，就按「已在运行」退出而不是报错。
    server = None
    for _attempt in range(3):
        try:
            server = _ExclusiveHTTPServer((args.host, args.port), Handler)
            break
        except OSError as exc:
            _kind2 = classify_existing_instance(_probe_health(1.0))
            if _kind2 == "healthy":
                print()
                print("  [已有一个反代在 %d 端口运行，无需重复启动]" % args.port)
                print("  看板: http://127.0.0.1:%d/" % args.port)
                print()
                return
            # A failed TCP probe cannot prove TIME_WAIT: a listener may be
            # bound but not accepting, filtered, or start after the probe.
            # Keep exclusive binding on every retry; never fall back to reuse.
            if _attempt < 2:
                print("  [WARN] bind %s:%d 失败（%s）——端口可能仍在释放，"
                      "重试 %d/3 ..." % (args.host, args.port, exc, _attempt + 1))
                sys.stdout.flush()
                time.sleep(1.5)
                continue
            print()
            print("  [ERROR] failed to listen on %s:%d - %s"
                  % (args.host, args.port, exc))
            print("          the port is reserved or held by another program")
            print("          (possibly a qd-proxy instance that is still shutting down);")
            print("          qd-proxy did NOT start.")
            print()
            print("  Fix: wait a second and retry, stop the program holding the")
            print("       port, or pick another port:")
            for cmd in port_owner_hint(args.port):
                print("          %s" % cmd)
            print("          %s %d" % (START_SCRIPT, args.port + 1))
            print()
            raise SystemExit(1)
    log("listening  : http://%s:%d/v1  (api key: %s)"
        % (args.host, args.port, "on" if auth_required() else "off"))
    log("dashboard  : http://%s:%d/" % (args.host, args.port))
    # 面板「关闭网关」只允许作用于本进程真正在服务的监听器：把它登记下来，
    # schedule_shutdown() 才有对象可关（子进程/测试里会是 None）。
    global _ACTIVE_SERVER, _ACTIVE_DROP_PID
    _ACTIVE_SERVER = server
    # issue #50：端口独占绑定成功后再把 PID 落盘，避免重复启动/绑定失败覆盖或
    # 误删正在运行实例的 PID 文件；退出时按 PID 归属校验后再删除。
    _drop_pid = _register_pid_file(args.pid_file) if args.pid_file else None
    _ACTIVE_DROP_PID = _drop_pid

    # 启动预热（后台线程，不阻塞监听）：拉一次动态模型清单并注册显示名，
    # 让「客户端跳过 /v1/models 直接发新模型名」的第一条请求也能解析对
    # （官方改显示名窗口期，如 kmodel_latest 的 Kimi-K3 -> Kimi-K3.1-Pro）。
    # 失败静默——落盘缓存 / 本机目录缓存 / 冻结别名表仍然兜底。
    def _warm_models():
        for _r in ("cn", "intl"):
            try:
                fetch_models(realm=_r)
            except Exception:
                pass
        try:
            if POOL is not None:
                POOL.apply_quota_limits(free_models=free_model_names(CURRENT_REALM))
        except Exception:
            pass
        try:
            _skew = _measure_clock_skew()
            if _skew is not None and abs(_skew) > 120:
                log("clock skew %ss detected: COSY signatures are time-based and will "
                    "fail with 401 - fix container time sync (issue #64)" % _skew,
                    level="WARN", tag="realm")
        except Exception:
            pass

    _warm = threading.Thread(target=_warm_models, name="qd-models-warm",
                             daemon=True)
    _warm.start()
    # 缓存保温线程（可选，默认关闭）：会话闲置超过上游缓存 TTL 前用同
    # payload 发一个 max_tokens=1 的最小请求续期，避免闲置后首发全量重写。
    if qoder_keepalive.enabled():
        qoder_keepalive.configure(_keepalive_send)
        qoder_keepalive.start_loop()
        log("cache keepalive on: interval=%ss max_age=%ss max_convs=%s"
            % (qoder_keepalive.interval(), qoder_keepalive.max_age(),
               qoder_keepalive.max_convs()), tag="keepalive")
    def _console_close_cleanup():
        _before_forced_exit()

    # 进程生命周期内保持 handler 引用：SetConsoleCtrlHandler 存的是裸指针，
    # 回调被 GC 会在关窗时崩溃。
    _ctrl_handler = install_console_close_handler(on_close=_console_close_cleanup)
    serve_http_server(server)


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    main()
