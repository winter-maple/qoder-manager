# -*- coding: utf-8 -*-
"""OpenAI Responses API (/v1/responses) translation and SSE event streaming.

Extracted from ``qoder_proxy.py``. Translates between Responses API payloads/events
and Chat Completions payloads/streams, including custom freeform tools and leaked
tool-call recovery. All symbols remain re-exported by ``qoder_proxy``.
"""
import json
import sys
import threading
import time

import qoder_webtools
from qoder_tool_recovery import (
    DSML_CALLS_RE,
    EmptyToolEcho,
    InvalidToolArguments,
    TOOL_CALL_OPEN,
    _dsml_residue_present,
    _echo_names_all_undeclared,
    _echo_with_bad_args,
    _find_marker_split,
    _leak_garbage_only,
    _leak_prefix_hold,
    _leak_residue_present,
    _leaked_partial_droppable,
    _log_unrecovered_leak,
    _marker_only_echo,
    _marker_starts_at,
    _new_id,
    _outside_fences,
    _raise_unstructured_tool_echo,
    _tool_echo_droppable,
    _tool_echo_prefix_hold,
    parse_dsml_tool_calls,
    parse_leaked_tool_calls,
    parse_tool_call_tags,
    strip_data_prefix,
)


def _proxy():
    """Return ``qoder_proxy`` lazily to avoid top-level import cycles."""
    mod = sys.modules.get("qoder_proxy")
    if mod is None:
        import qoder_proxy as mod
    return mod


def log(*args, **kwargs):
    return _proxy().log(*args, **kwargs)


def _capture_model_identity(chunk, holder=None, usage_ctx=None):
    return _proxy()._capture_model_identity(chunk, holder=holder, usage_ctx=usage_ctx)


def _clean_cache_control(piece):
    """Extract a valid cache_control marker ({type, optional ttl}) from a content block."""
    if not isinstance(piece, dict):
        return None
    cc = piece.get("cache_control")
    if not isinstance(cc, dict):
        return None
    ctype = str(cc.get("type") or "").strip()
    if not ctype:
        return None
    out = {"type": ctype}
    if cc.get("ttl") is not None:
        out["ttl"] = cc["ttl"]
    return out


def _content_has_cache_control(content):
    if isinstance(content, dict):
        return _clean_cache_control(content) is not None
    if isinstance(content, list):
        return any(_clean_cache_control(p) is not None for p in content)
    return False


def _flatten_content(content):
    """Flatten Responses-style content into text, or OpenAI vision/cache_control parts."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, dict):
        # 单 part 形态当单元素列表（同 _flatten_content_text 的 dict 修复）
        content = [content]
    elif not isinstance(content, list):
        return str(content)
    texts, parts = [], []
    for piece in content:
        if isinstance(piece, str):
            texts.append(piece)
            parts.append({"type": "text", "text": piece})
            continue
        if not isinstance(piece, dict):
            continue
        ptype = piece.get("type") or ""
        cc = _clean_cache_control(piece)
        if ptype in ("input_text", "output_text", "text", "summary_text"):
            t = piece.get("text") or ""
            texts.append(t)
            part = {"type": "text", "text": t}
            if cc:
                part["cache_control"] = cc
            parts.append(part)
        elif ptype in ("input_image", "image_url", "image") or "image_url" in piece:
            url = piece.get("image_url") or piece.get("url")
            if isinstance(url, dict):
                url = url.get("url")
            if not url and piece.get("data"):
                mime = piece.get("mimeType") or piece.get("mime_type") or "image/png"
                url = "data:%s;base64,%s" % (mime, piece["data"])
            if url:
                part = {"type": "image_url", "image_url": {"url": url}}
                if cc:
                    part["cache_control"] = cc
                parts.append(part)
    if any(p.get("type") == "image_url" or "cache_control" in p for p in parts):
        return parts          # multimodal or prompt-cache markers: keep structured parts
    return "\n".join(t for t in texts if t)


# ---------------------------------------------------------------------------
# Responses API "custom" (freeform) tools
#
# Codex 等客户端把文件编辑工具声明为 custom freeform tool：
#     {"type": "custom", "name": "apply_patch", "format": {...grammar...}}
# 上游 chat 端点没有 custom 概念 -> 出站降级为单 "input" 字符串参数的
# function tool，入站再还原为 custom_tool_call。否则工具被静默忽略。
# ---------------------------------------------------------------------------
CUSTOM_TOOL_HINT = (
    "This is a freeform tool. Put the COMPLETE raw payload into the single "
    "'input' string parameter, verbatim. Do not wrap it in JSON, do not wrap "
    "it in markdown code fences, do not add commentary."
)


_UNSUPPORTED_TOOL_LOCK = threading.Lock()
_UNSUPPORTED_TOOL_LOG = {}


def _log_unsupported_tool(kind, where="tools"):
    """未知工具类型被丢弃时记一次 WARN（同类每 10 分钟一条，issue #63）。"""
    key = str(kind or "?")[:64]
    now = time.time()
    with _UNSUPPORTED_TOOL_LOCK:
        if now - _UNSUPPORTED_TOOL_LOG.get(key, 0) < 600:
            return
        if len(_UNSUPPORTED_TOOL_LOG) >= 256 and key not in _UNSUPPORTED_TOOL_LOG:
            expired = [k for k, ts in _UNSUPPORTED_TOOL_LOG.items() if now - ts >= 600]
            for k in expired:
                _UNSUPPORTED_TOOL_LOG.pop(k, None)
            if len(_UNSUPPORTED_TOOL_LOG) >= 256:
                oldest = min(_UNSUPPORTED_TOOL_LOG.items(), key=lambda kv: kv[1])[0]
                _UNSUPPORTED_TOOL_LOG.pop(oldest, None)
        _UNSUPPORTED_TOOL_LOG[key] = now
    log("dropped unsupported tool type %r at %s - Qoder upstream only accepts "
        '"function" (issue #63)' % (key, where), level="WARN", tag="chat")


def _is_custom_tool(tool):
    return isinstance(tool, dict) and str(tool.get("type") or "").lower() == "custom"


