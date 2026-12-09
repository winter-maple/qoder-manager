"""Qoder outbound request body builder, message flattening, and tool-history shaping.

Extracted from qoder_proxy.py so OpenAI -> Qoder COSY body construction,
structured tool-history gating, and tool-result truncation live in a dedicated
module. All symbols remain re-exported on qoder_proxy for backward compatibility.
"""
import copy
import json
import os
import sys
import time
import uuid

import qoder_catalog
import qoder_identity_guard
import qoder_images
import qoder_settings
import qoder_sign

from qoder_request_norm import (
    _apply_kimi_tool_protocol,
    backfill_reasoning_content,
    catalog_meta_for as _catalog_meta_for,
    is_deepseek_model,
    is_kimi_model,
    normalize_reasoning_effort,
    normalize_roles,
    normalize_tools,
    reasoning_extra_params,
    reasoning_request,
    sanitize_messages,
    sanitize_text,
    supported_efforts,
)
from qoder_responses import (
    _content_has_cache_control,
    _flatten_content,
)
from qoder_tool_recovery import (
    LEAK_MARKER,
    TOOL_RESULT_MARKER,
)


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


def log(*args, **kwargs):
    return _p().log(*args, **kwargs)


def catalog_meta_for(*args, **kwargs):
    fn = getattr(sys.modules.get("qoder_proxy"), "catalog_meta_for", _catalog_meta_for)
    return fn(*args, **kwargs)


def _passthrough_params_enabled(*args, **kwargs):
    return _p()._passthrough_params_enabled(*args, **kwargs)


def clamp_max_tokens(*args, **kwargs):
    return _p().clamp_max_tokens(*args, **kwargs)


def model_context_override(*args, **kwargs):
    return _p().model_context_override(*args, **kwargs)


# ---------------------------------------------------------------------------
# Qoder 数据面：请求体构造
# ---------------------------------------------------------------------------
def _flatten_content_text(content):
    """把 OpenAI content（str 或 parts 列表）压成纯文本；图片另行收集。"""
    if content is None:
        return "", []
    if isinstance(content, str):
        return content, []
    if isinstance(content, dict):
        # 单 part 形态（部分客户端把单个 part 对象直接当 content 而非列表）：
        # 当单元素列表处理，绝不 str() —— 否则图像 dict 被字符串化成 Python
        # 字面量文本，模型收到的是一段 {'type': 'image_url', ...}，
        # 图像从未真正到达模型（issue #33 的反馈根因）。
        content = [content]
    elif not isinstance(content, list):
        return str(content), []
    texts, images = [], []
    for piece in content:
        if isinstance(piece, str):
            texts.append(piece)
            continue
        if not isinstance(piece, dict):
            continue
        ptype = piece.get("type") or ""
        if ptype in ("text", "input_text", "output_text", "summary_text"):
            texts.append(piece.get("text") or "")
        elif ptype in ("image_url", "image", "input_image") or "image_url" in piece:
            url = piece.get("image_url") or piece.get("url")
            if isinstance(url, dict):
                url = url.get("url")
            if not url and piece.get("data"):
                mime = piece.get("mimeType") or piece.get("mime_type") or "image/png"
                url = "data:%s;base64,%s" % (mime, piece["data"])
            if url:
                images.append(url)
    return "\n".join(t for t in texts if t), images


# ---------------------------------------------------------------------------
# 写入侧暴露面削减（评估报告路线 3：历史工具结果首尾保留 + 中间省略）
# ---------------------------------------------------------------------------
# 动机（issue #8/#11）：长会话里工具结果被全文回灌、且每轮全量重放，模型反复
# 看到同一套「信封 + 长正文」样本 -> 复述概率升高，token 成本也随轮数线性增长。
# 这里只削减**历史**（当前轮的 tool 结果必须完整保留）：信封前缀
# （TOOL_RESULT_MARKER + name + "]\n"）逐字节不变，只动正文。
TOOL_RESULT_KEEP_DEFAULT = 2000        # 单侧保留字符数（默认值，可由环境覆盖）
_TOOL_RESULT_SHRINK_MARGIN = 200       # 削后至少要省这么多字符，才值得加省略标记


def _tool_result_keep_chars():
    """单侧保留字符数；返回 0 表示**完全关闭**削减（回退全文回灌）。

    环境变量 QD_TOOL_RESULT_KEEP：正整数 = 单侧保留字符数；
    0 / off / none / false / no / disable[d] = 关闭；非法值 = 用默认值。
    每次调用都读环境变量，便于运行期调整与离线测试。
    """
    raw = (os.environ.get("QD_TOOL_RESULT_KEEP") or "").strip().lower()
    if not raw:
        return _px("TOOL_RESULT_KEEP_DEFAULT", TOOL_RESULT_KEEP_DEFAULT)
    if raw in ("0", "off", "none", "false", "no", "disable", "disabled"):
        return 0
    try:
        val = int(raw)
    except (TypeError, ValueError):
        return _px("TOOL_RESULT_KEEP_DEFAULT", TOOL_RESULT_KEEP_DEFAULT)
    return val if val > 0 else 0


