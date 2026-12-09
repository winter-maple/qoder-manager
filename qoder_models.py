# -*- coding: utf-8 -*-
"""Dynamic COSY model catalog, offline cache, model resolution and off-peak pricing.

Extracted from ``qoder_proxy.py``. All public and internal symbols remain
re-exported by ``qoder_proxy`` for full backward and monkeypatch compatibility.
"""
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.request

import qoder_accounts
import qoder_catalog
import qoder_sign


def _p():
    """Return ``qoder_proxy`` lazily to avoid top-level import cycles."""
    mod = sys.modules.get("qoder_proxy")
    if mod is None:
        import qoder_proxy as mod
    return mod


def _px(name, fallback):
    """Resolve ``name`` from ``qoder_proxy`` first so runtime patches take effect."""
    mod = sys.modules.get("qoder_proxy")
    if mod is not None and hasattr(mod, name):
        return getattr(mod, name)
    return fallback


def log(*args, **kwargs):
    return _p().log(*args, **kwargs)


def _atomic_write_text(*args, **kwargs):
    return _p()._atomic_write_text(*args, **kwargs)


def _catalog_max_output_tokens(*args, **kwargs):
    return _p()._catalog_max_output_tokens(*args, **kwargs)


def _dns_resolve_timeout(*args, **kwargs):
    return _p()._dns_resolve_timeout(*args, **kwargs)


def _is_transient_transport(*args, **kwargs):
    return _p()._is_transient_transport(*args, **kwargs)


def _note_gateway_host_failure(*args, **kwargs):
    return _p()._note_gateway_host_failure(*args, **kwargs)


def _note_gateway_host_success(*args, **kwargs):
    return _p()._note_gateway_host_success(*args, **kwargs)


def _order_gateway_hosts(*args, **kwargs):
    return _p()._order_gateway_hosts(*args, **kwargs)


def gateway_candidates(*args, **kwargs):
    return _p().gateway_candidates(*args, **kwargs)


def get_realm_config(*args, **kwargs):
    return _p().get_realm_config(*args, **kwargs)


def max_output_limit(*args, **kwargs):
    return _p().max_output_limit(*args, **kwargs)


def qoder_encode(*args, **kwargs):
    return _p().qoder_encode(*args, **kwargs)


def thinking_can_disable(*args, **kwargs):
    return _p().thinking_can_disable(*args, **kwargs)


def validate_public_http_url(*args, **kwargs):
    return _p().validate_public_http_url(*args, **kwargs)


# ---------------------------------------------------------------------------
# 模型目录（动态 COSY model/list + 静态兜底）
# ---------------------------------------------------------------------------
NON_CHAT_MODELS = {"lite"}
NON_CHAT_PREFIXES = ("codewise-", "completion-")
NON_CHAT_SUFFIXES = ("-image-alpha", "-image-alpha-edit", "-taco-completion")


def is_chat_model(mid):
    if not mid:
        return False
    if mid in NON_CHAT_MODELS:
        return False
    if mid.startswith(NON_CHAT_PREFIXES):
        return False
    if mid.endswith(NON_CHAT_SUFFIXES):
        return False
    return True


CN_UI_ORDER = [m["key"] for m in qoder_catalog.STATIC_CN_MODELS]
INTL_UI_ORDER = [m["key"] for m in qoder_catalog.STATIC_INTL_MODELS]


_LIVE_VOLATILE_FIELDS = (
    "is_free",
    "promotion",
    "original_price_factor",
    "tags",
    "is_default",
    "is_new",
    "strategies",
)
_GENERATION_SPECIFIC_FIELDS = _LIVE_VOLATILE_FIELDS + (
    "description",
    "minimal_version",
    "max_input_tokens",
    "maxInputTokens",
    "icon",
)


