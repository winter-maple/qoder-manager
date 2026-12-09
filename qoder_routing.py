"""Local route orchestration adapted to the CN/INTL account pool.

Rules never rewrite API keys or models, and cannot expand an API key's account
scope. Preview is side-effect free. A matching unavailable route fails closed.
"""
import fnmatch
import hashlib
import json
import os
import threading
import time
import uuid
from pathlib import Path

_LOCK = threading.RLock()
_CACHE = {}
STRATEGIES = ("round-robin", "weighted-round-robin", "fill-first", "expiring-first")
_SELECTOR_STATE = {}
DEFAULT_POLICY = {"strategy": "round-robin", "session_affinity": True,
                  "request_retry": 0, "max_retry_accounts": 0,
                  "expiring_window_days": 0}
DEFAULT_EXPIRING_STRATEGY_WINDOW_DAYS = 30


def _strings(value, field):
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > 256:
        raise ValueError(field + " must be a list of at most 256 strings")
    result = []
    for item in value:
        if not isinstance(item, str) or len(item) > 160:
            raise ValueError(field + " contains an invalid value")
        text = item.strip()
        if (text or field == "groups") and text not in result:
            result.append(text)
    return result


def normalize_rules(rules):
    if not isinstance(rules, list) or len(rules) > 128:
        raise ValueError("rules must contain at most 128 entries")
    cleaned, ids = [], set()
    for index, item in enumerate(rules):
        if not isinstance(item, dict):
            raise ValueError("each routing rule must be an object")
        rule_id = str(item.get("id") or uuid.uuid4().hex).strip()[:80]
        if rule_id in ids:
            raise ValueError("duplicate routing rule id")
        ids.add(rule_id)
        model = str(item.get("model") or "*").strip()
        if not model or len(model) > 160:
            raise ValueError("invalid model pattern")
        realm = str(item.get("realm") or "").strip().lower()
        if realm not in ("", "cn", "intl"):
            raise ValueError("realm must be cn, intl or empty")
        strategy = str(item.get("strategy") or "round-robin")
        if strategy not in STRATEGIES:
            raise ValueError("unsupported routing strategy")
        try:
            priority = max(-10000, min(10000, int(item.get("priority", index))))
        except (ValueError, TypeError):
            raise ValueError("priority must be an integer")
        cleaned.append({"id": rule_id, "name": str(item.get("name") or "未命名规则").strip()[:100],
                        "enabled": item.get("enabled", True) is not False,
                        "model": model, "realm": realm, "strategy": strategy,
                        "groups": _strings(item.get("groups"), "groups"),
                        "accounts": _strings(item.get("accounts"), "accounts"),
                        "key_ids": _strings(item.get("key_ids"), "key_ids"),
                        "priority": priority})
    return sorted(cleaned, key=lambda r: r["priority"])


def rules_path(directory):
    # Subdirectory deliberately avoids collision with <account uid>.json files.
    return Path(directory) / "admin" / "routing.json"


def normalize_policy(value):
    if value is None:
        return dict(DEFAULT_POLICY)
    if not isinstance(value, dict):
        raise ValueError("policy must be an object")
    strategy = value.get("strategy", "round-robin")
    if strategy not in STRATEGIES:
        raise ValueError("unsupported routing strategy")
    affinity = value.get("session_affinity", True)
    if not isinstance(affinity, bool):
        raise ValueError("session_affinity must be boolean")
    result = {"strategy": strategy, "session_affinity": affinity}
    for name, maximum in (("request_retry", 3), ("max_retry_accounts", 256), ("expiring_window_days", 365)):
        v = value.get(name, 0)
        if isinstance(v, bool) or not isinstance(v, int) or not 0 <= v <= maximum:
            raise ValueError(name + " is outside supported range")
        result[name] = v
    return result


