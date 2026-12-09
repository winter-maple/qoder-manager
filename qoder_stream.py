"""Upstream SSE framing, heartbeat pump, inner-error observability, and stream aggregation.

Extracted from qoder_proxy.py so streaming transport concerns live independently
of HTTP routing and account pool management. All public symbols remain
re-exported on qoder_proxy for full backward compatibility.
"""
import json
import os
import sys
import threading
import time

from qoder_models import (
    _capture_model_identity,
    _chat_display_model,
)
from qoder_request_norm import (
    clean_chunk as _clean_chunk,
    normalize_usage_for_client as _normalize_usage_for_client,
)
from qoder_tool_recovery import (
    EmptyToolEcho,
    InvalidToolArguments,
    RECOVERY_STATS,
    TOOL_CALL_OPEN,
    UpstreamStatus,
    _dsml_residue_present,
    _echo_names_all_undeclared,
    _echo_with_bad_args,
    _find_marker_split,
    _leak_garbage_only,
    _leak_residue_present,
    _leaked_partial_droppable,
    _log_unrecovered_leak,
    _marker_only_echo,
    _new_id,
    _outside_fences,
    _raise_unstructured_tool_echo,
    _sse_normalize_tool_call_indices,
    _tool_echo_droppable,
    parse_dsml_tool_calls,
    parse_leaked_tool_calls,
    parse_tool_call_tags,
    strip_data_prefix,
)


def _p():
    mod = sys.modules.get("qoder_proxy")
    if mod is None:
        import qoder_proxy as mod
    return mod


def log(*args, **kwargs):
    return _p().log(*args, **kwargs)


def note_risk(*args, **kwargs):
    return _p().note_risk(*args, **kwargs)


def note_queue_observation(*args, **kwargs):
    return _p().note_queue_observation(*args, **kwargs)


def _is_upstream_model_rejection(*args, **kwargs):
    return _p()._is_upstream_model_rejection(*args, **kwargs)


def clean_chunk(*args, **kwargs):
    fn = getattr(sys.modules.get("qoder_proxy"), "clean_chunk", _clean_chunk)
    return fn(*args, **kwargs)


def normalize_usage_for_client(*args, **kwargs):
    fn = getattr(sys.modules.get("qoder_proxy"), "normalize_usage_for_client", _normalize_usage_for_client)
    return fn(*args, **kwargs)


class UpstreamStreamError(UpstreamStatus):
    """Source read failure after HTTP establishment; never a client disconnect."""
    def __init__(self, detail):
        super().__init__(502, detail)


def _upstream_stream_source(source):
    """Keep source transport errors distinct from downstream socket write errors."""
    try:
        yield from source
    except UpstreamStatus:
        raise
    except Exception as exc:
        raise UpstreamStreamError("upstream stream read failed (%s)" % type(exc).__name__) from exc


