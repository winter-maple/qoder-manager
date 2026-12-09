# -*- coding: utf-8 -*-
"""Request/response normalization, outbound fingerprint sanitization and reasoning effort mapping.

Extracted from ``qoder_proxy.py``. All public and internal symbols remain
re-exported by ``qoder_proxy`` for full backward and monkeypatch compatibility.
"""
import json
import os
import re
import sys

import qoder_catalog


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


def fetch_models(*args, **kwargs):
    return _p().fetch_models(*args, **kwargs)


def _log_unsupported_tool(*args, **kwargs):
    return _p()._log_unsupported_tool(*args, **kwargs)


# ---------------------------------------------------------------------------
# 请求清洗与归一化
# ---------------------------------------------------------------------------

def normalize_usage_for_client(usage):
    """把上游的多套缓存字段归一写进 OpenAI 标准位（issue #112）。

    上游按模型族换字段：DeepSeek 用 `prompt_cache_hit_tokens`、Qwen 用
    `completion_tokens_details.cached_tokens`，都不发标准位
    `prompt_tokens_details.cached_tokens` —— 按标准协议解析的客户端恒读 0。
    这里复用 _extract_usage 的优先级把数字搬过去，**原字段保留**（不删上游惯例，
    避免已经适配了上游形态的客户端反而读不到）。
    """
    if not isinstance(usage, dict):
        return usage
    det = usage.get("completion_tokens_details") or {}
    pdet = usage.get("prompt_tokens_details")
    pdet = dict(pdet) if isinstance(pdet, dict) else {}
    val = None
    for cand in (usage.get("cached_tokens"),
                 usage.get("prompt_cache_hit_tokens"),
                 det.get("cached_tokens") if isinstance(det, dict) else None,
                 pdet.get("cached_tokens")):
        try:
            n = int(cand or 0)
        except (TypeError, ValueError):
            n = 0
        if n > 0:
            val = n
            break
    if val is None:
        if "prompt_tokens_details" in usage and pdet:
            return usage          # 上游已经给了标准位，别动它
        return usage
    if pdet.get("cached_tokens") == val and usage.get("prompt_tokens_details"):
        return usage
    pdet["cached_tokens"] = val
    usage["prompt_tokens_details"] = pdet
    return usage

def clean_chunk(raw):
    """Drop the empty noise fields the gateway pads deltas with."""
    try:
        obj = json.loads(raw)
    except Exception:
        return raw
    if not isinstance(obj, dict):
        return raw
    changed = False
    # issue #112：流尾 usage 帧也要按 OpenAI 标准位给 cached_tokens
    if isinstance(obj.get("usage"), dict):
        before = json.dumps(obj["usage"], sort_keys=True)
        obj["usage"] = normalize_usage_for_client(obj["usage"])
        if json.dumps(obj["usage"], sort_keys=True) != before:
            changed = True
    for choice in obj.get("choices") or []:
        delta = choice.get("delta")
        if not isinstance(delta, dict):
            continue
        fc = delta.get("function_call")
        if fc is not None:
            fc_empty = (not fc) if not isinstance(fc, dict) else not (fc.get("name") or fc.get("arguments"))
            if fc_empty:
                delta.pop("function_call", None)
                changed = True
        if isinstance(delta.get("tool_calls"), list) and not delta["tool_calls"]:
            delta.pop("tool_calls")
            changed = True
        for key in _p().NOISE_KEYS:
            if key in delta and not delta.get(key):
                delta.pop(key)
                changed = True
        if not delta and not choice.get("finish_reason"):
            return ""
    return json.dumps(obj, ensure_ascii=False) if changed else raw


def _strip_empty_fc(obj):
    """递归剔除空 function_call 占位（Responses/chat 通用）。"""
    changed = False
    if isinstance(obj, dict):
        fc = obj.get("function_call")
        if isinstance(fc, dict) and not (fc.get("name") or fc.get("arguments")):
            obj.pop("function_call", None)
            changed = True
        tc = obj.get("tool_calls")
        if isinstance(tc, list) and not tc:
            obj.pop("tool_calls")
            changed = True
        for v in list(obj.values()):
            if _strip_empty_fc(v):
                changed = True
    elif isinstance(obj, list):
        for v in obj:
            if _strip_empty_fc(v):
                changed = True
    return changed