_NS_MAX_DEPTH = 4
_NS_CHILD_KEYS = ("tools", "children", "functions")


def _tool_declared_name(tool):
    """工具声明里的名字（Responses 平铺形态或 Chat function 形态）。"""
    if not isinstance(tool, dict):
        return ""
    fn = tool.get("function")
    name = tool.get("name") or (fn.get("name") if isinstance(fn, dict) else "")
    return str(name or "").strip()


def _is_namespace_tool(tool):
    """是不是 Codex / MCP 的 namespace 容器（issue #127）。"""
    if not isinstance(tool, dict):
        return False
    if str(tool.get("type") or "").strip() == "namespace":
        return True
    # 有些客户端省略 type，只给 name + children/functions/tools
    if tool.get("type") in (None, ""):
        for key in _NS_CHILD_KEYS:
            if isinstance(tool.get(key), list) and tool.get(key):
                return True
    return False


def _flatten_ns_tools(tools, depth=0, ns_map=None, seen=None):
    """把 `type:"namespace"` 容器展开成平铺工具（issue #127 F1）。

    Codex 把 MCP server / multi-agent 工具装在 namespace 容器里发出；上游只认
    `function`，整块透传会 400（#63），此前的取舍是整块丢弃 —— 结果是工具静默
    消失。展开的产物只有 function/custom 条目，容器本身不出站，不触发同一个
    `unknown variant` 错误。

    返回 (flat_tools, ns_map)：ns_map 记录「工具名 -> namespace」，用于回程把
    namespace 字段补回（客户端按 (name, namespace, kind) 三元组匹配执行器）。
    重名策略：同名只留第一个并打 WARN（两个 MCP server 有同名工具时展平后
    无法区分，保留第一个至少让其中一个是可用的）。
    """
    ns_map = {} if ns_map is None else ns_map
    seen = set() if seen is None else seen
    flat = []
    for tool in tools or []:
        if not isinstance(tool, dict):
            continue
        if _is_namespace_tool(tool):
            if depth >= _NS_MAX_DEPTH:
                log("namespace tool %r nested deeper than %d - dropped (issue #127)"
                    % (_tool_declared_name(tool) or "?", _NS_MAX_DEPTH),
                    level="WARN", tag="chat")
                continue
            ns = str(tool.get("name") or tool.get("namespace") or "").strip()
            children = []
            for key in _NS_CHILD_KEYS:
                val = tool.get(key)
                if isinstance(val, list) and val:
                    children = val
                    break
            # 子层用**独立**的 seen：共享会让递归先登记、父层再判重时
            # 把所有子工具都当成重复丢掉（issue #127 自查到）。
            sub, _ = _flatten_ns_tools(children, depth + 1, ns_map, set())
            for item in sub:
                name = _tool_declared_name(item)
                if name and name in seen:
                    log("duplicate tool name %r after namespace flatten - "
                        "keeping the first (issue #127)" % name,
                        level="WARN", tag="chat")
                    continue
                if name:
                    seen.add(name)
                    if ns:
                        ns_map[name] = ns
                flat.append(item)
            continue
        name = _tool_declared_name(tool)
        if name and name in seen:
            log("duplicate tool name %r - keeping the first (issue #127)" % name,
                level="WARN", tag="chat")
            continue
        if name:
            seen.add(name)
        flat.append(tool)
    return flat, ns_map


def _additional_tools_from_input(inp):
    """收集 input 里的 additional_tools（Codex Desktop 0.162+，issue #127 F3）。"""
    out = []
    if not isinstance(inp, list):
        return out
    for item in inp:
        if not isinstance(item, dict):
            continue
        if str(item.get("type") or "") not in ("additional_tools", "mcp_tools"):
            continue
        for key in ("tools", "value"):
            val = item.get(key)
            if isinstance(val, list):
                out.extend(val)
                break
    return out


def _responses_tool_declarations(payload):
    return list(payload.get("tools") or []) + _additional_tools_from_input(payload.get("input"))


def _stamp_tool_namespace(item, ns_map):
    """回程：把 namespace 补到 function_call/custom_tool_call 项上（issue #127）。"""
    if not isinstance(item, dict) or not ns_map:
        return item
    name = str(item.get("name") or "")
    ns = ns_map.get(name) if name else None
    if ns and not item.get("namespace"):
        item["namespace"] = ns
    return item


def custom_tool_names(tools):
    """Names of tools declared as freeform/custom in a Responses request.

    issue #127：新版 Codex Desktop 会把 `exec` 这类 freeform 工具**嵌在
    namespace 容器里**。不递归进来，回程就判成 function_call，客户端按
    custom_tool_call 匹配不到执行器 —— 调用不执行、模型无限重试。
    """
    names = set()
    flat, _ = _flatten_ns_tools(tools)
    for t in flat:
        if _is_custom_tool(t) and _tool_declared_name(t):
            names.add(_tool_declared_name(t))
    return names


def _downgrade_custom_tool(tool):
    """Rewrite a Responses custom tool into a Chat function tool."""
    desc = tool.get("description") or ""
    fmt = tool.get("format") or {}
    extra = ""
    if isinstance(fmt, dict) and fmt.get("definition"):
        extra = "\n\nGrammar:\n" + str(fmt["definition"])
    elif isinstance(fmt, dict) and fmt.get("syntax"):
        extra = "\n\nGrammar syntax: %s" % str(fmt["syntax"])
    return {
        "type": "function",
        "name": tool.get("name") or "",
        "description": (desc + "\n\n" + CUSTOM_TOOL_HINT + extra).strip(),
        "parameters": {
            "type": "object",
            "properties": {
                "input": {
                    "type": "string",
                    "description": "Complete raw payload for this tool, verbatim.",
                }
            },
            "required": ["input"],
        },
    }


