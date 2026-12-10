"""Gateway HTTP security, SSRF/DNS validation, CORS/CSRF, login rate limiting,
model gates, auto-realm detection & prefix session affinity helpers.

Extracted from ``qoder_proxy.py`` to isolate request-boundary security and
routing policy from the HTTP server core.  Mutable runtime configuration is
read through :func:`qoder_runtime.get_runtime` so runtime updates and test
monkeypatches propagate seamlessly.

Zero external dependencies (Python standard library only).
"""

import fnmatch
import hashlib
import ipaddress
import json
import os
import socket
import threading
import time
import urllib.parse
import uuid
from urllib.parse import urlparse

import qoder_accounts
import qoder_anthropic
import qoder_catalog
import qoder_net_policy
import qoder_session_cache
import qoder_settings
from qoder_runtime import get_runtime


# ---------------------------------------------------------------------------
# Model Ban & Per-Key Allowlist Gates
# ---------------------------------------------------------------------------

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


def _model_names_for_gate(model, realm=None, *, include_raw_on_resolve=True, rt=None):
    """Expand a requested model string to canonical catalog names (no network I/O)."""
    r = get_runtime(rt)
    raw = str(model or "").strip()
    if not raw:
        return []
    try:
        key = r.resolve_model_key(raw, realm=realm)
    except Exception:
        key = ""
    is_known = bool(
        key
        and (
            qoder_catalog.is_known_upstream_key(key, realm)
            or qoder_catalog.is_known_upstream_key(key)
        )
    )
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
            meta = r.catalog_meta_for(key, realm=realm)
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


def is_model_banned(model, realm=None, rt=None):
    """True when *model* matches any global ``banned_models`` fnmatch pattern."""
    r = get_runtime(rt)
    name = str(model or "").strip().lower()
    if not name:
        return False
    try:
        patterns = qoder_settings.banned_models(r.ACCOUNTS_DIR)
    except Exception:
        return False
    if not patterns:
        return False
    cands = _model_names_for_gate(model, realm=realm, rt=r)
    return any(fnmatch.fnmatchcase(c.lower(), p) for c in cands for p in patterns)


def banned_model_message(model):
    """Local rejection message for globally banned models."""
    return (
        "模型 %s 已被本机网关封禁（settings 的 banned_models 配置）。"
        "如需使用，请在设置页或 settings.json 里调整 banned_models。" % model
    )


def key_model_message(entry, model):
    """Local rejection message for per-key model allowlist violations."""
    name = (entry or {}).get("name") or "未命名"
    allowed = "、".join((entry or {}).get("models") or []) or "-"
    asked = str(model or "").strip() or "(未指定模型)"
    return (
        "API Key「%s」的模型限制不允许 %s。该 Key 目前允许：%s。"
        "请在设置页修改该 Key 的模型限制，或改用允许该模型的 Key。"
        % (name, asked, allowed)
    )


# ---------------------------------------------------------------------------
# DNS Resolution Timeout & SSRF Public HTTP URL Validation
# ---------------------------------------------------------------------------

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
_DNS_PUBLIC_CACHE_TTL = 60.0
_DNS_INFLIGHT = {}        # (host, port, resolver_id) -> {"event": Event, "infos": None, "err": None}
_DNS_INFLIGHT_LOCK = threading.Lock()
_DNS_RESOLVE_TIMEOUT_LOCAL = threading.local()


class _dns_resolve_timeout:
    """Thread-local DNS resolution timeout override for multi-host failover."""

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


def _invalidate_dns_public_cache(host_origin, rt=None):
    """Evict cached public-DNS verification for *host_origin* after a host failure."""
    r = get_runtime(rt)
    parsed = urllib.parse.urlsplit(str(host_origin or ""))
    host = (parsed.hostname or "").strip().strip("[]").lower()
    if not host:
        return
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    with r._DNS_PUBLIC_CACHE_LOCK:
        r._DNS_PUBLIC_CACHE.pop((host, port), None)


def _resolve_host_addrs(host, port, timeout=None):
    """Resolve host addresses with optional deduplicated daemon-thread timeout."""
    eff_timeout = (
        getattr(_DNS_RESOLVE_TIMEOUT_LOCAL, "timeout", None) if timeout is None else timeout
    )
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


