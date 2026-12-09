# -*- coding: utf-8 -*-
"""多通道 Webhook 告警引擎（纯 Python 标准库，零第三方依赖）。

支持通道：
  - generic  : 通用 JSON Webhook（可选 X-Qoder2API-Signature: sha256=<hmac>）
  - feishu   : 飞书 / Lark 群机器人（可选 timestamp + HMAC-SHA256 签名）
  - dingtalk : 钉钉群机器人 Markdown（可选 timestamp + HMAC-SHA256 签名）
  - wecom    : 企业微信群机器人 Markdown
  - telegram : Telegram Bot sendMessage（支持填完整 Bot URL 或带 chat_id）
  - discord  : Discord Webhook Embed
  - bark     : Bark iOS 推送

安全与可靠性设计：
  - 默认严格仅放行公网 HTTPS 目标（通过 qoder_net_policy.ip_is_public + DNS 钉死连接防重绑定，禁止 3xx 跳转）；
  - 仅在环境变量 QD_WEBHOOK_ALLOW_PRIVATE=1 显式开启时才允许内网/HTTP 目标（绝不通过面板开关绕过）；
  - URL 路径令牌与查询参数在 GET/日志中自动脱敏；密文仅在目标 origin 未变化时支持留空沿用；
  - 业务热路径只入有界队列，由后台单线程异步投递，绝不阻塞推理请求或在账号锁内发网络请求；
  - 按 (target_id, event, subject) 去重冷却，低积分支持滞回防刷屏。
"""
import base64
from collections import deque
import hashlib
import hmac
import http.client
import json
import os
import queue
import re
import secrets
import socket
import ssl
import threading
import time
import urllib.parse
import urllib.request

import qoder_net_policy

CHANNEL_TYPES = (
    "generic",
    "feishu",
    "dingtalk",
    "wecom",
    "telegram",
    "discord",
    "bark",
)

EVENT_TYPES = (
    "needs_relogin",
    "account_risk",
    "credits_low",
    "credits_expiring",
    "token_expiring",
    "checkin_summary",
)

DEFAULT_EVENTS = {
    "needs_relogin": True,
    "account_risk": True,
    "credits_low": True,
    "credits_expiring": True,
    "token_expiring": True,
    "checkin_summary": True,
}

MAX_TARGETS = 16
MAX_DELIVERIES = 50
MAX_RESPONSE_BYTES = 64 * 1024
DEFAULT_TIMEOUT_SECS = 8.0

_DISPATCH_QUEUE = queue.Queue(maxsize=256)
_WORKER_LOCK = threading.Lock()
_WORKER_STARTED = False
_COOLDOWN_LOCK = threading.Lock()
_COOLDOWN_MAP = {}       # (target_id, event, subject) -> last_sent_monotonic
_LOW_CREDIT_ARMED = {}   # uid -> bool (True = currently in low-credit alerted state)
_DELIVERIES_LOCK = threading.Lock()
_DELIVERIES = deque(maxlen=MAX_DELIVERIES)

_ENV_TRUE = ("1", "true", "yes", "on")


def allow_private_env():
    """仅由环境变量 QD_WEBHOOK_ALLOW_PRIVATE=1 决定是否允许内网/HTTP Webhook。"""
    return str(os.environ.get("QD_WEBHOOK_ALLOW_PRIVATE") or "").strip().lower() in _ENV_TRUE


def default_config():
    return {
        "enabled": False,
        "cooldown_minutes": 30,
        "low_credit_threshold": 100,
        "expiring_warn_days": 3,
        "events": dict(DEFAULT_EVENTS),
        "targets": [],
    }


def _url_origin(url):
    try:
        p = urllib.parse.urlsplit(str(url or "").strip())
        scheme = (p.scheme or "").lower()
        host = (p.hostname or "").lower().rstrip(".")
        port = p.port or (443 if scheme == "https" else 80 if scheme == "http" else 0)
        if not scheme or not host:
            return ("", "", 0)
        return (scheme, host, port)
    except Exception:
        return ("", "", 0)