def _tools_for_chat(tools):
    """只保留 Qoder 上游能表达的工具（issue #63）。

    Codex / MCP 会发 `type: "namespace"`、`web_search` 这类 Responses 专有工具；
    原样透传会让上游在反序列化阶段 400（`unknown variant namespace, expected
    function`），整个回合失败。这里把它们丢掉并记一次告警——function 工具不受
    影响，custom 仍按原逻辑降级。
    """
    out = []
    for t in tools or []:
        if not isinstance(t, dict):
            continue
        if _is_custom_tool(t):
            out.append(_downgrade_custom_tool(t))
            continue
        _kind = t.get("type")
        if _kind in (None, "function"):
            out.append(t)
            continue
        _log_unsupported_tool(_kind, "responses-tools")
    return out


def _unwrap_custom_input(args):
    """Pull the freeform string back out of an {"input": "..."} argument blob."""
    if not isinstance(args, str):
        return json.dumps(args or "", ensure_ascii=False)
    try:
        parsed = json.loads(args)
    except Exception:
        return args
    if isinstance(parsed, dict):
        val = parsed.get("input")
        if isinstance(val, str):
            return val
        if val is not None:
            return json.dumps(val, ensure_ascii=False)
    if isinstance(parsed, str):
        return parsed
    return args


_RESPONSES_IGNORED_ONCE = set()


def _note_ignored_responses(payload, implemented=()):
    """issue #87：把当前**未实现**的 Responses 专有字段显式记下来。

    客户端（Codex 等）会带 store / previous_response_id / include / text 等字段，
    我们目前按「无状态 + 全量历史」处理。静默忽略会让排查毫无线索，这里每个
    字段只告警一次（不改变行为，只是让现象可解释）。
    """
    try:
        for key in ("store", "previous_response_id", "include", "text",
                    "truncation", "metadata", "service_tier", "background"):
            if key in implemented:
                continue
            if payload.get(key) is None or key in _RESPONSES_IGNORED_ONCE:
                continue
            _RESPONSES_IGNORED_ONCE.add(key)
            log("responses: field %r is not implemented - ignored (issue #87)"
                % key, level="WARN", tag="chat")
    except Exception:
        pass


def responses_to_chat(payload, hosted_web=False):
    """Translate a Responses API request body into a Chat Completions body."""
    messages = []
    instructions = payload.get("instructions")
    if isinstance(instructions, str) and instructions.strip():
        messages.append({"role": "system", "content": instructions})
    inp = payload.get("input")
    pending_reasoning = ""
    if isinstance(inp, str):
        messages.append({"role": "user", "content": inp})
    elif isinstance(inp, list):
        for item in inp:
            if isinstance(item, str):
                messages.append({"role": "user", "content": item})
                continue
            if not isinstance(item, dict):
                continue
            itype = item.get("type")
            if itype in ("additional_tools", "mcp_tools"):
                continue  # These declarations are collected separately from conversation items.
            if itype in (None, "message"):
                body = _flatten_content(item.get("content"))
                if body:
                    role = item.get("role") or "user"
                    if role == "developer":
                        role = "system"
                    # 与相邻 function_call 的 assistant 文本合并到同一条，
                    # 避免打断 tool 序列
                    if role == "assistant" and messages \
                            and messages[-1].get("role") == "assistant":
                        prev = messages[-1]
                        if prev.get("content"):
                            prev["content"] = str(prev["content"]) + "\n" + str(body)
                        else:
                            prev["content"] = body
                        if pending_reasoning and "reasoning_content" not in prev:
                            prev["reasoning_content"] = pending_reasoning
                            pending_reasoning = ""
                    else:
                        msg_dict = {"role": role, "content": body}
                        if role == "assistant" and pending_reasoning:
                            msg_dict["reasoning_content"] = pending_reasoning
                            pending_reasoning = ""
                        messages.append(msg_dict)
            elif itype == "reasoning":
                r_text = ""
                summ = item.get("summary")
                if isinstance(summ, list):
                    r_text = "\n".join(p.get("text", "") for p in summ
                                       if isinstance(p, dict) and p.get("text"))
                elif isinstance(summ, str):
                    r_text = summ
                if not r_text:
                    cnt = item.get("content")
                    if isinstance(cnt, str):
                        r_text = cnt
                    elif isinstance(cnt, list):
                        r_text = _flatten_content(cnt)
                if r_text:
                    if messages and messages[-1].get("role") == "assistant":
                        messages[-1]["reasoning_content"] = r_text
                    else:
                        pending_reasoning = r_text
            elif itype == "function_call_output":
                raw_out = item.get("output")
                if isinstance(raw_out, list):
                    content = _flatten_content(raw_out)
                elif isinstance(raw_out, dict):
                    if raw_out.get("type") in ("input_image", "image_url", "image") \
                            or "image_url" in raw_out:
                        content = _flatten_content([raw_out])
                    else:
                        content = json.dumps(raw_out, ensure_ascii=False)
                elif isinstance(raw_out, str):
                    content = raw_out
                else:
                    content = str(raw_out)
                messages.append({
                    "role": "tool",
                    "tool_call_id": item.get("call_id") or "",
                    "content": content,
                })
            elif itype == "function_call":
                tc_item = {
                    "id": item.get("call_id") or item.get("id") or "",
                    "type": "function",
                    "function": {
                        "name": item.get("name") or "",
                        "arguments": item.get("arguments") or "{}",
                    },
                }
                if messages and messages[-1].get("role") == "assistant":
                    prev = messages[-1]
                    if "tool_calls" in prev:
                        prev["tool_calls"].append(tc_item)
                    else:
                        prev["tool_calls"] = [tc_item]
                    if pending_reasoning and "reasoning_content" not in prev:
                        prev["reasoning_content"] = pending_reasoning
                        pending_reasoning = ""
                else:
                    msg_dict = {"role": "assistant", "content": "",
                                "tool_calls": [tc_item]}
                    if pending_reasoning:
                        msg_dict["reasoning_content"] = pending_reasoning
                        pending_reasoning = ""
                    messages.append(msg_dict)
            elif itype == "custom_tool_call":
                raw_input = item.get("input")
                if isinstance(raw_input, (dict, list)):
                    raw_input = json.dumps(raw_input, ensure_ascii=False)
                if not isinstance(raw_input, str):
                    raw_input = "" if raw_input is None else str(raw_input)
                tc_item = {
                    "id": item.get("call_id") or item.get("id") or "",
                    "type": "function",
                    "function": {
                        "name": item.get("name") or "",
                        "arguments": json.dumps({"input": raw_input},
                                                ensure_ascii=False),
                    },
                }
                if messages and messages[-1].get("role") == "assistant":
                    prev = messages[-1]
                    if "tool_calls" in prev:
                        prev["tool_calls"].append(tc_item)
                    else:
                        prev["tool_calls"] = [tc_item]
                    if pending_reasoning and "reasoning_content" not in prev:
                        prev["reasoning_content"] = pending_reasoning
                        pending_reasoning = ""
                else:
                    msg_dict = {"role": "assistant", "content": "",
                                "tool_calls": [tc_item]}
                    if pending_reasoning:
                        msg_dict["reasoning_content"] = pending_reasoning
                        pending_reasoning = ""
                    messages.append(msg_dict)
            elif itype == "custom_tool_call_output":
                raw_out = item.get("output")
                if isinstance(raw_out, list):
                    content = _flatten_content(raw_out)
                elif isinstance(raw_out, dict):
                    content = json.dumps(raw_out, ensure_ascii=False)
                elif isinstance(raw_out, str):
                    content = raw_out
                else:
                    content = str(raw_out)
                messages.append({
                    "role": "tool",
                    "tool_call_id": item.get("call_id") or "",
                    "content": content,
                })
            else:
                # 未知 item 不静默丢弃：丢工具调用会让上游记录不一致
                log("responses: WARNING unhandled input item type=%r keys=%s"
                    % (itype, sorted(item.keys())[:8]))
    chat = {"model": payload.get("model"), "messages": messages}
    for key in ("temperature", "top_p", "seed"):
        if payload.get(key) is not None:
            chat[key] = payload[key]
    if payload.get("max_output_tokens") is not None:
        chat["max_tokens"] = payload["max_output_tokens"]
    for key in ("reasoning", "reasoning_effort", "thinking", "thinking_budget",
                "reasoning_budget_tokens", "preserve_thinking", "enable_thinking",
                "extra_body"):
        if key in payload:
            chat[key] = payload[key]
    # Responses historically gives reasoning.effort priority over its top-level alias.
    reasoning = payload.get("reasoning")
    if isinstance(reasoning, dict) and reasoning.get("effort"):
        chat["reasoning_effort"] = reasoning["effort"]
    # issue #127：工具清单可能分两处（顶层 tools + input 里的 additional_tools），
    # 且可能包在 type:"namespace" 容器里。先合并再展平，最后才做类型过滤。
    _raw_tools = _responses_tool_declarations(payload)
    if _raw_tools:
        _flat_tools, _ns_map = _flatten_ns_tools(_raw_tools)
        if hosted_web:
            _flat_tools = [t for t in _flat_tools if t.get("type") not in
                           qoder_webtools.SEARCH_DECL_TYPES + qoder_webtools.FETCH_DECL_TYPES]
        chat["tools"] = _tools_for_chat(_flat_tools)
        if _ns_map:
            # 回程补 namespace 用（不下发给上游）
            chat["_qd_tool_ns"] = _ns_map
    if payload.get("tool_choice"):
        chat["tool_choice"] = payload["tool_choice"]
    if payload.get("parallel_tool_calls") is not None:
        chat["parallel_tool_calls"] = payload["parallel_tool_calls"]
    else:
        # Responses 语义默认允许并行工具调用（显式传出，避免上游按串行处理）
        chat["parallel_tool_calls"] = True
    if isinstance(payload.get("stream_options"), dict):
        chat["stream_options"] = payload["stream_options"]
    _note_ignored_responses(payload, implemented=("include", "metadata") if hosted_web else ())
    return chat


