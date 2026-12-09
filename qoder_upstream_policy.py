"""Upstream policy engine: error classification, queue/risk/host observability, retry & limits.

Extracted from qoder_proxy.py. Covers conversation identity, queue diagnostics,
gateway host health probing, friendly error mapping, envelope cooldown/retry,
learned max-output limits (#101), and per-model context overrides (#106).
All symbols remain re-exported on qoder_proxy for full backward compatibility.
"""
from collections import OrderedDict
import hashlib
import json
import os
import random
import re
import socket
import ssl
import sys
import threading
import time
import urllib.error
import urllib.parse
import uuid

import qoder_accounts
import qoder_anthropic
import qoder_catalog
import qoder_fingerprint
import qoder_http_pool
import qoder_settings
import qoder_sign
import qoder_traffic_guard
import qoder_webhooks

from qoder_models import _realm_enabled_account_count
from qoder_request_norm import catalog_meta_for as _catalog_meta_for
from qoder_stream import (
    UpstreamStreamError,
    aggregate_stream as _aggregate_stream,
)
from qoder_tool_recovery import (
    InvalidToolArguments,
    RECOVERY_STATS,
    UpstreamStatus,
    _tool_names_from_payload,
)
from qoder_usage_stats import _tail_lines as _tail_lines_orig


def _p():
    mod = sys.modules.get("qoder_proxy")
    if mod is None:
        import qoder_proxy as mod
    return mod


def _px(name, fallback):
    mod = sys.modules.get("qoder_proxy")
    if mod is not None and hasattr(mod, name):
        return getattr(mod, name)
    return fallback


def aggregate_stream(*args, **kwargs):
    fn = getattr(sys.modules.get("qoder_proxy"), "aggregate_stream", _aggregate_stream)
    return fn(*args, **kwargs)


def _tail_lines(*args, **kwargs):
    fn = getattr(sys.modules.get("qoder_proxy"), "_tail_lines", _tail_lines_orig)
    return fn(*args, **kwargs)


def catalog_meta_for(*args, **kwargs):
    fn = getattr(sys.modules.get("qoder_proxy"), "catalog_meta_for", _catalog_meta_for)
    return fn(*args, **kwargs)


def log(*args, **kwargs):
    return _p().log(*args, **kwargs)

def open_upstream(*args, **kwargs):
    return _p().open_upstream(*args, **kwargs)

def detect_model_realm(*args, **kwargs):
    return _p().detect_model_realm(*args, **kwargs)

def exclusive_realm(*args, **kwargs):
    return _p().exclusive_realm(*args, **kwargs)

def validate_public_http_url(*args, **kwargs):
    return _p().validate_public_http_url(*args, **kwargs)

def _atomic_write_text(*args, **kwargs):
    return _p()._atomic_write_text(*args, **kwargs)

def _dns_resolve_timeout(*args, **kwargs):
    return _p()._dns_resolve_timeout(*args, **kwargs)

def _invalidate_dns_public_cache(*args, **kwargs):
    return _p()._invalidate_dns_public_cache(*args, **kwargs)

def _traffic_guard_mode(*args, **kwargs):
    return _p()._traffic_guard_mode(*args, **kwargs)


#   strict  （默认）= fail-closed：流式响应以 response.failed / error 帧收尾，
#                     让客户端知道这一轮没有完成（correctness 优先）。
#   lenient        = 遇到 InvalidToolArguments 时**按正常结束收尾**（保留已产生的
#                     正文），用于上游爱吐协议残片的模型（实测 Qwen3.8-Flash），
#                     避免 Codex 这类客户端在收到 failed 后直接静默结束对话。
TOOL_ECHO_MODE = (os.environ.get("QD_TOOL_ECHO_MODE") or "strict").strip().lower()
if TOOL_ECHO_MODE not in ("strict", "lenient"):
    TOOL_ECHO_MODE = "strict"


# ---------------------------------------------------------------------------
# Qoder 数据面：上游打开与 SSE 信封解包
# ---------------------------------------------------------------------------
class RateLimited(Exception):
    """Upstream throttled this request (429 / 频控)。"""

    def __init__(self, http_error=None, detail="", wait=60):
        self.http_error = http_error
        self.detail = detail or ""
        self.wait = max(1, int(wait or 60))
        super(RateLimited, self).__init__(
            "upstream rate limit: %s" % (self.detail[:200] or "429"))


# 账号级错误短冷却的“等待续上”上限：单账号池在传输/瞬时故障后只有
# 3s（多账号 15s）冷却，此时**等待**比报 429 更正确——429 只留给真正的
# 上游频控（model_cooldowns，由上游 HTTP 429 设置）。
ERROR_COOLDOWN_WAIT_MAX = 10.0


def _realm_ready_total(realm, model=None):
    """本区域当前可轮换的就绪账号数 —— **唯一口径**（#29 的成因就是两处口径分叉）。

    冷却函数曾用 len(POOL.accounts)（全局），open_upstream 用 count_ready(realm)。
    双区池（1 cn + 1 intl）下前者是 2、后者是 1，于是「本区域唯一账号」被当成
    多号池，single_account 判定反了 -> 冷却不再压到 3s。两处都必须走这里。
    """
    if not _p().POOL or not realm:
        # 无池、或调用方给不出 realm（例如仅实现部分接口的测试桩对象）-> 保守 1
        # （= 单号池语义：冷却压短）。绝不因为「判不出区域」而误判成多号池。
        return 1
    try:
        return max(1, _p().POOL.count_ready(realm, model=model))
    except Exception:
        return 1


def _short_error_cooldown_wait(realm, model, exclude=None, allowed_uids=None):
    """账号级短冷却（含**预算内**的模型级频控窗）的最短剩余秒数；不适用返回 0。

    两条冷却来源**一起收集、取最小值**（#29 起）：
      · cooldown_until：账号级错误/传输冷却（原有语义）；
      · model_cooldowns[model]：**仅当剩余 <= ERROR_COOLDOWN_WAIT_MAX(10s)** 时纳入；
        超出预算的长频控仍交回 429 路径（客户端退避），不在这里吞掉。
    为什么不再短路：旧实现「遇到任一 model_cooldowns > now 就 return 0」，会让
    「号 A 长频控」连带把「号 B 只有 3s 可自愈」一起放弃（#29 的次生坑）。
    本函数**只决定等不等、不写任何冷却字段**，退避写者语义不变。
    已登记的语义变化：真 429 窗口 <=10s 时会被「等待 + 重试」，客户端收到
    延迟后的成功而不是 429（>10s 的行为不变）。
    - exclude（本请求已试过的账号）**不算**：等它冷却好了也不会再被本请求使用。
    """
    if not _p().POOL:
        return 0.0
    exclude = exclude or set()
    now = time.time()
    waits = []
    for a in _p().POOL.accounts:
        if a.realm != realm or not a.enabled or not a.access_token:
            continue
        if a.uid in exclude or (allowed_uids is not None and a.uid not in allowed_uids):
            continue
        m_remain = a.model_cooldowns.get(model, 0.0) - now
        if m_remain > 0:
            if m_remain <= ERROR_COOLDOWN_WAIT_MAX:
                waits.append(m_remain)      # 预算内的频控窗：值得等它过去
            continue                        # 超预算：跳过该号（别的号仍可纳入）
        remain = a.cooldown_until - now
        if 0 < remain <= ERROR_COOLDOWN_WAIT_MAX:
            waits.append(remain)
    return min(waits) if waits else 0.0


def retry_after_seconds(model, realm):
    """上游频控的最短等待（仅 model_cooldowns——429 的正当语义）。"""
    if not _p().POOL:
        return 60
    now = time.time()
    waits = [a.model_cooldowns.get(model, 0.0) - now
             for a in _p().POOL.accounts
             if a.realm == realm and a.enabled and a.access_token]
    active = [w for w in waits if w > 0]
    return int(min(active)) if active else 60


def realm_model_throttled(realm, model):
    """True 仅当该区域账号全部被**上游频控**（model_cooldowns）挡住。

    账号级错误冷却（cooldown_until）不算频控——否则传输故障后客户端会连续
    收到误导性的 `429 usage exceeds frequency limit`。
    """
    if not _p().POOL:
        return (False, 0)
    existing = [a for a in _p().POOL.accounts
                if a.realm == realm and a.enabled and a.access_token]
    if not existing:
        return (False, 0)
    now = time.time()
    waits = [a.model_cooldowns.get(model, 0.0) - now for a in existing]
    if waits and all(w > 0 for w in waits):
        return (True, max(1, int(min(waits))))
    return (False, 0)


# ---------------------------------------------------------------------------
# 上游会话身份（issue #128）
# ---------------------------------------------------------------------------
# 官方客户端在一次对话里全程复用同一个 business.id / session_id，因此 Qoder 用量
# 面板把整段对话算成**一条**；网关此前每个 HTTP 请求都新造 uuid —— 一个 Codex
# 回合里有几十次工具步进，就被上游记成几十条「<1min 的对话」，日上限（code 110）
# 很快被刷爆。
#
# 策略：同一客户端会话复用同一身份与 begin_at。
#   1) 客户端显式给了会话键（X-Conversation-Id / session_id / metadata…）就用它；
#   2) 没给时退化为「首条 user 消息 + 系统提示 + 模型」的摘要 —— Codex 全量回放
#      历史，首条消息在一次对话里恒定，因此同一对话能稳定命中；
#   3) 两者都拿不到 -> 保持旧行为（每次新造），绝不把无关请求并成一条。
# 可用 QD_CONVERSATION_SHARE=0 整体关闭（回到 v1.7.14 行为）。
CONVERSATION_SHARE = (os.environ.get("QD_CONVERSATION_SHARE") or "1").strip() \
    not in ("0", "false", "False", "no")
_CONV_TTL_SECS = float(os.environ.get("QD_CONVERSATION_TTL") or 6 * 3600)
_CONV_MAX_ENTRIES = 4096
_CONVERSATIONS = OrderedDict()      # key -> {"id","begin_at","at"}
_CONV_LOCK = threading.Lock()


def _conversation_key_from_history(payload):
    """会话判据：**最后一条 user 消息** + 系统提示 + 模型（issue #128 后续）。

    为什么不是首条：Codex 全量回放历史，若用首条，整个窗口（可能几小时）永远是
    同一个 id —— 用量面板里就成了一条超长对话，看不出「这次对话花了多久」。
    用最后一条 user 消息：同一次对话内（工具步进时）它不变，用户下一次提问才变，
    正好等于「一次对话 = 一次用户提问 + 后续工具步进」。
    """
    if not isinstance(payload, dict):
        return ""
    msgs = payload.get("messages")
    if not isinstance(msgs, list):
        return ""
    last_user = ""
    system = ""
    for m in msgs:
        if not isinstance(m, dict):
            continue
        role = str(m.get("role") or "")
        content = m.get("content")
        if isinstance(content, list):
            content = " ".join(str((p or {}).get("text") or "")
                                for p in content if isinstance(p, dict))
        text = str(content or "")
        if role == "system" and not system:
            system = text[:200]
        elif role == "user":
            last_user = text[:400]        # 一直覆盖到最后一条
    if not last_user:
        return ""
    raw = "\x00".join([str(payload.get("model") or ""), system, last_user])
    return "turn:" + hashlib.sha1(raw.encode("utf-8")).hexdigest()


def _conversation_window_key(payload, client_session_key=None):
    """窗口级会话键（整段对话恒定）：显式键优先，否则用「system + 首条 user + 模型」。

    issue #136：上游的 prompt 缓存是**按 session_id** 命中的，所以会话窗口内
    必须复用同一个 session_id；而用量归组要按「一次提问」（#128 后续）。
    两者解耦：窗口键喂 session_id，提问键喂 business.id / chat_record_id。
    """
    key = str(client_session_key or "").strip()
    if key:
        return key
    if not isinstance(payload, dict):
        return ""
    msgs = payload.get("messages")
    if not isinstance(msgs, list):
        return ""
    system = ""
    first_user = ""
    for m in msgs:
        if not isinstance(m, dict):
            continue
        role = str(m.get("role") or "")
        content = m.get("content")
        if isinstance(content, list):
            content = " ".join(str((p or {}).get("text") or "")
                                for p in content if isinstance(p, dict))
        text = str(content or "")
        if role == "system" and not system:
            system = text[:200]
        elif role == "user" and not first_user:
            first_user = text[:400]
        if system and first_user:
            break
    if not first_user:
        return ""
    # 只用「模型 + 首条 user 消息」：system 里常带**每轮都会变**的运行时上下文
    # （cwd / git 状态 / 当前时间），把它算进键会让窗口键每轮都变 → session_id
    # 每轮都换 → 上游 prompt 缓存永远打不中（issue #136 的第二层原因）。
    raw = "\x00".join([str(payload.get("model") or ""), first_user])
    return "win:" + hashlib.sha1(raw.encode("utf-8")).hexdigest()


