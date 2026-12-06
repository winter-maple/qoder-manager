"""qoder_http_pool.py —— 纯 Python 标准库上游 HTTP/1.1 Keep-Alive 连接池。

设计目标：
1. 降低首字延迟（TTFT）：复用对上游推理网关（api3.qoder.sh / gateway.qoder.com.cn）
   的 TCP + TLS 连接，避免每次请求重新握手（走海外代理时尤为明显）。
2. 不固化代理（严守 #27 策略）：池键包含 `(scheme, host, port, proxy_url)`；
   环境变量或账号级代理一变，池键即变，立即建立新出口连接。
3. 零泄漏、不投毒：
   - 只有响应完整读到 EOF、未发生异常、且上游未发 `Connection: close` 时才归还连接；
   - 归还前受单键空闲上限与 TTL 限制；
   - 复用到上游已静默断开的旧连接时（发出请求/读头阶段 `RemoteDisconnected` 等），
     自动丢弃旧连接并透明重建一次。
4. 完整兼容 urllib 契约：HTTP >= 400 抛出标准 `urllib.error.HTTPError`，流式响应
   支持 `for line in resp:` / `.read()` / `.readline()` / `with resp:` / `.close()`。
"""
import base64
import http.client
import io
import os
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

_ENV_OFF = frozenset(("0", "off", "false", "no", "disable", "disabled"))
_STALE_EXC = (
    http.client.RemoteDisconnected,
    http.client.BadStatusLine,
    http.client.CannotSendRequest,
    http.client.ResponseNotReady,
    ssl.SSLEOFError,
    TimeoutError,
    BrokenPipeError,
    ConnectionResetError,
    ConnectionAbortedError,
)


def pool_enabled():
    """QD_HTTP_POOL=off 可关闭连接池（默认开启）。"""
    raw = str(os.environ.get("QD_HTTP_POOL") or "on").strip().lower()
    return raw not in _ENV_OFF


def _proxy_auth_header(parsed_proxy):
    if parsed_proxy.username is None and parsed_proxy.password is None:
        return {}
    user = urllib.parse.unquote(parsed_proxy.username or "")
    pwd = urllib.parse.unquote(parsed_proxy.password or "")
    token = base64.b64encode(("%s:%s" % (user, pwd)).encode("utf-8")).decode("ascii")
    return {"Proxy-Authorization": "Basic " + token}


class PooledHTTPResponse(object):
    """包装 http.client.HTTPResponse，流读完关闭时自动归还底层 Keep-Alive 连接。"""

    def __init__(self, pool, key, conn, resp, url):
        self._pool = pool
        self._key = key
        self._conn = conn
        self._resp = resp
        self.url = url
        self.status = resp.status
        self.code = resp.status
        self.reason = resp.reason
        self.headers = resp.headers
        self._eof = False
        self._broken = False
        self._closed = False
        self._done_hint = False
        self._drained = False
        self._drain_failed = False

    def mark_done(self):
        """标记应用层已读到逻辑终止帧（如 SSE `[DONE]`），关闭时允许短暂排空尾部帧以复用连接。"""
        self._done_hint = True

    def drain_eof(self, max_bytes=8192, timeout=0.35):
        """有上限排空响应残留尾部（如 SSE `[DONE]` 后的 `event:finish` 与 chunked 0 块）。

        只有上游未声明 `Connection: close` 且流未损坏时才尝试；超时或超出
        `max_bytes` 立即放弃，不阻塞，由 `close()` 安全丢弃连接。
        """
        if self._closed or self._broken or self._drain_failed:
            return False
        if self._eof:
            return True
        if getattr(self._resp, "isclosed", lambda: True)():
            self._eof = True
            return True
        if getattr(self._resp, "will_close", True):
            return False
        self._done_hint = True
        sock = getattr(self._conn, "sock", None)
        old_timeout = None
        timeout_changed = False
        if sock is not None and hasattr(sock, "gettimeout") and hasattr(sock, "settimeout"):
            try:
                old_timeout = sock.gettimeout()
                sock.settimeout(float(timeout))
                timeout_changed = True
            except Exception:
                timeout_changed = False
        remaining = max(0, int(max_bytes))
        try:
            while remaining > 0:
                if getattr(self._resp, "isclosed", lambda: False)():
                    self._eof = True
                    self._drained = True
                    return True
                chunk = self._resp.read(min(1024, remaining))
                if not chunk:
                    self._eof = True
                    self._drained = True
                    return True
                remaining -= len(chunk)
            if getattr(self._resp, "isclosed", lambda: False)():
                self._eof = True
                self._drained = True
                return True
            self._drain_failed = True
            return False
        except Exception:
            self._drain_failed = True
            return False
        finally:
            if timeout_changed and sock is not None:
                try:
                    sock.settimeout(old_timeout)
                except Exception:
                    pass

    def info(self):
        return self.headers

    def geturl(self):
        return self.url

    def getcode(self):
        return self.status

    def getheader(self, name, default=None):
        return self._resp.getheader(name, default)

    def read(self, amt=None):
        if self._closed:
            return b""
        try:
            data = self._resp.read(amt)
            if amt is None or data == b"":
                self._eof = True
            return data
        except Exception:
            self._broken = True
            raise

    def readline(self, limit=-1):
        if self._closed:
            return b""
        try:
            line = self._resp.readline(limit) if limit is not None and limit >= 0 else self._resp.readline()
            if line == b"":
                self._eof = True
            # Python <= 3.9 的 http.client.HTTPResponse.readline() 在读完
            # Content-Length 全部字节把 length 减到 0 后不会调用 _close_conn()，
            # 导致 isclosed() 仍为 False、连接被误判不可复用。通过零字节 read(0)
            # 触发 readinto() 的 length==0 收尾（不发生网络 I/O）。
            if (
                not self._resp.isclosed()
                and not getattr(self._resp, "chunked", False)
                and getattr(self._resp, "length", None) == 0
            ):
                self._resp.read(0)
            return line
        except Exception:
            self._broken = True
            raise

    def __iter__(self):
        return self

    def __next__(self):
        line = self.readline()
        if not line:
            raise StopIteration
        return line

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        if exc_type is not None:
            self._broken = True
        self.close()
        return False

    def close(self):
        if self._closed:
            return
        if (
            not self._eof
            and not self._broken
            and not self._drain_failed
            and not getattr(self._resp, "will_close", True)
            and not getattr(self._resp, "isclosed", lambda: True)()
        ):
            if self._done_hint:
                self.drain_eof(max_bytes=8192, timeout=0.35)
            else:
                self.drain_eof(max_bytes=2048, timeout=0.05)
        self._closed = True
        reusable = (
            self._eof
            and not self._broken
            and not getattr(self._resp, "will_close", True)
            and self._resp.isclosed()
        )
        try:
            if not self._resp.isclosed():
                self._resp.close()
        except Exception:
            reusable = False
        if reusable:
            if self._drained:
                with self._pool._lock:
                    self._pool._stats["drained"] += 1
            self._pool._release(self._key, self._conn)
        else:
            self._pool._discard(self._conn)
        self._conn = None