def sse_with_heartbeat(source, send, interval=None, idle_limit=None, maxsize=None, on_cancel=None):
    """在等待上游数据的空档里发送 SSE 注释心跳（`: ping`），并原样转发数据。

    背景：`xhigh` 长上下文请求的上游首字延迟可达 40–71 秒（实测日志），
    这段时间网关对客户端一言不发；客户端/中间代理一旦空闲超时就会断开并
    重连（表现为“一直重连”）。SSE 规范允许以 `:` 开头的注释行，客户端会
    忽略，因此用它做保活。

    source     : 上游数据迭代器（iter_inner_sse 的输出，产出 bytes）
    send       : 发送函数（接收 bytes）
    interval   : 空闲多久发一次心跳（秒），默认 5（可用 QD_SSE_HEARTBEAT 覆盖）
    idle_limit : 单次等待上限（秒），默认 900；超过抛 TimeoutError
    maxsize    : 有界队列容量（默认 64，可用 QD_SSE_QUEUE_MAXSIZE 覆盖），对慢客户端提供背压

    读线程把上游数据放入有界队列，主线程只在“队列空闲”时补心跳，保证顺序与
    错误传播（上游状态异常保留；源读取异常统一标记，避免误判客户端断开）。
    """
    raw_source = source
    source = _upstream_stream_source(source)
    if interval is None:
        try:
            interval = float(os.environ.get("QD_SSE_HEARTBEAT", "5") or 5)
        except Exception:
            interval = 5.0
    if interval <= 0:
        # 显式关闭心跳：退化为直通
        for item in source:
            yield item
        return
    if idle_limit is None:
        idle_limit = 900.0
    if maxsize is None:
        try:
            maxsize = int(os.environ.get("QD_SSE_QUEUE_MAXSIZE", "64") or 64)
        except Exception:
            maxsize = 64
    maxsize = max(1, min(1024, int(maxsize)))

    import queue as _queue
    import threading as _threading

    box = _queue.Queue(maxsize=maxsize)
    done = object()
    cancel = _threading.Event()

    def _put_cancellable(val):
        while not cancel.is_set():
            try:
                box.put(val, timeout=0.1)
                return True
            except _queue.Full:
                continue
        return False

    def _close_iter(obj):
        closer = getattr(obj, "close", None)
        if callable(closer):
            try:
                closer()
            except Exception:
                pass

    def _reader():
        try:
            for item in source:
                if cancel.is_set():
                    break
                if not _put_cancellable(item):
                    break
        except BaseException as exc:          # 上游错误/断连也要送主线程
            if not cancel.is_set():
                _put_cancellable(exc)
        finally:
            if cancel.is_set():
                _close_iter(source)
                _close_iter(raw_source)
            else:
                _put_cancellable(done)

    reader = _threading.Thread(target=_reader, daemon=True)
    reader.start()

    waited = 0.0
    finished_cleanly = False
    try:
        while True:
            try:
                item = box.get(timeout=interval)
            except _queue.Empty:
                send(b": ping\n\n")               # SSE 注释：客户端忽略
                waited += interval
                if waited >= idle_limit:
                    raise UpstreamStreamError(
                        "upstream stream idle timeout after %.0fs" % waited)
                continue
            if item is done:
                finished_cleanly = True
                return
            if isinstance(item, BaseException):
                raise item
            waited = 0.0
            yield item
    finally:
        cancel.set()
        while True:
            try:
                box.get_nowait()
            except _queue.Empty:
                break
        if not finished_cleanly and callable(on_cancel):
            try:
                on_cancel()
            except Exception:
                pass
        _close_iter(raw_source)
        reader.join(timeout=1.0)


# ---------------------------------------------------------------------------
# 上游内层错误可观测性（task-34）
# ---------------------------------------------------------------------------
# 形态：HTTP 200 + 信封 statusCodeValue=200，但**内层 chunk** 里带 error
# （如 provider_error → invalid_request_error："Messages with role 'tool'
# must be a response to a preceding message with 'tool_calls'"）。
# 既有路径对此完全无感：客户端只看到 200 的空正文，排障成本极高。
# 本段只做计数 + 按类别首次告警，**绝不改行为**（不吞、不改映射、不改重试）。
_INNER_ERR_LOCK = threading.Lock()
_INNER_ERR_STATS = {"total": 0, "kinds": {}, "warned": set()}


def inner_error_snapshot():
    """内层错误计数快照（挂到 /usage/perf 等运行信息输出）。"""
    with _INNER_ERR_LOCK:
        return {"total": _INNER_ERR_STATS["total"],
                "kinds": dict(_INNER_ERR_STATS["kinds"]),
                "warned": sorted(_INNER_ERR_STATS["warned"])}


def _inner_error_kind(code, message):
    """把内层错误归类（用于首次告警去重）。返回 "" = 不是错误形态。"""
    low = ("%s %s" % (code or "", message or "")).lower().strip()
    if not low:
        return ""
    if any(k in low for k in ("datainspectionfailed", "inappropriate content",
                              "contentfilter", "sensitivecontent",
                              "data_inspection")):
        return "content_policy"
    if any(k in low for k in ("rate_limit", "throttl", "frequency limit",
                              "10605", "too many")):
        return "rate_limit"
    if any(k in low for k in ("invalid_request", "invalid_parameter",
                              "provider_error", "not found",
                              "must be a response", "unsupported")):
        return "invalid_request"
    if any(k in low for k in ("unauthor", "forbidden", "permission",
                              "expired", "token")):
        return "auth"
    return "other"


