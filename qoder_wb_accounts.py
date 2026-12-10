"""WebUI account pool, credits decomposition, OAuth, risk/cooling, checkin, tasks & scheduler routes.

Extracted from ``qoder_wb_compat.py`` as part of the domain-module split.
Zero external dependencies (Python standard library only).
"""
from concurrent.futures import ThreadPoolExecutor
import json
import os
import re
import sys
import tempfile
import threading
import time
import urllib.parse


def _wb():
    """Return the facade ``qoder_wb_compat`` module lazily (avoids circular imports)."""
    mod = sys.modules.get("qoder_wb_compat")
    if mod is None:
        import qoder_wb_compat as mod
    return mod


_ACCOUNT_ORDER_LOCK = threading.Lock()
_OAUTH_TARGETS_LOCK = threading.Lock()
_OAUTH_TARGETS = {}  # state -> {"uid": str, "ts": float}
_ACKED_RISKS_LOCK = threading.Lock()
_ACKED_RISKS = {}  # uid -> cool_until acknowledged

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

_RESERVED_ACCOUNT_SLUGS = frozenset(("refresh-plan", "daily-plan", "task-scheduler", "upload"))


# ---------------------------------------------------------------------------
# Account Order Persistence
# ---------------------------------------------------------------------------

def _account_order_path(px):
    return os.path.join(px.ACCOUNTS_DIR, "account-order.json")


def _load_account_order(px):
    wb = _wb()
    pool_uids = [a.uid for a in wb._pool_accounts(px)]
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
    wb = _wb()
    pool_uids = [a.uid for a in wb._pool_accounts(px)]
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


# ---------------------------------------------------------------------------
# Account & Credits Mapping
# ---------------------------------------------------------------------------

def _extract_composition(cred):
    """Extract normalized Qoder quota buckets (plan / pack / sota / shared)."""
    wb = _wb()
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
        at = wb._parse_epoch(b.get("expires_at") or b.get("expiresAt"))
        if at and at < 4102444800:
            item["expires_at"] = int(at)
        out.append(item)
    return out


