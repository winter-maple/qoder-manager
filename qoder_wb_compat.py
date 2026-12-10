"""qoder2api WebUI API adapter (facade, shared HTTP/static primitives & declarative router).

Zero external dependencies (Python standard library only).
Translates `/api/*` endpoints expected by the Next.js static dashboard (`web/out`)
onto qoder2api's native runtime state, account pool, usage JSONL, pricing,
catalog, scheduler, tasks, webhooks, routing, and settings — without fabricating data.

Domain route handlers & builders live in three sibling flat modules:
- ``qoder_wb_telemetry.py``: RealtimeTracker, usage.jsonl cache, stats, logs, catalog, playground
- ``qoder_wb_accounts.py``:  account mapping, credits decomposition, OAuth, risk/cooling, checkin, tasks
- ``qoder_wb_admin.py``:     auth/sessions, upstreams, API keys, settings/proxy/webhooks/routing, updater
"""
import datetime
import email.parser
import email.policy
import http.cookies
import json
import math
import mimetypes
import os
import re
import socket
import sys
import time
import urllib.parse
import zlib


COOKIE_NAME = "qoder_panel_session"

# Extra MIME types Windows registry sometimes misses for Next.js static assets.
_MIME_OVERRIDES = {
    ".js": "application/javascript; charset=utf-8",
    ".mjs": "application/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".html": "text/html; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".woff2": "font/woff2",
    ".woff": "font/woff",
    ".ico": "image/x-icon",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".txt": "text/plain; charset=utf-8",
    ".webmanifest": "application/manifest+json",
}

_PROXY_FORWARD_HEADERS = ("Forwarded", "X-Forwarded-For", "X-Real-IP", "CF-Connecting-IP")


# ---------------------------------------------------------------------------
# Shared Realm, ID, Time & Coercion Helpers
# ---------------------------------------------------------------------------

def to_qoder_realm(raw):
    v = str(raw or "").strip().lower()
    if v in ("intl", "global"):
        return "intl"
    if v == "cn":
        return "cn"
    return None


def to_ui_realm(raw):
    v = str(raw or "").strip().lower()
    if v in ("intl", "global"):
        return "global"
    return "cn"


def key_int_id(raw_id):
    text = str(raw_id or "")
    if not text:
        return 0
    val = zlib.crc32(text.encode("utf-8")) & 0x7FFFFFFF
    return val or 1


def _parse_epoch(val):
    if val is None or val == "":
        return None
    if isinstance(val, (int, float)):
        num = float(val)
        if num <= 0:
            return None
        return num / 1000.0 if num > 1e12 else num
    text = str(val).strip()
    if not text:
        return None
    try:
        num = float(text)
        if num <= 0:
            return None
        return num / 1000.0 if num > 1e12 else num
    except ValueError:
        pass
    for fmt in (
        "%Y-%m-%dT%H:%M:%S.%fZ",
        "%Y-%m-%dT%H:%M:%SZ",
        "%Y-%m-%dT%H:%M:%S",
        "%Y-%m-%d %H:%M:%S",
        "%Y/%m/%d %H:%M:%S",
        "%Y/%m/%d %H:%M",
        "%Y-%m-%d",
    ):
        try:
            dt = datetime.datetime.strptime(text[:26], fmt)
            if fmt.endswith("Z"):
                dt = dt.replace(tzinfo=datetime.timezone.utc)
            return dt.timestamp()
        except ValueError:
            continue
    try:
        return datetime.datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
    except Exception:
        return None


def _classify_channel(ua):
    s = str(ua or "").strip().lower()
    if not s:
        return "api"
    if "claude" in s or "anthropic" in s:
        return "claude"
    if "codex" in s:
        return "codex"
    if "opencode" in s:
        return "opencode"
    if "cursor" in s:
        return "cursor"
    if "vscode" in s or "visual studio code" in s:
        return "vscode"
    if "cherry" in s:
        return "cherry"
    if "cline" in s or "roo" in s:
        return "cline"
    if "qoder" in s:
        return "qoder"
    if "mozilla/" in s or "chrome/" in s or "safari/" in s:
        return "web"
    if "curl" in s or "python" in s or "node" in s or "go-http" in s or "openai" in s:
        return "api"
    return "other"