def merge_catalog(primary, realm=None):
    """静态目录打底（补元数据），优先按官方实时 UI 顺序输出。

    **清单与排序以 primary（动态接口或本机官方目录）为准**：桌面版此刻显示什么、
    什么顺序，这里就如实反映（如动态返回 19 条就不额外塞静态独有项，也不会把
    新增模型压到旧静态列表末尾）；primary 为空时回退静态快照全量。
    enable/strategies 等状态不做任何裁剪。
    """
    r = realm or _p().CURRENT_REALM
    merged = {}
    source_static = getattr(qoder_catalog, "STATIC_CN_MODELS" if r == "cn"
                            else "STATIC_INTL_MODELS", qoder_catalog.STATIC_MODELS)
    for item in source_static:
        mid = item.get("key") or item.get("id")
        if mid and is_chat_model(mid):
            merged[mid] = dict(item)
    primary = list(primary or [])
    primary_keys = None
    primary_order = []
    seen_primary = set()
    for mid, meta in primary:
        if not is_chat_model(mid):
            continue
        if mid not in seen_primary:
            primary_order.append(mid)
            seen_primary.add(mid)
        if meta:
            base = dict(merged.get(mid) or {})
            # 完整实时条目（带 display_name/name 且含状态或价格字段）：
            # 1) 同 key 换代（如 qmodel_latest: Qwen3.7-Max -> Qwen4-Max）时清掉旧代快照字段；
            # 2) 同代更新时清掉易过期的商业/状态字段（is_free/promotion/tags 等），
            #    避免已下线的限时免费或峰谷促销从静态快照里「幽灵继承」。
            # 仅含部分覆盖键的精简 stub（测试或补丁形态）仍沿用静态快照字段兜底。
            is_full_live = (
                bool(meta.get("display_name") or meta.get("name"))
                and any(k in meta for k in ("enable", "source", "format", "status", "price_factor"))
            )
            if is_full_live and base:
                live_dn = str(meta.get("display_name") or meta.get("name") or "").strip().lower()
                static_dn = str(base.get("display_name") or base.get("name") or "").strip().lower()
                if live_dn and static_dn and live_dn != static_dn:
                    for k in _GENERATION_SPECIFIC_FIELDS:
                        base.pop(k, None)
                else:
                    for k in _LIVE_VOLATILE_FIELDS:
                        base.pop(k, None)
            # None 值不覆盖：动态接口对部分条目返回 null（如 context_config/
            # thinking_config/description），静默 null 会把静态快照里的真实
            # 值抹掉——只用有值字段做增量覆盖。
            base.update({k: v for k, v in meta.items() if v is not None})
            merged[mid] = base
        elif mid not in merged:
            merged[mid] = {}
    if primary:
        primary_keys = set(seen_primary)
    static_order = CN_UI_ORDER if r == "cn" else INTL_UI_ORDER
    order = (
        primary_order + [m for m in static_order if m not in seen_primary]
        if primary_order
        else static_order
    )
    out = []
    seen = set()

    supplements = getattr(qoder_catalog, "CATALOG_SUPPLEMENTS", {})

    def wanted(mid):
        if not is_chat_model(mid):
            return False
        if primary_keys is not None and mid not in primary_keys:
            until = supplements.get(mid)
            if until is None or time.time() >= until:
                return False  # 静态独有、官方此刻未列出的条目不外塞
        return True

    for mid in order:
        if mid in merged and wanted(mid):
            out.append((mid, merged[mid]))
            seen.add(mid)
    for mid, meta in merged.items():
        if mid not in seen and wanted(mid):
            out.append((mid, meta))
    return out


LOCAL_CATALOG_VERSIONS = ("catalog-v7", "catalog-v6")


def local_catalog_files(home):
    """本机目录缓存文件候选：新版 v7 优先、老客户端 v6 兜底（issue #74 同款降级）。

    官方 1.1.81 起写 catalog-v7（格式与 v6 同为 QMC v1，只是场景更多）；仍存
    在只有 v6 的老安装，因此两个文件名都找，同一账号目录下 v7 优先。
    返回 [(path, uid)]，uid 是解密密钥派生用的子目录名。
    """
    out = []
    try:
        with open(os.path.join(home, "default"), encoding="utf-8") as fh:
            uid = str(json.load(fh).get("uid") or "")
    except Exception:
        # issue #74：容器 / 未装官方客户端时 ~/.qoder/.models/default 天然
        # 不存在，这是**正常降级**（最终回落到内嵌快照），不该刷 WARN。
        uid = ""
    try:
        subs = [uid] if uid and os.path.isdir(os.path.join(home, uid)) else \
            sorted(d for d in os.listdir(home) if os.path.isdir(os.path.join(home, d)))
    except Exception:
        return out
    for sub in subs:
        for fname in LOCAL_CATALOG_VERSIONS:
            path = os.path.join(home, sub, fname)
            if os.path.isfile(path):
                out.append((path, sub))
    return out


def read_local_models(realm=None):
    """读取本机官方客户端的模型目录缓存（QMC 解密），无网络也能跟官方对齐。

    路径：~/.qoder/.models/<uid>/catalog-v7（1.1.81+，v6 兜底）
    返回 [(key, meta)]；任何失败返回 []（回退静态快照）。
    """
    r = realm or _p().CURRENT_REALM
    home = os.path.join(os.path.expanduser("~"),
                        get_realm_config(r)["home_dir"], ".models")
    try:
        from qoder_sign import qmc_decrypt
        for cat, sub in _px("local_catalog_files", local_catalog_files)(home):
            try:
                with open(cat, "rb") as fh:
                    blob = fh.read().decode("ascii", "replace")
                plain = json.loads(qmc_decrypt(blob, sub).decode("utf-8"))
            except Exception:
                continue
            chat = qoder_catalog.dialogue_models(plain)
            out = []
            for m in chat:
                if not isinstance(m, dict) or not m.get("key"):
                    continue
                # 官方本地目录条目全字段原样
                row = dict(m)
                row["id"] = m["key"]
                row.setdefault("name", m.get("display_name") or m["key"])
                row.setdefault("display_name", m.get("display_name") or m["key"])
                out.append((m["key"], row))
            if out:
                log("model catalog read from local client cache: %d models (%s)"
                    % (len(out), r))
                return out
    except Exception as exc:
        log("local model catalog read skipped: %s" % exc, level="DEBUG")
    return []