def conversation_identity(payload, client_session_key=None):
    """本请求的上游会话身份（issue #128 / #136）。

    返回 {"id", "window_id", "begin_at"} 或 None：
      · id        —— **按一次提问**（用法归组：business.id / chat_record_id）
      · window_id —— **按整段对话**（喂 session_id，保证上游 prompt 缓存命中）
      · begin_at  —— 本次提问的起点（用量面板据此显示单次对话时长）

    #136 的根因就是这两者被合成一个：v1.7.17 把 id 改成「一次提问一个」，
    session_id 跟着变，于是每次新提问上游缓存都从 0 开始（面板上就是
    98% ↔ 0% 来回跳）。现在窗口内 session_id 恒定，提问边界只影响归组。
    """
    if not _px("CONVERSATION_SHARE", CONVERSATION_SHARE):
        return None
    window_key = _conversation_window_key(payload, client_session_key)
    key = str(client_session_key or "").strip()
    if key:
        # issue #128 后续：用量按「一次提问」归组（用户下次提问才换 id）。
        _turn = _conversation_key_from_history(payload)
        if _turn:
            key = key + "|" + _turn
    else:
        key = _conversation_key_from_history(payload)
    if not key:
        return None
    now = time.time()
    with _CONV_LOCK:
        entry = _CONVERSATIONS.get(key)
        if entry is not None and now - entry["at"] <= _CONV_TTL_SECS:
            entry["at"] = now
            _CONVERSATIONS.move_to_end(key)
            return {"id": entry["id"], "begin_at": entry["begin_at"],
                    "window_id": entry.get("window_id") or entry["id"]}
        entry = {"id": str(uuid.uuid4()), "begin_at": int(now * 1000),
                 "window_id": window_key or "", "at": now}
        _CONVERSATIONS[key] = entry
        _CONVERSATIONS.move_to_end(key)
        while len(_CONVERSATIONS) > _CONV_MAX_ENTRIES:
            _CONVERSATIONS.popitem(last=False)
        return {"id": entry["id"], "begin_at": entry["begin_at"],
                "window_id": entry.get("window_id") or entry["id"]}



def extract_session_key(headers, payload):
    key = (
        headers.get("X-Conversation-Id") or
        headers.get("Conversation-Id") or
        headers.get("X-Session-Id") or
        headers.get("Session-Id") or
        payload.get("conversation_id") or
        payload.get("session_id") or
        (payload.get("metadata") or {}).get("conversation_id")
    )
    if key:
        return str(key).strip()
    return None


# 上游瞬时故障（与客户端参数无关，值得同账号快速重试）
TRANSIENT_HTTP_CODES = (418, 500, 502, 503, 504)
TRANSIENT_MAX_RETRIES = 2          # 同账号额外重试次数（1s、2s 退避）

# issue #38：上游「排队」（403 + isQueued/10605 + retryAfterSeconds）时，
# 网关**等队列放行后重试**，而不是把排队 JSON 当错误交给客户端——客户端会把
# 它当成请求被拒（直接结束本轮）。三档都是可调的，默认值保守：
#   单轮最长等 QUEUE_WAIT_MAX_SECS；整次请求总预算 QUEUE_WAIT_BUDGET_SECS；
#   最多等 QUEUE_MAX_ROUNDS 轮。超出预算仍按原错误返回（fail-open 语义不变）。
# issue #57 后续（逆向官方客户端）：官方排队是**独立轮询协议**，总等待默认 60 分钟
# （QODER_MODEL_QUEUE_MAX_WAIT_MS=3600000），每轮 sleep retryAfterSeconds。
# 网关是同步 HTTP，不能真等 60 分钟；这里给分钟级预算（默认 10 分钟 / 6 轮），
# 仍可用 QD_QUEUE_* 覆盖。
QUEUE_MAX_ROUNDS = int(os.environ.get("QD_QUEUE_MAX_ROUNDS") or 3)
QUEUE_WAIT_MAX_SECS = int(os.environ.get("QD_QUEUE_WAIT_MAX_SECS") or 180)
QUEUE_WAIT_BUDGET_SECS = int(os.environ.get("QD_QUEUE_WAIT_BUDGET_SECS") or 600)
QUEUE_WAIT_JITTER_SECS = float(os.environ.get("QD_QUEUE_WAIT_JITTER") or 2.0)

# issue #87：排队「可见」还是「快速失败」——
#   visible（默认）：流式请求**先发响应头**，排队期间持续发心跳 + 排队提示帧，
#                    客户端能看到「上游排队中（已等待 Ns）」；超预算发中文错误帧；
#   fast          ：不等，立即 503 + Retry-After + 中文原因（客户端自己重试）；
#   wait          ：旧行为（在 open_upstream 内静默 sleep，客户端零字节——就是
#                    「卡住」的来源，保留仅为兼容）。
QUEUE_MODE = (os.environ.get("QD_QUEUE_WAIT_MODE") or "visible").strip().lower()
if QUEUE_MODE not in ("visible", "fast", "wait"):
    QUEUE_MODE = "visible"


# #158: response-scoped observations, never a provider-risk verdict. Raw error
# text, account IDs, endpoints and model names are not retained in the snapshot.
_QUEUE_OBSERVATIONS = OrderedDict()
_QUEUE_OBSERVATION_LOCK = threading.Lock()
_QUEUE_OBSERVATION_TTL = 86400
_QUEUE_OBSERVATION_GAP = 900
_QUEUE_OBSERVATION_LIMIT = 256


def queue_fields(detail):
    """Read bounded nested JSON (some providers encode message as JSON text)."""
    pending = [detail]
    found = {}
    for _ in range(16):
        if not pending:
            break
        value = pending.pop(0)
        if isinstance(value, str):
            if len(value) > 8192:
                continue
            try:
                value = json.loads(value)
            except (TypeError, ValueError, RecursionError):
                continue
            if isinstance(value, str):
                pending.append(value)
                continue
        if not isinstance(value, dict):
            continue
        for key in ("code", "isQueued", "queueType", "queueCount",
                    "retryAfterSeconds", "serviceAvailable"):
            if key in value:
                found[key] = value[key]
        for key in ("body", "message", "error", "data"):
            if isinstance(value.get(key), (dict, str)):
                pending.append(value[key])
    if str(found.get("code")) != "10605" and found.get("isQueued") is not True:
        return None
    kind = found.get("queueType")
    kind = kind if isinstance(kind, str) and re.fullmatch(r"p[0-9]", kind) else "unknown"
    result = {"queue_type": kind, "service_available": None,
              "retry_after": None, "queue_count": None, "reason": "unknown"}
    if type(found.get("serviceAvailable")) is bool:
        result["service_available"] = found["serviceAvailable"]
    for key, source in (("retry_after", "retryAfterSeconds"), ("queue_count", "queueCount")):
        value = found.get(source)
        if type(value) is int and 0 <= value <= 86400:
            result[key] = value
    return result


def _queue_observation_prune(now):
    for key, value in list(_QUEUE_OBSERVATIONS.items()):
        if now - value["last"] > _QUEUE_OBSERVATION_TTL:
            del _QUEUE_OBSERVATIONS[key]


def note_queue_observation(scope, detail=None, success=False):
    if not isinstance(scope, str) or not scope:
        return
    fields = queue_fields(detail) if not success else None
    if not fields and not success:
        return
    now = time.monotonic()
    with _QUEUE_OBSERVATION_LOCK:
        _queue_observation_prune(now)
        if success:
            _QUEUE_OBSERVATIONS.pop(scope, None)
            _p()._ADAPTIVE_THROTTLE.note_success()
            return
        _p()._ADAPTIVE_THROTTLE.note_queue()
        item = _QUEUE_OBSERVATIONS.get(scope)
        if item is None or now - item["last"] > _QUEUE_OBSERVATION_GAP:
            item = {"first": now, "count": 0}
        item.update(last=now, count=item["count"] + 1, fields=fields)
        _QUEUE_OBSERVATIONS[scope] = item
        _QUEUE_OBSERVATIONS.move_to_end(scope)
        while len(_QUEUE_OBSERVATIONS) > _QUEUE_OBSERVATION_LIMIT:
            _QUEUE_OBSERVATIONS.popitem(last=False)


def queue_observation_snapshot():
    now = time.monotonic()
    with _QUEUE_OBSERVATION_LOCK:
        _queue_observation_prune(now)
        items = list(_QUEUE_OBSERVATIONS.values())
        active = [v for v in items if now - v["last"] <= _QUEUE_OBSERVATION_GAP]
        persistent = [v for v in active if v["count"] >= 3 and v["last"] - v["first"] >= 900]
        types = {}
        for item in active:
            kind = item["fields"]["queue_type"]
            types[kind] = types.get(kind, 0) + 1
        return {"reason": "unknown", "persistent": bool(persistent),
                "active_scopes": len(active), "persistent_scopes": len(persistent),
                "observations": sum(v["count"] for v in active), "queue_types": types,
                "max_observed_span_seconds": int(max((v["last"] - v["first"] for v in active), default=0)),
                "retention_seconds": _QUEUE_OBSERVATION_TTL,
                "process_only": True, "max_gap_seconds": _QUEUE_OBSERVATION_GAP,
                "scope_limit": _QUEUE_OBSERVATION_LIMIT,
                "hint": "持续排队不等于已确认风控；p4 与 serviceAvailable 不能单独证明原因，需官方客户端对照或上游确认。"}


def _queue_scope(account, model, endpoint=None):
    if endpoint is None:
        endpoint = qoder_accounts.account_realm_config(account).get("gateway", "")
    value = (str(getattr(account, "uid", "")), str(endpoint), str(model))
    return hashlib.sha256(json.dumps(value).encode()).hexdigest()


def queue_mode():
    """当前排队策略（visible / fast / wait）。"""
    return _px("QUEUE_MODE", QUEUE_MODE)


QUEUE_MSG_WAIT_ZH = "上游模型排队中（10605 / RESOURCE_LIMIT）：已等待 %d 秒，仍在队列中"
def _is_empty_upstream(holder):
    """True only when aggregate_stream saw no upstream chunk at all (issue #178).

    Such a stream must not be reported as a successful completion with no
    content. Only an explicit zero count counts; anything else (older callers,
    missing key) keeps the previous behaviour.
    """
    return isinstance(holder, dict) and holder.get("chunks_seen") == 0


def _peek_or_none(iterator):
    """First item of an iterator, or None when it yields nothing.

    The caller keeps consuming the same iterator afterwards, so an upstream
    error raised while reading the first item surfaces exactly where it did
    before (issue #178).
    """
    try:
        return next(iterator)
    except StopIteration:
        return None


def _prepend(first, rest):
    yield first
    for item in rest:
        yield item


EMPTY_UPSTREAM_STREAM_MESSAGE = (
    "上游没有返回任何内容（空流），本轮未完成。请稍后重试；若持续出现，"
    "请核对账号额度、模型与网关运行日志中的上游错误。")

QUEUE_MSG_FAIL_ZH = ("上游模型排队超时（已等待 %d 秒，上限 %d 秒）：请稍后重试，"
                     "请按建议退避；持续排队原因未确认，不应无限重试或据此判定账号正常/风控。")