def _local_day(ts):
    return time.strftime("%Y-%m-%d", time.localtime(ts))


def _local_hour(ts):
    return int(time.strftime("%H", time.localtime(ts)))


def _safe_float(val, default=0.0):
    """Safely convert numeric values; reject bools/dicts/lists without raising."""
    if isinstance(val, bool) or val is None:
        return default
    if isinstance(val, (int, float)):
        return float(val)
    if isinstance(val, str):
        try:
            return float(val.strip())
        except ValueError:
            return default
    return default


def _safe_int(val, default=0):
    """Safely convert integer values; reject bools/dicts/lists without raising."""
    if isinstance(val, bool) or val is None:
        return default
    if isinstance(val, int):
        return val
    if isinstance(val, float):
        if math.isnan(val) or math.isinf(val):
            return default
        return int(val)
    if isinstance(val, str):
        s = val.strip()
        if not s:
            return default
        try:
            return int(s)
        except ValueError:
            try:
                f = float(s)
                if math.isnan(f) or math.isinf(f):
                    return default
                return int(f)
            except ValueError:
                return default
    return default


def _parse_query_int(query, name, default, min_val=None, max_val=None):
    """Parse an integer query param strictly; returns ``(value, error_or_None)``."""
    raw_list = query.get(name) if isinstance(query, dict) else None
    raw = str((raw_list or [""])[0] or "").strip()
    if not raw:
        val = default
    else:
        try:
            val = int(raw)
        except (TypeError, ValueError):
            return None, "参数 %s 必须为整数" % name
    if min_val is not None:
        val = max(min_val, val)
    if max_val is not None:
        val = min(max_val, val)
    return val, None


def _iso_utc(ts):
    return datetime.datetime.fromtimestamp(float(ts), datetime.timezone.utc).isoformat().replace("+00:00", "Z")


# ---------------------------------------------------------------------------
# Pool & Concurrency Helpers
# ---------------------------------------------------------------------------

def _account_inflight_count(acc):
    lock = getattr(acc, "_team_lock", None)
    try:
        if lock is not None:
            with lock:
                n1 = len(getattr(acc, "team_leases", None) or ())
                n2 = len(getattr(acc, "team_soft_leases", None) or ())
                return n1 + n2
        n1 = len(getattr(acc, "team_leases", None) or ())
        n2 = len(getattr(acc, "team_soft_leases", None) or ())
        return n1 + n2
    except Exception:
        return 0


def _effective_per_account_limit(px):
    """Return (traffic_guard_mode, effective_per_account_concurrency_limit)."""
    tg_mode = "off"
    try:
        tg_mode = str(px._traffic_guard_mode())
    except Exception:
        pass
    base_limit = 1
    try:
        fn = getattr(px, "_team_max_concurrency", None)
        if callable(fn):
            base_limit = max(1, int(fn() or 1))
    except Exception:
        base_limit = 1
    eff_limit = base_limit
    try:
        tg_mod = getattr(px, "qoder_traffic_guard", None)
        throttle = getattr(px, "_ADAPTIVE_THROTTLE", None)
        if tg_mod is not None and throttle is not None and callable(getattr(throttle, "effective_limits", None)):
            t_enabled = bool(tg_mod.adaptive_throttle_enabled(tg_mode))
            eff_limit = max(1, int(throttle.effective_limits(base_limit, 0.0, enabled=t_enabled)[0]))
    except Exception:
        eff_limit = base_limit
    return tg_mode, eff_limit