def _responses_usage(u):
    if not u:
        return None
    det = u.get("completion_tokens_details") or {}
    pdet = u.get("prompt_tokens_details") or {}
    return {
        "input_tokens": u.get("prompt_tokens") or 0,
        "input_tokens_details": {
            "cached_tokens": u.get("cached_tokens")
            or u.get("prompt_cache_hit_tokens")
            or det.get("cached_tokens") or pdet.get("cached_tokens") or 0,
        },
        "output_tokens": u.get("completion_tokens") or 0,
        "output_tokens_details": {
            "reasoning_tokens": det.get("reasoning_tokens") or 0},
        "total_tokens": u.get("total_tokens") or 0,
    }


def _response_model_identity(requested, resolved=None):
    """Unknown actual identity is explicit; never label a requested alias actual."""
    actual = resolved if isinstance(resolved, str) and resolved.strip() else None
    return {"model": actual or "", "requested_model": requested,
            "resolved_model": actual}


_RESPONSES_INCOMPLETE_REASONS = {
    "length": "max_output_tokens",
    "content_filter": "content_filter",
}


def chat_to_response(chat_obj, model, custom_names=None, ns_map=None,
                     allowed_names=None):
    """Fold a Chat Completions object into a Responses API response object.

    custom_names: the set of tool names the client declared as freeform.
    Calls to those tools are re-inflated into custom_tool_call items so
    clients such as Codex recognise them.
    """
    custom_names = custom_names or set()
    choice = (chat_obj.get("choices") or [{}])[0]
    msg = choice.get("message") or {}
    text = msg.get("content") or ""
    reasoning = msg.get("reasoning_content") or ""
    incomplete_reason = _RESPONSES_INCOMPLETE_REASONS.get(choice.get("finish_reason"))
    status = "incomplete" if incomplete_reason else "completed"
    output = []
    if reasoning:
        output.append({
            "id": _new_id("rs_"),
            "type": "reasoning",
            "status": "completed",
            "summary": [{"type": "summary_text", "text": reasoning}],
        })
    for tc in msg.get("tool_calls") or []:
        fn = tc.get("function") or {}
        call_id = tc.get("id") or _new_id("call_")
        name = fn.get("name") or ""
        arguments = fn.get("arguments") or ""
        if name and name in custom_names:
            output.append(_stamp_tool_namespace({
                "id": _new_id("ctc_"),
                "type": "custom_tool_call",
                "status": "completed",
                "call_id": call_id,
                "name": name,
                "input": _unwrap_custom_input(arguments),
            }, ns_map))
        else:
            output.append(_stamp_tool_namespace({
                "id": _new_id("fc_"),
                "type": "function_call",
                "status": "completed",
                "call_id": call_id,
                "name": name,
                "arguments": "{}" if isinstance(arguments, str) and not arguments.strip() else arguments,
            }, ns_map))
    # DeepSeek DSML 工具调用回退
    if not (msg.get("tool_calls")):
        dsml_calls, clean_t = parse_dsml_tool_calls(text)
        if dsml_calls:
            for dc in dsml_calls:
                output.append({
                    "id": _new_id("fc_"),
                    "type": "function_call",
                    "status": "completed",
                    "call_id": dc.get("id") or _new_id("call_"),
                    "name": dc.get("name") or "",
                    "arguments": dc.get("arguments") or "{}",
                })
            text = clean_t
    # issue #137：伪 XML 工具调用回退（`<tool_call>Name {json}</tool_call>`）。
    # 与 DSML 回退同位：客户端（Codex 等）走 Responses 协议时同样不许把这种
    # 标签当正文透传。
    if not (msg.get("tool_calls")) and TOOL_CALL_OPEN in text.lower():
        tag_calls, clean_t = parse_tool_call_tags(text, allowed_names)
        for tc in tag_calls or []:
            output.append({
                "id": _new_id("fc_"),
                "type": "function_call",
                "status": "completed",
                "call_id": tc.get("id") or _new_id("call_"),
                "name": (tc.get("function") or {}).get("name") or "",
                "arguments": (tc.get("function") or {}).get("arguments") or "{}",
            })
        if tag_calls:
            text = clean_t or ""
    if text or not output:
        output.append({
            "id": _new_id("msg_"),
            "type": "message",
            "status": status,
            "role": "assistant",
            "content": [{"type": "output_text", "text": text,
                         "annotations": []}] if text else [],
        })
    obj = {
        "id": _new_id("resp_"),
        "object": "response",
        "created_at": int(time.time()),
        "status": status,
        "model": model,
        "output": output,
        "output_text": text,
        "parallel_tool_calls": True,
        "tool_choice": "auto",
        "tools": [],
        "metadata": {},
    }
    obj.update(_response_model_identity(
        model, chat_obj.get("resolved_model", chat_obj.get("model"))))
    u = _responses_usage(chat_obj.get("usage"))
    if u:
        obj["usage"] = u
    if incomplete_reason:
        obj["incomplete_details"] = {"reason": incomplete_reason}
    return obj


