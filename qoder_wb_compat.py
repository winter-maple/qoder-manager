"""qoder2api WebUI API adapter.

Zero external dependencies (Python standard library only).
Translates `/api/*` endpoints expected by the Next.js static dashboard (`web/out`)
onto qoder2api's native runtime state, account pool, usage JSONL, pricing,
catalog, scheduler, tasks, agents, and settings — without fabricating data.
"""
import collections
import contextlib
import datetime
import email.parser
import email.policy
import email.utils
import http.cookies
import json
import math
import mimetypes
import os
import re
import secrets
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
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


# ---------------------------------------------------------------------------
# Realm & ID helpers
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


# ---------------------------------------------------------------------------
# Real-time concurrency & RPM tracker (in-memory sliding window)
# ---------------------------------------------------------------------------

class RealtimeTracker(object):
    """Tracks live in-flight requests, RPM, and 3-minute per-bucket curves."""

    WINDOW_SEC = 180
    STEP_SEC = 3

    def __init__(self):
        self._lock = threading.Lock()
        self._inflight = 0
        self._peak_conc = 0
        self._peak_rpm = 0
        self._req_times = collections.deque()  # epoch seconds of recent requests (up to 6m)
        # bucket_ts -> {"rpm": int, "conc": int}
        self._buckets = {}

    def _bucket_of(self, ts):
        return int(ts // self.STEP_SEC) * self.STEP_SEC

    def _prune_locked(self, now):
        cutoff = now - 360.0
        while self._req_times and self._req_times[0] < cutoff:
            self._req_times.popleft()
        b_cut = self._bucket_of(now) - self.WINDOW_SEC - self.STEP_SEC * 4
        stale = [k for k in self._buckets if k < b_cut]
        for k in stale:
            self._buckets.pop(k, None)

    @contextlib.contextmanager
    def track(self):
        now = time.time()
        with self._lock:
            self._inflight += 1
            cur = self._inflight
            if cur > self._peak_conc:
                self._peak_conc = cur
            self._req_times.append(now)
            b = self._bucket_of(now)
            slot = self._buckets.setdefault(b, {"rpm": 0, "conc": 0})
            slot["rpm"] += 1
            if cur > slot["conc"]:
                slot["conc"] = cur
            self._prune_locked(now)
            # Recompute 60s RPM peak
            cut60 = now - 60.0
            r60 = sum(1 for t in self._req_times if t >= cut60)
            if r60 > self._peak_rpm:
                self._peak_rpm = r60
        try:
            yield
        finally:
            now2 = time.time()
            with self._lock:
                self._inflight = max(0, self._inflight - 1)
                b2 = self._bucket_of(now2)
                slot2 = self._buckets.setdefault(b2, {"rpm": 0, "conc": 0})
                if self._inflight > slot2["conc"]:
                    slot2["conc"] = self._inflight

    def snapshot(self, days=1, rows=None, pool_info=None):
        now = time.time()
        step = self.STEP_SEC
        window = self.WINDOW_SEC
        end_b = self._bucket_of(now)
        count = window // step
        start_b = end_b - (count - 1) * step

        with self._lock:
            self._prune_locked(now)
            inflight = self._inflight
            live_peak_conc = self._peak_conc
            live_peak_rpm = self._peak_rpm
            buckets_copy = dict(self._buckets)
            req_times = list(self._req_times)

        cut60 = now - 60.0
        cut180 = now - 180.0
        cut300 = now - 300.0
        rpm_60 = sum(1 for t in req_times if t >= cut60)
        rpm_3m = round(sum(1 for t in req_times if t >= cut180) / 3.0)
        rpm_5m = round(sum(1 for t in req_times if t >= cut300) / 5.0)

        # Also incorporate persisted usage rows from the last `days` for accurate
        # historical peak RPM/concurrency and recent 3-minute curve across restarts.
        hist_samples = 0
        hist_peak_rpm = 0
        hist_peak_conc = 0
        row_buckets = {}
        if rows:
            since = now - max(1, int(days)) * 86400.0
            minute_counts = {}
            recent_cut = now - 300.0
            recent_ts_from_disk = []
            for r in rows:
                ts = r["ts"]
                if ts < since:
                    continue
                hist_samples += 1
                m_key = int(ts // 60)
                minute_counts[m_key] = minute_counts.get(m_key, 0) + 1
                if ts >= recent_cut:
                    recent_ts_from_disk.append(ts)
                if ts >= start_b:
                    b = self._bucket_of(ts)
                    row_buckets[b] = row_buckets.get(b, 0) + 1
            if minute_counts:
                hist_peak_rpm = max(minute_counts.values())
            # If process restarted recently and live deque has fewer entries than disk
            if recent_ts_from_disk and len(recent_ts_from_disk) > len(req_times):
                rpm_60 = max(rpm_60, sum(1 for t in recent_ts_from_disk if t >= cut60))
                rpm_3m = max(rpm_3m, round(sum(1 for t in recent_ts_from_disk if t >= cut180) / 3.0))
                rpm_5m = max(rpm_5m, round(sum(1 for t in recent_ts_from_disk if t >= cut300) / 5.0))
            if hist_peak_rpm > 0:
                hist_peak_conc = max(1, min(hist_peak_rpm, live_peak_conc or 1))

        series_rpm = []
        series_conc = []
        for i in range(count):
            b = start_b + i * step
            live_slot = buckets_copy.get(b)
            r_val = max(live_slot["rpm"] if live_slot else 0, row_buckets.get(b, 0))
            c_val = live_slot["conc"] if live_slot else (1 if row_buckets.get(b, 0) > 0 else 0)
            if b == end_b and inflight > c_val:
                c_val = inflight
            series_rpm.append(r_val)
            series_conc.append(c_val)

        out = {
            "available": True,
            "client_inflight": inflight,
            "inflight": inflight,
            "days": int(days),
            "updated_at": now,
            "rpm_60": rpm_60,
            "rpm_3m": rpm_3m,
            "rpm_5m": rpm_5m,
            "peaks": {
                "concurrency": max(live_peak_conc, hist_peak_conc, inflight),
                "rpm": max(live_peak_rpm, hist_peak_rpm, rpm_60),
                "samples": hist_samples,
            },
            "series": {
                "window": window,
                "step": step,
                "start": start_b,
                "end": end_b + step,
                "rpm": series_rpm,
                "concurrency": series_conc,
            },
        }
        if pool_info:
            out.update(pool_info)
        return out


TRACKER = RealtimeTracker()


def track_inflight():
    return TRACKER.track()


# ---------------------------------------------------------------------------
# Parsed usage.jsonl cache (fast O(1) hit when file unchanged)
# ---------------------------------------------------------------------------

_USAGE_CACHE_LOCK = threading.Lock()
_USAGE_BUILD_LOCK = threading.Lock()
_USAGE_CACHE = {
    "path": "", "mtime": 0.0, "size": -1, "offset": 0, "head_sig": b"",
    "next_id": 1, "realm": "", "overrides_sig": None,
    "archives_sig": (), "archive_rows": [], "live_rows": [],
    "rows": [], "acct_counts": None,
}
_WEBHOOK_TEST_RATE_LOCK = threading.Lock()
_WEBHOOK_TEST_RATE_HITS = {}
_WEBHOOK_TEST_MAX_PER_MIN = 8
_ACCOUNT_ORDER_LOCK = threading.Lock()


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

_OAUTH_TARGETS_LOCK = threading.Lock()
_OAUTH_TARGETS = {}  # state -> {"uid": str, "ts": float}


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


def _account_order_path(px):
    return os.path.join(px.ACCOUNTS_DIR, "account-order.json")


def _load_account_order(px):
    pool_uids = [a.uid for a in _pool_accounts(px)]
    saved = []
    try:
        p = _account_order_path(px)
        if os.path.isfile(p):
            with open(p, encoding="utf-8") as fh:
                data = json.load(fh)
            raw = data.get("order") if isinstance(data, dict) else (data if isinstance(data, list) else [])
            if isinstance(raw, list):
                saved = [str(x).strip() for x in raw if str(x or "").strip()]
    except Exception:
        saved = []
    if not saved:
        return pool_uids
    pool_set = set(pool_uids)
    out = []
    seen = set()
    for uid in saved:
        if uid in pool_set and uid not in seen:
            seen.add(uid)
            out.append(uid)
    for uid in pool_uids:
        if uid not in seen:
            seen.add(uid)
            out.append(uid)
    return out


def _save_account_order(px, raw_order):
    pool_uids = [a.uid for a in _pool_accounts(px)]
    pool_set = set(pool_uids)
    out = []
    seen = set()
    for x in (raw_order if isinstance(raw_order, list) else []):
        uid = str(x or "").strip()
        if uid and (not pool_set or uid in pool_set) and uid not in seen:
            seen.add(uid)
            out.append(uid)
    for uid in pool_uids:
        if uid not in seen:
            seen.add(uid)
            out.append(uid)
    with _ACCOUNT_ORDER_LOCK:
        tmp = None
        try:
            os.makedirs(px.ACCOUNTS_DIR, exist_ok=True)
            p = _account_order_path(px)
            fd, tmp = tempfile.mkstemp(prefix=".account-order-", suffix=".tmp",
                                       dir=px.ACCOUNTS_DIR)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump({"order": out}, fh, ensure_ascii=False, indent=2)
            os.replace(tmp, p)
            tmp = None
        except OSError:
            pass
        finally:
            if tmp:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
    return out


def _estimate_row_cost_usd(qoder_pricing, overrides, model, prompt_tokens, cached_tokens, completion_tokens):
    if not model:
        return None
    rates = qoder_pricing.price_for(model, overrides)
    if not rates:
        return None
    p_in, p_cached, p_out = rates
    fresh = max(0, prompt_tokens - cached_tokens)
    cost = (fresh * p_in + cached_tokens * p_cached + completion_tokens * p_out) / 1_000_000.0
    return round(cost, 6)


def _model_display_map(px):
    dmap = {}
    try:
        for r in ("cn", "intl"):
            for k, v in (px.qoder_catalog.display_names(r) or {}).items():
                if k and v:
                    dmap[str(k).lower()] = str(v)
    except Exception:
        pass
    try:
        # live_display_names() maps {display_name_lower: upstream_key};
        # invert direction and use setdefault so properly cased static names win.
        for disp_low, up_key in (px.qoder_catalog.live_display_names() or {}).items():
            if disp_low and up_key:
                dmap.setdefault(str(up_key).lower(), str(disp_low))
    except Exception:
        pass
    return dmap


def _resolve_model_display(name, dmap):
    s = str(name or "").strip()
    if not s:
        return ""
    return dmap.get(s.lower(), s)


def _count_attempt_switches(attempts):
    """Count real account transitions across attempt records (ignores same-account retries)."""
    switches = 0
    prev_uid = None
    for item in (attempts or []):
        if not isinstance(item, dict):
            continue
        cur_uid = str(item.get("uid") or "").strip()
        if cur_uid:
            if prev_uid is not None and cur_uid != prev_uid:
                switches += 1
            prev_uid = cur_uid
    return switches


def _parse_usage_row(raw, idx, cur_realm, qoder_pricing, overrides, display_map, px):
    if not isinstance(raw, dict):
        return None
    ts = raw.get("at") or raw.get("ts") or 0
    try:
        ts = float(ts)
    except (TypeError, ValueError):
        ts = 0.0
    if ts <= 0:
        return None
    is_err = bool(raw.get("error"))
    status = raw.get("status")
    try:
        status = int(status) if status is not None else (500 if is_err else 200)
    except (TypeError, ValueError):
        status = 500 if is_err else 200

    prompt_tok = max(0, _safe_int(raw.get("prompt_tokens"), 0))
    comp_tok = max(0, _safe_int(raw.get("completion_tokens"), 0))
    total_tok_raw = raw.get("total_tokens")
    total_tok = max(0, _safe_int(total_tok_raw, prompt_tok + comp_tok)) if total_tok_raw is not None else (prompt_tok + comp_tok)
    cached_raw = raw.get("cached_tokens")
    cached_reported = raw.get("cached_reported")
    if cached_reported is False and (cached_raw is None or _safe_int(cached_raw, 0) == 0):
        cached_tok = None
    elif cached_raw is not None:
        c_parsed = _safe_int(cached_raw, -1)
        cached_tok = c_parsed if c_parsed >= 0 else None
    else:
        cached_tok = None
    if cached_tok is not None and prompt_tok > 0:
        miss_tok = max(0, prompt_tok - cached_tok)
    elif cached_tok is not None:
        miss_tok = 0
    else:
        miss_tok = None

    raw_req = str(raw.get("requested_model") or raw.get("model") or "").strip()
    raw_res = str(raw.get("resolved_model") or "").strip()
    raw_up = str(raw.get("upstream_model_key") or "").strip()
    raw_act = str(raw.get("model") or "").strip()

    req_model = _resolve_model_display(raw_req, display_map)
    target_raw = ""
    if raw_up and raw_up.lower() != "auto":
        target_raw = raw_up
    elif raw_res and raw_res.lower() != "auto":
        target_raw = raw_res
    elif raw_act and raw_act.lower() != "auto":
        target_raw = raw_act
    target_disp = _resolve_model_display(target_raw, display_map) if target_raw else ""
    mapped = (
        target_disp
        if (target_disp and target_disp.lower() != "auto" and target_disp.lower() != req_model.lower())
        else None
    )

    cost = None
    if not is_err and (prompt_tok > 0 or comp_tok > 0):
        price_cands = []
        if raw_up and raw_up.lower() != "auto":
            price_cands.append(raw_up)
        for cand in (target_raw, mapped, raw_res, raw_req, req_model):
            if cand and cand not in price_cands:
                price_cands.append(cand)
        for cand in price_cands:
            cost = _estimate_row_cost_usd(
                qoder_pricing, overrides,
                cand, prompt_tok, cached_tok or 0, comp_tok,
            )
            if cost is not None:
                break

    effort = raw.get("reasoning_effort_requested") or raw.get("reasoning_effort") or None
    if effort == "":
        effort = None

    elapsed_ms = raw.get("elapsed_ms")
    try:
        elapsed_ms = int(elapsed_ms) if elapsed_ms is not None else 0
    except (TypeError, ValueError):
        elapsed_ms = 0

    ttft_ms = raw.get("ttft_ms")
    try:
        ttft_ms = int(ttft_ms) if ttft_ms is not None else None
    except (TypeError, ValueError):
        ttft_ms = None

    gen_ms = raw.get("gen_ms")
    try:
        gen_ms = int(gen_ms) if gen_ms is not None else None
    except (TypeError, ValueError):
        gen_ms = None

    tps = raw.get("tokens_per_sec")
    try:
        tps = float(tps) if tps is not None else None
    except (TypeError, ValueError):
        tps = None

    credit_val = None
    if raw.get("credit") is not None:
        credit_parsed = _safe_float(raw.get("credit"), None)
        if credit_parsed is not None and not (math.isnan(credit_parsed) or math.isinf(credit_parsed)):
            credit_val = credit_parsed

    ua = raw.get("ua") or None
    row_realm_raw = raw.get("realm")
    if not row_realm_raw:
        try:
            row_realm_raw = px.exclusive_realm(raw_up or raw_req or raw_act)
        except Exception:
            row_realm_raw = ""
    raw_attempts = raw.get("attempts")
    attempts = raw_attempts if isinstance(raw_attempts, list) else []
    acc_switches = _safe_int(raw.get("account_switches"), _count_attempt_switches(attempts))
    raw_tnames = raw.get("tool_names")
    tool_names = [str(n) for n in raw_tnames if n] if isinstance(raw_tnames, list) else []
    tool_call_cnt = _safe_int(
        raw.get("tool_call_count"),
        (len(tool_names) or 1) if raw.get("output_has_tool_call") else 0,
    )
    out_reason_chars = _safe_int(raw.get("output_reasoning_chars"), 0)
    out_content_chars = _safe_int(raw.get("output_content_chars"), 0)
    reason_tok = _safe_int(raw.get("reasoning_tokens"), 0)
    return {
        "id": idx,
        "ts": ts,
        "day": _local_day(ts),
        "hour": _local_hour(ts),
        "realm": to_ui_realm(row_realm_raw or cur_realm),
        "error": is_err,
        "status": status,
        "message": str(raw.get("message") or "") if is_err else None,
        "model": req_model or None,
        "mapped_model": str(mapped) if mapped else None,
        "effort": str(effort) if effort else None,
        "stream": bool(raw.get("stream")),
        "prompt_tokens": prompt_tok,
        "completion_tokens": comp_tok,
        "total_tokens": total_tok,
        "cache_hit_tokens": cached_tok,
        "cache_miss_tokens": miss_tok,
        "latency_ms": elapsed_ms,
        "first_token_ms": ttft_ms,
        "gen_ms": gen_ms,
        "tokens_per_sec": tps,
        "cost": cost,
        "credit": credit_val,
        "account_uid": str(raw.get("account") or ""),
        "key_id_raw": str(raw.get("key_id") or ""),
        "ip": str(raw.get("client_ip") or raw.get("ip") or ""),
        "ua": ua,
        "channel": _classify_channel(ua),
        "protocol": str(raw.get("protocol") or ""),
        "route_strategy": str(raw.get("route_strategy") or ""),
        "route_rule": str(raw.get("route_rule") or ""),
        "session_affinity": str(raw.get("session_affinity") or ""),
        "realm_reason": str(raw.get("realm_reason") or ""),
        "attempts": attempts,
        "account_switches": max(0, acc_switches),
        "tool_call_count": max(0, tool_call_cnt),
        "tool_names": tool_names,
        "output_has_tool_call": bool(raw.get("output_has_tool_call") or tool_call_cnt > 0),
        "output_content_chars": max(0, out_content_chars),
        "output_reasoning_chars": max(0, out_reason_chars),
        "reasoning_tokens": max(0, reason_tok),
        "output_finish_reason": str(raw.get("output_finish_reason") or ""),
    }


def _usage_archive_files(log_path):
    """Discover rotated usage.*.jsonl archives next to usage.jsonl (oldest first)."""
    parent = os.path.dirname(os.path.abspath(log_path))
    base = os.path.basename(log_path)
    stem, suffix = os.path.splitext(base)
    if not stem or not suffix or not os.path.isdir(parent):
        return []
    prefix = stem + "."
    found = []
    try:
        for name in sorted(os.listdir(parent)):
            if name != base and name.startswith(prefix) and name.endswith(suffix):
                full = os.path.join(parent, name)
                try:
                    st = os.stat(full)
                    if os.path.isfile(full):
                        found.append((full, name, st.st_size, st.st_mtime))
                except OSError:
                    pass
    except OSError:
        return []
    return found


def _parse_jsonl_range(file_path, start_offset, start_id, cur_realm, qoder_pricing, overrides, display_map, px):
    """Read complete lines starting at byte offset start_offset; returns (rows, new_offset, next_id, head_sig)."""
    parsed = []
    next_id = start_id
    head_sig = b""
    new_offset = start_offset
    with open(file_path, "rb") as fh:
        head_sig = fh.read(256)
        fh.seek(start_offset)
        pos = start_offset
        for raw_bytes in fh:
            if not raw_bytes.endswith(b"\n"):
                # Trailing partial write in progress: do not advance past incomplete line
                break
            pos += len(raw_bytes)
            line = raw_bytes.decode("utf-8", "replace").strip()
            if not line:
                continue
            try:
                raw = json.loads(line)
            except Exception:
                continue
            row = _parse_usage_row(raw, next_id, cur_realm, qoder_pricing, overrides, display_map, px)
            next_id += 1
            if row is not None:
                parsed.append(row)
        new_offset = pos
    return parsed, new_offset, next_id, head_sig


def _load_usage_rows(px):
    path = getattr(px, "USAGE_LOG", "")
    has_live = bool(path and os.path.isfile(path))
    archives = _usage_archive_files(path) if path else []
    if not has_live and not archives:
        return []
    mtime, size = 0.0, 0
    if has_live:
        try:
            st = os.stat(path)
            mtime, size = st.st_mtime, st.st_size
        except OSError:
            if not archives:
                return []
            has_live = False
    cur_realm = getattr(px, "CURRENT_REALM", "cn") or "cn"
    archives_sig = tuple((name, sz, mt) for _, name, sz, mt in archives)
    with _USAGE_CACHE_LOCK:
        if (_USAGE_CACHE["path"] == path
                and _USAGE_CACHE["mtime"] == mtime
                and _USAGE_CACHE["size"] == size
                and _USAGE_CACHE.get("realm") == cur_realm
                and _USAGE_CACHE.get("archives_sig") == archives_sig):
            return _USAGE_CACHE["rows"]

    with _USAGE_BUILD_LOCK:
        with _USAGE_CACHE_LOCK:
            if (_USAGE_CACHE["path"] == path
                    and _USAGE_CACHE["mtime"] == mtime
                    and _USAGE_CACHE["size"] == size
                    and _USAGE_CACHE.get("realm") == cur_realm
                    and _USAGE_CACHE.get("archives_sig") == archives_sig):
                return _USAGE_CACHE["rows"]
            cached_snap = {
                "path": _USAGE_CACHE["path"],
                "size": _USAGE_CACHE["size"],
                "offset": _USAGE_CACHE.get("offset", 0),
                "head_sig": _USAGE_CACHE.get("head_sig", b""),
                "next_id": _USAGE_CACHE.get("next_id", 1),
                "realm": _USAGE_CACHE.get("realm", ""),
                "overrides_sig": _USAGE_CACHE.get("overrides_sig"),
                "archives_sig": _USAGE_CACHE.get("archives_sig", ()),
                "archive_rows": _USAGE_CACHE.get("archive_rows", []),
                "live_rows": _USAGE_CACHE.get("live_rows", []),
            }

        qoder_pricing = px.qoder_pricing
        overrides = qoder_pricing.load_overrides(px.USAGE_DIR)
        overrides_sig = json.dumps(overrides, sort_keys=True, ensure_ascii=False)
        display_map = _model_display_map(px)

        can_incremental = (
            has_live
            and cached_snap["path"] == path
            and cached_snap["realm"] == cur_realm
            and cached_snap["size"] >= 0
            and cached_snap["offset"] > 0
            and size >= cached_snap["offset"]
            and cached_snap["overrides_sig"] == overrides_sig
            and cached_snap["archives_sig"] == archives_sig
        )
        if can_incremental:
            try:
                with open(path, "rb") as fh:
                    cur_head = fh.read(256)
                if not cur_head.startswith(cached_snap["head_sig"]) or not cached_snap["head_sig"]:
                    can_incremental = False
            except OSError:
                can_incremental = False

        try:
            if can_incremental:
                new_rows, new_offset, next_id, head_sig = _parse_jsonl_range(
                    path, cached_snap["offset"], cached_snap["next_id"],
                    cur_realm, qoder_pricing, overrides, display_map, px,
                )
                archive_rows = cached_snap["archive_rows"]
                live_rows = (cached_snap["live_rows"] + new_rows) if new_rows else cached_snap["live_rows"]
                rows = (archive_rows + live_rows) if archive_rows else live_rows
            else:
                archive_rows = []
                next_id = 1
                if (cached_snap["path"] == path
                        and cached_snap["realm"] == cur_realm
                        and cached_snap["size"] >= 0
                        and cached_snap["overrides_sig"] == overrides_sig
                        and cached_snap["archives_sig"] == archives_sig
                        and cached_snap["archive_rows"]):
                    archive_rows = cached_snap["archive_rows"]
                    next_id = (archive_rows[-1]["id"] + 1) if archive_rows else 1
                else:
                    for arch_path, _, _, _ in archives:
                        a_rows, _, next_id, _ = _parse_jsonl_range(
                            arch_path, 0, next_id, cur_realm, qoder_pricing, overrides, display_map, px,
                        )
                        archive_rows.extend(a_rows)
                if has_live:
                    live_rows, new_offset, next_id, head_sig = _parse_jsonl_range(
                        path, 0, next_id, cur_realm, qoder_pricing, overrides, display_map, px,
                    )
                else:
                    live_rows, new_offset, head_sig = [], 0, b""
                rows = (archive_rows + live_rows) if archive_rows else live_rows
        except OSError:
            return []

        with _USAGE_CACHE_LOCK:
            _USAGE_CACHE.update({
                "path": path, "mtime": mtime, "size": size,
                "offset": new_offset, "head_sig": head_sig, "next_id": next_id,
                "realm": cur_realm, "overrides_sig": overrides_sig,
                "archives_sig": archives_sig, "archive_rows": archive_rows,
                "live_rows": live_rows, "rows": rows, "acct_counts": None,
            })
        return rows


# ---------------------------------------------------------------------------
# Cookie & Auth Helpers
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


# ---------------------------------------------------------------------------
# Static Frontend Serving (Next.js output: 'export')
# ---------------------------------------------------------------------------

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

    Disambiguates overlapping paths like `/accounts`, `/logs`, `/tasks`,
    `/models`, `/settings`:
      - Browser HTML navigations carry `Accept: text/html` and no `X-Panel-Token`,
        or Next.js trailing-slash routes like `/accounts/`, `/settings/system/`.
      - Direct JSON/API fetches (curl/tests) carry `X-Panel-Token` or
        `Accept: */*` without `text/html`.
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
    # Exported Next.js RSC payload files (`*.txt`) inside web/out (including /logs/index.txt)
    if p.endswith(".txt"):
        return True
    # Sub-routes under /settings/* (except legacy /settings/reveal)
    if p.startswith("/settings/") and p != "/settings/reveal":
        return True
    # Overlapping top-level routes: serve HTML only for browser document navigations
    # or trailing-slash page routes (legacy APIs never use trailing slashes)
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
# Account & Credits Mapping
# ---------------------------------------------------------------------------

def _extract_composition(cred):
    """Extract normalized Qoder quota buckets (plan / pack / sota / shared)."""
    out = []
    if not isinstance(cred, dict):
        return out
    raw = cred.get("composition")
    if not isinstance(raw, list) or not raw:
        raw = cred.get("packages") or []
    if not isinstance(raw, list):
        return out
    for idx, b in enumerate(raw):
        if not isinstance(b, dict):
            continue
        if b.get("available") is False:
            continue
        try:
            rem = float(b.get("remain") or 0)
        except (TypeError, ValueError):
            rem = 0.0
        try:
            used = float(b.get("used") or 0)
        except (TypeError, ValueError):
            used = 0.0
        try:
            size = float(b.get("size") or 0)
        except (TypeError, ValueError):
            size = 0.0
        if rem <= 0 and size <= 0 and used <= 0:
            continue
        kind = str(b.get("kind") or ("plan" if idx == 0 else "pack"))
        name = str(b.get("name") or kind).strip() or kind
        item = {
            "name": name,
            "kind": kind,
            "remain": int(rem) if rem == int(rem) else round(rem, 2),
            "used": int(used) if used == int(used) else round(used, 2),
            "size": int(size) if size == int(size) else round(size, 2),
        }
        at = _parse_epoch(b.get("expires_at") or b.get("expiresAt"))
        if at and at < 4102444800:  # ignore sentinel far-future dates like year 9999
            item["expires_at"] = int(at)
        out.append(item)
    return out


def _split_credits(px, cred):
    """Split Qoder credits into (general_remain, dedicated_remain).

    general_remain excludes restricted exclusive packages (kind == 'sota',
    e.g. SOTA / QBot exclusive credits) so the primary balance reflects
    generally spendable credits (plan + resource pack + usable shared pool),
    while dedicated_remain is displayed separately alongside it.
    """
    if isinstance(cred, (int, float)) and not isinstance(cred, bool):
        v = int(cred) if cred == int(cred) else round(float(cred), 2)
        return v, 0
    if not isinstance(cred, dict):
        return None, 0
    try:
        total_eff = px.qoder_accounts.effective_remain(cred)
    except Exception:
        total_eff = cred.get("remain")
    if total_eff is None:
        return None, 0
    comp = _extract_composition(cred)
    dedicated = sum(b["remain"] for b in comp if b.get("kind") == "sota")
    raw_comp = cred.get("composition")
    if isinstance(raw_comp, list) and raw_comp:
        # Compute general credits directly from non-SOTA buckets so stale
        # remain_effective snapshots (saved before SOTA was included) never
        # cause SOTA to be subtracted twice.
        general = 0.0
        for b in raw_comp:
            if not isinstance(b, dict) or b.get("available") is False:
                continue
            if b.get("kind") == "sota":
                continue
            if b.get("kind") == "shared" and b.get("unlimited"):
                continue
            try:
                general += max(0.0, float(b.get("remain") or 0))
            except (TypeError, ValueError):
                pass
    else:
        general = max(0, total_eff - dedicated)
    if isinstance(general, float) and general == int(general):
        general = int(general)
    if isinstance(dedicated, float) and dedicated == int(dedicated):
        dedicated = int(dedicated)
    return general, dedicated


def _extract_expiries(cred):
    out = []
    if not isinstance(cred, dict):
        return out
    now = time.time()
    seen = set()
    # Prefer normalized composition; only fall back to legacy packages when
    # composition is empty — concatenating both double-counts userQuota/addOnQuota
    # because they use different bucket labels ("套餐内 Credits" vs "基础额度").
    comp = cred.get("composition")
    if isinstance(comp, list) and comp:
        sources = list(comp)
    else:
        pkgs = cred.get("packages")
        sources = list(pkgs) if isinstance(pkgs, list) else []
    for pkg in sources:
        if not isinstance(pkg, dict):
            continue
        if pkg.get("kind") == "shared" or pkg.get("available") is False or pkg.get("no_expiry"):
            continue
        rem = pkg.get("remain")
        try:
            rem_f = float(rem) if rem is not None else 0.0
        except (TypeError, ValueError):
            rem_f = 0.0
        if rem_f <= 0:
            continue
        at = _parse_epoch(pkg.get("expires_at") or pkg.get("expiresAt"))
        if at and now - 86400 < at < 4102444800:
            amt = round(rem_f, 2)
            sig = (int(at), amt, str(pkg.get("name") or ""))
            if sig in seen:
                continue
            seen.add(sig)
            entry = {"at": int(at), "amount": amt}
            if pkg.get("name"):
                entry["name"] = str(pkg.get("name"))
            out.append(entry)
    out.sort(key=lambda x: x["at"])
    return out


def _account_usage_counts(rows):
    """Per-account success/error/last_used counters from parsed usage.jsonl (cached per snapshot)."""
    with _USAGE_CACHE_LOCK:
        if rows is _USAGE_CACHE.get("rows") and _USAGE_CACHE.get("acct_counts") is not None:
            return _USAGE_CACHE["acct_counts"]
    stats = {}
    for r in rows:
        uid = r["account_uid"]
        if not uid:
            continue
        slot = stats.setdefault(uid, {"ok": 0, "err": 0, "last": None})
        if r["error"]:
            slot["err"] += 1
        else:
            slot["ok"] += 1
        if slot["last"] is None or r["ts"] > slot["last"]:
            slot["last"] = r["ts"]
    with _USAGE_CACHE_LOCK:
        if rows is _USAGE_CACHE.get("rows"):
            _USAGE_CACHE["acct_counts"] = stats
    return stats


def _checkin_accounts_mod(px):
    mod = getattr(px, "qoder_accounts", None)
    if mod is not None:
        return mod
    import qoder_accounts as _qa
    return _qa


def _lookup_checkin_ts(cmap, acc):
    """Look up current-cycle checkin timestamp by full uid or 8-char activity uid."""
    if not cmap:
        return None
    uid = str(getattr(acc, "uid", "") or "")
    if not uid:
        return None
    if uid in cmap:
        return cmap[uid]
    short = uid[:8]
    if short and short in cmap:
        return cmap[short]
    return None


def _account_checkin_today_map(px, now=None):
    """Map uid (and 8-char prefix) -> latest confirmed checkin epoch in current 10:00 UTC+8 cycle."""
    qa = _checkin_accounts_mod(px)
    now_ts = time.time() if now is None else float(now)
    c_start, c_end, _ = qa.checkin_cycle_bounds(now=now_ts)
    out = {}
    try:
        rows = px.qoder_activity.recent(px.USAGE_DIR, limit=500)
    except Exception:
        rows = []
    for r in rows:
        if r.get("kind") != "checkin" or not r.get("ok"):
            continue
        outcome = str(r.get("outcome") or "").lower()
        try:
            amt = int(r.get("amount") or 0)
        except (TypeError, ValueError):
            amt = 0
        # no_credit / 无可领活动不应标记为「本轮已签」
        if amt <= 0 and outcome not in ("claimed", "already_claimed", "already", "blocked"):
            continue
        ts = _parse_epoch(r.get("at") or r.get("ts") or r.get("iso"))
        if not ts or not (c_start <= ts < c_end):
            continue
        uid = str(r.get("uid") or "")
        if uid and (uid not in out or ts > out[uid]):
            out[uid] = ts
    return out


_SESSION_DEAD_MARKERS = (
    "session dead",
    "token_expire",
    "re-login",
    "relogin",
    "unauthorized",
    "invalid_token",
    "invalid token",
    "revoked",
    "token expired",
    "http 401",
    "status 401",
    "401 ",
    "http 403",
)


def _account_is_session_dead(acc, has_token, is_expired):
    """True when an account is unusable due to credential death rather than manual disable."""
    if not has_token or is_expired:
        return True
    if bool(getattr(acc, "enabled", True)):
        return False
    err = str(getattr(acc, "last_error", "") or "").strip().lower()
    if not err or err.startswith("手动冷却:"):
        return False
    return any(m in err for m in _SESSION_DEAD_MARKERS)


def _account_ready_readonly(acc, now=None):
    """Pure in-memory readiness check mirroring Account.ready() without triggering network refresh()."""
    t = time.time() if now is None else float(now)
    if not bool(getattr(acc, "enabled", True)):
        return False
    has_token = bool(getattr(acc, "access_token", ""))
    if not has_token or getattr(acc, "proxy_error", ""):
        return False
    for attr in ("cooldown_until", "balance_until", "breaker_until"):
        u = _parse_epoch(getattr(acc, attr, None)) or 0.0
        if u > t:
            return False
    for guard in ("reserve_blocked", "daily_limit_blocked", "credit_limit_blocked", "model_token_limit_blocked"):
        fn = getattr(acc, guard, None)
        if callable(fn):
            try:
                if fn():
                    return False
            except Exception:
                pass
    exp = _parse_epoch(getattr(acc, "expires_at", None)) or 0.0
    if exp > 0 and exp <= t:
        return False
    return True


def _clear_account_runtime_penalties(acc):
    """Clear all runtime cooldown, breaker, balance-park, degrade, and model-limit states."""
    if hasattr(acc, "clear_error"):
        acc.clear_error()
    for attr, val in (
        ("cooldown_until", 0),
        ("breaker_until", 0),
        ("balance_until", 0),
        ("degrade_until", 0),
        ("fails", 0),
        ("soft_streak", 0),
        ("degrade_count", 0),
        ("last_error", ""),
    ):
        if hasattr(acc, attr):
            setattr(acc, attr, val)
    mc = getattr(acc, "model_cooldowns", None)
    if isinstance(mc, dict):
        mc.clear()


def _map_account(px, acc, usage_stats=None, checkin_map=None):
    now = time.time()
    exp = _parse_epoch(getattr(acc, "expires_at", None)) or 0
    # PAT or accounts without expiry are treated as long-lived when token exists
    has_token = bool(getattr(acc, "access_token", "") or getattr(acc, "personal_token", ""))
    if exp <= 0 and has_token:
        remain_sec = 365 * 86400 * 10
        is_expired = False
    else:
        remain_sec = max(0, int(exp - now)) if exp > 0 else 0
        is_expired = bool(exp > 0 and exp <= now)

    cool_until = _parse_epoch(getattr(acc, "cooldown_until", None)) or 0
    breaker_until = _parse_epoch(getattr(acc, "breaker_until", None)) or 0
    balance_until = _parse_epoch(getattr(acc, "balance_until", None)) or 0
    degrade_until = _parse_epoch(getattr(acc, "degrade_until", None)) or 0
    eff_cool_until = max(cool_until, breaker_until, balance_until)
    cooling = bool(eff_cool_until > now)
    cool_rem = max(0, int(eff_cool_until - now)) if cooling else None

    rate_limited_models = []
    mc = getattr(acc, "model_cooldowns", None)
    if isinstance(mc, dict):
        for m_name, m_until in sorted(mc.items()):
            mu = _parse_epoch(m_until) or 0
            if mu > now:
                rate_limited_models.append({
                    "model": str(m_name),
                    "until": _iso_utc(mu),
                    "reason": "cooldown",
                })

    cred = getattr(acc, "credits", None)
    remain_credits, dedicated_credits = _split_credits(px, cred)

    enabled = bool(getattr(acc, "enabled", True))
    ready = _account_ready_readonly(acc, now=now)
    session_dead = _account_is_session_dead(acc, has_token, is_expired)
    manual_disabled = (not enabled) and (not session_dead)

    ust = (usage_stats or {}).get(acc.uid) or {}
    qa = _checkin_accounts_mod(px)
    last_checkin = _lookup_checkin_ts(checkin_map, acc)
    if not last_checkin:
        lc_raw = getattr(acc, "last_checkin", None)
        if lc_raw and qa.in_current_checkin_cycle(lc_raw, now=now):
            last_checkin = qa.parse_checkin_epoch(lc_raw) or _parse_epoch(lc_raw)

    last_err = str(getattr(acc, "last_error", "") or "")
    added_at = _parse_epoch(getattr(acc, "added_at", None))
    # Qoder device tokens default to a 30-day TTL (PAT tokens to 24h).
    ttl_sec = None
    if exp > 0:
        src_kind = str(getattr(acc, "source", "") or "").lower()
        if src_kind == "pat" and remain_sec <= 48 * 3600:
            ttl_sec = max(24 * 3600, remain_sec)
        elif added_at and 3600 <= (exp - added_at) <= 90 * 86400:
            ttl_sec = int(exp - added_at)
        else:
            ttl_sec = max(30 * 86400, remain_sec)
    domain = str(getattr(acc, "domain", "") or "")
    if not domain:
        domain = "qoder.com" if getattr(acc, "realm", "") == "intl" else "qoder.com.cn"

    breaker_fails = int(getattr(acc, "fails", 0) or 0)
    consecutive_fails = int(getattr(acc, "degrade_count", 0) or getattr(acc, "soft_streak", 0) or 0)

    exp_summary_fn = getattr(acc, "expiring_credit_summary", None)
    exp_summary = exp_summary_fn() if callable(exp_summary_fn) else {}
    soonest_exp = exp_summary.get("soonest_days")
    return {
        "file": acc.uid,
        "uid": acc.uid,
        "nickname": str(getattr(acc, "nickname", "") or acc.uid[:8]),
        "enterprise_id": str(getattr(acc, "organization_name", "") or getattr(acc, "organization_id", "") or ""),
        "expires_at": int(exp) if exp > 0 else int(now + 365 * 86400 * 10),
        "is_expired": is_expired,
        "remain_seconds": remain_sec,
        "ttl_seconds": ttl_sec,
        "added_at": added_at,
        "credits": remain_credits,
        "dedicated_credits": dedicated_credits,
        "credits_composition": _extract_composition(cred),
        "soonest_expiring_days": round(float(soonest_exp), 2) if soonest_exp is not None else None,
        "expiring_remain": int(exp_summary.get("expiring_remain") or 0),
        "healthy": ready,
        "disabled": bool(session_dead),
        "disabled_reason": last_err if (session_dead or (last_err and not ready)) else "",
        "in_flight": _account_inflight_count(acc),
        "cooling": cooling,
        "cool_remaining_sec": cool_rem,
        "note": str(getattr(acc, "note", "") or ""),
        "checkin_today": last_checkin,
        "rate_limited_models": rate_limited_models,
        "success_count": ust.get("ok", 0),
        "err_total": ust.get("err", 0),
        "breaker_fails": breaker_fails,
        "degrade_until": _iso_utc(degrade_until) if degrade_until > now else None,
        "consecutive_fails": consecutive_fails,
        "last_success": None,
        "last_used": ust.get("last"),
        "source": "pool",
        "in_pool": True,
        "poolUnknown": False,
        "invalid_reason": "" if has_token else "missing access token",
        "needs_relogin": bool(session_dead),
        "disabled_by_panel": False,
        "manual_disabled": manual_disabled,
        "manual_reason": "手动停用" if manual_disabled else "",
        "realm": to_ui_realm(getattr(acc, "realm", "cn")),
        "checkin_supported": True,
        "domain": domain,
        "proxy": px.qoder_accounts.sanitize_proxy_url(getattr(acc, "proxy_url", "") or ""),
        "weight": 1,
        "skip_tasks": not bool(getattr(acc, "checkin_when_disabled", False)) if not enabled else False,
        "group": str(getattr(acc, "group", "") or ""),
        "plan": str(getattr(acc, "plan", "") or ""),
    }


def _pool_counts_for(px, realm_filter=None):
    accs = _pool_accounts(px)
    want_ui = to_ui_realm(realm_filter) if realm_filter else None
    now = time.time()
    tg_mode, eff_limit = _effective_per_account_limit(px)
    total = healthy = cooling = disabled = in_flight_full = 0
    for a in accs:
        ui_r = to_ui_realm(getattr(a, "realm", "cn"))
        if want_ui and ui_r != want_ui:
            continue
        total += 1
        has_token = bool(getattr(a, "access_token", "") or getattr(a, "personal_token", ""))
        enabled = bool(getattr(a, "enabled", True))
        eff_cool = max(
            _parse_epoch(getattr(a, "cooldown_until", None)) or 0,
            _parse_epoch(getattr(a, "breaker_until", None)) or 0,
            _parse_epoch(getattr(a, "balance_until", None)) or 0,
        )
        if not enabled or not has_token:
            disabled += 1
        elif eff_cool > now:
            cooling += 1
        elif _account_ready_readonly(a, now=now):
            healthy += 1
            if _is_account_guarded(px, a, tg_mode) and eff_limit > 0 and _account_inflight_count(a) >= eff_limit:
                in_flight_full += 1
        else:
            cooling += 1
    return {
        "total": total,
        "healthy": healthy,
        "cooling": cooling,
        "disabled": disabled,
        "in_flight_full": in_flight_full,
    }


# ---------------------------------------------------------------------------
# Catalog & Models Mapping
# ---------------------------------------------------------------------------

def _infer_series(mid):
    s = str(mid or "").lower()
    if "qwen" in s:
        return "Qwen"
    if "deepseek" in s:
        return "DeepSeek"
    if "glm" in s:
        return "智谱 GLM"
    if "kimi" in s:
        return "Kimi"
    if "minimax" in s:
        return "MiniMax"
    if "step" in s:
        return "Step"
    if "claude" in s:
        return "Claude"
    if "gpt" in s or "o1" in s or "o3" in s or "o4" in s or "codex" in s:
        return "OpenAI"
    if "gemini" in s:
        return "Gemini"
    if s in ("auto", "default") or "auto" in s:
        return "自动选择"
    if s in ("ultimate", "efficient", "fast", "sonus", "cantus", "lite", "performance", "qoduck", "hungerg"):
        return "Qoder"
    return "其他"


def _build_model_catalog(px, ui_realm="cn", force=False):
    qr = to_qoder_realm(ui_realm) or px.CURRENT_REALM or "cn"
    errors = []
    cached = False
    live_ok = False
    entries = None
    if force:
        try:
            with px._lock:
                px._models_cache.pop(qr, None)
            live = px.read_dynamic_models(realm=qr)
            if live:
                live_ok = True
                px._save_models_cache(qr, live)
                entries = px.merge_catalog(live, realm=qr)
                px._register_live_names(entries)
                with px._lock:
                    px._models_cache[qr] = {"at": time.time(), "data": entries}
                    px._offline_models_cache.pop(qr, None)
        except Exception as exc:
            errors.append(str(exc))
    else:
        with px._lock:
            slot = px._models_cache.get(qr)
            if slot and slot.get("data") and time.time() - float(slot.get("at") or 0) < 300:
                cached = True
                live_ok = True
                entries = slot["data"]

    if entries is None:
        try:
            # When force=True already tried read_dynamic_models() and got empty,
            # avoid calling it a second time synchronously; fall back to offline cache/snapshot.
            entries = px.fetch_models(realm=qr, allow_network=(not force))
        except Exception as exc:
            errors.append(str(exc))
            entries = []

    models = []
    series_set = []
    reasoning_cnt = 0
    large_cnt = 0
    max_ctx = 0
    has_explicit_default = any(
        isinstance(rm, dict) and bool(rm.get("is_default"))
        for _, rm in (entries or [])
    )
    for raw_mid, raw_meta in entries:
        raw_meta = raw_meta if isinstance(raw_meta, dict) else {}
        try:
            entry = px.model_entry(raw_mid, raw_meta, realm=qr)
            if not isinstance(entry, dict):
                entry = {}
        except Exception:
            entry = {}

        mid = str(entry.get("id") or raw_meta.get("display_name") or raw_meta.get("name") or raw_mid).strip()
        disp_name = str(entry.get("name") or raw_meta.get("display_name") or mid).strip()
        name_local = str(entry.get("name_local") or "").strip()
        if name_local == mid:
            name_local = ""
        ctx_windows = []
        for w in (entry.get("context_windows") or []):
            try:
                wi = int(w)
                if wi > 0:
                    ctx_windows.append(wi)
            except (TypeError, ValueError):
                pass
        ctx_labels = [str(lb) for lb in (entry.get("context_window_labels") or []) if lb]
        ctx_default = str(entry.get("context_window_default") or "").strip()
        ctx = int(
            entry.get("context_length")
            or (max(ctx_windows) if ctx_windows else 0)
            or entry.get("max_input_tokens")
            or raw_meta.get("context_length")
            or raw_meta.get("max_input_tokens")
            or raw_meta.get("maxInputTokens")
            or 0
        )
        max_out = int(
            entry.get("max_output_tokens")
            or raw_meta.get("max_output_tokens")
            or raw_meta.get("maxOutputTokens")
            or 0
        )
        efforts = list(entry.get("reasoning_efforts") or [])
        if not efforts:
            try:
                efforts = list(px.supported_efforts(raw_meta) or [])
            except Exception:
                efforts = []
        can_disable = bool(entry.get("reasoning_can_disable"))
        if can_disable and "off" not in efforts:
            efforts = ["off"] + efforts
        series = _infer_series(mid)
        if series not in series_set:
            series_set.append(series)
        if efforts or entry.get("supports_reasoning"):
            reasoning_cnt += 1
        if ctx >= 128000:
            large_cnt += 1
        if ctx > max_ctx:
            max_ctx = ctx

        enabled = entry.get("enabled", True) is not False
        disabled_reason = str(entry.get("disabled_reason") or raw_meta.get("disabled_reason") or "").strip()
        try:
            is_banned = bool(px.is_model_banned(mid, realm=qr) or px.is_model_banned(raw_mid, realm=qr))
        except Exception:
            is_banned = False

        off_peak = entry.get("off_peak") if isinstance(entry.get("off_peak"), dict) else None
        if "off_peak_active_now" in entry and entry.get("off_peak_active_now") is not None:
            off_peak_now = bool(entry.get("off_peak_active_now"))
        else:
            off_peak_now = bool(off_peak and off_peak.get("active"))

        credits_str = ""
        pf = entry.get("price_factor_valley") if (off_peak_now and entry.get("price_factor_valley") is not None) else entry.get("price_factor")
        if pf is None:
            pf = raw_meta.get("price_factor")
        pf_f = None
        if pf is not None:
            try:
                pf_f = float(pf)
                credits_str = "free" if pf_f == 0 else ("x%g" % pf_f)
            except (TypeError, ValueError):
                credits_str = str(pf)
        elif raw_meta.get("credit_multiplier") is not None:
            credits_str = "x%s" % raw_meta.get("credit_multiplier")
        elif entry.get("is_free") or raw_meta.get("free") or raw_meta.get("is_free"):
            credits_str = "free"

        raw_tags = raw_meta.get("tags") if isinstance(raw_meta.get("tags"), list) else []
        has_free_flag = bool(
            entry.get("is_free")
            or raw_meta.get("free")
            or raw_meta.get("is_free")
            or any(str(t).strip().lower() == "free" for t in raw_tags)
        )
        # 仅当实际 0 计费（或无正向计费倍率且明确标 free）时展示「限时免费」，
        # 避免含正向扣费（如 x0.5）的模型因历史 is_free 标记同时显示 x0.5 与 限时免费。
        is_truly_free = (pf_f == 0) or (pf_f is None and has_free_flag)

        tags = []
        if is_truly_free:
            tags.append("badge:限时免费")
        if off_peak_now and off_peak and off_peak.get("badge"):
            tags.append("badge:%s" % off_peak["badge"])
        if is_banned:
            tags.append("badge:已封禁")
        if not enabled or disabled_reason or raw_meta.get("disabled"):
            tags.append("disabled")

        desc = str(entry.get("description") or "").strip()
        if not desc:
            try:
                desc = px.qoder_catalog.official_description(raw_meta.get("key") or raw_mid) or ""
            except Exception:
                desc = str(raw_meta.get("description") or "")

        supports_img = entry.get("supports_images")
        if supports_img is None:
            supports_img = entry.get("supports_vision")
        if supports_img is None:
            supports_img = raw_meta.get("is_vl")
        if supports_img is None and "vision" in raw_meta:
            supports_img = bool(raw_meta.get("vision"))

        is_default = bool(raw_meta.get("is_default")) if has_explicit_default else (mid.lower() == "auto")

        models.append({
            "id": mid,
            "name": disp_name,
            "name_local": name_local,
            "upstream_key": str(entry.get("upstream_key") or raw_mid),
            "context_length": ctx,
            "context_windows": ctx_windows,
            "context_window_labels": ctx_labels,
            "context_window_default": ctx_default,
            "max_output_tokens": max_out,
            "efforts": efforts,
            "description": desc,
            "credits": credits_str,
            "vendor": str(entry.get("owned_by") or raw_meta.get("vendor") or "qoder"),
            "tags": tags,
            "is_default": is_default,
            "enabled": enabled,
            "disabled_reason": disabled_reason,
            "banned": is_banned,
            "reasoning_can_disable": can_disable,
            "supports_reasoning": bool(efforts or entry.get("supports_reasoning")),
            "supports_tool_call": bool(entry.get("supports_tool_calls", True)),
            "only_reasoning": False,
            "default_effort": str(entry.get("reasoning_default_effort") or raw_meta.get("default_effort") or ""),
            "supports_images": bool(supports_img) if supports_img is not None else None,
            "native_modality": "multimodal" if supports_img else "text",
            "series": series,
        })

    cache_age = 0
    has_disk_or_live = live_ok
    try:
        slot = px._models_cache.get(qr)
        if slot and slot.get("at"):
            cache_age = max(0, int(time.time() - float(slot["at"])))
            has_disk_or_live = True
    except Exception:
        pass
    try:
        if not has_disk_or_live and px._load_models_cache(qr):
            has_disk_or_live = True
    except Exception:
        pass

    source = "tencent" if (models and has_disk_or_live) else ("upstream" if models else "none")
    source_label = (
        ("Qoder 官方目录 (%s)" % qr.upper())
        if source == "tencent"
        else ("Qoder 内置目录快照 (%s)" % qr.upper())
    )

    return {
        "models": models,
        "source": source,
        "source_label": source_label,
        "via": "qoder2api",
        "errors": errors,
        "cached": cached,
        "cache_age": cache_age,
        "summary": {
            "total": len(models),
            "reasoning": reasoning_cnt,
            "large_context": large_cnt,
            "max_context": max_ctx,
            "series": series_set,
            "unique_ids": len({m["id"] for m in models}),
        },
    }


# ---------------------------------------------------------------------------
# Official Qoder Credit Heatmap Cache (non-blocking helper for Stats/Flow)
# ---------------------------------------------------------------------------

_HEATMAP_LOCK = threading.Lock()
_HEATMAP_CACHE = {}  # ui_realm -> {"at": ts, "daily": {day: float}}


def _cached_official_daily_credits(px, ui_realm=None):
    """Read per-day official credit consumption from accounts' in-memory heatmap cache.

    When ``ui_realm`` is None/empty, sums both ``cn`` and ``global`` realms so
    all-realm summary/daily endpoints match ``_build_credits_flow``.
    Never forces slow blocking upstream calls on hot /api/stats/* paths unless
    an account already has a cached credit_usage snapshot.
    """
    if ui_realm is None or str(ui_realm).strip() == "":
        merged = {}
        for hr in ("cn", "global"):
            for d, v in _cached_official_daily_credits(px, hr).items():
                merged[d] = merged.get(d, 0.0) + float(v or 0.0)
        return merged

    qr = to_qoder_realm(ui_realm) or "cn"
    now = time.time()
    with _HEATMAP_LOCK:
        cached = _HEATMAP_CACHE.get(qr)
        if cached and now - cached["at"] < 60:
            return cached["daily"]

    daily = {}
    for acc in _pool_accounts(px):
        if getattr(acc, "realm", "cn") != qr:
            continue
        # Check cached attribute on account first (avoids blocking HTTP calls)
        cu = getattr(acc, "_credit_usage_cache", None)
        if isinstance(cu, tuple) and len(cu) >= 2 and isinstance(cu[1], dict):
            cu = cu[1]
        if isinstance(cu, dict) and cu.get("ok"):
            for item in (cu.get("daily") or []):
                d = item.get("date") or ""
                if d:
                    daily[d] = daily.get(d, 0.0) + _safe_float(item.get("value"), 0.0)
    with _HEATMAP_LOCK:
        _HEATMAP_CACHE[qr] = {"at": now, "daily": daily}
    return daily


# ---------------------------------------------------------------------------
# API Keys Mapping
# ---------------------------------------------------------------------------

def _key_usage_map(rows):
    today = _local_day(time.time())
    out = {}
    for r in rows:
        if r["error"]:
            continue
        kid = r["key_id_raw"]
        if not kid:
            continue
        slot = out.setdefault(kid, {"tokens": 0, "daily_tokens": 0, "credit": 0.0, "last": None})
        tok = r["total_tokens"]
        slot["tokens"] += tok
        if r["day"] == today:
            slot["daily_tokens"] += tok
        if r["credit"]:
            slot["credit"] += r["credit"]
        if slot["last"] is None or r["ts"] > slot["last"]:
            slot["last"] = r["ts"]
    return out


def _sanitize_key_models(raw_models):
    """Strip WorkBuddy-style realm prefixes (global:/intl:/cn:) from Qoder key model patterns."""
    if raw_models is None:
        return []
    if isinstance(raw_models, str):
        items = re.split(r"[,;\r\n]+", raw_models)
    elif isinstance(raw_models, (list, tuple, set)):
        items = raw_models
    else:
        return []
    out = []
    seen = set()
    for item in items:
        s = str(item or "").strip()
        if not s:
            continue
        low = s.lower()
        for pfx in ("global:", "intl:", "cn:"):
            if low.startswith(pfx):
                s = s[len(pfx):].strip()
                low = s.lower()
                break
        if s and low not in seen:
            seen.add(low)
            out.append(s)
    return out


def _known_key_model_names(px, ui_realm=""):
    """Collect all accepted model IDs / display names / aliases for key whitelist check."""
    qr = to_qoder_realm(ui_realm) if ui_realm else ""
    realms = [qr] if qr else ["cn", "intl"]
    known = set()
    for r in realms:
        try:
            entries = px.fetch_models(realm=r) or []
        except Exception:
            entries = []
        for raw_mid, raw_meta in entries:
            if raw_mid:
                known.add(str(raw_mid).strip().lower())
            if isinstance(raw_meta, dict):
                for fk in ("key", "id", "name", "display_name"):
                    v = raw_meta.get(fk)
                    if v:
                        known.add(str(v).strip().lower())
            try:
                e = px.model_entry(raw_mid, raw_meta, realm=r)
                if isinstance(e, dict):
                    for fk in ("id", "name", "upstream_key"):
                        v = e.get(fk)
                        if v:
                            known.add(str(v).strip().lower())
                    for al in (e.get("aliases") or []):
                        if al:
                            known.add(str(al).strip().lower())
            except Exception:
                pass
    return known


def _mask_key_prefix(raw_key):
    """Mask an API key for list responses without ever exposing the full secret."""
    if not raw_key:
        return ""
    if len(raw_key) >= 16:
        return raw_key[:8] + "..." + raw_key[-4:]
    if len(raw_key) > 6:
        return raw_key[:2] + "..." + raw_key[-2:]
    return "*" * len(raw_key)


def _map_key_entry(entry, usage_map, include_plain=False):
    raw_id = str(entry.get("id") or "")
    raw_key = str(entry.get("key") or "")
    prefix = _mask_key_prefix(raw_key)
    u = usage_map.get(raw_id) or {}
    created = _parse_epoch(entry.get("created_at")) or time.time()
    realm_raw = str(entry.get("realm") or "").strip().lower()
    ui_realm = "global" if realm_raw == "intl" else ("cn" if realm_raw == "cn" else "")
    obj = {
        "id": key_int_id(raw_id),
        "raw_id": raw_id,
        "name": str(entry.get("name") or raw_id or "Unnamed"),
        "prefix": prefix,
        "enabled": entry.get("enabled", True) is not False,
        "expires_at": None,
        "max_ips": 0,
        "ip_allowlist": [],
        "models": list(entry.get("models") or []),
        "realm": ui_realm,
        "quota": None,
        "used_tokens": u.get("tokens", 0),
        "quota_credit": 0,
        "used_credit": round(u.get("credit", 0.0), 4),
        "daily_quota": 0,
        "daily_used_tokens": u.get("daily_tokens", 0),
        "upstream_id": None,
        "packet_id": None,
        "created_at": created,
        "last_used_at": u.get("last"),
        "note": str(entry.get("note") or ""),
    }
    if include_plain:
        obj["key"] = raw_key
    return obj


def _find_key_entry(px, id_str):
    entries = px.qoder_settings.api_keys(px.ACCOUNTS_DIR)
    for idx, e in enumerate(entries):
        if str(e.get("id") or "") == id_str or str(key_int_id(e.get("id") or "")) == id_str:
            return entries, idx, e
    return entries, -1, None


# ---------------------------------------------------------------------------
# Stats & Logs Builders
# ---------------------------------------------------------------------------

def _date_window(days=7, start=None, end=None):
    today_dt = datetime.date.today()
    if start and end:
        try:
            d0 = datetime.date.fromisoformat(start[:10])
            d1 = datetime.date.fromisoformat(end[:10])
            if d0 > d1:
                d0, d1 = d1, d0
            if (d1 - d0).days > 3650:
                d0 = d1 - datetime.timedelta(days=3650)
            return d0.isoformat(), d1.isoformat()
        except ValueError:
            pass
    n = max(1, min(3650, int(days or 7)))
    d0 = today_dt - datetime.timedelta(days=n - 1)
    return d0.isoformat(), today_dt.isoformat()


def _filter_rows(rows, ui_realm=None, start_day=None, end_day=None):
    out = []
    for r in rows:
        if ui_realm and r["realm"] != ui_realm:
            continue
        if start_day and r["day"] < start_day:
            continue
        if end_day and r["day"] > end_day:
            continue
        out.append(r)
    return out


def _key_name_lookup(px):
    out = {}
    for e in px.configured_keys():
        rid = str(e.get("id") or "")
        name = str(e.get("name") or rid)
        if rid:
            out[rid] = name
            out[str(key_int_id(rid))] = name
    return out


def _account_label_lookup(px):
    out = {}
    for a in _pool_accounts(px):
        nick = str(getattr(a, "nickname", "") or "")
        uid8 = a.uid[:8]
        label = ("%s(%s)" % (nick, uid8)) if nick else uid8
        out[a.uid] = (nick or uid8, uid8, label)
    return out


def _build_stats_summary(px, ui_realm=None):
    rows = _load_usage_rows(px)
    scoped = _filter_rows(rows, ui_realm=ui_realm)
    today = _local_day(time.time())
    week_start = (datetime.date.today() - datetime.timedelta(days=6)).isoformat()

    today_req = week_req = total_req = 0
    today_tok = week_tok = total_tok = 0
    today_cr_sum = week_cr_sum = total_cr_sum = 0.0
    today_cost = week_cost = total_cost = 0.0
    today_has_cost = week_has_cost = total_has_cost = False
    today_unpriced = week_unpriced = total_unpriced = 0
    today_4xx = today_5xx = week_4xx = week_5xx = 0
    model_counts = {}
    active_key_ids = set()

    for r in scoped:
        d = r["day"]
        if r["error"]:
            st = r["status"]
            if d == today:
                if 400 <= st < 500:
                    today_4xx += 1
                else:
                    today_5xx += 1
            if d >= week_start:
                if 400 <= st < 500:
                    week_4xx += 1
                else:
                    week_5xx += 1
            continue

        row_cr = float(r["credit"] or 0.0)
        total_req += 1
        total_tok += r["total_tokens"]
        total_cr_sum += row_cr
        if r["cost"] is not None:
            total_cost += r["cost"]
            total_has_cost = True
        else:
            total_unpriced += 1

        if d >= week_start:
            week_req += 1
            week_tok += r["total_tokens"]
            week_cr_sum += row_cr
            if r["cost"] is not None:
                week_cost += r["cost"]
                week_has_cost = True
            else:
                week_unpriced += 1
            if r["model"]:
                model_counts[r["model"]] = model_counts.get(r["model"], 0) + 1
            if r["key_id_raw"]:
                active_key_ids.add(r["key_id_raw"])

        if d == today:
            today_req += 1
            today_tok += r["total_tokens"]
            today_cr_sum += row_cr
            if r["cost"] is not None:
                today_cost += r["cost"]
                today_has_cost = True
            else:
                today_unpriced += 1

    # Prefer real per-request credits logged in usage.jsonl; fall back to
    # official heatmap cache only when usage.jsonl has 0 credit recorded.
    daily_cr = _cached_official_daily_credits(px, ui_realm)
    today_cr = round(today_cr_sum if today_cr_sum > 0 else daily_cr.get(today, 0.0), 4)
    week_cr = round(
        week_cr_sum if week_cr_sum > 0 else sum(v for k, v in daily_cr.items() if k >= week_start),
        4,
    )
    total_cr = round(total_cr_sum if total_cr_sum > 0 else sum(daily_cr.values()), 4)

    top_model = max(model_counts.items(), key=lambda kv: kv[1])[0] if model_counts else None
    configured_enabled = 0
    for k in px.configured_keys():
        if k.get("enabled", True) is False:
            continue
        if ui_realm:
            kr = str(k.get("realm") or "").strip().lower()
            if kr and to_ui_realm(kr) != ui_realm:
                continue
        configured_enabled += 1
    active_keys = len(active_key_ids) or configured_enabled

    return {
        "today_requests": today_req,
        "today_tokens": today_tok,
        "today_credit": today_cr,
        "week_credit": week_cr,
        "total_credit": total_cr,
        "today_cost": round(today_cost, 6) if today_has_cost else None,
        "week_cost": round(week_cost, 6) if week_has_cost else None,
        "total_cost": round(total_cost, 6) if total_has_cost else None,
        "today_unpriced": today_unpriced,
        "week_unpriced": week_unpriced,
        "total_unpriced": total_unpriced,
        "cost_currency": "USD",
        "week_requests": week_req,
        "week_tokens": week_tok,
        "total_requests": total_req,
        "total_tokens": total_tok,
        "active_keys": active_keys,
        "top_model": top_model,
        "usage_health": {"ok": True, "detail": "", "logs_today": today_req},
        "failures": {
            "today_4xx": today_4xx,
            "today_5xx": today_5xx,
            "week_4xx": week_4xx,
            "week_5xx": week_5xx,
        },
    }


def _build_stats_daily(px, days=14, ui_realm=None, start=None, end=None):
    d0, d1 = _date_window(days, start, end)
    rows = _filter_rows(_load_usage_rows(px), ui_realm=ui_realm, start_day=d0, end_day=d1)
    daily_cr = _cached_official_daily_credits(px, ui_realm)
    buckets = {}
    for r in rows:
        day = r["day"]
        b = buckets.setdefault(day, {
            "day": day, "requests": 0, "prompt_tokens": 0, "completion_tokens": 0,
            "credit": 0.0, "cost_sum": 0.0, "has_cost": False, "unpriced": 0,
            "failed": 0, "success": 0,
        })
        if r["error"]:
            b["failed"] += 1
            continue
        b["requests"] += 1
        b["success"] += 1
        b["prompt_tokens"] += r["prompt_tokens"]
        b["completion_tokens"] += r["completion_tokens"]
        if r["credit"]:
            b["credit"] += float(r["credit"])
        if r["cost"] is not None:
            b["cost_sum"] += r["cost"]
            b["has_cost"] = True
        else:
            b["unpriced"] += 1

    # Fall back to official heatmap only for days where usage.jsonl has 0 credit
    for day, val in daily_cr.items():
        if d0 <= day <= d1 and day in buckets and buckets[day]["credit"] <= 0:
            buckets[day]["credit"] = float(val)

    out = []
    for day in sorted(buckets.keys()):
        b = buckets[day]
        out.append({
            "day": day,
            "requests": b["requests"],
            "prompt_tokens": b["prompt_tokens"],
            "completion_tokens": b["completion_tokens"],
            "credit": round(b["credit"], 4),
            "cost": round(b["cost_sum"], 6) if b["has_cost"] else None,
            "unpriced_requests": b["unpriced"],
            "failed": b["failed"],
            "success": b["success"],
        })
    return out


def _build_stats_hourly(px, day, ui_realm=None):
    target_day = (day or _local_day(time.time()))[:10]
    rows = _filter_rows(_load_usage_rows(px), ui_realm=ui_realm, start_day=target_day, end_day=target_day)
    buckets = [
        {"day": target_day, "hour": h, "requests": 0, "prompt_tokens": 0,
         "completion_tokens": 0, "credit": 0.0, "failed": 0, "success": 0}
        for h in range(24)
    ]
    for r in rows:
        h = max(0, min(23, r["hour"]))
        b = buckets[h]
        if r["error"]:
            b["failed"] += 1
            continue
        b["requests"] += 1
        b["success"] += 1
        b["prompt_tokens"] += r["prompt_tokens"]
        b["completion_tokens"] += r["completion_tokens"]
        if r["credit"]:
            b["credit"] = round(b["credit"] + r["credit"], 4)
    return buckets


def _build_credits_flow(px, days=7, ui_realm=None, start=None, end=None):
    d0, d1 = _date_window(days, start, end)
    qr = to_qoder_realm(ui_realm) if ui_realm else None
    today = _local_day(time.time())
    week_start = (datetime.date.today() - datetime.timedelta(days=6)).isoformat()

    income_by_day = {}
    income_today_hour = [0.0] * 24
    try:
        acts = px.qoder_activity.recent(px.USAGE_DIR, limit=5000)
    except Exception:
        acts = []
    for a in acts:
        if not a.get("ok"):
            continue
        ar = str(a.get("realm") or "cn").lower()
        if qr and ar != qr:
            continue
        amt = _safe_float(a.get("amount"), 0.0)
        if amt <= 0:
            continue
        ts = _parse_epoch(a.get("at") or a.get("ts") or a.get("iso"))
        if not ts:
            continue
        day = _local_day(ts)
        income_by_day[day] = income_by_day.get(day, 0.0) + amt
        if day == today:
            income_today_hour[_local_hour(ts)] += amt

    expense_by_day = {}
    expense_target_hour = [0.0] * 24
    usage_rows = _filter_rows(_load_usage_rows(px), ui_realm=ui_realm)
    for r in usage_rows:
        if r["error"]:
            continue
        cr = _safe_float(r["credit"], 0.0)
        if cr <= 0:
            continue
        rday = r["day"]
        expense_by_day[rday] = expense_by_day.get(rday, 0.0) + cr
        if len(d0) == 10 and d0 == d1 and rday == d0:
            h = max(0, min(23, int(r["hour"])))
            expense_target_hour[h] += cr
    # Merge official heatmap only for days missing from usage.jsonl
    heatmap_realms = [ui_realm] if ui_realm else ["cn", "global"]
    heatmap_sum = {}
    for hr in heatmap_realms:
        for day, val in _cached_official_daily_credits(px, hr).items():
            if val > 0:
                heatmap_sum[day] = heatmap_sum.get(day, 0.0) + float(val)
    for day, val in heatmap_sum.items():
        if day not in expense_by_day and val > 0:
            expense_by_day[day] = float(val)

    # Also compute hourly income for the requested single day (not just today)
    income_target_hour = [0.0] * 24
    if d0 == d1:
        for a in acts:
            if not a.get("ok"):
                continue
            if qr and str(a.get("realm") or "cn").lower() != qr:
                continue
            amt = _safe_float(a.get("amount"), 0.0)
            if amt <= 0:
                continue
            ts = _parse_epoch(a.get("at") or a.get("ts") or a.get("iso"))
            if ts and _local_day(ts) == d0:
                income_target_hour[_local_hour(ts)] += amt

    # Build contiguous daily series between d0 and d1
    cur = datetime.date.fromisoformat(d0)
    end_dt = datetime.date.fromisoformat(d1)
    daily = []
    tot_in = tot_out = 0.0
    while cur <= end_dt:
        ds = cur.isoformat()
        inc = round(income_by_day.get(ds, 0.0), 4)
        exp = round(expense_by_day.get(ds, 0.0), 4)
        tot_in += inc
        tot_out += exp
        daily.append({"day": ds, "income": inc, "expense": exp, "net": round(inc - exp, 4)})
        cur += datetime.timedelta(days=1)

    t_in = round(income_by_day.get(today, 0.0), 4)
    t_exp = round(expense_by_day.get(today, 0.0), 4)
    w_in = round(sum(v for k, v in income_by_day.items() if k >= week_start), 4)
    w_exp = round(sum(v for k, v in expense_by_day.items() if k >= week_start), 4)

    res = {
        "days": len(daily),
        "from": d0,
        "to": d1,
        "today": {"income": t_in, "expense": t_exp, "net": round(t_in - t_exp, 4)},
        "week": {"income": w_in, "expense": w_exp, "net": round(w_in - w_exp, 4)},
        "total": {"income": round(tot_in, 4), "expense": round(tot_out, 4), "net": round(tot_in - tot_out, 4)},
        "daily": daily,
        "granularity": "hour" if len(daily) == 1 else "day",
    }
    if len(daily) == 1:
        res["hourly"] = [
            {
                "day": d0,
                "hour": h,
                "income": round(income_target_hour[h], 4),
                "expense": round(expense_target_hour[h], 4),
                "net": round(income_target_hour[h] - expense_target_hour[h], 4),
            }
            for h in range(24)
        ]
    return res


def _build_breakdown(px, by="model", days=7, ui_realm=None, start=None, end=None):
    d0, d1 = _date_window(days, start, end)
    rows = _filter_rows(_load_usage_rows(px), ui_realm=ui_realm, start_day=d0, end_day=d1)
    knames = _key_name_lookup(px)
    agg = {}
    for r in rows:
        if r["error"]:
            continue
        if by == "model":
            name = r["model"] or "unknown"
        else:
            rid = r["key_id_raw"]
            name = knames.get(rid) or rid or "default"
        slot = agg.setdefault(name, {
            "name": name, "requests": 0, "prompt_tokens": 0, "completion_tokens": 0,
            "credit": 0.0, "cost_sum": 0.0, "has_cost": False, "unpriced": 0,
            "tps_sum": 0.0, "tps_n": 0,
        })
        slot["requests"] += 1
        slot["prompt_tokens"] += r["prompt_tokens"]
        slot["completion_tokens"] += r["completion_tokens"]
        if r["credit"]:
            slot["credit"] += r["credit"]
        if r["cost"] is not None:
            slot["cost_sum"] += r["cost"]
            slot["has_cost"] = True
        else:
            slot["unpriced"] += 1
        if r["tokens_per_sec"] and r["tokens_per_sec"] > 0:
            slot["tps_sum"] += r["tokens_per_sec"]
            slot["tps_n"] += 1

    out = []
    for slot in agg.values():
        out.append({
            "name": slot["name"],
            "requests": slot["requests"],
            "prompt_tokens": slot["prompt_tokens"],
            "completion_tokens": slot["completion_tokens"],
            "credit": round(slot["credit"], 4),
            "cost": round(slot["cost_sum"], 6) if slot["has_cost"] else None,
            "unpriced_requests": slot["unpriced"],
            "tokens_per_sec": round(slot["tps_sum"] / slot["tps_n"], 1) if slot["tps_n"] else None,
            "throughput_samples": slot["tps_n"],
        })
    out.sort(key=lambda x: x["prompt_tokens"] + x["completion_tokens"], reverse=True)
    return out


def _build_by_account(px, days=7, ui_realm=None, start=None, end=None):
    d0, d1 = _date_window(days, start, end)
    rows = _filter_rows(_load_usage_rows(px), ui_realm=ui_realm, start_day=d0, end_day=d1)
    alookup = _account_label_lookup(px)
    agg = {}
    for r in rows:
        if r["error"]:
            continue
        uid = r["account_uid"] or "unknown"
        nick, uid8, label = alookup.get(uid, (uid[:8], uid[:8], uid[:8]))
        key = (r["day"], uid)
        slot = agg.setdefault(key, {
            "day": r["day"], "account": label, "nickname": nick, "uid8": uid8,
            "requests": 0, "tokens": 0, "credit": 0.0, "cost_sum": 0.0, "has_cost": False,
        })
        slot["requests"] += 1
        slot["tokens"] += r["total_tokens"]
        if r["credit"]:
            slot["credit"] += r["credit"]
        if r["cost"] is not None:
            slot["cost_sum"] += r["cost"]
            slot["has_cost"] = True
    items = []
    for s in sorted(agg.values(), key=lambda x: (x["day"], x["tokens"]), reverse=True):
        items.append({
            "day": s["day"], "account": s["account"], "nickname": s["nickname"],
            "uid8": s["uid8"], "requests": s["requests"], "tokens": s["tokens"],
            "credit": round(s["credit"], 4),
            "cost": round(s["cost_sum"], 6) if s["has_cost"] else None,
        })
    return {"items": items[:500], "total": len(items), "truncated": len(items) > 500, "from": d0, "to": d1}


def _build_by_account_model(px, days=7, ui_realm=None, start=None, end=None):
    d0, d1 = _date_window(days, start, end)
    rows = _filter_rows(_load_usage_rows(px), ui_realm=ui_realm, start_day=d0, end_day=d1)
    alookup = _account_label_lookup(px)
    agg = {}
    for r in rows:
        if r["error"]:
            continue
        uid = r["account_uid"] or "unknown"
        model = r["model"] or "unknown"
        nick, uid8, label = alookup.get(uid, (uid[:8], uid[:8], uid[:8]))
        key = (uid, model)
        slot = agg.setdefault(key, {
            "account": label, "nickname": nick, "uid8": uid8, "model": model,
            "requests": 0, "tokens": 0, "credit": 0.0, "cost_sum": 0.0, "has_cost": False,
        })
        slot["requests"] += 1
        slot["tokens"] += r["total_tokens"]
        if r["credit"]:
            slot["credit"] += r["credit"]
        if r["cost"] is not None:
            slot["cost_sum"] += r["cost"]
            slot["has_cost"] = True
    items = []
    for s in sorted(agg.values(), key=lambda x: x["tokens"], reverse=True):
        items.append({
            "account": s["account"], "nickname": s["nickname"], "uid8": s["uid8"],
            "model": s["model"], "requests": s["requests"], "tokens": s["tokens"],
            "credit": round(s["credit"], 4),
            "cost": round(s["cost_sum"], 6) if s["has_cost"] else None,
        })
    return {"items": items[:500], "total": len(items), "truncated": len(items) > 500, "from": d0, "to": d1}


def _build_logs_page(px, query):
    rows = _load_usage_rows(px)
    knames = _key_name_lookup(px)
    alookup = _account_label_lookup(px)

    page, err_p = _parse_query_int(query, "page", 1, min_val=1)
    if err_p:
        raise ValueError(err_p)
    size, err_s = _parse_query_int(query, "size", 20, min_val=1, max_val=200)
    if err_s:
        raise ValueError(err_s)
    days_raw = (query.get("days") or [""])[0]
    realm_raw = (query.get("realm") or [""])[0]
    ui_realm = to_ui_realm(realm_raw) if realm_raw else None
    key_filter = (query.get("key_id") or [""])[0].strip()
    status_filter = (query.get("status") or [""])[0].strip().lower()
    model_filter = (query.get("model") or [""])[0].strip().lower()
    ip_filter = (query.get("ip") or [""])[0].strip().lower()
    acc_filter = (query.get("account") or [""])[0].strip().lower()
    trace_filter = (query.get("trace") or [""])[0].strip().lower()

    cutoff_ts = None
    if days_raw:
        try:
            d_n = int(days_raw)
            if d_n > 0:
                cutoff_ts = time.time() - d_n * 86400.0
        except ValueError:
            pass

    base_filtered = []
    # Iterate newest-first
    for r in reversed(rows):
        if cutoff_ts is not None and r["ts"] < cutoff_ts:
            continue
        if ui_realm and r["realm"] != ui_realm:
            continue
        if key_filter:
            rk = r["key_id_raw"]
            if rk != key_filter and str(key_int_id(rk)) != key_filter:
                continue
        if status_filter == "ok" and (r["error"] or not (200 <= r["status"] < 300)):
            continue
        if status_filter == "error" and (not r["error"] and 200 <= r["status"] < 300):
            continue
        if model_filter:
            m1 = (r["model"] or "").lower()
            m2 = (r["mapped_model"] or "").lower()
            if model_filter not in m1 and model_filter not in m2:
                continue
        if ip_filter and ip_filter not in (r["ip"] or "").lower():
            continue
        if acc_filter:
            uid = (r["account_uid"] or "").lower()
            if acc_filter == "none":
                if uid:
                    continue
            else:
                if not uid.startswith(acc_filter):
                    continue
        base_filtered.append(r)

    # Agent 调试统计汇总基于 trace 子筛选之前的基础查询结果，避免点选 0 条分面（如换号=0）后
    # 洞察条整体消失而无法二次点击取消，并保持各分面计数稳定便于直接切换。
    hit_all = miss_all = hit_sw = miss_sw = hit_st = miss_st = 0
    sw_cnt = tool_cnt = think_cnt = 0
    ttft_sum = ttft_n = 0
    def _has_thinking(row):
        return (row.get("output_reasoning_chars") or 0) > 0 or (row.get("reasoning_tokens") or 0) > 0

    for r in base_filtered:
        sw = int(r.get("account_switches") or 0) > 0
        if sw:
            sw_cnt += 1
        if r.get("output_has_tool_call"):
            tool_cnt += 1
        if _has_thinking(r):
            think_cnt += 1
        if r.get("first_token_ms") is not None and r["first_token_ms"] > 0:
            ttft_sum += int(r["first_token_ms"])
            ttft_n += 1
        h = r.get("cache_hit_tokens")
        m = r.get("cache_miss_tokens")
        if h is not None and m is not None and (h + m) > 0:
            hit_all += h
            miss_all += m
            if sw:
                hit_sw += h
                miss_sw += m
            else:
                hit_st += h
                miss_st += m

    def _rate_pct(h_v, m_v):
        tot = h_v + m_v
        return round(h_v * 100.0 / tot, 1) if tot > 0 else None

    agent_summary = {
        "total_requests": len(base_filtered),
        "cache_hit_rate": _rate_pct(hit_all, miss_all),
        "sticky_cache_hit_rate": _rate_pct(hit_st, miss_st),
        "switched_cache_hit_rate": _rate_pct(hit_sw, miss_sw),
        "switched_requests": sw_cnt,
        "tool_requests": tool_cnt,
        "thinking_requests": think_cnt,
        "avg_ttft_ms": int(round(ttft_sum / ttft_n)) if ttft_n > 0 else None,
    }

    if trace_filter == "tools":
        filtered = [r for r in base_filtered if r.get("output_has_tool_call")]
    elif trace_filter == "switched":
        filtered = [r for r in base_filtered if (r.get("account_switches") or 0) > 0]
    elif trace_filter == "thinking":
        filtered = [r for r in base_filtered if _has_thinking(r)]
    else:
        filtered = base_filtered

    total = len(filtered)
    start = (page - 1) * size
    slice_rows = filtered[start:start + size]

    items = []
    for r in slice_rows:
        uid = r["account_uid"]
        acc_label = alookup[uid][2] if uid in alookup else (uid[:8] if uid else None)
        rid = r["key_id_raw"]
        items.append({
            "id": r["id"],
            "ts": r["ts"],
            "key_id": key_int_id(rid) if rid else None,
            "key_name": knames.get(rid) or (rid or None),
            "ip": r["ip"] or "—",
            "model": r["model"],
            "mapped_model": r["mapped_model"],
            "effort": r["effort"],
            "channel": r["channel"],
            "status": r["status"],
            "prompt_tokens": r["prompt_tokens"],
            "completion_tokens": r["completion_tokens"],
            "cost": r["cost"],
            "latency_ms": r["latency_ms"],
            "first_token_ms": r["first_token_ms"],
            "first_frame_ms": None,
            "cache_hit_tokens": r["cache_hit_tokens"],
            "cache_miss_tokens": r["cache_miss_tokens"],
            "cache_write_tokens": None,
            "ua": r["ua"],
            "error": r["message"],
            "stream": r["stream"],
            "credit": r["credit"],
            "tokens_per_sec": r["tokens_per_sec"],
            "account": acc_label,
            "trace": {
                "protocol": r.get("protocol") or None,
                "route_strategy": r.get("route_strategy") or None,
                "route_rule": r.get("route_rule") or None,
                "session_affinity": r.get("session_affinity") or None,
                "realm_reason": r.get("realm_reason") or None,
                "attempts": r.get("attempts") or [],
                "account_switches": int(r.get("account_switches") or 0),
                "tool_call_count": int(r.get("tool_call_count") or 0),
                "tool_names": r.get("tool_names") or [],
                "output_has_tool_call": bool(r.get("output_has_tool_call")),
                "output_content_chars": int(r.get("output_content_chars") or 0),
                "output_reasoning_chars": int(r.get("output_reasoning_chars") or 0),
                "reasoning_tokens": int(r.get("reasoning_tokens") or 0),
                "output_finish_reason": r.get("output_finish_reason") or None,
                "gen_ms": r.get("gen_ms"),
            },
        })
    return {"total": total, "items": items, "agent_summary": agent_summary}


# ---------------------------------------------------------------------------
# Changelog Parser
# ---------------------------------------------------------------------------

def _parse_changelog(px):
    path = os.path.join(os.path.dirname(os.path.abspath(px.__file__)), "CHANGELOG.md")
    if not os.path.isfile(path):
        return {"available": False, "error": "CHANGELOG.md not found", "versions": [], "current": px.VERSION}
    versions = []
    cur_ver = None
    cur_sec = None
    total_versions = 0
    max_versions = 30
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                s = line.rstrip("\r\n")
                m_ver = re.match(r"^##\s+\[?([^\]\s]+)\]?\s*(?:[-—]\s*(.*))?$", s)
                if m_ver:
                    raw_ver = m_ver.group(1).strip()
                    is_unreleased = raw_ver.lower() in ("unreleased", "未发布")
                    if not is_unreleased and not re.match(r"^[vV]?\d+\.\d+(?:\.\d+)*$", raw_ver):
                        cur_ver = None
                        cur_sec = None
                        continue
                    total_versions += 1
                    if len(versions) >= max_versions:
                        cur_ver = None
                        cur_sec = None
                        continue
                    ver = raw_ver if is_unreleased else raw_ver.lstrip("vV")
                    date = (m_ver.group(2) or "").strip()
                    cur_ver = {
                        "version": ver,
                        "date": date,
                        "unreleased": is_unreleased,
                        "sections": [],
                    }
                    versions.append(cur_ver)
                    cur_sec = None
                    continue
                if not cur_ver:
                    continue
                m_sec = re.match(r"^###\s+(.+)$", s)
                if m_sec:
                    cur_sec = {"title": m_sec.group(1).strip(), "items": []}
                    cur_ver["sections"].append(cur_sec)
                    continue
                m_item = re.match(r"^(\s*)[-*]\s+(.+)$", s)
                if m_item:
                    if cur_sec is None:
                        cur_sec = {"title": "变更", "items": []}
                        cur_ver["sections"].append(cur_sec)
                    level = 1 if len(m_item.group(1)) >= 2 else 0
                    cur_sec["items"].append({"level": level, "text": m_item.group(2).strip()})
    except OSError as exc:
        return {"available": False, "error": str(exc), "versions": [], "current": px.VERSION}
    return {
        "available": True,
        "path": path,
        "total": total_versions,
        "versions": versions,
        "truncated": total_versions > len(versions),
        "current": px.VERSION,
    }


# ---------------------------------------------------------------------------
# Pricing Info Mapping
# ---------------------------------------------------------------------------

def _build_pricing_info(px):
    table = px.qoder_pricing.table(px.USAGE_DIR)
    overrides = px.qoder_pricing.load_overrides(px.USAGE_DIR)
    # Build raw override dict (human-editable JSON format for usage/pricing-overrides.json)
    raw_override = None
    ov_path = os.path.join(px.USAGE_DIR or "", "pricing-overrides.json")
    if os.path.isfile(ov_path):
        try:
            with open(ov_path, encoding="utf-8") as fh:
                loaded = json.load(fh)
            if isinstance(loaded, dict) and loaded:
                raw_override = loaded
        except Exception:
            raw_override = None
    if raw_override is None and overrides:
        raw_override = {
            k: {"in": v[0], "cached": v[1], "out": v[2]}
            for k, v in overrides.items()
        }

    # Resolve human display names from qoder_catalog (CN + INTL)
    display_map = {}
    try:
        display_map.update(px.qoder_catalog.display_names("cn") or {})
        display_map.update(px.qoder_catalog.display_names("intl") or {})
    except Exception:
        pass

    models = {}
    for k, rates in table.items():
        src = "builtin"
        if isinstance(rates, dict):
            p_in = rates.get("in", 0)
            p_ca = rates.get("cached", p_in)
            p_out = rates.get("out", 0)
            src = str(rates.get("source") or "builtin")
        elif isinstance(rates, (list, tuple)) and len(rates) == 3:
            p_in, p_ca, p_out = rates
        else:
            continue
        disp = str(display_map.get(k) or "").strip()
        models[k] = {
            "label": disp if (disp and disp.lower() != k.lower()) else "",
            "source": src,
            "cache_miss": {"peak": p_in, "off_peak": p_in},
            "cache_hit": {"peak": p_ca, "off_peak": p_ca},
            "output": {"peak": p_out, "off_peak": p_out},
        }
    return {
        "currency": "USD",
        "money_unit": "USD / 1M tokens",
        "versions": [{
            "effective_from": "builtin" if not overrides else "override",
            "verified_at": None,
            "source": "https://openrouter.ai/models",
            "source_note": "参考 OpenRouter 公布价（qoder_pricing.py），仅作等值估算参考，与 Qoder 官方积分消耗不是同一口径",
            "models": models,
            "peak_windows": [],
            "peak_days": [],
            "holiday_years": [],
            "overridden": bool(overrides),
            "age_days": None,
        }],
        "active": None,
        "is_peak_now": False,
        "override": raw_override,
        "has_override": bool(overrides),
        "missing_holiday_years": [],
        "stale_after_days": 365,
        "aliases": dict(getattr(px.qoder_pricing, "ALIASES", {})),
        "priced_models": sorted(models.keys()),
    }


# ---------------------------------------------------------------------------
# Main /api/* Request Dispatcher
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


_PROXY_FORWARD_HEADERS = ("Forwarded", "X-Forwarded-For", "X-Real-IP", "CF-Connecting-IP")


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
            return {} if allow_empty else None
        raw = handler.rfile.read(length)
    if not raw.strip():
        return {} if allow_empty else None
    try:
        parsed = json.loads(raw.decode("utf-8", "replace"))
    except ValueError as exc:
        raise BadRequestBody("invalid JSON body: %s" % exc)
    if expect_dict and not isinstance(parsed, dict):
        raise BadRequestBody("JSON body must be an object")
    return parsed


def _detail_error(handler, code, msg, close_connection=False):
    extra = {"Cache-Control": "no-store"}
    if close_connection:
        if hasattr(handler, "close_connection"):
            handler.close_connection = True
        extra["Connection"] = "close"
    handler._json(code, {"detail": msg, "error": {"message": msg, "code": code}},
                  extra_headers=extra)


_ACKED_RISKS_LOCK = threading.Lock()
_ACKED_RISKS = {}  # uid -> cool_until acknowledged

_UPDATE_CACHE_LOCK = threading.Lock()
_UPDATE_CACHE = {"at": 0.0, "data": None}

_UPDATE_JOB_LOCK = threading.Lock()
_UPDATE_JOB = {
    "running": False,
    "ok": None,
    "step": "",
    "mode": "",
    "from_version": "",
    "to_version": "",
    "logs": [],
    "started_at": None,
    "finished_at": None,
    "duration": None,
    "pid": None,
    "error": "",
    "restarting": False,
    "rolled_back": False,
    "touched": False,
}


def _update_status_file(px):
    log_dir = getattr(px, "LOG_DIR", "") or os.path.join(getattr(px, "APP_ROOT", ""), "logs")
    return os.path.join(log_dir, "update-status.json")


def _update_detect_mode(px):
    fn = getattr(px.qoder_updater, "detect_install_mode", None)
    if callable(fn):
        return fn(getattr(px, "APP_ROOT", ""))
    return "docker" if px.qoder_updater._in_container() else "source"


def _update_blocked_reasons(px, handler, info=None):
    reasons = []
    mode = _update_detect_mode(px)
    if getattr(px, "UPDATE_DISABLED", False):
        reasons.append("disabled")
    if mode == "docker":
        reasons.append("container")
    allow_remote_fn = getattr(px, "_update_allow_remote", None)
    allow_remote = bool(allow_remote_fn()) if callable(allow_remote_fn) else False
    if not allow_remote and not _is_direct_loopback(handler):
        reasons.append("remote")
    if isinstance(info, dict):
        if info.get("error"):
            reasons.append("lookup_failed")
        elif not info.get("has_update"):
            reasons.append("up_to_date")
        elif mode == "windows_installer" and not info.get("installer_ready", True):
            reasons.append("installer_missing")
    return (len(reasons) == 0, reasons, mode)


def _format_update_logs(raw_logs):
    out = []
    for item in (raw_logs or [])[-80:]:
        if isinstance(item, dict):
            msg = str(item.get("text") or item.get("msg") or "").strip()
            if not msg:
                continue
            out.append({
                "ts": item.get("ts") or item.get("at") or int(time.time()),
                "level": str(item.get("level") or "info"),
                "text": msg[:400],
            })
        else:
            msg = str(item or "").strip()
            if msg:
                out.append({"ts": int(time.time()), "level": "info", "text": msg[:400]})
    return out


def _sync_installer_exit(px):
    """Reconcile in-memory _UPDATE_JOB when an async Windows installer exits or times out."""
    status_file = _update_status_file(px)
    with _UPDATE_JOB_LOCK:
        if not (_UPDATE_JOB["touched"] and _UPDATE_JOB["running"]
                and _UPDATE_JOB["mode"] == "windows_installer"
                and _UPDATE_JOB["step"] == "launching_installer"):
            return
        started_at = _UPDATE_JOB.get("started_at")
    read_fn = getattr(px.qoder_updater, "read_persisted_status", None)
    persisted = read_fn(status_file) if callable(read_fn) else None
    if isinstance(persisted, dict) and persisted.get("running") is False:
        with _UPDATE_JOB_LOCK:
            if _UPDATE_JOB["running"] and _UPDATE_JOB["step"] == "launching_installer":
                _UPDATE_JOB["running"] = False
                _UPDATE_JOB["restarting"] = False
                _UPDATE_JOB["ok"] = bool(persisted.get("ok"))
                _UPDATE_JOB["step"] = str(persisted.get("step") or ("done" if persisted.get("ok") else "failed"))
                _UPDATE_JOB["error"] = str(persisted.get("error") or "")[:300]
                _UPDATE_JOB["rolled_back"] = bool(persisted.get("rolled_back"))
                fin = persisted.get("finished_at") or int(time.time())
                _UPDATE_JOB["finished_at"] = fin
                if isinstance(started_at, (int, float)):
                    _UPDATE_JOB["duration"] = max(0, int(fin - started_at))
                if persisted.get("logs"):
                    _UPDATE_JOB["logs"] = _format_update_logs(persisted.get("logs"))
        return
    proc = getattr(px.qoder_updater, "_STATE", {}).get("installer_proc")
    rc = None
    if proc is not None and callable(getattr(proc, "poll", None)):
        try:
            rc = proc.poll()
        except Exception:
            rc = None
    timed_out = isinstance(started_at, (int, float)) and (time.time() - float(started_at)) > 300
    if rc is not None or timed_out:
        with _UPDATE_JOB_LOCK:
            if _UPDATE_JOB["running"] and _UPDATE_JOB["step"] == "launching_installer":
                _UPDATE_JOB["running"] = False
                _UPDATE_JOB["restarting"] = False
                fin = int(time.time())
                _UPDATE_JOB["finished_at"] = fin
                if isinstance(started_at, (int, float)):
                    _UPDATE_JOB["duration"] = max(0, int(fin - started_at))
                if rc == 0:
                    _UPDATE_JOB["ok"] = True
                    _UPDATE_JOB["step"] = "done"
                else:
                    _UPDATE_JOB["ok"] = False
                    _UPDATE_JOB["step"] = "failed"
                    _UPDATE_JOB["error"] = (
                        "installer status timed out" if timed_out
                        else ("installer exited with code %s before restarting gateway" % rc)
                    )
                    _UPDATE_JOB["logs"].append({"ts": fin, "level": "error", "text": _UPDATE_JOB["error"]})


def _build_update_status_payload(px):
    _sync_installer_exit(px)
    mode = _update_detect_mode(px)
    in_container = bool(mode == "docker" or px.env_report().get("container"))
    status_file = _update_status_file(px)

    with _UPDATE_JOB_LOCK:
        job = dict(_UPDATE_JOB)
        job["logs"] = list(_UPDATE_JOB["logs"])

    persisted = None
    if not job["touched"]:
        read_fn = getattr(px.qoder_updater, "read_persisted_status", None)
        if callable(read_fn):
            persisted = read_fn(status_file)

    if isinstance(persisted, dict):
        running = bool(persisted.get("running"))
        ok = persisted.get("ok")
        step = str(persisted.get("step") or "")
        err = str(persisted.get("error") or "")
        to_ver = str(persisted.get("to") or persisted.get("version") or "").lstrip("vV")
        from_ver = str(persisted.get("from") or "").lstrip("vV")
        started_at = persisted.get("started_at")
        finished_at = persisted.get("finished_at")
        rolled_back = bool(persisted.get("rolled_back"))
        restarting = bool(persisted.get("restarting"))
        raw_logs = persisted.get("logs") or []

        cur_t = px.qoder_updater._version_tuple(px.VERSION)
        to_t = px.qoder_updater._version_tuple(to_ver) if to_ver else (0,)
        if running and to_ver and cur_t >= to_t:
            running = False
            ok = True
            step = "done"
            restarting = False
            finished_at = finished_at or int(time.time())
        elif running and isinstance(started_at, (int, float)) and (time.time() - float(started_at)) > 300:
            running = False
            ok = False
            step = "failed"
            restarting = False
            err = err or "installer status timed out"

        logs = _format_update_logs(raw_logs)
        duration = None
        if isinstance(started_at, (int, float)) and isinstance(finished_at, (int, float)):
            duration = max(0, int(finished_at - started_at))
        return {
            "available": not in_container and not getattr(px, "UPDATE_DISABLED", False),
            "in_container": in_container,
            "install_mode": str(persisted.get("mode") or mode),
            "can_update_upstream": False,
            "running": running,
            "ok": ok,
            "step": step,
            "logs": logs,
            "log_tail": "\n".join(x["text"] for x in logs[-20:]),
            "version": px.VERSION,
            "from_version": from_ver,
            "to_version": to_ver,
            "updater_found": True,
            "upstream_dir": px.ACCOUNTS_DIR,
            "started_at": started_at,
            "finished_at": finished_at,
            "duration": duration,
            "pid": persisted.get("pid"),
            "restarting": restarting,
            "rolled_back": rolled_back,
            "error": err,
        }

    logs = _format_update_logs(job["logs"])
    return {
        "available": not in_container and not getattr(px, "UPDATE_DISABLED", False),
        "in_container": in_container,
        "install_mode": job["mode"] or mode,
        "can_update_upstream": False,
        "running": bool(job["running"]),
        "ok": job["ok"],
        "step": str(job["step"] or ""),
        "logs": logs,
        "log_tail": "\n".join(x["text"] for x in logs[-20:]),
        "version": px.VERSION,
        "from_version": str(job["from_version"] or ""),
        "to_version": str(job["to_version"] or ""),
        "updater_found": True,
        "upstream_dir": px.ACCOUNTS_DIR,
        "started_at": job["started_at"],
        "finished_at": job["finished_at"],
        "duration": job["duration"],
        "pid": job["pid"],
        "restarting": bool(job["restarting"]),
        "rolled_back": bool(job["rolled_back"]),
        "error": str(job["error"] or ""),
    }


def _append_update_log(step, msg, level="info"):
    with _UPDATE_JOB_LOCK:
        if step:
            _UPDATE_JOB["step"] = step
        if msg:
            _UPDATE_JOB["logs"].append({"ts": int(time.time()), "level": level, "text": str(msg)[:400]})
            if len(_UPDATE_JOB["logs"]) > 100:
                _UPDATE_JOB["logs"] = _UPDATE_JOB["logs"][-100:]


def _run_system_update_job(px, install_mode, target_tag=None):
    status_file = _update_status_file(px)

    def _progress(msg):
        low = str(msg or "").lower()
        step = ""
        if "download" in low:
            step = "downloading"
        elif "sha256" in low or "verify" in low:
            step = "verifying"
        elif "extract" in low or "backup" in low or "replac" in low:
            step = "applying"
        elif "launch" in low:
            step = "launching_installer"
        elif "roll" in low:
            step = "rolling_back"
        elif "check" in low:
            step = "checking"
        _append_update_log(step, msg)

    started = time.time()
    try:
        if install_mode == "windows_installer":
            with px._UPDATE_LOCK:
                res = px.qoder_updater.apply_windows_installer_update(
                    px.APP_ROOT,
                    tag=target_tag,
                    progress=_progress,
                    status_file=status_file,
                    register_uninstall=True,
                )
            proc = res.get("_proc")
            ok = bool(res.get("ok"))
            noop = bool(res.get("noop"))
            restarting = bool(ok and not noop and res.get("restarting"))
            with _UPDATE_JOB_LOCK:
                _UPDATE_JOB["from_version"] = str(res.get("from") or px.VERSION)
                _UPDATE_JOB["to_version"] = str(res.get("to") or "")
                _UPDATE_JOB["pid"] = res.get("pid")
                _UPDATE_JOB["restarting"] = restarting
                if ok and noop:
                    _UPDATE_JOB["running"] = False
                    _UPDATE_JOB["ok"] = True
                    _UPDATE_JOB["step"] = "done"
                    _UPDATE_JOB["finished_at"] = int(time.time())
                    _UPDATE_JOB["duration"] = max(0, int(time.time() - started))
                    _UPDATE_JOB["logs"].append({"ts": int(time.time()), "level": "info", "text": "Already up to date"})
                elif ok:
                    _UPDATE_JOB["running"] = True
                    _UPDATE_JOB["ok"] = None
                    _UPDATE_JOB["step"] = "launching_installer"
                    _UPDATE_JOB["logs"].append({
                        "ts": int(time.time()),
                        "level": "info",
                        "text": "Installer launched; desktop app and gateway are restarting",
                    })
                else:
                    _UPDATE_JOB["running"] = False
                    _UPDATE_JOB["ok"] = False
                    _UPDATE_JOB["step"] = "failed"
                    _UPDATE_JOB["error"] = str(res.get("error") or "update failed")[:300]
                    _UPDATE_JOB["finished_at"] = int(time.time())
                    _UPDATE_JOB["duration"] = max(0, int(time.time() - started))
                    _UPDATE_JOB["logs"].append({"ts": int(time.time()), "level": "error", "text": _UPDATE_JOB["error"]})
            if not ok:
                px.qoder_updater.write_persisted_status(status_file, {
                    "ok": False, "running": False, "step": "failed", "mode": install_mode,
                    "from": px.VERSION, "to": str(res.get("to") or ""),
                    "started_at": int(started), "finished_at": int(time.time()),
                    "error": str(res.get("error") or "update failed")[:300],
                    "rolled_back": bool(res.get("rolled_back")),
                    "logs": [x.get("text") or x.get("msg") or "" for x in _UPDATE_JOB["logs"][-40:]],
                })
            elif restarting and proc is not None:
                def _watch_installer():
                    # Wait briefly so client observes launching_installer and early validation errors
                    # don't kill a live gateway; if installer stays alive waiting on --wait-pid,
                    # shut down the gateway gracefully instead of waiting for Process.Kill().
                    for _ in range(15):
                        time.sleep(0.1)
                        if proc.poll() is not None:
                            _sync_installer_exit(px)
                            return
                    sched_fn = getattr(px, "schedule_shutdown", None)
                    if callable(sched_fn) and getattr(px, "_ACTIVE_SERVER", None) is not None:
                        try:
                            sched_fn(delay=0.2)
                        except Exception:
                            pass
                threading.Thread(target=_watch_installer, name="qd-installer-watch", daemon=True).start()
            return

        # Source / portable tarball hot-update + gateway restart
        with px._UPDATE_LOCK:
            res = px.qoder_updater.apply_update(px.APP_ROOT, tag=target_tag, progress=_progress)
        ok = bool(res.get("ok"))
        noop = bool(res.get("noop"))
        restarted = False
        if ok and not noop:
            _append_update_log("restarting", "Scheduling gateway restart")
            px.qoder_updater.write_persisted_status(status_file, {
                "ok": None, "running": True, "step": "restarting", "mode": install_mode,
                "from": str(res.get("from") or px.VERSION),
                "to": str(res.get("to") or ""),
                "version": str(res.get("to") or ""),
                "started_at": int(started), "restarting": True, "error": "",
                "logs": [x.get("text") or x.get("msg") or "" for x in _UPDATE_JOB["logs"][-40:]],
            })
            restarted = bool(px.qoder_updater.schedule_restart(px._LAUNCH_ARGV, delay=1.5))

        with _UPDATE_JOB_LOCK:
            _UPDATE_JOB["from_version"] = str(res.get("from") or px.VERSION)
            _UPDATE_JOB["to_version"] = str(res.get("to") or "")
            _UPDATE_JOB["restarting"] = restarted
            _UPDATE_JOB["rolled_back"] = bool(res.get("rolled_back"))
            if ok and noop:
                _UPDATE_JOB["running"] = False
                _UPDATE_JOB["ok"] = True
                _UPDATE_JOB["step"] = "done"
                _UPDATE_JOB["finished_at"] = int(time.time())
                _UPDATE_JOB["duration"] = max(0, int(time.time() - started))
            elif ok:
                _UPDATE_JOB["running"] = restarted
                _UPDATE_JOB["ok"] = None if restarted else True
                _UPDATE_JOB["step"] = "restarting" if restarted else "done"
                if not restarted:
                    _UPDATE_JOB["finished_at"] = int(time.time())
                    _UPDATE_JOB["duration"] = max(0, int(time.time() - started))
            else:
                _UPDATE_JOB["running"] = False
                _UPDATE_JOB["ok"] = False
                _UPDATE_JOB["step"] = "failed"
                _UPDATE_JOB["error"] = str(res.get("error") or "update failed")[:300]
                _UPDATE_JOB["finished_at"] = int(time.time())
                _UPDATE_JOB["duration"] = max(0, int(time.time() - started))
                _UPDATE_JOB["logs"].append({"ts": int(time.time()), "level": "error", "text": _UPDATE_JOB["error"]})
        if not ok:
            px.qoder_updater.write_persisted_status(status_file, {
                "ok": False, "running": False, "step": "failed", "mode": install_mode,
                "from": px.VERSION, "to": str(res.get("to") or ""),
                "started_at": int(started), "finished_at": int(time.time()),
                "error": str(res.get("error") or "update failed")[:300],
                "rolled_back": bool(res.get("rolled_back")),
                "logs": [x.get("text") or x.get("msg") or "" for x in _UPDATE_JOB["logs"][-40:]],
            })
    except Exception as exc:
        err = str(exc)[:300]
        with _UPDATE_JOB_LOCK:
            _UPDATE_JOB["running"] = False
            _UPDATE_JOB["ok"] = False
            _UPDATE_JOB["step"] = "failed"
            _UPDATE_JOB["error"] = err
            _UPDATE_JOB["finished_at"] = int(time.time())
            _UPDATE_JOB["duration"] = max(0, int(time.time() - started))
            _UPDATE_JOB["logs"].append({"ts": int(time.time()), "level": "error", "text": err})
        try:
            px.qoder_updater.write_persisted_status(status_file, {
                "ok": False, "running": False, "step": "failed", "mode": install_mode,
                "from": px.VERSION, "to": "",
                "started_at": int(started), "finished_at": int(time.time()),
                "error": err, "rolled_back": False,
                "logs": [x.get("text") or x.get("msg") or "" for x in _UPDATE_JOB["logs"][-40:]],
            })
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
            return []
        raw = handler.rfile.read(length)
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


def _format_scheduler_status(px):
    if not px.SCHEDULER:
        return {"enabled": False}
    st = dict(px.SCHEDULER.status() or {})
    if "next_run" not in st and st.get("next_run_time"):
        st["next_run"] = st["next_run_time"]
    return st


def handle_api(px, handler, method, path, query):
    """Handle all `/api/*` requests for the WorkBuddy-style Next.js WebUI.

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
    # ── 1. Public Auth endpoints ──────────────────────────────────────────
    if path == "/api/me" and method == "GET":
        if not handler._panel_ok():
            _detail_error(handler, 401, "未登录或会话已过期")
            return True
        handler._json(200, {"username": "admin", "role": "admin"},
                      extra_headers={"Cache-Control": "no-store"})
        return True

    if path == "/api/login" and method == "POST":
        if px.qoder_settings.panel_password_is_default(px.ACCOUNTS_DIR):
            _detail_error(
                handler, 403,
                "面板未设置密码：请先在终端运行 python qoder_proxy.py --set-panel-password",
            )
            return True
        try:
            body = _read_json_body(handler) or {}
        except BadRequestBody as exc:
            _detail_error(handler, exc.status, "JSON 格式错误: %s" % exc, close_connection=exc.close_connection)
            return True
        except Exception as exc:
            _detail_error(handler, 400, "JSON 格式错误: %s" % exc)
            return True

        client_ip = handler.client_address[0]
        now = time.time()
        reserve = getattr(px, "_reserve_login_slot", None)
        finish = getattr(px, "_finish_login_slot", None)
        if callable(reserve) and callable(finish):
            allowed, wait_sec = reserve(client_ip, now)
            if not allowed:
                _detail_error(handler, 429, "登录尝试过多，请等待 %d 秒" % max(1, wait_sec))
                return True
            binding = ""
            completed = False
            try:
                binding = px.qoder_settings.verified_panel_password_binding(
                    px.ACCOUNTS_DIR, body.get("password"))
                completed = True
            finally:
                finish(client_ip, bool(binding), now, record_failure=completed)
            if not binding:
                time.sleep(0.5)
                _detail_error(handler, 401, "面板密码不正确")
                return True
        else:
            with px._login_lock:
                px._prune_login_attempts(now)
                attempts = [t for t in px._login_attempts.get(client_ip, []) if now - t < 60]
                px._login_attempts[client_ip] = attempts
                if len(attempts) >= 5:
                    wait_sec = max(1, int(60 - (now - attempts[0])))
                    _detail_error(handler, 429, "登录尝试过多，请等待 %d 秒" % wait_sec)
                    return True
            binding = px.qoder_settings.verified_panel_password_binding(
                px.ACCOUNTS_DIR, body.get("password"))
            if not binding:
                with px._login_lock:
                    px._login_attempts.setdefault(client_ip, []).append(now)
                time.sleep(0.5)
                _detail_error(handler, 401, "面板密码不正确")
                return True
            with px._login_lock:
                px._login_attempts.pop(client_ip, None)

        token = px.PANEL.create(binding)
        sec_cookie = _is_cookie_secure(px)
        handler._json(
            200,
            {"ok": True, "username": str(body.get("username") or "admin").strip() or "admin", "role": "admin"},
            extra_headers={
                "Cache-Control": "no-store",
                "Set-Cookie": _cookie_header(token, secure=sec_cookie),
            },
        )
        return True

    # ── 2. All other /api/* require panel session ─────────────────────────
    if not handler._panel_ok():
        _detail_error(handler, 401, "panel password required")
        return True

    if path == "/api/logout" and method == "POST":
        tok = handler._panel_token()
        if tok and getattr(px, "PANEL", None) is not None:
            try:
                revoked = px.PANEL.revoke(tok)
            except OSError as exc:
                _detail_error(handler, 500, "退出会话落盘失败: %s" % exc)
                return True
            if revoked is False:
                _detail_error(handler, 401, "panel password required")
                return True
        sec_cookie = _is_cookie_secure(px)
        handler._json(
            200, {"ok": True},
            extra_headers={
                "Cache-Control": "no-store",
                "Set-Cookie": _cookie_header("", secure=sec_cookie),
            },
        )
        return True

    if path == "/api/sessions/revoke" and method == "POST":
        if px.PANEL.revoke_all() is False:
            _detail_error(handler, 500, "吊销全部会话落盘失败，请稍后重试")
            return True
        sec_cookie = _is_cookie_secure(px)
        handler._json(
            200, {"ok": True, "relogin_required": True},
            extra_headers={
                "Cache-Control": "no-store",
                "Set-Cookie": _cookie_header("", secure=sec_cookie),
            },
        )
        return True

    if path == "/api/panel/password" and method == "POST":
        try:
            body = _read_json_body(handler) or {}
        except Exception as exc:
            _detail_error(handler, 400, str(exc))
            return True
        client_ip = (getattr(handler, "client_address", None) or ("127.0.0.1", 0))[0]
        now = time.time()
        reserve = getattr(px, "_reserve_login_slot", None)
        finish = getattr(px, "_finish_login_slot", None)
        if callable(reserve) and callable(finish):
            allowed, wait_sec = reserve(client_ip, now)
            if not allowed:
                _detail_error(handler, 429, "密码尝试过多，请等待 %d 秒" % max(1, wait_sec))
                return True
            current = ""
            completed = False
            try:
                current = px.qoder_settings.verified_panel_password_binding(
                    px.ACCOUNTS_DIR, body.get("current"))
                completed = True
            finally:
                finish(client_ip, bool(current), now, record_failure=completed)
            if not current:
                time.sleep(0.5)
                _detail_error(handler, 403, "当前密码不正确")
                return True
        elif hasattr(px, "_login_lock") and hasattr(px, "_login_attempts"):
            with px._login_lock:
                if hasattr(px, "_prune_login_attempts"):
                    px._prune_login_attempts(now)
                attempts = [t for t in px._login_attempts.get(client_ip, []) if now - t < 60]
                px._login_attempts[client_ip] = attempts
                if len(attempts) >= 5:
                    wait_sec = max(1, int(60 - (now - attempts[0])))
                    _detail_error(handler, 429, "密码尝试过多，请等待 %d 秒" % wait_sec)
                    return True
            current = px.qoder_settings.verified_panel_password_binding(
                px.ACCOUNTS_DIR, body.get("current"))
            if not current:
                with px._login_lock:
                    px._login_attempts.setdefault(client_ip, []).append(now)
                time.sleep(0.5)
                _detail_error(handler, 403, "当前密码不正确")
                return True
            with px._login_lock:
                px._login_attempts.pop(client_ip, None)
        else:
            current = px.qoder_settings.verified_panel_password_binding(
                px.ACCOUNTS_DIR, body.get("current"))
            if not current:
                _detail_error(handler, 403, "当前密码不正确")
                return True
        try:
            binding = px.qoder_settings.set_panel_password(
                px.ACCOUNTS_DIR, body.get("new"), expected_binding=current)
        except ValueError as exc:
            _detail_error(handler, 400, str(exc))
            return True
        except OSError as exc:
            _detail_error(handler, 500, str(exc))
            return True
        token = px.PANEL.create(binding)
        sec_cookie = _is_cookie_secure(px)
        handler._json(
            200, {"ok": True},
            extra_headers={
                "Cache-Control": "no-store",
                "Set-Cookie": _cookie_header(token, secure=sec_cookie),
            },
        )
        return True

    # ── 3. Upstreams & Status ─────────────────────────────────────────────
    if path == "/api/upstreams":
        if method == "GET":
            keys = px.configured_keys()
            handler._json(200, {
                "items": [{
                    "id": None,
                    "name": "qoder2api",
                    "base_url": "http://127.0.0.1:%s" % getattr(px, "PORT", 8790),
                    "has_key": bool(px.API_KEY or keys),
                    "api_key_masked": (px.API_KEY[:4] + "******") if px.API_KEY else "",
                    "note": "内置 Qoder 双区反代网关（CN / INTL）",
                    "enabled": True,
                    "is_default": True,
                    "auth_dir": px.ACCOUNTS_DIR,
                    "container": "",
                    "bound_keys": len(keys),
                }]
            })
            return True
        if method == "POST":
            _detail_error(handler, 400, "qoder2api 内置统一双区账号池，无需额外添加外部上游分组")
            return True

    if re.match(r"^/api/upstreams/[^/]+(?:/probe)?$", path):
        if path.endswith("/probe") and method == "POST":
            handler._json(200, {"ok": True, "message": "内置 qoder2api 网关在线"})
            return True
        if method in ("PATCH", "DELETE"):
            _detail_error(handler, 400, "默认内置上游分组不支持修改或删除")
            return True

    if path == "/api/upstream/status" and method == "GET":
        cn_c = _pool_counts_for(px, "cn")
        gl_c = _pool_counts_for(px, "global")
        all_c = {k: cn_c[k] + gl_c[k] for k in cn_c}
        rows = _load_usage_rows(px)
        ustats = _account_usage_counts(rows)
        cmap = _account_checkin_today_map(px)
        accs = [_map_account(px, a, ustats, cmap) for a in _pool_accounts(px)]
        tg_mode, _eff_limit = _effective_per_account_limit(px)
        sticky = 0
        try:
            if px._PREFIX_SESSION_CACHE is not None and hasattr(px._PREFIX_SESSION_CACHE, "size"):
                sticky = int(px._PREFIX_SESSION_CACHE.size())
            elif px._PREFIX_SESSION_CACHE is not None and hasattr(px._PREFIX_SESSION_CACHE, "_entries"):
                sticky = len(px._PREFIX_SESSION_CACHE._entries)
        except Exception:
            pass
        handler._json(200, {
            "connected": True,
            "accounts": accs,
            "total": all_c["total"],
            "healthy": all_c["healthy"],
            "cooling": all_c["cooling"],
            "disabled": all_c["disabled"],
            "in_flight_full": all_c["in_flight_full"],
            "realm_totals": {"cn": cn_c, "global": gl_c},
            "redis_mode": "guard:%s" % tg_mode,
            "sticky_sessions": sticky,
        })
        return True

    if path == "/api/upstream/reload-state" and method == "GET":
        handler._json(200, {
            "running": False, "pending": False, "last_at": int(px.STARTED_AT),
            "last_ok": True, "last_message": "", "restart_count": 0,
        })
        return True

    if path == "/api/upstream/logs" and method == "GET":
        limit = max(1, min(2000, int((query.get("limit") or ["200"])[0] or 200)))
        data = px.get_logs(limit=limit)
        lines = ["[%s] [%s] [%s] %s" % (x["ts"], x["level"], x["tag"], x["msg"]) for x in data.get("logs") or []]
        handler._json(200, {"available": True, "lines": lines, "total": len(lines)})
        return True

    if path == "/api/restart" and method == "POST":
        handler._json(200, {"ok": True, "message": "qoder2api 配置均已热生效，无需重启"})
        return True

    # ── 4. Accounts ───────────────────────────────────────────────────────
    if path == "/api/proxies" and method == "GET":
        handler._json(200, {"routes": [], "default": ""})
        return True

    if path == "/api/accounts/admin-api-status" and method == "GET":
        handler._json(200, {"enabled": True})
        return True

    if path == "/api/account-risk" and method == "GET":
        realm_q = (query.get("realm") or [""])[0]
        ui_r_filter = to_ui_realm(realm_q) if realm_q else None
        inc_ack = str((query.get("include_acknowledged") or ["false"])[0]).lower() in ("1", "true", "yes")
        items = []
        now = time.time()
        with _ACKED_RISKS_LOCK:
            acked_snap = dict(_ACKED_RISKS)
        for a in _pool_accounts(px):
            acc_ui_r = to_ui_realm(getattr(a, "realm", "cn"))
            if ui_r_filter and acc_ui_r != ui_r_filter:
                continue
            err = str(getattr(a, "last_error", "") or "")
            if err.startswith("手动冷却:"):
                continue
            cool_until = _parse_epoch(getattr(a, "cooldown_until", None)) or 0
            breaker_until = _parse_epoch(getattr(a, "breaker_until", None)) or 0
            balance_until = _parse_epoch(getattr(a, "balance_until", None)) or 0
            eff_until = max(cool_until, breaker_until, balance_until)
            if eff_until > now and (err or breaker_until > now or balance_until > now):
                is_acked = abs(acked_snap.get(a.uid, 0) - int(eff_until)) <= 2
                if is_acked and not inc_ack:
                    continue
                if balance_until > now:
                    http_code, kind = 402, "balance"
                    msg = err or "账号余额不足，已暂停至下次刷新"
                elif breaker_until > now:
                    http_code, kind = 502, "breaker"
                    msg = err or "连续硬错误触发熔断冷却"
                else:
                    http_code = 429 if ("429" in err or "rate" in err.lower() or "limit" in err.lower()) else 500
                    kind = "cooldown"
                    msg = err
                items.append({
                    "id": a.uid,
                    "group": str(getattr(a, "group", "") or ""),
                    "uid": a.uid,
                    "nickname": a.nickname or a.uid[:8],
                    "note": str(getattr(a, "note", "") or ""),
                    "realm": acc_ui_r,
                    "file": a.uid,
                    "operation": "proxy",
                    "http_status": http_code,
                    "ts": int(now),
                    "historical": False,
                    "acknowledged": is_acked,
                    "paused": True,
                    "action_error": "",
                    "pause_until": int(eff_until),
                    "kind": kind,
                    "status": "paused",
                    "message": msg,
                    "detail": msg,
                    "detail_cn": msg,
                    "until": int(eff_until),
                    "retry_after_sec": max(0, int(eff_until - now)),
                    "failures": max(1, int(getattr(a, "fails", 0) or 1)),
                    "needs_review": True,
                    "severity": "error" if http_code in (401, 402, 403) else "warning",
                    "updated_at": int(now),
                })
        handler._json(200, {"items": items, "failed_groups": [], "total": len(items)})
        return True

    m_risk = re.match(r"^/api/account-risk/([^/]+)/(acknowledge|resume)$", path)
    if m_risk and method == "POST":
        rid = urllib.parse.unquote(m_risk.group(1))
        act = m_risk.group(2)
        acc = px.POOL.get(rid) if px.POOL else None
        if not acc:
            _detail_error(handler, 404, "账号不存在: %s" % rid)
            return True
        if act == "acknowledge":
            eff_until = int(max(
                _parse_epoch(getattr(acc, "cooldown_until", None)) or 0,
                _parse_epoch(getattr(acc, "breaker_until", None)) or 0,
                _parse_epoch(getattr(acc, "balance_until", None)) or 0,
            ))
            with _ACKED_RISKS_LOCK:
                _ACKED_RISKS[acc.uid] = eff_until
            handler._json(200, {"ok": True})
            return True
        # resume
        _clear_account_runtime_penalties(acc)
        acc.save(px.ACCOUNTS_DIR)
        with _ACKED_RISKS_LOCK:
            _ACKED_RISKS.pop(acc.uid, None)
        handler._json(200, {"ok": True})
        return True

    if path == "/api/accounts" and method == "GET":
        rows = _load_usage_rows(px)
        ustats = _account_usage_counts(rows)
        cmap = _account_checkin_today_map(px)
        accs = [_map_account(px, a, ustats, cmap) for a in _pool_accounts(px)]
        handler._json(200, {
            "total": len(accs),
            "accounts": accs,
            "pool_synced": len(accs),
            "pool_available": True,
            "upstream": {"id": None, "name": "qoder2api", "is_default": True},
            "auth_dir": px.ACCOUNTS_DIR,
            "manageable": True,
        })
        return True

    if path == "/api/accounts/order":
        if method == "GET":
            handler._json(200, {"order": _load_account_order(px)})
            return True
        if method == "PUT":
            body = _read_json_body(handler) or {}
            raw_order = body.get("order") if isinstance(body, dict) else []
            saved = _save_account_order(px, raw_order)
            handler._json(200, {"order": saved})
            return True

    if path == "/api/accounts/export" and method == "GET":
        qr_exp = to_qoder_realm((query.get("realm") or [""])[0])
        doc = px.qoder_accounts.build_export_document(
            _pool_accounts(px), realm=qr_exp, include_secrets=False)
        body = json.dumps(doc, ensure_ascii=False, indent=2).encode("utf-8")
        handler.send_response(200)
        handler.send_header("Content-Type", "application/json; charset=utf-8")
        handler.send_header("Content-Disposition", 'attachment; filename="qoder-accounts.json"')
        handler.send_header("Content-Length", str(len(body)))
        handler.end_headers()
        handler.wfile.write(body)
        return True

    if path == "/api/accounts/upload" and method == "POST":
        overwrite = str((query.get("overwrite") or ["false"])[0]).lower() in ("1", "true", "yes")
        uploaded_files = _parse_multipart_files(handler)
        if not uploaded_files:
            _detail_error(handler, 400, "未收到任何 JSON 文件")
            return True
        added = []
        overwritten = []
        rejected = []
        failed = []
        for fname, payload_bytes in uploaded_files:
            try:
                blob = json.loads(payload_bytes.decode("utf-8", "replace"))
            except Exception as exc:
                failed.append({"file": fname, "message": "JSON 解析失败: %s" % exc})
                continue
            rows, problem = px.qoder_accounts._coerce_account_rows(blob)
            if problem:
                rejected.append({"file": fname, "message": problem})
                continue
            try:
                report = px.POOL.import_rows(rows, overwrite=overwrite)
            except Exception as exc:
                failed.append({"file": fname, "message": str(exc)})
                continue
            for item in (report.get("added") or []):
                uid = item.get("uid") if isinstance(item, dict) else str(item)
                added.append({"file": fname, "uid": uid, "updated": False})
            for item in (report.get("updated") or []):
                uid = item.get("uid") if isinstance(item, dict) else str(item)
                overwritten.append({"file": fname, "uid": uid, "updated": True})
            for item in (report.get("skipped") or []):
                uid = item.get("uid") if isinstance(item, dict) else str(item)
                reason = (item.get("reason") if isinstance(item, dict) else "") or "已存在（未勾选覆盖）"
                rejected.append({"file": fname, "uid": uid, "message": reason})
            for item in (report.get("invalid") or []):
                msg = (item.get("error") or item.get("reason")) if isinstance(item, dict) else str(item)
                rejected.append({"file": fname, "message": msg or "凭证无效"})
        handler._json(200, {
            "ok": bool(added or overwritten),
            "uploaded": added + overwritten,
            "added": added,
            "overwritten": overwritten,
            "rejected": rejected,
            "failed": failed,
        })
        return True

    if path == "/api/auth/start" and method == "POST":
        body = _read_json_body(handler) or {}
        qr = to_qoder_realm(body.get("realm")) or px.CURRENT_REALM or "cn"
        platform = str(body.get("platform") or "CLI")
        target_uid = str(body.get("uid") or body.get("target_uid") or "").strip()
        try:
            started = px.POOL.start_login(realm=qr, platform=platform, vpc=body.get("vpc"))
        except Exception as exc:
            _detail_error(handler, 502, "启动 OAuth 授权失败: %s" % exc)
            return True
        state_val = started.get("state") or ""
        if state_val and target_uid:
            now_s = time.time()
            with _OAUTH_TARGETS_LOCK:
                for k in list(_OAUTH_TARGETS.keys()):
                    if now_s - _OAUTH_TARGETS[k].get("ts", 0) > 1800:
                        _OAUTH_TARGETS.pop(k, None)
                _OAUTH_TARGETS[state_val] = {"uid": target_uid, "ts": now_s}
        auth_url = (started.get("authUrl")
                    or started.get("verification_uri_complete")
                    or started.get("verification_uri")
                    or started.get("auth_url")
                    or started.get("url") or "")
        handler._json(200, {
            "state": state_val,
            "authUrl": auth_url,
            "user_code": started.get("user_code") or "",
            "verification_uri": started.get("verification_uri") or auth_url,
            "expires_in": started.get("expires_in") or 300,
            "realm": to_ui_realm(qr),
        })
        return True

    if path == "/api/auth/poll" and method in ("GET", "POST"):
        if method == "GET":
            state = str((query.get("state") or [""])[0])
            req_realm = (query.get("realm") or ["cn"])[0]
        else:
            body = _read_json_body(handler) or {}
            state = str(body.get("state") or "")
            req_realm = body.get("realm") or "cn"
        with _OAUTH_TARGETS_LOCK:
            peek_expected = (_OAUTH_TARGETS.get(state) or {}).get("uid") or ""
        if peek_expected:
            try:
                res = px.POOL.poll_login(state, expected_uid=peek_expected) or {}
            except TypeError:
                res = px.POOL.poll_login(state) or {}
        else:
            res = px.POOL.poll_login(state) or {}
        st = str(res.get("status") or "pending").lower()
        detail_msg = str(res.get("message") or res.get("error") or "").strip()
        if st == "account_mismatch":
            acc = res.get("account") or {}
            got_uid = str(res.get("got_uid") or acc.get("uid") or "")
            with _OAUTH_TARGETS_LOCK:
                expected_info = _OAUTH_TARGETS.pop(state, None)
            expected_uid = str(res.get("expected_uid") or (expected_info or {}).get("uid") or peek_expected)
            handler._json(200, {
                "status": "account_mismatch",
                "uid": got_uid,
                "expected_uid": expected_uid,
                "nickname": acc.get("nickname") or "",
                "realm": to_ui_realm(acc.get("realm") or req_realm or "cn"),
                "message": "授权的账号（%s）与待重新登录的目标账号（%s）不一致，请切换账号后重试" % (
                    acc.get("nickname") or got_uid[:8], expected_uid[:8]),
            })
            return True
        if st in ("ok", "success", "done", "completed"):
            acc = res.get("account") or {}
            got_uid = str(acc.get("uid") or "")
            with _OAUTH_TARGETS_LOCK:
                expected_info = _OAUTH_TARGETS.pop(state, None)
            expected_uid = str((expected_info or {}).get("uid") or "")
            if expected_uid and got_uid and got_uid != expected_uid:
                handler._json(200, {
                    "status": "account_mismatch",
                    "uid": got_uid,
                    "expected_uid": expected_uid,
                    "nickname": acc.get("nickname") or "",
                    "realm": to_ui_realm(acc.get("realm") or req_realm or "cn"),
                    "message": "授权的账号（%s）与待重新登录的目标账号（%s）不一致，请切换账号后重试" % (
                        acc.get("nickname") or got_uid[:8], expected_uid[:8]),
                })
                return True
            handler._json(200, {
                "status": "success",
                "uid": got_uid,
                "nickname": acc.get("nickname") or "",
                "realm": to_ui_realm(acc.get("realm") or req_realm or "cn"),
                "updated": bool(res.get("updated")),
                "message": "登录成功",
            })
            return True
        if st in ("expired", "timeout"):
            with _OAUTH_TARGETS_LOCK:
                _OAUTH_TARGETS.pop(state, None)
            handler._json(200, {"status": "expired", "message": detail_msg or "授权已过期"})
            return True
        if st in ("invalid", "not_found", "cancelled", "unknown"):
            with _OAUTH_TARGETS_LOCK:
                _OAUTH_TARGETS.pop(state, None)
            handler._json(200, {"status": "invalid", "message": detail_msg or "授权会话无效或已重置，请重新获取"})
            return True
        if st == "error":
            with _OAUTH_TARGETS_LOCK:
                _OAUTH_TARGETS.pop(state, None)
            handler._json(200, {"status": "error", "message": detail_msg or "授权失败"})
            return True
        handler._json(200, {"status": "waiting"})
        return True

    if path == "/api/accounts/import-pat" and method == "POST":
        body = _read_json_body(handler) or {}
        pat = str(body.get("pat") or "").strip()
        qr = to_qoder_realm(body.get("realm")) or px.CURRENT_REALM or "cn"
        if not pat:
            _detail_error(handler, 400, "请输入 Personal Access Token (PAT)")
            return True
        try:
            acc = px.POOL.import_pat(pat, realm=qr, vpc=body.get("vpc"))
        except Exception as exc:
            _detail_error(handler, 400, "PAT 导入失败: %s" % exc)
            return True
        handler._json(200, {"ok": True, "uid": acc.uid, "nickname": acc.nickname, "realm": to_ui_realm(acc.realm)})
        return True

    if path == "/api/accounts/import-desktop" and method == "POST":
        if not _is_direct_loopback(handler):
            _detail_error(handler, 403, "仅允许本机回环扫描或导入本机客户端凭证")
            return True
        body = _read_json_body(handler) or {}
        target_path = body.get("path")
        if target_path:
            qr = to_qoder_realm(body.get("realm")) if body.get("realm") else None
            try:
                acc = px.qoder_accounts.import_desktop_credential(path=target_path, realm=qr)
            except Exception as exc:
                _detail_error(handler, 400, "导入失败: %s" % exc)
                return True
            handler._json(200, {"ok": True, "imported": [acc.public()]})
            return True
        if body.get("all"):
            try:
                imported = px.qoder_accounts.import_desktop_credential()
            except Exception as exc:
                _detail_error(handler, 400, "批量导入失败: %s" % exc)
                return True
            handler._json(200, {"ok": True, "imported": [a.public() for a in imported]})
            return True
        try:
            raw_detected = px.qoder_accounts.scan_desktop_credentials()
        except Exception:
            raw_detected = []
        detected = [
            item for item in raw_detected
            if isinstance(item, dict) and item.get("readable") and item.get("valid")
        ]
        pool_uids = [a.uid for a in _pool_accounts(px)]
        handler._json(200, {"detected": detected, "pool_uids": pool_uids})
        return True

    if path == "/api/accounts/refresh-credits" and method == "POST":
        body = _read_json_body(handler, allow_empty=True) or {}
        force = str((query.get("force") or ["false"])[0]).lower() in ("1", "true", "yes")
        target_file = str((query.get("file") or [""])[0]).strip()
        realm_raw = str((query.get("realm") or [body.get("realm") if isinstance(body, dict) else ""])[0] or "").strip()
        want_qr = to_qoder_realm(realm_raw) if realm_raw else None
        if target_file:
            one = px.POOL.get(target_file) if px.POOL else None
            accs = [one] if one else []
        else:
            accs = _pool_accounts(px)
            if want_qr:
                accs = [a for a in accs if getattr(a, "realm", "cn") == want_qr]
        credits_map = {}
        meta_map = {}
        failed = []
        succeeded = 0
        for a in accs:
            refreshed_live = False
            if force:
                if getattr(a, "enabled", True) and getattr(a, "access_token", ""):
                    try:
                        res = a.fetch_credits()
                        if isinstance(res, dict) and res.get("ok"):
                            refreshed_live = True
                            if px.CREDITS_USAGE_REFRESHER is not None:
                                px.CREDITS_USAGE_REFRESHER.mark_manual(a.uid)
                        else:
                            err_msg = (res.get("error") or res.get("msg") or "") if isinstance(res, dict) else ""
                            label = a.nickname or a.uid[:8]
                            failed.append("%s: %s" % (label, str(err_msg)[:100]) if err_msg else label)
                    except Exception as exc:
                        failed.append("%s: %s" % (a.nickname or a.uid[:8], str(exc)[:100]))
                else:
                    failed.append("%s: 账号已禁用或缺少凭证" % (a.nickname or a.uid[:8]))
            cred = getattr(a, "credits", None)
            rem, ded = _split_credits(px, cred)
            if rem is not None:
                credits_map[a.uid] = rem
                if not force or refreshed_live:
                    succeeded += 1
            upd = _parse_epoch(cred.get("updated_at")) if isinstance(cred, dict) else None
            meta_map[a.uid] = {
                "cached": (not refreshed_live) if force else True,
                "cache_age": max(0, int(time.time() - upd)) if upd else None,
                "expiries": _extract_expiries(cred),
                "dedicated_credits": ded,
                "composition": _extract_composition(cred),
            }
        handler._json(200, {
            "total": len(accs),
            "succeeded": succeeded,
            "credits": credits_map,
            "meta": meta_map,
            "failed": failed,
        })
        return True

    if path == "/api/accounts/checkin-all" and method == "POST":
        import qoder_tasks
        qa = _checkin_accounts_mod(px)
        now_ts = time.time()
        all_accs = _pool_accounts(px)
        realm_q = (query.get("realm") or [""])[0].strip().lower()
        if realm_q in ("cn", "global", "intl"):
            want_qr = to_qoder_realm(realm_q)
            all_accs = [a for a in all_accs if getattr(a, "realm", "cn") == want_qr]
        cmap = _account_checkin_today_map(px, now=now_ts)
        targets = []
        already_cnt = 0
        skipped_cnt = 0
        for a in all_accs:
            if not a.checkin_eligible():
                skipped_cnt += 1
                continue
            already_ts = _lookup_checkin_ts(cmap, a)
            if not already_ts and getattr(a, "last_checkin", None):
                if qa.in_current_checkin_cycle(a.last_checkin, now=now_ts):
                    already_ts = qa.parse_checkin_epoch(a.last_checkin)
            if already_ts:
                already_cnt += 1
                continue
            targets.append(a)
        results = []
        claimed_cnt = 0
        no_credit_cnt = 0
        failed_cnt = 0
        next_at, next_note = qa.next_checkin_window(now=now_ts)
        for a in targets:
            res = qoder_tasks.run_checkin(a, gap=px.CHECKIN_MIN_GAP, only_daily=True)
            amt = int(res.get("earned_credit") or 0)
            ok_flag = bool(res.get("ok"))
            state = "failed" if not ok_flag else str(res.get("state") or ("claimed" if amt > 0 else "no_credit"))
            is_claimed = ok_flag and (amt > 0 or state == "claimed")
            is_already = ok_flag and not is_claimed and state in ("already_claimed", "already", "done", "checked", "blocked")
            detail = res.get("message") or res.get("error") or res.get("msg") or ""
            r_next_at = res.get("next_available_at") or next_at
            r_next_note = res.get("next_available_note") or next_note
            px.qoder_activity.record(
                px.USAGE_DIR, "checkin", ok_flag,
                uid=a.uid, nickname=a.nickname, realm=getattr(a, "realm", "cn"),
                detail=detail, amount=amt, outcome=state, source="manual")
            if not ok_flag:
                failed_cnt += 1
            elif is_claimed:
                claimed_cnt += 1
            elif is_already:
                already_cnt += 1
            else:
                no_credit_cnt += 1
            results.append({
                "uid": a.uid, "nickname": a.nickname or a.uid[:8],
                "ok": ok_flag, "state": state, "already": is_already,
                "earned_credit": amt, "claimed": res.get("claimed") or [],
                "message": detail, "code": 0 if ok_flag else 1,
                "next_available_at": r_next_at,
                "next_available_note": r_next_note,
            })
        qoder_tasks.invalidate_panel_cache()
        if targets:
            try:
                import qoder_webhooks as _qw
                _credit_added = sum(r["earned_credit"] for r in results)
                _qw.emit(
                    px.ACCOUNTS_DIR,
                    "checkin_summary",
                    "每日签到汇总",
                    "手动一键签到完成：成功领取 %d 个，已签 %d 个，无奖励 %d 个，失败 %d 个，新增积分 +%d。" % (
                        claimed_cnt, already_cnt, no_credit_cnt, failed_cnt, _credit_added,
                    ),
                    subject="checkin:manual",
                    severity="warning" if failed_cnt else "success",
                    details={
                        "source": "manual",
                        "claimed": claimed_cnt,
                        "already": already_cnt,
                        "failed": failed_cnt,
                        "earned_credits": _credit_added,
                    },
                )
            except Exception:
                pass
        handler._json(200, {
            "total": claimed_cnt + no_credit_cnt + failed_cnt,
            "succeeded": claimed_cnt,
            "already": already_cnt,
            "no_credit": no_credit_cnt,
            "failed": failed_cnt,
            "skipped": skipped_cnt,
            "skip_tasks": 0,
            "results": results,
            "credit_added": sum(r["earned_credit"] for r in results),
            "next_available_at": next_at,
            "next_available_note": next_note,
        })
        return True

    if path == "/api/accounts/refresh-tokens" and method == "POST":
        body = _read_json_body(handler, allow_empty=True) or {}
        realm_raw = str((query.get("realm") or [body.get("realm") if isinstance(body, dict) else ""])[0] or "").strip()
        want_qr = to_qoder_realm(realm_raw) if realm_raw else None
        pool_accs = _pool_accounts(px)
        if want_qr:
            pool_accs = [a for a in pool_accs if getattr(a, "realm", "cn") == want_qr]
        targets, skipped = px._refreshable_accounts(pool_accs)
        results = []
        failed = []
        for a in targets:
            ok = a.refresh()
            a.save(px.ACCOUNTS_DIR)
            msg = "刷新成功" if ok else (a.last_error or "刷新失败")
            if not ok:
                failed.append(a.nickname or a.uid[:8])
            results.append({
                "file": a.uid, "uid": a.uid, "nickname": a.nickname or a.uid[:8],
                "ok": bool(ok), "message": msg, "error": a.last_error or "",
            })
        handler._json(200, {
            "total": len(results),
            "succeeded": sum(1 for r in results if r["ok"]),
            "failed": failed,
            "results": results,
            "skipped": skipped,
            "reload_triggered": False,
        })
        return True

    if path == "/api/accounts/skip-tasks" and method == "POST":
        body = _read_json_body(handler) or {}
        uid = str(body.get("file") or body.get("uid") or "")
        acc = px.POOL.get(uid) if px.POOL else None
        if not acc:
            _detail_error(handler, 404, "账号不存在")
            return True
        # skip_tasks=true -> checkin_when_disabled=false
        acc.checkin_when_disabled = not bool(body.get("enabled"))
        if acc.path:
            acc.save(os.path.dirname(acc.path))
        handler._json(200, {"ok": True, "skip_tasks": bool(body.get("enabled"))})
        return True

    if path == "/api/accounts/probe-models" and method == "POST":
        from concurrent.futures import ThreadPoolExecutor
        body = _read_json_body(handler) or {}
        files = body.get("accounts") or body.get("files") or []
        models = body.get("models") or []
        summary = {"ok": 0, "rate": 0, "credit": 0, "auth": 0, "no_model": 0, "error": 0}
        target_accs = []
        for uid in (files[:20] if isinstance(files, list) else []):
            acc = px.POOL.get(uid) if px.POOL else None
            if acc is not None:
                target_accs.append(acc)
        target_models = [str(m) for m in (models[:10] if isinstance(models, list) else []) if m]

        def _probe_account(acc):
            rows_acc = []
            for idx_m, m in enumerate(target_models):
                if idx_m > 0:
                    time.sleep(0.4)
                t0 = time.time()
                try:
                    resp, _, _ = px.open_upstream(
                        {"model": m, "messages": [{"role": "user", "content": "hi"}], "stream": False},
                        target_realm=px.acc_realm(acc), only_account=acc,
                    )
                    with resp:
                        px.aggregate_stream(resp, m, None)
                    status, code, msg = "ok", "200", "OK"
                except px.RateLimited as exc:
                    status, code, msg = "rate", "429", str(exc.detail)[:120]
                except px.UpstreamStatus as exc:
                    det = str(getattr(exc, "detail", "") or "")
                    status = "credit" if ("112" in det or "110" in det) else ("auth" if exc.status in (401, 403) else "error")
                    code, msg = str(exc.status), det[:120]
                except Exception as exc:
                    status, code, msg = "error", "500", str(exc)[:120]
                rows_acc.append({
                    "file": acc.uid, "uid": acc.uid, "nickname": acc.nickname or acc.uid[:8],
                    "realm": to_ui_realm(getattr(acc, "realm", "cn")), "model": m,
                    "status": status, "code": code, "message": msg,
                    "latency_ms": int((time.time() - t0) * 1000),
                })
            return rows_acc

        results = []
        if target_accs and target_models:
            workers = min(4, len(target_accs))
            if workers <= 1:
                for acc in target_accs:
                    results.extend(_probe_account(acc))
            else:
                with ThreadPoolExecutor(max_workers=workers) as ex:
                    for rows_acc in ex.map(_probe_account, target_accs):
                        results.extend(rows_acc)
        for item in results:
            st_key = item.get("status")
            if st_key in summary:
                summary[st_key] += 1
        handler._json(200, {"results": results, "summary": summary, "requests": len(results)})
        return True

    # Single-account dynamic routes: /api/accounts/<uid>[/<action>]
    m_acc = re.match(r"^/api/accounts/([^/]+)(?:/([^/]+))?$", path)
    if m_acc:
        uid = urllib.parse.unquote(m_acc.group(1))
        action = m_acc.group(2) or ""
        if uid not in ("refresh-plan", "daily-plan", "task-scheduler", "upload"):
            acc = px.POOL.get(uid) if px.POOL else None
            if not acc:
                _detail_error(handler, 404, "账号不存在: %s" % uid)
                return True
            if not action and method == "DELETE":
                removed = px.POOL.remove(uid)
                handler._json(200, {"success": bool(removed)})
                return True
            if action == "disabled" and method == "POST":
                body = _read_json_body(handler) or {}
                px.POOL.set_enabled(uid, not bool(body.get("disabled")))
                handler._json(200, {"ok": True, "disabled": bool(body.get("disabled"))})
                return True
            if action == "note" and method in ("PUT", "POST"):
                body = _read_json_body(handler) or {}
                acc.note = str(body.get("note") or "").strip()[:120]
                acc.save(px.ACCOUNTS_DIR)
                handler._json(200, {"ok": True, "uid": acc.uid, "note": acc.note})
                return True
            if action == "proxy" and method in ("PUT", "POST"):
                body = _read_json_body(handler) or {}
                raw_proxy = str(body.get("proxy") or "").strip()
                if raw_proxy.lower() == "__direct__":
                    raw_proxy = "direct"
                cur_proxy = str(getattr(acc, "proxy_url", "") or "").strip()
                if raw_proxy and cur_proxy and raw_proxy == px.qoder_accounts.sanitize_proxy_url(cur_proxy):
                    raw_proxy = cur_proxy
                try:
                    acc.set_proxy(raw_proxy)
                    acc.save(px.ACCOUNTS_DIR)
                except ValueError as exc:
                    _detail_error(handler, 400, str(exc))
                    return True
                if cur_proxy and cur_proxy != str(getattr(acc, "proxy_url", "") or "").strip():
                    try:
                        px.qoder_http_pool.evict_proxy(cur_proxy)
                    except Exception:
                        pass
                handler._json(200, {
                    "ok": True,
                    "proxy": px.qoder_accounts.sanitize_proxy_url(acc.proxy_url),
                    "reload_triggered": False,
                })
                return True
            if action == "weight" and method in ("PUT", "POST"):
                handler._json(200, {"ok": True, "weight": 1, "reload_triggered": False})
                return True
            if action == "skip-tasks" and method == "POST":
                body = _read_json_body(handler) or {}
                acc.checkin_when_disabled = not bool(body.get("enabled"))
                acc.save(px.ACCOUNTS_DIR)
                handler._json(200, {
                    "ok": True, "file": acc.uid, "uid": acc.uid,
                    "skip_tasks": bool(body.get("enabled")), "changed": True, "reload_triggered": False,
                })
                return True
            if action == "move" and method == "POST":
                _detail_error(handler, 400, "qoder2api 使用统一双区账号池，暂不支持跨分组移动")
                return True
            if action == "clear-cooling" and method == "POST":
                _clear_account_runtime_penalties(acc)
                acc.save(px.ACCOUNTS_DIR)
                with _ACKED_RISKS_LOCK:
                    _ACKED_RISKS.pop(acc.uid, None)
                handler._json(200, {"ok": True, "uid": acc.uid, "message": "已解除冷却"})
                return True
            if action == "force-cooling" and method == "POST":
                body = _read_json_body(handler) or {}
                now = time.time()
                max_cool_ts = now + 100 * 365 * 86400
                if body.get("permanent"):
                    cool_ts = _parse_epoch(body.get("until")) or (now + 73 * 365 * 86400)
                elif body.get("until"):
                    cool_ts = _parse_epoch(body.get("until")) or (now + 3600)
                elif body.get("duration_seconds") is not None:
                    raw_d = body.get("duration_seconds")
                    if isinstance(raw_d, bool):
                        _detail_error(handler, 400, "duration_seconds 必须为整数")
                        return True
                    try:
                        secs = max(60, int(raw_d if raw_d != "" else 3600))
                    except (TypeError, ValueError):
                        _detail_error(handler, 400, "duration_seconds 必须为整数")
                        return True
                    cool_ts = now + secs
                else:
                    raw_m = body.get("minutes")
                    if isinstance(raw_m, bool):
                        _detail_error(handler, 400, "minutes 必须为整数")
                        return True
                    try:
                        mins = max(1, int(raw_m if (raw_m is not None and raw_m != "") else 10))
                    except (TypeError, ValueError):
                        _detail_error(handler, 400, "minutes 必须为整数")
                        return True
                    cool_ts = now + mins * 60
                cool_ts = max(now + 1, min(cool_ts, max_cool_ts))
                acc.cooldown_until = cool_ts
                reason = str(body.get("reason") or "").strip()[:120]
                if reason:
                    acc.last_error = "手动冷却: %s" % reason
                acc.save(px.ACCOUNTS_DIR)
                try:
                    until_str = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(cool_ts))
                except (OverflowError, OSError, ValueError):
                    until_str = str(int(cool_ts))
                handler._json(200, {
                    "ok": True, "uid": acc.uid, "until": until_str,
                    "message": "已冷却至 %s" % until_str,
                })
                return True
            if action == "refresh" and method == "POST":
                ok = acc.refresh()
                acc.save(px.ACCOUNTS_DIR)
                handler._json(200, {"ok": bool(ok), "message": "刷新成功" if ok else (acc.last_error or "刷新失败")})
                return True
            if action == "credits" and method in ("GET", "POST"):
                if method == "GET":
                    # Read-only GET: never mutate account state or trigger upstream fetches
                    # on HTTP GET (prevents SameSite=Lax top-level navigation side effects).
                    cred = getattr(acc, "credits", None)
                    rem, ded = _split_credits(px, cred)
                    exps = _extract_expiries(cred)
                    comp = _extract_composition(cred)
                    upd = _parse_epoch(cred.get("updated_at")) if isinstance(cred, dict) else None
                    age = max(0, int(time.time() - upd)) if upd else None
                    handler._json(200, {
                        "ok": isinstance(cred, dict),
                        "credits": rem,
                        "message": "OK" if isinstance(cred, dict) else "暂无缓存积分快照",
                        "cached": True, "cache_age": age, "expiries": exps,
                        "dedicated_credits": ded, "composition": comp,
                        "meta": {
                            "cached": True,
                            "cache_age": age,
                            "expiries": exps,
                            "dedicated_credits": ded,
                            "composition": comp,
                        },
                    })
                    return True
                try:
                    res = acc.fetch_credits()
                    if isinstance(res, dict) and res.get("ok") and px.CREDITS_USAGE_REFRESHER is not None:
                        px.CREDITS_USAGE_REFRESHER.mark_manual(acc.uid)
                except Exception as exc:
                    _detail_error(handler, 502, "查询积分失败: %s" % exc)
                    return True
                ok_cred = bool(isinstance(res, dict) and res.get("ok"))
                err_msg = str((res or {}).get("error") or (res or {}).get("msg") or "查询积分失败") if isinstance(res, dict) else "查询积分失败"
                cred = getattr(acc, "credits", None)
                rem, ded = _split_credits(px, cred)
                exps = _extract_expiries(cred)
                comp = _extract_composition(cred)
                upd = _parse_epoch(cred.get("updated_at")) if isinstance(cred, dict) else None
                age = 0 if ok_cred else (max(0, int(time.time() - upd)) if upd else None)
                handler._json(200, {
                    "ok": ok_cred, "credits": rem, "message": "OK" if ok_cred else err_msg,
                    "cached": not ok_cred, "cache_age": age, "expiries": exps,
                    "dedicated_credits": ded, "composition": comp,
                    "meta": {
                        "cached": not ok_cred,
                        "cache_age": age,
                        "expiries": exps,
                        "dedicated_credits": ded,
                        "composition": comp,
                    },
                })
                return True
            if action == "checkin" and method == "POST":
                import qoder_tasks
                qa = _checkin_accounts_mod(px)
                res = qoder_tasks.run_checkin(acc, gap=px.CHECKIN_MIN_GAP, only_daily=True)
                amt = int(res.get("earned_credit") or 0)
                ok_flag = bool(res.get("ok"))
                outcome = "failed" if not ok_flag else str(res.get("state") or ("claimed" if amt > 0 else "no_credit"))
                already = ok_flag and amt <= 0 and outcome.lower() in ("already_claimed", "already", "done", "checked", "blocked")
                detail = res.get("message") or res.get("error") or res.get("msg") or ""
                next_at = res.get("next_available_at")
                next_note = res.get("next_available_note")
                if not next_at:
                    next_at, next_note = qa.next_checkin_window()
                px.qoder_activity.record(
                    px.USAGE_DIR, "checkin", ok_flag,
                    uid=acc.uid, nickname=acc.nickname, realm=getattr(acc, "realm", "cn"),
                    detail=detail, amount=amt, outcome=outcome, source="manual")
                qoder_tasks.invalidate_panel_cache()
                cred = getattr(acc, "credits", None)
                rem, _ = _split_credits(px, cred)
                default_msg = (
                    ("签到成功 +%s" % amt) if (ok_flag and amt > 0)
                    else ("本轮已签到" if already else ("本次未新增积分" if ok_flag else "签到失败"))
                )
                handler._json(200, {
                    "ok": ok_flag, "code": 0 if ok_flag else 1,
                    "state": outcome,
                    "already": already, "earned_credit": amt,
                    "claimed": res.get("claimed") or [],
                    "credits": rem, "expiries": _extract_expiries(cred),
                    "next_available_at": next_at,
                    "next_available_note": next_note,
                    "message": detail or default_msg,
                })
                return True
            if action == "test" and method == "POST":
                test_model = px._default_test_model(px.acc_realm(acc))
                t0 = time.time()
                try:
                    resp, a_used, _ = px.open_upstream(
                        {"model": test_model, "messages": [{"role": "user", "content": "hi"}], "stream": False},
                        target_realm=px.acc_realm(acc), only_account=acc,
                    )
                    with resp:
                        chat_obj = px.aggregate_stream(resp, test_model, None)
                    wall_ms = int((time.time() - t0) * 1000)
                    a_used.clear_error()
                    choices = chat_obj.get("choices") or []
                    msg = (choices[0].get("message") or {}) if choices else {}
                    reply = (msg.get("content") or msg.get("reasoning_content") or "OK").strip()[:80]
                    handler._json(200, {
                        "ok": True, "model": test_model, "latency_ms": wall_ms,
                        "message": "%s (%dms): %s" % (test_model, wall_ms, reply),
                    })
                except Exception as exc:
                    wall_ms = int((time.time() - t0) * 1000)
                    handler._json(200, {
                        "ok": False, "model": test_model, "latency_ms": wall_ms,
                        "message": str(exc)[:200],
                    })
                return True

    # ── 5. Tasks, Checkin Logs & Scheduler ────────────────────────────────
    if path == "/api/tasks/qoder" and method == "GET":
        import qoder_tasks
        qa = _checkin_accounts_mod(px)
        qr = to_qoder_realm((query.get("realm") or [""])[0])
        view = qoder_tasks.fetch_tasks_view(px.POOL, realm=qr)
        sched = _format_scheduler_status(px)
        acts = px.qoder_activity.recent(px.USAGE_DIR, limit=200)
        if qr:
            acts = [a for a in acts if (to_qoder_realm(a.get("realm")) or "cn") == qr]
        acts = acts[:100]
        c_start, c_end, c_date = qa.checkin_cycle_bounds()
        next_at, next_note = qa.next_checkin_window()
        cycle = {
            "cycle_date": c_date,
            "start_at": c_start,
            "end_at": c_end,
            "next_available_at": next_at,
            "next_available_note": next_note,
        }
        handler._json(200, {"view": view, "scheduler": sched, "activity": acts, "cycle": cycle})
        return True

    if path == "/api/tasks/run-all" and method == "POST":
        import qoder_tasks
        qa = _checkin_accounts_mod(px)
        body = _read_json_body(handler, allow_empty=True) or {}
        realm_raw = str((query.get("realm") or [body.get("realm") if isinstance(body, dict) else ""])[0] or "").strip()
        want_qr = to_qoder_realm(realm_raw) if realm_raw else None
        targets = [
            a for a in _pool_accounts(px)
            if a.checkin_eligible() and (not want_qr or getattr(a, "realm", "cn") == want_qr)
        ]
        results = []
        claimed_cnt = 0
        already_cnt = 0
        no_credit_cnt = 0
        failed_cnt = 0
        next_at, next_note = qa.next_checkin_window()
        for a in targets:
            res = qoder_tasks.run_checkin(a, gap=px.CHECKIN_MIN_GAP, only_daily=False)
            amt = int(res.get("earned_credit") or 0)
            ok_flag = bool(res.get("ok"))
            state = "failed" if not ok_flag else str(res.get("state") or ("claimed" if amt > 0 else "no_credit"))
            is_claimed = ok_flag and (amt > 0 or state == "claimed")
            is_already = ok_flag and not is_claimed and state in ("already_claimed", "already", "done", "checked", "blocked")
            detail = res.get("message") or res.get("error") or res.get("msg") or ""
            r_next_at = res.get("next_available_at") or next_at
            r_next_note = res.get("next_available_note") or next_note
            px.qoder_activity.record(
                px.USAGE_DIR, "checkin", ok_flag,
                uid=a.uid, nickname=a.nickname, realm=getattr(a, "realm", "cn"),
                detail=detail, amount=amt, outcome=state, source="manual")
            if not ok_flag:
                failed_cnt += 1
            elif is_claimed:
                claimed_cnt += 1
            elif is_already:
                already_cnt += 1
            else:
                no_credit_cnt += 1
            results.append({
                "uid": a.uid, "nickname": a.nickname or a.uid[:8], "ok": ok_flag,
                "state": state, "already": is_already,
                "earned_credit": amt, "claimed": res.get("claimed") or [],
                "message": detail,
                "next_available_at": r_next_at, "next_available_note": r_next_note,
            })
        qoder_tasks.invalidate_panel_cache()
        if targets:
            try:
                import qoder_webhooks as _qw
                _credit_added = sum(r["earned_credit"] for r in results)
                _qw.emit(
                    px.ACCOUNTS_DIR,
                    "checkin_summary",
                    "每日签到汇总",
                    "手动一键签到完成：成功领取 %d 个，已签 %d 个，无奖励 %d 个，失败 %d 个，新增积分 +%d。" % (
                        claimed_cnt, already_cnt, no_credit_cnt, failed_cnt, _credit_added,
                    ),
                    subject="checkin:manual",
                    severity="warning" if failed_cnt else "success",
                    details={
                        "source": "manual",
                        "claimed": claimed_cnt,
                        "already": already_cnt,
                        "failed": failed_cnt,
                        "earned_credits": _credit_added,
                    },
                )
            except Exception:
                pass
        handler._json(200, {
            "ok": failed_cnt == 0,
            "total": claimed_cnt + no_credit_cnt + failed_cnt,
            "succeeded": claimed_cnt,
            "already": already_cnt,
            "no_credit": no_credit_cnt,
            "failed": failed_cnt,
            "skipped": 0,
            "skip_tasks": 0,
            "results": results,
            "credit_added": sum(r["earned_credit"] for r in results),
            "next_available_at": next_at,
            "next_available_note": next_note,
        })
        return True

    if path == "/api/tasks/travel" and method == "POST":
        import qoder_tasks
        body = _read_json_body(handler, allow_empty=True) or {}
        realm_raw = str((query.get("realm") or [body.get("realm") if isinstance(body, dict) else ""])[0] or "").strip()
        want_qr = to_qoder_realm(realm_raw) if realm_raw else None
        targets = [
            a for a in _pool_accounts(px)
            if a.checkin_eligible() and (not want_qr or getattr(a, "realm", "cn") == want_qr)
        ]
        results = []
        claimed_cnt = already_cnt = not_avail_cnt = failed_cnt = 0
        for a in targets:
            res = qoder_tasks.run_pro_claim(a) if hasattr(qoder_tasks, "run_pro_claim") else {"ok": False, "msg": "不支持"}
            ok_flag = bool(res.get("ok"))
            # NEVER fall back to res.get("credits") — that is the account.credits dict!
            amt = int(_safe_float(res.get("earned_credit"), 0.0))
            state = "failed" if not ok_flag else str(res.get("state") or ("claimed" if amt > 0 else "not_available"))
            is_claimed = ok_flag and (amt > 0 or state == "claimed")
            is_already = ok_flag and not is_claimed and state in ("already_claimed", "already", "done", "checked")
            detail = res.get("message") or res.get("msg") or res.get("error") or ""
            px.qoder_activity.record(
                px.USAGE_DIR, "pro_claim", ok_flag,
                uid=a.uid, nickname=a.nickname, realm=getattr(a, "realm", "cn"),
                detail=detail, amount=amt, outcome=state, source="manual")
            if not ok_flag:
                failed_cnt += 1
            elif is_claimed:
                claimed_cnt += 1
            elif is_already:
                already_cnt += 1
            else:
                not_avail_cnt += 1
            results.append({
                "uid": a.uid, "nickname": a.nickname or a.uid[:8], "ok": ok_flag,
                "state": state, "already": is_already,
                "earned_credit": amt, "message": detail,
            })
        qoder_tasks.invalidate_panel_cache()
        handler._json(200, {
            "ok": failed_cnt == 0,
            "claimed": claimed_cnt,
            "already": already_cnt,
            "not_available": not_avail_cnt,
            "failed": failed_cnt,
            "credit_added": sum(r["earned_credit"] for r in results),
            "results": results,
        })
        return True

    if path == "/api/scheduler/toggle" and method == "POST":
        if px.SCHEDULER:
            body = _read_json_body(handler) or {}
            want = body.get("enabled")
            if want is None:
                want = not bool(getattr(px.SCHEDULER, "enabled", False))
            else:
                want = bool(want)
            if hasattr(px.SCHEDULER, "set_enabled"):
                px.SCHEDULER.set_enabled(want)
                if want and hasattr(px.SCHEDULER, "start"):
                    px.SCHEDULER.start()
            else:
                px.SCHEDULER.enabled = want
                if want and hasattr(px.SCHEDULER, "start"):
                    px.SCHEDULER.start()
                if hasattr(px.SCHEDULER, "_save_state"):
                    try:
                        px.SCHEDULER._save_state()
                    except Exception:
                        pass
                if hasattr(px.SCHEDULER, "log"):
                    px.SCHEDULER.log("用户切换调度器状态为: %s" % ("启用" if want else "暂停"))
            handler._json(200, _format_scheduler_status(px))
        else:
            handler._json(200, {"enabled": False})
        return True

    if path == "/api/scheduler/trigger" and method == "POST":
        if px.SCHEDULER and hasattr(px.SCHEDULER, "trigger_now"):
            res = px.SCHEDULER.trigger_now() or {}
            handler._json(200, {
                "ok": bool(res.get("ok", True)),
                "message": res.get("msg") or res.get("message") or "已触发后台调度执行",
                "status": _format_scheduler_status(px),
            })
        else:
            handler._json(200, {"ok": False, "message": "调度器未运行"})
        return True

    if path == "/api/checkin-logs" and method == "GET":
        acts = px.qoder_activity.recent(px.USAGE_DIR, limit=500)
        items = []
        auto_total = 0
        for i, a in enumerate(acts, 1):
            ts = _parse_epoch(a.get("at") or a.get("ts") or a.get("iso")) or time.time()
            src = str(a.get("source") or "manual")
            is_auto = src == "scheduler"
            if is_auto:
                auto_total += 1
            items.append({
                "id": i, "ts": ts, "uid": a.get("uid") or "", "nickname": a.get("nickname") or "",
                "source": src, "kind": a.get("kind") or "checkin",
                "success": bool(a.get("ok")), "code": 0 if a.get("ok") else 1,
                "message": a.get("detail") or a.get("outcome") or "", "auto": is_auto,
            })
        handler._json(200, {
            "items": items, "total": len(items),
            "local_total": len(items) - auto_total, "auto_total": auto_total,
        })
        return True

    if path == "/api/task-logs" and method == "GET":
        acts = px.qoder_activity.recent(px.USAGE_DIR, limit=500)
        logs = []
        by_kind = {}
        tot_cr = 0
        for i, a in enumerate(acts, 1):
            ts = _parse_epoch(a.get("at") or a.get("ts") or a.get("iso")) or time.time()
            kind = a.get("kind") or "checkin"
            amt = int(_safe_float(a.get("amount"), 0.0))
            tot_cr += amt
            bk = by_kind.setdefault(kind, {"count": 0, "credits": 0})
            bk["count"] += 1
            bk["credits"] += amt
            logs.append({
                "id": i, "ts": ts, "uid": a.get("uid") or "", "nickname": a.get("nickname") or "",
                "kind": kind, "level": "credit" if amt > 0 else ("ok" if a.get("ok") else "error"),
                "credits": amt, "message": a.get("detail") or "", "message_cn": a.get("detail") or "",
            })
        handler._json(200, {
            "logs": logs, "total": len(logs),
            "stats": {"by_kind": by_kind, "total": len(logs), "total_credits": tot_cr},
            "kinds": {"checkin": "每日签到", "pro_claim": "Pro 福利包", "travel": "福利包", "keepalive": "Token 保活"},
            "collector": {"at": int(time.time()), "parsed": len(logs), "added": 0},
        })
        return True

    if path in ("/api/accounts/refresh-plan", "/api/accounts/daily-plan", "/api/accounts/task-scheduler", "/api/task-run"):
        sched = px.SCHEDULER.status() if px.SCHEDULER else {}
        if path == "/api/accounts/refresh-plan":
            handler._json(200, {"enabled": bool(sched.get("enabled")), "interval_days": 1, "hour": 22, "last_run": 0, "next_run": None})
            return True
        if path == "/api/accounts/daily-plan":
            checkin_hour = 10
            if px.SCHEDULER and getattr(px.SCHEDULER, "checkin_times", None):
                try:
                    checkin_hour = int(px.SCHEDULER.checkin_times[0][0])
                except Exception:
                    checkin_hour = 10
            handler._json(200, {
                "checkin": {"enabled": bool(sched.get("enabled")), "hour": checkin_hour, "last_run": ""},
                "compensation": {"enabled": False, "hour": 10, "last_run": ""},
                "claim": {"enabled": False, "hour": 11, "last_run": ""},
                "full": {"enabled": False, "hour": 12, "last_run": ""},
            })
            return True
        if path == "/api/accounts/task-scheduler":
            handler._json(200, {
                "upstream": {"available": True, "checkin": bool(sched.get("enabled")), "activity": bool(sched.get("enabled"))},
                "panel": {"checkin": False, "compensation": False, "claim": False, "full": False},
                "conflicts": [],
            })
            return True
        if path == "/api/task-run":
            handler._json(200, {
                "running": False, "mode": "", "target": "", "started_at": 0, "finished_at": 0,
                "exit_code": None, "timed_out": False, "error": "", "lines": [], "tasks": [],
                "available": True, "unavailable_reason": "", "schedule": {"enabled": False, "hours": []},
            })
            return True

    if path == "/api/task-run/stop" and method == "POST":
        handler._json(200, {"ok": True, "message": "当前没有运行中的外部任务"})
        return True

    # ── 6. Models & Playground ────────────────────────────────────────────
    if path == "/api/models" and method == "GET":
        ui_realm = to_ui_realm((query.get("realm") or ["cn"])[0])
        cat = _build_model_catalog(px, ui_realm=ui_realm, force=False)
        models = [{
            "id": m["id"], "owned_by": m["vendor"],
            "context_length": m["context_length"], "max_output_tokens": m["max_output_tokens"] or None,
        } for m in cat["models"]]
        handler._json(200, {"models": models, "source": "dynamic", "count": len(models)})
        return True

    if path == "/api/model-catalog" and method == "GET":
        ui_realm = to_ui_realm((query.get("realm") or ["cn"])[0])
        force = str((query.get("force") or ["false"])[0]).lower() in ("1", "true", "yes")
        handler._json(200, _build_model_catalog(px, ui_realm=ui_realm, force=force))
        return True

    if path == "/api/playground/models" and method == "GET":
        ui_realm = to_ui_realm((query.get("realm") or ["cn"])[0])
        cat = _build_model_catalog(px, ui_realm=ui_realm, force=False)
        avail = [m for m in cat["models"] if not m.get("banned") and m.get("enabled", True) is not False]
        if not avail:
            avail = [m for m in cat["models"] if not m.get("banned")]
        # Place explicit default model first so Playground auto-selects a callable default
        avail.sort(key=lambda m: (0 if m.get("is_default") else 1))
        handler._json(200, {
            "models": [{"id": m["id"], "name": m["name"], "efforts": m["efforts"], "series": m["series"]}
                       for m in avail],
            "source": cat["source"],
            "source_label": cat["source_label"],
        })
        return True

    if path == "/api/playground/chat" and method == "POST":
        return _handle_playground_chat(px, handler)

    # ── 7. API Keys ───────────────────────────────────────────────────────
    if path == "/api/keys":
        if method == "GET":
            rows = _load_usage_rows(px)
            umap = _key_usage_map(rows)
            keys = [_map_key_entry(e, umap) for e in px.configured_keys()]
            handler._json(200, keys)
            return True
        if method == "POST":
            body = _read_json_body(handler) or {}
            custom = str(body.get("custom_token") or body.get("key") or "").strip()
            if custom and len(custom) < 4:
                _detail_error(handler, 400, "自定义密钥至少需要 4 个字符")
                return True
            raw_models = body.get("models")
            if raw_models is not None and not isinstance(raw_models, (list, tuple, str)):
                _detail_error(handler, 400, "models 必须为字符串列表")
                return True
            new_secret = custom if custom else ("qd-" + secrets.token_urlsafe(24))
            qr = to_qoder_realm(body.get("realm")) or ""
            new_entry = {
                "id": "k_" + secrets.token_hex(4),
                "name": str(body.get("name") or "").strip() or "新建密钥",
                "key": new_secret,
                "realm": qr,
                "enabled": body.get("enabled", True) is not False,
                "created_at": time.strftime("%Y/%m/%d %H:%M"),
                "models": _sanitize_key_models(raw_models),
                "note": str(body.get("note") or "").strip()[:120],
            }

            class _DupKeyError(Exception):
                pass

            def _add_key(entries):
                if custom and any(str(e.get("key") or "") == custom for e in entries):
                    raise _DupKeyError("该自定义密钥已存在，请更换其他值")
                out = list(entries)
                out.append(new_entry)
                return out, new_secret

            try:
                if hasattr(px.qoder_settings, "mutate_api_keys"):
                    saved, _ = px.qoder_settings.mutate_api_keys(px.ACCOUNTS_DIR, _add_key)
                else:
                    entries = px.qoder_settings.api_keys(px.ACCOUNTS_DIR)
                    out, _ = _add_key(entries)
                    saved = px.qoder_settings.set_api_keys(px.ACCOUNTS_DIR, out)
            except _DupKeyError as exc:
                _detail_error(handler, 409, str(exc))
                return True
            except OSError as exc:
                _detail_error(handler, 500, "保存密钥失败: %s" % exc)
                return True
            except Exception as exc:
                _detail_error(handler, 400, str(exc))
                return True
            created = next((e for e in saved if e["key"] == new_secret), new_entry)
            handler._json(200, _map_key_entry(created, {}, include_plain=True))
            return True

    if path == "/api/keys/check-models" and method == "POST":
        body = _read_json_body(handler) or {}
        want = _sanitize_key_models(body.get("models") or [])
        known = _known_key_model_names(px, str(body.get("realm") or "").strip())
        unknown = [m for m in want if ("*" not in m and "?" not in m and m.lower() not in known)]
        handler._json(200, {
            "checked": bool(known),
            "available": True,
            "unknown": unknown,
            "known_count": len(known),
        })
        return True

    if path == "/api/keys/import-local/status" and method == "GET":
        handler._json(200, {"enabled": False, "local_caller": _is_direct_loopback(handler), "clients": []})
        return True

    m_key = re.match(r"^/api/keys/([^/]+)(?:/([^/]+))?$", path)
    if m_key:
        kid = urllib.parse.unquote(m_key.group(1))
        action = m_key.group(2) or ""
        if not action and method == "PATCH":
            body = _read_json_body(handler) or {}
            if "models" in body and body["models"] is not None and not isinstance(body["models"], (list, tuple, str)):
                _detail_error(handler, 400, "models 必须为字符串列表")
                return True

            def _patch_key(entries):
                target_idx = next(
                    (i for i, e in enumerate(entries)
                     if str(e.get("id") or "") == kid or str(key_int_id(e.get("id") or "")) == kid),
                    -1,
                )
                if target_idx < 0:
                    raise KeyError("密钥不存在")
                out = list(entries)
                cur = dict(out[target_idx])
                if "name" in body:
                    cur["name"] = str(body["name"] or "").strip() or cur["name"]
                if "enabled" in body:
                    cur["enabled"] = bool(body["enabled"])
                if "realm" in body:
                    r = str(body["realm"] or "").strip().lower()
                    cur["realm"] = "intl" if r in ("intl", "global") else ("cn" if r == "cn" else "")
                if "models" in body and body["models"] is not None:
                    cur["models"] = _sanitize_key_models(body["models"])
                if "note" in body:
                    cur["note"] = str(body["note"] or "").strip()[:120]
                out[target_idx] = cur
                return out, cur

            try:
                if hasattr(px.qoder_settings, "mutate_api_keys"):
                    _, updated = px.qoder_settings.mutate_api_keys(px.ACCOUNTS_DIR, _patch_key)
                else:
                    entries = px.qoder_settings.api_keys(px.ACCOUNTS_DIR)
                    out, updated = _patch_key(entries)
                    px.qoder_settings.set_api_keys(px.ACCOUNTS_DIR, out)
            except KeyError:
                _detail_error(handler, 404, "密钥不存在")
                return True
            except OSError as exc:
                _detail_error(handler, 500, "更新密钥失败: %s" % exc)
                return True
            except Exception as exc:
                _detail_error(handler, 400, str(exc))
                return True
            handler._json(200, _map_key_entry(updated, _key_usage_map(_load_usage_rows(px))))
            return True
        if not action and method == "DELETE":
            def _delete_key(entries):
                target_idx = next(
                    (i for i, e in enumerate(entries)
                     if str(e.get("id") or "") == kid or str(key_int_id(e.get("id") or "")) == kid),
                    -1,
                )
                if target_idx < 0:
                    raise KeyError("密钥不存在")
                out = list(entries)
                out.pop(target_idx)
                return out, True

            try:
                if hasattr(px.qoder_settings, "mutate_api_keys"):
                    px.qoder_settings.mutate_api_keys(px.ACCOUNTS_DIR, _delete_key)
                else:
                    entries = px.qoder_settings.api_keys(px.ACCOUNTS_DIR)
                    out, _ = _delete_key(entries)
                    px.qoder_settings.set_api_keys(px.ACCOUNTS_DIR, out)
            except KeyError:
                _detail_error(handler, 404, "密钥不存在")
                return True
            except OSError as exc:
                _detail_error(handler, 500, "删除密钥失败: %s" % exc)
                return True
            handler._json(200, {"ok": True})
            return True
        entries, idx, entry = _find_key_entry(px, kid)
        if idx < 0:
            _detail_error(handler, 404, "密钥不存在")
            return True
        if action == "reveal" and method == "POST":
            if px.qoder_settings.panel_password_is_default(px.ACCOUNTS_DIR):
                _detail_error(handler, 403, "请先设置面板密码")
                return True
            handler._json(200, {
                "id": key_int_id(entry.get("id")), "name": entry.get("name") or "",
                "key": entry.get("key") or "",
            }, extra_headers={"Cache-Control": "no-store"})
            return True
        if action == "reset-usage" and method == "POST":
            handler._json(200, {"ok": True})
            return True

    # ── 8. Stats ──────────────────────────────────────────────────────────
    if path == "/api/stats/summary" and method == "GET":
        r = (query.get("realm") or [""])[0]
        handler._json(200, _build_stats_summary(px, ui_realm=to_ui_realm(r) if r else None))
        return True

    if path == "/api/stats/daily" and method == "GET":
        r = (query.get("realm") or [""])[0]
        days, err = _parse_query_int(query, "days", 14, min_val=1, max_val=3650)
        if err:
            _detail_error(handler, 400, err)
            return True
        start = (query.get("start") or [None])[0]
        end = (query.get("end") or [None])[0]
        handler._json(200, _build_stats_daily(
            px, days=days, ui_realm=to_ui_realm(r) if r else None, start=start, end=end))
        return True

    if path == "/api/stats/hourly" and method == "GET":
        r = (query.get("realm") or [""])[0]
        day = (query.get("day") or [""])[0]
        handler._json(200, _build_stats_hourly(px, day=day, ui_realm=to_ui_realm(r) if r else None))
        return True

    if path == "/api/stats/credits" and method == "GET":
        r = (query.get("realm") or [""])[0]
        days, err = _parse_query_int(query, "days", 7, min_val=1, max_val=3650)
        if err:
            _detail_error(handler, 400, err)
            return True
        start = (query.get("start") or [None])[0]
        end = (query.get("end") or [None])[0]
        handler._json(200, _build_credits_flow(
            px, days=days, ui_realm=to_ui_realm(r) if r else None, start=start, end=end))
        return True

    if path == "/api/stats/by-model" and method == "GET":
        r = (query.get("realm") or [""])[0]
        days, err = _parse_query_int(query, "days", 7, min_val=1, max_val=3650)
        if err:
            _detail_error(handler, 400, err)
            return True
        handler._json(200, _build_breakdown(
            px, by="model", days=days, ui_realm=to_ui_realm(r) if r else None,
            start=(query.get("start") or [None])[0], end=(query.get("end") or [None])[0]))
        return True

    if path == "/api/stats/by-key" and method == "GET":
        r = (query.get("realm") or [""])[0]
        days, err = _parse_query_int(query, "days", 7, min_val=1, max_val=3650)
        if err:
            _detail_error(handler, 400, err)
            return True
        handler._json(200, _build_breakdown(
            px, by="key", days=days, ui_realm=to_ui_realm(r) if r else None,
            start=(query.get("start") or [None])[0], end=(query.get("end") or [None])[0]))
        return True

    if path == "/api/stats/by-account" and method == "GET":
        r = (query.get("realm") or [""])[0]
        days, err = _parse_query_int(query, "days", 7, min_val=1, max_val=3650)
        if err:
            _detail_error(handler, 400, err)
            return True
        handler._json(200, _build_by_account(
            px, days=days, ui_realm=to_ui_realm(r) if r else None,
            start=(query.get("start") or [None])[0], end=(query.get("end") or [None])[0]))
        return True

    if path == "/api/stats/by-account-model" and method == "GET":
        r = (query.get("realm") or [""])[0]
        days, err = _parse_query_int(query, "days", 7, min_val=1, max_val=3650)
        if err:
            _detail_error(handler, 400, err)
            return True
        handler._json(200, _build_by_account_model(
            px, days=days, ui_realm=to_ui_realm(r) if r else None,
            start=(query.get("start") or [None])[0], end=(query.get("end") or [None])[0]))
        return True

    if path == "/api/stats/realtime" and method == "GET":
        days, err = _parse_query_int(query, "days", 1, min_val=1, max_val=365)
        if err:
            _detail_error(handler, 400, err)
            return True
        rows = _load_usage_rows(px)
        cn_c = _pool_counts_for(px, "cn")
        gl_c = _pool_counts_for(px, "global")
        total_acc = cn_c["total"] + gl_c["total"]
        healthy_acc = cn_c["healthy"] + gl_c["healthy"]
        tg_mode, eff_limit = _effective_per_account_limit(px)
        pool_accs = _pool_accounts(px)
        busy_acc = 0
        full_acc = 0
        guarded_healthy = 0
        unguarded_healthy = 0
        now_ts = time.time()
        for a in pool_accs:
            inf = _account_inflight_count(a)
            if inf > 0:
                busy_acc += 1
            is_healthy = _account_ready_readonly(a, now=now_ts)
            guarded = _is_account_guarded(px, a, tg_mode)
            if is_healthy and guarded and eff_limit > 0 and inf >= eff_limit:
                full_acc += 1
            if is_healthy:
                if guarded:
                    guarded_healthy += 1
                else:
                    unguarded_healthy += 1
        if tg_mode == "on":
            cap = (healthy_acc * eff_limit) if healthy_acc > 0 else None
        elif tg_mode == "off" or unguarded_healthy > 0:
            cap = None
        else:
            cap = (guarded_healthy * eff_limit) if guarded_healthy > 0 else None
        sticky = 0
        try:
            if px._PREFIX_SESSION_CACHE is not None and hasattr(px._PREFIX_SESSION_CACHE, "size"):
                sticky = int(px._PREFIX_SESSION_CACHE.size())
            elif px._PREFIX_SESSION_CACHE is not None and hasattr(px._PREFIX_SESSION_CACHE, "_entries"):
                sticky = len(px._PREFIX_SESSION_CACHE._entries)
        except Exception:
            pass
        per_lim = eff_limit if tg_mode != "off" else 0
        handler._json(200, TRACKER.snapshot(days=days, rows=rows, pool_info={
            "busy_accounts": busy_acc,
            "accounts_total": total_acc,
            "per_account_limit": per_lim,
            "per_account_limit_global": per_lim,
            "capacity": cap,
            "full_accounts": full_acc,
            "healthy": healthy_acc,
            "sticky": sticky,
        }), extra_headers={"Cache-Control": "no-store"})
        return True

    if path == "/api/stats/upstream" and method == "GET":
        with px._lock:
            u = json.loads(json.dumps(px._usage))
        dmap = _model_display_map(px)
        models = []
        tot_prompt = int(u.get("prompt_tokens") or 0)
        tot_cached = int(u.get("cached_tokens") or 0)
        for mname, mv in sorted((u.get("by_model") or {}).items(),
                                key=lambda kv: kv[1].get("total_tokens", 0), reverse=True):
            mp = int(mv.get("prompt_tokens") or 0)
            mc = int(mv.get("cached_tokens") or 0)
            models.append({
                "model": _resolve_model_display(mname, dmap) or mname,
                "requests": int(mv.get("requests") or 0),
                "total_tokens": int(mv.get("total_tokens") or 0),
                "prompt_tokens": mp,
                "completion_tokens": int(mv.get("completion_tokens") or 0),
                "credit": round(float(mv.get("credit") or 0.0), 4),
                "cache_hit_rate": (mc / mp) if mp > 0 else None,
            })
        handler._json(200, {
            "available": True,
            "enabled": True,
            "since": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(px.STARTED_AT)),
            "uptime_sec": int(time.time() - px.STARTED_AT),
            "total": {
                "requests": int(u.get("requests") or 0) + int(u.get("errors") or 0),
                "success": int(u.get("requests") or 0),
                "failed": int(u.get("errors") or 0),
                "total_tokens": int(u.get("total_tokens") or 0),
                "prompt_tokens": tot_prompt,
                "completion_tokens": int(u.get("completion_tokens") or 0),
                "credit": round(float(u.get("credit") or 0.0), 4),
                "cache_hit_rate": (tot_cached / tot_prompt) if tot_prompt > 0 else None,
            },
            "models": models,
        })
        return True

    if path in ("/api/stats/repair-usage", "/api/stats/rebuild-usage") and method == "POST":
        with _USAGE_CACHE_LOCK:
            _USAGE_CACHE["size"] = -1
        rows = _load_usage_rows(px)
        tok = sum(r["total_tokens"] for r in rows if not r["error"])
        handler._json(200, {
            "repaired": 0, "requests": len(rows), "tokens": tok,
            "rows_before": len(rows), "rows_after": len(rows), "tokens_delta": 0,
        })
        return True

    # ── 9. Request Logs ───────────────────────────────────────────────────
    if path == "/api/logs" and method == "GET":
        try:
            payload = _build_logs_page(px, query)
        except ValueError as exc:
            _detail_error(handler, 400, str(exc))
            return True
        handler._json(200, payload)
        return True

    if path == "/api/logs/clear" and method == "POST":
        try:
            io_lock = getattr(px, "_USAGE_IO_LOCK", None)
            io_ctx = io_lock if io_lock is not None else contextlib.nullcontext()
            with io_ctx:
                with px._lock:
                    with open(px.USAGE_LOG, "w", encoding="utf-8"):
                        pass
                    if isinstance(getattr(px, "_usage", None), dict) and callable(getattr(px, "_empty_stats", None)):
                        px._usage.clear()
                        px._usage.update(px._empty_stats())
            with _USAGE_CACHE_LOCK:
                _USAGE_CACHE["size"] = -1
        except OSError as exc:
            _detail_error(handler, 500, str(exc))
            return True
        handler._json(200, {"ok": True})
        return True

    if path == "/api/logs/account-backfill" and method == "GET":
        rows = _load_usage_rows(px)
        filled = sum(1 for r in rows if r["account_uid"])
        handler._json(200, {
            "mode": "native", "source": px.USAGE_LOG, "checked_at": int(time.time()),
            "lines": len(rows), "parsed": len(rows), "filled": filled,
            "error": "", "exists": os.path.isfile(px.USAGE_LOG), "hint": "",
        })
        return True

    # ── 10. Qoder Native Settings, Routing, Diagnostics ───────────────────
    if path == "/api/qoder/settings":
        def _enrich_settings_view(v):
            v["current_realm"] = px.CURRENT_REALM
            v["auto_realm"] = bool(px.AUTO_REALM_ENABLED)
            v["banned_models"] = px.qoder_settings.banned_models(px.ACCOUNTS_DIR)
            v["tool_echo_mode_setting"] = px.qoder_settings.tool_echo_mode(px.ACCOUNTS_DIR)
            v["anthropic_thinking_setting"] = px.qoder_settings.anthropic_thinking(px.ACCOUNTS_DIR)
            sd = v.get("shutdown")
            if isinstance(sd, dict) and sd.get("can_shutdown"):
                if not _is_direct_loopback(handler):
                    sd = dict(sd)
                    sd["can_shutdown"] = False
                    v["shutdown"] = sd
            return v

        if method == "GET":
            view = _enrich_settings_view(px.runtime_settings_view())
            view["health"] = {
                "version": px.VERSION,
                "pid": os.getpid(),
                "started_at": int(px.STARTED_AT),
                "risk": px.risk_snapshot(),
                "queue_observation": px.queue_observation_snapshot(),
                "env": px.env_report(),
            }
            handler._json(200, view)
            return True
        if method == "POST":
            body = _read_json_body(handler) or {}
            try:
                if "omit_default_system_prompt" in body:
                    px.qoder_settings.set_omit_default_system_prompt(px.ACCOUNTS_DIR, bool(body["omit_default_system_prompt"]))
                if "identity_guard" in body:
                    px.qoder_settings.set_identity_guard(px.ACCOUNTS_DIR, bool(body["identity_guard"]))
                if "anthropic_thinking" in body:
                    px.qoder_settings.set_anthropic_thinking(px.ACCOUNTS_DIR, str(body["anthropic_thinking"] or ""))
                if "tool_echo_mode" in body:
                    px.qoder_settings.set_tool_echo_mode(px.ACCOUNTS_DIR, str(body["tool_echo_mode"] or ""))
                if "web_tools" in body:
                    px.qoder_settings.set_web_tools_enabled(px.ACCOUNTS_DIR, bool(body["web_tools"]))
                if "banned_models" in body:
                    px.qoder_settings.set_banned_models(px.ACCOUNTS_DIR, body["banned_models"])
                if "auth_disabled" in body and not px.NETWORK_AUTH_REQUIRED:
                    px.qoder_settings.set_auth_disabled(px.ACCOUNTS_DIR, bool(body["auth_disabled"]))
                if "cookie_secure" in body:
                    px.qoder_settings.set_cookie_secure(px.ACCOUNTS_DIR, bool(body["cookie_secure"]))
                if "team_max_concurrency" in body:
                    px.qoder_settings.set_team_max_concurrency(px.ACCOUNTS_DIR, body["team_max_concurrency"])
                if "realm" in body:
                    qr = to_qoder_realm(body["realm"])
                    if qr in ("cn", "intl"):
                        px.save_persisted_realm(qr)
            except Exception as exc:
                _detail_error(handler, 400, str(exc))
                return True
            view = _enrich_settings_view(px.runtime_settings_view())
            handler._json(200, view)
            return True

    if path == "/api/qoder/shutdown" and method == "POST":
        body = _read_json_body(handler) or {}
        if body.get("confirm") is not True:
            _detail_error(handler, 400, "confirm=true required")
            return True
        return handler._handle_admin("/admin/shutdown", {"confirm": True}) or True

    if path == "/api/qoder/diag/queue" and method == "POST":
        body = _read_json_body(handler) or {}
        if body.get("realm"):
            body["realm"] = to_qoder_realm(body["realm"]) or px.CURRENT_REALM
        return handler._handle_diag_queue(body) or True

    if path == "/api/settings/pricing":
        if method == "GET":
            handler._json(200, _build_pricing_info(px))
            return True
        if method == "PUT":
            body = _read_json_body(handler, allow_empty=True, expect_dict=False)
            ov_path = os.path.join(px.USAGE_DIR, "pricing-overrides.json")
            try:
                if body is None or body == {}:
                    ov = None
                elif isinstance(body, dict) and "override" in body:
                    ov = body.get("override")
                else:
                    ov = body
                if not ov:
                    if os.path.isfile(ov_path):
                        os.remove(ov_path)
                else:
                    if not isinstance(ov, dict):
                        raise ValueError('override 必须为 JSON 对象，例如 {"cmodel": {"in": 3.0, "cached": 0.75, "out": 15.0}}')
                    def _valid_price(val, label):
                        if isinstance(val, bool):
                            raise ValueError('模型 "%s" 价格必须为非负有限数值' % label)
                        num = float(val)
                        if not math.isfinite(num) or num < 0:
                            raise ValueError('模型 "%s" 价格必须为非负有限数值' % label)
                        return num

                    normalized = {}
                    for k, v in ov.items():
                        ks = str(k or "").strip()
                        if not ks:
                            continue
                        if isinstance(v, dict):
                            pin = _valid_price(v.get("in", 0), ks)
                            pca = _valid_price(v.get("cached", pin), ks)
                            pout = _valid_price(v.get("out", 0), ks)
                            normalized[ks] = {"in": pin, "cached": pca, "out": pout}
                        elif isinstance(v, list) and len(v) == 3:
                            normalized[ks] = {
                                "in": _valid_price(v[0], ks),
                                "cached": _valid_price(v[1], ks),
                                "out": _valid_price(v[2], ks),
                            }
                        else:
                            raise ValueError('模型 "%s" 价格格式无效，需要 {"in", "cached", "out"} 或 [in, cached, out]' % ks)
                    if not normalized:
                        raise ValueError("未找到有效的模型价格项")
                    os.makedirs(px.USAGE_DIR, exist_ok=True)
                    serialized = json.dumps(normalized, ensure_ascii=False, indent=2, allow_nan=False)
                    atomic_fn = getattr(px, "_atomic_write_text", None)
                    if callable(atomic_fn):
                        atomic_fn(ov_path, serialized)
                    else:
                        fd, tmp_path = tempfile.mkstemp(prefix=".pricing.", suffix=".tmp", dir=px.USAGE_DIR)
                        try:
                            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                                fh.write(serialized)
                            os.replace(tmp_path, ov_path)
                        except Exception:
                            try:
                                os.unlink(tmp_path)
                            except OSError:
                                pass
                            raise
                with _USAGE_CACHE_LOCK:
                    _USAGE_CACHE["size"] = -1
            except Exception as exc:
                _detail_error(handler, 400, str(exc))
                return True
            handler._json(200, _build_pricing_info(px))
            return True

    if path == "/api/settings/proxy":
        def _build_proxy_settings_view():
            stored = px.qoder_settings.outbound_proxy(px.ACCOUNTS_DIR)
            mode = stored.get("mode") or "env"
            raw_url = stored.get("url") or ""
            sanitized_url = px.qoder_accounts.sanitize_proxy_url(raw_url) if raw_url else ""
            has_auth = "***@" in sanitized_url
            env_map = px.qoder_accounts._proxy_map_from_env()
            env_p = env_map.get("https") or env_map.get("http") or ""
            env_sanitized = px.qoder_accounts.sanitize_proxy_url(env_p) if env_p else ""
            sys_map = px.qoder_accounts.read_system_proxy_map(force=True)
            sys_p = sys_map.get("https") or sys_map.get("http") or ""
            sys_sanitized = px.qoder_accounts.sanitize_proxy_url(sys_p) if sys_p else ""
            eff_map = px.qoder_accounts.effective_global_proxy_map(mode=mode, url=raw_url, force_system=True)
            eff_p = eff_map.get("https") or eff_map.get("http") or ""
            eff_sanitized = px.qoder_accounts.sanitize_proxy_url(eff_p) if eff_p else ""
            if mode == "direct":
                source = "direct"
            elif mode == "custom" and eff_sanitized:
                source = "custom"
            elif mode == "system":
                source = "system" if sys_sanitized else ("env" if env_sanitized else "none")
            else:
                source = "env" if env_sanitized else "none"
            probe_target = ("https://api.qoder.sh"
                            if px.CURRENT_REALM == "intl"
                            else "https://gateway.qoder.com.cn")
            return {
                "mode": mode,
                "url": sanitized_url,
                "has_auth": has_auth,
                "effective": eff_sanitized,
                "effective_enabled": bool(eff_sanitized),
                "source": source,
                "system_proxy_detected": sys_sanitized,
                "env_http_proxy": env_sanitized,
                "env_update_proxy": "",
                "http_proxy": sanitized_url or eff_sanitized,
                "update_proxy": "",
                "http_configured": bool(raw_url),
                "update_configured": False,
                "probe_url": probe_target,
                "global_proxy_enabled": bool(eff_sanitized),
            }

        if method == "GET":
            handler._json(200, _build_proxy_settings_view())
            return True
        if method in ("PUT", "POST"):
            body = _read_json_body(handler)
            if body is None:
                return True
            try:
                if "mode" in body:
                    mode = str(body.get("mode") or "env").strip().lower()
                    url_arg = body.get("url") if "url" in body else body.get("http_proxy")
                else:
                    enabled = body.get("global_proxy_enabled")
                    url_arg = body.get("http_proxy")
                    if enabled is False:
                        mode = "direct"
                    elif url_arg:
                        mode = "custom"
                    else:
                        mode = "env"
                px.qoder_settings.set_outbound_proxy(px.ACCOUNTS_DIR, mode, url_arg)
                px.load_persisted_outbound_proxy()
            except ValueError as exc:
                _detail_error(handler, 400, str(exc))
                return True
            except Exception as exc:
                _detail_error(handler, 500, str(exc))
                return True
            handler._json(200, _build_proxy_settings_view())
            return True

    if path == "/api/settings/proxy/probe" and method == "POST":
        body = _read_json_body(handler, allow_empty=True)
        if body is None:
            return True
        stored = px.qoder_settings.outbound_proxy(px.ACCOUNTS_DIR)
        cand_mode = str(body.get("mode") or stored.get("mode") or "env").strip().lower()
        if cand_mode not in px.qoder_settings.OUTBOUND_PROXY_MODES:
            _detail_error(handler, 400, "不支持的代理模式: %s" % cand_mode)
            return True
        cand_url_raw = body.get("url") if "url" in body else stored.get("url", "")
        cand_url = str(cand_url_raw or "").strip()
        stored_url = str(stored.get("url") or "").strip()
        if cand_url and stored_url and cand_url == px.qoder_accounts.sanitize_proxy_url(stored_url):
            cand_url = stored_url
        if cand_mode == "custom":
            if not cand_url:
                _detail_error(handler, 400, "请先填写代理地址再测试连通性")
                return True
            norm_u, err_u = px.qoder_settings._validate_http_proxy_url(cand_url)
            if err_u:
                _detail_error(handler, 400, err_u)
                return True
            cand_url = norm_u
        eff_map = px.qoder_accounts.effective_global_proxy_map(
            mode=cand_mode, url=cand_url, force_system=True)
        eff_raw = eff_map.get("https") or eff_map.get("http") or ""
        eff_sanitized = px.qoder_accounts.sanitize_proxy_url(eff_raw) if eff_raw else ""
        target = ("https://api.qoder.sh/"
                  if px.CURRENT_REALM == "intl"
                  else "https://gateway.qoder.com.cn/")
        t0 = time.perf_counter()
        ok = False
        status_code = 0
        err_msg = ""
        try:
            req = urllib.request.Request(target, method="HEAD", headers={"User-Agent": "qoder2api/Probe"})
            opener = px.qoder_accounts._opener_for_request(follow_redirects=False, proxy_map=eff_map)
            with opener.open(req, timeout=6) as resp:
                status_code = int(getattr(resp, "status", 200) or 200)
                ok = True
        except urllib.error.HTTPError as exc:
            status_code = int(getattr(exc, "code", 0) or 0)
            # 407 = 代理鉴权失败；其余来自上游 TLS 服务器的 HTTP 响应（含 404/405/403）说明代理隧道已打通
            if status_code == 407:
                ok = False
                err_msg = "代理需要身份验证（HTTP 407），请检查用户名和密码"
            elif 100 <= status_code < 500:
                ok = True
            else:
                ok = False
                err_msg = "上游返回 HTTP %d" % status_code
        except Exception as exc:
            ok = False
            err_msg = px._friendly_net_error(exc, eff_sanitized or target)
        latency_ms = int(round((time.perf_counter() - t0) * 1000))
        handler._json(200, {
            "ok": ok,
            "ms": latency_ms,
            "latency_ms": latency_ms,
            "status": status_code,
            "target": target.rstrip("/"),
            "mode": cand_mode,
            "effective": eff_sanitized,
            "error": err_msg,
        })
        return True

    if path == "/api/settings/webhooks":
        import qoder_webhooks
        if method == "GET":
            cfg = px.qoder_settings.webhooks_config(px.ACCOUNTS_DIR)
            handler._json(200, qoder_webhooks.public_view(cfg),
                          extra_headers={"Cache-Control": "no-store"})
            return True
        if method in ("PUT", "POST"):
            body = _read_json_body(handler)
            if body is None:
                return True
            try:
                saved = px.qoder_settings.set_webhooks_config(px.ACCOUNTS_DIR, body)
            except ValueError as exc:
                _detail_error(handler, 400, str(exc))
                return True
            except Exception as exc:
                _detail_error(handler, 500, str(exc))
                return True
            handler._json(200, qoder_webhooks.public_view(saved),
                          extra_headers={"Cache-Control": "no-store"})
            return True

    if path == "/api/settings/webhooks/test" and method == "POST":
        import qoder_webhooks
        client_ip = (getattr(handler, "client_address", None) or ["local"])[0]
        now_m = time.monotonic()
        with _WEBHOOK_TEST_RATE_LOCK:
            hits = [t for t in _WEBHOOK_TEST_RATE_HITS.get(client_ip, []) if now_m - t < 60.0]
            if len(hits) >= _WEBHOOK_TEST_MAX_PER_MIN:
                retry_sec = max(1, int(60.0 - (now_m - hits[0]) + 0.9))
                _WEBHOOK_TEST_RATE_HITS[client_ip] = hits
                handler._json(429, {"detail": "Webhook 测试请求过于频繁，请 %d 秒后重试" % retry_sec},
                              extra_headers={"Retry-After": str(retry_sec), "Cache-Control": "no-store"})
                return True
            hits.append(now_m)
            _WEBHOOK_TEST_RATE_HITS[client_ip] = hits
            if len(_WEBHOOK_TEST_RATE_HITS) > 256:
                for k in [k for k, v in _WEBHOOK_TEST_RATE_HITS.items() if not v or now_m - v[-1] >= 60.0]:
                    _WEBHOOK_TEST_RATE_HITS.pop(k, None)
        body = _read_json_body(handler, allow_empty=True) or {}
        stored = px.qoder_settings.webhooks_config(px.ACCOUNTS_DIR)
        target = None
        if isinstance(body.get("target"), dict):
            try:
                norm = qoder_webhooks.normalize_webhooks_config(
                    {"targets": [body["target"]]},
                    prev=stored,
                    validate_urls=True,
                    resolve_dns=False,
                )
                target = norm["targets"][0]
            except ValueError as exc:
                _detail_error(handler, 400, str(exc))
                return True
        else:
            tid = str(body.get("target_id") or "").strip()
            for t_item in (stored.get("targets") or []):
                if t_item.get("id") == tid:
                    target = t_item
                    break
            if target is None:
                _detail_error(handler, 404, "未找到对应的 Webhook 通道")
                return True
        rec = qoder_webhooks.send_one(
            target,
            "test",
            "Webhook 测试通知",
            "这是一条来自 qoder2api 的告警连通性测试消息，说明该通道已配置成功。",
            severity="info",
            details={"version": getattr(px, "VERSION", ""), "realm": getattr(px, "CURRENT_REALM", "cn")},
        )
        handler._json(200, rec, extra_headers={"Cache-Control": "no-store"})
        return True

    if path == "/api/settings/routing":
        def _build_routing_view():
            cfg = px.qoder_routing.load_config(px.ACCOUNTS_DIR)
            lim_win = int(px.qoder_settings.limit_value(px.ACCOUNTS_DIR, "expiring_window_days") or 0)
            exp_accounts = []
            for a in _pool_accounts(px):
                fn = getattr(a, "expiring_credit_summary", None)
                s = fn() if callable(fn) else {}
                if s.get("soonest_days") is not None:
                    exp_accounts.append({
                        "uid": a.uid,
                        "nickname": str(getattr(a, "nickname", "") or a.uid[:8]),
                        "realm": to_ui_realm(getattr(a, "realm", "cn")),
                        "soonest_days": round(float(s["soonest_days"]), 2),
                        "expiring_remain": int(s.get("expiring_remain") or 0),
                        "exclusive_remain": int(s.get("exclusive_remain") or 0),
                        "matched_exclusive": bool(s.get("matched_exclusive")),
                        "packages": s.get("packages") or [],
                    })
            exp_accounts.sort(key=lambda x: (x["soonest_days"], -x["exclusive_remain"], -x["expiring_remain"]))
            return {
                "policy": cfg["policy"],
                "rules": cfg["rules"],
                "tiers": cfg["tiers"],
                "configured": bool(cfg.get("configured")),
                "board_enabled": bool(cfg.get("board_enabled")),
                "revision": cfg.get("revision") or "",
                "strategies": list(px.qoder_routing.STRATEGIES),
                "limits_expiring_window_days": lim_win,
                "expiring_accounts": exp_accounts,
            }

        if method == "GET":
            try:
                handler._json(200, _build_routing_view(), extra_headers={"Cache-Control": "no-store"})
            except ValueError as exc:
                _detail_error(handler, 500, str(exc))
            return True
        if method in ("PUT", "POST"):
            body = _read_json_body(handler)
            if body is None:
                return True
            try:
                old_cfg = px.qoder_routing.load_config(px.ACCOUNTS_DIR)
                pol_in = body.get("policy")
                if pol_in is None and any(k in body for k in (
                    "strategy", "session_affinity", "request_retry",
                    "max_retry_accounts", "expiring_window_days",
                )):
                    pol_in = dict(old_cfg.get("policy") or px.qoder_routing.DEFAULT_POLICY)
                    for k in ("strategy", "session_affinity", "request_retry",
                              "max_retry_accounts", "expiring_window_days"):
                        if k in body:
                            pol_in[k] = body[k]
                saved = px.qoder_routing.save_config(
                    px.ACCOUNTS_DIR,
                    rules=body.get("rules"),
                    tiers=body.get("tiers"),
                    policy=pol_in,
                    expected_revision=body.get("revision"),
                )
                # Keep global limits.expiring_window_days synchronized with policy
                # without clobbering per-realm overrides or hijacking round-robin.
                if pol_in is not None and "expiring_window_days" in (saved.get("policy") or {}):
                    saved_strat = str((saved.get("policy") or {}).get("strategy") or "round-robin")
                    win_val = int(saved["policy"]["expiring_window_days"] or 0)
                    eff_global_win = win_val if saved_strat == "expiring-first" else 0
                    px.qoder_settings.set_limit(px.ACCOUNTS_DIR, "expiring_window_days", "global", eff_global_win)
                    if px.POOL is not None:
                        if hasattr(px.POOL, "apply_settings") and hasattr(px.qoder_settings, "limits_data"):
                            px.POOL.apply_settings(limits_data=px.qoder_settings.limits_data(px.ACCOUNTS_DIR))
                        elif hasattr(px.POOL, "apply_quota_limits"):
                            px.POOL.apply_quota_limits(limits={"expiring_window_days": eff_global_win})
            except ValueError as exc:
                _detail_error(handler, 400, str(exc))
                return True
            except Exception as exc:
                _detail_error(handler, 500, str(exc))
                return True
            handler._json(200, _build_routing_view(), extra_headers={"Cache-Control": "no-store"})
            return True

    if path == "/api/settings/routing/preview" and method == "POST":
        body = _read_json_body(handler, allow_empty=True) or {}
        model = str(body.get("model") or "auto").strip() or "auto"
        realm_raw = str(body.get("realm") or "").strip()
        req_realm = to_qoder_realm(realm_raw) if realm_raw else ""
        draft_cfg = None
        if isinstance(body.get("draft"), dict):
            try:
                cur = px.qoder_routing.load_config(px.ACCOUNTS_DIR)
                d_in = body["draft"]
                draft_cfg = {
                    "rules": px.qoder_routing.normalize_rules(d_in.get("rules", cur["rules"])),
                    "tiers": px.qoder_routing.normalize_tiers(d_in.get("tiers", cur["tiers"])),
                    "policy": px.qoder_routing.normalize_policy(d_in.get("policy", cur["policy"])),
                    "configured": True,
                    "board_enabled": bool(d_in.get("tiers") or cur.get("board_enabled")),
                }
            except ValueError as exc:
                _detail_error(handler, 400, str(exc))
                return True
        try:
            fallback_r = (
                px.detect_model_realm(model)
                if callable(getattr(px, "detect_model_realm", None))
                else None
            ) or getattr(px, "CURRENT_REALM", "cn")
            res = px.qoder_routing.preview(
                px.ACCOUNTS_DIR,
                _pool_accounts(px),
                model,
                realm=req_realm or None,
                config=draft_cfg,
                fallback_realm=fallback_r,
            )
        except ValueError as exc:
            _detail_error(handler, 400, str(exc))
            return True
        handler._json(200, res, extra_headers={"Cache-Control": "no-store"})
        return True

    if path == "/api/settings/model-map":
        if method == "GET":
            handler._json(200, {})
            return True
        if method == "POST":
            handler._json(200, {})
            return True

    # ── 11. System / Versions / Changelog / Update ────────────────────────
    if path == "/api/system/versions" and method == "GET":
        handler._json(200, {
            "manager": px.VERSION,
            "upstream_connected": True,
            "upstream_accounts": len(_pool_accounts(px)),
            "upstream_dir": px.ACCOUNTS_DIR,
        })
        return True

    if path == "/api/system/changelog" and method == "GET":
        handler._json(200, _parse_changelog(px))
        return True

    if path == "/api/system/update-status" and method == "GET":
        handler._json(200, _build_update_status_payload(px),
                      extra_headers={"Cache-Control": "no-store"})
        return True

    if path == "/api/system/update-status" and method == "DELETE":
        _sync_installer_exit(px)
        with _UPDATE_JOB_LOCK:
            if _UPDATE_JOB["running"]:
                _detail_error(handler, 409, "update is currently running")
                return True
            _UPDATE_JOB.update({
                "running": False, "ok": None, "step": "", "mode": "",
                "from_version": "", "to_version": "", "logs": [],
                "started_at": None, "finished_at": None, "duration": None,
                "pid": None, "error": "", "restarting": False,
                "rolled_back": False, "touched": False,
            })
        try:
            px.qoder_updater._STATE["installer_proc"] = None
        except Exception:
            pass
        clear_fn = getattr(px.qoder_updater, "clear_persisted_status", None)
        if callable(clear_fn):
            clear_fn(_update_status_file(px))
        handler._json(200, {"ok": True})
        return True

    if path == "/api/system/update" and method == "POST":
        if getattr(px, "UPDATE_DISABLED", False):
            _detail_error(handler, 403, "update is disabled (QD_UPDATE_DISABLE=1)")
            return True
        install_mode = _update_detect_mode(px)
        if install_mode == "docker":
            _detail_error(handler, 409,
                          "运行在容器里：镜像重建会覆盖本地改动，请在宿主机执行 "
                          "docker compose pull && docker compose up -d")
            return True
        allow_remote_fn = getattr(px, "_update_allow_remote", None)
        allow_remote = bool(allow_remote_fn()) if callable(allow_remote_fn) else False
        if not allow_remote and not _is_direct_loopback(handler):
            _detail_error(handler, 403,
                          "update is loopback-only and rejects forwarded requests "
                          "(set QD_UPDATE_ALLOW_REMOTE=1 to allow)")
            return True
        body = _read_json_body(handler, allow_empty=True)
        target_tag = str((body or {}).get("tag") or "").strip() or None
        if target_tag:
            try:
                target_tag = px.qoder_updater.validate_tag(target_tag)
            except Exception as exc:
                _detail_error(handler, 400, str(exc))
                return True
        _sync_installer_exit(px)
        with _UPDATE_JOB_LOCK:
            if _UPDATE_JOB["running"] or px.qoder_updater.state().get("running"):
                _detail_error(handler, 409, "another update is already running")
                return True
            _UPDATE_JOB.update({
                "running": True,
                "ok": None,
                "step": "checking",
                "mode": install_mode,
                "from_version": px.VERSION,
                "to_version": (target_tag or "").lstrip("vV"),
                "logs": [{"ts": int(time.time()), "level": "info", "text": "Starting update (" + install_mode + ")"}],
                "started_at": int(time.time()),
                "finished_at": None,
                "duration": None,
                "pid": None,
                "error": "",
                "restarting": False,
                "rolled_back": False,
                "touched": True,
            })
        threading.Thread(
            target=_run_system_update_job,
            args=(px, install_mode, target_tag),
            daemon=True,
            name="qoder-system-update",
        ).start()
        handler._json(200, {"ok": True, "message": "update started", "install_mode": install_mode})
        return True

    if path == "/api/system/check-update" and method == "GET":
        force = str((query.get("force") or ["false"])[0]).lower() in ("1", "true", "yes")
        if force:
            _checker = getattr(px, "_same_origin_request_ok", None)
            if callable(_checker) and not _checker(getattr(handler, "headers", None)):
                _detail_error(handler, 403, "跨站请求已被拦截（CSRF 保护）")
                return True
        now = time.time()
        cached_hit = False
        info = None
        if not force:
            with _UPDATE_CACHE_LOCK:
                if _UPDATE_CACHE["data"] is not None and now - _UPDATE_CACHE["at"] < 300:
                    info = dict(_UPDATE_CACHE["data"])
                    cached_hit = True
        if info is None:
            try:
                rel = px.qoder_updater.latest_release(timeout=6)
                latest_ver = str(rel.get("version") or px.VERSION).lstrip("vV")
                cur_t = px.qoder_updater._version_tuple(px.VERSION)
                lat_t = px.qoder_updater._version_tuple(latest_ver)
                has_installer = bool(str(rel.get("installer_url") or "").strip())
                has_checksum = bool(
                    str(rel.get("checksums_url") or "").strip()
                    or str(rel.get("installer_sha256_url") or "").strip()
                )
                info = {
                    "latest": latest_ver,
                    "has_update": lat_t > cur_t,
                    "url": str(rel.get("url") or "https://github.com/winter-maple/qoder2api/releases"),
                    "error": "",
                    "notes": str(rel.get("release_notes") or "")[:2000],
                    "installer_ready": has_installer and has_checksum,
                    "assets_ready": bool(str(rel.get("tarball") or "").strip()) and has_checksum,
                }
            except Exception as exc:
                is_no_release = getattr(exc, "code", None) == 404
                info = {
                    "latest": px.VERSION,
                    "has_update": False,
                    "url": "https://github.com/winter-maple/qoder2api/releases",
                    "error": "" if is_no_release else str(exc)[:200],
                    "notes": "",
                    "installer_ready": False,
                    "assets_ready": False,
                }
            with _UPDATE_CACHE_LOCK:
                _UPDATE_CACHE["at"] = now
                _UPDATE_CACHE["data"] = dict(info)
        latest = str(info.get("latest") or px.VERSION)
        has_upd = bool(info.get("has_update"))
        can_apply, blocked_reasons, install_mode = _update_blocked_reasons(px, handler, info)
        assets_ready = bool(info.get("installer_ready") if install_mode == "windows_installer" else info.get("assets_ready", True))
        handler._json(200, {
            "checked_at": int(now),
            "cached": cached_hit,
            "manager": {
                "current": px.VERSION, "latest": latest, "has_update": has_upd,
                "error": str(info.get("error") or ""),
                "url": str(info.get("url") or "https://github.com/winter-maple/qoder2api/releases"),
                "assets_ready": assets_ready,
                "installer_ready": bool(info.get("installer_ready")),
                "install_mode": install_mode,
                "can_apply": can_apply,
                "blocked_reasons": blocked_reasons,
                "release_notes": str(info.get("notes") or "")[:2000],
                "repo": "winter-maple/qoder2api",
            },
            "upstream": {
                "current": px.VERSION, "latest": px.VERSION, "has_update": False,
                "error": "", "date": "", "subject": "", "repo": "winter-maple/qoder2api",
            },
            "has_any": has_upd,
        })
        return True

    _detail_error(handler, 404, "unsupported api endpoint: %s" % path)
    return True


def _handle_playground_chat(px, handler):
    """Stream real OpenAI Chat Completions for the built-in Playground."""
    try:
        body = _read_json_body(handler) or {}
    except Exception as exc:
        _detail_error(handler, 400, "JSON 错误: %s" % exc)
        return True

    model = str(body.get("model") or "auto").strip()
    qr = to_qoder_realm(body.get("realm")) or px.CURRENT_REALM or "cn"
    effort = str(body.get("reasoning_effort") or "").strip()
    messages = body.get("messages") or []
    if not messages:
        _detail_error(handler, 400, "messages 不能为空")
        return True

    payload = {
        "model": model,
        "messages": messages,
        "stream": True,
    }
    if effort:
        payload["reasoning_effort"] = effort

    px.normalize_tool_choice(payload)
    px.normalize_tools(payload)
    t_start = time.time()
    req_effort, intent = px.reasoning_request(payload)
    session_key = px.extract_session_key(handler.headers, payload)
    fp = px.prompt_fingerprint(payload.get("messages"))
    account = None
    with track_inflight():
        usage_ctx = {"tenant_scope": "panel-playground", "_key_entry": None,
                     "effort_requested": req_effort, "reasoning_intent": intent,
                     "protocol": "openai_chat"}
        try:
            blocked = handler._model_precheck(model, qr)
            if blocked:
                _detail_error(handler, 400, blocked)
                return True
            upstream, account, _ = px.open_upstream(
                payload, session_key=session_key, target_realm=qr, usage_ctx=usage_ctx)
        except px.qoder_traffic_guard.TrafficGuardRejected as exc:
            ra = max(1, int(getattr(exc, "retry_after", 2) or 2))
            detail = "本地并发保护已达上限，请稍后重试: %s" % exc.detail
            px.record_error(model, 429, detail[:300],
                            elapsed_ms=int((time.time() - t_start) * 1000),
                            stream=True, account=account.uid if account else None,
                            key_id="panel-playground", session_trace=usage_ctx)
            handler._json(429, {"detail": detail}, extra_headers={"Retry-After": str(ra), "Cache-Control": "no-store"})
            return True
        except px.RateLimited as exc:
            ra = max(1, int(getattr(exc, "wait", 60) or 60))
            detail = str(getattr(exc, "detail", "") or exc)[:300]
            px.record_error(model, 429, detail,
                            elapsed_ms=int((time.time() - t_start) * 1000),
                            stream=True, account=account.uid if account else None,
                            key_id="panel-playground", session_trace=usage_ctx)
            handler._json(429, {"detail": detail}, extra_headers={"Retry-After": str(ra), "Cache-Control": "no-store"})
            return True
        except Exception as exc:
            px.record_error(model, 502, str(exc)[:300],
                            elapsed_ms=int((time.time() - t_start) * 1000),
                            stream=True, account=account.uid if account else None,
                            key_id="panel-playground", session_trace=usage_ctx)
            _detail_error(handler, 502, str(exc))
            return True

        with upstream:
            holder = {"usage": None}
            first_ms = None
            _inner_sse = px.iter_inner_sse(upstream, holder=holder, chat_display=True)
            _recover_fn = getattr(px, "recover_leaked_tool_calls", None)
            if callable(_recover_fn):
                _tool_names_fn = getattr(px, "_tool_names_from_payload", None)
                _allowed = _tool_names_fn(payload) if callable(_tool_names_fn) else None
                raw_iter = iter(_recover_fn(_inner_sse, allowed_names=_allowed, audit=usage_ctx))
            else:
                raw_iter = iter(_inner_sse)
            # Pull first chunk BEFORE committing HTTP 200 SSE headers so upstream
            # envelope errors (429 / 10605 queue / 403 / 503) return a real HTTP error JSON.
            try:
                first_chunk = next(raw_iter, None)
            except Exception as exc:
                st_code = int(getattr(exc, "status", 0) or (429 if isinstance(exc, px.RateLimited) else 502))
                detail = str(getattr(exc, "detail", "") or exc)[:300]
                px.record_error(model, st_code, detail,
                                elapsed_ms=int((time.time() - t_start) * 1000),
                                stream=True, account=account.uid if account else None,
                                key_id="panel-playground", session_trace=usage_ctx)
                _detail_error(handler, st_code, detail)
                return True

            def _chained_chunks():
                if first_chunk is not None:
                    yield first_chunk
                for item in raw_iter:
                    yield item

            handler._sse_begin()
            stream_ok = True
            _abort_fn = getattr(px, "_abort_upstream", None)
            try:
                for chunk in px.sse_with_heartbeat(
                    _chained_chunks(), handler._sse_write,
                    **({"on_cancel": lambda: _abort_fn(upstream)} if callable(_abort_fn) else {}),
                ):
                    if first_ms is None:
                        first_ms = int((time.time() - t_start) * 1000)
                    handler._sse_write(chunk)
                handler._sse_write(b"data: [DONE]\n\n")
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                stream_ok = False
                return True
            except Exception as exc:
                stream_ok = False
                st_code = int(getattr(exc, "status", 0) or (429 if isinstance(exc, px.RateLimited) else 502))
                detail = str(getattr(exc, "detail", "") or exc)[:300]
                px.record_error(model, st_code, detail,
                                elapsed_ms=int((time.time() - t_start) * 1000),
                                stream=True, account=account.uid if account else None,
                                key_id="panel-playground", session_trace=usage_ctx)
                err_chunk = {"choices": [{"index": 0, "delta": {"content": "\n[Error: %s]" % detail}, "finish_reason": "stop"}]}
                handler._sse_write(("data: %s\n\n" % json.dumps(err_chunk, ensure_ascii=False)).encode("utf-8"))
                handler._sse_write(b"data: [DONE]\n\n")
            finally:
                wall = int((time.time() - t_start) * 1000)
                if stream_ok and holder.get("usage"):
                    gen_ms = max(1, wall - first_ms) if first_ms is not None else wall
                    px.record_usage(
                        model, holder["usage"], stream=True, elapsed_ms=wall,
                        ttft_ms=first_ms, gen_ms=gen_ms, fp=fp,
                        account=account.uid if account else None,
                        effort=usage_ctx.get("effort"),
                        effort_requested=req_effort,
                        key_id="panel-playground",
                        realm_reason=usage_ctx.get("realm_reason", ""),
                        session_trace=usage_ctx,
                    )
                handler._sse_end()
    return True