def _is_account_guarded(px, acc, tg_mode):
    guard_fn = getattr(px, "_team_guard_on", None)
    if callable(guard_fn):
        try:
            return bool(guard_fn(acc))
        except Exception:
            pass
    return tg_mode == "on"


def _pool_accounts(px):
    pool = getattr(px, "POOL", None)
    if pool is None:
        return []
    lock = getattr(pool, "_lock", None)
    if lock is not None:
        with lock:
            return list(getattr(pool, "accounts", None) or ())
    return list(getattr(pool, "accounts", None) or ())


# ---------------------------------------------------------------------------
# Cookie & Static Frontend Serving (Next.js output: 'export')
# ---------------------------------------------------------------------------

def extract_cookie_token(headers):
    raw = headers.get("Cookie") if headers else ""
    if not raw:
        return ""
    try:
        jar = http.cookies.SimpleCookie()
        jar.load(raw)
        morsel = jar.get(COOKIE_NAME)
        return (morsel.value or "").strip() if morsel else ""
    except Exception:
        return ""


def _is_cookie_secure(px):
    try:
        fn = getattr(getattr(px, "qoder_settings", None), "cookie_secure", None)
        if callable(fn):
            return bool(fn(px.ACCOUNTS_DIR))
    except Exception:
        pass
    return False


def _cookie_header(token, max_age=7 * 86400, *, secure=False):
    sec = "; Secure" if secure else ""
    if not token:
        return "%s=; Path=/; HttpOnly; SameSite=Lax%s; Max-Age=0" % (COOKIE_NAME, sec)
    return "%s=%s; Path=/; HttpOnly; SameSite=Lax%s; Max-Age=%d" % (COOKIE_NAME, token, sec, max_age)


def web_out_dir(px):
    base = os.path.dirname(os.path.abspath(px.__file__))
    return os.path.join(base, "web", "out")


def has_built_webui(px):
    return os.path.isfile(os.path.join(web_out_dir(px), "index.html"))


def _guess_mime(filepath):
    ext = os.path.splitext(filepath)[1].lower()
    if ext in _MIME_OVERRIDES:
        return _MIME_OVERRIDES[ext]
    mime, _ = mimetypes.guess_type(filepath)
    return mime or "application/octet-stream"


def should_serve_webui_get(px, handler, path):
    """Decide whether a GET path should be served from Next.js `web/out` before
    falling through to backend JSON/API routes.
    """
    if not has_built_webui(px):
        return False
    p = str(path or "/")
    if p.startswith("/api/") or p.startswith("/v1/") or p.startswith("/admin/") or p.startswith("/panel/"):
        return False
    if p.startswith("/_next/") or p.startswith("/favicon/") or p == "/favicon.ico":
        return True
    if p in ("/", "/dashboard", "/dashboard/", "/ui", "/ui/", "/login", "/login/",
             "/keys", "/keys/", "/stats", "/stats/", "/playground", "/playground/"):
        return True
    if p.endswith(".txt"):
        return True
    if p.startswith("/settings/") and p != "/settings/reveal":
        return True
    if p in ("/accounts/", "/tasks/", "/logs/", "/models/", "/settings/"):
        return True
    if p in ("/accounts", "/tasks", "/logs", "/models", "/settings"):
        accept = (handler.headers.get("Accept") or "").lower()
        has_token_hdr = bool((handler.headers.get("X-Panel-Token") or "").strip())
        if "text/html" in accept and not has_token_hdr:
            return True
    return False