def validate_public_http_url(url, allow_local=False, rt=None):
    """SSRF guard: allow only http/https URLs resolving outside private/reserved ranges."""
    r = get_runtime(rt)
    parsed = urllib.parse.urlsplit(str(url or ""))
    if parsed.scheme not in ("http", "https"):
        raise ValueError("only http/https URLs are allowed")
    host = (parsed.hostname or "").strip().strip("[]").lower()
    if not host:
        raise ValueError("URL host is required")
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
        if qoder_net_policy.host_boundary_violation(literal, allow_local):
            raise ValueError(
                "requests to private/reserved address %s are not allowed" % literal
            )
        return url
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    use_cache = (
        not allow_local
        and host in _OFFICIAL_QODER_HOSTS
        and socket.getaddrinfo is _ORIG_GETADDRINFO
    )
    if use_cache:
        with r._DNS_PUBLIC_CACHE_LOCK:
            exp_ts = r._DNS_PUBLIC_CACHE.get((host, port), 0.0)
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
    if addrs and all(qoder_net_policy.is_fake_ip(ip) for ip in addrs):
        if use_cache:
            with r._DNS_PUBLIC_CACHE_LOCK:
                r._DNS_PUBLIC_CACHE[(host, port)] = time.monotonic() + _DNS_PUBLIC_CACHE_TTL
        return url
    for ip in addrs:
        if qoder_net_policy.host_boundary_violation(ip, allow_local):
            raise ValueError("requests to private/reserved address %s are not allowed" % ip)
    if use_cache and addrs:
        with r._DNS_PUBLIC_CACHE_LOCK:
            r._DNS_PUBLIC_CACHE[(host, port)] = time.monotonic() + _DNS_PUBLIC_CACHE_TTL
    return url


# ---------------------------------------------------------------------------
# Auto-Realm Detection & Account-Pool Fallback
# ---------------------------------------------------------------------------

def exclusive_realm(model_id, rt=None):
    """Return ``"intl"`` / ``"cn"`` when only that exit serves *model_id*, else ``""``."""
    if not model_id:
        return ""
    r = get_runtime(rt)
    m = str(model_id).lower()
    resolved = qoder_catalog.resolve_upstream_key(model_id).lower()
    for cand in (resolved, m):
        if cand in r.INTL_EXCLUSIVE or cand.startswith(r.INTL_EXCLUSIVE_PREFIXES):
            return "intl"
        if cand in r.CN_EXCLUSIVE or cand.startswith(r.CN_EXCLUSIVE_PREFIXES):
            return "cn"
    return ""


def detect_model_realm(model_id, rt=None):
    """Map *model_id* to its target realm purely from catalog/exclusivity data."""
    r = get_runtime(rt)
    owner = r.exclusive_realm(model_id)
    if owner:
        return owner
    if not model_id:
        return r.CURRENT_REALM
    if r.AUTO_REALM_ENABLED:
        realm, reason = qoder_catalog.auto_realm_for_model(model_id, r.CURRENT_REALM)
        if realm:
            r.log(
                "auto realm switch: %s (model=%r, current=%s -> %s)"
                % (reason, model_id, r.CURRENT_REALM, realm),
                tag="realm",
            )
            return realm
    return r.CURRENT_REALM


def auto_realm_reason(model, realm, rt=None):
    """Deterministic explanation (``model_missing`` vs ``no_account``) for auto-realm switch."""
    r = get_runtime(rt)
    try:
        hint, _why = qoder_catalog.auto_realm_for_model(model, r.CURRENT_REALM)
        if hint == realm:
            return "model_missing"
    except Exception:
        pass
    return "no_account"


def fallback_realm_by_accounts(realm, model, rt=None):
    """Fallback to the opposite realm when the active realm has zero ready accounts."""
    r = get_runtime(rt)
    if not r.AUTO_REALM_ENABLED or r.POOL is None:
        return realm
    if realm != r.CURRENT_REALM:
        return realm
    try:
        if r.POOL.count_ready(realm, model=model or None) > 0:
            return realm
        other = "intl" if realm == "cn" else "cn"
        if r.POOL.count_ready(other, model=model or None) > 0:
            r.log(
                "auto realm switch (no ready account): realm %s has no usable "
                "account for %r -> %s" % (realm, model or "?", other),
                tag="realm",
            )
            return other
    except Exception as exc:
        r.log("auto realm fallback skipped: %s" % exc, level="WARN")
    return realm