def note_inner_upstream_error(obj, status=None):
    """检测内层 chunk 的错误指示：计数 + 按类别首次 WARN。返回命中类别。

    只观测、不改行为：调用点不做任何分支，yield 与清洗流程原样继续。
    """
    if not isinstance(obj, dict):
        return ""
    err = obj.get("error")
    if isinstance(err, dict):
        code = err.get("code") or err.get("type") or ""
        msg = err.get("message") or ""
    elif isinstance(err, str):
        code, msg = "", err
    else:
        return ""
    kind = _inner_error_kind(code, msg)
    if not kind:
        return ""
    with _INNER_ERR_LOCK:
        _INNER_ERR_STATS["total"] += 1
        kinds = _INNER_ERR_STATS["kinds"]
        kinds[kind] = kinds.get(kind, 0) + 1
        total = _INNER_ERR_STATS["total"]
        first = kind not in _INNER_ERR_STATS["warned"]
        if first:
            _INNER_ERR_STATS["warned"].add(kind)
    if first:
        log("upstream error hidden in HTTP 200 envelope: kind=%s status=%s "
            "code=%s total=%d | %s"
            % (kind, status, str(code)[:40], total,
               ("%s %s" % (code, msg)).strip()[:300]),
            level="WARN", tag="chat")
    return kind


_SSE_NOTIFICATIONS_PREFIX = "[NOTIFICATIONS]#"
_SSE_EXCEED_QUOTA_PREFIX = "[EXCEED_QUOTA]"
_SSE_NOT_EXCEED_QUOTA = "[NOT_EXCEED_QUOTA]"


def _handle_sse_control_frame(text, holder=None):
    """识别并消费 qodercli 1.1.104 协议中的 SSE 控制帧。

    返回 True 表示该帧已作为控制信号处理（不进入下游 OpenAI/Anthropic 文本流）：
      - `[NOT_EXCEED_QUOTA]`：额度正常心跳过滤；
      - `[EXCEED_QUOTA]...`：记录 WARN 日志、累加 risk.quota 并在 holder 打标；
      - `[NOTIFICATIONS]#...`：解析上游通知数量记 INFO 日志并静默过滤。
    """
    s = str(text or "").strip()
    if not s:
        return False
    if s == _SSE_NOT_EXCEED_QUOTA:
        return True
    if s.startswith(_SSE_EXCEED_QUOTA_PREFIX):
        detail = s[len(_SSE_EXCEED_QUOTA_PREFIX):].strip() or "upstream exceed quota signal"
        note_risk("quota", detail)
        log("upstream SSE exceed-quota signal: %s" % detail[:160],
            level="WARN", tag="chat")
        if isinstance(holder, dict):
            holder["_exceed_quota"] = detail
        return True
    if s.startswith(_SSE_NOTIFICATIONS_PREFIX):
        raw_n = s[len(_SSE_NOTIFICATIONS_PREFIX):].strip()
        count = 0
        try:
            obj = json.loads(raw_n)
            if isinstance(obj, dict) and isinstance(obj.get("notifications"), list):
                count = len(obj["notifications"])
                if isinstance(holder, dict):
                    holder["_notifications_count"] = count
        except Exception:
            pass
        log("upstream SSE notification frame received (count=%d)" % count, tag="chat")
        return True
    return False