def serve_static(px, handler, path):
    """Serve static assets and exported Next.js pages from `web/out`.

    Returns True if handled, False to let qoder_proxy continue normal routing.
    """
    out_dir = web_out_dir(px)
    root_real = os.path.realpath(out_dir)
    if not os.path.isfile(os.path.join(root_real, "index.html")):
        return False

    clean = urllib.parse.unquote(path or "/")
    if "\x00" in clean:
        handler._error(400, "invalid path", "invalid_request_error")
        return True

    rel = clean.lstrip("/")
    candidates = []
    if not rel or rel in ("ui", "ui/"):
        candidates.append("index.html")
    else:
        candidates.append(rel)
        if rel.endswith("/"):
            candidates.append(rel + "index.html")
        else:
            candidates.append(rel + "/index.html")
            candidates.append(rel + ".html")

    target = None
    for cand in candidates:
        full = os.path.realpath(os.path.join(root_real, cand))
        if not (full == root_real or full.startswith(root_real + os.sep)):
            handler._error(403, "forbidden", "permission_error")
            return True
        if os.path.isfile(full):
            target = full
            break

    if not target:
        return False

    try:
        with open(target, "rb") as fh:
            body = fh.read()
    except OSError:
        return False

    mime = _guess_mime(target)
    handler.send_response(200)
    handler.send_header("Content-Type", mime)
    handler.send_header("Content-Length", str(len(body)))
    handler.send_header("X-Content-Type-Options", "nosniff")
    handler.send_header("X-Frame-Options", "DENY")
    if "/_next/static/" in clean:
        handler.send_header("Cache-Control", "public, max-age=31536000, immutable")
    elif target.endswith(".html"):
        handler.send_header("Cache-Control", "no-store")
    else:
        handler.send_header("Cache-Control", "public, max-age=3600")
    handler.end_headers()
    handler.wfile.write(body)
    return True


# ---------------------------------------------------------------------------
# HTTP Request / Response Primitives
# ---------------------------------------------------------------------------

class BadRequestBody(ValueError):
    """Raised when an HTTP request body has invalid Content-Length, oversized payload, or malformed JSON."""

    def __init__(self, message, status=400, close_connection=False):
        super().__init__(message)
        self.status = int(status or 400)
        self.close_connection = bool(close_connection)


def _header_ci(handler, name):
    hdrs = getattr(handler, "headers", None)
    if not hdrs:
        return None
    val = hdrs.get(name)
    if val is not None:
        return val
    target = name.lower()
    try:
        for k, v in hdrs.items():
            if str(k).lower() == target:
                return v
    except Exception:
        pass
    return None


def _close_handler_conn(handler):
    if hasattr(handler, "close_connection"):
        handler.close_connection = True


def _has_proxy_forward_headers(handler):
    hdrs = getattr(handler, "headers", None)
    if not hdrs:
        return False
    if isinstance(hdrs, dict):
        low = {str(k).lower() for k in hdrs.keys()}
        return any(name.lower() in low for name in _PROXY_FORWARD_HEADERS)
    return any(name in hdrs for name in _PROXY_FORWARD_HEADERS)


def _is_direct_loopback(handler):
    """True only for direct loopback clients with no reverse-proxy forwarding headers."""
    try:
        if not handler._client_is_loopback():
            return False
    except Exception:
        return False
    return not _has_proxy_forward_headers(handler)