_SAFE_PATH_SEGMENTS = frozenset({
    "api", "v1", "v2", "v3", "bot", "hook", "hooks", "webhook", "webhooks",
    "open-apis", "cgi-bin", "robot", "send", "push", "notify", "slack",
    "github", "messages", "sendmessage", "sendphoto", "senddocument",
})


def mask_webhook_url(url):
    """脱敏 Webhook URL 中的路径令牌与查询参数值（保留 scheme/host/安全前缀便于辨认）。"""
    raw = str(url or "").strip()
    if not raw:
        return ""
    try:
        p = urllib.parse.urlsplit(raw)
        if not p.scheme or not p.hostname:
            return "***"
        host = p.hostname
        if ":" in host and not host.startswith("["):
            host = "[%s]" % host
        netloc = "%s:%d" % (host, p.port) if p.port else host

        # Redact sensitive path segments anywhere in the path (Telegram bot token,
        # Discord /webhooks/<id>/<token>/slack, Bark /<device_key>/push, Feishu/WeCom tokens)
        segs = p.path.split("/")
        masked_segs = []
        for seg in segs:
            if not seg:
                masked_segs.append("")
                continue
            low = seg.lower()
            if low.startswith("bot") and ":" in seg:
                masked_segs.append("bot***")
            elif low not in _SAFE_PATH_SEGMENTS and (
                len(seg) >= 12 or re.search(r"[0-9a-fA-F_-]{10,}", seg)
            ):
                if len(seg) > 8:
                    masked_segs.append(seg[:4] + "***" + seg[-2:])
                else:
                    masked_segs.append("***")
            else:
                masked_segs.append(seg)
        masked_path = "/".join(masked_segs)

        masked_query = ""
        if p.query:
            q_out = []
            for part in p.query.split("&"):
                if not part:
                    continue
                if "=" in part:
                    k, _ = part.split("=", 1)
                    q_out.append("%s=***" % k)
                else:
                    q_out.append("***")
            masked_query = "&".join(q_out)

        return urllib.parse.urlunsplit((p.scheme.lower(), netloc, masked_path, masked_query, ""))
    except Exception:
        return "***"


def validate_webhook_url_candidates(url, allow_private=None, resolve_dns=True, allow_proxy_fakeip=False):
    """校验 Webhook URL 并执行 SSRF 防护，返回 (normalized_url, pinned_ips_list)。

    IPv4 候选优先于 IPv6，以便纯 IPv4 宿主机在 AAAA 排前时自动回退。失败抛出 ValueError。
    """
    raw = str(url or "").strip()
    if not raw:
        raise ValueError("Webhook URL 不能为空")
    if len(raw) > 2048:
        raise ValueError("Webhook URL 长度超限")
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in raw) or "\\" in raw:
        raise ValueError("Webhook URL 包含非法空白或控制字符")

    p = urllib.parse.urlsplit(raw)
    scheme = (p.scheme or "").lower()
    priv_ok = allow_private_env() if allow_private is None else bool(allow_private)
    if scheme == "https":
        pass
    elif scheme == "http" and priv_ok:
        pass
    else:
        raise ValueError("Webhook URL 必须使用 https://（如需内网 HTTP 请设置环境变量 QD_WEBHOOK_ALLOW_PRIVATE=1）")

    if p.username is not None or p.password is not None:
        raise ValueError("Webhook URL 不允许内嵌用户名或密码")
    if p.fragment:
        raise ValueError("Webhook URL 不允许包含 #fragment")

    host = (p.hostname or "").strip().lower().rstrip(".")
    if not host or "%" in host:
        raise ValueError("Webhook URL 缺少合法主机名")
    try:
        port = p.port
    except ValueError:
        raise ValueError("Webhook URL 端口非法")
    if port is not None and not (1 <= port <= 65535):
        raise ValueError("Webhook URL 端口超出范围")

    if not priv_ok:
        if qoder_net_policy.is_noncanonical_ip_literal(host):
            raise ValueError("Webhook 不允许使用非规范 IP 字面量: %s" % host)
        if qoder_net_policy.is_local_hostname(host) or qoder_net_policy.is_loopback_host(host):
            raise ValueError("Webhook 不允许指向本机或内网主机名: %s" % host)
        parsed_ip = qoder_net_policy.parse_ip(host)
        if parsed_ip is not None:
            if not qoder_net_policy.ip_is_public(parsed_ip):
                raise ValueError("Webhook 不允许指向私网/保留 IP: %s" % host)
            return (p.geturl(), [str(parsed_ip)])

    if not resolve_dns:
        return (p.geturl(), [])

    effective_port = port or (443 if scheme == "https" else 80)
    try:
        infos = socket.getaddrinfo(host, effective_port, proto=socket.IPPROTO_TCP)
    except OSError as exc:
        if allow_proxy_fakeip:
            # 代理出口场景允许本机无直连 DNS 时交由出口代理解析（前提已通过全部非公网主机名/字面量校验）
            return (p.geturl(), [])
        raise ValueError("Webhook 主机 DNS 解析失败: %s (%s)" % (host, exc))
    if not infos:
        if allow_proxy_fakeip:
            return (p.geturl(), [])
        raise ValueError("Webhook 主机未解析到有效 IP: %s" % host)

    v4_ips = []
    v6_ips = []
    seen_ips = set()
    for family, _type, _proto, _canon, sockaddr in infos:
        ip_str = sockaddr[0]
        if not priv_ok and not qoder_net_policy.ip_is_public(ip_str):
            if allow_proxy_fakeip and qoder_net_policy.is_fake_ip(ip_str):
                # Clash / Mihomo TUN Fake-IP (198.18.0.0/15) 仅用于代理转发，跳过假 IP 但仍严格拦截真实私网/回环 IP
                continue
            raise ValueError("Webhook 目标解析到非公网地址并已拦截: %s -> %s" % (host, ip_str))
        if ip_str in seen_ips:
            continue
        seen_ips.add(ip_str)
        if family == socket.AF_INET:
            v4_ips.append(ip_str)
        else:
            v6_ips.append(ip_str)
    return (p.geturl(), v4_ips + v6_ips)