# ---------------------------------------------------------------------------
# CORS, Same-Origin CSRF & Login Rate Limiting
# ---------------------------------------------------------------------------

CORS_PATH_PREFIXES = ("/v1", "/chat", "/completions", "/models", "/responses")
MANAGEMENT_PATH_PREFIXES = (
    "/v1/usage",
    "/usage",
    "/accounts",
    "/settings",
    "/tasks",
    "/scheduler",
    "/panel",
    "/logs",
    "/v1/models/refresh",
    "/models/refresh",
)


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
    return qoder_net_policy.is_loopback_host(host)


def cors_allowed_origin(path, origin=""):
    """Resolve Access-Control-Allow-Origin fail-closed against untrusted web origins."""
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
    """Defense-in-depth CSRF check for cookie-authenticated mutations."""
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
        h_port = h_parsed.port or (443 if h_parsed.scheme == "https" else 80)
    except ValueError:
        return False
    if o_port != h_port:
        return False
    if o_host == h_host:
        return True
    return qoder_net_policy.is_loopback_host(o_host) and qoder_net_policy.is_loopback_host(h_host)


def _prune_login_attempts(now=None, window=60, rt=None):
    """Drop stale per-IP login failure entries. Caller must hold ``_login_lock``."""
    r = get_runtime(rt)
    now = now or time.time()
    attempts = r._login_attempts
    for ip in list(attempts.keys()):
        recent = [t for t in attempts[ip] if now - t < window]
        if recent:
            attempts[ip] = recent
        else:
            del attempts[ip]


def _reserve_login_slot(client_ip, now=None, limit=5, window=60, rt=None):
    """Atomically check rate limit AND reserve an in-flight PBKDF2 verification slot."""
    r = get_runtime(rt)
    now = time.time() if now is None else now
    with r._login_lock:
        _prune_login_attempts(now, window=window, rt=r)
        failed = r._login_attempts.get(client_ip, [])
        in_flight = r._login_in_flight.get(client_ip, 0)
        if len(failed) + in_flight >= limit:
            wait_sec = max(1, int(window - (now - failed[0]))) if failed else 1
            return False, wait_sec
        if sum(r._login_in_flight.values()) >= r._LOGIN_GLOBAL_MAX_IN_FLIGHT:
            return False, 1
        r._login_in_flight[client_ip] = in_flight + 1
        return True, 0


def _finish_login_slot(client_ip, succeeded, attempted_at=None, *, record_failure=True, rt=None):
    """Release a reserved login verification slot and record failure if needed."""
    r = get_runtime(rt)
    with r._login_lock:
        cur = r._login_in_flight.get(client_ip, 0)
        if cur <= 1:
            r._login_in_flight.pop(client_ip, None)
        else:
            r._login_in_flight[client_ip] = cur - 1
        if succeeded:
            r._login_attempts.pop(client_ip, None)
        elif record_failure:
            ts = time.time() if attempted_at is None else attempted_at
            r._login_attempts.setdefault(client_ip, []).append(ts)


# ---------------------------------------------------------------------------
# Prefix Session Cache, Affinity Keys & Privacy-Safe Prompt Fingerprinting
# ---------------------------------------------------------------------------

def prefix_session_cache(rt=None):
    """Select an opt-in memory/Redis session map; ``off`` returns ``None``."""
    r = get_runtime(rt)
    url = (os.environ.get("QD_SESSION_REDIS_URL") or "").strip()
    mode = (os.environ.get("QD_SESSION_CACHE") or ("redis" if url else "off")).strip().lower()
    if mode == "off":
        return None
    if mode not in ("memory", "redis"):
        raise ValueError("QD_SESSION_CACHE must be off, memory or redis")
    ttl = os.environ.get("QD_SESSION_CACHE_TTL") or os.environ.get("QD_SESSION_REDIS_TTL") or 3600
    timeout = os.environ.get("QD_SESSION_REDIS_TIMEOUT") or 0.4
    max_entries = os.environ.get("QD_SESSION_CACHE_MAX_ENTRIES") or 4096
    config = (mode, url, ttl, timeout, max_entries)
    if r._PREFIX_SESSION_CACHE is not None and config == r._PREFIX_SESSION_CACHE_CONFIG:
        return r._PREFIX_SESSION_CACHE
    with r._PREFIX_SESSION_CACHE_LOCK:
        if r._PREFIX_SESSION_CACHE is None or config != r._PREFIX_SESSION_CACHE_CONFIG:
            secret = qoder_settings.panel_session_secret(r.ACCOUNTS_DIR)
            if mode == "memory":
                cache = qoder_session_cache.MemorySessionCache(
                    ttl=ttl, max_entries=max_entries, hash_secret=secret
                )
            else:
                cache = qoder_session_cache.PrefixSessionCache(
                    url, ttl=ttl, timeout=timeout, hash_secret=secret
                )
            r._PREFIX_SESSION_CACHE = cache
            r._PREFIX_SESSION_CACHE_CONFIG = config
    return r._PREFIX_SESSION_CACHE