def iter_inner_sse(resp, holder=None, *, chat_display=False):
    """把上游 SSE 信封流解包成标准 OpenAI chunk 的 "data: ..." 行。

    上游帧形态：
        data:{"headers":{...},"body":"<内层 OpenAI chunk JSON 字符串>","statusCodeValue":200}
        data:{"body":"[DONE]"}
        event:finish{...}          <- 计时元数据，忽略

    规则：
      - statusCodeValue != 200 -> 抛 UpstreamStatus（body 为错误详情）
      - body == "[DONE]"       -> 结束迭代
      - `[NOT_EXCEED_QUOTA]` / `[EXCEED_QUOTA]` / `[NOTIFICATIONS]#` 控制帧按官方 CLI 语义消费
      - 内层 chunk 里的 usage 记入 holder
    """
    scope = getattr(resp, "_qd_queue_scope", None)
    _stream_success_noted = False
    for raw in resp:
        if isinstance(raw, bytes):
            try:
                line = raw.decode("utf-8")
            except Exception:
                continue
        else:
            line = raw
        data = strip_data_prefix(line)
        if not data:
            continue
        if _handle_sse_control_frame(data, holder=holder):
            continue
        try:
            outer = json.loads(data)
        except Exception:
            continue
        if not isinstance(outer, dict):
            continue
        status = outer.get("statusCodeValue")
        body = outer.get("body")
        if status not in (None, 200, "200"):
            if _is_upstream_model_rejection(status, body):
                raise UpstreamStatus(status, _p()._MODEL_REJECTION_DETAIL)
            note_queue_observation(scope, body)
            limit = 8192 if holder and holder.get("_queue_probe_once") else 400
            raise UpstreamStatus(status, body if isinstance(body, str)
                                 else json.dumps(outer, ensure_ascii=False)[:limit])
        if not isinstance(body, str):
            continue
        if body == "[DONE]":
            # 读完 `[DONE]` 后立即对连接池响应做有上限排空（吞掉紧随其后的
            # `event:finish` 与 chunked 0 块），使底层 HTTP/1.1 Keep-Alive 连接可复用。
            drain = getattr(resp, "drain_eof", None)
            if callable(drain):
                drain()
            break
        if _handle_sse_control_frame(body, holder=holder):
            continue
        try:
            inner = json.loads(body)
        except Exception:
            continue
        if isinstance(inner, dict):
            if isinstance(inner.get("error"), dict) and _is_upstream_model_rejection(400, inner):
                raise UpstreamStatus(400, _p()._MODEL_REJECTION_DETAIL)
            audit = getattr(resp, "_qd_model_audit", None)
            _capture_model_identity(inner, holder, audit)
            # Hosted orchestration must reject explicit errors even when a stop
            # frame precedes/follows them. Do not log or expose raw error bodies,
            # execute their tool calls, or replay an already established request.
            if (holder is not None and holder.get("_hosted_web_fail_on_inner_error")
                    and inner.get("error")):
                raise UpstreamStatus(502, "upstream returned an error")
            # task-34：只观测（计数 + 首次告警），不影响下面的清洗/透传分支。
            note_inner_upstream_error(inner, status=status)
            note_queue_observation(scope, inner.get("error"))
            if holder is not None and holder.get("_queue_probe_once") and inner.get("error"):
                raise UpstreamStatus(502, json.dumps(inner["error"], ensure_ascii=False)[:8192])
            choices = inner.get("choices")
            if not inner.get("error") and isinstance(choices, list) and any(
                    isinstance(ch, dict) and ch.get("finish_reason") in ("stop", "tool_calls", "function_call", "length")
                    for ch in choices):
                if not _stream_success_noted:
                    _stream_success_noted = True
                    note_queue_observation(scope, success=True)
                if holder is not None:
                    holder["_upstream_finished"] = True
            inner_usage = inner.get("usage")
            if (holder is not None and isinstance(inner_usage, dict)
                    and inner_usage and not holder.get("usage")):
                holder["usage"] = inner_usage
            if chat_display and not inner.get("error"):
                label = _chat_display_model(inner.get("model"), audit)
                if label != inner.get("model"):
                    body = json.dumps(dict(inner, model=label), ensure_ascii=False)
        cleaned = clean_chunk(body)
        if not cleaned:
            continue
        yield ("data: " + cleaned + "\n\n").encode("utf-8")