def validate_webhook_url(url, allow_private=None, resolve_dns=True, allow_proxy_fakeip=False):
    """校验 Webhook URL 并执行 SSRF 防护。

    返回 (normalized_url, pinned_ip_or_none)。失败时抛出 ValueError。
    """
    norm_url, ips = validate_webhook_url_candidates(
        url, allow_private=allow_private, resolve_dns=resolve_dns, allow_proxy_fakeip=allow_proxy_fakeip,
    )
    return (norm_url, ips[0] if ips else None)


def normalize_webhooks_config(raw, prev=None, validate_urls=True, resolve_dns=False):
    """白名单归一化 Webhook 配置，并基于 origin 绑定安全保留脱敏 URL 与密文。"""
    base = default_config()
    if not isinstance(raw, dict):
        return base

    prev_cfg = prev if isinstance(prev, dict) else {}
    prev_by_id = {}
    for pt in (prev_cfg.get("targets") or []):
        if isinstance(pt, dict) and pt.get("id"):
            prev_by_id[str(pt["id"])] = pt

    enabled = bool(raw.get("enabled", False))
    try:
        cooldown = max(1, min(1440, int(raw.get("cooldown_minutes", 30))))
    except (TypeError, ValueError):
        cooldown = 30
    try:
        low_thr = max(0, min(10000000, int(raw.get("low_credit_threshold", 100))))
    except (TypeError, ValueError):
        low_thr = 100
    try:
        exp_days = max(1, min(90, int(raw.get("expiring_warn_days", 3))))
    except (TypeError, ValueError):
        exp_days = 3

    raw_events = raw.get("events") if isinstance(raw.get("events"), dict) else {}
    events = {}
    for ev in EVENT_TYPES:
        events[ev] = bool(raw_events.get(ev, DEFAULT_EVENTS[ev]))

    raw_targets = raw.get("targets")
    if raw_targets is None:
        raw_targets = []
    if not isinstance(raw_targets, list):
        raise ValueError("targets must be a list")
    if len(raw_targets) > MAX_TARGETS:
        raise ValueError("最多支持 %d 个 Webhook 通道" % MAX_TARGETS)

    targets = []
    seen_ids = set()
    for item in raw_targets:
        if not isinstance(item, dict):
            raise ValueError("每个 Webhook 通道必须为对象")
        tid = str(item.get("id") or "").strip()[:64] or secrets.token_hex(6)
        if tid in seen_ids:
            tid = secrets.token_hex(6)
        seen_ids.add(tid)

        prev_t = prev_by_id.get(tid) or {}
        prev_url = str(prev_t.get("url") or "").strip()
        prev_secret = str(prev_t.get("secret") or "").strip()

        ttype = str(item.get("type") or "generic").strip().lower()
        if ttype not in CHANNEL_TYPES:
            raise ValueError("不支持的 Webhook 通道类型: %s" % ttype)

        name = str(item.get("name") or "").strip()[:80] or ttype
        t_enabled = item.get("enabled", True) is not False
        use_proxy = bool(item.get("use_proxy", False))
        chat_id = str(item.get("chat_id") or "").strip()[:80]

        incoming_url = str(item.get("url") or "").strip()
        if not incoming_url and prev_url:
            resolved_url = prev_url
        elif prev_url and incoming_url == mask_webhook_url(prev_url):
            resolved_url = prev_url
        else:
            resolved_url = incoming_url

        if validate_urls:
            resolved_url, _ = validate_webhook_url(resolved_url, resolve_dns=resolve_dns)

        # Origin-bound secret retention: only keep stored secret if URL origin didn't change
        same_origin = bool(prev_url and _url_origin(resolved_url) == _url_origin(prev_url))
        if item.get("clear_secret") is True:
            resolved_secret = ""
        else:
            incoming_secret = str(item.get("secret") or "").strip()
            if incoming_secret and incoming_secret != "***":
                resolved_secret = incoming_secret[:256]
            elif same_origin:
                resolved_secret = prev_secret
            else:
                resolved_secret = ""

        # Optional per-target event filter (empty list = inherit global events)
        raw_tevs = item.get("events")
        t_events = []
        if isinstance(raw_tevs, list):
            for ev in raw_tevs:
                ev_s = str(ev or "").strip()
                if ev_s in EVENT_TYPES and ev_s not in t_events:
                    t_events.append(ev_s)

        if ttype == "telegram" and not chat_id:
            # Allow chat_id either as field or embedded in URL query
            q_params = urllib.parse.parse_qs(urllib.parse.urlsplit(resolved_url).query)
            if not q_params.get("chat_id"):
                raise ValueError("Telegram 通道需要填写 chat_id")

        targets.append({
            "id": tid,
            "name": name,
            "type": ttype,
            "enabled": t_enabled,
            "url": resolved_url,
            "secret": resolved_secret,
            "chat_id": chat_id,
            "use_proxy": use_proxy,
            "events": t_events,
        })

    return {
        "enabled": enabled,
        "cooldown_minutes": cooldown,
        "low_credit_threshold": low_thr,
        "expiring_warn_days": exp_days,
        "events": events,
        "targets": targets,
    }


