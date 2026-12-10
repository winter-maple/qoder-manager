"""Usage accounting, agent trace extraction, JSONL log rotation & summary store.

Extracted from ``qoder_proxy.py`` to isolate usage persistence, credit-split
math, revision-tracked debounced ``usage-summary.json`` flushes, and atomic
``fsync`` file writes.  All mutable runtime state lives behind
:func:`qoder_runtime.get_runtime` so existing tests that patch ``qoder_proxy``
attributes keep working seamlessly.

Zero external dependencies (Python standard library only).
"""

import copy
import json
import os
import tempfile
import time
from pathlib import Path

from qoder_runtime import get_runtime


# Issue #129 follow-up: 3-tier credit conversion coefficients per 1k tokens
# (fresh input, cached input, output); override via QD_CREDIT_COEF="a,b,c".
_CREDIT_COEF_DEFAULT = (1.069, 0.086, 4.277)


def _empty_stats():
    return {
        "requests": 0,
        "errors": 0,
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "reasoning_tokens": 0,
        "cached_tokens": 0,
        "total_tokens": 0,
        "credit": 0.0,
        "original_credits": 0.0,
        "cost_usd": 0.0,
        "unpriced": 0,
        "started": time.time(),
        "by_model": {},
        "ttft_ms_sum": 0,
        "ttft_samples": 0,
        "gen_ms_sum": 0,
        "gen_samples": 0,
        "wall_ms_sum": 0,
        "wall_samples": 0,
    }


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
        "cached_tokens": (
            usage.get("cached_tokens")
            or usage.get("prompt_cache_hit_tokens")
            or details.get("cached_tokens")
            or prompt_details.get("cached_tokens")
            or 0
        ),
        # Issue #129: distinguish real 0 cache hit vs upstream omitting cache fields.
        "cached_reported": bool(
            "cached_tokens" in usage
            or "prompt_cache_hit_tokens" in usage
            or "cached_tokens" in details
            or "cached_tokens" in prompt_details
        ),
        "total_tokens": usage.get("total_tokens") or 0,
        # Issue #22: upstream returns plural `credits`; keep singular fallback.
        "credit": usage.get("credits") or usage.get("credit") or 0,
        "original_credits": usage.get("original_credits") or 0,
        # Logged per JSONL row only (boolean is not aggregated in USAGE_FIELDS).
        "billable": bool(usage.get("billable")),
    }


def realm_scope(value):
    """Normalize panel realm selector: literal ``"all"`` / empty -> ``None``."""
    v = str(value if value is not None else "").strip()
    return None if v.lower() in ("", "all") else v


def row_matches_realm(row, realm, rt=None):
    realm = realm_scope(realm)
    if not realm:
        return True
    r_val = row.get("realm")
    if r_val:
        return r_val == realm
    r = get_runtime(rt)
    acct_uid = row.get("account")
    if acct_uid and r.POOL:
        acc = r.POOL.get(acct_uid)
        if acc:
            return acc.realm == realm
    model = row.get("model")
    if model:
        return r.detect_model_realm(model) == realm
    return realm == "cn"


def credit_coefficients():
    """Return ``(fresh_input, cached_input, output)`` credits per 1k tokens."""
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
    """Estimate 3-tier credit split: fresh input / cached input / output."""
    a, b, c = credit_coefficients()
    try:
        p = max(0, int(prompt_tokens or 0))
        cached = max(0, int(cached_tokens or 0))
        out = max(0, int(completion_tokens or 0))
    except (TypeError, ValueError):
        return {"input": 0.0, "cached": 0.0, "output": 0.0}
    cached = min(cached, p)
    fresh = max(0, p - cached)
    return {
        "input": round(fresh * a / 1000.0, 4),
        "cached": round(cached * b / 1000.0, 4),
        "output": round(out * c / 1000.0, 4),
    }


def _apply_agent_trace_fields(row, session_trace):
    """Whitelist-copy structured agent debug trace fields (never prompts/secrets)."""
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
    """Capture non-streaming output/reasoning/tool summary (zero payload text)."""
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