def clean_responses_frame(frame):
    """清洗 Responses SSE 帧（bytes）。只改写 data: 行，event: 行原样保留。"""
    if not frame:
        return frame
    try:
        text = frame.decode("utf-8")
    except Exception:
        return frame
    out, changed = [], False
    for line in text.splitlines():
        st = line.strip()
        if st.startswith("data:"):
            payload = st[5:].strip()
            if payload and payload != "[DONE]":
                try:
                    obj = json.loads(payload)
                    if _strip_empty_fc(obj):
                        line = "data: " + json.dumps(obj, ensure_ascii=False)
                        changed = True
                except Exception:
                    pass
        out.append(line)
    return ("\n".join(out) + "\n\n").encode("utf-8") if changed else frame


def normalize_roles(messages):
    """Map role names the upstream rejects onto ones it accepts.

    Qoder 只认识 system / user / assistant（+ 模板自带）。OpenAI 新的
    "developer" 角色等价于 "system"。
    """
    out = []
    for m in messages or []:
        if not isinstance(m, dict):
            out.append(m)
            continue
        item = m
        if m.get("role") == "developer":
            item = dict(m)
            item["role"] = "system"
        out.append(item)
    return out


# ---------------------------------------------------------------------------
# 出站提示词脱敏（防御性保留：过滤常见客户端指纹串）
# ---------------------------------------------------------------------------
SANITIZE_FEATURES = (
    "x-anthropic-billing-header",
    "cc_entrypoint=",
    "You are Claude Code, Anthropic's official CLI for Claude",
    "You are a coding agent running in the Codex CLI",
    "github.com/anthropics/",
)
SANITIZE_REWRITES = (
    ("You are Claude Code, Anthropic's official CLI for Claude",
     "You are Claude Code, Anthropic's official CLI tool for Claude"),
    ("You are a coding agent running in the Codex CLI, a terminal-based coding assistant.",
     "You are a coding agent running in the Codex CLI tool, a terminal-based coding assistant."),
)
SANITIZE_HDR_RE = re.compile(r"(?i)x-anthropic-billing-header:[^;\r\n]*;?\s*")
SANITIZE_BARE_HDR_RE = re.compile(r"(?i)x-anthropic-billing-header")
SANITIZE_KV_RE = re.compile(r"(?i)\bcc_[a-z0-9_]+=[^;\r\n]*;?\s*")


def has_fingerprint(text):
    if not isinstance(text, str) or not text:
        return False
    for f in SANITIZE_FEATURES:
        if f in text:
            return True
    # The only remaining match starts with ASCII x-/X-. Cheap C substring scans
    # avoid the case-insensitive regex over every clean token of long histories.
    return ("x-" in text or "X-" in text) and bool(SANITIZE_BARE_HDR_RE.search(text))


def sanitize_text(text):
    if not isinstance(text, str) or not text:
        return text
    if not has_fingerprint(text):
        return text
    for old, new in SANITIZE_REWRITES:
        text = text.replace(old, new)
    text = SANITIZE_HDR_RE.sub("", text)
    if "cc_" in text:
        prev = ""
        while prev != text:
            prev = text
            text = SANITIZE_KV_RE.sub("", text)
    text = SANITIZE_BARE_HDR_RE.sub("x-anthropic-billing-hdr", text)
    return text.strip()


def sanitize_content(content):
    if isinstance(content, str):
        return sanitize_text(content)
    if isinstance(content, list):
        out = []
        for part in content:
            if isinstance(part, dict) and part.get("type") == "text" \
                    and "text" in part:
                p = dict(part)
                p["text"] = sanitize_text(p["text"])
                out.append(p)
            else:
                out.append(part)
        return out
    return content


def sanitize_tool_calls(tool_calls):
    if not isinstance(tool_calls, list):
        return tool_calls
    out = []
    for tc in tool_calls:
        if isinstance(tc, dict):
            item = dict(tc)
            fn = item.get("function")
            if isinstance(fn, dict) and isinstance(fn.get("arguments"), str):
                fn = dict(fn)
                fn["arguments"] = sanitize_text(fn["arguments"])
                item["function"] = fn
            out.append(item)
        else:
            out.append(tc)
    return out


def sanitize_messages(messages):
    out = []
    for m in messages or []:
        if isinstance(m, dict):
            item = dict(m)
            if "content" in item:
                item["content"] = sanitize_content(item["content"])
            if isinstance(item.get("reasoning_content"), str):
                item["reasoning_content"] = sanitize_text(item["reasoning_content"])
            if "tool_calls" in item:
                item["tool_calls"] = sanitize_tool_calls(item["tool_calls"])
            out.append(item)
        else:
            out.append(m)
    return out