def _is_complete_json(text):
    s = (text or "").strip()
    if not s or s[0] not in "{[":
        return False
    try:
        json.loads(s)
        return True
    except Exception:
        return False


def _shrink_tool_result(text, keep):
    """历史工具结果：首尾各保留 keep 字符，中间换成明确的省略标记。

    为什么首尾保留：工具输出的信息密度两端最高——头部是命令回显/首个错误/
    文件起始，尾部是错误堆栈结尾、退出状态、diff 末尾；中间通常是重复的滚动
    日志。按换行边界对齐，避免切出半行。
    完整 JSON 额外宽限到 2*keep：结构化数据被截断即失去可解析性。
    返回原文本表示「不值得削或不能削」。
    """
    if not isinstance(text, str) or keep <= 0:
        return text
    if len(text) <= keep * 2 + _TOOL_RESULT_SHRINK_MARGIN:
        return text                       # 本来就不长：原样保留
    if _is_complete_json(text) and len(text) <= keep * 4:
        return text                       # 完整 JSON 给双倍预算，保住可解析性
    head = text[:keep]
    nl = head.rfind("\n")
    if nl > keep // 2:                    # 尽量切在行边界（且别把头部砍太多）
        head = head[:nl]
    tail = text[-keep:]
    nl2 = tail.find("\n")
    if nl2 != -1 and nl2 < keep // 2:
        tail = tail[nl2 + 1:]
    # issue #48：省略标记必须是**固定串**——带字数会让「同一条工具结果」
    # 在不同轮次产生不同字节（内容一旦变化/重试，数字就变），直接打断上游
    # 前缀缓存。字数信息换不来什么，去掉。
    marker = ("\n[[qoder-proxy: 已省略中间内容；"
              "需要完整内容请重新执行该命令]]\n")
    return head + marker + tail


def _tool_result_scope():
    """削减范围策略（issue #48）：返回 ("tail", N) / ("all", 0) / ("turn", 0)。

    为什么需要它：旧规则 `_current_turn_start` 会随请求形态**滑动**——
    连续工具调用时 `_cur_start=1`（全不削），用户插一句话后 `_cur_start` 跳到
    末尾（**每条**历史工具结果全部改写成省略版）。同一条历史消息在不同轮次被
    序列化成不同字节，上游前缀缓存从第一条被削处开始整段失效（实测命中率
    从 95-99% 掉到 8%）。

    新默认 `tail`：只保护**最后 N 条**工具结果（默认 1），更早的一律削——
    同一结果一旦被削，字节里不再有任何随轮次变化的成分（标记已改固定串），
    因此只有「从最后一条滑出保护窗」的那一条会变，缓存中断点被限制在一处。

    环境变量 QD_TOOL_RESULT_SCOPE：
      tail（默认） 保护最后 QD_TOOL_RESULT_KEEP_TAIL 条（默认 1）
      all          全部削减（缓存最稳，但当轮长输出也会被截）
      turn         旧行为（当前轮全保，形态相关——仅兼容用）
    """
    scope = str(os.environ.get("QD_TOOL_RESULT_SCOPE") or "tail").strip().lower()
    if scope in ("all", "stable", "everything"):
        return "all", 0
    if scope in ("turn", "history", "legacy", "current"):
        return "turn", 0
    try:
        n = int(os.environ.get("QD_TOOL_RESULT_KEEP_TAIL") or 1)
    except Exception:
        n = 1
    return "tail", max(0, n)


def _current_turn_start(messages):
    """返回「当前轮」起始下标（索引 >= 它的 tool 结果不削减）。

    **仅 QD_TOOL_RESULT_SCOPE=turn 时使用**（issue #48：该规则随请求形态滑动，
    会让历史工具结果在不同轮次序列化成不同字节 -> 前缀缓存每轮失效）。

    判定：从末尾往前找最后一条 user/system/developer 消息——它开启当前回合，
    其后的一切（assistant 工具调用 + tool 结果）都属于当前轮。找不到则返回 0
    （全部视为当前轮：宁可不削，也不误削模型正在用的结果）。
    """
    msgs = messages or []
    for i in range(len(msgs) - 1, -1, -1):
        m = msgs[i]
        if isinstance(m, dict) and m.get("role") in ("user", "system",
                                                    "developer"):
            return i + 1
    return 0