def _read_chunked_bytes(handler, max_bytes):
    """Decode a Transfer-Encoding: chunked request body with a hard byte cap."""
    chunks = []
    total = 0
    empty_lines = 0
    while True:
        line = handler.rfile.readline(65536)
        if not line:
            _close_handler_conn(handler)
            raise BadRequestBody("incomplete chunked request body", status=400, close_connection=True)
        size_field = line.split(b";", 1)[0].strip()
        if not size_field:
            empty_lines += 1
            if empty_lines > 8:
                _close_handler_conn(handler)
                raise BadRequestBody("too many empty lines in chunked body", status=400, close_connection=True)
            continue
        empty_lines = 0
        if not re.fullmatch(rb"[0-9A-Fa-f]{1,16}", size_field):
            _close_handler_conn(handler)
            raise BadRequestBody("invalid chunked transfer size", status=400, close_connection=True)
        size = int(size_field, 16)
        if size == 0:
            trailer_lines = 0
            trailer_bytes = 0
            while True:
                trailer = handler.rfile.readline(65536)
                if not trailer:
                    _close_handler_conn(handler)
                    raise BadRequestBody("incomplete chunked trailers", status=400, close_connection=True)
                if trailer in (b"\r\n", b"\n"):
                    break
                trailer_lines += 1
                trailer_bytes += len(trailer)
                if trailer_lines > 64 or trailer_bytes > 65536:
                    _close_handler_conn(handler)
                    raise BadRequestBody("chunked trailers too large", status=400, close_connection=True)
            break
        total += size
        if total > max_bytes:
            _close_handler_conn(handler)
            raise BadRequestBody("request body too large", status=413, close_connection=True)
        remaining = size
        while remaining > 0:
            data = handler.rfile.read(min(remaining, 65536))
            if not data:
                _close_handler_conn(handler)
                raise BadRequestBody("truncated chunked request body", status=400, close_connection=True)
            chunks.append(data)
            remaining -= len(data)
        term = handler.rfile.readline(64)
        if term not in (b"\r\n", b"\n"):
            _close_handler_conn(handler)
            raise BadRequestBody("invalid chunk terminator", status=400, close_connection=True)
    return b"".join(chunks)


def _read_json_body(handler, allow_empty=True, expect_dict=True):
    te = str(_header_ci(handler, "Transfer-Encoding") or "").lower()
    if "chunked" in te:
        raw = _read_chunked_bytes(handler, 10 * 1024 * 1024)
        handler._body_consumed = True
    else:
        raw_len = _header_ci(handler, "Content-Length")
        if raw_len is None or str(raw_len).strip() == "":
            length = 0
        else:
            try:
                length = int(str(raw_len).strip())
            except ValueError:
                _close_handler_conn(handler)
                raise BadRequestBody("invalid Content-Length header", status=400, close_connection=True)
        if length < 0:
            _close_handler_conn(handler)
            raise BadRequestBody("negative Content-Length header", status=400, close_connection=True)
        if length > 10 * 1024 * 1024:
            _close_handler_conn(handler)
            raise BadRequestBody("request body too large", status=413, close_connection=True)
        if length == 0:
            handler._body_consumed = True
            return {} if allow_empty else None
        raw = handler.rfile.read(length)
        handler._body_consumed = True
        if len(raw) < length:
            _close_handler_conn(handler)
            raise BadRequestBody("incomplete request body", status=400, close_connection=True)
    if not raw.strip():
        return {} if allow_empty else None
    try:
        parsed = json.loads(raw.decode("utf-8", "replace"))
    except ValueError as exc:
        raise BadRequestBody("invalid JSON body: %s" % exc)
    if expect_dict and not isinstance(parsed, dict):
        raise BadRequestBody("JSON body must be an object")
    return parsed


def _has_unread_request_body(handler):
    """True when a mutating HTTP/1.1 request still has unconsumed body bytes on rfile."""
    if getattr(handler, "_body_consumed", False):
        return False
    cmd = str(getattr(handler, "command", "") or "").upper()
    if cmd not in ("POST", "PUT", "PATCH", "DELETE"):
        return False
    te = str(_header_ci(handler, "Transfer-Encoding") or "").lower()
    if "chunked" in te:
        return True
    raw_len = str(_header_ci(handler, "Content-Length") or "").strip()
    if not raw_len:
        return False
    try:
        return int(raw_len) > 0
    except ValueError:
        return True