def _split_credits(px, cred):
    """Split Qoder credits into (general_remain, dedicated_remain)."""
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
    wb = _wb()
    out = []
    if not isinstance(cred, dict):
        return out
    now = time.time()
    seen = set()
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
        at = wb._parse_epoch(pkg.get("expires_at") or pkg.get("expiresAt"))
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
    wb = _wb()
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
        if amt <= 0 and outcome not in ("claimed", "already_claimed", "already", "blocked"):
            continue
        ts = wb._parse_epoch(r.get("at") or r.get("ts") or r.get("iso"))
        if not ts or not (c_start <= ts < c_end):
            continue
        uid = str(r.get("uid") or "")
        if uid and (uid not in out or ts > out[uid]):
            out[uid] = ts
    return out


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
    wb = _wb()
    t = time.time() if now is None else float(now)
    if not bool(getattr(acc, "enabled", True)):
        return False
    has_token = bool(getattr(acc, "access_token", ""))
    if not has_token or getattr(acc, "proxy_error", ""):
        return False
    for attr in ("cooldown_until", "balance_until", "breaker_until"):
        u = wb._parse_epoch(getattr(acc, attr, None)) or 0.0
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
    exp = wb._parse_epoch(getattr(acc, "expires_at", None)) or 0.0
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
    wb = _wb()
    now = time.time()
    exp = wb._parse_epoch(getattr(acc, "expires_at", None)) or 0
    has_token = bool(getattr(acc, "access_token", "") or getattr(acc, "personal_token", ""))
    if exp <= 0 and has_token:
        remain_sec = 365 * 86400 * 10
        is_expired = False
    else:
        remain_sec = max(0, int(exp - now)) if exp > 0 else 0
        is_expired = bool(exp > 0 and exp <= now)

    cool_until = wb._parse_epoch(getattr(acc, "cooldown_until", None)) or 0
    breaker_until = wb._parse_epoch(getattr(acc, "breaker_until", None)) or 0
    balance_until = wb._parse_epoch(getattr(acc, "balance_until", None)) or 0
    degrade_until = wb._parse_epoch(getattr(acc, "degrade_until", None)) or 0
    eff_cool_until = max(cool_until, breaker_until, balance_until)
    cooling = bool(eff_cool_until > now)
    cool_rem = max(0, int(eff_cool_until - now)) if cooling else None

    rate_limited_models = []
    mc = getattr(acc, "model_cooldowns", None)
    if isinstance(mc, dict):
        for m_name, m_until in sorted(mc.items()):
            mu = wb._parse_epoch(m_until) or 0
            if mu > now:
                rate_limited_models.append({
                    "model": str(m_name),
                    "until": wb._iso_utc(mu),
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
            last_checkin = qa.parse_checkin_epoch(lc_raw) or wb._parse_epoch(lc_raw)

    last_err = str(getattr(acc, "last_error", "") or "")
    added_at = wb._parse_epoch(getattr(acc, "added_at", None))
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
        "in_flight": wb._account_inflight_count(acc),
        "cooling": cooling,
        "cool_remaining_sec": cool_rem,
        "note": str(getattr(acc, "note", "") or ""),
        "checkin_today": last_checkin,
        "rate_limited_models": rate_limited_models,
        "success_count": ust.get("ok", 0),
        "err_total": ust.get("err", 0),
        "breaker_fails": breaker_fails,
        "degrade_until": wb._iso_utc(degrade_until) if degrade_until > now else None,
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
        "realm": wb.to_ui_realm(getattr(acc, "realm", "cn")),
        "checkin_supported": True,
        "domain": domain,
        "proxy": px.qoder_accounts.sanitize_proxy_url(getattr(acc, "proxy_url", "") or ""),
        "weight": 1,
        "skip_tasks": not bool(getattr(acc, "checkin_when_disabled", False)) if not enabled else False,
        "group": str(getattr(acc, "group", "") or ""),
        "plan": str(getattr(acc, "plan", "") or ""),
    }


def _pool_counts_for(px, realm_filter=None):
    wb = _wb()
    accs = wb._pool_accounts(px)
    want_ui = wb.to_ui_realm(realm_filter) if realm_filter else None
    now = time.time()
    tg_mode, eff_limit = wb._effective_per_account_limit(px)
    total = healthy = cooling = disabled = in_flight_full = 0
    for a in accs:
        ui_r = wb.to_ui_realm(getattr(a, "realm", "cn"))
        if want_ui and ui_r != want_ui:
            continue
        total += 1
        has_token = bool(getattr(a, "access_token", "") or getattr(a, "personal_token", ""))
        enabled = bool(getattr(a, "enabled", True))
        eff_cool = max(
            wb._parse_epoch(getattr(a, "cooldown_until", None)) or 0,
            wb._parse_epoch(getattr(a, "breaker_until", None)) or 0,
            wb._parse_epoch(getattr(a, "balance_until", None)) or 0,
        )
        if not enabled or not has_token:
            disabled += 1
        elif eff_cool > now:
            cooling += 1
        elif _account_ready_readonly(a, now=now):
            healthy += 1
            if wb._is_account_guarded(px, a, tg_mode) and eff_limit > 0 and wb._account_inflight_count(a) >= eff_limit:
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


def _format_scheduler_status(px):
    if not px.SCHEDULER:
        return {"enabled": False}
    st = dict(px.SCHEDULER.status() or {})
    if "next_run" not in st and st.get("next_run_time"):
        st["next_run"] = st["next_run_time"]
    return st


# ---------------------------------------------------------------------------
# Shared Checkin Batch Helper
# ---------------------------------------------------------------------------

def _execute_batch_checkin(px, targets, only_daily, next_at, next_note, initial_already=0, include_code=False):
    import qoder_tasks
    results = []
    claimed_cnt = 0
    already_cnt = initial_already
    no_credit_cnt = 0
    failed_cnt = 0
    for a in targets:
        res = qoder_tasks.run_checkin(a, gap=px.CHECKIN_MIN_GAP, only_daily=only_daily)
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
        row = {
            "uid": a.uid, "nickname": a.nickname or a.uid[:8],
            "ok": ok_flag, "state": state, "already": is_already,
            "earned_credit": amt, "claimed": res.get("claimed") or [],
            "message": detail,
            "next_available_at": r_next_at,
            "next_available_note": r_next_note,
        }
        if include_code:
            row["code"] = 0 if ok_flag else 1
        results.append(row)
    qoder_tasks.invalidate_panel_cache()
    if targets:
        try:
            import qoder_webhooks as _qw
            credit_added = sum(r["earned_credit"] for r in results)
            _qw.emit(
                px.ACCOUNTS_DIR,
                "checkin_summary",
                "每日签到汇总",
                "手动一键签到完成：成功领取 %d 个，已签 %d 个，无奖励 %d 个，失败 %d 个，新增积分 +%d。" % (
                    claimed_cnt, already_cnt, no_credit_cnt, failed_cnt, credit_added,
                ),
                subject="checkin:manual",
                severity="warning" if failed_cnt else "success",
                details={
                    "source": "manual",
                    "claimed": claimed_cnt,
                    "already": already_cnt,
                    "failed": failed_cnt,
                    "earned_credits": credit_added,
                },
            )
        except Exception:
            pass
    return results, claimed_cnt, already_cnt, no_credit_cnt, failed_cnt


# ---------------------------------------------------------------------------
# Route Handlers: Accounts, Risk, OAuth, Import, Refresh, Probe
# ---------------------------------------------------------------------------

def _route_proxies(wb, px, handler, method, path, query):
    handler._json(200, {"routes": [], "default": ""})
    return True


def _route_admin_api_status(wb, px, handler, method, path, query):
    handler._json(200, {"enabled": True})
    return True


def _route_account_risk_list(wb, px, handler, method, path, query):
    realm_q = (query.get("realm") or [""])[0]
    ui_r_filter = wb.to_ui_realm(realm_q) if realm_q else None
    inc_ack = str((query.get("include_acknowledged") or ["false"])[0]).lower() in ("1", "true", "yes")
    items = []
    now = time.time()
    with _ACKED_RISKS_LOCK:
        acked_snap = dict(_ACKED_RISKS)
    for a in wb._pool_accounts(px):
        acc_ui_r = wb.to_ui_realm(getattr(a, "realm", "cn"))
        if ui_r_filter and acc_ui_r != ui_r_filter:
            continue
        err = str(getattr(a, "last_error", "") or "")
        if err.startswith("手动冷却:"):
            continue
        cool_until = wb._parse_epoch(getattr(a, "cooldown_until", None)) or 0
        breaker_until = wb._parse_epoch(getattr(a, "breaker_until", None)) or 0
        balance_until = wb._parse_epoch(getattr(a, "balance_until", None)) or 0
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


def _route_account_risk_action(wb, px, handler, method, path, query, match):
    if method != "POST":
        return False
    rid = urllib.parse.unquote(match.group(1))
    act = match.group(2)
    acc = px.POOL.get(rid) if px.POOL else None
    if not acc:
        wb._detail_error(handler, 404, "账号不存在: %s" % rid)
        return True
    if act == "acknowledge":
        eff_until = int(max(
            wb._parse_epoch(getattr(acc, "cooldown_until", None)) or 0,
            wb._parse_epoch(getattr(acc, "breaker_until", None)) or 0,
            wb._parse_epoch(getattr(acc, "balance_until", None)) or 0,
        ))
        with _ACKED_RISKS_LOCK:
            _ACKED_RISKS[acc.uid] = eff_until
        handler._json(200, {"ok": True})
        return True
    _clear_account_runtime_penalties(acc)
    acc.save(px.ACCOUNTS_DIR)
    with _ACKED_RISKS_LOCK:
        _ACKED_RISKS.pop(acc.uid, None)
    handler._json(200, {"ok": True})
    return True


def _route_accounts_list(wb, px, handler, method, path, query):
    rows = wb._load_usage_rows(px)
    ustats = wb._account_usage_counts(rows)
    cmap = _account_checkin_today_map(px)
    accs = [_map_account(px, a, ustats, cmap) for a in wb._pool_accounts(px)]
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


def _route_accounts_order_get(wb, px, handler, method, path, query):
    handler._json(200, {"order": _load_account_order(px)})
    return True


def _route_accounts_order_put(wb, px, handler, method, path, query):
    body = wb._read_json_body(handler) or {}
    raw_order = body.get("order") if isinstance(body, dict) else []
    saved = _save_account_order(px, raw_order)
    handler._json(200, {"order": saved})
    return True


def _route_accounts_export(wb, px, handler, method, path, query):
    qr_exp = wb.to_qoder_realm((query.get("realm") or [""])[0])
    doc = px.qoder_accounts.build_export_document(
        wb._pool_accounts(px), realm=qr_exp, include_secrets=False)
    body = json.dumps(doc, ensure_ascii=False, indent=2).encode("utf-8")
    handler.send_response(200)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Disposition", 'attachment; filename="qoder-accounts.json"')
    handler.send_header("Content-Length", str(len(body)))
    handler.send_header("X-Content-Type-Options", "nosniff")
    handler.send_header("X-Frame-Options", "DENY")
    handler.send_header("Cache-Control", "no-store")
    handler.end_headers()
    handler.wfile.write(body)
    return True


def _route_accounts_upload(wb, px, handler, method, path, query):
    overwrite = str((query.get("overwrite") or ["false"])[0]).lower() in ("1", "true", "yes")
    uploaded_files = wb._parse_multipart_files(handler)
    if not uploaded_files:
        wb._detail_error(handler, 400, "未收到任何 JSON 文件")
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


def _route_auth_start(wb, px, handler, method, path, query):
    body = wb._read_json_body(handler) or {}
    qr = wb.to_qoder_realm(body.get("realm")) or px.CURRENT_REALM or "cn"
    platform = str(body.get("platform") or "CLI")
    target_uid = str(body.get("uid") or body.get("target_uid") or "").strip()
    try:
        started = px.POOL.start_login(realm=qr, platform=platform, vpc=body.get("vpc"))
    except Exception as exc:
        wb._detail_error(handler, 502, "启动 OAuth 授权失败: %s" % exc)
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
        "realm": wb.to_ui_realm(qr),
    })
    return True


