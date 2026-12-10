# -*- coding: utf-8 -*-
"""qoder_net_policy.py —— 零依赖公共网络安全与环境策略基元。

将此前分散在 qoder_proxy / qoder_accounts / qoder_settings / qoder_webtools /
qoder_external_web 中的 IP/SSRF 边界判定、Fake-IP 识别、回环判定、HTTP 代理 URL
校验与脱敏、以及环境变量布尔解析收口为单一权威实现，消除模块间的规则漂移。

约束：本模块仅依赖 Python 标准库（零其它 qoder_* 导入），位于依赖图最底层。
"""
import ipaddress
import os
import urllib.parse

# 198.18.0.0/15 (RFC 2544 benchmarking) 与 fdfe:dcba:9876::/48 被 Clash/mihomo
# 等本地透明代理用作 fake-IP DNS 段；2001:2::/48 为 IPv6 benchmarking 段。
FAKEIP_NETS = (
    ipaddress.ip_network("198.18.0.0/15"),
    ipaddress.ip_network("2001:2::/48"),
    ipaddress.ip_network("fdfe:dcba:9876::/48"),
)
# macOS getaddrinfo 会将 fake-IP 以 IPv4-translated (::ffff:0:c612:2d) 一并返回。
FAKEIP_V4_TRANSLATED = ipaddress.ip_network("::ffff:0:0:0/96")
# RFC 6052 NAT64 well-known prefix (64:ff9b::/96) 与 RFC 6598 CGNAT (100.64.0.0/10)。
NAT64_WELL_KNOWN_NET = ipaddress.ip_network("64:ff9b::/96")
CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")

_TRUE_TOKENS = frozenset({"1", "on", "true", "yes", "enable", "enabled"})
_FALSE_TOKENS = frozenset({"0", "off", "false", "no", "disable", "disabled"})


def env_bool(name, default=False):
    """按统一真值表解析布尔环境变量。"""
    raw = str(os.environ.get(name) or "").strip().lower()
    if not raw:
        return bool(default)
    if raw in _TRUE_TOKENS:
        return True
    if raw in _FALSE_TOKENS:
        return False
    return bool(default)


def parse_ip(value):
    """将字符串或 IPAddress 规范解析为 IPv4Address/IPv6Address；非法返回 None。"""
    if isinstance(value, (ipaddress.IPv4Address, ipaddress.IPv6Address)):
        return value
    raw = str(value or "").strip().strip("[]")
    if not raw or "%" in raw:
        return None
    try:
        return ipaddress.ip_address(raw)
    except ValueError:
        return None


def unwrap_ip(value):
    """展开 IPv4-mapped (::ffff:a.b.c.d) 与 NAT64 (64:ff9b::a.b.c.d) 为内嵌 IPv4。"""
    ip = parse_ip(value)
    if ip is None:
        return None
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            return ip.ipv4_mapped
        if ip in NAT64_WELL_KNOWN_NET:
            return ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
    return ip


def is_fake_ip(value):
    """判断是否属于 Clash/mihomo 等透明代理分配的 fake-IP 段。"""
    ip = parse_ip(value)
    if ip is None:
        return False
    candidates = [ip]
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            candidates.append(ip.ipv4_mapped)
        elif ip in FAKEIP_V4_TRANSLATED:
            candidates.append(ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF))
    return any(addr in net for addr in candidates for net in FAKEIP_NETS)


def host_boundary_violation(value, allow_local=False):
    """IP 地址违反公网边界时返回 True（默认禁止回环/私网/保留/CGNAT/链路本地/组播）。"""
    ip = unwrap_ip(value)
    if ip is None:
        return True
    if ip.is_loopback:
        return not allow_local
    if isinstance(ip, ipaddress.IPv4Address) and ip in CGNAT_NET:
        return True
    if (ip.is_private or ip.is_reserved or ip.is_link_local
            or ip.is_multicast or ip.is_unspecified or not ip.is_global):
        return True
    return False


def ip_is_public(value):
    """判断是否全球可路由单播公网地址（同步覆盖 IPv4-mapped / NAT64 / CGNAT）。"""
    ip = unwrap_ip(value)
    if ip is None:
        return False
    if isinstance(ip, ipaddress.IPv4Address) and ip in CGNAT_NET:
        return False
    return bool(
        ip.is_global
        and not ip.is_private
        and not ip.is_loopback
        and not ip.is_link_local
        and not ip.is_multicast
        and not ip.is_unspecified
        and not ip.is_reserved
    )


def is_loopback_host(host):
    """判断主机名或 IP 是否为本机回环地址（含 ::1 与 ::ffff:127.0.0.1）。"""
    raw = str(host or "").strip().strip("[]").rstrip(".").lower()
    if not raw:
        return False
    if raw == "localhost":
        return True
    ip = unwrap_ip(raw)
    return bool(ip is not None and ip.is_loopback)