def _maybe_rotate_usage_log(usage_dir, log_path, rt=None):
    """Rotate usage.jsonl when it reaches _USAGE_ROTATE_BYTES (under _USAGE_IO_LOCK)."""
    r = get_runtime(rt)
    rotate_bytes = r._USAGE_ROTATE_BYTES
    if rotate_bytes <= 0:
        return
    try:
        if not log_path.is_file() or log_path.stat().st_size < rotate_bytes:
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
        excess = len(archives) - r._USAGE_ROTATE_KEEP
        if excess > 0:
            for old in archives[:excess]:
                try:
                    old.unlink()
                except OSError:
                    pass
    except OSError:
        pass


def _mark_usage_summary_dirty(rt=None):
    """Increment summary revision and mark dirty. Caller must hold ``_lock``."""
    r = get_runtime(rt)
    r._USAGE_SUMMARY_REV = int(r._USAGE_SUMMARY_REV) + 1
    r._USAGE_SUMMARY_DIRTY = True


def _atomic_write_text(path, text, encoding="utf-8"):
    """Write text atomically via a unique mkstemp temp file + fsync + os.replace."""
    target = Path(path).resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(
        prefix="." + target.name + ".", suffix=".tmp", dir=str(target.parent)
    )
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


def flush_usage_summary(force=False, rt=None):
    """Flush usage-summary.json atomically if dirty (or when force=True)."""
    r = get_runtime(rt)
    with r._lock:
        is_dirty = bool(
            r._USAGE_SUMMARY_DIRTY or r._USAGE_SUMMARY_REV > r._USAGE_SUMMARY_FLUSHED_REV
        )
        if not force and not is_dirty:
            return False
        summary = copy.deepcopy(r._usage)
        snap_rev = r._USAGE_SUMMARY_REV
    try:
        usage_dir = Path(r.USAGE_DIR).resolve()
        if not force and not usage_dir.exists():
            return False
        usage_dir.mkdir(parents=True, exist_ok=True)
        summary_path = usage_dir / os.path.basename(r.USAGE_SUMMARY)
        if not summary_path.is_relative_to(usage_dir):
            raise ValueError("usage path escapes base directory")
        with r._USAGE_IO_LOCK:
            if not force and snap_rev < r._USAGE_SUMMARY_FLUSHED_REV:
                return False
            _atomic_write_text(
                summary_path, json.dumps(summary, ensure_ascii=False, indent=2)
            )
            with r._lock:
                r._USAGE_SUMMARY_LAST_FLUSH = time.time()
                if snap_rev > r._USAGE_SUMMARY_FLUSHED_REV:
                    r._USAGE_SUMMARY_FLUSHED_REV = snap_rev
                r._USAGE_SUMMARY_DIRTY = r._USAGE_SUMMARY_REV > r._USAGE_SUMMARY_FLUSHED_REV
        return True
    except Exception:
        return False


def _persist_usage(row, summary, fail_label, summary_rev=None, rt=None):
    """Append one JSONL row under _USAGE_IO_LOCK and debounce usage-summary.json."""
    r = get_runtime(rt)
    try:
        usage_dir = Path(r.USAGE_DIR).resolve()
        usage_dir.mkdir(parents=True, exist_ok=True)
        log_path = usage_dir / os.path.basename(r.USAGE_LOG)
        summary_path = usage_dir / os.path.basename(r.USAGE_SUMMARY)
        if not (log_path.is_relative_to(usage_dir) and summary_path.is_relative_to(usage_dir)):
            raise ValueError("usage path escapes base directory")
        line = json.dumps(row, ensure_ascii=False) + "\n"
        with r._USAGE_IO_LOCK:
            _maybe_rotate_usage_log(usage_dir, log_path, r)
            with open(log_path, "a", encoding="utf-8") as fh:
                fh.write(line)
            if (
                summary is not None
                and r._USAGE_SUMMARY_FLUSH_INTERVAL > 0
                and (time.time() - r._USAGE_SUMMARY_LAST_FLUSH) >= r._USAGE_SUMMARY_FLUSH_INTERVAL
                and (summary_rev is None or summary_rev > r._USAGE_SUMMARY_FLUSHED_REV)
            ):
                _atomic_write_text(
                    summary_path, json.dumps(summary, ensure_ascii=False, indent=2)
                )
                with r._lock:
                    r._USAGE_SUMMARY_LAST_FLUSH = time.time()
                    if summary_rev is not None:
                        if summary_rev > r._USAGE_SUMMARY_FLUSHED_REV:
                            r._USAGE_SUMMARY_FLUSHED_REV = summary_rev
                        r._USAGE_SUMMARY_DIRTY = (
                            r._USAGE_SUMMARY_REV > r._USAGE_SUMMARY_FLUSHED_REV
                        )
                    else:
                        r._USAGE_SUMMARY_FLUSHED_REV = r._USAGE_SUMMARY_REV
                        r._USAGE_SUMMARY_DIRTY = False
    except Exception as exc:
        r.log("%s: %s" % (fail_label, exc))