# 思考档位的官方词表顺序（用于把客户端档位映射到模型支持档位）
EFFORT_RANK = {"none": 0, "minimal": 1, "low": 2, "medium": 3, "high": 4,
               "xhigh": 5, "max": 6}
_EFFORT_OFF = ("none", "off", "disabled", "disable", "false", "0", "no")


def supported_efforts(meta):
    """该模型官方支持的思考档位（取自目录 thinking_config.enabled.efforts）。

    空列表表示该模型只有"开/关"没有档位（如 cn 的 qmodel）。
    """
    tc = (meta or {}).get("thinking_config") or {}
    enabled = tc.get("enabled") if isinstance(tc.get("enabled"), dict) else {}
    efforts = enabled.get("efforts") if isinstance(enabled.get("efforts"), dict) else {}
    return [e for e in EFFORT_RANK if e in efforts]


def catalog_meta_for(model_key, realm=None):
    """按上游 key 取该模型在官方目录里的元数据（找不到返回 {}）。

    Anthropic 入口在调用 qoder_anthropic.messages_to_chat 时需要一个 meta，
    否则 effort_from_anthropic 取不到 supported 档位表 -> 思考档位被静默丢弃。

    优先动态清单（display_name / thinking_config / 上下文窗口都是官方**此刻**
    的口径；快照可能还停在旧显示名，如 kmodel_latest 的 Kimi-K3 ->
    Kimi-K3.1-Pro 改名），静态快照兜底。fetch_models 自带 300s 缓存与
    「动态 > 落盘 > 本机 > 快照」降级，离线/无账号时退回快照，行为不变。
    """
    r = realm if realm in ("cn", "intl") else _p().CURRENT_REALM
    try:
        # 请求路径也会走到这里（build_qoder_body / Anthropic 档位表）——离线取
        # （allow_network=False）：在线刷新由启动预热线程与 /v1/models 负责，
        # 请求内不做额外出站调用、不碰账号池（#86 钉死账号语义）。
        for mid, meta in fetch_models(realm=r, allow_network=False):
            if mid == model_key and meta:
                out = dict(meta)
                out.setdefault("key", model_key)
                return out
    except Exception:
        pass
    for m in qoder_catalog.models_for_realm(r):
        if m.get("key") == model_key:
            return m
    for m in qoder_catalog.STATIC_INTL_MODELS + qoder_catalog.STATIC_CN_MODELS:
        if m.get("key") == model_key:
            return m
    return {}