_MODELS_DISK_CACHE_TTL = 7 * 24 * 3600      # 7 天（动态失败时保底，issue #58）


def _normalize_realm_name(realm, default=None):
    """Validate and normalize realm name strictly to 'cn' or 'intl'."""
    raw = str(realm or "").strip().lower()
    if raw in ("cn", "intl"):
        return raw
    return default


def _models_cache_path(realm):
    """动态模型清单的磁盘缓存路径（issue #58；严防非法 realm 路径穿越）。"""
    safe = _normalize_realm_name(realm, default="cn")
    return os.path.join(_p().ACCOUNTS_DIR, "models-cache-%s.json" % safe)


def _save_models_cache(realm, live):
    """把**动态发现**的模型清单落盘（容器重启/网络抖动后仍能看到新模型）。"""
    try:
        rows = [{"key": mid, "meta": meta} for mid, meta in live]
        blob = {"at": time.time(), "realm": realm or "cn", "models": rows}
        path = _models_cache_path(realm)
        _atomic_write_text(path, json.dumps(blob, ensure_ascii=False))
    except Exception as exc:
        log("models cache write failed: %s" % exc, level="WARN")


def _load_models_cache(realm):
    """读磁盘缓存；过期或损坏返回 []（issue #58）。"""
    try:
        path = _models_cache_path(realm)
        with open(path, encoding="utf-8") as fh:
            blob = json.load(fh)
        if time.time() - float(blob.get("at") or 0) > _MODELS_DISK_CACHE_TTL:
            return []
        out = []
        for row in blob.get("models") or []:
            mid = row.get("key")
            if mid:
                out.append((mid, row.get("meta") or {}))
        return out
    except Exception:
        return []


def _register_live_names(entries):
    """把清单条目的 display_name -> key 注册进解析器（官方改显示名窗口期）。

    动态接口 / 本机目录缓存 / 落盘缓存里 display_name 永远比冻结快照新鲜；
    注册后 resolve_upstream_key 才认得 /v1/models 正在广告的新名字
    （如 kmodel_latest 改显示名 Kimi-K3 -> Kimi-K3.1-Pro，详见
    qoder_catalog.register_live_display_names 的注释）。失败静默：清单
    拉不出来时冻结别名表仍在，行为退回改动前。
    """
    try:
        pairs = []
        for mid, meta in entries or []:
            name = str((meta or {}).get("display_name")
                       or (meta or {}).get("name") or "").strip()
            if mid:
                # A catalog key is advertised even when it has no display name.
                pairs.append((name or mid, mid))
        if pairs:
            qoder_catalog.register_live_display_names(pairs)
    except Exception:
        pass


_LIVE_NAMES_SYNC_AT = {}
_LIVE_NAMES_LOCK = threading.Lock()


def _ensure_live_names(realm=None):
    """确保动态清单的显示名已注册进解析器（每区域 300s 至多一次，失败静默）。

    聊天主链路的兜底：客户端可以不看 /v1/models 直接发模型名（配了固定模型
    的脚本/智能体），此时 fetch_models 可能一次都没跑过，解析器里没有动态
    显示名——第一次解析失败时在这里补注册。**只读离线源**（allow_network=
    False）：请求路径里出网拉 model/list 会多一次出站调用并触发 POOL.pick
    轮换账号（破坏 #86 钉死账号语义）；在线清单由启动预热线程与 /v1/models
    等常规路径负责刷新。
    """
    r = realm if realm in ("cn", "intl") else _p().CURRENT_REALM
    with _LIVE_NAMES_LOCK:
        if time.time() - _LIVE_NAMES_SYNC_AT.get(r, 0.0) < 300:
            return
        _LIVE_NAMES_SYNC_AT[r] = time.time()
    try:
        _register_live_names(_px("fetch_models", fetch_models)(realm=r, allow_network=False))
    except Exception:
        # 失败不占节流窗口：离线源只是本地文件探测，让下一条请求能立即重试，
        # 冷启动竞态（预热线程还没跑完就来了第一条请求）不会白等 300s。
        with _LIVE_NAMES_LOCK:
            _LIVE_NAMES_SYNC_AT[r] = 0.0


def resolve_model_key(model, realm=None):
    """open_upstream 用的模型名解析：冻结表优先，未命中时同步动态名再试一次。

    返回原样字符串 = 真未知（BYOK 自定义模型等，透传语义保持不变）；
    官方改了显示名的情况（快照未跟上）由第二次解析兜住。
    """
    key = qoder_catalog.resolve_upstream_key(model, realm=realm)
    if key and not qoder_catalog.is_known_upstream_key(key, realm):
        _px("_ensure_live_names", _ensure_live_names)(realm)
        key = qoder_catalog.resolve_upstream_key(model, realm=realm)
    return key