def normalize_tiers(value):
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > 64:
        raise ValueError("tiers must be a list of at most 64 layers")
    result, seen, tier_ids = [], set(), set()
    for i, item in enumerate(value):
        if not isinstance(item, dict):
            raise ValueError("each tier must be an object")
        uid = str(item.get("id") or uuid.uuid4().hex).strip()[:80]
        if uid in tier_ids:
            raise ValueError("duplicate tier id")
        tier_ids.add(uid)
        accounts = _strings(item.get("accounts"), "accounts")
        if seen.intersection(accounts):
            raise ValueError("an account may belong to only one tier")
        seen.update(accounts)
        weights = item.get("weights", {})
        if not isinstance(weights, dict):
            raise ValueError("weights must be an object")
        clean_weights = {}
        for account in accounts:
            weight = weights.get(account, 1)
            if isinstance(weight, bool) or not isinstance(weight, int) or not 0 <= weight <= 1000000:
                raise ValueError("account weight must be integer 0..1000000")
            clean_weights[account] = weight
        result.append({"id": uid, "name": str(item.get("name") or ("首选" if i == 0 else "备用层"))[:80],
                       "accounts": accounts, "weights": clean_weights})
    return result


def load_config(directory, _shared=False):
    """Stat-keyed immutable snapshot; only admin callers receive independent copies.

    Runtime resolves reuse parsed plans. Atomic saves invalidate immediately;
    external edits invalidate on inode/size/mtime/ctime (no TTL stale window).
    """
    path = rules_path(directory)
    cache_key = str(path)
    try:
        st = path.stat()
    except FileNotFoundError:
        with _LOCK:
            _CACHE.pop(cache_key, None)
        return {"rules": [], "tiers": [], "policy": dict(DEFAULT_POLICY),
                "configured": False, "board_enabled": False, "revision": "empty"}
    stamp = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
    with _LOCK:
        cached = _CACHE.get(cache_key)
        if cached and cached[0] == stamp:
            return cached[1] if _shared else json.loads(cached[2])
    # fstat the descriptor read, not a possibly replaced pathname.
    with path.open("rb") as fh:
        fst = os.fstat(fh.fileno())
        raw = fh.read()
    latest = path.stat()
    # Windows stat(path).ctime is creation time while fstat.ctime may be change time.
    # Cache only when path still names the exact descriptor snapshot we read.
    stable = (latest.st_dev, latest.st_ino, latest.st_size, latest.st_mtime_ns) == (
        fst.st_dev, fst.st_ino, fst.st_size, fst.st_mtime_ns)
    stamp = (latest.st_dev, latest.st_ino, latest.st_size, latest.st_mtime_ns, latest.st_ctime_ns)
    revision = hashlib.sha256(raw).hexdigest()
    try:
        body = json.loads(raw)
        if not isinstance(body, dict):
            raise ValueError("expected configuration object")
        result = {"rules": normalize_rules(body.get("rules", [])),
                  "tiers": normalize_tiers(body.get("tiers", [])),
                  "policy": normalize_policy(body.get("policy")),
                  "configured": "policy" in body or bool(body.get("tiers")),
                  "board_enabled": body.get("board_enabled", bool(body.get("tiers"))),
                  "revision": revision}
    except Exception as error:
        raise ValueError("routing configuration invalid: " + str(error)[:120])
    with _LOCK:
        if len(_CACHE) >= 16:
            _CACHE.clear()
        if stable:
            _CACHE[cache_key] = (stamp, result, json.dumps(result, ensure_ascii=False))
    return result if _shared else json.loads(json.dumps(result, ensure_ascii=False))


def load_rules(directory):
    return load_config(directory)["rules"]


