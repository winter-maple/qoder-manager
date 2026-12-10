"""WebUI telemetry, usage JSONL parsing, stats, logs, model catalog, and playground routes.

Extracted from ``qoder_wb_compat.py`` as part of the domain-module split.
Zero external dependencies (Python standard library only).
"""
import collections
import contextlib
import datetime
import json
import math
import os
import sys
import threading
import time


def _wb():
    """Return the facade ``qoder_wb_compat`` module lazily (avoids circular imports)."""
    mod = sys.modules.get("qoder_wb_compat")
    if mod is None:
        import qoder_wb_compat as mod
    return mod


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
    wb = _wb()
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

    prompt_tok = max(0, wb._safe_int(raw.get("prompt_tokens"), 0))
    comp_tok = max(0, wb._safe_int(raw.get("completion_tokens"), 0))
    total_tok_raw = raw.get("total_tokens")
    total_tok = max(0, wb._safe_int(total_tok_raw, prompt_tok + comp_tok)) if total_tok_raw is not None else (prompt_tok + comp_tok)
    cached_raw = raw.get("cached_tokens")
    cached_reported = raw.get("cached_reported")
    if cached_reported is False and (cached_raw is None or wb._safe_int(cached_raw, 0) == 0):
        cached_tok = None
    elif cached_raw is not None:
        c_parsed = wb._safe_int(cached_raw, -1)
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
        credit_parsed = wb._safe_float(raw.get("credit"), None)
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
    acc_switches = wb._safe_int(raw.get("account_switches"), _count_attempt_switches(attempts))
    raw_tnames = raw.get("tool_names")
    tool_names = [str(n) for n in raw_tnames if n] if isinstance(raw_tnames, list) else []
    tool_call_cnt = wb._safe_int(
        raw.get("tool_call_count"),
        (len(tool_names) or 1) if raw.get("output_has_tool_call") else 0,
    )
    out_reason_chars = wb._safe_int(raw.get("output_reasoning_chars"), 0)
    out_content_chars = wb._safe_int(raw.get("output_content_chars"), 0)
    reason_tok = wb._safe_int(raw.get("reasoning_tokens"), 0)
    return {
        "id": idx,
        "ts": ts,
        "day": wb._local_day(ts),
        "hour": wb._local_hour(ts),
        "realm": wb.to_ui_realm(row_realm_raw or cur_realm),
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
        "channel": wb._classify_channel(ua),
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
    wb = _wb()
    parse_range = getattr(wb, "_parse_jsonl_range", _parse_jsonl_range)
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
                new_rows, new_offset, next_id, head_sig = parse_range(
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
                        a_rows, _, next_id, _ = parse_range(
                            arch_path, 0, next_id, cur_realm, qoder_pricing, overrides, display_map, px,
                        )
                        archive_rows.extend(a_rows)
                if has_live:
                    live_rows, new_offset, next_id, head_sig = parse_range(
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
    wb = _wb()
    qr = wb.to_qoder_realm(ui_realm) or px.CURRENT_REALM or "cn"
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
        is_retiring = bool(
            entry.get("retiring")
            or any(str(t).strip().lower() == "retiring" for t in raw_tags)
        )
        retire_at = str(entry.get("retire_at") or raw_meta.get("retire_at") or "").strip() or None
        has_free_flag = bool(
            entry.get("is_free")
            or raw_meta.get("free")
            or raw_meta.get("is_free")
            or any(str(t).strip().lower() == "free" for t in raw_tags)
        )
        is_truly_free = (pf_f == 0) or (pf_f is None and has_free_flag)

        tags = []
        if is_truly_free:
            tags.append("badge:限时免费")
        if off_peak_now and off_peak and off_peak.get("badge"):
            tags.append("badge:%s" % off_peak["badge"])
        if is_retiring:
            tags.append("retiring")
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
            "retiring": is_retiring,
            "retire_at": retire_at,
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
_HEATMAP_CACHE = {}  # qr -> {"at": ts, "daily": {day: float}}


def _cached_official_daily_credits(px, ui_realm=None):
    """Read per-day official credit consumption from accounts' in-memory heatmap cache."""
    wb = _wb()
    if ui_realm is None or str(ui_realm).strip() == "":
        merged = {}
        for hr in ("cn", "global"):
            for d, v in _cached_official_daily_credits(px, hr).items():
                merged[d] = merged.get(d, 0.0) + float(v or 0.0)
        return merged

    qr = wb.to_qoder_realm(ui_realm) or "cn"
    now = time.time()
    with _HEATMAP_LOCK:
        cached = _HEATMAP_CACHE.get(qr)
        if cached and now - cached["at"] < 60:
            return cached["daily"]

    daily = {}
    for acc in wb._pool_accounts(px):
        if getattr(acc, "realm", "cn") != qr:
            continue
        cu = getattr(acc, "_credit_usage_cache", None)
        if isinstance(cu, tuple) and len(cu) >= 2 and isinstance(cu[1], dict):
            cu = cu[1]
        if isinstance(cu, dict) and cu.get("ok"):
            for item in (cu.get("daily") or []):
                d = item.get("date") or ""
                if d:
                    daily[d] = daily.get(d, 0.0) + wb._safe_float(item.get("value"), 0.0)
    with _HEATMAP_LOCK:
        _HEATMAP_CACHE[qr] = {"at": now, "daily": daily}
    return daily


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
    wb = _wb()
    out = {}
    for e in px.configured_keys():
        rid = str(e.get("id") or "")
        name = str(e.get("name") or rid)
        if rid:
            out[rid] = name
            out[str(wb.key_int_id(rid))] = name
    return out


def _account_label_lookup(px):
    wb = _wb()
    out = {}
    for a in wb._pool_accounts(px):
        nick = str(getattr(a, "nickname", "") or "")
        uid8 = a.uid[:8]
        label = ("%s(%s)" % (nick, uid8)) if nick else uid8
        out[a.uid] = (nick or uid8, uid8, label)
    return out


def _build_stats_summary(px, ui_realm=None):
    wb = _wb()
    rows = _load_usage_rows(px)
    scoped = _filter_rows(rows, ui_realm=ui_realm)
    today = wb._local_day(time.time())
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
            if kr and wb.to_ui_realm(kr) != ui_realm:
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
    wb = _wb()
    target_day = (day or wb._local_day(time.time()))[:10]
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
    wb = _wb()
    d0, d1 = _date_window(days, start, end)
    qr = wb.to_qoder_realm(ui_realm) if ui_realm else None
    today = wb._local_day(time.time())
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
        amt = wb._safe_float(a.get("amount"), 0.0)
        if amt <= 0:
            continue
        ts = wb._parse_epoch(a.get("at") or a.get("ts") or a.get("iso"))
        if not ts:
            continue
        day = wb._local_day(ts)
        income_by_day[day] = income_by_day.get(day, 0.0) + amt
        if day == today:
            income_today_hour[wb._local_hour(ts)] += amt

    expense_by_day = {}
    expense_target_hour = [0.0] * 24
    usage_rows = _filter_rows(_load_usage_rows(px), ui_realm=ui_realm)
    for r in usage_rows:
        if r["error"]:
            continue
        cr = wb._safe_float(r["credit"], 0.0)
        if cr <= 0:
            continue
        rday = r["day"]
        expense_by_day[rday] = expense_by_day.get(rday, 0.0) + cr
        if len(d0) == 10 and d0 == d1 and rday == d0:
            h = max(0, min(23, int(r["hour"])))
            expense_target_hour[h] += cr
    heatmap_realms = [ui_realm] if ui_realm else ["cn", "global"]
    heatmap_sum = {}
    for hr in heatmap_realms:
        for day, val in _cached_official_daily_credits(px, hr).items():
            if val > 0:
                heatmap_sum[day] = heatmap_sum.get(day, 0.0) + float(val)
    for day, val in heatmap_sum.items():
        if day not in expense_by_day and val > 0:
            expense_by_day[day] = float(val)

    income_target_hour = [0.0] * 24
    if d0 == d1:
        for a in acts:
            if not a.get("ok"):
                continue
            if qr and str(a.get("realm") or "cn").lower() != qr:
                continue
            amt = wb._safe_float(a.get("amount"), 0.0)
            if amt <= 0:
                continue
            ts = wb._parse_epoch(a.get("at") or a.get("ts") or a.get("iso"))
            if ts and wb._local_day(ts) == d0:
                income_target_hour[wb._local_hour(ts)] += amt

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


def _build_stats_overview(
    px,
    days=1,
    ui_realm=None,
    start=None,
    end=None,
    channel=None,
    model=None,
    account=None,
    key_id=None,
):
    """Unified filtered usage overview (KPIs, hourly/daily series, facets, dense breakdowns)."""
    wb = _wb()
    all_rows = _load_usage_rows(px)
    today = wb._local_day(time.time())
    cur_hour = wb._local_hour(time.time())

    is_all_time = (days == 0 and not start and not end)
    if is_all_time:
        realm_rows = _filter_rows(all_rows, ui_realm=ui_realm)
        if realm_rows:
            d0 = min(r["day"] for r in realm_rows)
            d1 = max(r["day"] for r in realm_rows)
        else:
            d0 = d1 = today
    else:
        d0, d1 = _date_window(max(1, int(days or 1)), start, end)
        realm_rows = _filter_rows(all_rows, ui_realm=ui_realm, start_day=d0, end_day=d1)

    knames = _key_name_lookup(px)
    alookup = _account_label_lookup(px)

    # Facets computed over the date+realm window BEFORE sub-filters so users can switch freely.
    ch_counts = {}
    mod_counts = {}
    acc_counts = {}
    key_counts = {}
    for r in realm_rows:
        ch = (r.get("channel") or "other").strip().lower() or "other"
        ch_counts[ch] = ch_counts.get(ch, 0) + 1
        m_name = r.get("model") or "unknown"
        mod_counts[m_name] = mod_counts.get(m_name, 0) + 1
        uid = r.get("account_uid") or ""
        if uid:
            acc_counts[uid] = acc_counts.get(uid, 0) + 1
        rid = r.get("key_id_raw") or ""
        if rid:
            key_counts[rid] = key_counts.get(rid, 0) + 1

    facets = {
        "channels": [
            {"value": k, "requests": v}
            for k, v in sorted(ch_counts.items(), key=lambda kv: (-kv[1], kv[0]))
        ],
        "models": [
            {"value": k, "requests": v}
            for k, v in sorted(mod_counts.items(), key=lambda kv: (-kv[1], kv[0]))
        ],
        "accounts": [
            {
                "value": uid,
                "label": alookup[uid][2] if uid in alookup else uid[:8],
                "requests": cnt,
            }
            for uid, cnt in sorted(acc_counts.items(), key=lambda kv: (-kv[1], kv[0]))
        ],
        "keys": [
            {
                "value": rid,
                "label": knames.get(rid) or rid,
                "requests": cnt,
            }
            for rid, cnt in sorted(key_counts.items(), key=lambda kv: (-kv[1], kv[0]))
        ],
    }

    ch_f = str(channel or "").strip().lower()
    mod_f = str(model or "").strip().lower()
    acc_f = str(account or "").strip().lower()
    key_f = str(key_id or "").strip()

    filtered = []
    for r in realm_rows:
        if ch_f and (r.get("channel") or "other").strip().lower() != ch_f:
            continue
        if mod_f:
            m1 = (r.get("model") or "").lower()
            m2 = (r.get("mapped_model") or "").lower()
            if mod_f != m1 and mod_f != m2:
                continue
        if acc_f:
            uid_l = (r.get("account_uid") or "").lower()
            if acc_f == "none":
                if uid_l:
                    continue
            elif uid_l != acc_f and not uid_l.startswith(acc_f):
                continue
        if key_f:
            rk = r.get("key_id_raw") or ""
            if rk != key_f and str(wb.key_int_id(rk)) != key_f:
                continue
        filtered.append(r)

    def _new_agg(key_val="", name_val="", sublabel_val=""):
        return {
            "key": key_val,
            "name": name_val,
            "sublabel": sublabel_val,
            "requests": 0,
            "failed": 0,
            "cost_sum": 0.0,
            "has_cost": False,
            "unpriced": 0,
            "credit": 0.0,
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "total_tokens": 0,
            "new_input_tokens": 0,
            "cache_hit_tokens": 0,
            "cache_reported_prompt": 0,
            "reasoning_tokens": 0,
            "tps_sum": 0.0,
            "tps_n": 0,
            "ttft_sum": 0.0,
            "ttft_n": 0,
            "lat_sum": 0.0,
            "lat_n": 0,
        }

    def _feed_agg(agg, r):
        if r["error"]:
            agg["failed"] += 1
            return
        agg["requests"] += 1
        pt = r["prompt_tokens"]
        ct = r["completion_tokens"]
        agg["prompt_tokens"] += pt
        agg["completion_tokens"] += ct
        agg["total_tokens"] += (pt + ct)
        hit = r["cache_hit_tokens"]
        miss = r["cache_miss_tokens"]
        if hit is not None:
            agg["cache_hit_tokens"] += hit
            agg["new_input_tokens"] += (miss if miss is not None else max(0, pt - hit))
            denom = max(pt, hit)
            if denom > 0:
                agg["cache_reported_prompt"] += denom
        else:
            agg["new_input_tokens"] += pt
        agg["reasoning_tokens"] += int(r.get("reasoning_tokens") or 0)
        if r["credit"]:
            agg["credit"] += float(r["credit"])
        if r["cost"] is not None:
            agg["cost_sum"] += float(r["cost"])
            agg["has_cost"] = True
        else:
            agg["unpriced"] += 1
        if r["tokens_per_sec"] and r["tokens_per_sec"] > 0:
            agg["tps_sum"] += float(r["tokens_per_sec"])
            agg["tps_n"] += 1
        if r["first_token_ms"] is not None and r["first_token_ms"] > 0:
            agg["ttft_sum"] += float(r["first_token_ms"])
            agg["ttft_n"] += 1
        if r["latency_ms"] and r["latency_ms"] > 0:
            agg["lat_sum"] += float(r["latency_ms"])
            agg["lat_n"] += 1

    def _finalize_agg(agg):
        crp = agg["cache_reported_prompt"]
        hit_rate = round(agg["cache_hit_tokens"] * 100.0 / crp, 1) if crp > 0 else None
        return {
            "key": agg["key"],
            "name": agg["name"],
            "sublabel": agg["sublabel"] or None,
            "requests": agg["requests"],
            "failed": agg["failed"],
            "cost": round(agg["cost_sum"], 6) if agg["has_cost"] else None,
            "unpriced_requests": agg["unpriced"],
            "credit": round(agg["credit"], 4),
            "prompt_tokens": agg["prompt_tokens"],
            "completion_tokens": agg["completion_tokens"],
            "total_tokens": agg["total_tokens"],
            "new_input_tokens": agg["new_input_tokens"],
            "cache_hit_tokens": agg["cache_hit_tokens"],
            "cache_reported_prompt_tokens": crp,
            "cache_hit_rate": hit_rate,
            "reasoning_tokens": agg["reasoning_tokens"],
            "tokens_per_sec": round(agg["tps_sum"] / agg["tps_n"], 1) if agg["tps_n"] else None,
            "avg_ttft_ms": int(round(agg["ttft_sum"] / agg["ttft_n"])) if agg["ttft_n"] else None,
            "avg_latency_ms": int(round(agg["lat_sum"] / agg["lat_n"])) if agg["lat_n"] else None,
        }

    total_agg = _new_agg("total", "total")
    by_model_map = {}
    by_account_map = {}
    by_key_map = {}

    granularity = "hour" if (not is_all_time and d0 == d1) else "day"
    if granularity == "hour":
        series_map = {
            h: _new_agg("%s %02d:00" % (d0, h), "%02d:00" % h)
            for h in range(24)
        }
    else:
        cur_dt = datetime.date.fromisoformat(d0)
        end_dt = datetime.date.fromisoformat(d1)
        span = (end_dt - cur_dt).days + 1
        series_map = {}
        if span <= 366:
            while cur_dt <= end_dt:
                ds = cur_dt.isoformat()
                series_map[ds] = _new_agg(ds, ds[5:])
                cur_dt += datetime.timedelta(days=1)

    for r in filtered:
        _feed_agg(total_agg, r)

        m_name = r.get("model") or "unknown"
        _feed_agg(by_model_map.setdefault(m_name, _new_agg(m_name, m_name)), r)

        uid = r.get("account_uid") or ""
        if uid:
            nick, uid8, label = alookup.get(uid, (uid[:8], uid[:8], uid[:8]))
            acc_slot = by_account_map.setdefault(uid, _new_agg(uid, nick or label, uid8))
        else:
            acc_slot = by_account_map.setdefault("none", _new_agg("none", "—", ""))
        _feed_agg(acc_slot, r)

        rid = r.get("key_id_raw") or ""
        k_key = rid or "default"
        k_label = knames.get(rid) or rid or "default"
        _feed_agg(by_key_map.setdefault(k_key, _new_agg(k_key, k_label)), r)

        if granularity == "hour":
            h = max(0, min(23, int(r["hour"])))
            _feed_agg(series_map[h], r)
        else:
            ds = r["day"]
            if ds not in series_map:
                series_map[ds] = _new_agg(ds, ds[5:])
            _feed_agg(series_map[ds], r)

    # For official heatmap credit fallback on unfiltered windows when row credit is 0
    if not ch_f and not mod_f and not acc_f and not key_f and total_agg["credit"] <= 0:
        daily_cr = _cached_official_daily_credits(px, ui_realm)
        fb_cr = sum(float(v) for day_k, v in daily_cr.items() if d0 <= day_k <= d1 and v > 0)
        if fb_cr > 0:
            total_agg["credit"] = fb_cr
            if granularity == "day":
                for day_k, v in daily_cr.items():
                    if d0 <= day_k <= d1 and v > 0 and day_k in series_map and series_map[day_k]["credit"] <= 0:
                        series_map[day_k]["credit"] = float(v)

    series = []
    if granularity == "hour":
        for h in range(24):
            fin = _finalize_agg(series_map[h])
            series.append({
                "key": fin["key"],
                "label": fin["name"],
                "full": fin["key"],
                "cost": fin["cost"] if fin["cost"] is not None else 0.0,
                "requests": fin["requests"],
                "failed": fin["failed"],
                "tokens": fin["total_tokens"],
                "new_input_tokens": fin["new_input_tokens"],
                "completion_tokens": fin["completion_tokens"],
                "cache_hit_tokens": fin["cache_hit_tokens"],
                "cache_hit_rate": fin["cache_hit_rate"],
                "credit": fin["credit"],
                "is_now": (d0 == today and h == cur_hour),
            })
    else:
        for ds in sorted(series_map.keys()):
            fin = _finalize_agg(series_map[ds])
            series.append({
                "key": ds,
                "label": ds[5:],
                "full": ds,
                "cost": fin["cost"] if fin["cost"] is not None else 0.0,
                "requests": fin["requests"],
                "failed": fin["failed"],
                "tokens": fin["total_tokens"],
                "new_input_tokens": fin["new_input_tokens"],
                "completion_tokens": fin["completion_tokens"],
                "cache_hit_tokens": fin["cache_hit_tokens"],
                "cache_hit_rate": fin["cache_hit_rate"],
                "credit": fin["credit"],
                "is_now": (ds == today),
            })

    def _sort_breakdown(amap):
        rows_out = [_finalize_agg(v) for v in amap.values()]
        rows_out.sort(
            key=lambda x: (x["cost"] or 0.0, x["total_tokens"], x["requests"]),
            reverse=True,
        )
        return rows_out

    summary_obj = _finalize_agg(total_agg)
    summary_obj.pop("key", None)
    summary_obj.pop("name", None)
    summary_obj.pop("sublabel", None)

    today_logs = sum(
        1 for r in _filter_rows(all_rows, ui_realm=ui_realm, start_day=today, end_day=today)
        if not r["error"]
    )
    span_days = max(1, (datetime.date.fromisoformat(d1) - datetime.date.fromisoformat(d0)).days + 1)
    return {
        "from": d0,
        "to": d1,
        "days": span_days,
        "granularity": granularity,
        "cost_currency": "USD",
        "summary": summary_obj,
        "series": series,
        "facets": facets,
        "by_model": _sort_breakdown(by_model_map),
        "by_account": _sort_breakdown(by_account_map),
        "by_key": _sort_breakdown(by_key_map),
        "usage_health": {"ok": True, "logs_today": today_logs, "detail": ""},
    }


def _build_logs_page(px, query):
    wb = _wb()
    rows = _load_usage_rows(px)
    knames = _key_name_lookup(px)
    alookup = _account_label_lookup(px)

    page, err_p = wb._parse_query_int(query, "page", 1, min_val=1)
    if err_p:
        raise ValueError(err_p)
    size, err_s = wb._parse_query_int(query, "size", 20, min_val=1, max_val=200)
    if err_s:
        raise ValueError(err_s)
    days_raw = (query.get("days") or [""])[0]
    start_raw = (query.get("start") or [""])[0].strip()[:10]
    end_raw = (query.get("end") or [""])[0].strip()[:10]
    realm_raw = (query.get("realm") or [""])[0]
    ui_realm = wb.to_ui_realm(realm_raw) if realm_raw else None
    key_filter = (query.get("key_id") or [""])[0].strip()
    status_filter = (query.get("status") or [""])[0].strip().lower()
    channel_filter = (query.get("channel") or [""])[0].strip().lower()
    model_filter = (query.get("model") or [""])[0].strip().lower()
    model_exact = (query.get("model_exact") or [""])[0].strip().lower() in ("1", "true", "yes")
    ip_filter = (query.get("ip") or [""])[0].strip().lower()
    acc_filter = (query.get("account") or [""])[0].strip().lower()
    trace_filter = (query.get("trace") or [""])[0].strip().lower()

    start_day_filter = start_raw if len(start_raw) == 10 else None
    end_day_filter = end_raw if len(end_raw) == 10 else None
    if start_day_filter and end_day_filter and start_day_filter > end_day_filter:
        start_day_filter, end_day_filter = end_day_filter, start_day_filter

    cutoff_ts = None
    if not start_day_filter and not end_day_filter and days_raw:
        try:
            d_n = int(days_raw)
            if d_n > 0:
                cutoff_ts = time.time() - d_n * 86400.0
        except ValueError:
            pass

    base_filtered = []
    for r in reversed(rows):
        if start_day_filter and r["day"] < start_day_filter:
            continue
        if end_day_filter and r["day"] > end_day_filter:
            continue
        if cutoff_ts is not None and r["ts"] < cutoff_ts:
            continue
        if ui_realm and r["realm"] != ui_realm:
            continue
        if channel_filter and (r.get("channel") or "other").strip().lower() != channel_filter:
            continue
        if key_filter:
            rk = r["key_id_raw"]
            if rk != key_filter and str(wb.key_int_id(rk)) != key_filter:
                continue
        if status_filter == "ok" and (r["error"] or not (200 <= r["status"] < 300)):
            continue
        elif status_filter == "error" and (not r["error"] and 200 <= r["status"] < 300):
            continue
        elif status_filter == "2xx" and not (200 <= r["status"] < 300):
            continue
        elif status_filter == "4xx" and not (400 <= r["status"] < 500):
            continue
        elif status_filter == "5xx" and not (500 <= r["status"] < 600):
            continue
        elif status_filter.isdigit() and int(r["status"]) != int(status_filter):
            continue
        if model_filter:
            m1 = (r["model"] or "").lower()
            m2 = (r["mapped_model"] or "").lower()
            if model_exact:
                if model_filter != m1 and model_filter != m2:
                    continue
            elif model_filter not in m1 and model_filter not in m2:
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
            "key_id": wb.key_int_id(rid) if rid else None,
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
# Playground Streaming Handler
# ---------------------------------------------------------------------------

def _handle_playground_chat(px, handler):
    """Stream real OpenAI Chat Completions for the built-in Playground."""
    wb = _wb()
    try:
        body = wb._read_json_body(handler) or {}
    except Exception as exc:
        wb._detail_error(handler, 400, "JSON 错误: %s" % exc)
        return True

    model = str(body.get("model") or "auto").strip()
    qr = wb.to_qoder_realm(body.get("realm")) or px.CURRENT_REALM or "cn"
    effort = str(body.get("reasoning_effort") or "").strip()
    messages = body.get("messages") or []
    if not messages:
        wb._detail_error(handler, 400, "messages 不能为空")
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
                wb._detail_error(handler, 400, blocked)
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
            wb._detail_error(handler, 502, str(exc))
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
            try:
                first_chunk = next(raw_iter, None)
            except Exception as exc:
                st_code = int(getattr(exc, "status", 0) or (429 if isinstance(exc, px.RateLimited) else 502))
                detail = str(getattr(exc, "detail", "") or exc)[:300]
                px.record_error(model, st_code, detail,
                                elapsed_ms=int((time.time() - t_start) * 1000),
                                stream=True, account=account.uid if account else None,
                                key_id="panel-playground", session_trace=usage_ctx)
                wb._detail_error(handler, st_code, detail)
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


# ---------------------------------------------------------------------------
# Route Handlers: Models, Playground, Stats, and Request Logs
# ---------------------------------------------------------------------------

def _route_models(wb, px, handler, method, path, query):
    ui_realm = wb.to_ui_realm((query.get("realm") or ["cn"])[0])
    cat = _build_model_catalog(px, ui_realm=ui_realm, force=False)
    models = [{
        "id": m["id"], "owned_by": m["vendor"],
        "context_length": m["context_length"], "max_output_tokens": m["max_output_tokens"] or None,
    } for m in cat["models"]]
    handler._json(200, {"models": models, "source": "dynamic", "count": len(models)})
    return True


def _route_model_catalog(wb, px, handler, method, path, query):
    ui_realm = wb.to_ui_realm((query.get("realm") or ["cn"])[0])
    force = str((query.get("force") or ["false"])[0]).lower() in ("1", "true", "yes")
    handler._json(200, _build_model_catalog(px, ui_realm=ui_realm, force=force))
    return True


def _route_playground_models(wb, px, handler, method, path, query):
    ui_realm = wb.to_ui_realm((query.get("realm") or ["cn"])[0])
    cat = _build_model_catalog(px, ui_realm=ui_realm, force=False)
    avail = [m for m in cat["models"] if not m.get("banned") and m.get("enabled", True) is not False]
    if not avail:
        avail = [m for m in cat["models"] if not m.get("banned")]
    avail.sort(key=lambda m: (0 if m.get("is_default") else 1))
    handler._json(200, {
        "models": [{"id": m["id"], "name": m["name"], "efforts": m["efforts"], "series": m["series"]}
                   for m in avail],
        "source": cat["source"],
        "source_label": cat["source_label"],
    })
    return True


def _route_playground_chat(wb, px, handler, method, path, query):
    return _handle_playground_chat(px, handler)


def _route_stats_summary(wb, px, handler, method, path, query):
    r = (query.get("realm") or [""])[0]
    handler._json(200, _build_stats_summary(px, ui_realm=wb.to_ui_realm(r) if r else None))
    return True


def _route_stats_overview(wb, px, handler, method, path, query):
    r = (query.get("realm") or [""])[0]
    days, err = wb._parse_query_int(query, "days", 1, min_val=0, max_val=3650)
    if err:
        wb._detail_error(handler, 400, err)
        return True
    handler._json(200, _build_stats_overview(
        px,
        days=days,
        ui_realm=wb.to_ui_realm(r) if r else None,
        start=(query.get("start") or [None])[0],
        end=(query.get("end") or [None])[0],
        channel=(query.get("channel") or [None])[0],
        model=(query.get("model") or [None])[0],
        account=(query.get("account") or [None])[0],
        key_id=(query.get("key_id") or [None])[0],
    ))
    return True


def _route_stats_daily(wb, px, handler, method, path, query):
    r = (query.get("realm") or [""])[0]
    days, err = wb._parse_query_int(query, "days", 14, min_val=1, max_val=3650)
    if err:
        wb._detail_error(handler, 400, err)
        return True
    start = (query.get("start") or [None])[0]
    end = (query.get("end") or [None])[0]
    handler._json(200, _build_stats_daily(
        px, days=days, ui_realm=wb.to_ui_realm(r) if r else None, start=start, end=end))
    return True


def _route_stats_hourly(wb, px, handler, method, path, query):
    r = (query.get("realm") or [""])[0]
    day = (query.get("day") or [""])[0]
    handler._json(200, _build_stats_hourly(px, day=day, ui_realm=wb.to_ui_realm(r) if r else None))
    return True


def _route_stats_credits(wb, px, handler, method, path, query):
    r = (query.get("realm") or [""])[0]
    days, err = wb._parse_query_int(query, "days", 7, min_val=1, max_val=3650)
    if err:
        wb._detail_error(handler, 400, err)
        return True
    start = (query.get("start") or [None])[0]
    end = (query.get("end") or [None])[0]
    handler._json(200, _build_credits_flow(
        px, days=days, ui_realm=wb.to_ui_realm(r) if r else None, start=start, end=end))
    return True


def _route_stats_by_model(wb, px, handler, method, path, query):
    r = (query.get("realm") or [""])[0]
    days, err = wb._parse_query_int(query, "days", 7, min_val=1, max_val=3650)
    if err:
        wb._detail_error(handler, 400, err)
        return True
    handler._json(200, _build_breakdown(
        px, by="model", days=days, ui_realm=wb.to_ui_realm(r) if r else None,
        start=(query.get("start") or [None])[0], end=(query.get("end") or [None])[0]))
    return True


def _route_stats_by_key(wb, px, handler, method, path, query):
    r = (query.get("realm") or [""])[0]
    days, err = wb._parse_query_int(query, "days", 7, min_val=1, max_val=3650)
    if err:
        wb._detail_error(handler, 400, err)
        return True
    handler._json(200, _build_breakdown(
        px, by="key", days=days, ui_realm=wb.to_ui_realm(r) if r else None,
        start=(query.get("start") or [None])[0], end=(query.get("end") or [None])[0]))
    return True


def _route_stats_by_account(wb, px, handler, method, path, query):
    r = (query.get("realm") or [""])[0]
    days, err = wb._parse_query_int(query, "days", 7, min_val=1, max_val=3650)
    if err:
        wb._detail_error(handler, 400, err)
        return True
    handler._json(200, _build_by_account(
        px, days=days, ui_realm=wb.to_ui_realm(r) if r else None,
        start=(query.get("start") or [None])[0], end=(query.get("end") or [None])[0]))
    return True


def _route_stats_by_account_model(wb, px, handler, method, path, query):
    r = (query.get("realm") or [""])[0]
    days, err = wb._parse_query_int(query, "days", 7, min_val=1, max_val=3650)
    if err:
        wb._detail_error(handler, 400, err)
        return True
    handler._json(200, _build_by_account_model(
        px, days=days, ui_realm=wb.to_ui_realm(r) if r else None,
        start=(query.get("start") or [None])[0], end=(query.get("end") or [None])[0]))
    return True


def _route_stats_realtime(wb, px, handler, method, path, query):
    days, err = wb._parse_query_int(query, "days", 1, min_val=1, max_val=365)
    if err:
        wb._detail_error(handler, 400, err)
        return True
    rows = _load_usage_rows(px)
    cn_c = wb._pool_counts_for(px, "cn")
    gl_c = wb._pool_counts_for(px, "global")
    total_acc = cn_c["total"] + gl_c["total"]
    healthy_acc = cn_c["healthy"] + gl_c["healthy"]
    tg_mode, eff_limit = wb._effective_per_account_limit(px)
    pool_accs = wb._pool_accounts(px)
    busy_acc = 0
    full_acc = 0
    guarded_healthy = 0
    unguarded_healthy = 0
    now_ts = time.time()
    for a in pool_accs:
        inf = wb._account_inflight_count(a)
        if inf > 0:
            busy_acc += 1
        is_healthy = wb._account_ready_readonly(a, now=now_ts)
        guarded = wb._is_account_guarded(px, a, tg_mode)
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


def _route_stats_upstream(wb, px, handler, method, path, query):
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


def _route_stats_rebuild_usage(wb, px, handler, method, path, query):
    with _USAGE_CACHE_LOCK:
        _USAGE_CACHE["size"] = -1
    rows = _load_usage_rows(px)
    tok = sum(r["total_tokens"] for r in rows if not r["error"])
    handler._json(200, {
        "repaired": 0, "requests": len(rows), "tokens": tok,
        "rows_before": len(rows), "rows_after": len(rows), "tokens_delta": 0,
    })
    return True


def _route_logs_get(wb, px, handler, method, path, query):
    try:
        payload = _build_logs_page(px, query)
    except ValueError as exc:
        wb._detail_error(handler, 400, str(exc))
        return True
    handler._json(200, payload)
    return True


def _route_logs_clear(wb, px, handler, method, path, query):
    try:
        io_lock = getattr(px, "_USAGE_IO_LOCK", None)
        io_ctx = io_lock if io_lock is not None else contextlib.nullcontext()
        with io_ctx:
            with px._lock:
                with open(px.USAGE_LOG, "w", encoding="utf-8"):
                    pass
                for arch_path, _, _, _ in _usage_archive_files(px.USAGE_LOG):
                    try:
                        os.remove(arch_path)
                    except FileNotFoundError:
                        pass
                if isinstance(getattr(px, "_usage", None), dict) and callable(getattr(px, "_empty_stats", None)):
                    px._usage.clear()
                    px._usage.update(px._empty_stats())
                if hasattr(px, "_USAGE_SUMMARY_REV"):
                    px._USAGE_SUMMARY_REV = int(getattr(px, "_USAGE_SUMMARY_REV", 0)) + 1
                    px._USAGE_SUMMARY_FLUSHED_REV = px._USAGE_SUMMARY_REV
                if hasattr(px, "_USAGE_SUMMARY_DIRTY"):
                    px._USAGE_SUMMARY_DIRTY = False
            summary_path = getattr(px, "USAGE_SUMMARY", "")
            if summary_path and os.path.isfile(summary_path):
                try:
                    os.remove(summary_path)
                except FileNotFoundError:
                    pass
        with _USAGE_CACHE_LOCK:
            _USAGE_CACHE["size"] = -1
            _USAGE_CACHE["archives_sig"] = ()
            _USAGE_CACHE["archive_rows"] = []
            _USAGE_CACHE["live_rows"] = []
            _USAGE_CACHE["rows"] = []
        report_cache = getattr(px, "_USAGE_REPORT_CACHE", None)
        if report_cache is not None and callable(getattr(report_cache, "clear", None)):
            report_cache.clear()
    except OSError as exc:
        wb._detail_error(handler, 500, str(exc))
        return True
    handler._json(200, {"ok": True})
    return True


def _route_logs_account_backfill(wb, px, handler, method, path, query):
    rows = _load_usage_rows(px)
    filled = sum(1 for r in rows if r["account_uid"])
    handler._json(200, {
        "mode": "native", "source": px.USAGE_LOG, "checked_at": int(time.time()),
        "lines": len(rows), "parsed": len(rows), "filled": filled,
        "error": "", "exists": os.path.isfile(px.USAGE_LOG), "hint": "",
    })
    return True


EXACT_ROUTES = {
    ("GET", "/api/models"): _route_models,
    ("GET", "/api/model-catalog"): _route_model_catalog,
    ("GET", "/api/playground/models"): _route_playground_models,
    ("POST", "/api/playground/chat"): _route_playground_chat,
    ("GET", "/api/stats/summary"): _route_stats_summary,
    ("GET", "/api/stats/overview"): _route_stats_overview,
    ("GET", "/api/stats/daily"): _route_stats_daily,
    ("GET", "/api/stats/hourly"): _route_stats_hourly,
    ("GET", "/api/stats/credits"): _route_stats_credits,
    ("GET", "/api/stats/by-model"): _route_stats_by_model,
    ("GET", "/api/stats/by-key"): _route_stats_by_key,
    ("GET", "/api/stats/by-account"): _route_stats_by_account,
    ("GET", "/api/stats/by-account-model"): _route_stats_by_account_model,
    ("GET", "/api/stats/realtime"): _route_stats_realtime,
    ("GET", "/api/stats/upstream"): _route_stats_upstream,
    ("POST", "/api/stats/repair-usage"): _route_stats_rebuild_usage,
    ("POST", "/api/stats/rebuild-usage"): _route_stats_rebuild_usage,
    ("GET", "/api/logs"): _route_logs_get,
    ("POST", "/api/logs/clear"): _route_logs_clear,
    ("GET", "/api/logs/account-backfill"): _route_logs_account_backfill,
}

REGEX_ROUTES = ()
