"""qoder_account_net.py —— Qoder 账号网络层（VPC 端点、SSRF 校验、代理策略、HTTP JSON）

从 qoder_accounts.py 拆出，保持纯 Python 标准库与零行为变更。
运行期可变状态（_VPC_CN / _VPC_ACCOUNTS / _DNS_PUBLIC_CACHE / _GLOBAL_PROXY_CFG /
_ACCOUNT_PROXY_CTX / _ACTIVE_POOL）仍定义在 qoder_accounts 模块上，
通过 _acc() 惰性访问，确保既有 mock.patch.object(qoder_accounts, ...) 100% 生效。
"""

import ipaddress
import json
import os
import re
import socket
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

import qoder_net_policy


def _acc():
    mod = sys.modules.get("qoder_accounts")
    if mod is None:
        import qoder_accounts as mod
    return mod


# ---------------------------------------------------------------------------
# 企业 VPC 端点解析与作用域跟踪
# ---------------------------------------------------------------------------
VPC_DOMAIN_SUFFIX = "vpc.qoder.com.cn"


def parse_vpc_endpoint(value):
    """把 QD_CN_VPC_ENDPOINT 解析成企业 VPC 的三个官方主机。

    接受实例名（acme）或三个按服务拆分的域名（acme.vpc.qoder.com.cn /
    acme-openapi.vpc.qoder.com.cn / acme-gateway.vpc.qoder.com.cn）。
    空值返回 None；路径、端口、凭据、query、fragment 或空白一律拒绝，
    避免一个值只改掉流程里的一部分端点。
    """
    raw = str(value or "")
    if not raw.strip():
        return None
    if raw != raw.strip() or any(ch in raw for ch in "\r\n\t"):
        raise ValueError("invalid VPC endpoint: surrounding whitespace or "
                         "control characters")
    target = raw if "://" in raw else "https://" + raw
    try:
        parsed = urllib.parse.urlsplit(target)
        port = parsed.port
    except ValueError:
        raise ValueError("invalid VPC endpoint: malformed host or port")
    if (parsed.scheme not in ("http", "https") or not parsed.hostname
            or ":" in parsed.netloc or "?" in raw
            or port is not None or parsed.username is not None
            or parsed.password is not None or parsed.query
            or parsed.fragment or "#" in raw
            or parsed.path not in ("", "/")):
        raise ValueError("invalid VPC endpoint: expected an instance name or a "
                         "domain under %s" % VPC_DOMAIN_SUFFIX)
    host = parsed.hostname.lower()
    instance = host
    if host.endswith("." + VPC_DOMAIN_SUFFIX):
        instance = host[:-len("." + VPC_DOMAIN_SUFFIX)]
        if instance.endswith("-openapi"):
            instance = instance[:-len("-openapi")]
        elif instance.endswith("-gateway"):
            instance = instance[:-len("-gateway")]
    elif "." in host:
        raise ValueError("invalid VPC endpoint: expected an instance name or a "
                         "domain under %s" % VPC_DOMAIN_SUFFIX)
    # 最长服务后缀 -gateway 占 8 字节，推导后的 DNS label 不能超过 63。
    if not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,53}[a-z0-9])?", instance):
        raise ValueError("invalid VPC endpoint: bad instance name %r" % instance)
    domain = instance + "." + VPC_DOMAIN_SUFFIX
    return {
        "instance": instance,
        "domain": domain,
        "website": "https://" + domain,
        "openapi": "https://" + instance + "-openapi." + VPC_DOMAIN_SUFFIX,
        "gateway": "https://" + instance + "-gateway." + VPC_DOMAIN_SUFFIX,
    }


def vpc_configured():
    return _acc()._VPC_CN is not None


def vpc_instance():
    return (_acc()._VPC_CN or {}).get("instance", "")


def vpc_config_error():
    return _acc().VPC_CONFIG_ERROR


def _vpc_hosts(config):
    return frozenset(urllib.parse.urlsplit(config[key]).hostname
                     for key in ("website", "openapi", "gateway"))