def _route_auth_poll(wb, px, handler, method, path, query):
    if method == "GET":
        state = str((query.get("state") or [""])[0])
        req_realm = (query.get("realm") or ["cn"])[0]
    else:
        body = wb._read_json_body(handler) or {}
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
            "realm": wb.to_ui_realm(acc.get("realm") or req_realm or "cn"),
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
                "realm": wb.to_ui_realm(acc.get("realm") or req_realm or "cn"),
                "message": "授权的账号（%s）与待重新登录的目标账号（%s）不一致，请切换账号后重试" % (
                    acc.get("nickname") or got_uid[:8], expected_uid[:8]),
            })
            return True
        handler._json(200, {
            "status": "success",
            "uid": got_uid,
            "nickname": acc.get("nickname") or "",
            "realm": wb.to_ui_realm(acc.get("realm") or req_realm or "cn"),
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


def _route_accounts_import_pat(wb, px, handler, method, path, query):
    body = wb._read_json_body(handler) or {}
    pat = str(body.get("pat") or "").strip()
    qr = wb.to_qoder_realm(body.get("realm")) or px.CURRENT_REALM or "cn"
    if not pat:
        wb._detail_error(handler, 400, "请输入 Personal Access Token (PAT)")
        return True
    try:
        acc = px.POOL.import_pat(pat, realm=qr, vpc=body.get("vpc"))
    except Exception as exc:
        wb._detail_error(handler, 400, "PAT 导入失败: %s" % exc)
        return True
    handler._json(200, {"ok": True, "uid": acc.uid, "nickname": acc.nickname, "realm": wb.to_ui_realm(acc.realm)})
    return True


def _route_accounts_import_desktop(wb, px, handler, method, path, query):
    if not wb._is_direct_loopback(handler):
        wb._detail_error(handler, 403, "仅允许本机回环扫描或导入本机客户端凭证", close_connection=True)
        return True
    body = wb._read_json_body(handler) or {}
    target_path = body.get("path")
    if target_path:
        qr = wb.to_qoder_realm(body.get("realm")) if body.get("realm") else None
        try:
            acc = px.qoder_accounts.import_desktop_credential(path=target_path, realm=qr)
        except Exception as exc:
            wb._detail_error(handler, 400, "导入失败: %s" % exc)
            return True
        handler._json(200, {"ok": True, "imported": [acc.public()]})
        return True
    if body.get("all"):
        try:
            imported = px.qoder_accounts.import_desktop_credential()
        except Exception as exc:
            wb._detail_error(handler, 400, "批量导入失败: %s" % exc)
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
    pool_uids = [a.uid for a in wb._pool_accounts(px)]
    handler._json(200, {"detected": detected, "pool_uids": pool_uids})
    return True


def _route_accounts_refresh_credits(wb, px, handler, method, path, query):
    body = wb._read_json_body(handler, allow_empty=True) or {}
    force = str((query.get("force") or ["false"])[0]).lower() in ("1", "true", "yes")
    target_file = str((query.get("file") or [""])[0]).strip()
    realm_raw = str((query.get("realm") or [body.get("realm") if isinstance(body, dict) else ""])[0] or "").strip()
    want_qr = wb.to_qoder_realm(realm_raw) if realm_raw else None
    if target_file:
        one = px.POOL.get(target_file) if px.POOL else None
        accs = [one] if one else []
    else:
        accs = wb._pool_accounts(px)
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
        upd = wb._parse_epoch(cred.get("updated_at")) if isinstance(cred, dict) else None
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


def _route_accounts_checkin_all(wb, px, handler, method, path, query):
    qa = _checkin_accounts_mod(px)
    now_ts = time.time()
    all_accs = wb._pool_accounts(px)
    realm_q = (query.get("realm") or [""])[0].strip().lower()
    if realm_q in ("cn", "global", "intl"):
        want_qr = wb.to_qoder_realm(realm_q)
        all_accs = [a for a in all_accs if getattr(a, "realm", "cn") == want_qr]
    cmap = _account_checkin_today_map(px, now=now_ts)
    targets = []
    already_init = 0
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
            already_init += 1
            continue
        targets.append(a)
    next_at, next_note = qa.next_checkin_window(now=now_ts)
    results, claimed_cnt, already_cnt, no_credit_cnt, failed_cnt = _execute_batch_checkin(
        px, targets, only_daily=True, next_at=next_at, next_note=next_note,
        initial_already=already_init, include_code=True,
    )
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


def _route_accounts_refresh_tokens(wb, px, handler, method, path, query):
    body = wb._read_json_body(handler, allow_empty=True) or {}
    realm_raw = str((query.get("realm") or [body.get("realm") if isinstance(body, dict) else ""])[0] or "").strip()
    want_qr = wb.to_qoder_realm(realm_raw) if realm_raw else None
    pool_accs = wb._pool_accounts(px)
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


def _route_accounts_skip_tasks(wb, px, handler, method, path, query):
    body = wb._read_json_body(handler) or {}
    uid = str(body.get("file") or body.get("uid") or "")
    acc = px.POOL.get(uid) if px.POOL else None
    if not acc:
        wb._detail_error(handler, 404, "账号不存在")
        return True
    acc.checkin_when_disabled = not bool(body.get("enabled"))
    if acc.path:
        acc.save(os.path.dirname(acc.path))
    handler._json(200, {"ok": True, "skip_tasks": bool(body.get("enabled"))})
    return True


def _route_accounts_probe_models(wb, px, handler, method, path, query):
    body = wb._read_json_body(handler) or {}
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
                "realm": wb.to_ui_realm(getattr(acc, "realm", "cn")), "model": m,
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


# ---------------------------------------------------------------------------
# Single-Account Action Handlers: /api/accounts/<uid>[/<action>]
# ---------------------------------------------------------------------------

def _acct_delete(wb, px, handler, acc, method):
    removed = px.POOL.remove(acc.uid)
    handler._json(200, {"success": bool(removed)})
    return True


def _acct_disabled(wb, px, handler, acc, method):
    body = wb._read_json_body(handler) or {}
    px.POOL.set_enabled(acc.uid, not bool(body.get("disabled")))
    handler._json(200, {"ok": True, "disabled": bool(body.get("disabled"))})
    return True


def _acct_note(wb, px, handler, acc, method):
    body = wb._read_json_body(handler) or {}
    acc.note = str(body.get("note") or "").strip()[:120]
    acc.save(px.ACCOUNTS_DIR)
    handler._json(200, {"ok": True, "uid": acc.uid, "note": acc.note})
    return True


def _acct_proxy(wb, px, handler, acc, method):
    body = wb._read_json_body(handler) or {}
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
        wb._detail_error(handler, 400, str(exc))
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


def _acct_weight(wb, px, handler, acc, method):
    handler._json(200, {"ok": True, "weight": 1, "reload_triggered": False})
    return True


def _acct_skip_tasks(wb, px, handler, acc, method):
    body = wb._read_json_body(handler) or {}
    acc.checkin_when_disabled = not bool(body.get("enabled"))
    acc.save(px.ACCOUNTS_DIR)
    handler._json(200, {
        "ok": True, "file": acc.uid, "uid": acc.uid,
        "skip_tasks": bool(body.get("enabled")), "changed": True, "reload_triggered": False,
    })
    return True


def _acct_move(wb, px, handler, acc, method):
    wb._detail_error(handler, 400, "qoder2api 使用统一双区账号池，暂不支持跨分组移动")
    return True


def _acct_clear_cooling(wb, px, handler, acc, method):
    _clear_account_runtime_penalties(acc)
    acc.save(px.ACCOUNTS_DIR)
    with _ACKED_RISKS_LOCK:
        _ACKED_RISKS.pop(acc.uid, None)
    handler._json(200, {"ok": True, "uid": acc.uid, "message": "已解除冷却"})
    return True


def _acct_force_cooling(wb, px, handler, acc, method):
    body = wb._read_json_body(handler) or {}
    now = time.time()
    max_cool_ts = now + 100 * 365 * 86400
    if body.get("permanent"):
        cool_ts = wb._parse_epoch(body.get("until")) or (now + 73 * 365 * 86400)
    elif body.get("until"):
        cool_ts = wb._parse_epoch(body.get("until")) or (now + 3600)
    elif body.get("duration_seconds") is not None:
        raw_d = body.get("duration_seconds")
        if isinstance(raw_d, bool):
            wb._detail_error(handler, 400, "duration_seconds 必须为整数")
            return True
        try:
            secs = max(60, int(raw_d if raw_d != "" else 3600))
        except (TypeError, ValueError):
            wb._detail_error(handler, 400, "duration_seconds 必须为整数")
            return True
        cool_ts = now + secs
    else:
        raw_m = body.get("minutes")
        if isinstance(raw_m, bool):
            wb._detail_error(handler, 400, "minutes 必须为整数")
            return True
        try:
            mins = max(1, int(raw_m if (raw_m is not None and raw_m != "") else 10))
        except (TypeError, ValueError):
            wb._detail_error(handler, 400, "minutes 必须为整数")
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


def _acct_refresh(wb, px, handler, acc, method):
    ok = acc.refresh()
    acc.save(px.ACCOUNTS_DIR)
    handler._json(200, {"ok": bool(ok), "message": "刷新成功" if ok else (acc.last_error or "刷新失败")})
    return True


def _acct_credits(wb, px, handler, acc, method):
    if method == "GET":
        cred = getattr(acc, "credits", None)
        rem, ded = _split_credits(px, cred)
        exps = _extract_expiries(cred)
        comp = _extract_composition(cred)
        upd = wb._parse_epoch(cred.get("updated_at")) if isinstance(cred, dict) else None
        age = max(0, int(time.time() - upd)) if upd else None
        handler._json(200, {
            "ok": isinstance(cred, dict),
            "credits": rem,
            "message": "OK" if isinstance(cred, dict) else "暂无缓存积分快照",
            "cached": True, "cache_age": age, "expiries": exps,
            "dedicated_credits": ded, "composition": comp,
            "meta": {
                "cached": True, "cache_age": age, "expiries": exps,
                "dedicated_credits": ded, "composition": comp,
            },
        })
        return True
    try:
        res = acc.fetch_credits()
        if isinstance(res, dict) and res.get("ok") and px.CREDITS_USAGE_REFRESHER is not None:
            px.CREDITS_USAGE_REFRESHER.mark_manual(acc.uid)
    except Exception as exc:
        wb._detail_error(handler, 502, "查询积分失败: %s" % exc)
        return True
    ok_cred = bool(isinstance(res, dict) and res.get("ok"))
    err_msg = str((res or {}).get("error") or (res or {}).get("msg") or "查询积分失败") if isinstance(res, dict) else "查询积分失败"
    cred = getattr(acc, "credits", None)
    rem, ded = _split_credits(px, cred)
    exps = _extract_expiries(cred)
    comp = _extract_composition(cred)
    upd = wb._parse_epoch(cred.get("updated_at")) if isinstance(cred, dict) else None
    age = 0 if ok_cred else (max(0, int(time.time() - upd)) if upd else None)
    handler._json(200, {
        "ok": ok_cred, "credits": rem, "message": "OK" if ok_cred else err_msg,
        "cached": not ok_cred, "cache_age": age, "expiries": exps,
        "dedicated_credits": ded, "composition": comp,
        "meta": {
            "cached": not ok_cred, "cache_age": age, "expiries": exps,
            "dedicated_credits": ded, "composition": comp,
        },
    })
    return True


def _acct_checkin(wb, px, handler, acc, method):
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


def _acct_test(wb, px, handler, acc, method):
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


_ACCOUNT_ACTION_HANDLERS = {
    ("DELETE", ""): _acct_delete,
    ("POST", "disabled"): _acct_disabled,
    ("PUT", "note"): _acct_note,
    ("POST", "note"): _acct_note,
    ("PUT", "proxy"): _acct_proxy,
    ("POST", "proxy"): _acct_proxy,
    ("PUT", "weight"): _acct_weight,
    ("POST", "weight"): _acct_weight,
    ("POST", "skip-tasks"): _acct_skip_tasks,
    ("POST", "move"): _acct_move,
    ("POST", "clear-cooling"): _acct_clear_cooling,
    ("POST", "force-cooling"): _acct_force_cooling,
    ("POST", "refresh"): _acct_refresh,
    ("GET", "credits"): _acct_credits,
    ("POST", "credits"): _acct_credits,
    ("POST", "checkin"): _acct_checkin,
    ("POST", "test"): _acct_test,
}


def _route_account_item(wb, px, handler, method, path, query, match):
    uid = urllib.parse.unquote(match.group(1))
    action = match.group(2) or ""
    if uid in _RESERVED_ACCOUNT_SLUGS:
        return False
    acc = px.POOL.get(uid) if px.POOL else None
    if not acc:
        wb._detail_error(handler, 404, "账号不存在: %s" % uid)
        return True
    fn = _ACCOUNT_ACTION_HANDLERS.get((method, action))
    if fn is None:
        return False
    return fn(wb, px, handler, acc, method)


# ---------------------------------------------------------------------------
# Route Handlers: Tasks, Checkin Logs & Scheduler
# ---------------------------------------------------------------------------

def _route_tasks_qoder(wb, px, handler, method, path, query):
    import qoder_tasks
    qa = _checkin_accounts_mod(px)
    qr = wb.to_qoder_realm((query.get("realm") or [""])[0])
    view = qoder_tasks.fetch_tasks_view(px.POOL, realm=qr)
    sched = _format_scheduler_status(px)
    acts = px.qoder_activity.recent(px.USAGE_DIR, limit=200)
    if qr:
        acts = [a for a in acts if (wb.to_qoder_realm(a.get("realm")) or "cn") == qr]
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


def _route_tasks_run_all(wb, px, handler, method, path, query):
    qa = _checkin_accounts_mod(px)
    body = wb._read_json_body(handler, allow_empty=True) or {}
    realm_raw = str((query.get("realm") or [body.get("realm") if isinstance(body, dict) else ""])[0] or "").strip()
    want_qr = wb.to_qoder_realm(realm_raw) if realm_raw else None
    targets = [
        a for a in wb._pool_accounts(px)
        if a.checkin_eligible() and (not want_qr or getattr(a, "realm", "cn") == want_qr)
    ]
    next_at, next_note = qa.next_checkin_window()
    results, claimed_cnt, already_cnt, no_credit_cnt, failed_cnt = _execute_batch_checkin(
        px, targets, only_daily=False, next_at=next_at, next_note=next_note,
        initial_already=0, include_code=False,
    )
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


def _route_tasks_travel(wb, px, handler, method, path, query):
    import qoder_tasks
    body = wb._read_json_body(handler, allow_empty=True) or {}
    realm_raw = str((query.get("realm") or [body.get("realm") if isinstance(body, dict) else ""])[0] or "").strip()
    want_qr = wb.to_qoder_realm(realm_raw) if realm_raw else None
    targets = [
        a for a in wb._pool_accounts(px)
        if a.checkin_eligible() and (not want_qr or getattr(a, "realm", "cn") == want_qr)
    ]
    results = []
    claimed_cnt = already_cnt = not_avail_cnt = failed_cnt = 0
    for a in targets:
        res = qoder_tasks.run_pro_claim(a) if hasattr(qoder_tasks, "run_pro_claim") else {"ok": False, "msg": "不支持"}
        ok_flag = bool(res.get("ok"))
        amt = int(wb._safe_float(res.get("earned_credit"), 0.0))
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


def _route_scheduler_toggle(wb, px, handler, method, path, query):
    if px.SCHEDULER:
        body = wb._read_json_body(handler) or {}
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


def _route_scheduler_trigger(wb, px, handler, method, path, query):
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


def _route_checkin_logs(wb, px, handler, method, path, query):
    acts = px.qoder_activity.recent(px.USAGE_DIR, limit=500)
    items = []
    auto_total = 0
    for i, a in enumerate(acts, 1):
        ts = wb._parse_epoch(a.get("at") or a.get("ts") or a.get("iso")) or time.time()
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


def _route_task_logs(wb, px, handler, method, path, query):
    acts = px.qoder_activity.recent(px.USAGE_DIR, limit=500)
    logs = []
    by_kind = {}
    tot_cr = 0
    for i, a in enumerate(acts, 1):
        ts = wb._parse_epoch(a.get("at") or a.get("ts") or a.get("iso")) or time.time()
        kind = a.get("kind") or "checkin"
        amt = int(wb._safe_float(a.get("amount"), 0.0))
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


def _route_task_plan_compat(wb, px, handler, method, path, query):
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
    handler._json(200, {
        "running": False, "mode": "", "target": "", "started_at": 0, "finished_at": 0,
        "exit_code": None, "timed_out": False, "error": "", "lines": [], "tasks": [],
        "available": True, "unavailable_reason": "", "schedule": {"enabled": False, "hours": []},
    })
    return True


def _route_task_run_stop(wb, px, handler, method, path, query):
    handler._json(200, {"ok": True, "message": "当前没有运行中的外部任务"})
    return True


EXACT_ROUTES = {
    ("GET", "/api/proxies"): _route_proxies,
    ("GET", "/api/accounts/admin-api-status"): _route_admin_api_status,
    ("GET", "/api/account-risk"): _route_account_risk_list,
    ("GET", "/api/accounts"): _route_accounts_list,
    ("GET", "/api/accounts/order"): _route_accounts_order_get,
    ("PUT", "/api/accounts/order"): _route_accounts_order_put,
    ("GET", "/api/accounts/export"): _route_accounts_export,
    ("POST", "/api/accounts/upload"): _route_accounts_upload,
    ("POST", "/api/auth/start"): _route_auth_start,
    ("GET", "/api/auth/poll"): _route_auth_poll,
    ("POST", "/api/auth/poll"): _route_auth_poll,
    ("POST", "/api/accounts/import-pat"): _route_accounts_import_pat,
    ("POST", "/api/accounts/import-desktop"): _route_accounts_import_desktop,
    ("POST", "/api/accounts/refresh-credits"): _route_accounts_refresh_credits,
    ("POST", "/api/accounts/checkin-all"): _route_accounts_checkin_all,
    ("POST", "/api/accounts/refresh-tokens"): _route_accounts_refresh_tokens,
    ("POST", "/api/accounts/skip-tasks"): _route_accounts_skip_tasks,
    ("POST", "/api/accounts/probe-models"): _route_accounts_probe_models,
    ("GET", "/api/tasks/qoder"): _route_tasks_qoder,
    ("POST", "/api/tasks/run-all"): _route_tasks_run_all,
    ("POST", "/api/tasks/travel"): _route_tasks_travel,
    ("POST", "/api/scheduler/toggle"): _route_scheduler_toggle,
    ("POST", "/api/scheduler/trigger"): _route_scheduler_trigger,
    ("GET", "/api/checkin-logs"): _route_checkin_logs,
    ("GET", "/api/task-logs"): _route_task_logs,
    ("*", "/api/accounts/refresh-plan"): _route_task_plan_compat,
    ("*", "/api/accounts/daily-plan"): _route_task_plan_compat,
    ("*", "/api/accounts/task-scheduler"): _route_task_plan_compat,
    ("*", "/api/task-run"): _route_task_plan_compat,
    ("POST", "/api/task-run/stop"): _route_task_run_stop,
}

REGEX_ROUTES = (
    (re.compile(r"^/api/account-risk/([^/]+)/(acknowledge|resume)$"), _route_account_risk_action),
    (re.compile(r"^/api/accounts/([^/]+)(?:/([^/]+))?$"), _route_account_item),
)