_UNKNOWN_MODEL_WARN_AT = None
_UNKNOWN_MODEL_WARN_LOCK = threading.Lock()


def unknown_model_policy():
    """Read the policy without changing custom/BYOK names by default."""
    policy = os.environ.get("QD_UNKNOWN_MODEL", "pass").strip().lower()
    if policy not in ("pass", "auto", "error"):
        raise ValueError("QD_UNKNOWN_MODEL must be pass, auto, or error")
    return policy


def resolve_request_model(model, realm=None):
    """Resolve against aliases AND the offline/live catalog before applying policy.

    No network discovery or account selection occurs here. Unknown means absent
    from current catalog knowledge, not proof that a BYOK name does not exist.
    """
    key = _px("resolve_model_key", resolve_model_key)(model, realm=realm)
    policy = unknown_model_policy()
    if qoder_catalog.is_known_upstream_key(key, realm) or key == "auto":
        return key
    if policy == "error":
        raise ValueError("unknown model %r; select an advertised model or set "
                         "QD_UNKNOWN_MODEL=pass for custom/BYOK names"
                         % str(model or "")[:96])
    # One process-wide warning per minute: bounded state and log volume even if
    # every request supplies a different name. repr bounds/escapes client data.
    global _UNKNOWN_MODEL_WARN_AT
    now = time.monotonic()
    with _UNKNOWN_MODEL_WARN_LOCK:
        _cur_warn_at = _px("_UNKNOWN_MODEL_WARN_AT", _UNKNOWN_MODEL_WARN_AT)
        warn = (_cur_warn_at is None
                or now - _cur_warn_at >= 60)
        if warn:
            _UNKNOWN_MODEL_WARN_AT = now
            _pmod = sys.modules.get("qoder_proxy")
            if _pmod is not None:
                _pmod._UNKNOWN_MODEL_WARN_AT = now
    if warn:
        log("unknown model %r: QD_UNKNOWN_MODEL=%s; upstream may select auto; "
            "resolved_model remains unknown until reported by upstream"
            % (str(model or "")[:96], policy), level="WARN", tag="model")
    return "auto" if policy == "auto" else key


def _chat_display_model(reported, ctx):
    """A generic upstream 'auto' label is not a client model ID for a pinned catalog request."""
    ctx = ctx or {}
    requested = ctx.get("requested_model")
    key = ctx.get("upstream_model_key")
    if (reported == "auto" and isinstance(requested, str) and requested
            and key and key != "auto" and qoder_catalog.is_known_upstream_key(key)):
        return requested
    return reported


def _capture_model_identity(chunk, holder=None, usage_ctx=None):
    """Record only an explicit upstream chunk model, never the requested name."""
    actual = chunk.get("model") if isinstance(chunk, dict) else None
    if not isinstance(actual, str) or not actual.strip():
        return
    if holder is not None:
        holder["resolved_model"] = actual
    if usage_ctx is not None:
        usage_ctx["resolved_model"] = actual
        # Same judgement as the client-facing label: a generic label for a pinned
        # catalog request is not a different model. The raw label stays in
        # resolved_model; the marker only stops the panel drawing an arrow.
        usage_ctx["resolved_is_generic"] = _chat_display_model(actual, usage_ctx) != actual


# 离线合并结果的短 TTL memo（MAJOR：请求路径每请求一次磁盘 IO 的节流）。
# 离线模式不写 _models_cache（会挡住在线刷新），但没有自己的 memo 时，
# 降级环境（无账号 / 上游持续失败 / 容器重启后）每条请求都会重读
# models-cache JSON 甚至重解密本机目录缓存。
_OFFLINE_MODELS_TTL = 60.0
_offline_models_cache = {}      # realm -> (at, entries)，受 _lock 保护


def _offline_models_memo_get(r):
    hit = _px("_offline_models_cache", _offline_models_cache).get(r)
    if hit and time.time() - hit[0] < _OFFLINE_MODELS_TTL:
        return hit[1]
    return None