class _VpcEndpointScope:
    """Keep an instance registered while a pre-account credential flow runs."""

    def __init__(self, config):
        self.config = dict(config)
        a = _acc()
        with a._VPC_LOCK:
            a._VPC_SCOPES.add(self)


def _configured_vpc_groups():
    a = _acc()
    groups = []
    if a._VPC_CN:
        groups.append(_vpc_hosts(a._VPC_CN))
    with a._VPC_LOCK:
        accounts = list(a._VPC_ACCOUNTS)
        scopes = list(a._VPC_SCOPES)
    for scope in scopes:
        if scope.config.get("vpc_instance"):
            groups.append(_vpc_hosts(scope.config))
    for account in accounts:
        cfg = account.realm_config()
        if cfg.get("vpc_instance"):
            groups.append(_vpc_hosts(cfg))
    pool = getattr(a, "_ACTIVE_POOL", None)
    if pool is not None:
        with pool._lock:
            pending = list(pool.logins.values())
        for info in pending:
            if time.time() - info.get("created", 0) <= a.LOGIN_TTL_SECONDS:
                cfg = info.get("endpoint_config") or {}
                if cfg.get("vpc_instance"):
                    groups.append(_vpc_hosts(cfg))
    return groups


def vpc_endpoint_hosts():
    a = _acc()
    return frozenset(host for group in a._configured_vpc_groups() for host in group)


def is_configured_vpc_host(host):
    """仅对 QD_CN_VPC_ENDPOINT 推导出的三个主机放行解析级 SSRF 校验。

    企业 VPC 域名通常解析到公司内网地址，通用规则会把它当内网目标拒绝；
    但这是用户显式配置的固定主机，不是请求里可注入的 URL。
    """
    name = str(host or "").strip().strip("[]").lower()
    return bool(name) and name in _acc().vpc_endpoint_hosts()


# ---------------------------------------------------------------------------
# SSRF 校验、出站代理策略与带重试的 HTTP JSON 工具
# ---------------------------------------------------------------------------
_PROXY_SCHEMES = (
    ("https", ("HTTPS_PROXY", "https_proxy")),
    ("http", ("HTTP_PROXY", "http_proxy")),
    ("all", ("ALL_PROXY", "all_proxy")),
)


def validate_public_http_url(url, allow_local=False):
    """SSRF 防护：仅允许 http/https，且 host 不得指向本机/私有/保留网段。

    上游网关与 openapi 域名均为公网地址；任何指向 localhost、回环、内网或
    保留地址的 URL 一律拒绝，防止上游配置或导入数据把请求引向内网。
    allow_local 仅供显式面向本机网关的开发/验证脚本开启（如 _verify_models.py），
    服务端请求路径一律使用默认 False。
    """
    a = _acc()
    parsed = urllib.parse.urlsplit(str(url or ""))
    if parsed.scheme not in ("http", "https"):
        raise ValueError("only http/https URLs are allowed")
    host = (parsed.hostname or "").strip().strip("[]").lower()
    if not host:
        raise ValueError("URL host is required")
    # 企业 VPC 专属域通常解析到公司内网，不能按公网目标拒绝；只放行
    # QD_CN_VPC_ENDPOINT 推导出的固定主机。
    if a.is_configured_vpc_host(host):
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
        if a._host_boundary_violation(literal, allow_local):
            raise ValueError(
                "requests to private/reserved address %s are not allowed" % literal)
        return url
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    use_cache = (not allow_local and host in a._OFFICIAL_QODER_HOSTS
                 and socket.getaddrinfo is a._ORIG_GETADDRINFO)
    if use_cache:
        with a._DNS_PUBLIC_CACHE_LOCK:
            exp_ts = a._DNS_PUBLIC_CACHE.get((host, port), 0.0)
        if exp_ts > time.monotonic():
            return url
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise ValueError("cannot resolve URL host %r: %s" % (host, exc)) from exc
    addrs = []
    for info in infos:
        addr = str(info[4][0]).strip("[]")
        try:
            addrs.append(ipaddress.ip_address(addr))
        except ValueError:
            raise ValueError("URL host resolved to a non-IP address: %r" % addr)
    if addrs and all(a._is_fake_ip(ip) for ip in addrs):
        if use_cache:
            with a._DNS_PUBLIC_CACHE_LOCK:
                a._DNS_PUBLIC_CACHE[(host, port)] = time.monotonic() + a._DNS_PUBLIC_CACHE_TTL
        return url  # fake-IP DNS：真实 IP 不可见，名称级校验已通过
    for ip in addrs:
        if a._host_boundary_violation(ip, allow_local):
            raise ValueError(
                "requests to private/reserved address %s are not allowed" % ip)
    if use_cache and addrs:
        with a._DNS_PUBLIC_CACHE_LOCK:
            a._DNS_PUBLIC_CACHE[(host, port)] = time.monotonic() + a._DNS_PUBLIC_CACHE_TTL
    return url