def public_view(cfg):
    """返回脱敏后的前端展示视图（绝不暴露原始 URL 令牌与签名密文）。"""
    c = normalize_webhooks_config(cfg, validate_urls=False)
    out_targets = []
    for t in c["targets"]:
        raw_url = t.get("url") or ""
        out_targets.append({
            "id": t["id"],
            "name": t["name"],
            "type": t["type"],
            "enabled": bool(t["enabled"]),
            "url_masked": mask_webhook_url(raw_url),
            "url_configured": bool(raw_url),
            "secret_set": bool(t.get("secret")),
            "chat_id": t.get("chat_id") or "",
            "use_proxy": bool(t.get("use_proxy")),
            "events": list(t.get("events") or []),
        })
    return {
        "enabled": bool(c["enabled"]),
        "cooldown_minutes": c["cooldown_minutes"],
        "low_credit_threshold": c["low_credit_threshold"],
        "expiring_warn_days": c["expiring_warn_days"],
        "events": dict(c["events"]),
        "targets": out_targets,
        "allow_private_env": allow_private_env(),
        "deliveries": recent_deliveries(),
    }


def recent_deliveries():
    with _DELIVERIES_LOCK:
        return list(_DELIVERIES)


def reset_runtime_state():
    """清空运行期冷却、滞回状态与投递历史（主要供单测隔离使用）。"""
    with _COOLDOWN_LOCK:
        _COOLDOWN_MAP.clear()
        _LOW_CREDIT_ARMED.clear()
    with _DELIVERIES_LOCK:
        _DELIVERIES.clear()


