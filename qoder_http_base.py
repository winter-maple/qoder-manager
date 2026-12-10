"""HTTP/1.1 framing, SSE chunked transport, body parsing & auth mixin for Handler.

Extracted from ``qoder_proxy.py`` so :class:`Handler` focuses purely on route
dispatch and mixin composition.  All runtime state lookups route through
:func:`qoder_runtime.get_runtime`.

Zero external dependencies (Python standard library only).
"""

import fnmatch
import ipaddress
import json
import re
import socket
import time
from urllib.parse import parse_qs, urlparse

import qoder_settings
import qoder_wb_compat
from qoder_runtime import get_runtime


class HttpBaseMixin(object):
    """Low-level HTTP/1.1 connection handling, SSE chunking, body parsing & auth."""

    def parse_request(self):
        self._idle_keepalive = False
        return super().parse_request()

    def handle(self):
        self._idle_keepalive = False
        try:
            self.close_connection = True
            self.handle_one_request()
            while not self.close_connection:
                self._idle_keepalive = True
                self.handle_one_request()
        except (
            ConnectionResetError,
            BrokenPipeError,
            ConnectionAbortedError,
            socket.timeout,
            TimeoutError,
        ):
            pass

    def finish(self):
        try:
            super().finish()
        except (
            ConnectionResetError,
            BrokenPipeError,
            ConnectionAbortedError,
            socket.timeout,
            TimeoutError,
        ):
            pass

    def log_error(self, fmt, *args):
        if fmt == "Request timed out: %r" and getattr(self, "_idle_keepalive", False):
            return
        super().log_error(fmt, *args)

    def log_message(self, fmt, *args):
        r = get_runtime()
        try:
            req_path = (getattr(self, "path", None) or (args[0] if args else "")).split("?")[0]
            if req_path == "/favicon.ico":
                return
            status_code = int(args[1]) if len(args) > 1 and str(args[1]).isdigit() else 200
            if status_code < 400 and getattr(self, "command", "GET") == "GET":
                quiet_prefixes = (
                    "/logs",
                    "/usage",
                    "/accounts",
                    "/scheduler",
                    "/health",
                    "/panel/status",
                    "/realm",
                )
                if any(req_path == p or req_path.startswith(p + "/") for p in quiet_prefixes):
                    return
        except Exception:
            pass
        if args and isinstance(args[0], str) and "?" in args[0]:
            first = args[0].split(" ", 2)
            if len(first) == 3:
                first[1] = first[1].split("?", 1)[0]
                args = (" ".join(first), *args[1:])
        r.log(fmt % args)

    def _send_cors_headers(self, preflight=False):
        r = get_runtime()
        origin = (self.headers.get("Origin") or "").strip() if getattr(self, "headers", None) else ""
        allowed = r.cors_allowed_origin(self.path, origin)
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
            self.send_header("Access-Control-Allow-Methods", "GET, POST, PUT, PATCH, DELETE, OPTIONS")

    def _sse_begin(self):
        """Start an HTTP/1.1 chunked SSE stream (idempotent; keeps connection reusable)."""
        if getattr(self, "_chunked", False):
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Transfer-Encoding", "chunked")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        realm_used = getattr(self, "realm_used", "") or ""
        if realm_used:
            self.send_header("X-Qoder-Realm", realm_used)
            realm_reason = getattr(self, "realm_reason", "") or ""
            if realm_reason:
                self.send_header("X-Qoder-Realm-Reason", realm_reason)
        self._send_cors_headers()
        self.end_headers()
        self._chunked = True

    def _sse_write(self, data):
        """Write one chunked SSE payload block (bytes)."""
        if not data:
            return
        if not getattr(self, "_chunked", False):
            self.wfile.write(data)
            self.wfile.flush()
            return
        self.wfile.write(("%x\r\n" % len(data)).encode("ascii"))
        self.wfile.write(data)
        self.wfile.write(b"\r\n")
        self.wfile.flush()

    def _sse_end(self):
        """Terminate an open chunked SSE stream cleanly with the zero-length chunk."""
        if not getattr(self, "_chunked", False):
            return
        try:
            self.wfile.write(b"0\r\n\r\n")
            self.wfile.flush()
        except Exception:
            pass
        self._chunked = False

    def _queue_notice(self, flavor, info):
        """Emit visible-mode SSE queue progress frame for chat / responses / anthropic."""
        self._sse_write(b": ping\n\n")
        if flavor == "anthropic":
            self._sse_write(
                (
                    "event: ping\ndata: "
                    + json.dumps({"type": "ping", "qoder_queue": info}, ensure_ascii=False)
                    + "\n\n"
                ).encode("utf-8")
            )
        elif flavor == "responses":
            self._sse_write(
                (
                    "event: response.qoder_queue\ndata: "
                    + json.dumps(
                        {
                            "type": "response.qoder_queue",
                            "sequence_number": 0,
                            "qoder_queue": info,
                        },
                        ensure_ascii=False,
                    )
                    + "\n\n"
                ).encode("utf-8")
            )
        else:
            self._sse_write(
                (
                    "data: "
                    + json.dumps(
                        {
                            "id": "chatcmpl-qoder-queue",
                            "object": "chat.completion.chunk",
                            "created": int(time.time()),
                            "model": info.get("model") or "",
                            "choices": [{"index": 0, "delta": {"content": ""}, "finish_reason": None}],
                            "qoder_queue": info,
                        },
                        ensure_ascii=False,
                    )
                    + "\n\n"
                ).encode("utf-8")
            )

    def _queue_error_frame(self, flavor, message, waited, budget):
        """Emit protocol-native terminal SSE error frame when visible queue budget expires."""
        info = {
            "message": message,
            "waited_seconds": int(waited),
            "budget_seconds": int(budget),
            "code": "upstream_queued",
        }
        if flavor == "anthropic":
            self._sse_write(
                (
                    "event: error\ndata: "
                    + json.dumps(
                        {
                            "type": "error",
                            "error": {"type": "overloaded_error", "message": message},
                            "qoder_queue": info,
                        },
                        ensure_ascii=False,
                    )
                    + "\n\n"
                ).encode("utf-8")
            )
        elif flavor == "responses":
            self._sse_write(
                (
                    "event: response.failed\ndata: "
                    + json.dumps(
                        {
                            "type": "response.failed",
                            "response": {
                                "status": "failed",
                                "error": {"code": "upstream_queued", "message": message},
                            },
                            "qoder_queue": info,
                        },
                        ensure_ascii=False,
                    )
                    + "\n\n"
                ).encode("utf-8")
            )
        else:
            self._sse_write(
                (
                    "data: "
                    + json.dumps(
                        {
                            "error": {
                                "message": message,
                                "type": "upstream_queued",
                                "code": 503,
                            },
                            "qoder_queue": info,
                        },
                        ensure_ascii=False,
                    )
                    + "\n\n"
                ).encode("utf-8")
            )
            self._sse_write(b"data: [DONE]\n\n")

    def _wait_for_upstream_retry(self, seconds, info=None, flavor="chat"):
        """Sleep before reopening upstream while sending SSE keepalive pings if committed."""
        r = get_runtime()
        try:
            seconds = max(0.0, float(seconds))
        except (TypeError, ValueError):
            seconds = 0.0
        try:
            if info is not None:
                self._queue_notice(flavor, info)
            if not getattr(self, "_chunked", False):
                r.time.sleep(seconds)
                return True
            whole, rest = divmod(seconds, 5.0)
            for _ in range(int(whole)):
                r.time.sleep(5.0)
                self._sse_write(b": ping\n\n")
            if rest:
                r.time.sleep(rest)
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
            self.send_header("X-Qoder-Realm", realm_used)
            realm_reason = getattr(self, "realm_reason", "") or ""
            if realm_reason:
                self.send_header("X-Qoder-Realm-Reason", realm_reason)
        self._send_cors_headers()
        self.end_headers()
        self.wfile.write(body)

    def _drain_small_unread_body(self, limit=65536):
        """Drain small unread Content-Length body before closing on early error."""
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
        r = get_runtime()
        code = r._client_error_status(code, err_type)
        extra = {"Retry-After": int(retry_after)} if retry_after else {}
        if close_connection:
            self._drain_small_unread_body()
            self.close_connection = True
            extra["Connection"] = "close"
        self._json(
            code,
            {"error": {"message": message, "type": err_type, "code": code}},
            extra_headers=extra or None,
        )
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
        """Return 404 with actionable hints for common base-URL misconfigurations."""
        r = get_runtime()
        p = str(path or "")
        hint = ""
        if p.count("/v1") > 1:
            hint = (
                "base URL 里已经带了 /v1，客户端又拼了一次；把渠道地址填成 "
                "http://<host>:8790（不带 /v1）即可"
            )
        elif p.rstrip("/").endswith("/v1/chat/completions") and p.count("/") > 3:
            hint = "base URL 填成了完整接口路径；只需填 http://<host>:8790"
        try:
            r.log("404 unknown path: %s%s" % (p, (" — " + hint) if hint else ""), level="WARN", tag="http")
        except Exception:
            pass
        return self._error(
            404,
            "not found: %s%s" % (p, (" — " + hint) if hint else ""),
            "invalid_request_error",
            close_connection=(getattr(self, "command", None) in ("POST", "PUT", "PATCH", "DELETE")),
        )

    def _rate_limited(self, exc):
        """Return 429 with Retry-After so clients back off cleanly."""
        r = get_runtime()
        wait = max(1, int(getattr(exc, "wait", 60) or 60))
        body = json.dumps(
            {
                "error": {
                    "message": ("upstream rate limit reached for this model; retry in %ds" % wait)
                    + (
                        (" - " + r._neutralize_auth_codes(exc.detail[:200]))
                        if getattr(exc, "detail", "")
                        else ""
                    ),
                    "type": "rate_limit_error",
                    "code": 429,
                    "retry_after": wait,
                }
            },
            ensure_ascii=False,
        ).encode("utf-8")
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
        """Send a JSON document as a browser download with sanitized filename."""
        body = json.dumps(obj, ensure_ascii=False, indent=2).encode("utf-8")
        safe = re.sub(r"[^A-Za-z0-9._-]", "_", str(filename))[:120] or "export.json"
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Disposition", 'attachment; filename="%s"' % safe)
        self.send_header("Cache-Control", "no-store")
        self._send_cors_headers()
        self.end_headers()
        self.wfile.write(body)

    # ---- Request Auth, Realm & Model Precheck ----

    def _supplied_key(self):
        """Read inference credentials from headers only, never a URL."""
        supplied = (self.headers.get("Authorization") or "").removeprefix("Bearer ").strip()
        if supplied:
            return supplied
        return (self.headers.get("x-api-key") or "").strip()

    def _key_ok(self):
        """True when the request carries a valid key or panel session (or auth is off)."""
        r = get_runtime()
        supplied = self._supplied_key()
        self.key_entry = r.identify_key(supplied) if supplied else None
        if self._panel_ok():
            return True
        if self.key_entry:
            return True
        if not r.auth_required():
            return True
        return False

    def _key_realm(self):
        return (self.key_entry or {}).get("realm") or ""

    def _key_id_for_usage(self):
        return str((self.key_entry or {}).get("id") or "")

    def _cross_realm_error(self, model, realm):
        if not realm or not model:
            return ""
        r = get_runtime()
        owner = r.exclusive_realm(model)
        if not owner or owner == realm:
            return ""
        name = (self.key_entry or {}).get("name") or "当前 Key"
        served = "国内版" if owner == "cn" else "国际版"
        used = "国内版" if realm == "cn" else "国际版"
        return (
            "模型 %s 只在%s提供，但「%s」绑定的是%s出口。"
            "请改用对应出口的 Key，或把该 Key 的出口改为「跟随面板切换」。"
            % (model, served, name, used)
        )

    def _banned_model_error(self, model, realm=None):
        r = get_runtime()
        if not r.is_model_banned(model, realm=realm):
            return ""
        return r.banned_model_message(model)

    def _key_model_error(self, model, realm=None):
        r = get_runtime()
        entry = getattr(self, "key_entry", None)
        if not entry:
            return ""
        if not qoder_settings._clean_model_patterns(entry.get("models")):
            return ""
        cands = r._model_names_for_gate(model, realm=realm, include_raw_on_resolve=False)
        if cands and any(qoder_settings.key_allows_model(entry, cand) for cand in cands):
            return ""
        return r.key_model_message(entry, model)

    def _filter_models_for_request(self, items):
        r = get_runtime()
        entry = getattr(self, "key_entry", None)
        has_key_limit = bool(entry and qoder_settings._clean_model_patterns(entry.get("models")))
        try:
            banned = qoder_settings.banned_models(r.ACCOUNTS_DIR)
        except Exception:
            banned = []
        if not has_key_limit and not banned:
            return items
        filtered = []
        for item in items:
            names = r._model_entry_names(item)
            if banned and any(fnmatch.fnmatchcase(n.lower(), p) for n in names for p in banned):
                continue
            if has_key_limit and not any(qoder_settings.key_allows_model(entry, n) for n in names):
                continue
            filtered.append(item)
        return filtered

    def _model_precheck(self, model, realm):
        """Unified pre-upstream model policy gate shared by chat/responses/anthropic."""
        r = get_runtime()
        blocked = (
            self._cross_realm_error(model, realm)
            or self._banned_model_error(model, realm)
            or self._key_model_error(model, realm)
        )
        if blocked:
            return blocked
        try:
            resolved = r.resolve_request_model(model, realm=realm)
        except ValueError as exc:
            return str(exc)
        raw_str = str(model or "").strip()
        if resolved and resolved.lower() != raw_str.lower():
            blocked = (
                self._cross_realm_error(resolved, realm)
                or self._banned_model_error(resolved, realm)
                or self._key_model_error(resolved, realm)
            )
            if blocked:
                return blocked
        return None

    def _apply_context_header(self, target):
        try:
            if isinstance(target, dict):
                target.pop("_qd_context", None)
                hdr = str(self.headers.get("X-QD-Context") or "").strip()[:12]
                if hdr:
                    target["_qd_context"] = hdr
        except Exception:
            pass

    def _request_realm(self, explicit=None):
        r = get_runtime()
        if explicit:
            return r._normalize_realm_name(explicit)
        bound = self._key_realm()
        if bound:
            return r._normalize_realm_name(bound)
        header = self.headers.get("X-Realm")
        if header:
            return r._normalize_realm_name(header)
        try:
            q_val = parse_qs(urlparse(self.path).query).get("realm", [None])[0]
            return r._normalize_realm_name(q_val)
        except Exception:
            return None

    def _authorized(self):
        r = get_runtime()
        if self._key_ok():
            r._CLIENT_CTX.key_entry = getattr(self, "key_entry", None)
            return True
        if getattr(self, "command", None) == "POST":
            self._error(401, "invalid api key", "invalid_request_error", close_connection=True)
        else:
            self._error(401, "invalid api key", "invalid_request_error")
        return False

    # ---- Web Panel Auth & Network Provenance ----

    def _panel_token(self):
        tok = (self.headers.get("X-Panel-Token") or "").strip()
        if tok:
            return tok
        return qoder_wb_compat.extract_cookie_token(self.headers)

    def _panel_ok(self):
        r = get_runtime()
        token = self._panel_token()
        if not token:
            return False
        binding = qoder_settings.panel_password_binding(r.ACCOUNTS_DIR)
        return bool(binding and r.PANEL.valid(token, binding))

    def _client_is_loopback(self):
        try:
            host = self.client_address[0]
            return ipaddress.ip_address(host).is_loopback
        except Exception:
            return False

    def _has_proxy_forward_headers(self):
        hdrs = getattr(self, "headers", None)
        if not hdrs:
            return False
        names = ("Forwarded", "X-Forwarded-For", "X-Real-IP", "CF-Connecting-IP")
        if isinstance(hdrs, dict):
            low = {str(k).lower() for k in hdrs.keys()}
            return any(n.lower() in low for n in names)
        return any(name in hdrs for name in names)

    def _client_is_direct_loopback(self):
        return self._client_is_loopback() and not self._has_proxy_forward_headers()

    @staticmethod
    def _is_panel_route(path):
        for prefix in (
            "/admin",
            "/accounts",
            "/usage",
            "/v1/usage",
            "/tasks",
            "/scheduler",
            "/settings",
            "/logs",
            "/diag",
            "/update",
        ):
            if path.startswith(prefix):
                return True
        return False

    # ---- Request Body Parsing ----

    def _read_chunked_body(self, max_bytes=None):
        """Decode a Transfer-Encoding: chunked request body into bytes."""
        r = get_runtime()
        if max_bytes is None:
            max_bytes = r.MAX_PAYLOAD_BYTES
        chunks = []
        total = 0
        empty_lines = 0
        while True:
            line = self.rfile.readline(65536)
            if not line:
                self.close_connection = True
                raise r.BadJSON()
            size_field = line.split(b";", 1)[0].strip()
            if not size_field:
                empty_lines += 1
                if empty_lines > 8:
                    self.close_connection = True
                    raise r.BadJSON()
                continue
            empty_lines = 0
            if not re.fullmatch(rb"[0-9A-Fa-f]{1,16}", size_field):
                self.close_connection = True
                raise r.BadJSON()
            size = int(size_field, 16)
            if size == 0:
                trailer_bytes = 0
                trailer_lines = 0
                while True:
                    trailer = self.rfile.readline(65536)
                    if not trailer:
                        self.close_connection = True
                        raise r.BadJSON()
                    if trailer in (b"\r\n", b"\n"):
                        break
                    trailer_lines += 1
                    trailer_bytes += len(trailer)
                    if trailer_lines > 64 or trailer_bytes > 65536:
                        self.close_connection = True
                        raise r.BadJSON()
                break
            total += size
            if total > max_bytes:
                self.close_connection = True
                raise r.BodyTooLarge(total)
            remaining = size
            while remaining > 0:
                data = self.rfile.read(min(remaining, 65536))
                if not data:
                    self.close_connection = True
                    raise r.BadJSON()
                chunks.append(data)
                remaining -= len(data)
            crlf = self.rfile.read(2)
            if crlf != b"\r\n":
                self.close_connection = True
                raise r.BadJSON()
        return b"".join(chunks)

    def _read_payload(self, max_bytes=None, allow_list=False):
        """Parse the request body into a dict (or a list when *allow_list*)."""
        r = get_runtime()
        if max_bytes is None:
            max_bytes = r.MAX_PAYLOAD_BYTES
        transfer_encoding = (self.headers.get("Transfer-Encoding") or "").lower()
        if "chunked" in transfer_encoding:
            try:
                raw = self._read_chunked_body(max_bytes=max_bytes)
                self._body_consumed = True
                data = json.loads(raw.decode("utf-8", "replace") or "{}")
            except (r.BodyTooLarge, r.BadJSON):
                raise
            except Exception:
                raise r.BadJSON()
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
                raise r.BadJSON()
            length = int(cl_str)
        if length > max_bytes:
            self.close_connection = True
            raise r.BodyTooLarge(length)
        if length < 0:
            self.close_connection = True
            raise r.BadJSON()
        try:
            raw_bytes = self.rfile.read(length) if length else b""
            self._body_consumed = True
            if length and len(raw_bytes) < length:
                self.close_connection = True
                raise r.BadJSON()
            raw = raw_bytes.decode("utf-8") if length else "{}"
            data = json.loads(raw or "{}")
        except r.BadJSON:
            raise
        except Exception:
            raise r.BadJSON()
        if isinstance(data, dict):
            return data
        if allow_list and isinstance(data, list):
            return data
        return {}

    def _payload_or_error(self, allow_list=False):
        """Read the body, replying with 400/413 on error and returning ``None``."""
        r = get_runtime()
        try:
            return self._read_payload(allow_list=allow_list)
        except r.BodyTooLarge as exc:
            self._error(
                413,
                "payload too large (%d bytes > %d limit)" % (exc.length, r.MAX_PAYLOAD_BYTES),
                "invalid_request_error",
                close_connection=True,
            )
            return None
        except r.BadJSON:
            self._error(
                400,
                "invalid JSON body",
                "invalid_request_error",
                close_connection=bool(getattr(self, "close_connection", False)),
            )
            return None