def _retryable(exc):
    """Transient network faults worth another attempt (TLS resets, timeouts, DNS, 5xx)."""
    if isinstance(exc, ssl.SSLError):
        return True
    if isinstance(exc, urllib.error.HTTPError):
        return exc.code >= 500
    if isinstance(exc, urllib.error.URLError):
        return True
    if isinstance(exc, ValueError):
        if isinstance(getattr(exc, "__cause__", None), socket.gaierror):
            return True
        if str(exc).lower().startswith("cannot resolve url host "):
            return True
        return False
    if isinstance(exc, (TimeoutError, ConnectionResetError, ConnectionAbortedError, OSError)):
        return True
    return False


def _proxy_map_from_env():
    """只从环境变量收集代理映射（http/https；ALL_PROXY 落到两者）。

    刻意**不调用** urllib.getproxies()——它在 Windows 上会回退读注册表，
    那正是 #27 的根因路径。没有环境变量 -> {}（直连）。
    """
    out = {}
    for scheme, keys in _PROXY_SCHEMES:
        for key in keys:
            value = (os.environ.get(key) or "").strip()
            if value:
                out[scheme] = value
                break
    all_proxy = out.pop("all", "")
    if all_proxy:
        out.setdefault("https", all_proxy)
        out.setdefault("http", all_proxy)
    return out


def _parse_windows_proxy_server(server):
    """把 Windows Internet Settings 的 ProxyServer 字符串解析为 http/https 代理映射。"""
    a = _acc()
    raw = str(server or "").strip()
    if not raw:
        return {}
    out = {}
    if "=" in raw:
        for seg in raw.split(";"):
            s = seg.strip()
            if not s or "=" not in s:
                continue
            proto, val = s.split("=", 1)
            proto = proto.strip().lower()
            val = val.strip()
            if proto in ("http", "https") and val:
                if "://" not in val:
                    val = "http://" + val
                norm, err = a.validate_proxy_url(val)
                if not err and norm not in ("", "direct"):
                    out[proto] = norm
        if "https" in out and "http" not in out:
            out["http"] = out["https"]
        elif "http" in out and "https" not in out:
            out["https"] = out["http"]
        return out
    val = raw if "://" in raw else ("http://" + raw)
    norm, err = a.validate_proxy_url(val)
    if err or norm in ("", "direct"):
        return {}
    return {"http": norm, "https": norm}


def read_system_proxy_map(force=False):
    """按需读取 Windows 系统代理配置（仅在显式启用 system 模式或面板展示时调用）。"""
    if os.name != "nt":
        return {}
    a = _acc()
    now = time.monotonic()
    with a._GLOBAL_PROXY_LOCK:
        if not force and (now - a._SYS_PROXY_CACHE["ts"]) < a._SYS_PROXY_CACHE_TTL:
            return dict(a._SYS_PROXY_CACHE["map"])
    result = {}
    try:
        import winreg
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Internet Settings",
        ) as rk:
            enabled, _ = winreg.QueryValueEx(rk, "ProxyEnable")
            if int(enabled or 0):
                server, _ = winreg.QueryValueEx(rk, "ProxyServer")
                result = a._parse_windows_proxy_server(server)
    except Exception:
        result = {}
    with a._GLOBAL_PROXY_LOCK:
        a._SYS_PROXY_CACHE["ts"] = now
        a._SYS_PROXY_CACHE["map"] = dict(result)
    return dict(result)