# ---------------------------------------------------------------------------
# 结构化工具历史（task-32：tool 消息 / assistant.tool_calls 原样透传）
# ---------------------------------------------------------------------------
# 依据 task-31 实测（.team/tiedan.md §17）：legacy 通道在 Qwen 全系 / GLM 上
# 接受结构化历史并被正确消费（含 3 轮链、结构化+旧文本信封混合、并行调用、
# id 不匹配）；DeepSeek / Kimi 在 assistant.content=null 时被拒，**content=""
# 即通过**。因此本实现恒用空字符串，绝不发 null。
# issue #49 后续：DeepSeek 由报告者在真实长会话上端到端验证通过（v1.5.4，
# Anthropic 入口，1,283 次工具调用 0 降级；同环境开启前基线 0.30%）。
# 结构化直传后模型看不到 LEAK_MARKER 文本格式，也就无从复述——这是治本项。
# _tool_ids_ok 守卫仍在：客户端 id 不齐备时自动回退文本化，不会踩坑。
# issue #153：Kimi 仍走文本化会在长工具链复述双层 JSON 信封；加入同一结构化
# 决策（content 恒为空字符串）并在有工具的请求中添加稳定的 JSON/原生调用约束。
# 这是生成端预防，不能保证模型不再犯错，现有出站参数守卫仍保持不变。
# issue #60 follow-up：DeepSeek 的**上游 key 是 `dfmodel`**（显示名 DeepSeek-V4-Flash），
# 只写 "deepseek" 匹配不到 -> auto 一直是文本化，模型照抄伪协议。两个都保留。
STRUCTURED_TOOL_HISTORY_WHITELIST = ("qwen", "glm", "gm4", "gm5",
                                   "deepseek", "dfmodel")
_STRUCTURED_LOG_ONCE = {"done": False}


def _structured_realms():
    """auto 模式允许结构化历史的出口，默认 cn + intl。

    国际区 GLM-5.3 已实测接受配对的 assistant.tool_calls / role:tool，
    继续文本化会让模型照抄历史信封并静默结束。provider 白名单与 id 守卫
    仍由 structured_tool_history_enabled 控制；显式设为 cn 可回退旧范围。
    """
    raw = os.environ.get("QD_STRUCTURED_TOOL_HISTORY_REALMS")
    if raw is None or not raw.strip():
        return {"cn", "intl"}
    out = {p.strip().lower() for p in raw.split(",") if p.strip()}
    return out or {"cn", "intl"}


def _structured_mode():
    """QD_STRUCTURED_TOOL_HISTORY 三态：'on' / 'off' / 'auto'（默认）。"""
    raw = (os.environ.get("QD_STRUCTURED_TOOL_HISTORY") or "").strip().lower()
    if not raw or raw == "auto":
        return "auto"
    if raw in ("1", "on", "true", "yes", "enable", "enabled", "force"):
        return "on"
    if raw in ("0", "off", "false", "no", "disable", "disabled"):
        return "off"
    return "auto"


def _tool_ids_ok(messages):
    """结构化前提：每条 tool 有 tool_call_id，每个 assistant.tool_calls 条目有 id。"""
    for m in messages or []:
        if not isinstance(m, dict):
            continue
        role = m.get("role")
        if role == "tool":
            if not str(m.get("tool_call_id") or "").strip():
                return False
        elif role == "assistant" and m.get("tool_calls"):
            for tc in m["tool_calls"] or []:
                if not isinstance(tc, dict) \
                        or not str(tc.get("id") or "").strip():
                    return False
    return True


def structured_tool_history_enabled(model="", model_key="", realm="",
                                    messages=None):
    """本次请求是否走结构化工具历史。

    - off          -> False（一键回退文本化）
    - on           -> True（显式强制，包括白名单之外的模型）
    - auto（默认） -> 「允许的出口 + provider 白名单 + id 齐备」为真：
        默认允许 CN / INTL；QD_STRUCTURED_TOOL_HISTORY_REALMS 可缩小范围。
    任何模式下 id 不齐备都回退文本化（fail-safe：宁可少用，不发畸形请求）。
    """
    if not _tool_ids_ok(messages):
        return False
    mode = _structured_mode()
    if mode == "off":
        return False
    if mode == "on":
        return True
    if (realm or "").strip().lower() not in _structured_realms():
        return False
    for cand in (str(model_key or ""), str(model or "")):
        low = cand.strip().lower()
        if low and (low.startswith(STRUCTURED_TOOL_HISTORY_WHITELIST)
                    or is_kimi_model(cand)):
            if not _STRUCTURED_LOG_ONCE["done"]:
                _STRUCTURED_LOG_ONCE["done"] = True
                log("structured tool history: ON (model=%s key=%s realm=%s)"
                    % (model, model_key, realm), tag="chat")
            return True
    return False