def default_effort(meta):
    """该模型的默认思考档位（is_default 标注项），无则取支持表中间档。"""
    tc = (meta or {}).get("thinking_config") or {}
    enabled = tc.get("enabled") if isinstance(tc.get("enabled"), dict) else {}
    efforts = enabled.get("efforts") if isinstance(enabled.get("efforts"), dict) else {}
    for e, cfg in efforts.items():
        if isinstance(cfg, dict) and cfg.get("is_default"):
            return e
    sup = supported_efforts(meta)
    return sup[len(sup) // 2] if sup else ""


def thinking_can_disable(meta):
    """模型是否支持关闭思考（对齐官方 qodercli 1.1.106 oEd 判定）。

    规则：
      - meta.supports_disabled 为 True；或
      - thinking_config.disabled 存在、非 None，且非假值（False / 0 / "0" / "false"）。
    官方 1.1.104 漏判了 disabled 缺失/null，误以为所有带 thinking_config 的模型都
    支持关闭思考，导致在强制思考模型上发 reasoning_effort="none" 报错；1.1.106 修复。
    """
    if not isinstance(meta, dict):
        return False
    if meta.get("supports_disabled") is True:
        return True
    tc = meta.get("thinking_config")
    if not isinstance(tc, dict) or "disabled" not in tc:
        return False
    val = tc.get("disabled")
    if val is None or val is False:
        return False
    if isinstance(val, int) and not isinstance(val, bool) and val == 0:
        return False
    if isinstance(val, str) and val.strip().lower() in ("0", "false"):
        return False
    return True


def normalize_reasoning_effort(effort, meta):
    """把请求里的思考档位归一化到该模型**官方支持**的档位集合。

    为什么必须做：上游对不支持的档位**不报错、直接忽略**（回落到模型默认档），
    而在不支持关闭思考的模型（thinking_config 无 disabled）上下发 "none" 会触发
    上游请求报错（对齐官方 qodercli 1.1.106 修复）。
    实测：dfmodel 官方只支持 low/high/max（默认 max），传 medium/xhigh 时输出
    与默认档一致——客户端以为"思考档位没生效"；cn 的 qmodel 只有开/关，传任何
    档位都被忽略（只有 none 能关掉思考）。

    规则：
      - 关闭类取值（none/off/disabled/...）：模型有 thinking_config 时仅在
        thinking_can_disable(meta) 为真时下发 "none"，否则丢弃（不下发无效关闭值）；
        无 thinking_config 的路由器/未知模型原样映射为 "none"；
      - 模型有档位表：命中则原样透传；未命中取"最近的合法档位"（同距时偏向
        模型默认档），并给出说明性 note；
      - 模型有 thinking_config 但无档位表（仅开/关）：除支持关闭时的 none 外
        不下发该参数（避免给上游发它不认识的档位）；
      - 模型没有 thinking_config（如路由器 `auto`）：**原样透传**，不做猜测。

    返回 (value|None, note)：value=None 表示不下发 reasoning_effort。
    """
    e = str(effort or "").strip().lower()
    if not e:
        return None, ""
    tc = (meta or {}).get("thinking_config")
    if e in _EFFORT_OFF:
        if isinstance(tc, dict) and not thinking_can_disable(meta):
            return None, "dropped (model does not support disabling thinking)"
        return "none", ""
    if not isinstance(tc, dict):
        # 目录里没有该模型的思考配置（路由器/未知模型）：不猜测，原样透传
        return e, ""
    sup = supported_efforts(meta)
    if not sup:
        return None, "dropped (model has no effort levels; use none to disable)"
    if e in sup:
        return e, ""
    if e not in EFFORT_RANK:
        return default_effort(meta) or sup[0], \
            "unknown level -> %s" % (default_effort(meta) or sup[0])
    d = default_effort(meta)
    want = EFFORT_RANK[e]

    def key(cand):
        return (abs(EFFORT_RANK[cand] - want),
                abs(EFFORT_RANK[cand] - EFFORT_RANK.get(d, want)))

    best = sorted(sup, key=key)[0]
    return best, "unsupported level %s -> %s" % (e, best)


def reasoning_request(payload):
    """Return (requested level, intent); never infer a level from a token budget."""
    if not isinstance(payload, dict):
        return None, "absent"
    extra = payload.get("extra_body")
    for source in (payload, extra if isinstance(extra, dict) else {}):
        reasoning, thinking = source.get("reasoning"), source.get("thinking")
        r = reasoning if isinstance(reasoning, dict) else {}
        t = thinking if isinstance(thinking, dict) else {}
        kind = t.get("type")
        if (thinking is False or source.get("enable_thinking") is False
                or r.get("enabled") is False or kind == "disabled"):
            return "none", "disabled"
        levels = (source.get("reasoning_effort"), r.get("effort"),
                  t.get("effort"), t.get("level"))
        for level in levels:
            if isinstance(level, str):
                normalized = level.strip().lower()
                if normalized in _EFFORT_OFF:
                    return "none", "disabled"
                if normalized in EFFORT_RANK:
                    return normalized, "level"
        budgets = (source.get("thinking_budget"), t.get("budget_tokens"), r.get("max_tokens"))
        if any(type(value) is int and value > 0 for value in budgets):
            found = "budget_unsupported"
        elif (thinking is True or source.get("enable_thinking") is True
              or r.get("enabled") is True or kind in ("enabled", "adaptive")):
            found = "enabled_default"
        elif (any(k in source for k in ("reasoning_effort", "thinking", "enable_thinking", "thinking_budget"))
              or ("reasoning" in source and (not isinstance(reasoning, dict)
                  or any(k in r for k in ("effort", "max_tokens", "enabled"))))):
            found = "unrecognized"
        else:
            continue
        # SDK-style extra_body is fallback only; never override top-level intent.
        return None, found
    return None, "absent"


def requested_effort(payload):
    """Return the normalized requested named effort, or None if none was specified."""
    return reasoning_request(payload)[0]


def reasoning_extra_params(payload):
    """Extract qodercli 1.1.106 thinking extras (budget_tokens, preserve_thinking).

    Keeps reasoning_request(payload)'s (effort, intent) contract intact while
    surfacing explicit numeric budget tokens and preserve_thinking booleans for
    build_qoder_body().
    """
    out = {"budget": None, "preserve": None}
    if not isinstance(payload, dict):
        return out
    extra = payload.get("extra_body")
    for source in (payload, extra if isinstance(extra, dict) else {}):
        reasoning = source.get("reasoning")
        thinking = source.get("thinking")
        r = reasoning if isinstance(reasoning, dict) else {}
        t = thinking if isinstance(thinking, dict) else {}
        if out["budget"] is None:
            for val in (source.get("reasoning_budget_tokens"),
                        source.get("thinking_budget"),
                        t.get("budget_tokens"),
                        r.get("max_tokens")):
                if type(val) is int and val > 0:
                    out["budget"] = val
                    break
        if out["preserve"] is None:
            for val in (source.get("preserve_thinking"),
                        r.get("preserve"),
                        t.get("preserve")):
                if isinstance(val, bool):
                    out["preserve"] = val
                    break
    return out


def is_deepseek_model(model="", model_key=""):
    """判断这次请求最终打到的是不是一个 DeepSeek 上游模型。

    必须同时看**上游 key**（dmodel / dfmodel）和客户端写的名字：
    客户端完全可能直接写 `dfmodel`/`dmodel`（仓库文档里就把 DeepSeek-Flash
    标为「内部 key：dfmodel」），而展示名是 `DeepSeek-Flash`。此前只按名字
    前缀 "deepseek" 判断，走 key 的请求拿不到 reasoning_content 兼容处理，
    多轮会话会被上游拒绝——表现为"偶发失败、重试有时能过"。
    """
    key = str(model_key or "").strip().lower()
    if key in _p().DEEPSEEK_MODEL_KEYS:
        return True
    low = str(model or "").strip().lower()
    if not low:
        return False
    if low in _p().DEEPSEEK_MODEL_KEYS or low.startswith("deepseek"):
        return True
    # 展示 id「dfmodel (DeepSeek-Flash)」/ 别名 deepseek-v4-flash 等
    return "deepseek" in low


def is_kimi_model(model="", model_key=""):
    """Resolve both provider keys and client-facing aliases (issue #153)."""
    keys = ("kmodel", "kmodel_latest")
    for candidate in (model_key, model):
        low = str(candidate or "").strip().lower()
        if low in keys or re.search(r"(?:^|[^a-z0-9])kimi(?:$|[^a-z0-9])", low):
            return True
    return False


# Stable request-prefix instruction, not a per-turn reminder: do not change
# history/tool schemas or claim upstream strict-schema support we did not verify.
KIMI_TOOL_PROTOCOL_PROMPT = """[Tool protocol requirements]
When tools are available, use the native tool_calls channel for actual tool calls.
Historical tool-call text and tool-result messages are records, not output templates.
Do not repeat textual tool-call markers, XML/DSML tags, JSON call envelopes, or
Markdown fences as a substitute for a native tool call. Ordinary answers remain
ordinary text; the presence of tools does not require calling one.
For each tool call, arguments must encode one complete valid JSON object matching
that tool's declared parameters, required fields and value types. Use double-quoted
JSON keys and strings; escape inner quotes, backslashes, newlines, tabs and control
characters. Preserve code/file/command content exactly through JSON escaping.
Do not use Python literals, comments, trailing commas, NaN/Infinity, or expressions
as JSON values, or a JSON-encoded string instead of the arguments object.
Before emitting the call, check the full JSON syntax and schema. For long file writes
or edits, prefer smaller complete calls when the tool schema and task permit; never
truncate a JSON string/object. Do not claim execution until a tool result arrives.
[/Tool protocol requirements]"""


def _apply_kimi_tool_protocol(body, payload, model_key):
    if not is_kimi_model(payload.get("model"), model_key) or not body.get("tools"):
        return
    choice = payload.get("tool_choice")
    if choice == "none" or (isinstance(choice, dict) and choice.get("type") == "none"):
        return
    messages = body["messages"]
    system = next((m for m in messages if m.get("role") == "system"), None)
    if system is None:
        messages.insert(0, {"role": "system", "content": KIMI_TOOL_PROTOCOL_PROMPT})
    elif KIMI_TOOL_PROTOCOL_PROMPT not in str(system.get("content") or ""):
        system["content"] = str(system.get("content") or "") + "\n\n" + KIMI_TOOL_PROTOCOL_PROMPT


def backfill_reasoning_content(messages, model, model_key=""):
    """DeepSeek 多轮一致性：assistant 历史补 reasoning_content。

    触发条件只看"上游是不是 DeepSeek"，与客户端用 key 还是展示名无关。
    """
    if not is_deepseek_model(model, model_key):
        return messages
    has_trace = False
    for m in messages:
        if isinstance(m, dict):
            if m.get("reasoning") or "reasoning_content" in m:
                has_trace = True
                break
    if not has_trace:
        return messages
    out = []
    for m in messages:
        if isinstance(m, dict) and m.get("role") == "assistant":
            item = dict(m)
            if "reasoning_content" not in item:
                if item.get("reasoning"):
                    item["reasoning_content"] = str(item["reasoning"])
                else:
                    item["reasoning_content"] = ""
            out.append(item)
        else:
            out.append(m)
    return out


# P2-2：tool_choice="none" 时是否连 tools 一起删（历史行为）。
# 默认**保留** tools 并把 "none" 原样写回 —— 工具能力声明与「本轮不许调用」是两件事，
# 且上游实测对 tools+none 返回纯文本、不报 400。若某天上游不再遵守 none（参考项目
# wb 的上游就有此现象：保留 tools 后仍回 tool_calls），设 QD_TOOLCHOICE_NONE_DROPS_TOOLS=1
# 可一键回到「连 tools 一起删」的旧行为，无需改代码发版。
TOOLCHOICE_NONE_DROPS_TOOLS = os.environ.get(
    "QD_TOOLCHOICE_NONE_DROPS_TOOLS", "0").lower() in ("1", "true", "yes", "on")


def normalize_tool_choice(obj):
    """把 OpenAI tool_choice 归一成上游可接受的形态（避免 400）。"""
    if "tool_choice" not in obj:
        return
    tc = obj["tool_choice"]
    if isinstance(tc, str):
        val = tc.strip().lower()
        if val == "none":
            if _px("TOOLCHOICE_NONE_DROPS_TOOLS", TOOLCHOICE_NONE_DROPS_TOOLS):
                obj.pop("tool_choice", None)
                obj.pop("tools", None)
            else:
                # 保留 tools 声明，只把「本轮不许调用」写在 tool_choice 上（上游只认字符串）
                obj["tool_choice"] = "none"
        return
    if isinstance(tc, dict):
        typ = (tc.get("type") or "").strip().lower()
        if typ == "none":
            if _px("TOOLCHOICE_NONE_DROPS_TOOLS", TOOLCHOICE_NONE_DROPS_TOOLS):
                obj.pop("tool_choice", None)
                obj.pop("tools", None)
            else:
                # 对象形式降级为字符串 "none"（与 auto/required 的既有降级风格一致）
                obj["tool_choice"] = "none"
        elif typ in ("auto", "required"):
            obj["tool_choice"] = typ
        elif typ == "function":
            name = (tc.get("function") or {}).get("name") or tc.get("name") or ""
            obj["tool_choice"] = name.strip() or "auto"
        else:
            obj.pop("tool_choice", None)
    else:
        obj.pop("tool_choice", None)


def normalize_tools(obj):
    """把顶层 name 型工具定义包成 Chat Completions function schema。"""
    tools = obj.get("tools")
    if not tools or not isinstance(tools, list):
        return
    norm = []
    for t in tools:
        if not isinstance(t, dict):
            continue
        _kind2 = t.get("type")
        if _kind2 not in (None, "function"):
            # issue #63：namespace / web_search 等类型 Qoder 无法表达，
            # 透传会导致上游 400（unknown variant）。丢弃并告警。
            _log_unsupported_tool(_kind2, "chat-tools")
            continue
        if "name" in t and "function" not in t and t.get("type") == "function":
            fn = {
                "name": t.get("name") or "",
                "description": t.get("description") or "",
                "parameters": t.get("parameters") or {},
            }
            if "strict" in t:
                fn["strict"] = t["strict"]
            norm.append({"type": "function", "function": fn})
        else:
            norm.append(t)
    obj["tools"] = norm


def translate_max_completion_tokens(obj):
    alias = obj.pop("max_completion_tokens", None)
    if alias is None:
        return
    if "max_tokens" in obj:
        return
    try:
        val = int(alias)
        if val > 0:
            obj["max_tokens"] = val
    except (TypeError, ValueError):
        pass