def set_global_proxy_config(mode="env", url=""):
    """更新进程内生效的全局出站代理策略（立即生效，无需重启）。"""
    a = _acc()
    m = str(mode or "env").strip().lower()
    if m not in ("env", "direct", "system", "custom"):
        m = "env"
    u = str(url or "").strip()
    if u:
        if "://" not in u and m == "custom":
            u = "http://" + u
        norm, err = a.validate_proxy_url(u)
        u = "" if (err or norm == "direct") else norm
    if m == "custom" and not u:
        m = "env"
    with a._GLOBAL_PROXY_LOCK:
        a._GLOBAL_PROXY_CFG["mode"] = m
        a._GLOBAL_PROXY_CFG["url"] = u
        a._SYS_PROXY_CACHE["ts"] = 0.0
    return {"mode": m, "url": u}


def get_global_proxy_config():
    """返回当前生效的全局出站代理策略副本。"""
    a = _acc()
    with a._GLOBAL_PROXY_LOCK:
        return dict(a._GLOBAL_PROXY_CFG)


def effective_global_proxy_map(mode=None, url=None, force_system=False):
    """计算当前（或指定候选）全局出站代理映射：

    - mode='env'（默认）: 严格遵守 #27，只读 HTTPS_PROXY/HTTP_PROXY/ALL_PROXY，不读注册表；
    - mode='direct'     : 强制直连（忽略环境变量代理）；
    - mode='system'     : 跟随系统代理（Windows 实时读注册表；未开启时回退环境变量）；
    - mode='custom'     : 使用面板配置的固定 HTTP/HTTPS 代理 URL。
    """
    a = _acc()
    if mode is None:
        cfg = a.get_global_proxy_config()
        m = cfg["mode"]
        u = cfg["url"]
    else:
        m = str(mode or "env").strip().lower()
        u = str(url or "").strip()
    if m == "direct":
        return {}
    if m == "custom":
        if not u:
            return {}
        if "://" not in u:
            u = "http://" + u
        norm, err = a.validate_proxy_url(u)
        if err or norm in ("", "direct"):
            return {}
        return {"http": norm, "https": norm}
    if m == "system":
        sys_map = a.read_system_proxy_map(force=force_system)
        if sys_map:
            return sys_map
        return a._proxy_map_from_env()
    return a._proxy_map_from_env()