def fetch_models(realm=None, allow_network=True):
    """合并三级来源的模型清单（[(key, meta)]，官方 UI 顺序）。

    allow_network=False 供**请求路径**（resolve_model_key 的惰性同步、
    catalog_meta_for 的元数据查询）使用：只读离线源（内存缓存 / issue #58
    落盘缓存 / 本机官方目录缓存），不出网、不碰账号池（#86），且结果有
    60s memo——磁盘 IO 每分钟至多一次。请求路径里调 read_dynamic_models
    会多一次 model/list 出站调用（打乱 failover 序列）并触发 POOL.pick。
    """
    r = _normalize_realm_name(realm, default=_p().CURRENT_REALM)
    with _p()._lock:
        c = _p()._models_cache.get(r) or {"at": 0.0, "data": None}
        if c["data"] and time.time() - c["at"] < 300:
            return c["data"]
        if not allow_network:
            memo = _offline_models_memo_get(r)
            if memo is not None:
                return memo
    # 1) 动态接口（需要账号） 2) 本机官方目录缓存 3) 内嵌静态快照
    _save_models_cache = _px("_save_models_cache", globals()["_save_models_cache"])
    _load_models_cache = _px("_load_models_cache", globals()["_load_models_cache"])
    live = []
    if allow_network:
        live = _px("read_dynamic_models", read_dynamic_models)(realm=r)
        if live:
            _save_models_cache(r, live)      # issue #58：成功的动态清单落盘
    if not live:
        # 过期的内存缓存也好过没有：display_name -> key 的映射几乎不会变旧
        # （官方改显示名的窗口期里，旧映射最多让新名字解析不到，不会解析错）
        with _p()._lock:
            live = (_p()._models_cache.get(r) or {}).get("data") or []
    if not live:
        live = _load_models_cache(r)     # 动态拿不到时先用上次成功的结果
    if not live:
        live = _px("read_local_models", read_local_models)(realm=r)
    entries = merge_catalog(live or None, realm=r)
    # 广告的名字（/v1/models 的 id）与解析器认知同源：清单一到手就注册显示名
    _register_live_names(entries)
    if allow_network:
        with _p()._lock:
            _p()._models_cache[r] = {"at": time.time(), "data": entries}
            # 在线刷新出了新数据：旧 memo 作废，离线消费者立即看到新显示名
            _px("_offline_models_cache", _offline_models_cache).pop(r, None)
    else:
        # 只进 memo（短 TTL），不写 _models_cache：把离线合并结果标成
        # 「新鲜」会挡住 /v1/models 等在线路径 300s 内的正常网络刷新。
        with _p()._lock:
            _px("_offline_models_cache", _offline_models_cache)[r] = (time.time(), entries)
    return entries


def fetch_models_merged():
    """#26 步4：两区并集，逐条附区域标注。返回 [(mid, meta, realm)]。

    同一上游 key 在两区都有的**只保留一条**（当前区优先），避免客户端看到
    重复 id；顺序为「当前区在前 + 各自清单顺序」。
    """
    out = []
    seen = set()
    cur = _p().CURRENT_REALM if _p().CURRENT_REALM in ("cn", "intl") else "cn"
    for r in (cur, "intl" if cur == "cn" else "cn"):
        for mid, meta in _px("fetch_models", fetch_models)(realm=r):
            if mid in seen:
                continue
            seen.add(mid)
            out.append((mid, meta, r))
    return out


def _realm_enabled_account_count(realm):
    """统计指定区域当前已启用且带 token 的账号数（供单号原生 UMID 护栏判定）。"""
    if not _p().POOL or not realm:
        return None
    try:
        accts = getattr(_p().POOL, "accounts", None)
        if not isinstance(accts, list):
            return None
        return sum(1 for a in accts
                   if getattr(a, "realm", "") == realm
                   and getattr(a, "enabled", True)
                   and getattr(a, "access_token", ""))
    except Exception:
        return None


def _get_cosy_session(account):
    """获取账号 COSY 会话并同步当前区域账号数（兼容单参 SESSIONS.get 测试桩）。"""
    sess = _p().SESSIONS.get(account)
    if isinstance(sess, qoder_sign.CosySession):
        sess.pool_account_count = _realm_enabled_account_count(
            getattr(account, "realm", ""))
    return sess