class UpstreamHTTPPool(object):
    """线程安全的按 (scheme, host, port, proxy_url) 分桶 Keep-Alive 连接池。"""

    def __init__(self, max_idle_per_key=8, idle_ttl=60.0):
        self.max_idle_per_key = max(1, int(max_idle_per_key))
        self.idle_ttl = max(5.0, float(idle_ttl))
        self._lock = threading.Lock()
        self._idle = {}  # key -> list[(conn, idle_since)]
        self._ssl_ctx = ssl.create_default_context()
        self._stats = {
            "hits": 0,
            "misses": 0,
            "stale_retries": 0,
            "returned": 0,
            "discarded": 0,
            "drained": 0,
        }

    def _checkout(self, key):
        now = time.monotonic()
        with self._lock:
            bucket = self._idle.get(key)
            while bucket:
                conn, ts = bucket.pop()
                if not bucket:
                    self._idle.pop(key, None)
                if now - ts <= self.idle_ttl and getattr(conn, "sock", None) is not None:
                    self._stats["hits"] += 1
                    return conn, True
                try:
                    conn.close()
                except Exception:
                    pass
                self._stats["discarded"] += 1
            if bucket is not None and not bucket:
                self._idle.pop(key, None)
            self._stats["misses"] += 1
            return None, False

    def _release(self, key, conn):
        if conn is None or getattr(conn, "sock", None) is None:
            self._discard(conn)
            return
        now = time.monotonic()
        evict = None
        with self._lock:
            bucket = self._idle.setdefault(key, [])
            # 顺带清理该桶过期空闲连接
            alive = []
            for c, ts in bucket:
                if now - ts <= self.idle_ttl and getattr(c, "sock", None) is not None:
                    alive.append((c, ts))
                else:
                    try:
                        c.close()
                    except Exception:
                        pass
                    self._stats["discarded"] += 1
            if len(alive) >= self.max_idle_per_key:
                evict = alive.pop(0)[0]
                self._stats["discarded"] += 1
            alive.append((conn, now))
            self._idle[key] = alive
            self._stats["returned"] += 1
        if evict is not None:
            try:
                evict.close()
            except Exception:
                pass

    def _discard(self, conn):
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
        with self._lock:
            self._stats["discarded"] += 1

    def clear(self):
        with self._lock:
            all_conns = [c for bucket in self._idle.values() for c, _ in bucket]
            self._idle.clear()
        for c in all_conns:
            try:
                c.close()
            except Exception:
                pass

    def _make_conn(self, scheme, host, port, proxy_url, timeout):
        if proxy_url:
            p = urllib.parse.urlsplit(proxy_url)
            pscheme = (p.scheme or "http").lower()
            phost = p.hostname
            pport = p.port or (443 if pscheme == "https" else 80)
            if not phost:
                raise urllib.error.URLError("invalid proxy url (missing host)")
            auth_hdrs = _proxy_auth_header(p)
            if scheme == "https":
                # stdlib HTTPSConnection.set_tunnel issues HTTP CONNECT before TLS wrap
                conn = http.client.HTTPSConnection(
                    phost, pport, timeout=timeout, context=self._ssl_ctx)
                conn.set_tunnel(host, port, headers=auth_hdrs or None)
                return conn, False, auth_hdrs
            # HTTP target via HTTP/HTTPS proxy: use absolute-form request target
            if pscheme == "https":
                conn = http.client.HTTPSConnection(
                    phost, pport, timeout=timeout, context=self._ssl_ctx)
            else:
                conn = http.client.HTTPConnection(phost, pport, timeout=timeout)
            return conn, True, auth_hdrs

        if scheme == "https":
            return http.client.HTTPSConnection(
                host, port, timeout=timeout, context=self._ssl_ctx), False, {}
        return http.client.HTTPConnection(host, port, timeout=timeout), False, {}

    def open_request(self, req, *, timeout=60, proxy_map=None):
        """发送 urllib.request.Request，返回 PooledHTTPResponse（4xx/5xx 抛 HTTPError）。"""
        url = req.full_url if isinstance(req, urllib.request.Request) else str(req)
        method = req.get_method() if isinstance(req, urllib.request.Request) else "GET"
        body = req.data if isinstance(req, urllib.request.Request) else None
        raw_headers = dict(req.header_items()) if isinstance(req, urllib.request.Request) else {}

        parsed = urllib.parse.urlsplit(url)
        scheme = (parsed.scheme or "https").lower()
        host = parsed.hostname
        if not host:
            raise urllib.error.URLError("missing hostname in url")
        port = parsed.port or (443 if scheme == "https" else 80)
        path = parsed.path or "/"
        if parsed.query:
            path = path + "?" + parsed.query

        pmap = proxy_map if proxy_map is not None else {}
        proxy_url = (pmap.get(scheme) or "").strip()
        # 仅代理 http/https；直连时 proxy_url=""
        key = (scheme, host, port, proxy_url)

        # 组装请求头，确保 Keep-Alive 且不重复 Host / Content-Length
        hdrs = {}
        has_conn_hdr = False
        has_cl_hdr = False
        for hk, hv in raw_headers.items():
            low = hk.lower()
            if low == "connection":
                has_conn_hdr = True
            elif low == "content-length":
                has_cl_hdr = True
            hdrs[hk] = hv
        if not has_conn_hdr:
            hdrs["Connection"] = "keep-alive"
        if body is not None and not has_cl_hdr:
            hdrs["Content-Length"] = str(len(body))

        for attempt in range(2):
            conn, reused = self._checkout(key)
            if conn is None:
                conn, abs_target, proxy_auth = self._make_conn(
                    scheme, host, port, proxy_url, timeout)
            else:
                conn.timeout = timeout
                if getattr(conn, "sock", None) is not None:
                    try:
                        conn.sock.settimeout(timeout)
                    except Exception:
                        pass
                abs_target = bool(proxy_url and scheme == "http")
                proxy_auth = _proxy_auth_header(urllib.parse.urlsplit(proxy_url)) if abs_target else {}

            req_target = url if abs_target else path
            send_hdrs = dict(hdrs)
            if abs_target and proxy_auth:
                send_hdrs.update(proxy_auth)
            try:
                conn.request(method, req_target, body=body, headers=send_hdrs)
                resp = conn.getresponse()
            except _STALE_EXC as exc:
                self._discard(conn)
                if reused and attempt == 0:
                    with self._lock:
                        self._stats["stale_retries"] += 1
                    continue
                raise urllib.error.URLError(exc) from exc
            except Exception as exc:
                self._discard(conn)
                raise urllib.error.URLError(exc) from exc

            if resp.status >= 400:
                try:
                    err_body = resp.read(512 * 1024)
                    reusable = (not getattr(resp, "will_close", True)) and resp.isclosed()
                except Exception:
                    err_body = b""
                    reusable = False
                if reusable:
                    self._release(key, conn)
                else:
                    self._discard(conn)
                raise urllib.error.HTTPError(
                    url, resp.status, resp.reason, resp.headers, io.BytesIO(err_body))

            return PooledHTTPResponse(self, key, conn, resp, url)

    def status(self):
        now = time.monotonic()
        with self._lock:
            idle_count = 0
            for bucket in self._idle.values():
                for c, ts in bucket:
                    if now - ts <= self.idle_ttl and getattr(c, "sock", None) is not None:
                        idle_count += 1
            return {
                "enabled": pool_enabled(),
                "idle_connections": idle_count,
                "idle_keys": len(self._idle),
                "hits": self._stats["hits"],
                "misses": self._stats["misses"],
                "stale_retries": self._stats["stale_retries"],
                "returned": self._stats["returned"],
                "discarded": self._stats["discarded"],
                "drained": self._stats["drained"],
            }


_DEFAULT_POOL = UpstreamHTTPPool()


def open_request(req, *, timeout=60, proxy_map=None):
    return _DEFAULT_POOL.open_request(req, timeout=timeout, proxy_map=proxy_map)


def status():
    return _DEFAULT_POOL.status()


def clear():
    _DEFAULT_POOL.clear()