def _record_delivery(entry):
    with _DELIVERIES_LOCK:
        _DELIVERIES.appendleft(entry)


def format_payload(target, event, title, message, severity="warning", details=None):
    """按目标通道类型构造 (request_url, headers, body_bytes)。"""
    ttype = str(target.get("type") or "generic").lower()
    url = str(target.get("url") or "").strip()
    secret = str(target.get("secret") or "").strip()
    chat_id = str(target.get("chat_id") or "").strip()
    ts_int = int(time.time())
    iso = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts_int))
    det = details if isinstance(details, dict) else {}

    headers = {
        "Content-Type": "application/json; charset=utf-8",
        "User-Agent": "qoder2api-webhook/1.0",
    }

    if ttype == "feishu":
        lines = [message]
        for k, v in det.items():
            if v is not None and v != "":
                lines.append("%s: %s" % (k, v))
        lines.append("Time: %s" % iso)
        payload = {
            "msg_type": "text",
            "content": {"text": "[qoder2api] %s\n%s" % (title, "\n".join(lines))},
        }
        if secret:
            string_to_sign = "%d\n%s" % (ts_int, secret)
            sign = base64.b64encode(
                hmac.new(string_to_sign.encode("utf-8"), b"", hashlib.sha256).digest()
            ).decode("ascii")
            payload["timestamp"] = str(ts_int)
            payload["sign"] = sign
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        return url, headers, body

    if ttype == "dingtalk":
        md_lines = ["### [qoder2api] %s" % title, "", message]
        for k, v in det.items():
            if v is not None and v != "":
                md_lines.append("- **%s**: `%s`" % (k, v))
        md_lines.append("")
        md_lines.append("> %s" % iso)
        payload = {
            "msgtype": "markdown",
            "markdown": {"title": "[qoder2api] %s" % title, "text": "\n".join(md_lines)},
        }
        if secret:
            ts_ms = int(time.time() * 1000)
            s2s = "%d\n%s" % (ts_ms, secret)
            sign = urllib.parse.quote_plus(
                base64.b64encode(
                    hmac.new(secret.encode("utf-8"), s2s.encode("utf-8"), hashlib.sha256).digest()
                ).decode("ascii")
            )
            sep = "&" if "?" in url else "?"
            url = "%s%stimestamp=%d&sign=%s" % (url, sep, ts_ms, sign)
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        return url, headers, body

    if ttype == "wecom":
        md_lines = ["**[qoder2api] %s**" % title, message]
        for k, v in det.items():
            if v is not None and v != "":
                md_lines.append("> %s: %s" % (k, v))
        md_lines.append("> Time: %s" % iso)
        payload = {
            "msgtype": "markdown",
            "markdown": {"content": "\n".join(md_lines)},
        }
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        return url, headers, body

    if ttype == "telegram":
        lines = ["[qoder2api] %s" % title, message]
        for k, v in det.items():
            if v is not None and v != "":
                lines.append("%s: %s" % (k, v))
        lines.append("Time: %s" % iso)
        payload = {"text": "\n".join(lines), "disable_web_page_preview": True}
        if chat_id:
            payload["chat_id"] = chat_id
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        return url, headers, body

    if ttype == "discord":
        color_map = {"error": 0xEF4444, "warning": 0xF59E0B, "info": 0x0EA5E9, "success": 0x10B981}
        fields = [
            {"name": str(k)[:100], "value": str(v)[:300], "inline": True}
            for k, v in det.items()
            if v is not None and v != ""
        ][:10]
        payload = {
            "embeds": [{
                "title": "[qoder2api] %s" % title[:200],
                "description": str(message)[:1800],
                "color": color_map.get(severity, 0x0EA5E9),
                "fields": fields,
                "footer": {"text": "qoder2api • %s" % iso},
            }]
        }
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        return url, headers, body

    if ttype == "bark":
        body_lines = [message]
        for k, v in det.items():
            if v is not None and v != "":
                body_lines.append("%s: %s" % (k, v))
        payload = {
            "title": "[qoder2api] %s" % title,
            "body": "\n".join(body_lines),
            "group": "qoder2api",
        }
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        return url, headers, body

    # generic JSON
    payload = {
        "source": "qoder2api",
        "event": event,
        "severity": severity,
        "title": title,
        "message": message,
        "details": det,
        "timestamp": ts_int,
        "iso": iso,
    }
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    if secret:
        sig = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
        headers["X-Qoder2API-Signature"] = "sha256=" + sig
    return url, headers, body