def assign_prefix_session(
    body,
    account,
    model_key,
    client_session_key=None,
    usage_ctx=None,
    fallback_session_id=None,
    rt=None,
):
    """Choose a cache-affine session ID scoped within the selected upstream account."""
    r = get_runtime(rt)
    pinned_ka = str((usage_ctx or {}).get("_keepalive_session_id") or "").strip()
    if pinned_ka:
        body["session_id"] = pinned_ka
        if usage_ctx is not None:
            usage_ctx["session_affinity"] = "keepalive-pinned"
            usage_ctx["upstream_session_id"] = pinned_ka
        return
    body["session_id"] = fallback_session_id or str(uuid.uuid4())
    if usage_ctx is not None:
        usage_ctx["session_affinity"] = "random"
    try:
        cache = r.prefix_session_cache()
        if cache is not None:
            matched = cache.resolve(
                body.get("messages"),
                account.uid,
                account.realm,
                model_key,
                client_session_key=client_session_key,
                tenant_scope=(usage_ctx or {}).get("tenant_scope", ""),
                context={
                    "tools": body.get("tools"),
                    "parameters": body.get("parameters"),
                    "agent_id": body.get("agent_id"),
                },
            )
            if matched:
                body["session_id"] = matched
                if usage_ctx is not None:
                    usage_ctx["session_affinity"] = cache.backend + "-prefix"
    except Exception as exc:
        r.log(
            "prefix session cache unavailable (%s); random session used" % type(exc).__name__,
            level="WARN",
            tag="chat",
        )
    if usage_ctx is not None:
        usage_ctx["upstream_session_id"] = body["session_id"]


def derive_affinity_key(messages, rt=None):
    """Derive a stable affinity key from a conversation's first user turn."""
    r = get_runtime(rt)
    if not r.AFFINITY_BY_PREFIX:
        return None
    try:
        msgs = messages or []
        if not msgs:
            return None
        if r.AFFINITY_MAX_MSGS > 0 and len(msgs) > r.AFFINITY_MAX_MSGS:
            if r.AFFINITY_DEBUG:
                r.log(
                    "affinity: skip %d msgs (> %d), letting the pool rotate"
                    % (len(msgs), r.AFFINITY_MAX_MSGS)
                )
            return None
        head = [m for m in msgs if isinstance(m, dict) and str(m.get("role")) == "user"][:1]
        if not head:
            head = msgs[:1]
        blob = json.dumps(head, ensure_ascii=False, sort_keys=True).encode("utf-8")
        return "pfx-" + hashlib.sha256(blob).hexdigest()[:16]
    except Exception:
        return None


def _anthropic_sys_src(payload):
    """Classify system-prompt origin on Anthropic requests (issue #55)."""
    has_top = bool(str((payload or {}).get("system") or "").strip())
    n_msg = qoder_anthropic.count_msg_system(payload)
    mode = qoder_anthropic.msg_system_mode()
    if mode == "merge" and n_msg:
        return "top+msg" if has_top else "msg"
    if mode == "inline" and n_msg:
        return "top+inline" if has_top else "inline"
    return "top" if has_top else "none"


def prompt_fingerprint(messages, sys_src=None, n_msg_system=None):
    """Privacy-safe hash fingerprint of outgoing prompt stability (zero text stored)."""
    try:
        def h(obj):
            blob = json.dumps(obj, ensure_ascii=False, sort_keys=True).encode("utf-8")
            return hashlib.sha256(blob).hexdigest()[:12]

        msgs = messages or []
        out = {"msgs_sha": h(msgs), "n_msgs": len(msgs)}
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