class _VpcRedirectHandler(urllib.request.HTTPRedirectHandler):
    """VPC 请求只允许在本实例的 HTTPS 默认端口之间重定向。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        a = _acc()
        source = urllib.parse.urlsplit(req.full_url)
        if a.is_configured_vpc_host(source.hostname):
            target = urllib.parse.urlsplit(newurl)
            try:
                allowed = (target.scheme == "https"
                           and target.port in (None, 443)
                           and target.username is None and target.password is None
                           and any(source.hostname in group and target.hostname in group
                                   for group in a._configured_vpc_groups()))
            except ValueError:
                allowed = False
            if not allowed:
                raise urllib.error.HTTPError(req.full_url, code,
                                             "VPC redirect outside configured instance",
                                             headers, fp)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def validate_proxy_url(raw):
    """校验账号级代理 URL，返回 (规范化值, 错误说明)。"""
    return qoder_net_policy.validate_http_proxy_url(
        raw, allow_direct=True, default_http_scheme=False, zh_errors=False
    )


def sanitize_proxy_url(raw):
    """脱敏代理 URL（隐藏密码与 query/path），用于日志和面板展示。"""
    return qoder_net_policy.mask_proxy_url(
        raw, invalid_placeholder="<invalid-proxy>", allow_direct=True
    )


def encrypt_accounts_enabled():
    """QD_ENCRYPT_ACCOUNTS=1 时，落盘 accounts/*.json 用 Windows DPAPI 加密凭证字段。"""
    return qoder_net_policy.env_bool("QD_ENCRYPT_ACCOUNTS", default=False)


class _AccountProxyScope(object):
    """线程局部账号代理作用域：让账号名下所有 http_json 调用走同一代理。"""

    def __init__(self, account):
        self._account = account
        self._prev = None

    def __enter__(self):
        ctx = _acc()._ACCOUNT_PROXY_CTX
        self._prev = getattr(ctx, "proxy_map", None)
        ctx.proxy_map = self._account.effective_proxy_map()
        return ctx.proxy_map

    def __exit__(self, *exc):
        _acc()._ACCOUNT_PROXY_CTX.proxy_map = self._prev
        return False


def account_proxy_scope(account):
    return _acc()._AccountProxyScope(account)


def _validate_effective_proxy_map(proxies):
    """Fail closed before opening any socket if a proxy map carries an unsupported scheme."""
    for target_scheme, proxy_raw in (proxies or {}).items():
        val = str(proxy_raw or "").strip()
        if not val:
            continue
        parsed = urllib.parse.urlsplit(val if "://" in val else ("http://" + val))
        pscheme = (parsed.scheme or "").lower()
        if pscheme == "https":
            raise urllib.error.URLError(
                "unsupported proxy scheme 'https' for %s proxy "
                "(stdlib sends CONNECT and proxy credentials in cleartext before TLS; "
                "use http:// proxy instead)" % target_scheme
            )
        if pscheme != "http":
            raise urllib.error.URLError(
                "unsupported proxy scheme %r for %s proxy (only http:// is supported)"
                % (pscheme or "", target_scheme)
            )


def _opener_for_request(*, follow_redirects=True, proxy_map=None):
    """每请求现建 opener：代理 = 显式 proxy_map > 账号线程作用域 > 全局环境变量（空 = 直连）。

    「现建」是对 #27 固化行为的修复——默认 opener（urllib.request.urlopen）
    首次使用时缓存代理配置；本函数让每次请求看到的环境变化立即生效。
    """
    a = _acc()
    if proxy_map is None:
        scoped = getattr(a._ACCOUNT_PROXY_CTX, "proxy_map", None)
        proxies = a.effective_global_proxy_map() if scoped is None else dict(scoped)
    else:
        proxies = dict(proxy_map)
    a._validate_effective_proxy_map(proxies)
    redirects = a._VpcRedirectHandler() if follow_redirects else a._NoRedirectHandler()
    return urllib.request.build_opener(urllib.request.ProxyHandler(proxies), redirects)


def upstream_clock_skew(timeout=4.0):
    """用上游 Date 头测本机时钟漂移（秒）。无鉴权、只发 HEAD、走代理感知 opener。

    issue #64：COSY 签名带时间戳，容器时钟漂移会直接 401；这是「容器里莫名失效」
    的常见原因，必须在启动自检里看得见。失败返回 None（fail-open）。
    """
    from email.utils import parsedate_to_datetime
    a = _acc()
    try:
        base = a.openapi_candidates("cn")[0]
        req = urllib.request.Request(base.rstrip("/") + "/", method="HEAD")
        with a._opener_for_request().open(req, timeout=timeout) as resp:
            date_hdr = resp.headers.get("Date")
        if not date_hdr:
            return None
        return int(parsedate_to_datetime(date_hdr).timestamp() - time.time())
    except Exception:
        return None


def http_json(url, data=None, method=None, headers=None, timeout=30,
              retries=3, backoff=1.0, log=None, *, follow_redirects=True,
              proxy_map=None):
    """urlopen + json decode with retries. 所有 openapi 调用统一走这里。"""
    a = _acc()
    attempts = max(1, int(retries or 1))
    last = None
    for attempt in range(1, attempts + 1):
        try:
            a.validate_public_http_url(url)
            req = urllib.request.Request(
                url,
                data=data,
                method=method or ("POST" if data is not None else "GET"),
                headers=headers or {},
            )
            if proxy_map is None:
                opener = a._opener_for_request(follow_redirects=follow_redirects)
            else:
                opener = a._opener_for_request(follow_redirects=follow_redirects,
                                               proxy_map=proxy_map)
            with opener.open(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except Exception as exc:
            last = exc
            if attempt >= attempts or not a._retryable(exc):
                break
            if log:
                log("network retry %d/%d after %s" % (attempt, attempts, exc))
            time.sleep(backoff * attempt)
    raise last