def aggregate_stream(resp, model, resp_id=None, holder=None, allowed_names=None, *,
                     require_terminal=False):
    """把上游信封流折叠成一个非流式 chat.completion 对象。

    allowed_names：本次请求声明的工具名集合；用于「泄漏文本回读」的守卫
    （见 parse_leaked_tool_calls / issue #8）。
    """
    holder = holder if holder is not None else {}
    content, reasoning, finish = [], [], None
    tool_calls_map = {}
    usage = holder.get("usage") if holder else None
    # issue #178：上游一条 chunk 都没有 = 空流，调用方据此拒绝按成功收尾。
    holder["chunks_seen"] = 0
    started = time.time()
    first_chunk_at = None
    created = None

    for line in _sse_normalize_tool_call_indices(iter_inner_sse(resp, holder=holder)):
        data = strip_data_prefix(line.decode("utf-8", "replace"))
        if not data or data == "[DONE]":
            continue
        try:
            chunk = json.loads(data)
        except Exception:
            continue
        if not isinstance(chunk, dict):
            continue
        holder["chunks_seen"] += 1
        if first_chunk_at is None:
            first_chunk_at = time.time()
        if chunk.get("id"):
            resp_id = chunk["id"]
        if chunk.get("model"):
            model = chunk["model"]
        if chunk.get("created"):
            created = chunk["created"]
        chunk_usage = chunk.get("usage")
        if isinstance(chunk_usage, dict) and chunk_usage:
            usage = holder["usage"] = chunk_usage
        for choice in chunk.get("choices") or []:
            delta = choice.get("delta") or {}
            reason = choice.get("finish_reason")
            if require_terminal and reason == "function_call":
                reason = "tool_calls"
            if require_terminal and finish is not None:
                if (reason and reason != finish) or any(delta.get(field) for field in (
                        "content", "reasoning_content", "tool_calls", "function_call")):
                    raise UpstreamStatus(502, "upstream sent additional output after a terminal chunk")
                continue
            if delta.get("content"):
                _c = delta["content"]
                if isinstance(_c, str):
                    content.append(_c)
                elif isinstance(_c, list):
                    for _p in _c:
                        if isinstance(_p, str):
                            content.append(_p)
                        elif (isinstance(_p, dict)
                              and isinstance(_p.get("text"), str)):
                            content.append(_p["text"])
            if delta.get("reasoning_content"):
                reasoning.append(delta["reasoning_content"])
            for tc in delta.get("tool_calls") or []:
                idx = tc.get("index")
                if idx is None:
                    idx = len(tool_calls_map)
                fn = tc.get("function") or {}
                call_id = tc.get("id")
                fn_name = fn.get("name") or ""
                fn_args = fn.get("arguments") or ""
                if idx not in tool_calls_map:
                    tool_calls_map[idx] = {
                        "id": call_id or _new_id("call_"),
                        "type": tc.get("type") or "function",
                        "function": {"name": fn_name, "arguments": fn_args},
                    }
                else:
                    entry = tool_calls_map[idx]
                    if call_id:
                        entry["id"] = call_id
                    if fn_name:
                        entry["function"]["name"] = \
                            (entry["function"]["name"] or "") + fn_name
                    if fn_args:
                        entry["function"]["arguments"] = \
                            (entry["function"]["arguments"] or "") + fn_args
            fc = delta.get("function_call")
            if isinstance(fc, dict) and (fc.get("name") or fc.get("arguments")):
                idx = 0
                if idx not in tool_calls_map:
                    tool_calls_map[idx] = {
                        "id": _new_id("call_"),
                        "type": "function",
                        "function": {"name": fc.get("name") or "",
                                     "arguments": fc.get("arguments") or ""},
                    }
                else:
                    entry = tool_calls_map[idx]
                    if fc.get("name") and not entry["function"]["name"]:
                        entry["function"]["name"] = fc["name"]
                    if fc.get("arguments"):
                        entry["function"]["arguments"] += fc["arguments"]
            if reason:
                finish = reason

    if require_terminal and finish not in ("stop", "tool_calls", "function_call",
                                           "length", "content_filter"):
        raise UpstreamStatus(502, "upstream ended without a completed response")
    if finish is None:
        finish = "stop"

    message = {"role": "assistant", "content": "".join(content)}
    if reasoning:
        message["reasoning_content"] = "".join(reasoning)
    # 回读（issue #8）：上游未给结构化 tool_calls，但正文恰好是网关自己写入
    # 历史的「LEAK_MARKER + JSON 数组」形态（模型照格式复述）——还原为结构化
    # 调用并从正文移除，避免客户端把 JSON 当正文显示、本轮调用不执行。
    if not tool_calls_map and message.get("content"):
        # issue #16-B1（非流式侧）：正文可能是「散文 + 回声块」。先按标记切分，
        # 散文照常保留，只对标记起的那一段做回读/吞掉判定。
        _head16, _block16 = _find_marker_split(message["content"],
                                               allow_prefix=False)
        _echo_src = _block16 or ""
        if _echo_src:
            _rec, _clean = parse_leaked_tool_calls(_echo_src, allowed_names)
            if not _rec and TOOL_CALL_OPEN in _echo_src.lower():
                # issue #137：marker 后面跟的是伪 XML 调用，不是 JSON 数组
                _rec, _clean = parse_tool_call_tags(_echo_src, allowed_names)
                if _rec:
                    RECOVERY_STATS["tool_tag"] = \
                        RECOVERY_STATS.get("tool_tag", 0) + 1
            if _rec:
                message["content"] = _head16 + (_clean or "")
                tool_calls_map = {i: c for i, c in enumerate(_rec)}
            elif _echo_with_bad_args(_echo_src, allowed_names):
                # issue #37（fail-closed，**先于 #9/#11**）：外层数组完整合法、
                # 只是内层参数坏了——不泄漏、不伪造调用，也不拼装成功对象：
                # 整轮以协议错误失败（HTTP 502）。真截断的数组 parse 不过，
                # 不会被这里抢走（仍由 #9 吞掉）。
                log("tool-call echo has invalid JSON arguments (%d chars) — "
                    "failing the turn closed (issue #37)" % len(_echo_src),
                    level="WARN", tag="chat")
                raise InvalidToolArguments()
            elif _leaked_partial_droppable(_echo_src, allowed_names):
                # issue #72：声明了 tools 却只拿到残缺回声 -> fail-closed（502），
                # 不再把「空调用 + 正常内容」当成成功返回。
                _kind72 = ("marker_only" if _marker_only_echo(_echo_src)
                           else "partial_array")
                log("dropped truncated leaked tool-call echo (%d chars, %s, "
                    "tools_declared=%d) — failing the turn closed (issue #72)"
                    % (len(_echo_src), _kind72, len(allowed_names)),
                    level="WARN", tag="chat")
                raise EmptyToolEcho(len(_echo_src), _kind72)
            elif _tool_echo_droppable(_echo_src, allowed_names):
                # issue #11：工具结果回声块同样不还原、不透传。
                log("dropped leaked tool-result echo (%d chars) — issue #11"
                    % len(_echo_src), level="WARN", tag="chat")
                message["content"] = _head16
            else:
                # issue #49 方向 C：四条路径都没认出来 -> 至少留痕（非流式侧）
                _log_unrecovered_leak(_echo_src, "aggregate")
                # issue #120 后续：非流式侧同样不许把协议残片留在 content 里。
                # 非流式没有"重试"概念，但抛 EmptyToolEcho 会走既有 502 出口，
                # 客户端重发这一轮 —— 比返回一段被污染的回答强。
                if _leak_garbage_only(_echo_src):
                    log("dropped bare tool-protocol residue (%d chars) — "
                        "issue #49 form3 (aggregate)" % len(_echo_src),
                        level="WARN", tag="chat")
                    message["content"] = _head16
                elif (allowed_names
                        and (_leak_residue_present(_outside_fences(_echo_src))
                             or _dsml_residue_present(_outside_fences(_echo_src)))
                        and not _echo_names_all_undeclared(_echo_src, allowed_names)):
                    log("unrecovered leak residue in tools session (%d chars) — "
                        "failing the turn closed (aggregate)" % len(_echo_src),
                        level="WARN", tag="chat")
                    raise EmptyToolEcho(len(_echo_src), "unrecovered_aggregate")
    # issue #51：DeepSeek DSML 回退（非流式 chat 侧此前**完全没有**这一层，
    # 只有 Responses 有）——模型直接吐原生 DSML 时整段协议会当正文返回。
    if not tool_calls_map and "DSML" in (message.get("content") or ""):
        _dsml_calls, _dsml_clean = parse_dsml_tool_calls(message["content"])
        if _dsml_calls:
            tool_calls_map = {
                i: {"id": c.get("id") or _new_id("call_"),
                    "type": "function",
                    "function": {"name": c.get("name") or "",
                                 "arguments": c.get("arguments") or "{}"}}
                for i, c in enumerate(_dsml_calls)}
            message["content"] = _dsml_clean or ""
            if finish in ("stop", None):
                finish = "tool_calls"
        else:
            _log_unrecovered_leak(message["content"], "aggregate-dsml")
            # issue #120 后续：非流式 DSML 回退也解析不出来时，不许把整段
            # DSML 协议留在 content 里当正文返回（这正是 17:38 那条 4828 字符
            # 泄漏在非流式侧的等价路径）。空壳残片丢弃，其余走 502 出口。
            _bad_dsml = message["content"] or ""
            if _leak_garbage_only(_bad_dsml):
                log("dropped bare tool-protocol residue (%d chars) — "
                    "issue #49 form3 (aggregate-dsml)" % len(_bad_dsml),
                    level="WARN", tag="chat")
                message["content"] = ""
            elif (allowed_names
                    and (_leak_residue_present(_outside_fences(_bad_dsml))
                         or _dsml_residue_present(_outside_fences(_bad_dsml)))
                    and not _echo_names_all_undeclared(_bad_dsml, allowed_names)):
                log("unrecovered DSML residue in tools session (%d chars) — "
                    "failing the turn closed (aggregate-dsml)" % len(_bad_dsml),
                    level="WARN", tag="chat")
                raise EmptyToolEcho(len(_bad_dsml), "unrecovered_aggregate_dsml")
    # issue #137：伪 XML 工具调用回退（`<tool_call>Name {json}</tool_call>`）。
    # 非流式侧与 DSML 同位置：模型没吐结构化 tool_calls，正文里只有这种标签。
    if not tool_calls_map and TOOL_CALL_OPEN in (message.get("content")
                                                or "").lower():
        _tag_calls, _tag_clean = parse_tool_call_tags(
            message.get("content") or "", allowed_names)
        if _tag_calls:
            tool_calls_map = {i: c for i, c in enumerate(_tag_calls)}
            message["content"] = _tag_clean or ""
            if finish in ("stop", None):
                finish = "tool_calls"
            RECOVERY_STATS["tool_tag"] = \
                RECOVERY_STATS.get("tool_tag", 0) + 1
        else:
            _log_unrecovered_leak(message.get("content") or "",
                                  "aggregate-tool-tag")
    if not tool_calls_map:
        _raise_unstructured_tool_echo(message.get("content") or "", allowed_names)
    # Never erase native calls into successful empty completion.
    if require_terminal and finish == "content_filter":
        tool_calls_map.clear()
    for index, entry in list(tool_calls_map.items()):
        function = entry.get("function") or {}
        args = function.get("arguments") or ""
        fault = "missing_tool_name" if not function.get("name") else None
        if args.strip() and not fault:
            try:
                json.loads(args)
            except (ValueError, TypeError):
                fault = "truncated_arguments"
        if fault:
            if require_terminal and finish == "length":
                # A truncated call is not executable. Retain the actual length
                # terminal and any other calls with complete inputs.
                del tool_calls_map[index]
            else:
                raise EmptyToolEcho(len(args), fault)
    if tool_calls_map:
        ordered = [tool_calls_map[k] for k in sorted(tool_calls_map.keys())]
        message["tool_calls"] = ordered
        if finish in ("stop", "function_call", None):
            finish = "tool_calls"
    elif finish in ("tool_calls", "function_call"):
        raise EmptyToolEcho(0, "missing_tool_call")
    if (allowed_names and not tool_calls_map and not message.get("content", "").strip()
            and finish not in ("length", "content_filter")):
        raise EmptyToolEcho(0, "reasoning_only" if reasoning else "empty_tool_turn")
    out = {
        "resolved_model": (holder or {}).get("resolved_model"),
        "id": resp_id or "chatcmpl-qoder",
        "object": "chat.completion",
        "created": created or int(time.time()),
        "model": model,
        "choices": [{"index": 0, "message": message, "finish_reason": finish}],
    }
    if usage:
        out["usage"] = normalize_usage_for_client(usage)   # issue #112
    out["elapsed_ms"] = int((time.time() - started) * 1000)
    out["first_chunk_at"] = first_chunk_at
    return out