def flatten_messages(messages, keep_reasoning=False, structured=False):
    """把客户端会话压平成 Qoder 上游可接受的 {role, content} 序列。

    返回 (system_text, flat_msgs, images)：
      - 首个 system/developer 消息抽为 system_text（模板 system 的替换源）
      - user/assistant 原位保留（content 压平为字符串）
      - tool 结果：structured=True 时保留 {role:"tool", tool_call_id, content}
        （content 恒为空字符串而非 null——task-31 实测 null 会让上游转换层丢掉
        配对的 assistant 消息，DeepSeek/Kimi 直接 provider_error）；
        否则降级为 user 文本（上游历史上不认识 tool 角色）
      - assistant 的 tool_calls：structured=True 时原样透传
        （id/type/function，arguments 统一为 JSON 字符串）；
        否则序列化进 content（LEAK_MARKER + JSON 数组）
      - assistant 的 reasoning_content 仅在 keep_reasoning=True（DeepSeek 族）
        时保留：这族模型的多轮一致性与该字段绑定，其它模型不带（避免上游
        因未知字段拒答）。此前 flatten 无条件丢弃该字段，使
        backfill_reasoning_content 的兼容处理在真实请求路径上完全失效。
    """
    system_text = None
    flat, images = [], []
    # 暴露面削减只作用于历史（当前轮的 tool 结果必须完整保留）。
    _keep = _tool_result_keep_chars()
    # issue #48：削减范围必须**与请求形态无关**。旧规则按「当前轮起点」滑动，
    # 用户每发一条消息就把全部历史工具结果重削一遍 -> 同一条消息在不同轮次
    # 序列化成不同字节 -> 上游前缀缓存整段失效（实测命中率 95%+ -> 8%）。
    # 新默认 tail：只保护最后 N 条工具结果，更早的一律削（且削后字节恒定）。
    _scope, _tail_n = _tool_result_scope()
    _protect = set()
    if _keep:
        if _scope == "turn":
            _protect = set(range(_current_turn_start(messages) or 0,
                                 len(messages or [])))
        elif _scope == "tail" and _tail_n > 0:
            _tool_idx = [i for i, m in enumerate(messages or [])
                         if isinstance(m, dict) and m.get("role") == "tool"]
            _protect = set(_tool_idx[-_tail_n:])
    for _idx, m in enumerate(messages or []):
        if not isinstance(m, dict):
            continue
        role = m.get("role")
        text, imgs = _flatten_content_text(m.get("content"))
        images.extend(imgs)
        text = sanitize_text(text) if isinstance(text, str) else text
        if role in ("system", "developer"):
            if system_text is None and text:
                system_text = text
            continue
        if role == "tool":
            name = ""
            tc = m.get("name") or ""
            if tc:
                name = " (%s)" % tc
            body = text or ""
            if _keep and _idx not in _protect:
                body = _shrink_tool_result(body, _keep)
            if structured:
                # 结构化直传：保留 tool 角色与配对 id；content 用空字符串而非
                # null（task-31：null 会让上游丢掉配对的 assistant 消息）。
                # 对齐 qodercli 1.1.104：仅当 is_error 为 True 时透传该字段。
                tool_msg = {"role": "tool",
                            "tool_call_id": str(m.get("tool_call_id") or ""),
                            "content": body}
                if m.get("is_error") is True:
                    tool_msg["is_error"] = True
                flat.append(tool_msg)
                continue
            flat.append({"role": "user",
                         # 前缀逐字节不变（TOOL_RESULT_MARKER + name + "]\n"）；
                         # 削减只发生在正文部分。
                         "content": TOOL_RESULT_MARKER + name + "]\n" + body})
            continue
        if role == "assistant" and m.get("tool_calls"):
            if structured:
                # 结构化直传：保 id/type/function；content 恒为空字符串。
                # arguments 统一成 JSON 字符串（OpenAI 规范形态；dict 会被
                # 客户端/上游两侧的转换层按字符串处理，字符串最稳）。
                calls = []
                for tc in m["tool_calls"]:
                    tc = tc if isinstance(tc, dict) else {}
                    fn = tc.get("function") or {}
                    args = fn.get("arguments")
                    if isinstance(args, (dict, list)):
                        args = json.dumps(args, ensure_ascii=False)
                    elif not isinstance(args, str):
                        args = "" if args is None else str(args)
                    calls.append({"id": str(tc.get("id") or ""),
                                  "type": tc.get("type") or "function",
                                  "function": {"name": fn.get("name") or "",
                                               "arguments": args}})
                item = {"role": "assistant", "content": text or "",
                        "tool_calls": calls}
                if keep_reasoning and m.get("reasoning_content") is not None:
                    item["reasoning_content"] = m.get("reasoning_content") or ""
                if (keep_reasoning or structured) \
                        and isinstance(m.get("reasoning_content_signature"), str) \
                        and m["reasoning_content_signature"]:
                    item["reasoning_content_signature"] = m["reasoning_content_signature"]
                flat.append(item)
                continue
            calls = []
            for tc in m["tool_calls"]:
                fn = (tc or {}).get("function") or {}
                calls.append({"name": fn.get("name") or "",
                              "arguments": fn.get("arguments") or ""})
            if calls:
                text = (text or "") + "\n\n" + LEAK_MARKER + "\n" + \
                    json.dumps(calls, ensure_ascii=False)
            item = {"role": "assistant", "content": text or ""}
            if keep_reasoning and m.get("reasoning_content") is not None:
                item["reasoning_content"] = m.get("reasoning_content") or ""
            if keep_reasoning and isinstance(m.get("reasoning_content_signature"), str) \
                    and m["reasoning_content_signature"]:
                item["reasoning_content_signature"] = m["reasoning_content_signature"]
            flat.append(item)
            continue
        if role in ("user", "assistant"):
            _raw_content = m.get("content")
            if imgs or _content_has_cache_control(_raw_content):
                # 上游只读消息 content 里的结构化 image_url parts（以及 qodercli
                # 1.1.106 的 cache_control 块标记），保留 parts 形态。
                _parts = _flatten_content(_raw_content)
                if isinstance(_parts, list):
                    for _p in _parts:
                        if isinstance(_p, dict) and _p.get("type") == "text" \
                                and isinstance(_p.get("text"), str):
                            _p["text"] = sanitize_text(_p["text"])
                item = {"role": role,
                        "content": _parts if isinstance(_parts, list)
                        else (text or "")}
            else:
                item = {"role": role, "content": text or ""}
            if role == "assistant" and keep_reasoning \
                    and m.get("reasoning_content") is not None:
                item["reasoning_content"] = m.get("reasoning_content") or ""
            if role == "assistant" and (keep_reasoning or structured) \
                    and isinstance(m.get("reasoning_content_signature"), str) \
                    and m["reasoning_content_signature"]:
                item["reasoning_content_signature"] = m["reasoning_content_signature"]
            flat.append(item)
        elif role:  # 未知角色一律降级为 user，不静默丢弃
            flat.append({"role": "user", "content": text or ""})
    return system_text, flat, images