def read_dynamic_models(realm=None):
    """COSY 签名拉取 /algo/api/v2/model/list（chat + app-only 对话模型）。失败返回 []。

    - legacy 档位：签名与请求体均为 qoder_encode("{}")（兼容既有上游测试与基线）；
    - modern 档位（QD_COSY_CLI_PROFILE=modern）：对齐 qodercli 1.1.104，发标准空 body GET
      并以空串 "" 参与签名。

    主机按官方的候选顺序尝试（国际版 api1 → api2 → api3）：切换主机不影响
    签名（签名只覆盖 path），单个域名故障不再导致模型清单整体拉取失败。
    """
    r = realm or _p().CURRENT_REALM
    account = _p().POOL.pick(realm=r) if _p().POOL else None
    if account is None:
        return []
    modern = (qoder_sign.cosy_cli_profile() == "modern")
    sign_body = "" if modern else qoder_encode(b"{}")
    req_data = None if modern else sign_body.encode("utf-8")
    payload = None
    ordered_hosts = _order_gateway_hosts(
        gateway_candidates(r, qoder_accounts.account_realm_config(account)),
        background_probe=True)
    for host_i, host in enumerate(ordered_hosts):
        raw_url = host + _p().MODELS_PATH
        try:
            sess = _px("_get_cosy_session", _get_cosy_session)(account)
            headers = sess.headers(sign_body, raw_url, model_key="", sse=False,
                                   accept="application/json")
            _dns_t = (_p()._HOST_DNS_TIMEOUT
                      if (host_i + 1 < len(ordered_hosts) and _p()._HOST_DNS_TIMEOUT > 0.0)
                      else None)
            with _dns_resolve_timeout(_dns_t):
                url = validate_public_http_url(raw_url)
            req = urllib.request.Request(url, data=req_data,
                                         method="GET", headers=headers)
            if urllib.request.urlopen is not _p()._ORIG_URLOPEN:
                opener = urllib.request.urlopen
            elif qoder_accounts.account_realm_config(account).get("vpc_instance"):
                opener = qoder_accounts._opener_for_request().open
            else:
                opener = qoder_accounts._opener_for_request(
                    proxy_map=account.effective_proxy_map()).open
            with opener(req, timeout=15) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
            _note_gateway_host_success(host)
            break
        except Exception as exc:
            if _is_transient_transport(exc):
                _note_gateway_host_failure(host)
            log("model discovery failed on %s: %s" % (host, exc))
    if payload is None:
        return []
    chat = qoder_catalog.dialogue_models(payload)
    out = []
    for m in chat:
        if not isinstance(m, dict):
            continue
        mid = m.get("key")
        if not mid:
            continue
        # 官方原始条目**全字段原样**透传（enable/strategies/is_editable/
        # minimal_version/... 一律不裁剪），仅补 id/name 兼容键。
        row = dict(m)
        row["id"] = mid
        row.setdefault("name", m.get("display_name") or mid)
        row.setdefault("display_name", m.get("display_name") or mid)
        out.append((mid, row))
    if out:
        log("model discovery ok: %d chat models from %s" % (len(out), r))
    return out


def _parse_hhmm(value):
    """'22:00' -> 1320 分钟数；解析失败返回 None。"""
    try:
        parts = str(value).split(":")
        return int(parts[0]) * 60 + int(parts[1])
    except Exception:
        return None


def off_peak_active_now(window_start, window_end, tz=None, now=None):
    """判断当前时刻是否处于官方低谷（Off-Peak）时段。

    官方 promotion.window 为 22:00-08:00（跨午夜），文案标注 UTC+8；
    官方时区 Asia/Shanghai / Asia/Singapore 均为 UTC+8，因此按固定 +8
    计算（无 tzdata 依赖），未知时区也按官方标注的 UTC+8 兜底。
    返回 True（窗口内）/ False（窗口外）/ None（无有效窗口）。
    """
    s = _parse_hhmm(window_start)
    e = _parse_hhmm(window_end)
    if s is None or e is None:
        return None
    if now is None:
        now = time.time()
    import datetime
    offset_hours = 8
    if isinstance(tz, str):
        if tz.upper().startswith("UTC"):
            m = re.search(r"UTC([+-]\d{1,2})", tz.upper())
            if m:
                offset_hours = int(m.group(1))
        # Asia/Shanghai / Asia/Singapore -> +8（默认即 8）
    utc = datetime.datetime.fromtimestamp(now, datetime.timezone.utc)
    local = utc + datetime.timedelta(hours=offset_hours)
    cur = local.hour * 60 + local.minute
    if s == e:
        return True
    if s < e:
        return s <= cur < e
    return cur >= s or cur < e      # 跨午夜窗口（22:00-08:00）