def record_usage(
    model,
    usage,
    stream=None,
    elapsed_ms=None,
    ttft_ms=None,
    gen_ms=None,
    fp=None,
    account=None,
    effort=None,
    effort_requested=None,
    key_id=None,
    realm_reason=None,
    session_trace=None,
    rt=None,
):
    """Accumulate stats, append a JSONL row, and persist debounced summary."""
    r = get_runtime(rt)
    fields = _extract_usage(usage)
    if not fields:
        return None
    row = {
        "at": time.time(),
        "iso": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "model": model,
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
        for field in (
            "session_affinity",
            "upstream_session_id",
            "route_rule",
            "reasoning_intent",
            "resolved_is_generic",
        ):
            if session_trace.get(field):
                row[field] = session_trace[field]
        for field in (
            "output_content_chars",
            "output_reasoning_chars",
            "output_has_tool_call",
            "output_finish_reason",
            "output_code_without_tools",
        ):
            if field in session_trace:
                row[field] = session_trace[field]
        _apply_agent_trace_fields(row, session_trace)
    if account:
        row["account"] = account
    if effort_requested:
        row["reasoning_effort_requested"] = str(effort_requested)
    if effort:
        row["reasoning_effort"] = str(effort)
    elif effort_requested:
        row["reasoning_effort"] = ""
    if key_id:
        row["key_id"] = str(key_id)
    _cip = getattr(r._CLIENT_CTX, "ip", "")
    if _cip:
        row["client_ip"] = str(_cip)
    _cua = getattr(r._CLIENT_CTX, "ua", "")
    if _cua:
        row["ua"] = str(_cua)[:160]
    if realm_reason is not None:
        row["realm_reason"] = str(realm_reason)
    acc = r.POOL.get(account) if (account and r.POOL) else None
    row["realm"] = acc.realm if acc else r.CURRENT_REALM
    if gen_ms and gen_ms > 0:
        row["tokens_per_sec"] = round(
            fields["completion_tokens"] / (gen_ms / 1000.0), 2
        )
    if fields["prompt_tokens"] > 0:
        row["cache_hit_pct"] = round(
            fields["cached_tokens"] * 100.0 / fields["prompt_tokens"], 1
        )
    with r._lock:
        r._usage["requests"] += 1
        for k in r.USAGE_FIELDS:
            if k in fields:
                r._usage[k] += fields[k]
        if ttft_ms is not None:
            r._usage["ttft_ms_sum"] += ttft_ms
            r._usage["ttft_samples"] += 1
        if gen_ms is not None:
            r._usage["gen_ms_sum"] += gen_ms
            r._usage["gen_samples"] += 1
        if elapsed_ms is not None:
            r._usage["wall_ms_sum"] += elapsed_ms
            r._usage["wall_samples"] += 1
        per = r._usage["by_model"].setdefault(
            model, {"requests": 0, **{k: 0 for k in r.USAGE_FIELDS}}
        )
        per["requests"] += 1
        for k in r.USAGE_FIELDS:
            if k in fields:
                per[k] += fields[k]
        now_flush = time.time()
        _mark_usage_summary_dirty(r)
        summary_rev = r._USAGE_SUMMARY_REV
        summary = None
        if (
            r._USAGE_SUMMARY_FLUSH_INTERVAL > 0
            and (now_flush - r._USAGE_SUMMARY_LAST_FLUSH) >= r._USAGE_SUMMARY_FLUSH_INTERVAL
        ):
            summary = copy.deepcopy(r._usage)
    r._persist_usage(row, summary, "usage persist failed", summary_rev)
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
    try:
        if account and r.CREDITS_USAGE_REFRESHER is not None:
            r.CREDITS_USAGE_REFRESHER.mark_used(account)
    except Exception:
        pass
    try:
        t_tokens = fields.get("total_tokens", 0)
        dur = " %dms" % elapsed_ms if elapsed_ms is not None else ""
        acc_tag = " acct=%s" % account[:8] if account else ""
        speed_tag = " %st/s" % row.get("tokens_per_sec", 0) if row.get("tokens_per_sec") else ""
        r.log(
            "chat done: model=%r%s%s tokens=%d (in=%d out=%d reasoning_tokens=%d)%s"
            % (
                str(model)[:120],
                acc_tag,
                dur,
                t_tokens,
                fields.get("prompt_tokens", 0),
                fields.get("completion_tokens", 0),
                fields.get("reasoning_tokens", 0),
                speed_tag,
            ),
            tag="chat",
        )
    except Exception:
        pass
    if session_trace and session_trace.get("output_code_without_tools"):
        r.log(
            "response observation: model=%s realm=%s code/text output without tool call "
            "(content_chars=%s reasoning_chars=%s finish=%s); no tool was dispatched"
            % (
                model,
                row.get("realm", "?"),
                session_trace.get("output_content_chars", 0),
                session_trace.get("output_reasoning_chars", 0),
                session_trace.get("output_finish_reason", "?"),
            ),
            level="WARN",
            tag="chat",
        )
    return row


def record_error(
    model,
    status,
    message,
    elapsed_ms=None,
    stream=None,
    account=None,
    key_id=None,
    session_trace=None,
    rt=None,
):
    """Count a failed request and append it to the usage log."""
    r = get_runtime(rt)
    try:
        r.learn_max_output_limit(message, model)
    except Exception:
        pass
    row = {
        "at": time.time(),
        "iso": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "model": model,
        "error": True,
        "status": status,
        "message": str(message)[:400],
        "elapsed_ms": elapsed_ms,
    }
    if stream is not None:
        row["stream"] = bool(stream)
    if account:
        row["account"] = account
        try:
            actual = r.POOL.get(account) if r.POOL else None
            if actual and getattr(actual, "realm", "") in ("cn", "intl"):
                row["realm"] = actual.realm
        except Exception:
            pass
    if key_id:
        row["key_id"] = key_id
    _cip = getattr(r._CLIENT_CTX, "ip", "")
    if _cip:
        row["client_ip"] = str(_cip)
    _cua = getattr(r._CLIENT_CTX, "ua", "")
    if _cua:
        row["ua"] = str(_cua)[:160]
    _apply_agent_trace_fields(row, session_trace)
    with r._lock:
        r._usage["errors"] += 1
        if elapsed_ms is not None:
            r._usage["wall_ms_sum"] += elapsed_ms
            r._usage["wall_samples"] += 1
        now_flush = time.time()
        _mark_usage_summary_dirty(r)
        summary_rev = r._USAGE_SUMMARY_REV
        summary = None
        if (
            r._USAGE_SUMMARY_FLUSH_INTERVAL > 0
            and (now_flush - r._USAGE_SUMMARY_LAST_FLUSH) >= r._USAGE_SUMMARY_FLUSH_INTERVAL
        ):
            summary = copy.deepcopy(r._usage)
    r._persist_usage(row, summary, "error persist failed", summary_rev)
    dur = " %dms" % elapsed_ms if elapsed_ms is not None else ""
    r.log(
        "request error: model=%s%s status=%s msg=%s"
        % (model, dur, status, str(message)[:360]),
        level="ERROR",
        tag="chat",
    )
    return row