def visible_queue_acquire(seed_exc, reopen, emit, budget_secs=None, started=None):
    """visible 模式（issue #87）：在**已建立的流**里等待排队并持续报告进度。

    - emit("queue", info)   ：每轮发一次排队状态（客户端可见「已等待 Ns」）
    - emit("timeout", info) ：超出预算，info 里有中文原因
    - emit("error", info)   ：排队后重试遇到其它错误
    返回 reopen() 的结果；超预算或失败返回 None（调用方负责收尾）。
    """
    _queue_wait_seconds = _px("_queue_wait_seconds", globals()["_queue_wait_seconds"])
    budget = int(_px("QUEUE_WAIT_BUDGET_SECS", QUEUE_WAIT_BUDGET_SECS) if budget_secs is None else budget_secs)
    start = (time.time() - float(getattr(seed_exc, "waited", 0) or 0)
             if started is None else started)
    exc = seed_exc
    while True:
        waited = int(max(0, time.time() - start))
        emit("queue", {"queued": True, "waited_seconds": waited,
                       "wait_seconds": int(exc.retry_after),
                       "budget_seconds": budget,
                       "message": QUEUE_MSG_WAIT_ZH % waited})
        if time.time() + exc.retry_after > start + budget:
            emit("timeout", {"waited_seconds": waited, "budget_seconds": budget,
                             "code": "upstream_queued",
                             "message": QUEUE_MSG_FAIL_ZH % (waited, budget)})
            return None
        time.sleep(min(int(exc.retry_after), 60) + 1
                   + random.uniform(0, _px("QUEUE_WAIT_JITTER_SECS", QUEUE_WAIT_JITTER_SECS)))
        try:
            return reopen()
        except UpstreamQueued as exc2:
            exc = exc2
        except Exception as exc3:
            emit("error", {"message": "排队等待后重试失败：%s" % str(exc3)[:160],
                           "code": "upstream_queued_retry_failed"})
            return None


class UpstreamQueued(UpstreamStatus):
    """上游 10605 排队（issue #87）。

    携带 retryAfterSeconds，供 fast（立即返回 503）与 visible（流内等待）使用；
    继承 UpstreamStatus 以保证既有 except 分支不会把它当未知错误。
    """

    def __init__(self, retry_after, detail="", waited=0):
        retry_after = int(retry_after or 0)
        # 503 而不是 403：排队是「暂时不可用」，客户端应当重试而不是放弃
        super(UpstreamQueued, self).__init__(503, detail or "10605 queued")
        self.retry_after = max(1, retry_after)
        self.detail = detail or ""
        self.waited = int(waited)



_QUALITY_LOCK = threading.Lock()
_QUALITY_CACHE = {"at": 0.0, "data": None}