class _PinnedHTTPConnection(http.client.HTTPConnection):
    def __init__(self, pinned_ip, host, port=None, timeout=DEFAULT_TIMEOUT_SECS):
        self._pinned_ip = pinned_ip
        super().__init__(host, port=port, timeout=timeout)

    def connect(self):
        self.sock = socket.create_connection((self._pinned_ip, self.port), self.timeout)


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, pinned_ip, host, port=None, timeout=DEFAULT_TIMEOUT_SECS, context=None):
        self._pinned_ip = pinned_ip
        self._tls_hostname = host
        super().__init__(host, port=port, timeout=timeout, context=context)

    def connect(self):
        raw_sock = socket.create_connection((self._pinned_ip, self.port), self.timeout)
        self.sock = self._context.wrap_socket(raw_sock, server_hostname=self._tls_hostname)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(req.full_url, code, "Webhook redirects are blocked", headers, fp)


def _post_pinned(url, headers, body, pinned_ip, timeout=DEFAULT_TIMEOUT_SECS):
    p = urllib.parse.urlsplit(url)
    scheme = p.scheme.lower()
    host = p.hostname
    port = p.port or (443 if scheme == "https" else 80)
    path = p.path or "/"
    if p.query:
        path = "%s?%s" % (path, p.query)

    candidates = list(pinned_ip) if isinstance(pinned_ip, (list, tuple)) else ([pinned_ip] if pinned_ip else [])
    if not candidates:
        raise ValueError("Webhook 未解析到可用连接地址")

    deadline = time.monotonic() + max(1.0, float(timeout or DEFAULT_TIMEOUT_SECS))
    last_exc = None
    for idx, ip_cand in enumerate(candidates):
        remaining = deadline - time.monotonic()
        if remaining <= 0.05:
            raise TimeoutError("Webhook delivery timed out")
        # Leave budget for fallback IPs if multiple addresses exist
        connect_timeout = remaining if idx == len(candidates) - 1 else min(remaining, max(2.0, remaining / 2.0))
        if scheme == "https":
            ctx = ssl.create_default_context()
            conn = _PinnedHTTPSConnection(ip_cand, host, port=port, timeout=connect_timeout, context=ctx)
        else:
            conn = _PinnedHTTPConnection(ip_cand, host, port=port, timeout=connect_timeout)
        sent = False
        try:
            conn.connect()
            rem = deadline - time.monotonic()
            if rem <= 0.05:
                raise TimeoutError("Webhook delivery timed out")
            if getattr(conn, "sock", None) is not None:
                conn.sock.settimeout(rem)
            req_headers = dict(headers)
            req_headers["Host"] = p.netloc
            req_headers["Content-Length"] = str(len(body))
            conn.request("POST", path, body=body, headers=req_headers)
            sent = True
            rem = deadline - time.monotonic()
            if rem <= 0.05:
                raise TimeoutError("Webhook delivery timed out")
            if getattr(conn, "sock", None) is not None:
                conn.sock.settimeout(rem)
            resp = conn.getresponse()
            rem = deadline - time.monotonic()
            if rem <= 0.05:
                raise TimeoutError("Webhook delivery timed out")
            if getattr(conn, "sock", None) is not None:
                conn.sock.settimeout(rem)
            resp_body = resp.read(MAX_RESPONSE_BYTES).decode("utf-8", "replace")
            return resp.status, resp_body
        except OSError as exc:
            last_exc = exc
            if sent or idx == len(candidates) - 1:
                raise
            continue
        finally:
            try:
                conn.close()
            except Exception:
                pass
    if last_exc is not None:
        raise last_exc
    raise TimeoutError("Webhook delivery timed out")