def _detail_error(handler, code, msg, close_connection=False, extra_headers=None):
    extra = {"Cache-Control": "no-store"}
    if extra_headers:
        for _k, _v in extra_headers.items():
            extra[str(_k)] = str(_v)
    should_close = bool(close_connection) or _has_unread_request_body(handler)
    if should_close:
        drain = getattr(handler, "_drain_small_unread_body", None)
        if callable(drain):
            try:
                drain()
            except Exception:
                pass
        if hasattr(handler, "close_connection"):
            handler.close_connection = True
        extra["Connection"] = "close"
    handler._json(code, {"detail": msg, "error": {"message": msg, "code": code}},
                  extra_headers=extra)
    if should_close:
        try:
            wfile = getattr(handler, "wfile", None)
            if wfile is not None:
                wfile.flush()
            conn = getattr(handler, "connection", None)
            if conn is not None and hasattr(conn, "shutdown"):
                conn.shutdown(socket.SHUT_WR)
        except Exception:
            pass


def _parse_multipart_files(handler):
    """Parse multipart/form-data uploaded files using Python stdlib only.

    Returns list of (filename, bytes_payload).
    """
    max_upload = 20 * 1024 * 1024
    ctype = str(_header_ci(handler, "Content-Type") or "")
    te = str(_header_ci(handler, "Transfer-Encoding") or "").lower()
    if "chunked" in te:
        raw = _read_chunked_bytes(handler, max_upload)
        handler._body_consumed = True
        if not raw:
            return []
    else:
        raw_len = _header_ci(handler, "Content-Length")
        try:
            length = int(str(raw_len).strip()) if raw_len is not None and str(raw_len).strip() else 0
        except ValueError:
            _close_handler_conn(handler)
            raise BadRequestBody("invalid Content-Length header", status=400, close_connection=True)
        if length < 0:
            _close_handler_conn(handler)
            raise BadRequestBody("negative Content-Length header", status=400, close_connection=True)
        if length > max_upload:
            _close_handler_conn(handler)
            raise BadRequestBody("上传文件过大（上限 20MB）", status=413, close_connection=True)
        if length == 0:
            handler._body_consumed = True
            return []
        raw = handler.rfile.read(length)
        handler._body_consumed = True
        if len(raw) < length:
            _close_handler_conn(handler)
            raise BadRequestBody("incomplete request body", status=400, close_connection=True)
    if "multipart/form-data" in ctype.lower():
        header_bytes = ("Content-Type: %s\r\nMIME-Version: 1.0\r\n\r\n" % ctype).encode("utf-8", "replace")
        msg = email.parser.BytesParser(policy=email.policy.default).parsebytes(header_bytes + raw)
        files = []
        if msg.is_multipart():
            for part in msg.iter_parts():
                fname = part.get_filename()
                if fname:
                    payload = part.get_payload(decode=True)
                    if payload is not None:
                        files.append((fname, payload))
        return files
    if raw.strip():
        return [("upload.json", raw)]
    return []


# ---------------------------------------------------------------------------
# Domain Module Imports & Backward-Compatible Symbol Re-Exports
# ---------------------------------------------------------------------------

import qoder_wb_accounts as _wb_accounts    # noqa: E402
import qoder_wb_admin as _wb_admin          # noqa: E402
import qoder_wb_telemetry as _wb_telemetry  # noqa: E402