def stream_responses_events(inner_lines, model, holder):
    """Yield Responses-API SSE frames translated from chat-completions chunks.

    inner_lines: 已解包的 "data: {chunk}" 行迭代器（iter_inner_sse 输出）。
    """
    resp_id, msg_id, rs_id = _new_id("resp_"), _new_id("msg_"), _new_id("rs_")
    created = int(time.time())
    # 上游重开后本生成器会被重建：若 seq 从 0 重来，客户端看到的
    # sequence_number 会回退。从 holder 恢复历史最大号，保证严格单调。
    seq = int(holder.get("seq") or 0) if isinstance(holder, dict) else 0
    if isinstance(holder, dict):
        holder["resp_id"] = resp_id
    text_parts, reason_parts = [], []
    outputs = []
    reason_index = None
    msg_index = None
    finish = "stop"
    usage = None
    tool_calls_map = {}
    text_buffer = ""
    dsml_tool_calls = []
    custom_names = set(holder.get("custom_names") or ())

    def resp_obj(status):
        obj = {
            "id": resp_id,
            "object": "response",
            "created_at": created,
            "status": status,
            "model": model,
            "output": [o for o in outputs if o],
            "output_text": "".join(text_parts),
            "parallel_tool_calls": True,
            "tool_choice": "auto",
            "tools": [],
            "metadata": {},
        }
        obj.update(_response_model_identity(model, holder.get("resolved_model")))
        u = _responses_usage(usage)
        if u:
            obj["usage"] = u
        return obj

    def ev(etype, payload_obj):
        nonlocal seq
        seq += 1
        if isinstance(holder, dict):
            holder["seq"] = seq        # 供外层补发终态事件时续号
        data = {"type": etype, "sequence_number": seq}
        data.update(payload_obj)
        body = json.dumps(data, ensure_ascii=False)
        return ("event: " + etype + "\ndata: " + body + "\n\n").encode("utf-8")

    def reason_item(status):
        return {
            "id": rs_id,
            "type": "reasoning",
            "status": status,
            "summary": [{"type": "summary_text", "text": "".join(reason_parts)}],
        }

    def msg_item(status):
        item = {"id": msg_id, "type": "message", "status": status,
                "role": "assistant", "content": []}
        if text_parts:
            item["content"] = [{"type": "output_text",
                                "text": "".join(text_parts),
                                "annotations": []}]
        return item

    yield ev("response.created", {"response": resp_obj("in_progress")})
    yield ev("response.in_progress", {"response": resp_obj("in_progress")})
    announced_model = holder.get("resolved_model")
    for raw in inner_lines:
        data = strip_data_prefix(raw.decode("utf-8", "replace")
                                 if isinstance(raw, bytes) else raw)
        if not data or data == "[DONE]":
            continue
        try:
            chunk = json.loads(data)
        except Exception:
            continue
        _capture_model_identity(chunk, holder)
        if holder.get("resolved_model") != announced_model:
            announced_model = holder.get("resolved_model")
            yield ev("response.in_progress", {"response": resp_obj("in_progress")})
        if usage is None and chunk.get("usage"):
            usage = chunk["usage"]
            holder["usage"] = usage
        for choice in chunk.get("choices") or []:
            delta = choice.get("delta") or {}
            piece = delta.get("reasoning_content")
            if piece:
                if reason_index is None:
                    reason_index = len(outputs)
                    outputs.append(None)
                    yield ev("response.output_item.added",
                             {"output_index": reason_index,
                              "item": reason_item("in_progress")})
                    yield ev("response.reasoning_summary_part.added", {
                        "item_id": rs_id, "output_index": reason_index,
                        "summary_index": 0,
                        "part": {"type": "summary_text", "text": ""},
                    })
                reason_parts.append(piece)
                yield ev("response.reasoning_summary_text.delta", {
                    "item_id": rs_id, "output_index": reason_index,
                    "summary_index": 0, "delta": piece,
                })
            for tc in delta.get("tool_calls") or []:
                idx = tc.get("index", 0)
                fn = tc.get("function") or {}
                fn_name = fn.get("name") or ""
                fn_args = fn.get("arguments") or ""
                call_id = tc.get("id") or ""
                if idx not in tool_calls_map:
                    out_idx = len(outputs)
                    outputs.append(None)
                    c_id = call_id or _new_id("call_")
                    is_custom = bool(fn_name) and fn_name in custom_names
                    entry = {
                        "output_index": out_idx,
                        "id": c_id,
                        "name": fn_name,
                        "arguments": "",
                        "arguments_started": False,
                        "custom": is_custom,
                        "item_id": _new_id("ctc_" if is_custom else "fc_"),
                    }
                    tool_calls_map[idx] = entry
                    item = {"id": entry["item_id"], "status": "in_progress",
                            "call_id": c_id, "name": fn_name}
                    # issue #127：namespace 必须在 added 帧就带上，
                    # 否则客户端按 (name, namespace, kind) 匹配不到执行器
                    _stamp_tool_namespace(item, (holder or {}).get("tool_ns"))
                    if is_custom:
                        item["type"] = "custom_tool_call"
                        item["input"] = ""
                    else:
                        item["type"] = "function_call"
                        item["arguments"] = ""
                    yield ev("response.output_item.added",
                             {"output_index": out_idx, "item": item})
                else:
                    entry = tool_calls_map[idx]
                    if fn_name and not entry["name"]:
                        entry["name"] = fn_name
                        if fn_name in custom_names:
                            entry["custom"] = True
                if fn_args:
                    entry["arguments"] += fn_args
                    if not entry["custom"] and (entry["arguments_started"] or fn_args.strip()):
                        fragment = fn_args if entry["arguments_started"] else entry["arguments"]
                        entry["arguments_started"] = True
                        yield ev("response.function_call_arguments.delta", {
                            "output_index": entry["output_index"],
                            "item_id": entry["item_id"],
                            "call_id": entry["id"],
                            "delta": fragment,
                        })
            piece = delta.get("content")
            if piece:
                if msg_index is None:
                    if reason_index is not None:
                        full_r = "".join(reason_parts)
                        yield ev("response.reasoning_summary_text.done", {
                            "item_id": rs_id, "output_index": reason_index,
                            "summary_index": 0, "text": full_r,
                        })
                        yield ev("response.reasoning_summary_part.done", {
                            "item_id": rs_id, "output_index": reason_index,
                            "summary_index": 0,
                            "part": {"type": "summary_text", "text": full_r},
                        })
                        outputs[reason_index] = reason_item("completed")
                        yield ev("response.output_item.done",
                                 {"output_index": reason_index,
                                  "item": outputs[reason_index]})
                    msg_index = len(outputs)
                    outputs.append(None)
                    yield ev("response.output_item.added", {
                        "output_index": msg_index,
                        "item": {"id": msg_id, "type": "message",
                                 "status": "in_progress", "role": "assistant",
                                 "content": []},
                    })
                    yield ev("response.content_part.added", {
                        "item_id": msg_id, "output_index": msg_index,
                        "content_index": 0,
                        "part": {"type": "output_text", "text": "",
                                 "annotations": []},
                    })
                # DSML 缓冲：不把原始 DSML 标签流给客户端
                text_buffer += piece
                # issue #16-B1：散文与 marker 同帧 -> 先把 marker 之前的散文
                # 发出（不拖字），marker 起留在缓冲里等流末判定。
                # 含 "<" 的散文不走这条捷径（交给下面的 DSML 剥离逻辑）。
                _emit16, _hold16 = _find_marker_split(text_buffer)
                if _hold16 and _emit16 and "<" not in _emit16:
                    text_parts.append(_emit16)
                    yield ev("response.output_text.delta", {
                        "item_id": msg_id, "output_index": msg_index,
                        "content_index": 0, "delta": _emit16,
                    })
                    text_buffer = _hold16
                # 泄漏回读（issue #8）：缓冲本身是标记/候选时先压住，流末统一判定。
                _leak_defer = _marker_starts_at(text_buffer) or (
                    not any(text_parts) and (
                        _leak_prefix_hold(text_buffer)
                        or _tool_echo_prefix_hold(text_buffer)))
                while text_buffer and not _leak_defer:
                    idx = text_buffer.find("<")
                    if idx == -1:
                        text_parts.append(text_buffer)
                        yield ev("response.output_text.delta", {
                            "item_id": msg_id, "output_index": msg_index,
                            "content_index": 0, "delta": text_buffer,
                        })
                        text_buffer = ""
                        break
                    m = DSML_CALLS_RE.search(text_buffer)
                    if m and m.start() == idx:
                        if idx > 0:
                            lead = text_buffer[:idx]
                            text_parts.append(lead)
                            yield ev("response.output_text.delta", {
                                "item_id": msg_id, "output_index": msg_index,
                                "content_index": 0, "delta": lead,
                            })
                        calls_found, _ = parse_dsml_tool_calls(m.group(0))
                        if calls_found:
                            dsml_tool_calls.extend(calls_found)
                        text_buffer = text_buffer[m.end():]
                        continue
                    cand = text_buffer[idx:idx + 30]
                    is_cand = ("DSML" in cand) or (
                        len(cand) < 10 and not any(c in cand
                                                   for c in (" ", "\t", "\n", ">")))
                    if is_cand:
                        lead = text_buffer[:idx]
                        text_parts.append(lead)
                        yield ev("response.output_text.delta", {
                            "item_id": msg_id, "output_index": msg_index,
                            "content_index": 0, "delta": lead,
                        })
                        text_buffer = text_buffer[idx:]
                        break
                    else:
                        next_lt = text_buffer[idx + 1:].find("<")
                        if next_lt != -1:
                            flush_len = idx + 1 + next_lt
                            lead = text_buffer[:flush_len]
                            text_parts.append(lead)
                            yield ev("response.output_text.delta", {
                                "item_id": msg_id, "output_index": msg_index,
                                "content_index": 0, "delta": lead,
                            })
                            text_buffer = text_buffer[flush_len:]
                        else:
                            text_parts.append(text_buffer)
                            yield ev("response.output_text.delta", {
                                "item_id": msg_id, "output_index": msg_index,
                                "content_index": 0, "delta": text_buffer,
                            })
                            text_buffer = ""
                            break
            if choice.get("finish_reason"):
                finish = choice["finish_reason"]
    if reason_index is not None and outputs[reason_index] is None:
        full_r = "".join(reason_parts)
        yield ev("response.reasoning_summary_text.done", {
            "item_id": rs_id, "output_index": reason_index,
            "summary_index": 0, "text": full_r,
        })
        yield ev("response.reasoning_summary_part.done", {
            "item_id": rs_id, "output_index": reason_index,
            "summary_index": 0,
            "part": {"type": "summary_text", "text": full_r},
        })
        outputs[reason_index] = reason_item("completed")
        yield ev("response.output_item.done",
                 {"output_index": reason_index, "item": outputs[reason_index]})
    # 1. 已完成的结构化工具调用
    for idx in sorted(tool_calls_map.keys()):
        entry = tool_calls_map[idx]
        if entry.get("custom"):
            # The upstream function wraps freeform input in JSON. Decode the
            # complete string once so deltas and the final item agree.
            custom_input = _unwrap_custom_input(entry["arguments"])
            if custom_input:
                yield ev("response.custom_tool_call_input.delta", {
                    "output_index": entry["output_index"],
                    "item_id": entry["item_id"],
                    "call_id": entry["id"],
                    "delta": custom_input,
                })
            yield ev("response.custom_tool_call_input.done", {
                "output_index": entry["output_index"],
                "item_id": entry["item_id"],
                "call_id": entry["id"],
                "input": custom_input,
            })
            fc_item = _stamp_tool_namespace({
                "id": entry["item_id"],
                "type": "custom_tool_call",
                "status": "completed",
                "call_id": entry["id"],
                "name": entry["name"],
                "input": custom_input,
            }, (holder or {}).get("tool_ns"))
        else:
            arguments = entry["arguments"]
            if not entry["arguments_started"]:
                arguments = "{}"
                yield ev("response.function_call_arguments.delta", {
                    "output_index": entry["output_index"],
                    "item_id": entry["item_id"],
                    "call_id": entry["id"],
                    "delta": arguments,
                })
            yield ev("response.function_call_arguments.done", {
                "output_index": entry["output_index"],
                "item_id": entry["item_id"],
                "call_id": entry["id"],
                "arguments": arguments,
            })
            fc_item = _stamp_tool_namespace({
                "id": entry["item_id"],
                "type": "function_call",
                "status": "completed",
                "call_id": entry["id"],
                "name": entry["name"],
                "arguments": arguments,
            }, (holder or {}).get("tool_ns"))
        outputs[entry["output_index"]] = fc_item
        yield ev("response.output_item.done",
                 {"output_index": entry["output_index"], "item": fc_item})
    # 冲刷剩余缓冲文本
    if text_buffer:
        if not tool_calls_map and not dsml_tool_calls:
            _raise_unstructured_tool_echo(text_buffer, holder.get("allowed_names"))
        leak_calls, leak_clean = (None, text_buffer)
        dropped_leak = False
        dropped_tool_echo = False
        dropped_bad_args = False
        # issue #16-B1：散文已先发出时 any(text_parts) 为真，但缓冲本身若以
        # 标记开头（切分后剩下的回声块）仍必须走回读/吞掉判定，否则会漏。
        if not any(text_parts) or _marker_starts_at(text_buffer):
            leak_calls, leak_clean = parse_leaked_tool_calls(
                text_buffer, holder.get("allowed_names"))
            # issue #37（fail-closed）**先于 #9/#11**：坏参数块的外层数组完整
            # 合法，带 DSML/围栏残片时会被 _leaked_partial_droppable 误判成
            # 「截断」并静默吞掉（正常完成）——那既不是失败也不是恢复。
            if leak_calls is None and _echo_with_bad_args(
                    text_buffer, holder.get("allowed_names")):
                dropped_bad_args = True
            elif leak_calls is None and _leaked_partial_droppable(
                    text_buffer, holder.get("allowed_names")):
                dropped_leak = True
            elif leak_calls is None and _tool_echo_droppable(
                    text_buffer, holder.get("allowed_names")):
                dropped_tool_echo = True
        if leak_calls:
            dsml_tool_calls.extend(
                {"id": c.get("id"),
                 "name": (c.get("function") or {}).get("name") or "",
                 "arguments": (c.get("function") or {}).get("arguments") or "{}"}
                for c in leak_calls)
            calls_rem, clean_rem = None, leak_clean
        elif dropped_leak:
            # issue #72：客户端声明了 tools、本轮又没恢复出任何调用时，
            # **不能以 response.completed 收尾**（agent 会误判任务完成）。
            _allowed72 = holder.get("allowed_names") or set()
            _kind72 = ("marker_only" if _marker_only_echo(text_buffer)
                       else "partial_array")
            log("dropped truncated leaked tool-call echo (%d chars, %s, "
                "tools_declared=%d) — failing the turn closed (issue #72)"
                % (len(text_buffer), _kind72, len(_allowed72)),
                level="WARN", tag="chat")
            raise EmptyToolEcho(len(text_buffer), _kind72)
        elif dropped_tool_echo:
            # issue #11：工具结果回声块 -> 同样吞掉，不走 DSML 回退。
            log("dropped leaked tool-result echo (%d chars) — issue #11"
                % len(text_buffer), level="WARN", tag="chat")
            calls_rem, clean_rem = None, None
        elif dropped_bad_args:
            # issue #37（fail-closed）：不输出协议，也不走正常完成——抛错，
            # 由 Responses 出口发 response.failed。
            log("tool-call echo has invalid JSON arguments (%d chars) — "
                "failing the turn closed (issue #37)" % len(text_buffer),
                level="WARN", tag="chat")
            raise InvalidToolArguments()
        else:
            calls_rem, clean_rem = parse_dsml_tool_calls(text_buffer)
            if not calls_rem:
                # issue #49 方向 C：Responses 侧同样留痕（DSML 也解析不出来时）
                _log_unrecovered_leak(clean_rem or text_buffer, "responses")
                # issue #120 后续：Responses 侧也不许把残片当正文补发。
                # 空壳残片（只有标记 + 空标签）直接丢：text_buffer 不清空就不会进
                # text_parts，等于静默丢弃；带协议结构又还原不了的走 502 出口。
                _allowed_resp = holder.get("allowed_names") or set()
                if (not _leak_garbage_only(clean_rem or text_buffer)
                        and _allowed_resp
                        and (_leak_residue_present(_outside_fences(text_buffer))
                             or _dsml_residue_present(_outside_fences(text_buffer)))
                        and not _echo_names_all_undeclared(text_buffer, _allowed_resp)):
                    log("unrecovered leak residue in tools session (%d chars) — "
                        "failing the turn closed (responses)" % len(text_buffer),
                        level="WARN", tag="chat")
                    raise EmptyToolEcho(len(text_buffer), "unrecovered_responses")
        if calls_rem:
            dsml_tool_calls.extend(calls_rem)
        if clean_rem:
            text_parts.append(clean_rem)
            if msg_index is not None:
                yield ev("response.output_text.delta", {
                    "item_id": msg_id, "output_index": msg_index,
                    "content_index": 0, "delta": clean_rem,
                })
        text_buffer = ""
    # 2. DSML 回退：无结构化工具调用时用解析出的 DSML 调用
    full_text = "".join(text_parts)
    dsml_calls = dsml_tool_calls
    if not dsml_calls:
        extra_calls, clean_text = parse_dsml_tool_calls(full_text)
        if extra_calls:
            dsml_calls = extra_calls
            full_text = clean_text
    if dsml_calls and not tool_calls_map:
        for dc in dsml_calls:
            out_idx = len(outputs)
            fc_item = {
                "id": _new_id("fc_"),
                "type": "function_call",
                "status": "completed",
                "call_id": dc.get("id") or _new_id("call_"),
                "name": dc.get("name") or "",
                "arguments": dc.get("arguments") or "{}",
            }
            outputs.append(fc_item)
            yield ev("response.output_item.added", {
                "output_index": out_idx,
                "item": dict(fc_item, status="in_progress", arguments=""),
            })
            yield ev("response.function_call_arguments.delta", {
                "output_index": out_idx,
                "call_id": fc_item["call_id"],
                "delta": fc_item["arguments"],
            })
            yield ev("response.function_call_arguments.done", {
                "output_index": out_idx,
                "call_id": fc_item["call_id"],
                "arguments": fc_item["arguments"],
            })
            yield ev("response.output_item.done",
                     {"output_index": out_idx, "item": fc_item})
    incomplete_reason = _RESPONSES_INCOMPLETE_REASONS.get(finish)
    status = "incomplete" if incomplete_reason else "completed"
    # 3. 有文本或没有任何输出项时，补 message 项
    has_other_items = any(o for o in outputs if o)
    if msg_index is not None or full_text or not has_other_items:
        if msg_index is None:
            msg_index = len(outputs)
            outputs.append(None)
            yield ev("response.output_item.added", {
                "output_index": msg_index,
                "item": {"id": msg_id, "type": "message",
                         "status": "in_progress", "role": "assistant",
                         "content": []},
            })
            yield ev("response.content_part.added", {
                "item_id": msg_id, "output_index": msg_index,
                "content_index": 0,
                "part": {"type": "output_text", "text": "",
                         "annotations": []},
            })
        yield ev("response.output_text.done", {
            "item_id": msg_id, "output_index": msg_index,
            "content_index": 0, "text": full_text,
        })
        yield ev("response.content_part.done", {
            "item_id": msg_id, "output_index": msg_index,
            "content_index": 0,
            "part": {"type": "output_text", "text": full_text,
                     "annotations": []},
        })
        outputs[msg_index] = msg_item(status)
        yield ev("response.output_item.done",
                 {"output_index": msg_index, "item": outputs[msg_index]})
    final = resp_obj(status)
    if incomplete_reason:
        final["incomplete_details"] = {"reason": incomplete_reason}
    yield ev("response." + status, {"response": final})