def _post_via_proxy(url, headers, body, proxies, timeout=DEFAULT_TIMEOUT_SECS):
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler(proxies), _NoRedirect())
    try:
        with opener.open(req, timeout=timeout) as resp:
            return getattr(resp, "status", 200), resp.read(MAX_RESPONSE_BYTES).decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        err_body = ""
        try:
            err_body = exc.read(MAX_RESPONSE_BYTES).decode("utf-8", "replace")
        except Exception:
            pass
        return exc.code, err_body


def send_one(target, event, title, message, severity="warning", details=None, timeout=DEFAULT_TIMEOUT_SECS):
    """同步投递单条 Webhook，始终重新执行 SSRF 校验并记录投递结果。"""
    t0 = time.monotonic()
    req_url = ""
    status = 0
    ok = False
    error = ""
    try:
        req_url, headers, body = format_payload(
            target, event, title, message, severity=severity, details=details,
        )
        use_proxy = bool(target.get("use_proxy"))
        proxies = {}
        if use_proxy:
            try:
                import qoder_accounts as _qa
                proxies = _qa.effective_global_proxy_map() or {}
            except Exception:
                proxies = {}

        if proxies:
            # 即使走代理也必须解析 DNS 拦截指向私网/回环/元数据的域名（仅放行 Clash Fake-IP）
            safe_url, _ = validate_webhook_url_candidates(req_url, resolve_dns=True, allow_proxy_fakeip=True)
            status, resp_body = _post_via_proxy(safe_url, headers, body, proxies, timeout=timeout)
        else:
            safe_url, pinned_ips = validate_webhook_url_candidates(req_url, resolve_dns=True)
            status, resp_body = _post_pinned(safe_url, headers, body, pinned_ips, timeout=timeout)

        if 200 <= status < 300:
            ok = True
            # Check common Chinese bot JSON errcode/code != 0
            ttype = str(target.get("type") or "").lower()
            if ttype in ("feishu", "dingtalk", "wecom") and resp_body.strip().startswith("{"):
                try:
                    rj = json.loads(resp_body)
                    code = rj.get("errcode", rj.get("code", 0))
                    if code not in (0, "0", None):
                        ok = False
                        error = str(rj.get("errmsg") or rj.get("msg") or ("code=%s" % code))[:200]
                except Exception:
                    pass
        else:
            # 仅返回状态码与已知机器人 JSON 错误码，不回显任意原始响应体（避免 SSRF 响应泄露）
            err_code = ""
            if resp_body.strip().startswith("{"):
                try:
                    rj = json.loads(resp_body)
                    c = rj.get("errcode", rj.get("code"))
                    if c not in (None, "", 0, "0"):
                        err_code = " (code=%s)" % str(c)[:40]
                except Exception:
                    pass
            error = "HTTP %d%s" % (status, err_code)
    except Exception as exc:
        error = str(exc)[:240]

    ms = int(round((time.monotonic() - t0) * 1000))
    now = time.time()
    rec = {
        "at": int(now),
        "iso": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now)),
        "target_id": str(target.get("id") or ""),
        "target_name": str(target.get("name") or target.get("type") or ""),
        "target_type": str(target.get("type") or "generic"),
        "event": str(event or ""),
        "title": str(title or "")[:120],
        "ok": ok,
        "status": status,
        "ms": ms,
        "error": error,
    }
    _record_delivery(rec)
    return rec


_WORKER_COUNT = 4


def _ensure_worker():
    global _WORKER_STARTED
    with _WORKER_LOCK:
        if _WORKER_STARTED:
            return
        _WORKER_STARTED = True
        for idx in range(_WORKER_COUNT):
            t = threading.Thread(
                target=_worker_loop, daemon=True, name="qoder-webhook-worker-%d" % idx,
            )
            t.start()


def _worker_loop():
    while True:
        item = _DISPATCH_QUEUE.get()
        try:
            target, event, title, message, severity, details = item
            send_one(target, event, title, message, severity=severity, details=details)
        except Exception:
            pass
        finally:
            _DISPATCH_QUEUE.task_done()