def model_entry(mid, meta, realm=None):
    """Build a rich /v1/models entry.

    - `id` = **官方模型名 display_name**（如 `Qwen3.8-Max`）——客户端唯一需要
      填的值，与官方桌面版选择器显示一致；`upstream_key` 保留缩写 key，
      `aliases` 列出所有可接受形式（key / 「key (Name)」/ 人类别名）。
    - `description` = 官方桌面版介绍文案（dynamic-text zh.detail）。
    - `name_local` = 官方本地化名（zh.label 与 display_name 不同时，如
      Ultimate -> 极致、旧文案 Kimi-K2.7-Code）。
    - 上下文窗口来自官方 context_config；思考档位来自 thinking_config。
    - 峰谷价来自 promotion（peak -> valley + 时段窗口与官方错峰文案）。
    - `enabled=false` 时给出 `disabled_reason`（官方原文：需要升级或购买
      千问官方套餐开放）与上游 `disabled_message_key`。
    - **最大输出**：官方（catalog / 动态接口原始响应）均无此字段，因此
      仅当来源真实携带时才输出，绝不编造。
    """
    meta = meta or {}
    display_name = meta.get("name") or meta.get("display_name") or mid
    item = {
        "id": display_name,
        "object": "model",
        "created": int(time.time()),
        "owned_by": "qoder",
        "upstream_key": mid,
        "enabled": meta.get("enable", True) is not False,
    }
    item["name"] = display_name
    if realm:
        # #26 步4：该条来自哪个区域（默认单区视图也带，便于面板/客户端标注）
        item["realm"] = realm
        try:
            _span = qoder_catalog.key_realm_span(mid)
            if len(_span) == 1:
                # 只在**一个**区域存在（如仅 intl 的 Sonus）—— 面板据此打「仅国际版」角标；
                # 双区都有的不给该字段（避免把「都能用」误标成独占）。
                item["realm_exclusive"] = _span[0]
        except Exception:
            pass
    # 描述：来源自带动态/本地 description，否则取官方桌面版文案
    desc = meta.get("description") or ""
    if not desc:
        try:
            desc = qoder_catalog.official_description(mid)
        except Exception:
            desc = ""
    if desc:
        item["description"] = desc
    # 官方本地化显示名（与 display_name 不同时透出）
    try:
        local = qoder_catalog.official_local_name(mid)
    except Exception:
        local = ""
    if local and local != display_name:
        item["name_local"] = local
    # 所有可接受的填写形式
    aliases = [mid, "%s (%s)" % (mid, display_name)] if display_name != mid else [mid]
    for ak, av in qoder_catalog.MODEL_ALIASES.items():
        if av == mid and ak not in aliases:
            aliases.append(ak)
    item["aliases"] = aliases
    # 禁用态：官方原因文案（未开通千问套餐时官方桌面版所示）
    if not item["enabled"]:
        item["disabled_reason"] = getattr(
            qoder_catalog, "OFFICIAL_DISABLED_REASON",
            "需要升级或购买千问官方套餐开放")
        strategies = meta.get("strategies")
        if isinstance(strategies, list):
            for st in strategies:
                if isinstance(st, dict) and st.get("disabled_message_key"):
                    item["disabled_message_key"] = st["disabled_message_key"]
                    break
            item["strategies"] = strategies
    vision = bool(meta.get("is_vl") or meta.get("supportsImages")) \
        and not meta.get("disabledMultimodal")
    tools = bool(meta.get("supportsToolCall", True))
    thinking_cfg = meta.get("thinking_config") if isinstance(
        meta.get("thinking_config"), dict) else {}
    thinks = bool(meta.get("is_reasoning") or meta.get("supportsReasoning")
                  or isinstance(thinking_cfg.get("enabled"), dict))
    inputs = ["text"] + (["image"] if vision else [])
    item["capabilities"] = {"vision": vision, "tool_calls": tools,
                            "reasoning": thinks}
    item["supports_vision"] = vision
    item["supports_images"] = vision
    item["supports_tool_calls"] = tools
    item["supports_reasoning"] = thinks
    item["vision"] = vision
    item["multimodal"] = vision
    item["abilities"] = {"vision": vision, "functionCall": tools,
                         "function_call": tools, "reasoning": thinks}
    item["input_modalities"] = inputs
    item["output_modalities"] = ["text"]
    item["modalities"] = {"input": inputs, "output": ["text"]}
    item["architecture"] = {
        "input_modalities": inputs,
        "output_modalities": ["text"],
        "modality": "+".join(inputs) + "->text",
    }
    # ---- limits：官方 context_config 多窗口 + 默认输入上限 ----
    max_in = meta.get("maxInputTokens") or meta.get("max_input_tokens")
    ctx_cfg = meta.get("context_config") if isinstance(
        meta.get("context_config"), dict) else {}
    window_rows = []
    for label, conf in ctx_cfg.items():
        if not isinstance(conf, dict):
            continue
        tok = conf.get("token_count")
        try:
            tok_i = int(tok)
        except (TypeError, ValueError):
            tok_i = 0
        if tok_i > 0:
            window_rows.append((tok_i, str(label), bool(conf.get("is_default"))))
    window_rows.sort(key=lambda row: row[0])
    windows = [row[0] for row in window_rows]
    labels = [row[1] for row in window_rows]
    default_label = next((row[1] for row in window_rows if row[2]),
                         labels[0] if labels else "")
    # 上下文上限优先反映官方 context_config 支持的最大窗口（如 200K/400K/1M -> 1M），
    # 避免 max_input_tokens 偏旧（180000）或为空（如 Kimi-K2.8-Preview）时展示失真；
    # max_input_tokens 原样保留默认输入上限供既有调用方读取。
    ctx_candidates = list(windows)
    try:
        if max_in and int(max_in) > 0:
            ctx_candidates.append(int(max_in))
    except (TypeError, ValueError):
        pass
    if ctx_candidates:
        item["context_length"] = max(ctx_candidates)
    if max_in:
        item["max_input_tokens"] = max_in
    if windows:
        item["context_windows"] = windows
        item["context_window_labels"] = labels
        item["context_window_default"] = default_label
    # 最大输出：对齐 qodercli 1.1.107，仅对企业 BYOK 模型采信目录里的 max_output_tokens；
    # 系统模型优先走运行时实测学到的 max_output_limit（官方系统模型目录未下发时不造假）。
    max_out = _catalog_max_output_tokens(meta)
    if not max_out:
        try:
            max_out = max_output_limit(mid, realm)
        except Exception:
            max_out = None
    if max_out:
        item["max_output_tokens"] = max_out
        item["max_completion_tokens"] = max_out
    # ---- 思考档位：官方 thinking_config ----
    enabled_think = thinking_cfg.get("enabled")
    if isinstance(enabled_think, dict):
        order = ["low", "medium", "high", "xhigh", "max"]
        eff_map = enabled_think.get("efforts") or {}
        efforts = [e for e in order if e in eff_map]
        if efforts:
            item["reasoning_efforts"] = efforts
        for e in efforts:
            if isinstance(eff_map.get(e), dict) and eff_map[e].get("is_default"):
                item["reasoning_default_effort"] = e
                break
    if thinking_can_disable(meta):
        item["reasoning_can_disable"] = True
    # ---- 兼容旧 catalog 形态 ----
    effort_fixed = (meta.get("reasoning") or {}).get("effort")
    if effort_fixed:
        item["reasoning_fixed_effort"] = effort_fixed
    efforts_old = (meta.get("reasoning") or {}).get("supportedEfforts")
    if efforts_old and "reasoning_efforts" not in item:
        item["reasoning_efforts"] = efforts_old
    if (meta.get("reasoning") or {}).get("defaultEffort") \
            and "reasoning_default_effort" not in item:
        item["reasoning_default_effort"] = meta["reasoning"]["defaultEffort"]
    # ---- 计费：峰谷价（官方 promotion） ----
    price_now = meta.get("price_factor")
    promo = meta.get("promotion") if isinstance(meta.get("promotion"), dict) else {}
    if price_now is not None:
        item["price_factor"] = price_now
    peak = None
    if promo.get("before_promotion_price_factor") is not None:
        peak = promo.get("before_promotion_price_factor")
    elif meta.get("original_price_factor") is not None:
        peak = meta.get("original_price_factor")
    if peak is not None:
        item["price_factor_peak"] = peak
    # 低谷价 = 峰值 × 折扣（官方 promotion 的定义，与快照抓取时刻无关）。
    # 旧实现直接把"当前 price_factor"当成低谷价：快照若在非低谷时段抓取，
    # 报出的低谷价就会等于峰价（看板/客户端据此算错费用）。
    discount = promo.get("discount_factor")
    valley = None
    try:
        if peak is not None and discount and 0 < float(discount) <= 1:
            valley = round(float(peak) * float(discount), 4)
    except (TypeError, ValueError):
        valley = None
    if valley is None and price_now is not None:
        valley = price_now
    if valley is not None:
        item["price_factor_valley"] = valley
    # 只要官方给了 promotion 就下发峰谷元数据（不限于"此刻正在打折"）：
    # 高峰期抓取的快照里 promo.active=False，旧实现会整块跳过，客户端于是
    # 既看不到低谷窗口、也看不到峰价。active 如实透传官方值，"现在是否处于
    # 低谷"另由 off_peak_active_now（按本地时间复算）给出。
    if promo:
        badge = promo.get("badge") or {}
        desc_p = promo.get("description") or {}
        link = promo.get("link_url") or {}
        item["off_peak"] = {
            "active": bool(promo.get("active")),
            "window_start": promo.get("window_start"),
            "window_end": promo.get("window_end"),
            "timezone": promo.get("timezone"),
            "discount_factor": promo.get("discount_factor"),
            "badge": badge.get("zh") or badge.get("en") or "",
            "badge_en": badge.get("en") or "",
            "description": desc_p.get("zh") or desc_p.get("en") or "",
            "description_en": desc_p.get("en") or "",
            "link": link.get("zh") or link.get("en") or "",
        }
        item["off_peak_window"] = "%s-%s" % (promo.get("window_start"),
                                             promo.get("window_end"))
        item["promotion"] = promo
        # 当前是否正处于低谷时段（供看板做视觉高亮；前端亦会按本地时间复算）
        active = off_peak_active_now(promo.get("window_start"),
                                     promo.get("window_end"),
                                     tz=promo.get("timezone"))
        item["off_peak_active_now"] = bool(active)
    if meta.get("original_price_factor") is not None:
        item["original_price_factor"] = meta.get("original_price_factor")
    if meta.get("is_free") is not None:
        item["is_free"] = bool(meta.get("is_free"))
    if meta.get("is_new"):
        item["is_new"] = True
    if meta.get("icon"):
        item["icon"] = meta.get("icon")
    if meta.get("credits"):
        item["credits"] = meta["credits"]
    # 对齐 qodercli 1.1.109：透传模型即将下线标记（tags=["retiring"] + retire_at）
    raw_tags = meta.get("tags") if isinstance(meta.get("tags"), list) else []
    if any(str(t).strip().lower() == "retiring" for t in raw_tags):
        item["retiring"] = True
    retire_at = str(meta.get("retire_at") or "").strip()
    if retire_at:
        item["retire_at"] = retire_at
    return item