# issue #59：出站体积前置限制。阿里云 SLB 对单个 POST body 有 30MB 硬限制，
# 超过会直接 RST（本地表现为 Broken pipe），而 Broken pipe 会被当成瞬态故障
# 反复重试、最终把整个账号池打到熔断。留 1MB 余量。
MAX_UPSTREAM_BODY_BYTES = int(float(os.environ.get("QD_MAX_BODY_MB") or 29)
                               * 1024 * 1024)


def _keep_toplevel_images():
    """是否保留顶层冗余图片字段（默认否，issue #59）。"""
    return str(os.environ.get("QD_KEEP_TOPLEVEL_IMAGES") or "").strip().lower()         in ("1", "on", "true", "yes")


def _default_test_model(realm=None):
    """账号「测试」的默认模型：优先**免费**模型（issue #134）。

    面板测试的定位是「凭证 + 通道是否活着」。此前固定 auto，零额度账号必然
    403（code 112），看起来像凭证坏了。免费模型的成本是 0，最适合探活；
    找不到免费模型时退回 auto（保持旧行为，不猜）。
    """
    r = realm if realm in ("cn", "intl") else _p().CURRENT_REALM
    try:
        models = [m for m in qoder_catalog.models_for_realm(r)
                  if isinstance(m, dict) and m.get("enable") is not False]
    except Exception:
        models = []

    def _name(m):
        try:
            return str(qoder_catalog.display_id(m) or m.get("key") or "")
        except Exception:
            return str(m.get("key") or "")

    # 三层优先级：真正 0 价（price_factor == 0）> 标了 is_free > auto。
    # 注意 is_free 的语义是「含免费权益」，不代表 0 价（Qwen3.8-Max 是 0.2x），
    # 所以不能用它当第一档（issue #134 里报告者也提到要挑免费模型）。
    for pick in (lambda m: m.get("price_factor") == 0,
                 lambda m: bool(m.get("is_free"))):
        for m in models:
            try:
                if pick(m) and _name(m):
                    return _name(m)
            except Exception:
                continue
    return "auto"