def _cooldown_allows(target_id, event, subject, cooldown_minutes):
    if event in ("checkin_summary", "test"):
        return True
    now = time.monotonic()
    key = (str(target_id), str(event), str(subject or "*"))
    ttl = max(60.0, float(cooldown_minutes) * 60.0)
    with _COOLDOWN_LOCK:
        prev = _COOLDOWN_MAP.get(key)
        if prev is not None and (now - prev) < ttl:
            return False
        _COOLDOWN_MAP[key] = now
        if len(_COOLDOWN_MAP) > 2048:
            cutoff = now - 86400.0
            for k in [k for k, v in _COOLDOWN_MAP.items() if v < cutoff]:
                _COOLDOWN_MAP.pop(k, None)
    return True


def emit(accounts_dir, event, title, message, *, subject="", severity="warning", details=None):
    """非阻塞触发告警事件；未启用、事件关闭或冷却期内均静默跳过。"""
    if not accounts_dir or event not in EVENT_TYPES:
        return 0
    try:
        import qoder_settings as _qs
        cfg = _qs.webhooks_config(accounts_dir)
    except Exception:
        return 0
    if not cfg.get("enabled"):
        return 0
    if not (cfg.get("events") or {}).get(event, False):
        return 0
    targets = cfg.get("targets") or []
    if not targets:
        return 0

    cooldown_min = int(cfg.get("cooldown_minutes") or 30)
    enqueued = 0
    for target in targets:
        if not target.get("enabled") or not target.get("url"):
            continue
        t_events = target.get("events") or []
        if t_events and event not in t_events:
            continue
        if not _cooldown_allows(target.get("id") or "", event, subject, cooldown_min):
            continue
        _ensure_worker()
        try:
            _DISPATCH_QUEUE.put_nowait((
                dict(target),
                event,
                str(title or "")[:160],
                str(message or "")[:1500],
                severity,
                dict(details) if isinstance(details, dict) else {},
            ))
            enqueued += 1
        except queue.Full:
            break
    return enqueued


def evaluate_account_credits(
    accounts_dir,
    *,
    uid,
    nickname="",
    realm="",
    effective_remain=None,
    soonest_days=None,
    is_unknown=False,
    is_unlimited=False,
):
    """根据账号最新积分与临期天数评估 credits_low / credits_expiring（带滞回防抖）。"""
    if not accounts_dir or not uid or is_unknown:
        return
    try:
        import qoder_settings as _qs
        cfg = _qs.webhooks_config(accounts_dir)
    except Exception:
        return
    if not cfg.get("enabled"):
        return

    uid8 = str(uid)[:8]
    label = ("%s (%s)" % (nickname, uid8)) if nickname else uid8

    if not is_unlimited and effective_remain is not None:
        thr = int(cfg.get("low_credit_threshold") or 0)
        if thr > 0:
            rearm_thr = thr + max(10, int(thr * 0.1))
            with _COOLDOWN_LOCK:
                already_low = bool(_LOW_CREDIT_ARMED.get(uid, False))
                if effective_remain <= thr:
                    _LOW_CREDIT_ARMED[uid] = True
                elif effective_remain >= rearm_thr:
                    _LOW_CREDIT_ARMED[uid] = False
            if effective_remain <= thr and not already_low:
                emit(
                    accounts_dir,
                    "credits_low",
                    "账号积分低于阈值",
                    "账号 %s 剩余可用积分 %d，已低于告警阈值 %d。" % (label, int(effective_remain), thr),
                    subject="low:%s" % uid,
                    severity="warning",
                    details={"account": label, "realm": realm, "remain": int(effective_remain), "threshold": thr},
                )

    if soonest_days is not None:
        warn_days = int(cfg.get("expiring_warn_days") or 0)
        if warn_days > 0 and 0 <= float(soonest_days) <= float(warn_days):
            emit(
                accounts_dir,
                "credits_expiring",
                "账号积分即将过期",
                "账号 %s 有积分包将在 %.1f 天内到期，建议启用临期积分优先路由及时消耗。" % (label, float(soonest_days)),
                subject="exp:%s" % uid,
                severity="warning",
                details={"account": label, "realm": realm, "days_left": round(float(soonest_days), 1)},
            )