def quality_snapshot(limit=500, ttl=30.0):
    """面板质量指标（issue #87）：TTFT p50/p90、输出速度、排队率、回读命中。

    数据来自 usage/usage.jsonl 尾部（通过 _tail_lines O(tail) 读取，避免全文件
    readlines() 爆内存），30 秒缓存，避免面板轮询把 JSON 解析做满。
    """
    now = time.time()
    with _QUALITY_LOCK:
        if _QUALITY_CACHE["data"] and now - _QUALITY_CACHE["at"] < ttl:
            return _QUALITY_CACHE["data"]
    ttfts, tps = [], []
    rows = 0
    try:
        tail = _tail_lines(_p().USAGE_LOG, limit)
        for line in tail:
            try:
                r = json.loads(line)
            except Exception:
                continue
            if not r.get("account"):
                continue          # 测试夹具 / 无账号行不计入
            rows += 1
            if isinstance(r.get("ttft_ms"), (int, float)):
                ttfts.append(float(r["ttft_ms"]))
            if r.get("completion_tokens") and r.get("gen_ms"):
                tps.append(float(r["completion_tokens"])
                           / max(0.001, float(r["gen_ms"]) / 1000.0))
    except Exception:
        pass

    def _pct(values, p):
        if not values:
            return None
        values = sorted(values)
        return round(values[min(len(values) - 1, int(len(values) * p))], 1)

    with _RISK_LOCK:
        q_total = int(RISK_STATS.get("queue") or 0)
        rec_leak = int(RECOVERY_STATS.get("leak") or 0)
        rec_dsml = int(RECOVERY_STATS.get("dsml") or 0)
    data = {
        "requests": rows,
        "ttft_p50_ms": _pct(ttfts, 0.5),
        "ttft_p90_ms": _pct(ttfts, 0.9),
        "tps_p50": round(tps and sorted(tps)[len(tps) // 2], 1) if tps else None,
        "queue_total": q_total,
        "queue_rate": (round(q_total / rows, 4) if rows else None),
        "recovery": {"leak": rec_leak, "dsml": rec_dsml},
        "queue_mode": queue_mode(),
    }
    with _QUALITY_LOCK:
        _QUALITY_CACHE.update({"at": now, "data": data})
    return data


# issue #64：风控/排队/额度预警信号计数（只读观测，供 /health 与面板排查）。
RISK_STATS = {"queue": 0, "rate": 0, "rejected": 0, "version_gate": 0,
              "quota": 0, "last": None}
# issue #87：回读命中计数（面板「回读命中率」用）——leak=文本复述、dsml=原生标记

_RISK_LOCK = threading.Lock()


def note_risk(kind, detail="", account=None):
    """记一次风控/排队信号（queue/rate/rejected/version_gate）。"""
    try:
        with _RISK_LOCK:
            if kind in RISK_STATS:
                RISK_STATS[kind] = int(RISK_STATS[kind]) + 1
            RISK_STATS["last"] = {
                "kind": kind,
                "at": time.strftime("%m-%d %H:%M:%S"),
                "detail": str(detail or "")[:120],
            }
    except Exception:
        pass
    if kind in ("rejected", "rate", "version_gate", "quota", "queue"):
        try:
            _sev = "error" if kind in ("rejected", "version_gate") else "warning"
            acct_uid = ""
            acct_label = ""
            if account is not None:
                if isinstance(account, str):
                    acct_uid = account.strip()
                    acct_label = acct_uid[:8]
                else:
                    acct_uid = str(getattr(account, "uid", "") or "").strip()
                    nick = str(getattr(account, "nickname", "") or "").strip()
                    acct_label = ("%s (%s)" % (nick, acct_uid[:8])) if (nick and acct_uid) else (nick or acct_uid[:8])
            subj = ("risk:%s:%s" % (kind, acct_uid)) if acct_uid else ("risk:%s" % kind)
            det = {"kind": kind, "detail": str(detail or "")[:160]}
            if acct_label:
                det["account"] = acct_label
            qoder_webhooks.emit(
                _p().ACCOUNTS_DIR,
                "account_risk",
                "触发上游风控/限流信号 (%s)" % kind,
                str(detail or "检测到上游异常信号")[:300],
                subject=subj,
                severity=_sev,
                details=det,
            )
        except Exception:
            pass


def risk_snapshot():
    """给 /health 用的快照（不阻塞、不含凭证）。"""
    with _RISK_LOCK:
        return {k: (dict(v) if isinstance(v, dict) else v)
                for k, v in RISK_STATS.items()}


def _queue_wait_seconds(detail):
    """从上游 403/排队响应体里解析「等多久」；不是排队信号则返回 0。

    形如：{"code":"10605","message":"...","isQueued":true,
           "retryAfterSeconds":30}
    """
    d = detail or ""
    low = d.lower()
    if "10605" not in d and "isqueued" not in low and "queue" not in low:
        return 0
    m = re.search(r'retryAfterSeconds\D+(\d+)', d)
    if not m:
        return 30                       # 排队但没给时长：按 30s 保守处理
    try:
        return max(1, int(m.group(1)))
    except Exception:
        return 30
CHECKIN_MIN_GAP = 1.0              # 签到防风控：账号之间的最小间隔（秒）
_CLIENT_FAULT_MARKERS = (
    "invalid_parameter_error",     # 如 Range of max_tokens 校验失败
    "invalid_request_error",
    "authentication_error",
    "permission_error",
    '"Range of ',
    # 上游内容安全审核：确定性拒绝，重试无效（本轮日志实证
    # InternalError.Algo.DataInspectionFailed: Input text data may contain
    # inappropriate content.）
    "DataInspectionFailed",
    "inappropriate content",
    "input text data may contain",
    "ContentFilter",
    "SensitiveContent",
)

# 内容审核类错误（用户输入侧问题，需专门的中文解释）
_CONTENT_POLICY_MARKERS = (
    "DataInspectionFailed",
    "inappropriate content",
    "input text data may contain",
    "ContentFilter",
    "SensitiveContent",
)

# 请求自身的确定性错误（issue #59 跟进）：换号也是同一个请求体，结果不会变。
# 刻意不含 authentication_error / permission_error——那两类可能是账号级问题
# （凭证失效/无权限），换号有意义，仍走冷却轮换。
_REQUEST_FAULT_MARKERS = ("invalid_parameter_error", "invalid_request_error",
                          '"Range of ') + _CONTENT_POLICY_MARKERS

# 上下文/输入长度超限类确定性错误（对齐 qodercli 1.1.107 prompt_too_long 识别表）：
# 同一超长输入重试或换号结果不变，必须立即透传给客户端以便下游触发压缩/截断，
# 避免无意义重试或把健康账号池误冷却。刻意排除宽泛的 "exceeds the limit" / "token limit"
# 以免与额度/频控文案混淆。
_CONTEXT_LIMIT_MARKERS = (
    "context_length_exceeded",
    "context_window_exceeded",
    "model_context_window_exceeded",
    "input exceeds the context window",
    "input exceeds the model's context limit",
    "maximum context length",
    "prompt is too long",
    "prompt exceeds max length",
    "input is too long",
    "too many tokens",
    "range of input length should be",
    "request payload size exceeds",
    "content too large",
)

# 对齐 qodercli 1.1.109：业务码 140-149 / MODEL_PAID_CONFIRM_REQUIRED 表示需要
# 客户端确认扣减 Credits（并在重试请求附带 Cosy-Paid-Confirmed: true）；
# 80411 为输入超长、80412 为附件（图片/文档）过多，均属确定性请求错误。
_PAID_CONFIRM_CODE_RE = re.compile(r'"code"\s*:\s*"?14[0-9](?:"|(?=[,}\s]|$))')
_CODE_80411_RE = re.compile(r'"code"\s*:\s*"?80411(?:"|(?=[,}\s]|$))')
_CODE_80412_RE = re.compile(r'"code"\s*:\s*"?80412(?:"|(?=[,}\s]|$))')


def _is_paid_confirm_required(detail):
    """判断上游错误是否为付费确认门控（qodercli 1.1.109: code 140-149 / MODEL_PAID_CONFIRM_REQUIRED）。"""
    s = str(detail or "").replace("\\", "")
    if not s:
        return False
    if "MODEL_PAID_CONFIRM_REQUIRED" in s:
        return True
    return bool(_PAID_CONFIRM_CODE_RE.search(s))


def auto_confirm_paid_enabled():
    """收到 140-149 / MODEL_PAID_CONFIRM_REQUIRED 时是否自动带 Cosy-Paid-Confirmed: true 重试一次。

    无头反代场景下 OpenAI/Anthropic 客户端无法响应交互式确认提示，故默认开启；
    设 QD_COSY_AUTO_CONFIRM_PAID=0/off/false 可关闭并直接返回友好错误。
    """
    raw = str(os.environ.get("QD_COSY_AUTO_CONFIRM_PAID", "1") or "").strip().lower()
    return raw not in ("0", "off", "false", "no", "disable", "disabled")


def _is_context_limit_fault(code, detail):
    """判断上游 4xx 错误是否为确定性的上下文/输入长度超限（对齐 qodercli 1.1.107/1.1.109）。"""
    code_i = _to_int_status(code)
    if code_i in (401, 403, 429) or code_i < 400 or code_i >= 500:
        return False
    raw = str(detail or "").replace("\\", "")
    low = raw.lower()
    if not low:
        return False
    if _CODE_80411_RE.search(raw):
        return True
    return any(m in low for m in _CONTEXT_LIMIT_MARKERS)


def _is_attachment_limit_fault(code, detail):
    """判断上游 4xx 错误是否为附件（图片/文档）数量超限（对齐 qodercli 1.1.109 80412）。"""
    code_i = _to_int_status(code)
    if code_i in (401, 403, 429) or code_i < 400 or code_i >= 500:
        return False
    raw = str(detail or "").replace("\\", "")
    low = raw.lower()
    if not low:
        return False
    return bool(_CODE_80412_RE.search(raw) or "too many images or documents" in low)


def _is_upstream_model_rejection(code, detail):
    """Recognize the explicit provider model-resolution error, not arbitrary text."""
    if _to_int_status(code) not in (400, 404):
        return False
    if isinstance(detail, str):
        try:
            detail = json.loads(detail)
        except ValueError:
            return False
    if not isinstance(detail, dict):
        return False
    error = detail.get("error", detail)
    if not isinstance(error, dict):
        return False
    return ("provider_error" in (error.get("code"), error.get("type"))
            and str(error.get("message") or "").strip().casefold() == "cannot find model")


_MODEL_REJECTION_DETAIL = '{"code":"provider_error","message":"Cannot find model"}'


def _is_request_fault(code, detail):
    """请求自身的确定性错误（413 出站超限/参数非法/上下文超限/附件过多/内容审核）：换号不改变结果。"""
    return (code == 413 or _is_upstream_model_rejection(code, detail)
            or _is_context_limit_fault(code, detail)
            or _is_attachment_limit_fault(code, detail)
            or any(m in (detail or "") for m in _REQUEST_FAULT_MARKERS))


def _is_image_conversion_timeout(detail):
    """Provider image conversion timeout, distinct from worker first-token timeout."""
    text = str(detail or "").lower()
    return bool(re.search(r"image[ _-]+conversion[ _-]+(?:timeout|timed[ _-]+out)", text))


def _is_first_token_timeout(detail):
    """上游「首字超时」类 504（issue：#137 现场 DSH 每轮卡 4-5 分钟后失败）。

    这类错误的特征是上游 worker 迟迟不产出首 token；**同账号立刻重试几乎必然
    再超时**，只会把客户端拖到 idle timeout。应当直接换账号（换 worker）而不是
    原地退避重试。
    """
    text = str(detail or "").lower()
    return ("first token timeout" in text or "first_token_timeout" in text
            or "upstream timeout" in text)


def _is_transient_upstream(code, detail):
    """判断一次上游 HTTP 错误是否属于瞬时故障（可重试）。

    - 客户端参数/权限类错误（invalid_parameter_error 等）→ 永不重试
    - 418（上游把自己的 provider 故障包装成 418+provider_error）与 5xx → 瞬时
    - 其余 4xx 带 provider_error（"Error in upstream response"）→ 瞬时
    """
    detail = detail or ""
    if code in (401, 403, 429):
        return False        # 凭证/频控各自有专门处理路径，不属瞬时重试类
    if (_is_upstream_model_rejection(code, detail)
            or _is_context_limit_fault(code, detail)
            or any(m in detail for m in _CLIENT_FAULT_MARKERS)):
        return False
    if code in TRANSIENT_HTTP_CODES or code >= 500:
        return True
    if 400 <= code < 500 and "provider_error" in detail:
        return True
    return False


def _is_transient_transport(exc):
    """传输层瞬时故障（对 qoder.sh 的 TLS/连接/DNS 抖动很常见）：可同账号重试与换域。

    覆盖 SSL EOF/重置、连接重置/中止、超时、瞬时 DNS 解析失败（含
    validate_public_http_url 包装的 ValueError(cannot resolve URL host)），
    以及 URLError 包装的上述原因（含按字符串描述判断的情形）。
    """
    if isinstance(exc, urllib.error.URLError):
        return _is_transient_transport(getattr(exc, "reason", None))
    if isinstance(exc, ValueError):
        if isinstance(getattr(exc, "__cause__", None), socket.gaierror):
            return True
        if str(exc).lower().startswith("cannot resolve url host "):
            return True
        return False
    if isinstance(exc, (ssl.SSLError, ConnectionResetError,
                        ConnectionAbortedError, TimeoutError,
                        ConnectionError, OSError)):
        return True
    if isinstance(exc, str):
        low = exc.lower()
        return any(k in low for k in ("ssl", "eof", "reset", "timed out",
                                      "broken pipe", "connection",
                                      "getaddrinfo", "temporary failure in name resolution"))
    return False


# 跨请求的候选推理主机短期降权（避免主选域持续 DNS 超时/连接失败时周期性重吃 11s 超时）：
# 某候选域触发传输层/DNS 故障后按连续失败次数指数退避降权到候选队尾（默认 90s 起步，上限 1800s）；
# 冷却到期且存在健康备用域时，在后台异步探测恢复而不阻塞用户请求热路径；
# 所有候选均在冷却时按最早到期顺序兜底，绝不永久拉黑任何官方域。
_HOST_DEMOTE_LOCK = threading.Lock()
_HOST_DEMOTE_UNTIL = {}            # origin -> monotonic expiry ts
_HOST_DEMOTE_STREAK = {}           # origin -> consecutive failure count
_HOST_PROBE_INFLIGHT = set()       # origins currently undergoing async recovery probe
_HOST_DEMOTE_GEN = 0               # incremented on _reset_gateway_host_health()
try:
    _HOST_DEMOTE_TTL = max(0.0, float(os.environ.get("QD_HOST_DEMOTE_TTL") or 90.0))
except (TypeError, ValueError):
    _HOST_DEMOTE_TTL = 90.0
try:
    _HOST_DEMOTE_MAX_TTL = max(
        _HOST_DEMOTE_TTL,
        float(os.environ.get("QD_HOST_DEMOTE_MAX_TTL") or 1800.0))
except (TypeError, ValueError):
    _HOST_DEMOTE_MAX_TTL = max(_HOST_DEMOTE_TTL, 1800.0)
_HOST_DEMOTE_MAX = 64


def _note_gateway_host_failure_locked(origin, ttl=None, now=None):
    """在持有 _HOST_DEMOTE_LOCK 的前提下登记故障并计算指数退避冷却截止时间。"""
    base = _px("_HOST_DEMOTE_TTL", _HOST_DEMOTE_TTL) if ttl is None else max(0.0, float(ttl))
    if base <= 0.0:
        return 0.0
    ts = time.monotonic() if now is None else float(now)
    prev_exp = _HOST_DEMOTE_UNTIL.get(origin, 0.0)
    streak = _HOST_DEMOTE_STREAK.get(origin, 0)
    # 同一故障窗口内的并发失败不重复翻倍；仅在首次或冷却到期后的新失败周期递增退避。
    if prev_exp <= ts or streak <= 0:
        streak += 1
        _HOST_DEMOTE_STREAK[origin] = streak
    if ttl is not None:
        dur = base
    else:
        max_ttl = max(base, _px("_HOST_DEMOTE_MAX_TTL", _HOST_DEMOTE_MAX_TTL))
        dur = min(max_ttl, base * (2 ** min(streak - 1, 10)))
    new_exp = ts + dur
    if ttl is None and prev_exp > new_exp:
        new_exp = prev_exp
    _HOST_DEMOTE_UNTIL[origin] = new_exp
    if len(_HOST_DEMOTE_UNTIL) > _HOST_DEMOTE_MAX:
        expired = [k for k, exp in _HOST_DEMOTE_UNTIL.items() if exp <= ts]
        for k in expired:
            _HOST_DEMOTE_UNTIL.pop(k, None)
            _HOST_DEMOTE_STREAK.pop(k, None)
        while len(_HOST_DEMOTE_UNTIL) > _HOST_DEMOTE_MAX:
            oldest = min(_HOST_DEMOTE_UNTIL.items(), key=lambda kv: kv[1])[0]
            _HOST_DEMOTE_UNTIL.pop(oldest, None)
            _HOST_DEMOTE_STREAK.pop(oldest, None)
    return dur


def _note_gateway_host_failure(host_origin, ttl=None, now=None):
    """记录候选推理主机瞬时传输/DNS 失败，按连续失败次数指数退避降权到候选队尾。"""
    origin = str(host_origin or "").strip().rstrip("/")
    if not origin:
        return
    _invalidate_dns_public_cache(origin)
    with _HOST_DEMOTE_LOCK:
        _note_gateway_host_failure_locked(origin, ttl=ttl, now=now)


def _note_gateway_host_success(host_origin):
    """候选主机成功响应后立即解除其短期降权并清零连续失败计数。"""
    origin = str(host_origin or "").strip().rstrip("/")
    if not origin:
        return
    with _HOST_DEMOTE_LOCK:
        _HOST_DEMOTE_UNTIL.pop(origin, None)
        _HOST_DEMOTE_STREAK.pop(origin, None)
        _HOST_PROBE_INFLIGHT.discard(origin)


def _reset_gateway_host_health():
    """清空候选主机降权表（供测试隔离使用）。"""
    global _HOST_DEMOTE_GEN
    with _HOST_DEMOTE_LOCK:
        _HOST_DEMOTE_GEN += 1
        _HOST_DEMOTE_UNTIL.clear()
        _HOST_DEMOTE_STREAK.clear()
        _HOST_PROBE_INFLIGHT.clear()


def _probe_gateway_tcp(origin, timeout=2.0):
    """Verify bounded TCP reachability to a gateway host origin after DNS validation."""
    parsed = urllib.parse.urlsplit(str(origin or ""))
    host = (parsed.hostname or "").strip().strip("[]")
    if not host:
        return
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    sock = socket.create_connection((host, port), timeout=max(0.2, min(float(timeout or 2.0), 5.0)))
    try:
        sock.close()
    except Exception:
        pass


def _start_gateway_host_probe(origin, gen):
    """后台异步探测冷却到期的候选主机连通性（DNS + 直连 TCP），避免在热路径阻塞恢复探测。"""
    def _run():
        ok = False
        err = None
        try:
            probe_timeout = _p()._HOST_DNS_TIMEOUT if _p()._HOST_DNS_TIMEOUT > 0.0 else None
            with _dns_resolve_timeout(probe_timeout):
                validate_public_http_url(origin + _p().CHAT_PATH)
            if (validate_public_http_url is _p()._ORIG_VALIDATE_PUBLIC_URL
                    and not qoder_accounts.effective_global_proxy_map()):
                _probe_gateway_tcp(origin, timeout=probe_timeout or 2.0)
            ok = True
        except Exception as exc:
            err = exc
        extended_dur = 0.0
        with _HOST_DEMOTE_LOCK:
            if _HOST_DEMOTE_GEN != gen:
                return
            still_inflight = origin in _HOST_PROBE_INFLIGHT
            _HOST_PROBE_INFLIGHT.discard(origin)
            if not still_inflight:
                return
            if ok:
                # DNS 已恢复：解除降权等待，保留 streak 直到真实请求成功再清零
                _HOST_DEMOTE_UNTIL.pop(origin, None)
                return
            extended_dur = _note_gateway_host_failure_locked(origin)
        _invalidate_dns_public_cache(origin)
        if err is not None:
            log("background gateway probe still failing on %s: %s (demoted %.0fs)"
                % (origin, str(err)[:120], extended_dur), level="WARN", tag="chat")

    try:
        threading.Thread(target=_run, name="qd-host-probe", daemon=True).start()
    except Exception:
        with _HOST_DEMOTE_LOCK:
            if _HOST_DEMOTE_GEN == gen:
                _HOST_PROBE_INFLIGHT.discard(origin)
                _HOST_DEMOTE_UNTIL.pop(origin, None)


def _order_gateway_hosts(hosts, now=None, background_probe=False):
    """在保留原有优先顺序的前提下，把处于短期降权期的主机排到队尾。

    当 background_probe=True 且仍有健康备用主机时，冷却刚到期的主机不会阻塞当前用户请求，
    而是留在队尾并触发一次去重后台探测：探测通过后下一请求自动恢复，仍失败则静默延长退避。
    """
    seq = list(hosts or ())
    if len(seq) <= 1 or _px("_HOST_DEMOTE_TTL", _HOST_DEMOTE_TTL) <= 0.0:
        return seq
    ts = time.monotonic() if now is None else float(now)
    healthy = []
    demoted = []
    expired_candidates = []
    to_spawn = []
    with _HOST_DEMOTE_LOCK:
        gen = _HOST_DEMOTE_GEN
        for idx, h in enumerate(seq):
            key = str(h or "").strip().rstrip("/")
            exp = _HOST_DEMOTE_UNTIL.get(key, 0.0)
            if exp > ts:
                demoted.append((exp, idx, h))
            elif key in _HOST_PROBE_INFLIGHT:
                demoted.append((ts, idx, h))
            elif exp > 0.0:
                if background_probe:
                    expired_candidates.append((exp, idx, key, h))
                else:
                    _HOST_DEMOTE_UNTIL.pop(key, None)
                    healthy.append((idx, h))
            else:
                healthy.append((idx, h))
        if expired_candidates:
            if healthy:
                for exp, idx, key, h in expired_candidates:
                    demoted.append((exp, idx, h))
                    if key not in _HOST_PROBE_INFLIGHT:
                        _HOST_PROBE_INFLIGHT.add(key)
                        to_spawn.append(key)
            else:
                for _exp, idx, key, h in expired_candidates:
                    _HOST_DEMOTE_UNTIL.pop(key, None)
                    healthy.append((idx, h))
                healthy.sort(key=lambda item: item[0])
    for key in to_spawn:
        _start_gateway_host_probe(key, gen)
    ordered_healthy = [h for _, h in healthy]
    if not demoted:
        return ordered_healthy
    # 多个候选都处于降权期时，优先尝试最早到期（最久未失败）的那个
    demoted.sort(key=lambda item: (item[0], item[1]))
    return ordered_healthy + [h for _, _, h in demoted]


# issue #64：容器运行时的自检项。COSY 签名带时间戳，容器时钟漂移会直接 401，
# 这是「容器里莫名失效」的常见原因之一，必须在启动时看得见。
_CLOCK_SKEW_LOCK = threading.Lock()
_CLOCK_SKEW = {"seconds": None, "checked_at": 0.0}


def _measure_clock_skew(timeout=4.0):
    """用上游 Date 头测时钟漂移（无鉴权、只发 HEAD，结果缓存 10 分钟）。"""
    now = time.time()
    with _CLOCK_SKEW_LOCK:
        if _CLOCK_SKEW["seconds"] is not None and now - _CLOCK_SKEW["checked_at"] < 600:
            return _CLOCK_SKEW["seconds"]
    # 走 qoder_accounts 的代理感知 opener（#27：代理只认环境变量，且每请求现建），
    # 不在这里直连——否则容器里设了 HTTPS_PROXY 也测不准、还破坏出站基线。
    try:
        skew = qoder_accounts.upstream_clock_skew(timeout=timeout)
        if skew is None:
            return None
        with _CLOCK_SKEW_LOCK:
            _CLOCK_SKEW.update({"seconds": skew, "checked_at": now})
        return skew
    except Exception:
        return None


def _passthrough_params_enabled():
    """是否将 temperature/top_p/top_k/stop 透传进上游 parameters（QD_PASSTHROUGH_PARAMS=1 开启）。"""
    raw = str(os.environ.get("QD_PASSTHROUGH_PARAMS") or "").strip().lower()
    return raw in ("1", "on", "true", "yes", "enable", "enabled")


def load_persisted_outbound_proxy():
    """从 accounts/settings.json 加载全局出站代理并热生效（清空旧连接池）。"""
    try:
        cfg = qoder_settings.outbound_proxy(_p().ACCOUNTS_DIR)
    except Exception:
        cfg = {"mode": "env", "url": ""}
    applied = qoder_accounts.set_global_proxy_config(cfg.get("mode", "env"), cfg.get("url", ""))
    try:
        qoder_http_pool.clear()
    except Exception:
        pass
    return applied


def env_report():
    """容器/部署环境自检（给启动日志与 /health 用，不含凭证）。"""
    try:
        writable = os.access(_p().ACCOUNTS_DIR, os.W_OK)
    except Exception:
        writable = False
    ident = os.path.join(_p().ACCOUNTS_DIR, "machine_identity.json")
    _active_realm = _p().CURRENT_REALM
    if _p().POOL and getattr(_p().POOL, "accounts", None):
        _realms = {getattr(a, "realm", "") for a in _p().POOL.accounts
                   if getattr(a, "enabled", True) and getattr(a, "access_token", "")}
        if len(_realms) == 1:
            _active_realm = next(iter(_realms)) or _active_realm
    _umid_st = qoder_sign.native_umid_status(
        _active_realm, pool_account_count=_realm_enabled_account_count(_active_realm))
    _proxy_map = qoder_accounts.effective_global_proxy_map()
    _proxy_cfg = qoder_accounts.get_global_proxy_config()
    return {
        "container": _in_container(),
        "proxy": bool(_proxy_map),
        "proxy_mode": _proxy_cfg.get("mode") or "env",
        "accounts_writable": bool(writable),
        "identity_cached": os.path.exists(ident),
        "clock_skew_s": _CLOCK_SKEW["seconds"],
        "traffic_guard": _traffic_guard_mode() or "auto",
        "adaptive_throttle": qoder_traffic_guard.adaptive_throttle_enabled(
            _traffic_guard_mode()),
        "cosy_version": qoder_sign.COSY_VERSION,
        "cosy_version_source": getattr(qoder_sign, "COSY_VERSION_SOURCE", "default"),
        "cosy_cli_profile": qoder_sign.cosy_cli_profile(),
        "cosy_user_agent": qoder_sign.resolve_cosy_user_agent(),
        "cosy_region_header": qoder_sign.region_header_enabled(),
        "cosy_native_umid": _umid_st["mode"],
        "cosy_native_umid_active": _umid_st["active"],
        "cosy_native_umid_source": _umid_st["source"],
        "cosy_auto_confirm_paid": auto_confirm_paid_enabled(),
        "passthrough_params": _passthrough_params_enabled(),
        "intl_gateway": (qoder_accounts.REALM_CONFIGS.get("intl") or {}).get("gateway", ""),
        "machine_salt_active": bool(qoder_fingerprint.get_install_salt()),
        "accounts_encrypted": qoder_accounts.encrypt_accounts_enabled(),
    }


def _in_container():
    """是否跑在容器里（issue #57 的风控告警用，判定保守）。"""
    try:
        if os.path.exists("/.dockerenv"):
            return True
        with open("/proc/1/cgroup", encoding="utf-8", errors="ignore") as fh:
            blob = fh.read()
        return ("docker" in blob) or ("containerd" in blob) \
            or ("kubepods" in blob)
    except Exception:
        return False


def _friendly_net_error(exc, target=""):
    """把 urlopen/连接类异常翻成可操作的中文（issue #52）。

    报告者点「测试」只看到 `<urlopen error [WinError 10061] 由于目标计算机积极拒绝
    无法连接。>`——这是**本机连不上某个地址**，不是上游业务错误。最常见三种原因：
    ① 服务没起/端口不对；② 环境变量代理指向一个已经关掉的本地代理（#27 只认 env）；
    ③ 域名/端口写错。这里把它们直接写进错误里。
    """
    s = str(exc or "")
    low = s.lower()
    tgt = target or "目标地址"
    if ("10061" in s or "connection refused" in low
            or "actively refused" in low or "积极拒绝" in s):
        return ("连接被拒绝（WinError 10061）：%s 没有在监听。请检查 ①服务是否已启动、"
                "端口是否一致 ②环境变量 HTTP_PROXY/HTTPS_PROXY/ALL_PROXY 指向的"
                "代理是否还在运行（网关只认环境变量，不读系统代理）③地址/域名是否"
                "写错。原始错误：%s" % (tgt, s[:180]))
    if "10060" in s or "timed out" in low or "超时" in s:
        return ("连接超时：%s 不可达（网络/代理/防火墙）。原始错误：%s"
                % (tgt, s[:180]))
    if "10054" in s or "reset" in low or "远程主机强迫关闭" in s:
        return ("连接被重置：%s 主动断开（常见于代理拦截或 TLS 握手被打断）。"
                "原始错误：%s" % (tgt, s[:180]))
    return s[:300]


# issue #137：排队 / 额度这类「不是凭证问题」的错误，上游详情里带着信封层的
# "code":"403"。不少客户端只看错误文字归类——DSH 的 pi-ai 适配层第一条规则就是
# /\b(?:401|403)\b/ -> AUTH，于是界面显示成「API 密钥无效」。这里把详情里独立的
# 401/403 改写成 HTTP_401/HTTP_403（\b 两侧都是单词字符，不再命中），并在文末
# 附一句客户端分类器认得的英文原因：排队 -> rate limit，额度 -> quota exhausted /
# usage limit reached。
_AUTH_LIKE_CODE_RE = re.compile(r"(?<![0-9A-Za-z_])(401|403)(?![0-9A-Za-z_])")
_QUEUED_CLIENT_HINT = " [rate limit: upstream model queue is full (10605), retry later]"
_QUOTA_CLIENT_HINT = (" [usage limit reached: upstream quota or plan access rejected (112); "
                      "this does not establish that the displayed balance is zero]")
_DAILY_CLIENT_HINT = (" [usage limit reached: upstream daily request count "
                      "exceeded (110), retry after local midnight]")
# 这些错误类型对客户端一律不用 401/403 状态码（改 429，与 OpenAI insufficient_quota 一致）
_NON_AUTH_ERROR_TYPES = frozenset({"upstream_queued", "quota_exhausted",
                                   "quota_daily_limit"})


def tool_echo_mode():
    """工具协议残片的收尾策略（issue #135）：strict | lenient。

    优先级：环境变量 QD_TOOL_ECHO_MODE（显式覆盖）> 面板设置 > strict。
    面板改了就生效，不必重启（每次请求现读）。
    """
    env = (os.environ.get("QD_TOOL_ECHO_MODE") or "").strip().lower()
    if env in ("strict", "lenient"):
        return env
    try:
        val = str(qoder_settings.tool_echo_mode(_p().ACCOUNTS_DIR) or "").strip().lower()
    except Exception:
        val = ""
    return val if val in ("strict", "lenient") else _px("TOOL_ECHO_MODE", TOOL_ECHO_MODE)


def anthropic_thinking_mode(key_entry=None, payload=None):
    """Anthropic 入口 thinking block 输出策略（issue #146）：empty | off。

    优先级：1) 每 Key 覆盖  2) 面板全局设置  3) 环境变量 QD_ANTHROPIC_THINKING
    4) 请求显式要求思考 -> empty  5) off。

    第 4 条是「请求驱动」：客户端带了 thinking:enabled/adaptive 或
    output_config.effort 时，按它的意图输出空签名 thinking block；显式
    off（Key/面板/环境变量）仍然优先，便于强制关闭。
    """
    if isinstance(key_entry, dict):
        key_mode = str(key_entry.get("anthropic_thinking") or "").strip().lower()
        if key_mode in ("empty", "off"):
            return key_mode
    try:
        panel_mode = str(qoder_settings.anthropic_thinking(_p().ACCOUNTS_DIR) or "").strip().lower()
    except Exception:
        panel_mode = ""
    if panel_mode in ("empty", "off"):
        return panel_mode
    env_mode = (os.environ.get("QD_ANTHROPIC_THINKING") or "").strip().lower()
    if env_mode in ("empty", "off"):
        return env_mode
    if payload is not None and qoder_anthropic.wants_thinking(payload):
        return "empty"
    return "off"


def _neutralize_auth_codes(text):
    """把文字里独立出现的 401/403 改写成 HTTP_401/HTTP_403（issue #137）。"""
    return _AUTH_LIKE_CODE_RE.sub(r"HTTP_\1", str(text or ""))


def _client_error_status(code, err_type):
    """发给客户端的状态码：非凭证类错误不用 401/403（issue #137）。"""
    try:
        c = int(code)
    except Exception:
        return code
    if err_type in _NON_AUTH_ERROR_TYPES and c in (401, 403):
        return 429
    return c


def friendly_upstream_error(code, detail):
    """把上游错误转成对客户端可读的消息；瞬时故障给出重试指引。

    返回 (message, err_type)。
    """
    detail = (detail or "").strip()
    try:
        code_i = int(code)
    except Exception:
        code_i = 502
    _safe = _neutralize_auth_codes(detail)
    if _is_upstream_model_rejection(code_i, detail):
        return ("上游拒绝解析本次请求的模型（Cannot find model）。网关没有自动重试或轮换账号；"
                "请核对 /v1/models 中的模型 ID、实际出口和客户端请求配置。"
                "本错误本身不能证明模型下线或特定输入触发了上游规则。",
                "upstream_model_rejected")
    if _is_image_conversion_timeout(detail):
        return ("上游图片转换超时 (HTTP %s)：图片转换服务在时限内未完成。"
                "这不是 Key 失效；网关保留图片，限制自动重试且不冷却/轮换账号。"
                "可稍后重试；若重复出现，请分批发送图片或检查原图格式。"
                "上游详情：%s" % (code_i, _safe[:400] or "(无详情)"),
                "upstream_image_conversion_timeout")
    if "upstream stream read failed" in detail or "upstream stream idle timeout" in detail:
        return ("上游流读取失败，本轮未完成；网关未自动重放已建立的请求。",
                "upstream_stream_error")
    # 对齐 qodercli 1.1.109：模型需要付费确认（140-149 / MODEL_PAID_CONFIRM_REQUIRED）
    if _is_paid_confirm_required(detail):
        return ("当前模型需要确认使用 Credits 继续扣费（140-149 / MODEL_PAID_CONFIRM_REQUIRED）；"
                "若关闭了自动确认（QD_COSY_AUTO_CONFIRM_PAID=0），请开启自动确认或切换其他模型。"
                "上游详情：%s" % (_safe[:200] or "(无详情)"),
                "paid_confirm_required")
    # issue #87：排队（fast 模式在这里统一给出中文原因，所有入口共用）
    if ("10605" in detail or "isQueued" in detail
            or "RESOURCE_LIMIT" in detail) and _to_int_status(code) in (403, 503):
        return ("上游模型排队中（10605 / RESOURCE_LIMIT）：请稍后重试，"
                "请按建议退避；持续排队原因未确认，不能仅凭队列号排除账号或出口因素。"
                "上游详情：%s" % (_safe[:160] or "(无详情)")
                + _QUEUED_CLIENT_HINT, "upstream_queued")
    # issue #108：额度耗尽也走 403，但重试无效——让客户端看懂该充值/换号
    _quota_kind = _quota_cooldown(detail)[0]
    if _quota_kind == "exhausted":
        return ("上游拒绝本次模型额度/套餐权限（112）：这不等于账号总余额为零。"
                "请核对实际出口账号、当前模型可用额度与套餐权限；不要只看两区合计余额。"
                "上游详情：%s" % (_safe[:160] or "(无详情)")
                + _QUOTA_CLIENT_HINT, "quota_exhausted")
    # issue #137：每日次数上限（110）此前落到兜底分支，原样显示成 upstream 403
    if _quota_kind == "daily":
        return ("上游账号今日请求次数已达上限（110）：本地 0 点后恢复，"
                "或启用其它账号。这不是你的 Key 问题。上游详情：%s"
                % (_safe[:160] or "(无详情)") + _DAILY_CLIENT_HINT,
                "quota_daily_limit")
    # issue #64：版本过低是硬门控（官方客户端会自己升级，网关只能提示）
    if "430" in str(code):
        return ("客户端/网关版本过低（430）：上游要求升级后才能继续。"
                "请升级到最新版；这不是账号或网络问题。", "version_too_low")
    # issue #59：出站体积超限（本地拦下，没发出去）
    if "payload too large" in detail:
        return ("请求体过大（超过上游 30MB 限制）：网关已在本地拦下、未发送。"
                "请减少图片数量/尺寸（或改用更小的图）后重试。详情：%s"
                % detail[:160], "payload_too_large")
    # issue #38/#51：上游排队 / 资源不足（10605 RESOURCE_LIMIT）
    if "10605" in detail or "isQueued" in detail or "RESOURCE_LIMIT" in detail:
        return ("上游排队中（10605 / RESOURCE_LIMIT）：已按 retryAfterSeconds 等待并重试，"
                "仍未放行；持续排队原因未确认，不能仅凭队列号判定容量或风控。"
                "上游详情：%s" % (_safe[:200] or "(无详情)")
                + _QUEUED_CLIENT_HINT, "upstream_queued")
    if "pricingUrl" in detail:
        return ("上游返回套餐购买/权限入口，但未明确报告余额耗尽。请核对本次模型和出口账号的套餐权限。"
                "上游详情：%s" % _safe[:200], "upstream_plan_rejected")
    if "missing_tool_name" in detail or "missing_tool_call" in detail:
        return ("上游工具调用缺少名称或实际调用，已阻止伪装为正常结束；请重试该轮。", "upstream_incomplete_tool_call")
    if "reasoning_only" in detail or "empty_tool_turn" in detail:
        return ("上游只返回思考或空响应，没有正文及可执行工具调用；本轮未完成，未把思考改成正文。", "upstream_empty_response")
    if "truncated_arguments" in detail:
        return ("上游工具参数被截断或不是合法 JSON；本轮未完整结束，请重试，不会重复已发送的输出。", "upstream_incomplete_tool_call")
    # 0) issue #37：工具参数非法（确定性、可重试但不是账号问题）
    if "invalid JSON arguments" in detail:
        return ("上游生成的工具调用参数不是合法 JSON，本轮**未执行任何工具**；"
                "网关已按协议返回失败，请重试该轮。上游详情：%s"
                % (detail[:200] or "(无详情)"),
                "invalid_tool_arguments")
    # 1) 上游内容安全审核（确定性拒绝，先于瞬时判断——重试无效）
    if any(m in detail for m in _CONTENT_POLICY_MARKERS):
        return ("上游内容安全审核未通过 (DataInspectionFailed)：输入可能含不当内容，"
                "属确定性拒绝、重试无效。请检查/缩短输入（系统提示词、超长历史、"
                "工具定义或粘贴的代码/文本）后重试。上游详情：%s"
                % detail[:300],
                "content_policy_rejected")
    # 1b) 上游上下文/输入长度超限（对齐 qodercli 1.1.107/1.1.109 prompt_too_long / 80411：确定性拒绝）
    if _is_context_limit_fault(code_i, detail):
        return ("输入超过模型上下文窗口限制 (HTTP %s)：请缩短输入、压缩历史或切换更大上下文窗口后重试。"
                "这不是账号或 Key 故障；网关未自动重试或冷却账号。上游详情：%s"
                % (code_i, _safe[:300] or "(无详情)"),
                "context_length_exceeded")
    # 1c) 上游附件数量超限（对齐 qodercli 1.1.109 80412：确定性拒绝）
    if _is_attachment_limit_fault(code_i, detail):
        return ("单次请求携带的图片或文档附件过多 (HTTP %s / 80412)：请减少附件数量后重试。"
                "这不是账号或 Key 故障；网关未自动重试或冷却账号。上游详情：%s"
                % (code_i, _safe[:300] or "(无详情)"),
                "too_many_attachments")
    if _is_first_token_timeout(detail):
        return ("上游首字/推理超时 (HTTP %s)：本次未拿到可用响应；不代表 Key 或额度失效。"
                "网关不再针对该超时重复请求同一账号。上游详情：%s" % (code_i, _safe[:200]),
                "upstream_transient_error")
    if _is_transient_upstream(code_i, detail) or (
            "provider_error" in detail and "invalid_" not in detail):
        return ("上游瞬时故障 (HTTP %s)：网关已对同账号自动重试仍失败，"
                "请稍后重试。上游详情：%s"
                % (code_i, detail[:300] or "(无详情)"),
                "upstream_transient_error")
    return ("upstream %s: %s" % (code_i, detail)), "upstream_error"


def _to_int_status(status):
    """信封 statusCodeValue 可能是 int 或 str，统一成 int（失败回 502）。"""
    try:
        return int(status)
    except Exception:
        return 502


# issue #108：上游对「额度耗尽」/「每日计费上限」也回 403，与「凭证被拒」同码不同因：
# 重试和 60s 冷却都不会变好，账号还会被反复挑中（每次白等 60-105s）。
_QUOTA_112_COOLDOWN = 1800


def _quota_cooldown(detail):
    """额度类 403 的 (病因, 冷却秒数)；不是额度问题返回 ('', 0)。

    112 额度耗尽 -> 30 分钟；110 每日次数上限 -> 到本地 0 点（封顶 6h，免得时区乱跳）。
    detail 可能被套在字符串里（转义形态 \\"code\\":\\"112\\"），先去掉反斜杠再匹配。
    """
    s = str(detail or "").replace("\\", "")
    if re.search(r'"code"\s*:\s*"?112\b', s):
        return "exhausted", _QUOTA_112_COOLDOWN
    if "Billing daily count exceeded" in s or re.search(r'"code"\s*:\s*"?110\b', s):
        now = time.time()
        midnight = time.mktime(time.localtime(now)[:3] + (0, 0, 0, 0, 0, -1)) + 86400
        # +1：向上取整到整秒，免得日志把 0 点显示成 23:59
        return "daily", int(max(60, min(6 * 3600, midnight - now))) + 1
    return "", 0


def _note_quota_cooldown(account, status, detail, where, model=None):
    """额度类 403：按病因冷却账号并打日志；返回 True 表示已处理（调用方应轮换）。

    issue #108：配额不是凭证失效，所以不改 enabled、也不喂降权。冷却**刻意不传**
    single_account——note_error 会把它压成 3s，单号池里 bug 会原样保留。
    """
    kind, cd = _quota_cooldown(detail)
    if not kind or not account or not hasattr(account, "note_error"):
        return False
    model_scoped = False
    if kind == "exhausted" and model:
        credits = getattr(account, "credits", None)
        try:
            positive = qoder_accounts.shared_unlimited(credits) or float(qoder_accounts.effective_remain(credits) or 0) > 0
        except (TypeError, ValueError, AttributeError):
            positive = False
        model_scoped = bool(positive)
    actual = float(account.note_error(
        "%s HTTP %s quota %s realm=%s model=%s: %s" % (where, status, kind,
            getattr(account, "realm", ""), model or "?", str(detail)[:80]),
        cooldown=300 if model_scoped else cd,
        **({"model": model} if model_scoped else {})) or 0)
    note_risk("rejected", detail, account=account)
    if kind == "exhausted":
        what = ("quota/plan rejected (112), positive balance snapshot - model cooling 5min"
                if model_scoped else "quota/plan rejected (112) - cooling 30min")
    else:
        what = "daily count limit (110) - cooling until %s" % time.strftime(
            "%m-%d %H:%M", time.localtime(time.time() + actual))
    log("account %s %s (%.0fs), rotating" % (account.uid[:8], what, actual),
        level="WARN", tag="chat")
    return True


def _handle_envelope_account_cooldown(account, exc, model=None, session_key=None):
    """信封层非 200（如 403 队列满/Token被拒、429 等）冷却该账号并解绑会话，触发下次选号轮换。"""
    if isinstance(exc, (InvalidToolArguments, UpstreamStreamError)):
        # issue #37 / mid-stream transport hiccup: neither malformed model tool
        # arguments nor an after-establishment stream read/idle error indicates
        # an unhealthy account, so avoid cooling the account or breaking affinity.
        return
    if not account or not hasattr(account, "note_error"):
        return
    status_int = _to_int_status(getattr(exc, "status", 502))
    detail = getattr(exc, "detail", "") or ""
    # 请求形态（模型拒识 / 上下文超限 / 附件超限 / 付费确认）或图片转换失败均不是账号健康信号。
    if (_is_upstream_model_rejection(status_int, detail)
            or _is_context_limit_fault(status_int, detail)
            or _is_attachment_limit_fault(status_int, detail)
            or _is_paid_confirm_required(detail)
            or _is_image_conversion_timeout(detail)):
        return
    # issue #71：排队**不是账号问题**——必须在解绑会话/冷却之前短路，
    # 否则单号池会被打成「no usable account」，面板看起来就是凭证失效。
    _is_queue71 = ("10605" in detail or "isQueued" in detail)
    if _is_queue71 and status_int in (401, 403) \
            and not qoder_accounts.session_dead(detail):
        note_risk("queue", detail, account=account)
        log("account %s queued via envelope (HTTP %s) - not penalising the "
            "account (issue #71)" % (account.uid[:8], status_int),
            level="WARN", tag="chat")
        return
    if session_key and _p().POOL:
        try:
            _p().POOL.affinity.unbind(session_key)
        except Exception:
            pass
    # #29：口径必须与 open_upstream 一致 —— 用**本区域**就绪数，而不是全局账号数，
    # 否则双区池里本区域唯一账号会被当成多号池，冷却不压 3s。
    total = _realm_ready_total(getattr(account, "realm", "") or "", model)
    # 针对 10605 / retryAfterSeconds 解析冷却时长
    retry_secs = 30
    m = re.search(r'retryAfterSeconds\D+(\d+)', detail)
    if m:
        try:
            retry_secs = int(m.group(1))
        except Exception:
            pass
    if status_int == 429:
        actual = account.note_error("envelope 429", model=model,
                                    cooldown=retry_secs)
        log("account %s throttled via envelope (429), cooling for %.0fs "
            "(requested %ds, realm_ready=%d)"
            % (account.uid[:8], float(actual or 0), retry_secs, total),
            level="WARN", tag="chat")
    elif status_int in (401, 403):
        # issue #108：额度类 403 要的是长冷却 + 换号，不是「凭证被拒」的 60s
        if _note_quota_cooldown(account, status_int, detail, "envelope", model=model):
            return
        dead = qoder_accounts.session_dead(detail)
        # 10605 排队冷却为模型级或账号级
        is_queue = "10605" in detail or "isQueued" in detail
        note_risk("queue" if is_queue else "rejected", detail, account=account)
        cd = 300 if dead else 60
        actual = account.note_error("envelope HTTP %s: %s"
                                    % (status_int, detail[:80]),
                                    cooldown=cd, single_account=(total <= 1),
                                    model=model if is_queue else None)
        log("account %s rejected via envelope (HTTP %s, queue=%s), cooling for "
            "%.0fs (requested %ds, realm_ready=%d) and rotating"
            % (account.uid[:8], status_int, is_queue, float(actual or 0), cd,
               total), level="WARN", tag="chat")
        if dead:
            account.enabled = False
            account.save(_p().ACCOUNTS_DIR) if account.path else None
            log("account %s session dead via envelope (TOKEN_EXPIRE) - disabled"
                % account.uid[:8], level="ERROR")
            try:
                _lbl = ("%s (%s)" % (account.nickname, account.uid[:8])) if account.nickname else account.uid[:8]
                qoder_webhooks.emit(
                    _p().ACCOUNTS_DIR,
                    "needs_relogin",
                    "账号会话失效需重新登录",
                    "账号 %s 推理信封返回 TOKEN_EXPIRE，已自动停用并等待重新登录。" % _lbl,
                    subject="relogin:%s" % account.uid,
                    severity="error",
                    details={"account": _lbl, "realm": getattr(account, "realm", ""), "http": status_int},
                )
            except Exception:
                pass
    else:
        account.note_error("envelope HTTP %s: %s" % (status_int, detail[:80]),
                           cooldown=15, single_account=(total <= 1))
        # task-74 三族之三：未知信封错误 -> 降权窗口；**内容审核类除外**（那是
        # 请求内容的确定性拒绝，不代表账号有问题）；单号池不接（total<=1）。
        if total > 1 and not any(m in detail for m in _CLIENT_FAULT_MARKERS):
            account.note_unknown_failure("envelope HTTP %s" % status_int)

def _alt_realm_ready(realm, model=""):
    """另一个区是否还有可用账号（issue #71 跨区 failover 用）。

    issue #83：`realm` 可能是 None（#76 起入口不再把「未指定」折叠成当前区）。
    旧实现 `"intl" if realm == "cn" else "cn"` 会把 None 当成「非 cn」-> 返回 cn，
    于是「切到 cn -> 又排队 -> 再切 cn」无限循环（现场日志刷屏、请求永不结束）。
    现在先把 None 解析成**实际出口**，再取另一区；解析结果与目标相同就返回空。
    """
    _realm_ready_total = _px("_realm_ready_total", globals()["_realm_ready_total"])
    CURRENT_REALM = _p().CURRENT_REALM
    base = realm or detect_model_realm(model) or CURRENT_REALM
    base = base if base in ("cn", "intl") else "cn"
    other = "intl" if base == "cn" else "cn"
    if not other or other == base or exclusive_realm(model):
        return ""
    try:
        return other if _p().POOL and _p().POOL.count_ready(other, model=model or None) > 0 else ""
    except Exception:
        return ""


def _envelope_queue_action(exc, realm, model, state):
    """排队信封的下一步（issue #71）：failover / wait / giveup。

    返回 (action, target_realm, wait_secs)。state 是每个请求一份的字典：
    {rounds, deadline, switched}。三条规则：
      1. 另一区有就绪账号 -> 先跨区试一次（排队是区域+模型维度，本次现场就是
         cn 排队而 intl 同模型 200）；
      2. 否则按 retryAfterSeconds 等，但总轮次/总时长受请求级预算约束；
      3. 预算耗尽 -> giveup，由调用方转成 429 + Retry-After（不是 403）。
    """
    queue_mode = _px("queue_mode", globals()["queue_mode"])
    q = _envelope_queue_wait(exc)
    if q <= 0:
        return "wait", "", 0
    if not state.get("switched"):
        alt = _alt_realm_ready(realm, model)
        if alt:
            state["switched"] = True
            return "failover", alt, 0
    state["rounds"] = int(state.get("rounds") or 0) + 1
    if state["rounds"] > _px("QUEUE_MAX_ROUNDS", QUEUE_MAX_ROUNDS) \
            or time.time() > float(state.get("deadline") or 0):
        return "giveup", "", q
    if q > QUEUE_WAIT_MAX_SECS:
        return "giveup", "", q
    return "wait", "", min(q + 1, QUEUE_WAIT_MAX_SECS)


# ---------------------------------------------------------------------------
# 上游输出上限（max_tokens）学习缓存（issue #101）
#
# 官方 catalog 里没有 maxOutputTokens，客户端只能踩坑试出来：超过上限时上游回
#   400 invalid_parameter_error: Range of max_tokens should be [1, 131072]
# 这里从错误文本里解析 N，按 (realm, model) 记住并持久化，之后请求直接 clamp
# （并在 /v1/models 暴露 max_output_tokens），客户端不必再猜。
# ---------------------------------------------------------------------------
_MAX_OUT_LIMITS_LOCK = threading.RLock()
_MAX_OUT_LIMITS = {}          # (realm, model) -> (limit, ts)
_MAX_OUT_LIMIT_TTL = 7 * 86400
_MAX_TOKENS_RANGE_RE = re.compile(
    r"Range of max_tokens should be \[1,\s*(\d+)\]", re.I)


def _max_out_limits_path():
    return os.path.join(_p().USAGE_DIR, "max-output-limits.json")


def _load_max_out_limits():
    path = _max_out_limits_path()
    with _MAX_OUT_LIMITS_LOCK:
        if _MAX_OUT_LIMITS or not os.path.exists(path):
            return
        try:
            with open(path, encoding="utf-8") as fh:
                data = json.load(fh)
            for key, val in (data or {}).items():
                if not isinstance(val, dict):
                    continue
                realm, _, model = key.partition("|")
                lim = int(val.get("limit") or 0)
                if lim > 0:
                    _MAX_OUT_LIMITS[(realm, model)] = (lim, float(val.get("at") or 0))
        except Exception as exc:
            log("load max-output-limits failed: %s" % exc, level="WARN", tag="chat")


def _save_max_out_limits():
    try:
        now = time.time()
        with _MAX_OUT_LIMITS_LOCK:
            expired = [k for k, (_lim, ts) in _MAX_OUT_LIMITS.items()
                       if ts and (now - ts) >= _MAX_OUT_LIMIT_TTL]
            for k in expired:
                _MAX_OUT_LIMITS.pop(k, None)
            data = {
                "%s|%s" % (realm, model): {"limit": int(lim), "at": ts}
                for (realm, model), (lim, ts) in _MAX_OUT_LIMITS.items()
            }
        _atomic_write_text(
            _max_out_limits_path(), json.dumps(data, ensure_ascii=False, indent=2))
    except Exception as exc:
        log("save max-output-limits failed: %s" % exc, level="WARN", tag="chat")


def learn_max_output_limit(detail, model="", realm=None):
    """从上游 400 文本里学「该模型输出上限」，返回学到的 N（没学到返回 None）。"""
    text = str(detail or "")
    m = _MAX_TOKENS_RANGE_RE.search(text)
    if not m:
        return None
    try:
        limit = int(m.group(1))
    except (TypeError, ValueError):
        return None
    if limit <= 0:
        return None
    realm = realm or _p().CURRENT_REALM
    keys = [(realm, model or "")]
    try:
        up = qoder_catalog.resolve_upstream_key(model, realm=realm)
        if up and up != model:
            keys.append((realm, up))
    except Exception:
        pass
    with _MAX_OUT_LIMITS_LOCK:
        prev = _MAX_OUT_LIMITS.get(keys[0])
        if prev and prev[0] == limit:
            return limit
        now = time.time()
        for key in keys:
            _MAX_OUT_LIMITS[key] = (limit, now)
        if len(_MAX_OUT_LIMITS) > 256:
            expired = [k for k, (_lim, ts) in _MAX_OUT_LIMITS.items()
                       if ts and (now - ts) >= _MAX_OUT_LIMIT_TTL]
            for k in expired:
                _MAX_OUT_LIMITS.pop(k, None)
            while len(_MAX_OUT_LIMITS) > 256:
                oldest = min(_MAX_OUT_LIMITS.items(), key=lambda kv: kv[1][1])[0]
                _MAX_OUT_LIMITS.pop(oldest, None)
    _save_max_out_limits()
    log("learned max_tokens limit for %s/%s = %d (clamping from now on)"
        % (realm, model or "?", limit), level="WARN", tag="chat")
    return limit


def _resolve_upstream_key_safe(model, realm=None):
    try:
        return qoder_catalog.resolve_upstream_key(model, realm=realm) or ""
    except Exception:
        return ""


_BYOK_ENTERPRISE_SCENE = "byok_enterprise"


def _catalog_max_output_tokens(meta):
    """仅对企业 BYOK 模型采信目录里的 max_output_tokens（对齐 qodercli 1.1.107）。

    官方 1.1.107 将 catalog.max_output_tokens 的硬上限作用域收窄至
    server_scene == "byok_enterprise"，系统模型不再被目录默认值提前压低 max_tokens；
    真实硬上限仍由 learn_max_output_limit() 从上游 400 响应动态学习。
    """
    if not isinstance(meta, dict):
        return None
    scene = str(meta.get("server_scene") or meta.get("serverScene") or "").strip().lower()
    if scene != _BYOK_ENTERPRISE_SCENE:
        return None
    for k in ("maxOutputTokens", "max_output_tokens", "max_output"):
        v = meta.get(k)
        if isinstance(v, int) and not isinstance(v, bool) and v > 0:
            return v
    return None


def max_output_limit(model, realm=None):
    """已学到的输出上限（含企业 BYOK 目录自带的 max_output_tokens），没有则 None。"""
    realm = realm or _p().CURRENT_REALM
    _load_max_out_limits()
    now = time.time()
    cands = (model or "", _resolve_upstream_key_safe(model, realm))
    with _MAX_OUT_LIMITS_LOCK:
        for cand in cands:
            hit = _MAX_OUT_LIMITS.get((realm, cand))
            if hit and now - hit[1] < _MAX_OUT_LIMIT_TTL:
                return hit[0]
    try:
        meta = catalog_meta_for(model, realm) if model else {}
    except Exception:
        meta = {}
    return _catalog_max_output_tokens(meta)


def _context_token_count(label, meta):
    """把 1M/400K/200K 这类档位名解析成 token 数（对照官方 context_config）。"""
    s = str(label or "").strip()
    if not s:
        return None
    if s.isdigit():
        return int(s)
    cfg = (meta or {}).get("context_config") or {}
    for k, v in cfg.items():
        if str(k).strip().lower() == s.lower() and isinstance(v, dict):
            try:
                return int(v.get("token_count") or 0) or None
            except (TypeError, ValueError):
                return None
    return None


def model_context_override(payload, model_key, model, realm):
    """本请求实际生效的上下文覆盖（token 数），没有则 None。

    优先级：请求头 X-QD-Context（入口写进 payload["_qd_context"]）
            > 面板设置 model_context（按上游 key 与客户端模型名两查）。
    超出官方 context_config 的档位会被忽略并打 WARN——上游不认的窗口发过去只会 400。
    """
    raw = (payload or {}).get("_qd_context")
    source = "header"
    if raw in (None, ""):
        try:
            table = qoder_settings.model_context(_p().ACCOUNTS_DIR)
        except Exception:
            table = {}
        raw = table.get(model_key) if model_key else None
        if raw in (None, "") and model:
            raw = table.get(model)
        source = "settings"
    if raw in (None, ""):
        return None
    meta = {}
    try:
        for m in qoder_catalog.models_for_realm(realm or _p().CURRENT_REALM):
            if m.get("key") == (model_key or model):
                meta = m
                break
    except Exception:
        meta = {}
    tokens = _context_token_count(raw, meta)
    if tokens is None:
        log("context override %r (%s) not in official context_config for %s - ignored"
            % (raw, source, model_key or model), level="WARN", tag="chat")
    return tokens


def _model_context_snapshot():
    try:
        return dict(qoder_settings.model_context(_p().ACCOUNTS_DIR))
    except Exception:
        return {}

def clamp_max_tokens(value, model, realm=None):
    """把请求里的 max_tokens 压到已知上限以内（返回 (value, clamped?)）。"""
    try:
        val = int(value)
    except (TypeError, ValueError):
        return value, False
    limit = max_output_limit(model, realm)
    if limit and val > limit:
        log("max_tokens %d > upstream limit %d for %s - clamped"
            % (val, limit, model or "?"), level="WARN", tag="chat")
        return limit, True
    return val, False

def _exc_http_status(exc, default=502):
    """从任意异常里取一个 HTTP 状态码（issue #100）。

    异常族有三套字段名：
      · UpstreamStatus / UpstreamQueued -> .status
      · RateLimited                    -> .http_error（**没有** .status）
      · urllib.error.HTTPError         -> .code
    取不到就回落 default —— 之前 _handle_responses / chat 直接读 exc.status，
    排队耗尽后拿到 RateLimited 就 AttributeError，把 200 的流硬生生截断。
    """
    if isinstance(exc, RateLimited):
        return 429
    for attr in ("status", "http_error", "code"):
        v = getattr(exc, attr, None)
        if isinstance(v, int):
            return v
    return default


def _as_rate_limited_for_queue(exc, model=""):
    """排队类信封错误 -> RateLimited（429 + Retry-After）；其它原样返回。

    issue #71：排队最终以 403 抛给客户端，很容易被当成凭证失效。
    """
    queue_mode = _px("queue_mode", globals()["queue_mode"])
    q = _envelope_queue_wait(exc) if exc is not None else 0
    if q <= 0:
        return exc
    return RateLimited(None, getattr(exc, "detail", "") or "", wait=q)


def _queue_budget():
    """日志里显示的「本轮上限」：排队按 QUEUE_MAX_ROUNDS，其余按瞬时重试数。"""
    return max(_px("TRANSIENT_MAX_RETRIES", TRANSIENT_MAX_RETRIES) + 1, _px("QUEUE_MAX_ROUNDS", QUEUE_MAX_ROUNDS))


def _envelope_queue_wait(exc):
    """信封层排队信号 -> 建议等待秒数（issue #38 后续 / #51 补充）。

    上游有时先以 HTTP 200 建流，再把「排队」作为 SSE 信封投递：
      status=403 detail={"code":"10605","message":"{...isQueued:true...}",
                         "retryAfterSeconds":30,...}
    此前只在 **HTTP 层**做了等待，信封层仍按普通 403 处理：冷却账号 + 换号，
    换不到就直接把 403 丢给客户端（报告者看到的 request error）。
    """
    queue_mode = _px("queue_mode", globals()["queue_mode"])
    return _queue_wait_seconds(getattr(exc, "detail", "") or "")


def _envelope_retry_wait(exc, attempt):
    """重开上游前的等待秒数：排队按 retryAfterSeconds，其它按次数退避。"""
    q = _envelope_queue_wait(exc)
    if q > 0:
        return min(q + 1, QUEUE_WAIT_MAX_SECS)
    return attempt


def _take_image_retry(usage_ctx):
    """One shared image-conversion retry across HTTP and SSE for a request."""
    if not isinstance(usage_ctx, dict):
        return _px("TRANSIENT_MAX_RETRIES", TRANSIENT_MAX_RETRIES) > 0
    count = int(usage_ctx.get("_image_conversion_retries") or 0)
    if count >= min(1, _px("TRANSIENT_MAX_RETRIES", TRANSIENT_MAX_RETRIES)):
        return False
    usage_ctx["_image_conversion_retries"] = count + 1
    return True


def _take_paid_confirm_retry(usage_ctx):
    """One shared paid-confirmation retry across HTTP and SSE (qodercli 1.1.109)."""
    if not auto_confirm_paid_enabled():
        return False
    if not isinstance(usage_ctx, dict):
        return True
    if int(usage_ctx.get("_paid_confirm_retries") or 0) >= 1:
        return False
    usage_ctx["_paid_confirm_retries"] = 1
    usage_ctx["_paid_confirmed"] = True
    return True


def should_retry_envelope(exc, emitted_bytes, attempt, usage_ctx=None):
    if isinstance(exc, UpstreamStreamError):
        return False  # A broken established stream must not trigger a paid replay.
    # issue #37：坏参数是**模型内容问题**，不是瞬时上游故障——绝不自动重发
    # （否则会重复计费，且下一次很可能同样非法）。客户端想重试由它自己决定。
    """流内错误信封是否值得**重开上游**再试。

    关键前提（access log 记 200 而业务错 418 的根因）：上游先以 HTTP200
    建流，provider 故障以 SSE 信封 statusCodeValue=418 投递——此时 urlopen
    层重试覆盖不到。只要 **尚未向客户端发出任何字节**、未超预算、且错误属
    瞬时类（418/5xx/provider_error，且非客户端参数错），就值得重开。
    """
    if isinstance(exc, InvalidToolArguments):
        return False
    if emitted_bytes:
        return False
    status_int = _to_int_status(getattr(exc, "status", 502))
    detail = getattr(exc, "detail", "") or ""
    if (_is_upstream_model_rejection(status_int, detail)
            or _is_context_limit_fault(status_int, detail)
            or _is_attachment_limit_fault(status_int, detail)):
        return False
    if _is_paid_confirm_required(detail):
        return _take_paid_confirm_retry(usage_ctx)
    if _is_image_conversion_timeout(detail):
        # Only one reopen before output; do not multiply slow conversions by pool size.
        return attempt < min(1, _px("TRANSIENT_MAX_RETRIES", TRANSIENT_MAX_RETRIES)) and _take_image_retry(usage_ctx)
    _q = _envelope_queue_wait(exc)
    if _q > 0:
        # queue: wait per retryAfterSeconds, allow more rounds than transient
        return (_q <= QUEUE_WAIT_MAX_SECS
                and attempt < max(_px("QUEUE_MAX_ROUNDS", QUEUE_MAX_ROUNDS), _px("TRANSIENT_MAX_RETRIES", TRANSIENT_MAX_RETRIES)))
    if attempt >= _px("TRANSIENT_MAX_RETRIES", TRANSIENT_MAX_RETRIES):
        return False
    # 401/403 (含 10605 排队被拒) 与 429 在未吐出字节前均允许通过 reopen 换号重试
    if status_int in (401, 403, 429):
        return True
    return _is_transient_upstream(status_int, detail)


def aggregate_with_envelope_retry(resp, payload, session_key, realm, model,
                                  holder, account, usage_ctx=None):
    """非流式：流内瞬时错误信封 / 传输抖动 -> 重开上游重新聚合。

    仅用于客户端尚未收到任何字节的非流式路径。返回 (chat_obj, account)：
      - 最终信封错误以 UpstreamStatus 抛出（调用方既有分支处理：记账+友好提示）
      - 重开时 open_upstream 的 RateLimited/HTTPError 记日志后仍以**原信封**
        错误上抛（原错误才是本次请求的真实结果，且其分支已具备友好映射）
      - 传输层瞬时错误（TLS EOF 等）同样触发重开
    传入的 resp 由调用方的 with/finally 关闭；本函数只负责关闭重开的新连接。
    """
    _handle_envelope_account_cooldown = _px("_handle_envelope_account_cooldown", globals()["_handle_envelope_account_cooldown"])
    TRANSIENT_MAX_RETRIES = _px("TRANSIENT_MAX_RETRIES", globals()["TRANSIENT_MAX_RETRIES"])
    QUEUE_MAX_ROUNDS = _px("QUEUE_MAX_ROUNDS", globals()["QUEUE_MAX_ROUNDS"])
    reopen_options = {"usage_ctx": usage_ctx} if usage_ctx is not None else {}
    if usage_ctx is None:
        usage_ctx = {}
    cur = resp
    try:
        # issue #51 补充：排队可能要多等几轮（仅排队时 should_retry 才允许）
        for attempt in range(TRANSIENT_MAX_RETRIES + 1 + QUEUE_MAX_ROUNDS):
            try:
                obj = aggregate_stream(cur, model, None, holder=holder,
                                       allowed_names=_tool_names_from_payload(payload))
                return obj, account
            except UpstreamStatus as exc:
                _handle_envelope_account_cooldown(account, exc, model=model, session_key=session_key)
                if not should_retry_envelope(exc, False, attempt, usage_ctx=usage_ctx):
                    # issue #71：排队耗尽 -> 429 + Retry-After（不是 403）
                    raise _as_rate_limited_for_queue(exc, model)
                log("in-stream envelope status %s on model '%s' "
                    "(try %d/%d), reopening upstream"
                    % (exc.status, model, min(attempt + 1, _queue_budget()),
                       _queue_budget()), level="WARN", tag="chat")
                # 一旦决定放弃当前上游并重开，必须先无条件关闭 cur（含原始 resp，
                # 释放旧连接与团队并发租约），避免退避等待与重开期间自阻塞；外层关闭幂等。
                try:
                    cur.close()
                except Exception:
                    pass
                time.sleep(_envelope_retry_wait(exc, attempt + 1))
                if _is_image_conversion_timeout(exc.detail):
                    reopen_options["usage_ctx"] = usage_ctx
                try:
                    new_resp, account, _ = open_upstream(
                        payload, session_key=session_key, target_realm=realm,
                        **dict(reopen_options, **({"only_account": account}
                            if _is_image_conversion_timeout(exc.detail) else {})))
                except Exception as reopen_exc:
                    log("reopen after envelope error failed: %s"
                        % str(reopen_exc)[:160], level="WARN", tag="chat")
                    # 以原信封错误进入既有处理路径（排队则转 429，issue #71）
                    raise _as_rate_limited_for_queue(exc, model)
                cur = new_resp
            except Exception as exc:
                if attempt >= TRANSIENT_MAX_RETRIES or \
                        not _is_transient_transport(exc):
                    raise
                log("in-stream transport error on model '%s' (try %d/%d): "
                    "%s - reopening upstream"
                    % (model, attempt + 1, TRANSIENT_MAX_RETRIES + 1,
                       str(exc)[:120]), level="WARN", tag="chat")
                try:
                    cur.close()
                except Exception:
                    pass
                time.sleep(attempt + 1)
                try:
                    new_resp, account, _ = open_upstream(
                        payload, session_key=session_key, target_realm=realm,
                        **reopen_options)
                except Exception as reopen_exc:
                    log("reopen after transport error failed: %s"
                        % str(reopen_exc)[:160], level="WARN", tag="chat")
                    raise exc
                cur = new_resp
    finally:
        if cur is not resp:
            try:
                cur.close()
            except Exception:
                pass


class PayloadTooLarge(UpstreamStatus):
    """出站请求体超过上游 SLB 限制（issue #59）。

    阿里云 SLB 对单个 POST body 有 30MB 硬限制，超过直接 RST（本地表现为
    Broken pipe）。必须**在发网络请求前**拦住：Broken pipe 会被 _is_transient_transport
    当成瞬态故障反复重试，最终把账号池打到熔断（报告者的连锁故障）。
    """

    def __init__(self, size, limit):
        super(PayloadTooLarge, self).__init__(
            413,
            "payload too large: %d bytes > %d limit; the request was not sent"
            % (int(size), int(limit)))
        self.size = int(size)
        self.limit = int(limit)