def _responses_completed_quiet(holder, model=""):
    """issue #135：lenient 模式下用「正常完成」收尾（保留已产出的正文）。"""
    holder = holder or {}
    text = holder.get("text") or holder.get("content") or ""
    return ("event: response.completed\ndata: " + json.dumps({
        "type": "response.completed",
        "response": {
            "id": holder.get("id") or "resp_lenient",
            "object": "response",
            "status": "completed",
            **_response_model_identity(model, holder.get("resolved_model")),
            "output": ([{"type": "message", "role": "assistant",
                          "content": [{"type": "output_text", "text": text}]}]
                        if text else []),
            "usage": _responses_usage(holder.get("usage")) or {},
        },
    }, ensure_ascii=False) + "\n\n")


def _responses_failed_frame(holder, code, message):
    """Responses 流的终态失败事件（response.failed）。

    stream_responses_events 的 ev() 闭包把最新 sequence_number 同步进
    holder["seq"]，这里在其上 +1 续号，保证严格大于已发出的事件——
    Responses 客户端只认终态事件，缺了它会一直等（原实现只 _sse_end）。
    """
    seq = int((holder or {}).get("seq") or 0) + 1
    data = {
        "type": "response.failed",
        "sequence_number": seq,
        "response": {
            "id": (holder or {}).get("resp_id") or _new_id("resp_"),
            "object": "response",
            "status": "failed",
            "error": {"code": str(code), "message": message},
        },
    }
    return ("event: response.failed\ndata: "
            + json.dumps(data, ensure_ascii=False) + "\n\n").encode("utf-8")