# Telemetry, usage cache, catalog, stats, logs & playground re-exports
RealtimeTracker = _wb_telemetry.RealtimeTracker
TRACKER = _wb_telemetry.TRACKER
track_inflight = _wb_telemetry.track_inflight
_USAGE_CACHE_LOCK = _wb_telemetry._USAGE_CACHE_LOCK
_USAGE_BUILD_LOCK = _wb_telemetry._USAGE_BUILD_LOCK
_USAGE_CACHE = _wb_telemetry._USAGE_CACHE
_estimate_row_cost_usd = _wb_telemetry._estimate_row_cost_usd
_model_display_map = _wb_telemetry._model_display_map
_resolve_model_display = _wb_telemetry._resolve_model_display
_count_attempt_switches = _wb_telemetry._count_attempt_switches
_parse_usage_row = _wb_telemetry._parse_usage_row
_usage_archive_files = _wb_telemetry._usage_archive_files
_parse_jsonl_range = _wb_telemetry._parse_jsonl_range
_load_usage_rows = _wb_telemetry._load_usage_rows
_account_usage_counts = _wb_telemetry._account_usage_counts
_infer_series = _wb_telemetry._infer_series
_build_model_catalog = _wb_telemetry._build_model_catalog
_HEATMAP_LOCK = _wb_telemetry._HEATMAP_LOCK
_HEATMAP_CACHE = _wb_telemetry._HEATMAP_CACHE
_cached_official_daily_credits = _wb_telemetry._cached_official_daily_credits
_date_window = _wb_telemetry._date_window
_filter_rows = _wb_telemetry._filter_rows
_key_name_lookup = _wb_telemetry._key_name_lookup
_account_label_lookup = _wb_telemetry._account_label_lookup
_build_stats_summary = _wb_telemetry._build_stats_summary
_build_stats_daily = _wb_telemetry._build_stats_daily
_build_stats_hourly = _wb_telemetry._build_stats_hourly
_build_credits_flow = _wb_telemetry._build_credits_flow
_build_breakdown = _wb_telemetry._build_breakdown
_build_by_account = _wb_telemetry._build_by_account
_build_by_account_model = _wb_telemetry._build_by_account_model
_build_logs_page = _wb_telemetry._build_logs_page
_handle_playground_chat = _wb_telemetry._handle_playground_chat

# Accounts, credits, checkin & scheduler re-exports
_ACCOUNT_ORDER_LOCK = _wb_accounts._ACCOUNT_ORDER_LOCK
_OAUTH_TARGETS_LOCK = _wb_accounts._OAUTH_TARGETS_LOCK
_OAUTH_TARGETS = _wb_accounts._OAUTH_TARGETS
_ACKED_RISKS_LOCK = _wb_accounts._ACKED_RISKS_LOCK
_ACKED_RISKS = _wb_accounts._ACKED_RISKS
_SESSION_DEAD_MARKERS = _wb_accounts._SESSION_DEAD_MARKERS
_account_order_path = _wb_accounts._account_order_path
_load_account_order = _wb_accounts._load_account_order
_save_account_order = _wb_accounts._save_account_order
_extract_composition = _wb_accounts._extract_composition
_split_credits = _wb_accounts._split_credits
_extract_expiries = _wb_accounts._extract_expiries
_checkin_accounts_mod = _wb_accounts._checkin_accounts_mod
_lookup_checkin_ts = _wb_accounts._lookup_checkin_ts
_account_checkin_today_map = _wb_accounts._account_checkin_today_map
_account_is_session_dead = _wb_accounts._account_is_session_dead
_account_ready_readonly = _wb_accounts._account_ready_readonly
_clear_account_runtime_penalties = _wb_accounts._clear_account_runtime_penalties
_map_account = _wb_accounts._map_account
_pool_counts_for = _wb_accounts._pool_counts_for
_format_scheduler_status = _wb_accounts._format_scheduler_status

# Admin, API keys, pricing, changelog, webhooks & updater re-exports
_WEBHOOK_TEST_RATE_LOCK = _wb_admin._WEBHOOK_TEST_RATE_LOCK
_WEBHOOK_TEST_RATE_HITS = _wb_admin._WEBHOOK_TEST_RATE_HITS
_WEBHOOK_TEST_MAX_PER_MIN = _wb_admin._WEBHOOK_TEST_MAX_PER_MIN
_UPDATE_CACHE_LOCK = _wb_admin._UPDATE_CACHE_LOCK
_UPDATE_CACHE = _wb_admin._UPDATE_CACHE
_UPDATE_JOB_LOCK = _wb_admin._UPDATE_JOB_LOCK
_UPDATE_JOB = _wb_admin._UPDATE_JOB
_key_usage_map = _wb_admin._key_usage_map
_sanitize_key_models = _wb_admin._sanitize_key_models
_known_key_model_names = _wb_admin._known_key_model_names
_mask_key_prefix = _wb_admin._mask_key_prefix
_map_key_entry = _wb_admin._map_key_entry
_find_key_entry = _wb_admin._find_key_entry
_parse_changelog = _wb_admin._parse_changelog
_build_pricing_info = _wb_admin._build_pricing_info
_update_status_file = _wb_admin._update_status_file
_update_detect_mode = _wb_admin._update_detect_mode
_update_blocked_reasons = _wb_admin._update_blocked_reasons
_format_update_logs = _wb_admin._format_update_logs
_sync_installer_exit = _wb_admin._sync_installer_exit
_build_update_status_payload = _wb_admin._build_update_status_payload
_append_update_log = _wb_admin._append_update_log
_run_system_update_job = _wb_admin._run_system_update_job