_LOCAL_HOSTNAMES = frozenset({
    "localhost",
    "localhost.localdomain",
    "metadata.google.internal",
    "metadata.goog",
    "instance-data",
    "host.docker.internal",
    "gateway.docker.internal",
})

_LOCAL_SUFFIXES = (
    ".localhost",
    ".local",
    ".localdomain",
    ".internal",
    ".nip.io",
    ".sslip.io",
    ".xip.io",
    ".localtest.me",
    ".lvh.me",
    ".vcap.me",
)


def is_noncanonical_ip_literal(host):
    """检测非规范 IPv4 字面量（十进制整数 / 十六进制 / 八进制 / 缩略点分如 127.1、0x7f000001）。"""
    h = str(host or "").strip().strip("[]").lower().rstrip(".")
    if not h or ":" in h:
        return False
    parts = h.split(".")
    if not (1 <= len(parts) <= 4):
        return False
    for part in parts:
        if not part:
            return False
        if part.startswith(("0x", "0X")):
            if len(part) <= 2:
                return False
            try:
                int(part, 16)
            except ValueError:
                return False
        elif part.isdigit():
            continue
        else:
            return False
    return parse_ip(h) is None


def is_local_hostname(host):
    """判断域名是否属于本地/内网保留名、单标签内网名或动态回环反射域名。"""
    h = str(host or "").strip().strip("[]").lower().rstrip(".")
    if not h:
        return True
    if h in _LOCAL_HOSTNAMES:
        return True
    if any(h.endswith(suf) for suf in _LOCAL_SUFFIXES):
        return True
    if "." not in h and parse_ip(h) is None:
        return True
    return False


def validate_http_proxy_url(raw, allow_direct=False, default_http_scheme=False, zh_errors=False):
    """统一校验 HTTP 出口代理 URL，返回 (规范化值, 错误说明)。

    拒绝 https://（stdlib 会明文发 CONNECT 与凭据）、socks5://、控制字符与越界端口。
    """
    text = str(raw or "").strip()
    if not text:
        return "", ""
    if allow_direct and text.lower() in ("direct", "none"):
        return "direct", ""
    if any(ch.isspace() or ord(ch) < 32 for ch in text):
        msg = ("代理地址不能包含空格或控制字符" if zh_errors
               else "proxy URL must not contain whitespace or control characters")
        return text, msg
    if default_http_scheme and "://" not in text:
        text = "http://" + text
    parsed = urllib.parse.urlsplit(text)
    scheme = (parsed.scheme or "").lower()
    if scheme == "https":
        msg = (
            "暂不支持 https:// 代理（当前传输层会在 TLS 前明文发送 CONNECT 与代理凭据，请改用 http:// 代理地址）"
            if zh_errors else
            "unsupported proxy scheme 'https' (stdlib sends CONNECT and "
            "proxy credentials in cleartext before TLS; use http:// proxy instead)"
        )
        return text, msg
    if scheme != "http":
        msg = (
            "不支持的代理协议 %r（仅支持 http://）" % (scheme or "")
            if zh_errors else
            "unsupported proxy scheme %r (only http:// is supported)" % (scheme or "")
        )
        return text, msg
    if not parsed.hostname:
        msg = "代理地址缺少主机名" if zh_errors else "proxy URL is missing hostname"
        return text, msg
    try:
        port = parsed.port
    except ValueError:
        msg = "代理地址端口格式非法" if zh_errors else "proxy URL has an invalid port"
        return text, msg
    if port is not None and not (1 <= port <= 65535):
        msg = "代理端口必须在 1-65535 之间" if zh_errors else "proxy port out of range (1-65535)"
        return text, msg
    return text, ""


def mask_proxy_url(raw, invalid_placeholder="", allow_direct=False):
    """脱敏代理 URL（隐藏凭据与 query/path），用于日志与面板展示。"""
    text = str(raw or "").strip()
    if not text:
        return ""
    if allow_direct and text.lower() in ("direct", "none"):
        return text.lower()
    try:
        p = urllib.parse.urlsplit(text)
        if not p.scheme or not p.hostname:
            return invalid_placeholder
        host = ("[%s]" % p.hostname) if ":" in p.hostname else p.hostname
        try:
            port_part = (":%d" % p.port) if p.port else ""
        except ValueError:
            return invalid_placeholder
        auth = "***@" if (p.username is not None or p.password is not None) else ""
        return "%s://%s%s%s" % (p.scheme.lower(), auth, host, port_part)
    except Exception:
        return invalid_placeholder