def save_config(directory, rules=None, tiers=None, policy=None, expected_revision=None):
    path = rules_path(directory)
    with _LOCK:
        old = load_config(directory)
        if expected_revision is not None and expected_revision != old["revision"]:
            raise ValueError("routing_conflict: 配置已被其他窗口修改，请重新加载后再保存")
        cleaned = normalize_rules(rules) if rules is not None else old["rules"]
        layers = normalize_tiers(tiers) if tiers is not None else old["tiers"]
        settings = normalize_policy(policy) if policy is not None else old["policy"]
        document = {"rules": cleaned, "updated_at": time.time()}
        # Legacy rule-only saves must not opt old installations into new policy.
        if policy is not None or tiers is not None or old["configured"]:
            document.update(tiers=layers, policy=settings,
                            board_enabled=True if tiers is not None else old.get("board_enabled", False))
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.with_name("routing.%s.tmp" % uuid.uuid4().hex)
        try:
            temp.write_text(json.dumps(document, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(temp, path)
        finally:
            if temp.exists():
                temp.unlink()
        _CACHE.pop(str(path), None)
        return load_config(directory)


def save_rules(directory, rules):
    return save_config(directory, rules=rules)["rules"]


def scope_uids(accounts, ids=None, groups=None):
    ids, groups = set(ids or []), set(groups or [])
    if not ids and not groups:
        return None
    return {a.uid for a in accounts if a.uid in ids or getattr(a, "group", "") in groups}


def _model_candidates(model, realm=None, extra_names=None):
    """Expand a requested model to canonical catalog keys/display names/aliases.

    Security invariant: when a model resolves to a known catalog key (including
    via provider prefix stripping such as ``qwen/deepseek-v4-pro``), only the
    resolved key's canonical names/aliases are returned so an attacker cannot
    spoof a routing prefix to enter a privileged group.
    """
    raw = str(model or "").strip()
    names = []
    seen = set()

    def _add(val):
        s = str(val or "").strip().lower()
        if s and s not in seen:
            seen.add(s)
            names.append(s)

    if extra_names:
        for item in extra_names:
            _add(item)

    if not raw:
        return names or [""]

    try:
        import qoder_catalog
    except Exception:
        if not names:
            _add(raw)
        return names or [""]

    key = qoder_catalog.resolve_upstream_key(raw, realm=realm)
    known = bool(
        key and (
            qoder_catalog.is_known_upstream_key(key, realm)
            or qoder_catalog.is_known_upstream_key(key)
        )
    )
    if not known and "/" in raw:
        tail = raw.rsplit("/", 1)[-1].strip()
        if tail:
            key2 = qoder_catalog.resolve_upstream_key(tail, realm=realm)
            if key2 and (
                qoder_catalog.is_known_upstream_key(key2, realm)
                or qoder_catalog.is_known_upstream_key(key2)
            ):
                key = key2
                known = True

    if known:
        _add(key)
        realms = (realm,) if realm in ("cn", "intl") else ("cn", "intl")
        for r in realms:
            for entry in qoder_catalog.models_for_realm(r):
                if entry.get("key") == key:
                    for field in ("id", "name", "display_name"):
                        _add(entry.get(field))
            dnames = qoder_catalog.display_names(r) or {}
            if key in dnames:
                _add(dnames[key])
        for ak, av in qoder_catalog.MODEL_ALIASES.items():
            if av == key:
                _add(ak)
        for live_name, live_key in (qoder_catalog.live_display_names() or {}).items():
            if live_key == key:
                _add(live_name)
    elif not names:
        _add(raw)

    return names or [raw.lower()]


def resolve(directory, accounts, model, key=None, explicit_realm=None, config=None, model_names=None):
    key = key or {}
    config = load_config(directory, _shared=True) if config is None else config
    key_realm = key.get("realm") or ""
    if key_realm and explicit_realm and key_realm != explicit_realm:
        raise ValueError("API Key realm conflicts with requested realm")
    forced = key_realm or explicit_realm or ""
    allowed = scope_uids(accounts, key.get("account_ids"), key.get("account_groups"))
    candidates = _model_candidates(model, realm=forced or None, extra_names=model_names)
    matched = None
    for rule in config["rules"]:
        pattern = str(rule["model"] or "").lower()
        if not rule["enabled"] or not any(fnmatch.fnmatchcase(c, pattern) for c in candidates):
            continue
        if rule["key_ids"] and str(key.get("id") or "") not in rule["key_ids"]:
            continue
        if forced and rule["realm"] and forced != rule["realm"]:
            continue
        matched = rule
        scope = scope_uids(accounts, rule["accounts"], rule["groups"])
        if scope is not None:
            allowed = scope if allowed is None else allowed & scope
        break
    realm = forced or (matched or {}).get("realm") or ""
    if realm:
        within = {a.uid for a in accounts if a.realm == realm}
        allowed = within if allowed is None else allowed & within
    tiers = config.get("tiers", [])
    if tiers or config.get("board_enabled"):
        tier_scope = {uid for tier in tiers for uid in tier["accounts"]}
        allowed = tier_scope if allowed is None else allowed & tier_scope
    policy = dict(config.get("policy") or DEFAULT_POLICY)
    strategy = policy["strategy"] if tiers or config.get("configured") else (matched or {}).get("strategy") or "round-robin"
    return {"matched": matched, "realm": realm, "strategy": strategy,
            "allowed_uids": allowed, "tiers": tiers, "policy": policy,
            "configured": config.get("configured", False),
            "scope_id": str(directory)+":"+str(key.get("id") or "")+":"+(matched or {}).get("id", "")}


def _ready(account, model, allow_refresh=True):
    if not (account and account.enabled and account.access_token):
        return False
    try:
        return bool(account.ready(model=model, allow_refresh=allow_refresh))
    except TypeError:
        return bool(account.ready(model=model))


def candidates(pool, decision, realm, model, exclude=None):
    allowed, excluded = decision.get("allowed_uids"), set(exclude or [])
    eligible = {a.uid: a for a in list(pool.accounts) if a.realm == realm
                and a.uid not in excluded and (allowed is None or a.uid in allowed)}
    tiers = decision.get("tiers") or []
    if not tiers:
        return [a for a in eligible.values() if _ready(a, model)], None
    # 按层惰性求值：高优层有可用账号时，不对备用层调用 _ready()（避免触发备用号 token 刷新）。
    for tier in tiers:
        rows = []
        for uid in tier["accounts"]:
            acc = eligible.get(uid)
            if acc is None:
                continue
            if decision["strategy"] == "weighted-round-robin" and tier["weights"].get(uid, 1) <= 0:
                continue
            if _ready(acc, model):
                rows.append(acc)
        if rows:
            return rows, tier
    return [], None


def _expiring_meta(account, model, window_days=0):
    """读取账号在目标模型上的临期积分摘要与紧迫权重（无数据 -> 权重 0）。"""
    eff_window = int(window_days or 0)
    if eff_window <= 0:
        eff_window = int(getattr(account, "expiring_window_days", 0) or 0)
    if eff_window <= 0:
        eff_window = DEFAULT_EXPIRING_STRATEGY_WINDOW_DAYS
    fn = getattr(account, "expiring_credit_summary", None)
    if callable(fn):
        try:
            summary = fn(model=model) or {}
        except TypeError:
            summary = fn() or {}
    else:
        soon_fn = getattr(account, "soonest_expiring_days", None)
        soon = soon_fn() if callable(soon_fn) else None
        summary = {"soonest_days": soon, "expiring_remain": 0, "matched_exclusive": False}
    soonest = summary.get("soonest_days")
    if soonest is None or float(soonest) > float(eff_window) or float(soonest) < 0:
        return {
            "in_window": False,
            "soonest_days": soonest,
            "expiring_remain": int(summary.get("expiring_remain") or 0),
            "matched_exclusive": bool(summary.get("matched_exclusive")),
            "weight": 0,
        }
    base = max(1, int(round(float(eff_window) - float(soonest))) + 1)
    weight = base * 2 if summary.get("matched_exclusive") else base
    return {
        "in_window": True,
        "soonest_days": round(float(soonest), 2),
        "expiring_remain": int(summary.get("expiring_remain") or 0),
        "matched_exclusive": bool(summary.get("matched_exclusive")),
        "weight": weight,
    }


def pick(pool, decision, realm, model, session_key=None, exclude=None):
    excluded, allowed = set(exclude or []), decision.get("allowed_uids")
    policy = decision.get("policy") or DEFAULT_POLICY
    affinity = bool(policy.get("session_affinity", True))
    tiers = decision.get("tiers") or []
    if affinity and session_key:
        uid = pool.affinity.get(session_key)
        bound = pool.get(uid) if uid else None
        weight_ok = not tiers or decision["strategy"] != "weighted-round-robin" or any(
            uid in t["accounts"] and t["weights"].get(uid, 1) > 0 for t in tiers)
        if (bound and bound.realm == realm and uid not in excluded
                and (allowed is None or uid in allowed) and weight_ok and _ready(bound, model)):
            return bound
    strategy = decision.get("strategy", "round-robin")
    if not tiers and strategy == "round-robin":
        options = {"allowed_uids": allowed} if allowed is not None else {}
        if decision.get("configured") and hasattr(pool, "_rotate_pick"):
            chosen = pool._rotate_pick(realm=realm, exclude=excluded, model=model, **options)
            if chosen is not None and affinity and session_key:
                pool.affinity.bind(session_key, chosen.uid)
            return chosen
        return pool.pick_for_session(realm=realm, session_key=session_key if affinity else None,
                                     exclude=excluded, model=model, **options)
    rows, tier = candidates(pool, decision, realm, model, excluded)
    if not rows:
        return None
    if strategy == "fill-first":
        chosen = rows[0]
    elif strategy == "expiring-first":
        win_days = int(policy.get("expiring_window_days") or 0)
        metas = {a.uid: _expiring_meta(a, model, window_days=win_days) for a in rows}
        exp_rows = [a for a in rows if metas[a.uid]["in_window"] and metas[a.uid]["weight"] > 0]
        if exp_rows:
            weights = {a.uid: metas[a.uid]["weight"] for a in exp_rows}
            state_key = (decision.get("scope_id", ""), realm, model, (tier or {}).get("id", "all"),
                         "expiring-first", tuple((a.uid, weights[a.uid]) for a in exp_rows))
            with _LOCK:
                if len(_SELECTOR_STATE) >= 512 and state_key not in _SELECTOR_STATE:
                    _SELECTOR_STATE.pop(next(iter(_SELECTOR_STATE)))
                state = _SELECTOR_STATE.setdefault(state_key, {})
                total = sum(weights.values()) or 1
                for a in exp_rows:
                    state[a.uid] = state.get(a.uid, 0) + weights[a.uid]
                chosen = max(exp_rows, key=lambda a: (state[a.uid], metas[a.uid]["matched_exclusive"], -(metas[a.uid]["soonest_days"] or 0)))
                state[chosen.uid] -= total
        else:
            state_key = (decision.get("scope_id", ""), realm, model, (tier or {}).get("id", "all"),
                         "expiring-first-fallback", tuple(a.uid for a in rows))
            with _LOCK:
                if len(_SELECTOR_STATE) >= 512 and state_key not in _SELECTOR_STATE:
                    _SELECTOR_STATE.pop(next(iter(_SELECTOR_STATE)))
                cursor = _SELECTOR_STATE.get(state_key, 0)
                chosen = rows[cursor % len(rows)]
                _SELECTOR_STATE[state_key] = cursor + 1
    else:
        state_key = (decision.get("scope_id", ""), realm, model, (tier or {}).get("id", "all"), strategy,
                     tuple((a.uid, (tier or {}).get("weights", {}).get(a.uid, 1)) for a in rows))
        with _LOCK:
            if len(_SELECTOR_STATE) >= 512 and state_key not in _SELECTOR_STATE:
                _SELECTOR_STATE.pop(next(iter(_SELECTOR_STATE)))
            if strategy == "weighted-round-robin":
                state = _SELECTOR_STATE.setdefault(state_key, {})
                weights = {a.uid: (tier or {}).get("weights", {}).get(a.uid, 1) for a in rows}
                total = sum(weights.values())
                for a in rows:
                    state[a.uid] = state.get(a.uid, 0) + weights[a.uid]
                chosen = max(rows, key=lambda a: state[a.uid])
                state[chosen.uid] -= total
            else:
                cursor = _SELECTOR_STATE.get(state_key, 0)
                chosen = rows[cursor % len(rows)]
                _SELECTOR_STATE[state_key] = cursor+1
    if affinity and session_key:
        pool.affinity.bind(session_key, chosen.uid)
    return chosen


def preview(directory, accounts, model, key=None, realm=None, config=None, fallback_realm=None):
    decision = resolve(directory, accounts, model, key, realm, config=config)
    if not decision["realm"] and fallback_realm:
        decision["realm"] = fallback_realm
        within = {a.uid for a in accounts if a.realm == fallback_realm}
        decision["allowed_uids"] = within if decision["allowed_uids"] is None else decision["allowed_uids"] & within
    scope, tiers = decision["allowed_uids"], decision["tiers"]
    policy = decision.get("policy") or DEFAULT_POLICY
    win_days = int(policy.get("expiring_window_days") or 0)
    all_rows, tier_rows, active = [], [], None
    layers = tiers or [{"id": "default", "name": "默认层", "accounts": [a.uid for a in accounts], "weights": {}}]
    account_map = {a.uid:a for a in accounts}
    for tier in layers:
        members = []
        for uid in tier["accounts"]:
            a = account_map.get(uid)
            if a is None:
                continue
            allowed = (scope is None or uid in scope) and (not decision["realm"] or a.realm == decision["realm"])
            weight = tier.get("weights", {}).get(uid, 1)
            ready = allowed and _ready(a, model, allow_refresh=False) and (decision["strategy"] != "weighted-round-robin" or weight > 0)
            em = _expiring_meta(a, model, window_days=win_days)
            members.append({
                "uid": uid,
                "nickname": a.nickname,
                "group": getattr(a, "group", ""),
                "realm": a.realm,
                "ready": bool(ready),
                "allowed": bool(allowed),
                "weight": weight,
                "soonest_expiring_days": em["soonest_days"],
                "expiring_remain": em["expiring_remain"],
                "matched_exclusive": em["matched_exclusive"],
                "expiring_weight": em["weight"] if em["in_window"] else 0,
            })
        serving = any(m["ready"] for m in members)
        state = "active" if serving and active is None else "standby" if serving else "skipped"
        if state == "active":
            active = tier["id"]
        ready_members = [m for m in members if m["ready"]]
        if decision["strategy"] == "expiring-first":
            exp_ready = [m for m in ready_members if m["expiring_weight"] > 0]
            if exp_ready:
                total_exp = sum(m["expiring_weight"] for m in exp_ready) or 1
                for m in ready_members:
                    m["share"] = round(m["expiring_weight"] * 100.0 / total_exp, 1) if m["expiring_weight"] > 0 else 0.0
            else:
                cnt = len(ready_members) or 1
                for m in ready_members:
                    m["share"] = round(100.0 / cnt, 1)
        else:
            total_weight = sum(m["weight"] if decision["strategy"] == "weighted-round-robin" else 1 for m in ready_members)
            for i, m in enumerate(ready_members):
                m["share"] = (100.0 if i == 0 else 0.0) if decision["strategy"] == "fill-first" else (
                    (m["weight"] if decision["strategy"] == "weighted-round-robin" else 1)*100/total_weight if total_weight else 0)
        tier_rows.append({"id": tier["id"], "name": tier["name"], "state": state, "members": members})
        all_rows.extend(m for m in members if m["allowed"])
    return {"ok": True, "matched": decision["matched"], "realm": decision["realm"],
            "strategy": decision["strategy"], "policy": decision["policy"], "tiers": tier_rows,
            "active_tier": active, "eligible_accounts": all_rows,
            "blocked_reason": "没有符合账号范围且可用的账号" if active is None else "",
            "note": "预览不包含会话粘性、进行中请求及动态模型限流；实际选号继续执行这些约束。"}