# ---------------------------------------------------------------------------
# Declarative /api/* Route Tables & Dispatcher
# ---------------------------------------------------------------------------

_PUBLIC_EXACT_ROUTES = dict(_wb_admin.PUBLIC_EXACT_ROUTES)

_AUTH_EXACT_ROUTES = {}
for _mod in (_wb_admin, _wb_accounts, _wb_telemetry):
    for _route_key, _route_fn in _mod.EXACT_ROUTES.items():
        if _route_key in _AUTH_EXACT_ROUTES:
            raise RuntimeError("duplicate WebUI API route registration: %r" % (_route_key,))
        _AUTH_EXACT_ROUTES[_route_key] = _route_fn

_AUTH_REGEX_ROUTES = tuple(_wb_admin.REGEX_ROUTES) + tuple(_wb_accounts.REGEX_ROUTES) + tuple(_wb_telemetry.REGEX_ROUTES)


def _dispatch_routes(wb, px, handler, method, path, query, exact_routes, regex_routes):
    fn = exact_routes.get((method, path)) or exact_routes.get(("*", path))
    if fn is not None:
        if fn(wb, px, handler, method, path, query):
            return True
    for pattern, rfn in regex_routes:
        m = pattern.match(path)
        if m is not None and rfn(wb, px, handler, method, path, query, m):
            return True
    return False


def handle_api(px, handler, method, path, query):
    """Handle all `/api/*` requests for the Next.js WebUI.

    Returns True if handled, False otherwise.
    """
    if not path.startswith("/api/"):
        return False
    # Defense-in-depth CSRF check on browser-originated mutating requests:
    # reject cross-site Sec-Fetch-Site or mismatched Origin vs Host.
    if method in ("POST", "PUT", "PATCH", "DELETE"):
        _hdrs = getattr(handler, "headers", None)
        _checker = getattr(px, "_same_origin_request_ok", None)
        if callable(_checker) and not _checker(_hdrs):
            _detail_error(handler, 403, "跨站请求已被拦截（CSRF 保护）", close_connection=True)
            return True
    try:
        return _handle_api_inner(px, handler, method, path, query)
    except BadRequestBody as exc:
        _detail_error(handler, exc.status, str(exc), close_connection=exc.close_connection)
        return True


def _handle_api_inner(px, handler, method, path, query):
    wb = sys.modules[__name__]
    # 1. Public Auth endpoints
    if _dispatch_routes(wb, px, handler, method, path, query, _PUBLIC_EXACT_ROUTES, ()):
        return True

    # 2. All other /api/* require panel session
    if not handler._panel_ok():
        _detail_error(handler, 401, "panel password required",
                      close_connection=(method in ("POST", "PUT", "PATCH", "DELETE")))
        return True

    # 3. Authenticated domain routes (exact table first, then ordered regex table)
    if _dispatch_routes(wb, px, handler, method, path, query, _AUTH_EXACT_ROUTES, _AUTH_REGEX_ROUTES):
        return True

    _detail_error(handler, 404, "unsupported api endpoint: %s" % path,
                  close_connection=(method in ("POST", "PUT", "PATCH", "DELETE")))
    return True