def _quota_hint(detail):
    """上游 detail -> 人话解释（issue #123 后续）。只认已实测过的码。"""
    d = str(detail or "")
    if "10605" in d or "isQueued" in d:
        return ("上游排队中（10605 / RESOURCE_LIMIT）：建议按 retryAfterSeconds 退避，不保证放行；原因未确认。")
    if "112" in d and ("pricingUrl" in d or "code" in d):
        return "上游模型额度/套餐拒绝（112）：不代表总余额为零，核对实际账号、区域和模型权限"
    if "Billing daily count exceeded" in d or "110" in d:
        return "当日计费次数上限（110）：次日 0 点重置"
    if "430" in d:
        return "客户端/网关版本过低（430）：上游要求升级"
    if "TOKEN_EXPIRE" in d or "expire" in d.lower():
        return "凭证过期：需要重新登录该账号"
    return ""

def build_qoder_body(payload, account, model_key, realm=None, conversation=None):
    """构造 agent_chat_generation 上游请求体（返回 dict，随后 qoder_encode）。

    以官方 baseprompt.json 为骨架：每次覆写 request/session id、时间戳、
    模型配置（按出口区域的官方清单取元数据）、系统提示词与会话、工具、
    参数与 business 会话名。
    """
    r = realm or (account.realm if account else _p().CURRENT_REALM)
    body = copy.deepcopy(_p().BASEPROMPT)   # isolate nested template without a JSON round trip
    messages = normalize_roles(payload.get("messages") or [])
    messages = sanitize_messages(messages)
    model = payload.get("model") or ""
    messages = backfill_reasoning_content(messages, model, model_key)

    # 形态决策**单点**（设计文档 §0 原则①）：Anthropic 等新入口会把决定好的
    # 结果放在 payload["_qd_structured"] 里下传，这里优先采信它；只有 chat 主链路
    # （不带该键）才在本函数内自行判定。两处各判一次会导致「桥接层以为结构化、
    # flatten 却走文本化」的错配，症状正是客户端收到信封文本。
    use_structured = payload.get("_qd_structured")
    if use_structured is None:
        use_structured = structured_tool_history_enabled(
            model=model, model_key=model_key, realm=r, messages=messages)
    else:
        use_structured = bool(use_structured)
    system_text, flat, images = flatten_messages(
        messages, keep_reasoning=is_deepseek_model(model, model_key),
        structured=use_structured)
    # 图片在三协议桥接后统一预处理：不删图/不降分辨率，避免每轮重新转大 PNG。
    # 只处理 inline data URI；远程 URL 不由网关抓取，保留原有网络边界。
    flat, image_stats = qoder_images.prepare_messages(flat)
    if image_stats["optimized"] or image_stats["codec_missing"]:
        log("image preflight: count=%d optimized=%d chars=%d->%d codec_missing=%d"
            % (image_stats["images"], image_stats["optimized"],
               image_stats["bytes_before"], image_stats["bytes_after"],
               image_stats["codec_missing"]), tag="image")
    if images:
        images = [_url for _m in flat
                  for _text, _urls in [_flatten_content_text(_m.get("content"))]
                  for _url in _urls]
    if system_text is None and _p().SYSTEM_PROMPT:
        system_text = _p().SYSTEM_PROMPT
    if system_text is not None:
        body["messages"] = [{"role": "system", "content": system_text}]
    elif qoder_settings.omit_default_system_prompt(_p().ACCOUNTS_DIR):
        body["messages"] = []
    else:
        # 模板里的示例对话不进入真实请求。
        body["messages"] = [m for m in (body.get("messages") or [])
                            if (m or {}).get("role") == "system"]
    # 追加真实会话
    body["messages"].extend(flat)

    # 出站身份句守卫（2026-11-23 上游品牌检测对策，默认关）：命中
    # "You are ZCode," / "powered by DeepSeek Harness." 等字面特征时做
    # 最小字符级中和，避免被打入 p1 硬拒绝队列（10605/serviceAvailable=false）。
    # 放在 flatten 之后：覆盖 system + 全部历史消息的文本 part。
    if qoder_identity_guard.guard_enabled(_p().ACCOUNTS_DIR):
        body["messages"], _id_hits = qoder_identity_guard.neutralize_messages(
            body["messages"])
        if _id_hits:
            log("identity guard: neutralized %d brand signature(s) in outbound "
                "messages (upstream 10605 brand gate)" % _id_hits, tag="chat")

    # 最新用户提示词（上游 chat_context 高亮 + business 会话名）。
    # 必须从守卫处理后的 body["messages"] 取，不能回读 flat：chat_context 的
    # 两个文本副本随同一个请求出站，否则最新一条用户消息里的身份句会以原文漏出。
    prompt = ""
    for m in reversed(body["messages"]):
        if m["role"] == "user" and m.get("content"):
            _c = m["content"]
            if isinstance(_c, list):
                _c = "\n".join(
                    str(p.get("text") or "") for p in _c
                    if isinstance(p, dict) and p.get("type") == "text")
            prompt = _c
            break

    nid = str(uuid.uuid4())
    body["request_id"] = nid
    # issue #128：用量面板的「一条对话」看起来是按 chat_record_id 归组的（官方
    # 客户端一次对话内该值不变）。同一会话复用会话 id；request_id 仍然每请求
    # 唯一 —— 计费/限额按请求计数，不能被并掉。
    body["chat_record_id"] = (conversation or {}).get("id") or nid
    body["request_set_id"] = str(uuid.uuid4())
    body["session_id"] = str(uuid.uuid4())
    body["stream"] = True
    body["agent_id"] = "agent_common"
    body["aliyun_user_type"] = getattr(account, "user_type", "") or \
        qoder_sign.DEFAULT_USER_TYPE

    # model_config（按出口区域的官方清单取元数据 + 动态 key）——动态清单优先
    # （catalog_meta_for），官方改显示名（Kimi-K3 -> Kimi-K3.1-Pro）后这里
    # 发出去的 display_name 仍是官方此刻的名字，与真实客户端一致。
    catalog_meta = catalog_meta_for(model_key, r)
    mc = body.get("model_config") or {}
    mc["key"] = model_key
    mc["display_name"] = catalog_meta.get("display_name") or model_key
    mc["model"] = ""
    mc["format"] = "openai"
    mc["is_vl"] = bool(catalog_meta.get("is_vl"))
    mc["is_reasoning"] = bool(catalog_meta.get("is_reasoning"))
    mc["api_key"] = ""
    mc["url"] = ""
    mc["source"] = "system"
    mc["max_input_tokens"] = catalog_meta.get("max_input_tokens") or 180000
    # issue #106 + qodercli 1.1.106 sXs：同时同步 model_config.max_input_tokens
    # （向后兼容）与 parameters.context_length（1.1.106 实际下发字段）。
    _ctx_override = None
    try:
        _ctx = model_context_override(payload, model_key, model, r)
        if _ctx:
            _ctx_override = int(_ctx)
            mc["max_input_tokens"] = _ctx_override
    except Exception as _exc:
        log("context override failed: %s" % _exc, level="WARN", tag="chat")
    body["model_config"] = mc

    # chat_context 高亮与模型配置副本
    cc = body.get("chat_context") or {}
    txt = cc.get("text") or {}
    txt["text"] = prompt
    cc["text"] = txt
    extra = cc.get("extra") or {}
    oc = extra.get("originalContent") or {}
    oc["text"] = prompt
    extra["originalContent"] = oc
    extra["modelConfig"] = dict(mc)
    cc["extra"] = extra
    if images and _keep_toplevel_images():
        # issue #59：上游**只读** messages 里的结构化 image_url parts（v1.4.2 实测），
        # 顶层这两份是纯冗余：10 张图 15MB -> 出站 48MB -> qoder_encode 后 ~64MB，
        # 撞上阿里云 SLB 30MB 限制被 RST（Broken pipe），还会把账号池打到熔断。
        # 默认不再填充；QD_KEEP_TOPLEVEL_IMAGES=1 可恢复旧行为（仅排查用）。
        cc["imageUrls"] = images
        body["image_urls"] = images
    body["chat_context"] = cc

    # parameters：max_tokens / context_length / reasoning_effort / enable_thinking
    params = body.get("parameters") or {}
    if _ctx_override:
        params["context_length"] = _ctx_override
    max_tokens = payload.get("max_tokens") or payload.get("max_completion_tokens")
    # issue #101：已知该模型的上游输出上限时先 clamp（学到的或 catalog 带的）
    if max_tokens:
        max_tokens, _mt_clamped = clamp_max_tokens(
            max_tokens, model_key or model, realm)
        if _mt_clamped:
            payload["_qd_max_tokens_clamped"] = True
    if max_tokens:
        try:
            params["max_tokens"] = int(max_tokens)
        except (TypeError, ValueError):
            pass
    # 提取与 usage 记账共用同一实现（reasoning_request），对齐 qodercli 1.1.106 sXs：
    # 显式思考意图同步下发 enable_thinking / reasoning_budget_tokens / preserve_thinking。
    effort, r_intent = reasoning_request(payload)
    r_extra = reasoning_extra_params(payload)
    if effort:
        norm, note = normalize_reasoning_effort(effort, catalog_meta)
        if note:
            log("reasoning_effort %s on '%s' (supported=%s)"
                % (note, model_key or model, supported_efforts(catalog_meta)), tag="chat")
        if norm:
            params["reasoning_effort"] = norm
            params["enable_thinking"] = (norm != "none")
            if norm != "none" and r_extra["budget"] is not None:
                params["reasoning_budget_tokens"] = r_extra["budget"]
    elif r_intent == "enabled_default":
        params["enable_thinking"] = True
    elif r_intent == "budget_unsupported":
        params["enable_thinking"] = True
        if r_extra["budget"] is not None:
            params["reasoning_budget_tokens"] = r_extra["budget"]
    if r_extra["preserve"] is not None:
        params["preserve_thinking"] = r_extra["preserve"]
    # 对齐 qodercli 1.1.104 dk()：将已归一化的 tool_choice 透传进 parameters.tool_choice
    # （绝不修改入参 payload；与 normalize_tool_choice 保持同口径）。
    _tc_raw = payload.get("tool_choice")
    if _tc_raw is not None:
        _tc_norm = None
        if isinstance(_tc_raw, str):
            _tc_s = _tc_raw.strip()
            if _tc_s:
                _tc_norm = _tc_s
        elif isinstance(_tc_raw, dict):
            _tc_t = str(_tc_raw.get("type") or "").strip().lower()
            if _tc_t in ("auto", "none", "required"):
                _tc_norm = _tc_t
            elif _tc_t == "function":
                _tc_fn = ((_tc_raw.get("function") or {}).get("name")
                          or _tc_raw.get("name") or "").strip()
                _tc_norm = _tc_fn or "auto"
        if _tc_norm is not None:
            params["tool_choice"] = _tc_norm
    # 可选采样参数透传（QD_PASSTHROUGH_PARAMS=1，默认关以保持上游基线测试口径）：
    # 对齐 qodercli 1.1.104 dk() 透传 temperature / top_p / top_k / stop。
    if _passthrough_params_enabled():
        for _pk in ("temperature", "top_p"):
            _pv = payload.get(_pk)
            if isinstance(_pv, (int, float)) and not isinstance(_pv, bool):
                params[_pk] = float(_pv)
        _tk = payload.get("top_k")
        if isinstance(_tk, int) and not isinstance(_tk, bool) and _tk > 0:
            params["top_k"] = _tk
        _st = payload.get("stop")
        if isinstance(_st, str) and _st:
            params["stop"] = [_st]
        elif isinstance(_st, list):
            _stops = [str(s) for s in _st if isinstance(s, str) and s]
            if _stops:
                params["stop"] = _stops
    body["parameters"] = params

    # tools：客户端给了就用客户端的（custom freeform 已降级），否则置空，
    # 避免把 Qoder 桌面端自带的 agent 工具（Bash/Edit/...）泄漏给普通客户端。
    body["tools"] = payload.get("tools") or []
    # 出站统一嵌套 chat function schema：/v1/responses 的平铺 function 工具
    # （{"type":"function","name":...}）和 custom 降级产物都是顶层 name 形态，
    # 上游要求 tools[].function 对象，否则 400
    # "'function' is a required property, expected an object - 'tools.N'"。
    normalize_tools(body)
    _apply_kimi_tool_protocol(body, payload, model_key)

    # business 会话卡片
    biz = body.get("business") or {}
    # issue #128：同一次对话复用同一个 id 与 begin_at —— 上游用量面板按它归组，
    # 每请求一个新 uuid 会把一个 agent 回合拆成几十条「<1min 的对话」，
    # 日上限（code 110）被迅速刷爆。拿不到会话身份时保持旧行为。
    if conversation:
        biz["id"] = conversation["id"]
        biz["begin_at"] = conversation["begin_at"]
    else:
        biz["id"] = str(uuid.uuid4())
        biz["begin_at"] = int(time.time() * 1000)
    biz["name"] = (prompt[:30] if prompt else "chat")
    biz.setdefault("product", "cli")
    biz.setdefault("type", "agent")
    biz.setdefault("stage", "start")
    # 计费归属（2026-10-30 实测，Kimi-K3.1-Pro 被 qoder 后台记成 auto 的根因）：
    # 官方 CLI 1.1.81 的 business 块带 model_key，上游计费归因读它；网关此前
    # 不发，kmodel_latest 这类模型被静默归到 auto（老模型不受影响，疑似有
    # model_config 兜底）。与官方客户端对齐，始终带上。
    biz["model_key"] = model_key
    # 同理对齐版本号：官方报自己的真实版本，模板里 0.1.43 是上个时代的残留。
    # 版本号不影响计费归属（A/B 实测），但身份故事应与 cosy-version 同源。
    biz["version"] = qoder_sign.COSY_VERSION
    body["business"] = biz
    return body


