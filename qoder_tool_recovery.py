# -*- coding: utf-8 -*-
"""Tool-call leak recovery, DeepSeek DSML & pseudo-XML parsers, and SSE stream guards.

Extracted from ``qoder_proxy.py`` to isolate protocol text parsing and SSE stream
rewriting from the HTTP server and upstream account pool. All public and internal
symbols remain re-exported by ``qoder_proxy`` for backward compatibility.
"""
import json
import os
import re
import sys
import threading
import time
import uuid

RECOVERY_STATS = {"leak": 0, "dsml": 0}


def _proxy():
    """Return ``qoder_proxy`` lazily to avoid top-level import cycles."""
    mod = sys.modules.get("qoder_proxy")
    if mod is None:
        import qoder_proxy as mod
    return mod


def log(*args, **kwargs):
    return _proxy().log(*args, **kwargs)


def _recovery_stats():
    mod = sys.modules.get("qoder_proxy")
    if mod is not None and hasattr(mod, "RECOVERY_STATS"):
        return mod.RECOVERY_STATS
    return RECOVERY_STATS


def _facade_attr(name, default):
    """Respect runtime overrides / test monkeypatches on ``qoder_proxy``."""
    mod = sys.modules.get("qoder_proxy")
    if mod is not None and hasattr(mod, name):
        return getattr(mod, name)
    return default


class UpstreamStatus(Exception):
    """Raised when the upstream SSE envelope carries a non-200 status."""

    def __init__(self, status, detail=""):
        super(UpstreamStatus, self).__init__("upstream status %s" % status)
        self.status = status
        self.detail = str(detail or "")


def _new_id(prefix):
    return prefix + uuid.uuid4().hex


def strip_data_prefix(line):
    line = line.strip()
    if not line or line.startswith(":"):
        return ""
    while line.startswith("data:"):
        line = line[5:].strip()
    if not line or line.startswith(":"):
        return ""
    return line


# ---------------------------------------------------------------------------
# DeepSeek DSML 工具调用回退解析
# ---------------------------------------------------------------------------
TAG_START = r"<[^>]*DSML[^>]*"
DSML_CALLS_RE = re.compile(TAG_START + r"calls>(.*?)</[^>]*DSML[^>]*calls>",
                           re.DOTALL)
DSML_INVOKE_RE = re.compile(
    TAG_START + r"invoke\s+name=[\x22\x27]([^\x22\x27]+)[\x22\x27]>(.*?)</[^>]*invoke>",
    re.DOTALL)
DSML_PARAM_RE = re.compile(
    TAG_START + r"parameter\s+name=[\x22\x27]([^\x22\x27]+)[\x22\x27][^>]*>(.*?)</[^>]*parameter>",
    re.DOTALL)


def parse_dsml_tool_calls(text):
    if not text or "DSML" not in text:
        return None, text
    match = DSML_CALLS_RE.search(text)
    if not match:
        # issue #51：截图里出现过「没有 calls 包裹、只有 invoke/parameter」的形态
        # （以及 calls 闭合标签被截断）——直接在全文里找 invoke 块。
        if not DSML_INVOKE_RE.search(text):
            return None, text
        calls_block = text
    else:
        calls_block = match.group(1)
    tool_calls = []
    for inv_match in DSML_INVOKE_RE.finditer(calls_block):
        func_name = inv_match.group(1)
        params_block = inv_match.group(2)
        params = {}
        for p_match in DSML_PARAM_RE.finditer(params_block):
            p_name = p_match.group(1)
            p_val = p_match.group(2).strip()
            params[p_name] = p_val
        tool_calls.append({
            "id": _new_id("call_"),
            "name": func_name,
            "arguments": json.dumps(params, ensure_ascii=False),
        })
    if match is not None:
        clean = (text[:match.start()].strip() + " "
                 + text[match.end():].strip()).strip()
    else:
        # 无 calls 包裹（issue #51）：从第一个 invoke 之前的标签起点裁起
        _starts = [m.start() for m in DSML_INVOKE_RE.finditer(text)]
        _start = min(_starts) if _starts else 0
        _lt = text.rfind("<", 0, _start)
        clean = text[:(_lt if _lt >= 0 else _start)].strip()
    return tool_calls, clean


# ---------------------------------------------------------------------------
# 历史工具调用文本形态的「回读」（issue #8）
# ---------------------------------------------------------------------------
# flatten_messages() 会把 assistant 历史里的 tool_calls 序列化成
#   marker（LEAK_MARKER，见下）+ 一个 JSON 数组 [{name, arguments}, ...]
# 给上游模型当上下文。长会话里模型偶发**照格式复述**成正文（没有结构化
# tool_calls），客户端就会把这段 JSON 当正文显示、本轮工具调用不执行。
# 这里补齐回读：在严格守卫下还原成结构化 tool_calls 并从正文移除。
LEAK_MARKER = "[assistant 请求调用工具]"
# issue #36 follow-up: the same upstream converter also emits the marker
# with ANGLE brackets (<assistant 请求调用工具>). Normalize it to the square-bracket
# form at every entry so there is exactly one code path for detection.
LEAK_MARKER_ALT = "<assistant 请求调用工具>"
# issue #60 follow-up：模型复述时还会把括号写成 `[<assistant 请求调用工具]`、
# 或丢掉尾括号 `[<assistant 请求调用工具`。这里用一条正则统一识别所有变体，
# 避免每出现一种就补一个常量。
_LEAK_MARKER_RE = re.compile(
    r"[\[<(]*\s*assistant\s*请求调用工具\s*[\]>)]?")

_MARKER_CORE = "assistant请求调用工具"
# 只匹配「开头」部分（前导括号 + assistant + 文案），不含尾括号。
_MARKER_OPEN_RE = re.compile(r"^[\[<(]*\s*assistant\s*请求调用工具")
_MARKER_OPEN_CANON = "[assistant 请求调用工具"


def _marker_key(text):
    """去掉空白后的 marker 主体（用于前缀判定）。"""
    return (text or "").replace(" ", "").replace("\u3000", "")


def _marker_prefix_ok(text):
    """text 是否是某个 marker 变体的**前半截**（跨帧/截断用）。"""
    raw = (text or "").lstrip()
    body = raw.lstrip("[<")
    key = _marker_key(body)
    if not key:
        return raw.strip() in ("", "[", "<", "[<")
    return _MARKER_CORE.startswith(key)


def _last_marker_span(text):
    """返回最后一个 marker 变体的 (start, end)；没有则 (-1, -1)。"""
    last = (-1, -1)
    for m in _LEAK_MARKER_RE.finditer(text or ""):
        last = (m.start(), m.end())
    return last





def _normalize_leak_marker(text):
    """Rewrite a leading angle-bracket marker variant into the
    square-bracket form (also through a ``` fence).

    Only a LEADING hit is rewritten; the variant appearing mid-prose is
    untouched (that is not the start of an echo block).
    """
    if not text:
        return text
    t = text.lstrip()
    lead = text[:len(text) - len(t)]
    # issue #60 follow-up：只把**开头**归一成规范形态，尾括号（或缺失）
    # 原样保留——否则给本来没写 ] 的片段补一个，跨帧拼接后会多出一个字符。
    m = _LEAK_MARKER_RE.match(t)
    if m:
        # 只归一**已存在**的括号：原本没写尾括号就不补（否则跨帧拼接多一个字符）；
        # 写了 > / ) / ] 则统一成 ]，保持「一个 marker 只有一个闭括号」。
        _close = "]" if m.group(0).rstrip()[-1:] in ("]", ">", ")") else ""
        return lead + _MARKER_OPEN_CANON + _close + t[m.end():]
    if t.startswith("```"):
        rest = t[3:]
        low = rest.lstrip().lower()
        if low.startswith("json"):
            after = rest.lstrip()[4:].lstrip()
        else:
            after = rest.lstrip()
        m2 = _LEAK_MARKER_RE.match(after)
        if m2:
            return (lead + t[:len(t) - len(after)]
                    + LEAK_MARKER + after[m2.end():])
    return text


# issue #36：上游把 DSML 工具调用转成「marker + JSON 数组」后，偶尔还会在
# 数组之后漏出原始 DSML 闭合标签（</｜DSML｜parameter> / </｜DSML｜invoke>
# / </｜DSML｜calls>，全角或半角竖线）。这些残片落在 hold 尾部会让
# _json_array_prefix_ok 在 "Extra data" 处证伪 -> 整段被当正文补发，工具调用
# 不执行且内部协议文本泄漏给用户。剥离只作用于尾部（内部出现则不属于此形态）。
_DSML_CLOSE_TAG_RE = re.compile(r"</[^>]*DSML[^>]*>\s*$")


def _strip_dsml_close_tail(text):
    """反复剥掉正文尾部连续的 DSML 闭合标签 + 空白；返回剥离后的文本。"""
    prev = None
    while prev != text:
        prev = text
        text = _DSML_CLOSE_TAG_RE.sub("", text)
    return text


def _dsml_tail_holdable(tail):
    """Extra-data 尾巴是否是「DSML 闭合标签（完整 / 帧边界截断的半截）」。

    先剥掉所有尾部完整标签，剩余若空（全是标签）或以 </ 开头（标签
    进行中）→ 值得暂留。宽松只影响延迟：流末 parse 入口的完整剥离是
    最终兜底（issue #36 后续）。
    """
    s = (tail or "").strip()
    if not s:
        return True
    prev = None
    while prev != s:
        prev = s
        s = _DSML_CLOSE_TAG_RE.sub("", s).strip()
    if not s:
        return True
    # 半截标签进行中：已见 "</" 或恰好切在首字符 "<"（1 字符/帧的真实边界）。
    # 长度护栏：真实 DSML 标签 <= ~25 字符，80 已留足余量；更长的大概率是
    # 散文，不再压住（fail-open 语义不破坏）。
    if s.startswith("</"):
        return len(s) <= 80
    return s == "<"


# issue #37：回声块**外层数组合法、内层 arguments 非法**（未转义换行/引号、
# 截断、尾部多余文本、非法转义）。这种块能确定是工具协议回声（marker + 数组 +
# 已声明的工具名），只是参数坏了——绝不能当正文放出去（协议泄漏），也不能
# 伪造一个可执行调用（会写坏文件）。统一替换为一句明确的失败说明。
BAD_ARGS_NOTICE = ("（上游返回的工具调用参数不是合法 JSON，网关已丢弃该调用，"
                   "未执行任何工具；请重试。）")

# issue #37（fail-closed）：错误详情是**固定串**——它会写进日志与客户端响应，
# 绝不能把实际参数、路径或正文带出去。
BAD_ARGS_ERROR_DETAIL = ("upstream tool-call echo contains invalid JSON "
                         "arguments; no tools were emitted")


# issue #49 方向 C 的节流状态：一分钟最多一条 WARN，其余只计数——
# 形态3（54 组空壳）一次会话就能刷出几十条，不节流会把日志淹掉。
_LEAK_WARN_LOCK = threading.Lock()
_LEAK_WARN_STATE = {"last": 0.0, "suppressed": 0, "total": 0}
_LEAK_WARN_INTERVAL = 60.0


def _log_unrecovered_leak(text, where="chat"):
    """识别到「像工具协议回声、但四条回读路径都没认」时记一条 WARN（issue #49 方向 C）。

    为什么必须可见：失败路径是 fail-open（原样透传），于是**协议失败**被转换成
    **语义失真**——模型说「已清理」，工具其实没执行，客户端看到的是正常结束。
    日志至少让发生率可观测，而不是只能靠用户去查磁盘。
    节流：一分钟一条，其余计入 suppressed（下一条日志里带出来）。
    """
    try:
        t = text or ""
        marks = t.count(LEAK_MARKER) + t.count(LEAK_MARKER_ALT)
        dsml = t.count("DSML")
        if not marks and not dsml:
            return
        with _LEAK_WARN_LOCK:
            st = _LEAK_WARN_STATE
            st["total"] += 1
            now = time.time()
            if now - st["last"] < _LEAK_WARN_INTERVAL:
                st["suppressed"] += 1
                return
            sup = st["suppressed"]
            total = st["total"]
            st["last"] = now
            st["suppressed"] = 0
        log("unrecovered tool-protocol leak passed through (%d chars, "
            "markers=%d, dsml=%d) at %s — issue #49 (total=%d, suppressed=%d)"
            % (len(t), marks, dsml, where, total, sup),
            level="WARN", tag="chat")
    except Exception:
        pass


EMPTY_ECHO_ERROR_DETAIL = (
    "upstream returned only a truncated tool-call echo (no usable call); "
    "the turn was failed on purpose so the client retries instead of "
    "silently treating the task as finished (issue #72)"
)


def _echo_names_declared(text, allowed_names):
    """回声里出现的工具名**全部**在本次声明集合里（issue #72 收紧判据）。

    只按「声明了 tools」就 fail-closed 太宽：模型复述**未声明**工具时我们本来就
    恢复不了（#27），把它判成失败会误伤一批正常回合。
    """
    if not allowed_names:
        return False
    names = re.findall(r'"name"\s*:\s*"([^"]{1,120})"', str(text or ""))
    if not names:
        return False
    return all(n in allowed_names for n in names)


def _marker_only_echo(text):
    """整段除了泄漏标记之外什么都没有（issue #72 的退化形态）。"""
    if not str(text or "").strip():
        return False
    t = _normalize_leak_marker(str(text or "").strip())
    rest = t
    while rest.startswith(LEAK_MARKER):
        rest = rest[len(LEAK_MARKER):].lstrip()
    rest = _strip_dsml_close_tail(rest).strip()
    return rest == ""


def _leak_residue_present(text):
    """这段文本是不是「剥不干净的协议残片」——不是散文里提到标记，是真的漏了。

    issue #49 的三条「认不出就当正文补发」分支都是 fail-open：残片进到客户端
    的 content 里，coding agent 会把标记与半截参数当成工具协议去解析，结果是
    整轮任务静默中断（2026-10-30 实测 4828 字符残片打断一次、31 字符一次）。

    判据必须**双向精确**：
      · 没有泄漏标记 -> 不是残片（普通正文/示例代码）；
      · 有标记但只是散文在讨论它（没有标签、没有 JSON 键）-> 不是残片，
        否则「解释这个 bug 的那轮回复」会被自己打断，客户端无限重试。
    """
    t = str(text or "")
    if not t or not (LEAK_MARKER in t or LEAK_MARKER_ALT in t):
        return False
    if "DSML" in t and "<" in t:                       # DSML 标签残片
        return True
    if "</" in t:                                      # 闭标签尾巴
        return True
    if re.search(r'"(?:arguments|name)"\s*:', t):      # 半截调用参数
        return True
    return "<tool_call" in t or '{"' in t


_LEAK_STRUCT_RE = re.compile(
    r"name\s*=\s*[\"']"                 # DSML invoke/parameter 属性
    r"|<tool_call"                      # 伪标签
    r"|\"(?:arguments|name)\"\s*:"      # JSON 调用字段
    r"|\{\""                            # 参数对象开头
)


_LEAK_TAG_RE = re.compile(r"<\s*/?\s*[A-Za-z_][\w:.-]*\s*/?\s*>")

# DSML 令牌：`<|DSML|calls>` / `</｜DSML｜｜ parameter>` / `<｜DSML｜invoke>` 都算
_DSML_TOKEN_RE = re.compile(r"<[^<>]{0,4}DSML|DSML[^<>]{0,4}>|｜DSML｜")


def _dsml_residue_present(text):
    """有 DSML 协议令牌或别的协议结构 —— **不要求出现 LEAK_MARKER**。

    `_sse_recover_dsml` 只有在上游流里出现过 DSML 令牌时才会被调用，所以进到它的
    尾部 else 分支时，DSML 本身已经确认存在。2026-10-30 17:58 实测漏了一条
    `markers=0, dsml=3` 的 58 字符残片：只带 DSML 令牌、没有 LEAK_MARKER，
    用 `_leak_residue_present` 判就漏过去了。
    """
    t = str(text or "")
    if not t or "DSML" not in t:
        return False
    if _DSML_TOKEN_RE.search(t):
        return True
    return bool(_LEAK_STRUCT_RE.search(t) or _LEAK_TAG_RE.search(t))


_FENCE_RE = re.compile(r"```.*?(?:```|$)|`[^`\n]{0,200}`", re.S)


def _outside_fences(text):
    """剥掉代码块/行内代码后的正文。

    非流式侧拿到的是全文，用户/模型**在代码块里讲解本协议**是正常内容
    （例如「DSML 格式长这样：```<|DSML|calls>…```」）。判定残片前先剥掉围栏，
    否则会把一段教学示例判成泄漏，白白 502 一次。
    """
    return _FENCE_RE.sub("", str(text or ""))


def _residue_text_only(text):
    """回读成功后剩下的文本里还带协议残片 -> 该丢（不影响已恢复的调用）。"""
    t = str(text or "")
    if not t or _leak_garbage_only(t):
        return False
    return bool(_leak_residue_present(t) or _dsml_residue_present(t))


def _leak_garbage_only(text):
    """只有泄漏标记和空壳标签，**没有任何可恢复结构**（issue #49 形态 3）。

    形态 3 = `[assistant 请求调用工具]` + `<terminal></terminal>` 刷 54 遍：
    既没有 JSON 也没有 invoke 属性，回读必然失败。此前它是 fail-open 补发，
    结果是客户端正文被标记与空标签塞满，coding agent 解析工具协议时直接
    断在半路（2026-10-30 实测 31 字符残片打断一次）。

    判据必须窄：**文本里得有真正的 HTML 式空标签**才算这种垃圾。
    散文里提到标记（"关于 [assistant 请求调用工具] 这个标记…"）没有标签，
    必须原样透传 —— 既有 #37/#60 的逐字节守恒测试就盯着这条。
    """
    t = str(text or "")
    if not t or not (LEAK_MARKER in t or LEAK_MARKER_ALT in t):
        return False
    if _LEAK_STRUCT_RE.search(t):
        return False
    return _LEAK_TAG_RE.search(t) is not None


def _echo_names_all_undeclared(text, allowed_names):
    """回声里出现的工具名**全部不在**本次声明集合里（issue #27 的 fail-open 边界）。

    模型复述一个没声明的工具时，我们本来就没有可恢复的调用可言，把这种残片判成
    失败会误伤一批正常回合（既有 _test_issue37 / _test_qoder 都盯着这条）。
    """
    if not allowed_names:
        return False
    t = str(text or "")
    names = re.findall(r'"name"\s*:\s*"([^"]{1,120})"', t)
    names += re.findall(r'name\s*=\s*["\']([^"\']{1,120})["\']', t)
    if not names:
        return False
    return all(n not in allowed_names for n in names)




class InvalidToolArguments(UpstreamStatus):
    """已确认是工具协议回声，但内层 arguments 不是合法 JSON（issue #37）。

    fail-closed：不泄漏协议文本、不伪造可执行调用，也**不伪装成成功结束**。
    抛到上层后由各协议的错误出口转成明确失败：
      · chat 流式   -> data: {"error": ...} + [DONE]（不再发正常 finish）
      · Responses   -> response.failed（不再发 response.completed）
      · Anthropic   -> event: error（不再发 message_stop）
      · 非流式      -> HTTP 502 + 标准错误信封
    重试与账号冷却入口都显式排除本异常（见 should_retry_envelope /
    _handle_envelope_account_cooldown）：它不是账号问题，也不该自动重发收费请求。
    """

    def __init__(self):
        super(InvalidToolArguments, self).__init__(502, BAD_ARGS_ERROR_DETAIL)


class EmptyToolEcho(InvalidToolArguments):
    """模型本轮只吐了工具协议回声、没有可用调用（issue #72）。

    继承 InvalidToolArguments：四条协议出口（chat 流式 / Responses / Anthropic /
    非流式 502）已经统一按 fail-closed 处理，重试与账号冷却入口也显式排除。
    区别只是错误文案——告诉客户端「这是残缺回声，请重试」，而不是让它误判完成。
    """

    def __init__(self, chars=0, kind="marker_only"):
        self.kind = kind
        self.integrity_failure = kind in ("missing_tool_name", "missing_tool_call",
                                          "truncated_arguments", "reasoning_only", "empty_tool_turn")
        UpstreamStatus.__init__(
            self, 502, "%s [%d chars, %s]" % (EMPTY_ECHO_ERROR_DETAIL,
                                             int(chars), kind))


_JSON_FENCE = chr(96) * 3


def _strip_json_fence(text):
    """剥掉**首/尾**代码围栏残余（头部 ```[json]`、尾部 ```）。

    为什么需要：流式里 `_find_marker_split` 会把开围栏切进散文，hold 只剩
    「marker + 数组 + 换行 + 闭围栏」；旧实现只在「整串被围栏包住」时才剥，
    于是这种形状被判成非回声 -> 当正文补发（issue #37 fail-closed 的漏检）。
    只动首尾，不碰中段。
    """
    t = (text or "").strip()
    if t.startswith(_JSON_FENCE):
        inner = t[len(_JSON_FENCE):]
        if inner[:4].lower() == "json":
            inner = inner[4:]
        t = inner.lstrip()
    if t.endswith(_JSON_FENCE) and len(t) > len(_JSON_FENCE):
        t = t[:-len(_JSON_FENCE)].rstrip()
    return t


def _echo_with_bad_args(text, allowed_names=None):
    """这段正文是否是「工具协议回声 + 内层参数非法」？（issue #37）

    判定链（全部满足才算）：
      1) 整段是 marker（方/尖括号）+ JSON 数组（可带围栏、可带 DSML 尾标签）；
      2) 外层数组能解析、非空，每项是 dict 且有非空字符串 name；
      3) 声明了 tools 时，所有 name 都在声明集合里；
      4) 至少一个 arguments 是**非空字符串但解析失败**。
    普通散文 / 讨论 marker / 合法 JSON 示例都不会命中。
    """
    if not text:
        return False
    t = _strip_json_fence(_normalize_leak_marker((text or "").strip()))
    # 围栏与 DSML 尾标签可能交替出现（围栏 -> DSML、DSML -> 围栏），
    # 剥两轮直到稳定；每轮都只动**首尾**，中段正文不受影响。
    prev = None
    while prev != t:
        prev = t
        t = _strip_json_fence(_strip_dsml_close_tail(t).strip()).strip()
    # issue #49：允许「散文 + 重复 marker」——取最后一个 marker，跳过连续重复。
    _mpos = t.rfind(LEAK_MARKER)
    if _mpos < 0:
        return False
    t = t[_mpos:]
    while t.startswith(LEAK_MARKER):
        t = t[len(LEAK_MARKER):].lstrip()
    t = _strip_dsml_close_tail(t)
    if t.endswith(_JSON_FENCE) and len(t) > len(_JSON_FENCE):
        t = _strip_dsml_close_tail(t[:-len(_JSON_FENCE)].rstrip())
    rest = t.strip()
    if not (rest.startswith("[") and rest.endswith("]")):
        return False
    try:
        arr = json.loads(rest)
    except Exception:
        return False
    if not isinstance(arr, list) or not arr:
        return False
    bad = 0
    for item in arr:
        if not isinstance(item, dict):
            return False
        name = item.get("name")
        if not isinstance(name, str) or not name.strip():
            return False
        if allowed_names and name.strip() not in allowed_names:
            return False
        if "arguments" not in item:
            return False
        args = item.get("arguments")
        if isinstance(args, (dict, list)):
            continue
        if not isinstance(args, str):
            return False
        if not args.strip():
            continue
        try:
            json.loads(args)
        except Exception:
            # 能修好就不算「坏参数」——交给 parse_leaked_tool_calls 修复后还原，
            # 否则这一轮会被 fail-closed 整轮丢掉（issue: DSH 工具参数 502）。
            if _repair_args_json(args) is None:
                bad += 1
    return bad > 0


# issue #11：tool 角色消息被序列化进 content 时的开标记（写入侧见
# flatten_messages）。网关只写开标记、不写闭标记；模型常自造一个
# 「[工具结果结束]」闭标记，甚至夹带自造的 <system_warning> 残片。
# 更根本的修法是不把 tool 结果序列化进 content（issue #11 作者建议），
# 那属于协议层重构（需要 tool_call_id 配对与结构化 message 透传），
# 本轮不做，只在回读侧兜住已被放大到正文里的回声块。
TOOL_RESULT_MARKER = "[工具结果"
TOOL_RESULT_CLOSE = "[工具结果结束]"

# issue #16-B1：跨帧补全窗口 = 最长标记长度 - 1（LEAK_MARKER 18 字符 -> 17）。
# 只有帧/缓冲**末尾**的这 17 个字符内匹配到某个标记的真前缀时才暂留；
# 下一帧一旦证伪立即补发（fail-open），不会无限压住正常文本。
_MARKER_HOLD_WINDOW = max(len(LEAK_MARKER), len(LEAK_MARKER_ALT),
                           len(TOOL_RESULT_MARKER)) - 1

# issue #16 兜底：hold 缓冲上限。正常文本长期"看起来仍是候选"时（模型写超长
# JSON/正则示例），hold 会持续增长 -> 内存与首字延迟风险。超限即 fail-open
# 放行并记一条 WARN：宁可漏一次，也不无限压住客户端。
_HOLD_MAX_CHARS = 32768            # 32KB（真实回声块远小于此；见档案 §13）
_HOLD_MAX_FRAMES = 200             # 连续空转帧上限（帧不增长才算一帧）


_ECHO_LOOSE_RE = re.compile(
    r'^\[\s*\{\s*"name"\s*:\s*"([^"]{1,200})"\s*,\s*"arguments"\s*:\s*"(.*)"\s*\}\s*\]$',
    re.DOTALL)


def _repair_json_quotes(text):
    """把「内层未转义的双引号」补上转义（issue #60）。

    模型会写出 `"arguments": "{"filename":"a.png"}"` —— 内部引号没转义，
    连外层数组都不是合法 JSON。这里先把已转义的占位，再把裸引号转义，复原。
    """
    ph = "\x00"
    s = (text or "").replace('\\"', ph)
    s = s.replace('"', '\\"')
    return s.replace(ph, '\\"')


def _repair_args_json(raw):
    """尽量把模型写坏的 arguments 修成合法 JSON（issue: DSH 工具参数 502）。

    模型高频写法：内层双引号未转义（`"command":"echo "hi" && ls"`）、尾随逗号。
    依次尝试：严格 -> 转义内层裸引号 -> 去尾随逗号 -> 两者叠加。
    返回修复后的字符串；都修不好返回 None（调用方继续按失败处理，不伪造调用）。
    """
    text = str(raw or "")
    if not text.strip():
        return ""
    cands = [text]
    try:
        cands.append(_repair_json_quotes(text))
    except Exception:
        pass
    # 更强的一档：按 JSON 状态机只转义「未转义的内层引号」（_escape_unescaped_quotes，
    # 与 <tool_call> 解析同源）。模型写 `"command":"echo "hi" && ls"` 时这一步能救回来。
    try:
        _esc = _escape_unescaped_quotes(text)
        if _esc not in cands:
            cands.append(_esc)
    except Exception:
        pass
    for base in list(cands):
        cands.append(re.sub(r",\s*([}\]])", r"\1", base))
    for cand in cands:
        try:
            json.loads(cand)
            return cand
        except Exception:
            continue
    return None


def _salvage_echo_array(rest):
    """宽松重建「[{"name":…,"arguments":"<未转义 JSON>"}]」（issue #60）。

    严格 json.loads 失败时才调用；只处理**单调用**形态（模型复述几乎都是单调用），
    重建后再交给调用方做同一套严格校验（name 命中声明、arguments 合法）。
    """
    m = _ECHO_LOOSE_RE.match((rest or "").strip())
    if not m:
        return None
    name, raw_args = m.group(1), m.group(2)
    for cand in (raw_args, _repair_json_quotes(raw_args)):
        try:
            json.loads(cand)
            return [{"name": name, "arguments": cand}]
        except Exception:
            continue
    return None


# ---------------------------------------------------------------------------
# 伪 XML 工具调用：`<tool_call> Name {json} </tool_call>`（issue #137）
# ---------------------------------------------------------------------------
# 上游（尤其自定义供应商 / 经转换层中转的模型）会吐这种非标准形态：
#   [assistant 请求调用工具] <tool_call> Bash {"command":"ls -la"} </tool_call>
# 它既不是 OpenAI 结构化 tool_calls、也不是 DSML、也不是网关自己的
# marker+JSON 数组 —— 三个既有解析器全部认不出，整段被判定成「无法还原的
# 协议残片」，流式中途 fail-closed，客户端看到的就是整轮静默中断。
TOOL_CALL_OPEN = "<tool_call"
_CALL_TAG_OPEN_RE = re.compile(r"<\s*tool_call\s*>", re.IGNORECASE)
_CALL_TAG_OPEN_ATTR_RE = re.compile(
    r"<\s*tool_call\b([^>]*)>", re.IGNORECASE)
_CALL_TAG_CLOSE_RE = re.compile(r"<\s*/\s*tool_call\s*>", re.IGNORECASE)
_CALL_TAG_ATTR_NAME_RE = re.compile(
    r"""\b(?:name|tool|tool_name|function)\s*=\s*(?:"([^"]+)"|'([^']+)')""",
    re.IGNORECASE)
_CALL_TAG_NAME_RE = re.compile(
    r"\s*([A-Za-z_][A-Za-z0-9_.:\-]*)\s*(?=[({\[]|$)")
# 形态 D：名字后可跟逗号/冒号/等号分隔符（`Bash, {...}` / `Bash: {...}`）
_CALL_TAG_LEAD_RE = re.compile(
    r"\s*([A-Za-z_][A-Za-z0-9_.:\-]*)\s*(?=[,:=]|[({\[]|$)")


def _escape_unescaped_quotes(s):
    """把 JSON 字符串值里**未转义**的双引号补上转义。

    模型写 `<tool_call>Bash {"command":"echo "hi" && ls"}</tool_call>` 时，内层
    引号没有转义，整个对象都不是合法 JSON。判据：字符串内遇到的 `"`，只有其后
    第一个非空白字符是 `, } ] :` 或文本结束才算闭合引号，否则是内层字面引号。
    已经写成 `\"` 的保持原样。
    """
    out, in_str, i, n = [], False, 0, len(s)
    while i < n:
        c = s[i]
        if not in_str:
            out.append(c)
            if c == '"':
                in_str = True
            i += 1
            continue
        if c == "\\" and i + 1 < n:
            out.append(s[i:i + 2])      # 已成对的转义序列整体搬运
            i += 2
            continue
        if c == '"':
            j = i + 1
            while j < n and s[j] in " \t\r\n":
                j += 1
            if j >= n or s[j] in ",}]:":
                out.append(c)
                in_str = False
            else:
                out.append('\\"')
            i += 1
            continue
        out.append(c)
        i += 1
    return "".join(out)


def _loads_lenient(raw):
    """尽量把工具参数文本解析成 JSON；全部尝试失败返回 None。

    依次尝试：严格解析 -> 去尾随逗号 -> 转义内层裸引号 -> 两者叠加。
    与 _salvage_echo_array 同一定位：模型复述的参数常有未转义引号。
    """
    t = str(raw or "").strip()
    if not t:
        return {}
    no_trailing = re.sub(r",\s*([}\]])", r"\1", t)
    escaped = _escape_unescaped_quotes(t)
    cands = [t]
    if no_trailing != t:
        cands.append(no_trailing)
    if escaped != t:
        cands.append(escaped)
        cands.append(re.sub(r",\s*([}\]])", r"\1", escaped))
    for cand in cands:
        try:
            return json.loads(cand)
        except Exception:
            continue
    return None


def _make_tool_call(name, args):
    """组装成 OpenAI 结构化 tool_call；参数不是合法 JSON 时返回 None。"""
    name = str(name or "").strip().strip("\"'`")
    if not name or not re.match(r"^[A-Za-z_][A-Za-z0-9_.:\-]*$", name):
        return None
    if isinstance(args, (dict, list)):
        argstr = json.dumps(args, ensure_ascii=False)
    elif isinstance(args, str):
        argstr = args.strip() or "{}"
    elif args is None:
        argstr = "{}"
    else:
        argstr = json.dumps(args, ensure_ascii=False)
    try:
        json.loads(argstr)
    except Exception:
        return None
    return {"id": _new_id("call_"), "type": "function",
            "function": {"name": name, "arguments": argstr}}


def _parse_one_call_tag(body, attr_name=None):
    """单个标签块 -> tool_call：

    形态 A：`{"name": "Bash", "arguments": {...}}`（JSON 对象）
    形态 B：`Bash {"command": "ls"}` / `Bash({...})` / 只有工具名
    形态 C：`<tool_call name="Bash">{...}</tool_call>`（名字在属性里）
    形态 D：`Bash, {"command":"ls"}` / `Bash: {...}`（名字后用逗号/冒号分隔）
    """
    b = _strip_json_fence((body or "").strip())
    if attr_name:
        # 形态 C：属性给了工具名，正文就是参数本身
        b = b.lstrip("=:").strip()
        if not b:
            return _make_tool_call(attr_name, {})
        args = _loads_lenient(b)
        if args is None:
            return None
        return _make_tool_call(attr_name, args)
    if not b:
        return None
    if b.startswith("{"):
        obj = _loads_lenient(b)
        if not isinstance(obj, dict):
            return None
        name = obj.get("name") or obj.get("tool") or obj.get("tool_name")
        if not (isinstance(name, str) and name.strip()):
            return None        # 只有一个裸参数对象，没有工具名 -> 无法还原
        for key in ("arguments", "input", "args", "parameters"):
            if key in obj:
                return _make_tool_call(name, obj.get(key))
        return _make_tool_call(name, {})
    # 形态 D 的探测必须在 _CALL_TAG_NAME_RE 之前：后者的前瞻要求「名后紧跟
    # ( { [ 或结尾」，`Bash, {…}` / `Bash: {…}` 会整个 match 失败。
    m = _CALL_TAG_LEAD_RE.match(b)
    if not m:
        return None
    # 字符类含 `:` 是为了命名空间工具（`ns:tool`）；但 `Read: {…}` 里的冒号
    # 是分隔符，会被贪心吃进名字。只剥**尾**冒号，命名空间名不受影响。
    name = m.group(1).rstrip(":")
    rest = b[m.end():].lstrip(",:=").strip()
    if rest.startswith("(") and rest.endswith(")"):
        rest = rest[1:-1].strip()
    if not rest:
        return _make_tool_call(name, {})
    args = _loads_lenient(rest)
    if args is None:
        return None
    return _make_tool_call(name, args)


def parse_tool_call_tags(text, allowed_names=None):
    """把 `<tool_call> Name {json} </tool_call>` 还原成结构化 tool_calls。

    严格守卫（避免把「讲解这个格式」的普通回复误判成一次调用）：
      1) 至少一个标签块能解析出工具名 + 合法 JSON 参数；
      2) 本次请求声明了 tools 时，解析出的工具名必须全部命中声明集合；
      3) 最后一个标签块之后只能剩空白 / 围栏残片 —— 真实泄漏永远在消息末尾，
         讲解示例后面通常还有说明文字。

    返回 (calls|None, clean_text)；clean_text 是剥掉标签块与网关 marker 后
    的剩余正文（未识别时原样返回 text）。
    """
    t = str(text or "")
    if not t or TOOL_CALL_OPEN not in t.lower():
        return None, text
    spans, calls, pos = [], [], 0
    while True:
        m = _CALL_TAG_OPEN_ATTR_RE.search(t, pos)
        if not m:
            break
        attr_name = None
        for am in _CALL_TAG_ATTR_NAME_RE.finditer(m.group(1) or ""):
            attr_name = am.group(1) or am.group(2)
            break
        close = _CALL_TAG_CLOSE_RE.search(t, m.end())
        nxt = _CALL_TAG_OPEN_ATTR_RE.search(t, m.end())
        if nxt and (close is None or nxt.start() < close.start()):
            # 缺闭标签（流被截断）：拿下一个开标签前的文本当参数
            body, end = t[m.end():nxt.start()], nxt.start()
        elif close is not None:
            body, end = t[m.end():close.start()], close.end()
        else:
            body, end = t[m.end():], len(t)
        call = _parse_one_call_tag(body, attr_name)
        if call is not None:
            calls.append(call)
            spans.append((m.start(), end))
        pos = max(end, m.end())
    if not calls:
        return None, text
    # 未声明 tools 的会话里 `<tool_call>` 几乎都是在讨论这个格式（教程、提问、
    # 粘贴示例）—— 不还原，交回正文，避免把聊天内容变成客户端无法执行的调用。
    if not allowed_names:
        return None, text
    if not all(c["function"]["name"] in allowed_names for c in calls):
        return None, text
    # 有没有网关 marker 决定了判定宽严：
    #   · 有 marker  -> 模型在复述网关写进历史的协议（真泄漏）；
    #   · 无 marker  -> 只是正文里出现了标签，必须「整段就是一个块」才算，
    #                   否则讲解示例（标签前后都有散文）会被误判成一次真实调用。
    has_marker = bool(_LEAK_MARKER_RE.search(t))
    lead = _LEAK_MARKER_RE.sub("", t[:spans[0][0]]).strip().strip("`").strip()
    if not has_marker and lead:
        return None, text
    # 块之后的残留：允许 marker 变体、围栏、以及**不含协议结构的短散文**
    # （模型常写「以上是本次操作」之类收尾）。带标签/JSON 键的残留仍判失败，
    # 那是真的没剥干净，宁可交回正文也不伪造调用。
    tail_txt = _LEAK_MARKER_RE.sub("", t[spans[-1][1]:]).strip().strip("`").strip()
    if tail_txt and (_LEAK_STRUCT_RE.search(tail_txt)
                     or _CALL_TAG_OPEN_RE.search(tail_txt)):
        return None, text
    if not has_marker and tail_txt:
        return None, text
    clean, last = [], 0
    for start, end in spans:
        clean.append(t[last:start])
        last = end
    clean.append(t[last:])
    out = _LEAK_MARKER_RE.sub("", "".join(clean))
    out = re.sub(r"<\s*assistant\s*请求调用工具\s*>", "", out)
    return calls, out.strip()


def parse_leaked_tool_calls(text, allowed_names=None):
    """把模型复述的「marker + JSON 数组」还原成结构化 tool_calls。

    严格守卫（避免把"讨论该标记的普通回复"误判为工具调用）：
      1) 整段正文 strip 后必须**恰好**是 marker + JSON 数组（可带 ``` 围栏）；
      2) 数组非空，每项 name 为非空字符串、arguments 为合法 JSON（字符串或对象）；
      3) 本次请求声明了 tools 时，所有 name 必须命中声明集合。

    返回 (tool_calls|None, clean_text)：识别成功时 clean_text 为空串
    （整段都是该块）；未识别时原样返回 text。
    """
    t = (text or "").strip()
    # issue #36 follow-up: normalize the angle-bracket marker variant.
    t = _normalize_leak_marker(t)
    # issue #36：整段解析前先剥尾部 DSML 闭合标签残片。
    t = _strip_dsml_close_tail(t)
    # 整段被 ``` 围栏包裹时先剥壳（模型复述时常带围栏）
    if t.startswith("```") and t.endswith("```") and len(t) > 6:
        inner = t[3:]
        if inner[:4].lower() == "json":
            inner = inner[4:]
        t = inner[:-3].strip()
    # issue #49：模型在长会话里会写成「散文 + marker + marker + 数组 + DSML 尾」。
    # 取**最后一个** marker 起算（前面散文作为 clean 返回，由调用方补发），
    # 再剥掉连续重复的 marker 与尾部围栏——这些都不放松后面的严格校验。
    # issue #51：截图里出现「闭标签 + 数组」（无 marker）与「marker + 杂字 + 数组」。
    # 先剥掉前导的 DSML 闭合标签，再决定起点。
    t = re.sub(r"^(?:\s*</[^>]*DSML[^>]*>)+", "", t).strip()
    # issue #60 follow-up：marker 可能写成 [<assistant …] / 尾括号缺失，
    # 用正则取**最后一个**变体，避免每出现一种括号组合就漏一次。
    _mpos, _mend = _last_marker_span(t)
    if _mpos < 0:
        # 无 marker：允许「整段就是 [{name, arguments}] 数组」（严格校验仍在下面）
        if t.startswith("["):
            t = LEAK_MARKER + chr(10) + t     # 复用同一套解析路径
            _mpos, _mend = 0, len(LEAK_MARKER)
        else:
            return None, text
    # 前缀里残留的任何 marker 变体都不能当正文发给客户端。
    prefix = _LEAK_MARKER_RE.sub("", t[:_mpos]).rstrip()
    t = t[_mend:]
    while True:
        _m = _LEAK_MARKER_RE.match(t.lstrip())
        if not _m:
            break
        t = t.lstrip()[_m.end():]
    t = t.lstrip()
    t = _strip_dsml_close_tail(t)
    if t.endswith(_JSON_FENCE) and len(t) > len(_JSON_FENCE):
        t = _strip_dsml_close_tail(t[:-len(_JSON_FENCE)].rstrip())
    rest = t.strip()
    if not (rest.startswith("[") and rest.endswith("]")):
        # issue #51 形态C：marker 后跟杂字（如 ">）、且数组的开头 [ 丢了。
        # 取第一个 { 到最后一个 } 重新包成数组——后续严格校验不变。
        _i = rest.find("{")
        _j = rest.rfind("}")
        if (not rest.startswith("[")) and 0 <= _i < _j:
            _cand = "[" + rest[_i:_j + 1] + "]"
            try:
                json.loads(_cand)
                rest = _cand
            except Exception:
                return None, text
        else:
            return None, text
    try:
        arr = json.loads(rest)
    except Exception:
        # issue #60：内层引号未转义时外层也非法——按单调用形态抢救一次
        arr = _salvage_echo_array(rest)
        if arr is None:
            return None, text
    if not isinstance(arr, list) or not arr:
        return None, text
    calls = []
    for item in arr:
        if not isinstance(item, dict):
            return None, text
        name = item.get("name")
        args = item.get("arguments")
        if not isinstance(name, str) or not name.strip():
            return None, text
        if isinstance(args, (dict, list)):
            args = json.dumps(args, ensure_ascii=False)
        if not isinstance(args, str):
            return None, text
        if args.strip():
            try:
                json.loads(args)
            except Exception:
                _fixed = _repair_args_json(args)
                if _fixed is None:
                    return None, text
                args = _fixed
                try:
                    RECOVERY_STATS = _recovery_stats()
                    RECOVERY_STATS["args_repaired"] = RECOVERY_STATS.get("args_repaired", 0) + 1
                except Exception:
                    pass
        calls.append({
            "id": _new_id("call_"),
            "type": "function",
            "function": {"name": name.strip(), "arguments": args},
        })
    if allowed_names:
        if not all(c["function"]["name"] in allowed_names for c in calls):
            return None, text
    return calls, prefix


def _leak_body_offset(text):
    """把「marker 之前的围栏前缀 / marker 之后的正文」解析出来。

    返回 (state, body)：state='pre'（还处在围栏/前缀区，未到 marker）、
    state='body'（已越过 marker，body 为其后文本）、state='no'（显然不是）。
    流式暂存与判真共用同一套前缀规则（含 ``` 与 ```json 围栏）。
    """
    t = _normalize_leak_marker((text or "")).lstrip()
    if not t or LEAK_MARKER.startswith(t):
        return "pre", None
    _m = _LEAK_MARKER_RE.match(t)
    if _m:
        # issue #49：模型会连写两个 marker（数组在第二个之后）——跳过重复的，
        # 否则 hold 会被判成「body 不是数组」而在流式中途证伪、整块补发。
        b = t[_m.end():].lstrip()
        while True:
            _m2 = _LEAK_MARKER_RE.match(b)
            if not _m2:
                break
            b = b[_m2.end():].lstrip()
        # 重复 marker 还没打完（跨帧）——仍算候选，内容留空等下一帧。
        if b and _marker_prefix_ok(b):
            return "body", ""
        return "body", b
    # issue #60 follow-up：任意括号组合的**真前缀**（跨帧进行中）同样算 pre——
    # 1 字符/帧时 '[' 或 '<' 单独到达，不能当散文放出（否则 marker 开头丢失）。
    if _marker_prefix_ok(t):
        return "pre", None
    if not t.startswith("`"):
        return "no", None
    if len(t) < 3:
        return ("pre", None) if "```".startswith(t) else ("no", None)
    if not t.startswith("```"):
        return "no", None
    rest = t[3:]
    low = rest.lstrip().lower()
    if low.startswith("json"):
        after = rest.lstrip()[4:].lstrip()
    elif LEAK_MARKER.startswith(low) or low.startswith(LEAK_MARKER):
        after = rest.lstrip()          # 无语言标记的 ``` 围栏
    elif "json".startswith(low):
        return "pre", None             # 语言标记还没打完（j/js/json）
    else:
        return "no", None
    if LEAK_MARKER.startswith(after):
        return "pre", None
    if after.startswith(LEAK_MARKER):
        return "body", after[len(LEAK_MARKER):]
    return "no", None


def _leak_prefix_hold(text):
    """文本仍可能是泄漏块的前缀？（流式 hold-back 用）"""
    return _leak_body_offset(text)[0] != "no"


def _tool_names_from_payload(payload):
    """取客户端本次请求声明的工具名集合（回读守卫用）。"""
    names = set()
    for t in (payload or {}).get("tools") or []:
        if not isinstance(t, dict):
            continue
        fn = t.get("function") if isinstance(t.get("function"), dict) else t
        name = fn.get("name") or ""
        if name:
            names.add(str(name))
    return names or None


def _json_array_prefix_ok(text):
    """text 是否仍可能扩展成合法 JSON 数组字面量（流式暂存判定用）。"""
    s = (text or "").strip()
    if not s:
        return True
    if not s.startswith("["):
        return False
    try:
        json.loads(s)
        return True
    except Exception as exc:
        msg = str(exc)
        # 未闭合字符串的报错位置在字符串开头，但仍可继续扩展
        if msg.startswith("Unterminated string"):
            return True
        pos = getattr(exc, "pos", None)
        if pos is None:
            return False
        if msg.startswith("Invalid \\uXXXX escape"):
            # issue #16-B3：截断落在未写完的转义里（"...\\u6" / "...\\u63a2"）。
            # json.loads 的报错位置在**反斜杠**处而非末尾，旧的
            # `pos >= len(s) - 1` 兜底会判 False -> 不吞 -> 泄漏。
            # 「未写完」（hex 不足）与「彻底非法」（如 \\uZZZZ）在异常消息层面
            # 无法区分，一律宽松 hold —— 流末仍会走吞掉/补发判定（parse_leaked /
            # _leaked_partial_droppable），宽松只影响延迟、不改变最终结论。
            # 实测（Python 3.13）：pos 指向 'u' 本身（如 s[pos-1] == "\\"）；
            # 为稳妥两种位置都检查。
            return (s[max(0, pos - 1):pos + 1] == "\\u"
                    or s[pos:pos + 2] == "\\u")
        # issue #60: 内层 arguments 的引号未转义时，json 会在数组中途报
        # "Expecting , delimiter" / "Expecting property name"。这不是截断，
        # 而是要靠流末 salvage 重建——继续 hold，别中途证伪漏成正文。
        if ("arguments" in s and (
                msg.startswith("Expecting ',' delimiter")
                or msg.startswith("Expecting property name"))):
            return True
        if msg.startswith("Extra data"):
            # 数组已完整，尾随的只能是（可能还没打完的）``` 收尾围栏
            tail = s[pos:].strip()
            # issue #36 follow-up: the tail may also be upstream DSML
            # close tags (complete, or cut mid-tag by a frame boundary
            # before the closing >). Hold those too - the stream-end
            # parse strips them; leniency only delays, never changes
            # the final verdict.
            if (not tail) or "```".startswith(tail):
                return True
            # issue #37 follow-up：闭围栏**之后**还可能跟 DSML 尾标签。小分块时
            # 会出现「``` + 换行 + 半截 </…」——旧逻辑直接喂给
            # _dsml_tail_holdable，它看到开头是反引号就判 False，于是候选被
            # 中途证伪、整块当正文补发（真·泄漏）。先剥掉完整闭围栏再看剩余。
            if tail.startswith(_JSON_FENCE):
                tail = tail[len(_JSON_FENCE):].strip()
                if not tail:
                    return True
            return _dsml_tail_holdable(tail)
        # 语法错误点落在末尾（未闭合括号等）→ 还允许继续扩展
        return pos >= len(s) - 1


def _find_marker_split(text, allow_prefix=True):
    """把正文切成 (立即发出, 暂存候选)：在首个完整标记处切开（issue #16-B1）。

    - 命中完整标记 -> (标记之前的散文, 标记及其后)；
    - allow_prefix=True 且**末尾**是某标记的真前缀（长度 < 标记）时，把这段
      前缀留给下一帧（跨帧补全窗口 _MARKER_HOLD_WINDOW）；
    - 无命中 -> (text, "")。

    背景：服务端 delta 切分不可控，"散文 + marker" 可能落在同一帧，而
    _leak_prefix_hold 只认「整帧以标记开头」-> 整帧被透传 -> 泄漏。
    """
    t = _normalize_leak_marker(text or "")
    if not t:
        return "", ""
    best = -1
    # issue #60 follow-up：任意括号变体（[<assistant …] / 尾括号缺失）都要能切开，
    # 否则「散文 + marker」同帧到达时整块被当正文发出去。
    _m = _LEAK_MARKER_RE.search(t)
    if _m:
        best = _m.start()
    i = t.find(TOOL_RESULT_MARKER)
    if i != -1 and (best == -1 or i < best):
        best = i
    if best != -1:
        return t[:best], t[best:]
    if not allow_prefix:
        return t, ""
    _win = _facade_attr("_MARKER_HOLD_WINDOW", _MARKER_HOLD_WINDOW)
    tail = t[-_win:] if len(t) > _win else t
    for n in range(len(tail), 0, -1):
        seg = tail[-n:]
        if _marker_prefix_ok(seg) or TOOL_RESULT_MARKER.startswith(seg):
            return t[:-n], t[-n:]
    return t, ""


def _marker_starts_at(text):
    """text 是否以某标记开头，或整段就是它的真前缀（跨帧补全中）。"""
    t = text or ""
    if not t:
        return True
    # issue #60 follow-up：括号变体（[<assistant …] / 缺尾括号）同样算命中；
    # 单靠 startswith(常量) 会让大块开头的变体直接漏出去。
    if _LEAK_MARKER_RE.match(t) or _marker_prefix_ok(t):
        return True
    for mk in (LEAK_MARKER, LEAK_MARKER_ALT, TOOL_RESULT_MARKER):
        if t.startswith(mk):
            return True
        if len(t) < len(mk) and mk.startswith(t):
            return True
    return False


def _tool_tag_candidate(text):
    """这段文本是否仍是「`<tool_call> Name {json} </tool_call>`」候选（issue #137）。

    只对**块形态本身**判定，不管前面的 marker：
      · 标签还没打完（"<" "<tool_ca" …）-> 仍是候选，等下一帧；
      · 标签已开、闭标签未到 -> 仍是候选；
      · 闭标签已到 -> 之后只能剩空白/围栏/marker，出现别的字即证伪
        （"例如 <tool_call>…</tool_call> 就是这样" 这类讲解不会被吞）。
    """
    t = (text or "").lstrip()
    if not t:
        return True
    low = t.lower()
    if TOOL_CALL_OPEN.startswith(low):
        return True
    if not low.startswith(TOOL_CALL_OPEN):
        return False
    # "<tool_callXXX" 只有紧跟分隔符才算标签：`<tool_calling>` 是普通词。
    nxt = low[len(TOOL_CALL_OPEN):len(TOOL_CALL_OPEN) + 1]
    if nxt and nxt not in (">", " ", "\t", "\n", "\r", "/"):
        return False
    # 开标签可以带属性（`<tool_call name="Bash">`）；只要 `>` 还没到就继续等。
    if ">" not in t:
        return True
    if not _CALL_TAG_OPEN_ATTR_RE.match(t):
        return False
    close = _CALL_TAG_CLOSE_RE.search(t)
    if close is None:
        return True
    rest = _LEAK_MARKER_RE.sub("", t[close.end():]).strip().strip("`").strip()
    if not rest:
        return True
    # 块后已出现正文：只要不含协议结构就仍是候选（收尾散文很常见）
    return _LEAK_STRUCT_RE.search(rest) is None


def _still_leak_candidate(text):
    """整段文本目前是否仍是「marker + JSON 数组」候选？（流式暂存判定用）"""
    state, body = _leak_body_offset(text)
    if state == "pre":
        return True
    if state == "no":
        return False
    rest = (body or "").lstrip()
    if not rest:
        return True
    # issue #137：伪 XML 工具调用（`<tool_call>Name {json}</tool_call>`）不是
    # JSON 数组，但同属「marker + 协议块」，必须继续 hold 到流末再判定；
    # 否则第二帧就被证伪、整块当正文补发（或中途 fail-closed）。
    if _tool_tag_candidate(rest):
        return True
    # issue #51：marker 之后可能先跟一小段杂字（">、=、: 等）再进数组，
    # 且数组开头的 [ 可能丢了（直接 {"name":...}）。两种都保持候选，
    # 由流末 parse（含补括号启发式）决定成败。
    # issue #60 follow-up：marker 变体可能多带一个 ]（[assistant …]]），也算杂字。
    _trimmed = rest.lstrip(chr(34) + chr(39) + ">=: ]").lstrip()
    if not _trimmed:
        return True          # 目前全是杂字（还没进数组）：继续等
    if _trimmed[0] in "[{":
        rest = _trimmed
        if rest.startswith("{"):
            return True
    if rest.endswith("```"):
        rest = rest[:-3]
    return _json_array_prefix_ok(rest)


def _leaked_partial_droppable(text, allowed_names=None):
    """issue #9：正文是网关自己写入历史的工具调用回声、但被截断（JSON 不完整/
    非法）时，应吞掉整段而不是透传给终端用户。三个条件同时成立才吞：
      1) strip 后以 LEAK_MARKER 开头（真实散文回复几乎不会这样开头）；
      2) 本次请求声明了 tools（allowed_names 非空）——与恢复路径同前置条件；
      3) marker 之后（剥掉围栏后）仍是 JSON 数组字面量的前缀
         （复用现成的 _json_array_prefix_ok）——即"本该是数组，只是没写完"。
    返回 True = 应吞掉正文（输出空 content）。

    完整且合法的 JSON 数组不算：那种情况下恢复失败另有原因（工具名未声明 /
    arguments 非法），保持既有 fail-open 透传语义（见 _test_qoder.py 的 [27]
    断言"未声明工具名 -> 不吞正文"），只有"数组本身没写完 / 非法"才吞。
    """
    if not text or not allowed_names:
        return False
    t = text.strip()
    if not t:
        return False
    if t == LEAK_MARKER:
        # 只有 marker、连数组都没开始写：判据 3 的退化情形，同样是回声。
        return True
    state, body = _leak_body_offset(t)
    if state != "body":
        return False
    rest = (body or "").strip()
    if rest.endswith("```"):
        rest = rest[:-3].strip()
    if not _json_array_prefix_ok(rest):
        return False
    try:
        json.loads(rest)
        return False
    except Exception:
        return True


def _tool_echo_head(text):
    """切分「[工具结果<name>]」开标记行 → (body, ok)；ok=False 表示不是合法开标记。"""
    t = (text or "").strip()
    if not t.startswith(TOOL_RESULT_MARKER):
        return None, False
    rest = t[len(TOOL_RESULT_MARKER):]
    close = rest.find("]")
    if close == -1 or "\n" in rest[:close]:
        return None, False          # 标记行未闭合 / 换行后才有 ]：非本网关形态
    return rest[close + 1:], True


def _tool_echo_droppable(text, allowed_names=None):
    """issue #11：正文是「[工具结果...]」回声块时吞掉整段（与 issue #9 同形态）。

    三个条件同时成立才吞：
      1) strip 后是合法开标记行（TOOL_RESULT_MARKER + 可选 name + ]）；
      2) 本次请求声明了 tools（allowed_names 非空）——与既有回读同一前置；
      3) 形态自洽：出现模型自造的闭标记 TOOL_RESULT_CLOSE，或标记之后（忽略空白）
         以 JSON/标签起始字符开头（含被截断、永不闭合的块）。

    为什么吞掉而不是还原成 tool 消息：还原需要把回声与历史上的 tool_call_id
    配对（网关现在压平进 content 时并未保留 call_id），本轮不引入该复杂度，
    只做「不把内部协议文本交给终端用户」。

    不吞（fail-open）：不以标记开头；标记后跟自然语言散文；未声明 tools。
    """
    if not text or not allowed_names:
        return False
    body, ok = _tool_echo_head(text)
    if not ok:
        return False
    if TOOL_RESULT_CLOSE in body:
        return True
    rest = body.lstrip()
    if not rest:
        return True                 # 只有开标记：退化形态（与 #9 的纯 marker 一致）
    return rest[0] in "{[\"<"


def _tool_echo_prefix_hold(text):
    """流式 hold-back：这段缓冲仍可能是 issue #11 的回声块吗？（宽松版判据）"""
    t = (text or "").lstrip()
    if not t:
        return True
    if TOOL_RESULT_MARKER.startswith(t):
        return True                 # 标记本身还没打完
    body, ok = _tool_echo_head(t)
    if not ok:
        return False                # 不是标记形态 -> 证伪，立即放行
    if TOOL_RESULT_CLOSE in body:
        return True
    rest = body.lstrip()
    if not rest:
        return True
    return rest[0] in "{[\"<"


def _echo_hold_candidate(text):
    """统一暂存判定：仍可能是 #8 数组回声或 #11 工具结果回声？"""
    return _still_leak_candidate(text) or _tool_echo_prefix_hold(text)


def _carry_delta(delta):
    """取一帧里「除 content 外的增量」（tool_calls / reasoning_content）。

    issue #124：合成正文帧时只带 content，会把**同一帧里的** tool_calls 起点
    （带 function.name）整个丢掉 —— 下游只收到后续参数帧，index 上永远没有
    name，ai-sdk 系客户端收尾时抛 "tool call delta is missing id or name"。
    正文要被改写时，这两类增量必须原样搬运到合成帧里。
    """
    if not isinstance(delta, dict):
        return {}
    out = {}
    tcs = delta.get("tool_calls")
    if isinstance(tcs, list) and tcs:
        out["tool_calls"] = tcs
    rc = delta.get("reasoning_content")
    if isinstance(rc, str) and rc:
        out["reasoning_content"] = rc
    return out


def _content_chunk(meta, piece, delta=None, finish_reason=None):
    """正文帧 = content + 该帧原有的 tool_calls/reasoning 增量（issue #124）。"""
    body = {"content": piece}
    body.update(_carry_delta(delta))
    return _leak_chunk_frame(meta, body, finish_reason)



def _leak_chunk_frame(meta, delta, finish_reason=None):
    """按流式 chat.completion.chunk 形态合成一帧（沿用上游的 id/model）。"""
    payload = {
        "id": meta.get("id") or "chatcmpl-qoder",
        "object": "chat.completion.chunk",
        "created": meta.get("created") or int(time.time()),
        "model": meta.get("model") or "",
        "choices": [{"index": 0, "delta": delta,
                     "finish_reason": finish_reason}],
    }
    return ("data: " + json.dumps(payload, ensure_ascii=False)
            + "\n\n").encode("utf-8")


def _frame_without_content(payload):
    """复制一帧并去掉 delta.content（保留 tool_calls/reasoning/收尾信息）。"""
    out = dict(payload)
    choices = []
    for ch in payload.get("choices") or []:
        if not isinstance(ch, dict):
            choices.append(ch)
            continue
        ch2 = dict(ch)
        delta = ch2.get("delta")
        if isinstance(delta, dict) and "content" in delta:
            d2 = dict(delta)
            d2.pop("content", None)
            ch2["delta"] = d2
        choices.append(ch2)
    out["choices"] = choices
    return out


def _sse_normalize_tool_call_indices(frames):
    states = {}
    for raw in frames:
        text = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else raw
        data = strip_data_prefix(text)
        try:
            payload = json.loads(data) if data and data != "[DONE]" else None
        except (TypeError, ValueError):
            payload = None
        if not isinstance(payload, dict) or not isinstance(payload.get("choices"), list):
            yield raw
            continue
        changed = False
        for choice_position, choice in enumerate(payload["choices"]):
            if not isinstance(choice, dict):
                continue
            delta = choice.get("delta")
            calls = delta.get("tool_calls") if isinstance(delta, dict) else None
            if not isinstance(calls, list):
                continue
            choice_index = choice.get("index")
            if not isinstance(choice_index, int) or isinstance(choice_index, bool):
                choice_index = choice_position
            state = states.setdefault(choice_index, {"ids": {}, "active": {}, "slots": {}})
            for call_position, call in enumerate(calls):
                if not isinstance(call, dict):
                    continue
                wire_index = call.get("index")
                if not isinstance(wire_index, int) or isinstance(wire_index, bool) or wire_index < 0:
                    wire_index = call_position
                call_id = call.get("id")
                call_id = call_id if isinstance(call_id, str) and call_id.strip() else ""
                fn = call.get("function")
                call_name = fn.get("name") if isinstance(fn, dict) else ""
                call_name = call_name.strip() if isinstance(call_name, str) and call_name.strip() else ""
                slot = state["ids"].get(call_id) if call_id else None
                if slot is None:
                    slot = state["active"].get(wire_index)
                    if slot is not None and call_id and slot["id"] and slot["id"] != call_id:
                        slot = None
                    elif slot is not None and not call_id and call_name and slot.get("named"):
                        slot = None
                if slot is None:
                    normalized_index = wire_index
                    if normalized_index in state["slots"]:
                        normalized_index = max(state["slots"], default=-1) + 1
                    slot = {"index": normalized_index, "id": call_id, "named": bool(call_name)}
                    state["slots"][normalized_index] = slot
                if call_id:
                    slot["id"] = call_id
                    state["ids"][call_id] = slot
                if call_name:
                    slot["named"] = True
                state["active"][wire_index] = slot
                if call.get("index") != slot["index"] or isinstance(call.get("index"), bool):
                    call["index"] = slot["index"]
                    changed = True
        if changed:
            yield ("data: " + json.dumps(payload, ensure_ascii=False) + "\n\n").encode("utf-8")
        else:
            yield raw


def _sse_fill_tool_call_ids(frames):
    """流式出口保证：tool_call 增量的 id 必须非空（issue #47）。

    上游偶尔给出**缺 id**（甚至缺 function）的增量帧，网关此前原样透传；
    下游客户端会把 id="" 落盘，而它的会话加载器要求非空字符串 —— 一条空 id
    （校验发生在「从 seq 0 顺序回放整份会话」的状态机里，不是跳过坏行）
    就让整份会话报废。三层客户端都把 "" 一路放行，**只有网关出口能拦**。

    规则：
      - 上游给了 id -> 原样保留（不改写、不重新造号），并让同 index 的后续
        分帧沿用同一个 id（下游靠 id 把 tool_call 与 tool_result 配对）；
      - 缺 id -> 补 _new_id("call_")，**按 index 记忆**（分帧到达时换号会断链）；
      - 非 tool_call 帧（[DONE] / 纯正文 / 非 JSON）**字节级原样透传**。
    放在出口而不是各产出点：流式侧有多个来源（上游原生增量 / #8 泄漏回读 /
    DSML 回放），逐个补必然漏，这是唯一合流点。
    """
    ids = {}          # key -> 已分配的 id
    named = set()     # 该 key 是否已经「用掉」过一次 function.name（新调用的起点）

    def _key_for(tc, pos, n_calls):
        """tool_call 的**稳定**记忆键（issue #47 补充）。

        1) 有 int index -> 用它（协议正解）；
        2) 缺 index -> 用**帧内位置**：多调用同帧各得不同键（并行不再撞号），
           单调用恒为 0（与 index=0 归一到同一键，避免 None/0 两套记忆）；
        3) index 是不可哈希/畸形值（list/dict/str）-> 同样按位置，
           **绝不让它进 dict key**（否则 TypeError 会一路冒到 socket）。
        """
        idx = tc.get("index")
        if isinstance(idx, int) and not isinstance(idx, bool):
            return ("i", idx)
        return ("i", pos if n_calls > 1 else 0)

    for raw in frames:
        text = (raw.decode("utf-8", "replace")
                if isinstance(raw, bytes) else raw)
        data = strip_data_prefix(text)
        if not data or data == "[DONE]":
            yield raw
            continue
        try:
            payload = json.loads(data)
        except Exception:
            yield raw
            continue
        choices = payload.get("choices") if isinstance(payload, dict) else None
        if not isinstance(choices, list):
            yield raw
            continue
        touched = False
        try:
            for ch in choices:
                if not isinstance(ch, dict):
                    continue
                delta = ch.get("delta")
                if not isinstance(delta, dict):
                    continue
                calls = delta.get("tool_calls")
                if not isinstance(calls, list):
                    continue
                for pos, tc in enumerate(calls):
                    if not isinstance(tc, dict):
                        continue
                    key = _key_for(tc, pos, len(calls))
                    cur = tc.get("id")
                    fn = tc.get("function")
                    name = str((fn or {}).get("name") or "").strip() \
                        if isinstance(fn, dict) else ""
                    if isinstance(cur, str) and cur.strip():
                        # 上游给了 id：原样保留；**覆盖式**记忆让后到的真 id
                        # 收敛（旧实现 setdefault 会让后续帧回落到旧补值）。
                        ids[key] = cur
                        if name:
                            named.add(key)
                        continue
                    # 同一 key 第二次带 name = 无 index 场景下的**另一个**调用
                    # （串行两次调用都落在位置 0），必须换号，否则配对断裂。
                    if name and key in named:
                        ids[key] = _new_id("call_")
                    new_id = ids.get(key) or _new_id("call_")
                    ids[key] = new_id
                    if name:
                        named.add(key)
                    tc["id"] = new_id
                    touched = True
        except Exception:
            # 兜底：任何意外都不得让异常冒到 socket（fail-open，与其余分支一致）
            yield raw
            continue
        if touched:
            yield ("data: " + json.dumps(payload, ensure_ascii=False)
                   + "\n\n").encode("utf-8")
        else:
            yield raw


def _recover_leaked_tool_calls_inner(frames, allowed_names=None):
    """流式回读（issue #8）：把模型逐块吐出的「marker + JSON 数组」正文恢复
    成结构化 tool_calls 增量帧；其余内容原样透传（fail-open）。

    与 parse_leaked_tool_calls 同一套严格守卫，另加：
      - 只有当已输出的正文仍是该块的「前缀/候选」时才暂存（期间不发正文）；
      - 候选被证伪（出现别的字 / JSON 非法）→ 立刻把暂存整段补发为正文；
      - 收尾帧暂存到流末，识别成功时改写 finish_reason=tool_calls；
      - 上游中断时暂存直接丢弃（正文未发，交给上游重试/错误帧处理）。
    """
    hold = None          # 正在暂存的候选正文（None = 未暂存）
    hold_frames = 0      # 连续未增长帧数（空转保护，issue #16/#36 后续）
    finished = None      # 暂存的收尾帧：(payload, 原 finish_reason)
    tail_usage = []      # hold 期间到达的 usage 垫底帧（流末补发）
    recovered = False
    meta = {"id": None, "model": None, "created": None}

    for raw in frames:
        text = (raw.decode("utf-8", "replace")
                if isinstance(raw, bytes) else raw)
        data = strip_data_prefix(text)
        payload = None
        if data and data != "[DONE]":
            try:
                payload = json.loads(data)
            except Exception:
                payload = None
        if not isinstance(payload, dict):
            yield raw
            continue
        if payload.get("id"):
            meta["id"] = payload["id"]
        if payload.get("model"):
            meta["model"] = payload["model"]
        if payload.get("created"):
            meta["created"] = payload["created"]
        choices = payload.get("choices") or []
        choice = (choices[0] if choices and isinstance(choices[0], dict)
                  else {})
        delta = choice.get("delta") or {}
        piece_raw = delta.get("content")
        piece = piece_raw if isinstance(piece_raw, str) else ""
        fin = choice.get("finish_reason")
        if piece_raw is not None and not isinstance(piece_raw, str):
            # 非字符串 content（罕见）：不参与暂存判断，原样透传
            if hold is not None:
                yield _content_chunk(meta, hold)   # 随后 yield raw 已携带增量
                hold = None
                hold_frames = 0
            yield raw
            continue
        if hold is not None:
            if not choices and isinstance(payload.get("usage"), dict):
                # 回读暂存期间到达的 usage 垫底帧：没有正文增量、不影响候选
                # 判定，此前会掉进下面的 continue 被静默吞掉 —— 触发回读的
                # 轮次调用方整轮收不到 usage（只剩客户端自估的输入 tokens）。
                # 缓存到流末、跟在收尾帧之后发（保持 usage 垫底的标准顺序）。
                tail_usage.append(payload)
                continue
            hold += piece
            # issue #36 后续：帧上限只防**空转**（连续空帧不增长），有增长的
            # 合法回声块（每帧 1 字符也会推进长度）交给 32KB 字符上限兜底——
            # 否则 201 字符的合法块在 1 字符/帧下会在 200 帧处被误伤 fail-open。
            if piece:
                hold_frames = 0
            else:
                hold_frames += 1
            # issue #36：尾部 DSML 闭合标签是上游协议残片，剥掉再判候选；
            # 只有剥掉后仍是候选时才采纳（讨论 DSML 的普通散文不被误伤）。
            _stripped = _strip_dsml_close_tail(hold)
            if _stripped != hold and _still_leak_candidate(_stripped):
                hold = _stripped
            if _echo_hold_candidate(hold):
                # issue #16 兜底：超限即 fail-open 放行（内存 + 首字延迟）。
                if len(hold) > _facade_attr("_HOLD_MAX_CHARS", _HOLD_MAX_CHARS) \
                        or hold_frames > _facade_attr("_HOLD_MAX_FRAMES", _HOLD_MAX_FRAMES):
                    # issue #112：超限放行前先补一次 #72 判定 —— marker-only 的
                    # 空壳块走到这里会被当正文发出去，绕过流末的 fail-closed
                    # （实测日志：released oversized leak hold (21 chars /
                    # 201 frames) — fail-open）。
                    if allowed_names and _marker_only_echo(hold):
                        raise EmptyToolEcho(len(hold), "marker_only_released")
                    log("released oversized leak hold (%d chars / %d frames) "
                        "— fail-open" % (len(hold), hold_frames),
                        level="WARN", tag="chat")
                    yield _content_chunk(meta, hold, None if fin else delta)
                    hold = None
                    hold_frames = 0
                    if fin:
                        finished = (_frame_without_content(payload), fin)
                    continue
                if fin:
                    # 该帧 content 已进入 hold（可能被吞或稍后补发），收尾帧必须
                    # 去掉 content，否则同一段内容会被发两次（issue #16）。
                    finished = (_frame_without_content(payload), fin)
                elif (delta.get("tool_calls")
                      or delta.get("reasoning_content")
                      or delta.get("role")):
                    other = _frame_without_content(payload)
                    yield ("data: "
                           + json.dumps(other, ensure_ascii=False)
                           + "\n\n").encode("utf-8")
                continue
            # issue #37 fail-closed：块虽已「证伪」（后续还有别的字/围栏/DSML
            # 标签），但内容足以认定是**协议回声 + 内层参数非法**时，绝不能
            # 当正文补发——直接升级为协议错误（提前判定，不等流末）。
            if _echo_with_bad_args(hold, allowed_names):
                raise InvalidToolArguments()
            # issue #60 follow-up：散文 + marker 落在同一个大块时，hold 以散文开头
            # 会直接证伪——整块（含协议正文）被当正文补发。这里先把散文前缀放行，
            # 只保留 marker 起的部分继续判候选。
            _last_m = None
            for _mm in _LEAK_MARKER_RE.finditer(hold or ""):
                _last_m = _mm
            if _last_m is not None and _last_m.start() > 0:
                _tail60 = hold[_last_m.start():]
                if _still_leak_candidate(_tail60):
                    _prose60 = hold[:_last_m.start()]
                    if _prose60.strip():
                        yield _content_chunk(meta, _prose60, None if fin else delta)
                    hold = _tail60
                    if fin:
                        finished = (_frame_without_content(payload), fin)
                    continue
            # issue #49 方向 C：候选被证伪 -> 整段当正文补发，这里同样留痕
            # （形态3「marker + <terminal></terminal> 空壳」就走这条：没有 JSON
            # 可恢复，但必须让发生率可见，而不是静默失真）。
            _log_unrecovered_leak(hold, "stream-falsified")
            if _leak_garbage_only(hold):
                # issue #49 形态3：只有标记 + 空壳标签，补发出去只会污染客户端正文
                log("dropped bare tool-protocol residue (%d chars) — issue #49 form3"
                    % len(hold), level="WARN", tag="chat")
            elif (allowed_names
                    and _leak_residue_present(hold)
                    and not parse_dsml_tool_calls(hold)[0]
                    and not _echo_names_all_undeclared(hold, allowed_names)):
                # issue #120 后续：可被 DSML 解析器还原的残片要留给下游
                # _sse_recover_dsml（它才是 DSML 回读者），这里只拦真正还原不了的。
                # 注意：这条分支是**流中途**判定，绝不能把 `_dsml_residue_present`
                # 也算进来 —— 分块投递时 hold 可能只是 DSML 调用的前半截
                # （_test_issue50_51_52 的 B 形态 n=8 就是这样），中途判死会把
                # 本来能恢复的整轮打断；DSML 残片的 fail-closed 留给流末分支。
                log("unrecovered leak residue in tools session (%d chars) — "
                    "failing the turn closed (issue #49)" % len(hold),
                    level="WARN", tag="chat")
                raise EmptyToolEcho(len(hold), "unrecovered_falsified")
            else:
                # 证伪：暂存整段补发为普通正文
                yield _content_chunk(meta, hold, None if fin else delta)
            hold = None
            hold_frames = 0
            if fin:
                    # 该帧 content 已进入 hold（可能被吞或稍后补发），收尾帧必须
                    # 去掉 content，否则同一段内容会被发两次（issue #16）。
                finished = (_frame_without_content(payload), fin)
            continue
        if fin and not piece:
            finished = (payload, fin)
            continue
        if piece:
            # issue #16-B1：散文与 marker 落在同一帧时，_leak_prefix_hold
            # 对整帧判 False（它要求 lstrip 后以标记开头）-> 整帧透传 -> 泄漏。
            # 这里先按标记切分：标记之前的散文**立即发出**（不拖首字延迟），
            # 标记及其后进既有 hold 流程；帧尾的真前缀也在这里被暂留。
            _emit16, _hold16 = _find_marker_split(piece)
            if _hold16:
                if _emit16:
                    yield _content_chunk(meta, _emit16, None if fin else delta)
                hold = _hold16
                hold_frames = 1
                if fin:
                    # 该帧 content 已进入 hold（可能被吞或稍后补发），收尾帧必须
                    # 去掉 content，否则同一段内容会被发两次（issue #16）。
                    finished = (_frame_without_content(payload), fin)
                continue
            if _leak_prefix_hold(piece) or _tool_echo_prefix_hold(piece):
                hold = piece
                hold_frames = 1
                if fin:
                    # 该帧 content 已进入 hold（可能被吞或稍后补发），收尾帧必须
                    # 去掉 content，否则同一段内容会被发两次（issue #16）。
                    finished = (_frame_without_content(payload), fin)
                continue
            # issue #124：同帧里可能还有 tool_calls 起点（带 name）——
            # 只发 content 会把起点整帧吞掉，下游 index 永远缺 name。
            yield _content_chunk(meta, piece, delta, fin)
            continue
        if (finished is not None and hold is None and not choices
                and isinstance(payload.get("usage"), dict)):
            # 上游流尾顺序是 [finish] -> [usage]（OpenAI 标准也是 usage 垫底）。
            # 收尾帧被扣到这里说明回读判定早已结束（hold 为空、不可能再改写
            # finish_reason），继续扣它只会把 usage 顶到 finish 前面 —— 按
            # 「末帧 usage」解析的客户端（OpenAI Chat 格式）就此读不到
            # 输出/缓存 tokens。这里先放行收尾帧再透传 usage，恢复标准顺序。
            _fp, _ffin = finished
            finished = None
            yield ("data: " + json.dumps(_fp, ensure_ascii=False)
                   + "\n\n").encode("utf-8")
        yield raw

    if hold is not None:
        calls, clean = parse_leaked_tool_calls(hold, allowed_names)
        if not calls and TOOL_CALL_OPEN in (hold or "").lower():
            # issue #137：伪 XML 形态（`[marker] <tool_call>Name {json}</tool_call>`）
            calls, clean = parse_tool_call_tags(hold, allowed_names)
            if calls:
                _rs = _recovery_stats()
                _rs["tool_tag"] = _rs.get("tool_tag", 0) + 1
        if calls:
            recovered = True
            _rs = _recovery_stats()
            _rs["leak"] = _rs.get("leak", 0) + 1
            for i, call in enumerate(calls):
                yield _leak_chunk_frame(meta, {"tool_calls": [{
                    "index": i,
                    "id": call.get("id"),
                    "type": call.get("type") or "function",
                    "function": call.get("function") or {},
                }]})
            if clean and _residue_text_only(clean):
                # issue #120 后续：同上（marker 回声回读成功后的剩余文本）
                log("dropped residue in post-recovery text (%d chars) — issue #49"
                    % len(clean), level="WARN", tag="chat")
            elif clean:
                yield _leak_chunk_frame(meta, {"content": clean})
        elif _echo_with_bad_args(hold, allowed_names):
            # issue #37（fail-closed）**必须先于 #9/#11 判定**：坏参数块的外层
            # 数组是**完整合法**的，只是后面跟着 DSML/围栏残片——这会让
            # _leaked_partial_droppable 误判成"截断回声"并静默吞掉（正常 stop），
            # 既不是失败语义也不是恢复。判定互斥：真截断的数组 parse 不过，
            # 走不到这里（仍由 #9 吞掉）。
            # issue #37（fail-closed）：能确定是工具协议回声（marker + 合法外层
            # 数组 + 已声明工具名），只是内层 arguments 坏了——不泄漏协议、不
            # 伪造可执行调用，也**不以普通 stop 结束**，改为协议级失败。
            log("tool-call echo has invalid JSON arguments (%d chars) — "
                "failing the turn closed (issue #37)" % len(hold),
                level="WARN", tag="chat")
            raise InvalidToolArguments()
        elif _leaked_partial_droppable(hold, allowed_names):
            # issue #72：**不要把「残缺工具回声」当成功结束**。此前吞掉后按
            # stop 收尾，coding agent 会认为任务做完了（静默中断，比报错更难查）。
            # 客户端声明了 tools 且本轮没有一个可用调用 -> fail-closed，让客户端重试。
            _kind = "marker_only" if _marker_only_echo(hold) else "partial_array"
            log("dropped truncated leaked tool-call echo (%d chars, %s, "
                "tools_declared=%d) — failing the turn closed (issue #72)"
                % (len(hold), _kind, len(allowed_names)),
                level="WARN", tag="chat")
            raise EmptyToolEcho(len(hold), _kind)
        elif _tool_echo_droppable(hold, allowed_names):
            # issue #11：模型把 [工具结果...] 回声块当正文吐出（自造闭标记或
            # 未闭合的截断块）——吞掉，不还原（需 tool_call_id 配对）。
            log("dropped leaked tool-result echo (%d chars) — issue #11"
                % len(hold), level="WARN", tag="chat")
        elif _marker_only_echo(hold):
            # 只有标记、没有任何内容：无论如何都不该透传给终端用户
            # （未声明 tools 时无法确认是回声，但「一个孤零零的标记」没有信息量）。
            log("dropped bare tool-call marker (%d chars) — issue #72" % len(hold),
                level="WARN", tag="chat")
        else:
            # issue #49 方向 C：认不出但**看起来就是协议回声**的，必须留痕。
            _log_unrecovered_leak(hold, "stream")
            if _leak_garbage_only(hold):
                log("dropped bare tool-protocol residue (%d chars) — issue #49 form3"
                    % len(hold), level="WARN", tag="chat")
            elif (allowed_names
                    and (_leak_residue_present(hold) or _dsml_residue_present(hold))
                    and not parse_dsml_tool_calls(hold)[0]
                    and not _echo_names_all_undeclared(hold, allowed_names)):
                log("unrecovered leak residue in tools session (%d chars) — "
                    "failing the turn closed (issue #49)" % len(hold),
                    level="WARN", tag="chat")
                raise EmptyToolEcho(len(hold), "unrecovered_leak")
            else:
                yield _content_chunk(meta, hold)   # 流末补发：不再重复增量
    if finished is not None:
        payload, fin = finished
        if recovered:
            payload = json.loads(json.dumps(payload))
            for ch in payload.get("choices") or []:
                if isinstance(ch, dict) and ch.get("finish_reason"):
                    ch["finish_reason"] = "tool_calls"
        yield ("data: " + json.dumps(payload, ensure_ascii=False)
               + "\n\n").encode("utf-8")
    elif recovered:
        yield _leak_chunk_frame(meta, {}, "tool_calls")
    for _up in tail_usage:
        yield ("data: " + json.dumps(_up, ensure_ascii=False)
               + "\n\n").encode("utf-8")


def _dsml_tail_hold(text):
    """返回「疑似 DSML 标签开头」的尾巴（跨帧暂留用，issue #51）。"""
    t = text or ""
    i = t.rfind("<")
    if i < 0 or len(t) - i > 24:
        return ""
    tail = t[i:]
    if ">" in tail:               # 已经是完整标签：不算前缀，别暂留
        return ""
    norm = tail.replace(chr(0xFF5C), "|").upper()
    body = norm[1:]
    if body.startswith("/"):          # 闭标签 </... 也要暂留
        body = body[1:]
    if not body:
        return tail                   # "<" / "</"
    if not body.startswith("|"):
        return ""
    rest = body[1:]
    if not rest:
        return tail
    if "DSML".startswith(rest) or rest.startswith("DSML"):
        return tail
    return ""


def _chunk_with_content(payload, content):
    """Copy only the modified first-choice/delta path; retain other metadata."""
    out = dict(payload)
    choices = list(payload.get("choices") or [])
    first = dict(choices[0])
    delta = dict(first.get("delta") or {})
    delta["content"] = content
    first["delta"] = delta
    choices[0] = first
    out["choices"] = choices
    return out


def _sse_recover_dsml(frames, allowed_names=None):
    """把流式正文里的 DeepSeek DSML 工具调用还原成结构化 tool_calls（issue #51）。

    chat / Anthropic 两条流式路径此前**完全没有** DSML 回读（只有 Responses 有），
    模型直接吐原生 DSML 时整段协议漏成正文。
    策略：平时只暂留「像标签开头」的几个字符；一旦正文出现 DSML 就转入缓冲
    直到流末统一解析——解析出调用则补发散文 + tool_calls + finish=tool_calls；
    解析不出则原样补发（fail-open）并记 WARN。非 DSML 流逐字节不变。
    """
    buf = ""
    tail = ""
    finish = None
    tail_usage = []      # DSML 缓冲期间到达的 usage 垫底帧（流末补发）
    meta = {"id": None, "model": None, "created": None}
    recovered = False

    for raw in frames:
        text = (raw.decode("utf-8", "replace")
                if isinstance(raw, bytes) else raw)
        data = strip_data_prefix(text)
        if not data or data == "[DONE]":
            continue
        try:
            payload = json.loads(data)
        except Exception:
            yield raw
            continue
        choices = payload.get("choices") if isinstance(payload, dict) else None
        if not isinstance(choices, list) or not choices:
            if (isinstance(payload, dict)
                    and isinstance(payload.get("usage"), dict)):
                if buf or tail:
                    # DSML 缓冲期间到达的 usage 垫底帧：流末可能还要改写
                    # finish_reason，缓存到收尾帧之后补发（不吞、不抢序）。
                    tail_usage.append(payload)
                    continue
                if finish is not None:
                    # usage 垫底帧到达且无缓冲可改写 finish_reason：先放行
                    # 被扣的收尾帧再透传 usage，保持 [finish] -> [usage] ->
                    # [DONE] 标准顺序（同 _recover_leaked_tool_calls_inner）。
                    _fp, _ffin = finish
                    finish = None
                    yield ("data: " + json.dumps(_fp, ensure_ascii=False)
                           + "\n\n").encode("utf-8")
            yield raw
            continue
        if not meta["id"] and payload.get("id"):
            meta["id"] = payload.get("id")
        if not meta["model"] and payload.get("model"):
            meta["model"] = payload.get("model")
        if not meta["created"] and payload.get("created"):
            meta["created"] = payload.get("created")
        ch = choices[0] if isinstance(choices[0], dict) else {}
        delta = ch.get("delta") or {}
        piece = delta.get("content")
        fin = ch.get("finish_reason")
        if not isinstance(piece, str) or not piece:
            if fin:
                finish = (payload, fin)
            else:
                yield raw
            continue
        piece = tail + piece
        tail = ""
        if not buf:
            hold = _dsml_tail_hold(piece)
            body = piece[:len(piece) - len(hold)] if hold else piece
            if "DSML" in body:
                extra_frame = _strip_content_and_finish(payload)
                if extra_frame is not None:
                    yield ("data: " + json.dumps(extra_frame, ensure_ascii=False)
                           + "\n\n").encode("utf-8")
                if fin:
                    finish = (_strip_content_for_finish(payload), fin)
                buf = body
                tail = hold
                continue
            if body:
                payload2 = _chunk_with_content(payload, body)
                if hold and fin:
                    payload2["choices"][0]["finish_reason"] = None
                    finish = (_strip_content_for_finish(payload), fin)
                yield ("data: " + json.dumps(payload2, ensure_ascii=False)
                       + "\n\n").encode("utf-8")
            else:
                extra_frame = _strip_content_and_finish(payload)
                if extra_frame is not None:
                    yield ("data: " + json.dumps(extra_frame, ensure_ascii=False)
                           + "\n\n").encode("utf-8")
                if fin:
                    finish = (_strip_content_for_finish(payload), fin)
            tail = hold
            continue
        extra_frame = _strip_content_and_finish(payload)
        if extra_frame is not None:
            yield ("data: " + json.dumps(extra_frame, ensure_ascii=False)
                   + "\n\n").encode("utf-8")
        if fin:
            finish = (_strip_content_for_finish(payload), fin)
        buf += piece

    if buf:
        calls, clean = parse_dsml_tool_calls(buf)
        if not calls:
            # issue #51：闭标签 + 数组 / marker + 杂字 + 数组 也走同一条恢复链
            _lc, _lclean = parse_leaked_tool_calls(buf, allowed_names)
            if _lc:
                calls = [{"id": c.get("id"), "name": (c.get("function") or {}).get("name"),
                          "arguments": (c.get("function") or {}).get("arguments")}
                         for c in _lc]
                clean = _lclean
        if calls:
            recovered = True
            _rs = _recovery_stats()
            _rs["dsml"] = _rs.get("dsml", 0) + 1
            if clean and _residue_text_only(clean):
                # issue #120 后续：调用已恢复，但剥离后的剩余文本仍带协议残片
                # （嵌套/重复块导致剥离不干净）—— 丢掉残片，别再喂给客户端。
                log("dropped residue in post-recovery text (%d chars) — issue #49"
                    % len(clean), level="WARN", tag="chat")
            elif clean:
                yield _leak_chunk_frame(meta, {"content": clean})
            for i, call in enumerate(calls):
                yield _leak_chunk_frame(meta, {"tool_calls": [{
                    "index": i,
                    "id": call.get("id") or _new_id("call_"),
                    "type": "function",
                    "function": {"name": call.get("name") or "",
                                 "arguments": call.get("arguments") or "{}"},
                }]})
        else:
            _log_unrecovered_leak(buf, "dsml-stream")
            if _leak_garbage_only(buf):
                log("dropped bare tool-protocol residue (%d chars) — issue #49 form3"
                    % len(buf), level="WARN", tag="chat")
            elif (allowed_names
                    and (_leak_residue_present(buf) or _dsml_residue_present(buf))
                    and not _echo_names_all_undeclared(buf, allowed_names)):
                log("unrecovered DSML leak residue in tools session (%d chars) "
                    "— failing the turn closed (issue #49)" % len(buf),
                    level="WARN", tag="chat")
                raise EmptyToolEcho(len(buf), "unrecovered_dsml")
            else:
                yield _leak_chunk_frame(meta, {"content": buf})
    if tail:
        if _residue_text_only(tail):
            # issue #120 后续（Ultimate 审计 5232 行）：tail 是流末 holdback 的
            # 尾巴，原先无条件当正文补发 —— 截在 `<|DSML|inv` 中间、或第二个
            # DSML 块的开头都会从这条漏出去。含残片就丢。
            log("dropped residue tail (%d chars) — issue #49" % len(tail),
                level="WARN", tag="chat")
        else:
            yield _leak_chunk_frame(meta, {"content": tail})
    if finish is not None:
        payload, fin = finish
        if recovered:
            payload = json.loads(json.dumps(payload))
            for ch2 in payload.get("choices") or []:
                if isinstance(ch2, dict) and ch2.get("finish_reason"):
                    ch2["finish_reason"] = "tool_calls"
        yield ("data: " + json.dumps(payload, ensure_ascii=False)
               + "\n\n").encode("utf-8")
    elif recovered:
        yield _leak_chunk_frame(meta, {}, "tool_calls")
    for _up in tail_usage:
        yield ("data: " + json.dumps(_up, ensure_ascii=False)
               + "\n\n").encode("utf-8")


def _sse_guard_truncated_tool_args(frames):
    """Validate accumulated native arguments before forwarding terminal success.

    Content/reasoning deltas are never interchanged; completed JSON calls retain
    streaming latency. An explicit finish does not make malformed JSON valid.
    """
    calls = {}
    def validate():
        for slot in calls.values():
            args = "".join(slot["args"]).strip()
            if not args:
                continue  # No-argument tools are valid; existing adapters use {}.
            try:
                json.loads(args)
            except (TypeError, ValueError):
                raise EmptyToolEcho(len(args), "truncated_arguments")
    for raw in frames:
        terminal = False
        try:
            text = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else raw
            data = strip_data_prefix(text)
            if data == "[DONE]":
                terminal = True
            elif data:
                payload = json.loads(data)
                for choice in payload.get("choices") or []:
                    if not isinstance(choice, dict):
                        continue
                    terminal = terminal or bool(choice.get("finish_reason"))
                    for tc in ((choice.get("delta") or {}).get("tool_calls") or []):
                        if not isinstance(tc, dict):
                            continue
                        key = (choice.get("index", 0), tc.get("index", 0))
                        slot = calls.setdefault(key, {"args": []})
                        args = (tc.get("function") or {}).get("arguments")
                        if isinstance(args, str):
                            slot["args"].append(args)
        except (ValueError, TypeError, AttributeError):
            pass
        if terminal:
            validate()
        yield raw
    validate()


def _finish_only_frame(payload, finish_reason):
    """复制一帧、清空 delta、只改 finish_reason（issue #124 降级用）。"""
    out = dict(payload or {})
    choices = []
    for ch in (payload or {}).get("choices") or []:
        if isinstance(ch, dict):
            ch2 = dict(ch)
            ch2["delta"] = {}
            ch2["finish_reason"] = finish_reason
            choices.append(ch2)
        else:
            choices.append(ch)
    if not choices:
        choices = [{"index": 0, "delta": {}, "finish_reason": finish_reason}]
    out["choices"] = choices
    return ("data: " + json.dumps(out, ensure_ascii=False) + "\n\n").encode("utf-8")


def _sse_guard_nameless_tool_calls(frames):
    """issue #124：没拿到 name 的 tool_call 起点不许直接发给下游。

    上游（或回读路径）可能先给「index + arguments」、name 稍后才到，甚至永不到。
    OpenAI 流式语义里一个 index 的首帧必须同时带 id 与 name；ai-sdk 这类客户端
    会把它挂进 pendingTools，收尾仍不完整就抛
    "OpenAI Chat tool call delta is missing id or name"，整轮作废。

    与 Anthropic 侧的 #116 同构：
      · name 未到 -> 扣住 arguments，不发这一条；
      · name 到 -> 立刻发「id + name + 攒下的 arguments」一次；
      · 流结束仍无名 -> 明确协议失败，绝不降级为正常 stop。
    """
    pending = {}
    wire_to_idx = {}
    id_to_idx = {}

    for raw in frames:
        text = (raw.decode("utf-8", "replace")
                if isinstance(raw, bytes) else raw)
        data = strip_data_prefix(text)
        payload = None
        if data and data != "[DONE]":
            try:
                payload = json.loads(data)
            except Exception:
                payload = None
        if not isinstance(payload, dict):
            yield raw
            continue
        choices = payload.get("choices") or []
        choice = choices[0] if choices and isinstance(choices[0], dict) else {}
        delta = choice.get("delta") if isinstance(choice.get("delta"), dict) else {}
        fin = choice.get("finish_reason")
        tcs = delta.get("tool_calls")
        if not isinstance(tcs, list) or not tcs:
            if fin and any(not s["opened"] for s in pending.values()):
                raise EmptyToolEcho(0, "missing_tool_name")
            else:
                yield raw
            continue

        forwarded = []
        for tc in tcs:
            if not isinstance(tc, dict):
                continue
            wire_idx = tc.get("index")
            wire_idx = wire_idx if isinstance(wire_idx, int) and not isinstance(wire_idx, bool) else 0
            fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
            name = str(fn.get("name") or "")
            args = fn.get("arguments") or ""
            tc_id = str(tc.get("id") or "").strip()
            if tc_id and tc_id in id_to_idx:
                idx = id_to_idx[tc_id]
                slot = pending[idx]
            else:
                idx = wire_to_idx.get(wire_idx, wire_idx)
                slot = pending.get(idx)
                if slot is not None and slot["opened"] and (
                    (tc_id and slot["id"] and tc_id != slot["id"])
                    or (not tc_id and name)
                ):
                    idx = max(pending, default=-1) + 1
                    slot = None
            if slot is None:
                slot = pending.setdefault(idx, {"id": "", "type": tc.get("type"),
                                                "name": "", "args": [], "opened": False})
            wire_to_idx[wire_idx] = idx
            if tc_id:
                slot["id"] = tc_id
                id_to_idx[tc_id] = idx
            if name:
                slot["name"] = name
            if not slot["name"]:
                slot["args"].append(args)        # 扣住，等 name
                continue
            if not slot["opened"]:
                slot["opened"] = True
                if not slot["id"]:
                    slot["id"] = _new_id("call_")
                id_to_idx[slot["id"]] = idx
                forwarded.append({
                    "index": idx,
                    "id": slot["id"],
                    "type": slot["type"] or "function",
                    "function": {"name": slot["name"],
                                 "arguments": "".join(slot["args"]) + args},
                })
                slot["args"] = []
            else:
                forwarded.append({
                    "index": idx,
                    "id": slot["id"] or "",
                    "type": slot["type"] or "function",
                    "function": {"arguments": args},
                })

        if fin and any(not slot["opened"] for slot in pending.values()):
            raise EmptyToolEcho(0, "missing_tool_name")
        body = {k: v for k, v in delta.items() if k != "tool_calls"}
        if forwarded:
            body["tool_calls"] = forwarded
            frame = dict(payload)
            frame["choices"] = [{"index": choice.get("index", 0) or 0,
                                 "delta": body, "finish_reason": fin}]
            yield ("data: " + json.dumps(frame, ensure_ascii=False)
                   + "\n\n").encode("utf-8")
        elif body:
            # 这一帧还有正文/思考：只把无名 tool_calls 剥掉，其余照发
            frame = dict(payload)
            frame["choices"] = [{"index": choice.get("index", 0) or 0,
                                 "delta": body, "finish_reason": fin}]
            yield ("data: " + json.dumps(frame, ensure_ascii=False)
                   + "\n\n").encode("utf-8")
        elif fin and any(not s["opened"] for s in pending.values()):
            raise EmptyToolEcho(0, "missing_tool_name")

    dropped = [i for i, s in pending.items() if not s["opened"]]
    if dropped:
        _rs = _recovery_stats()
        _rs["nameless_drop"] = _rs.get("nameless_drop", 0) + 1
        log("dropped %d tool_call(s) without name at stream end - issue #124"
            % len(dropped), level="WARN", tag="chat")
        raise EmptyToolEcho(0, "missing_tool_name")



def _tool_tag_tail_hold(text):
    """返回「疑似 `<tool_call>` 开头但还没打完」的尾巴（跨帧暂留，issue #137）。"""
    t = text or ""
    i = t.rfind("<")
    if i < 0 or len(t) - i > len(TOOL_CALL_OPEN) + 8:
        return ""
    tail = t[i:]
    if ">" in tail:
        return ""                    # 标签已完整：交由正文缓冲判定
    if TOOL_CALL_OPEN.startswith(tail.lower()):
        return tail                  # "<" / "<tool_c" / "<tool_call" …
    return ""


def _strip_content_for_finish(payload):
    """Return a shallow copy of payload with delta cleared while keeping finish_reason."""
    out = dict(payload)
    choices = list(payload.get("choices") or [])
    if choices and isinstance(choices[0], dict):
        first = dict(choices[0])
        first["delta"] = {}
        choices[0] = first
        out["choices"] = choices
    return out


def _strip_content_and_finish(payload):
    """Return a copy of payload carrying only non-content delta fields (e.g. reasoning_content)."""
    out = dict(payload)
    choices = list(payload.get("choices") or [])
    if not choices or not isinstance(choices[0], dict):
        return None
    first = dict(choices[0])
    delta = {k: v for k, v in (first.get("delta") or {}).items() if k != "content"}
    if not delta:
        return None
    first["delta"] = delta
    first["finish_reason"] = None
    choices[0] = first
    out["choices"] = choices
    return out


def _sse_recover_tool_tags(frames, allowed_names=None):
    """把流式正文里的 `<tool_call> Name {json} </tool_call>` 还原为 tool_calls。

    issue #137：模型（尤其经自定义供应商中转的模型）会把工具调用写成伪 XML。
    这条链路此前只认结构化 tool_calls / DSML / 网关 marker+JSON 数组，
    `<tool_call>` 形态要么当正文漏给客户端，要么被判成「无法还原的协议残片」
    而 fail-closed —— 客户端看到的就是整轮静默中断。

    策略与 _sse_recover_dsml 一致：平时只暂留「像标签开头」的几个字符；一旦
    正文出现 `<tool_call` 就转入缓冲直到流末统一解析。解析出调用则补发散文 +
    tool_calls + finish=tool_calls；解析不出则原样补发（fail-open）。
    未声明 tools 的会话一律不缓冲（`<tool_call>` 只会是在讨论这个格式）。
    """
    if not allowed_names:
        for raw in frames:
            yield raw
        return
    buf = ""
    tail = ""
    finish = None
    tail_usage = []
    meta = {"id": None, "model": None, "created": None}
    recovered = False
    # 已放行的正文：块若落在未闭合的 ``` 里，那是文档示例（教程/提问里贴的
    # 格式），**不能**转成真实调用 —— 误报会真的执行命令。
    # 必须累计整段再算奇偶：围栏标记会跨帧拆开（"``" + "`"），逐帧计数会漏。
    emitted_text = []

    for raw in frames:
        text = (raw.decode("utf-8", "replace")
                if isinstance(raw, bytes) else raw)
        data = strip_data_prefix(text)
        if not data or data == "[DONE]":
            continue
        try:
            payload = json.loads(data)
        except Exception:
            yield raw
            continue
        choices = payload.get("choices") if isinstance(payload, dict) else None
        if not isinstance(choices, list) or not choices:
            if (isinstance(payload, dict)
                    and isinstance(payload.get("usage"), dict)):
                if buf or tail:
                    # 缓冲期间的 usage 垫底帧：缓存到收尾帧之后补发
                    tail_usage.append(payload)
                    continue
                if finish is not None:
                    _fp, _ffin = finish
                    finish = None
                    yield ("data: " + json.dumps(_fp, ensure_ascii=False)
                           + "\n\n").encode("utf-8")
            yield raw
            continue
        if not meta["id"] and payload.get("id"):
            meta["id"] = payload.get("id")
        if not meta["model"] and payload.get("model"):
            meta["model"] = payload.get("model")
        if not meta["created"] and payload.get("created"):
            meta["created"] = payload.get("created")
        ch = choices[0] if isinstance(choices[0], dict) else {}
        delta = ch.get("delta") or {}
        piece = delta.get("content")
        fin = ch.get("finish_reason")
        if not isinstance(piece, str) or not piece:
            if fin:
                finish = (payload, fin)
            else:
                yield raw
            continue
        piece = tail + piece
        tail = ""
        if not buf:
            hold = _tool_tag_tail_hold(piece)
            body = piece[:len(piece) - len(hold)] if hold else piece
            if TOOL_CALL_OPEN in body.lower():
                # 围栏判定必须发生在**进入缓冲之前**：正文已经走完的 ``` 若为
                # 奇数，说明这个标签落在未闭合的代码块里 = 文档示例（教程、提问
                # 里贴的格式），绝不能转成真实调用 —— 误报会真的执行命令。
                if ("".join(emitted_text) + body).count("```") % 2 == 1:
                    payload2 = _chunk_with_content(payload, body)
                    if hold and fin:
                        payload2["choices"][0]["finish_reason"] = None
                        finish = (_strip_content_for_finish(payload), fin)
                    emitted_text.append(body)
                    yield ("data: " + json.dumps(payload2, ensure_ascii=False)
                           + "\n\n").encode("utf-8")
                    tail = hold
                    continue
                extra_frame = _strip_content_and_finish(payload)
                if extra_frame is not None:
                    yield ("data: " + json.dumps(extra_frame, ensure_ascii=False)
                           + "\n\n").encode("utf-8")
                if fin:
                    finish = (_strip_content_for_finish(payload), fin)
                buf = body
                tail = hold
                continue
            if body:
                payload2 = _chunk_with_content(payload, body)
                if hold and fin:
                    payload2["choices"][0]["finish_reason"] = None
                    finish = (_strip_content_for_finish(payload), fin)
                emitted_text.append(body)
                yield ("data: " + json.dumps(payload2, ensure_ascii=False)
                       + "\n\n").encode("utf-8")
            else:
                extra_frame = _strip_content_and_finish(payload)
                if extra_frame is not None:
                    yield ("data: " + json.dumps(extra_frame, ensure_ascii=False)
                           + "\n\n").encode("utf-8")
                if fin:
                    finish = (_strip_content_for_finish(payload), fin)
            tail = hold
            continue
        extra_frame = _strip_content_and_finish(payload)
        if extra_frame is not None:
            yield ("data: " + json.dumps(extra_frame, ensure_ascii=False)
                   + "\n\n").encode("utf-8")
        if fin:
            finish = (_strip_content_for_finish(payload), fin)
        buf += piece

    if buf:
        calls, clean = parse_tool_call_tags(buf, allowed_names)
        if calls:
            recovered = True
            _rs = _recovery_stats()
            _rs["tool_tag"] = _rs.get("tool_tag", 0) + 1
            if clean and _residue_text_only(clean):
                log("dropped residue in post-recovery text (%d chars) — issue #49"
                    % len(clean), level="WARN", tag="chat")
            elif clean:
                yield _leak_chunk_frame(meta, {"content": clean})
            for i, call in enumerate(calls):
                yield _leak_chunk_frame(meta, {"tool_calls": [{
                    "index": i,
                    "id": call.get("id") or _new_id("call_"),
                    "type": "function",
                    "function": call.get("function") or {},
                }]})
        else:
            # fail-open：不是可执行的调用（讲解示例 / 参数坏了 / 名字没声明）
            yield _leak_chunk_frame(meta, {"content": buf})
    if tail:
        yield _leak_chunk_frame(meta, {"content": tail})
    if finish is not None:
        payload, fin = finish
        if recovered:
            payload = json.loads(json.dumps(payload))
            for ch2 in payload.get("choices") or []:
                if isinstance(ch2, dict) and ch2.get("finish_reason"):
                    ch2["finish_reason"] = "tool_calls"
        yield ("data: " + json.dumps(payload, ensure_ascii=False)
               + "\n\n").encode("utf-8")
    elif recovered:
        yield _leak_chunk_frame(meta, {}, "tool_calls")
    for _up in tail_usage:
        yield ("data: " + json.dumps(_up, ensure_ascii=False)
               + "\n\n").encode("utf-8")


# 模型偶发把工具调用写成正文（真实 Claude 会话）。这不是可执行
# 协议：不能猜测执行命令，也不能返回正常 stop 让客户端误判任务完成。
_NAMED_TOOL_ECHO_RE = re.compile(
    r"(?m)^[ \t]*\[([A-Za-z_][A-Za-z0-9_.:\-]*)[ \t]+工具调用\]\s*(?=[{\[])"
)


def _raise_unstructured_tool_echo(text, allowed_names):
    if not allowed_names:
        return
    for match in _NAMED_TOOL_ECHO_RE.finditer(_outside_fences(text)):
        if match.group(1) in allowed_names:
            log("unstructured named tool-call echo — failing the turn closed",
                level="WARN", tag="chat")
            raise EmptyToolEcho(len(text), "unstructured_tool_call")


def _sse_guard_unstructured_tool_echo(frames, allowed_names=None):
    """正文里的伪工具调用必须在发送成功收尾前报错；正文仍即时输出。"""
    if not allowed_names:
        yield from frames
        return
    content, deferred = [], []
    has_calls = False
    for raw in frames:
        finish = False
        try:
            text = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else raw
            payload = json.loads(strip_data_prefix(text))
            for choice in payload.get("choices") or []:
                delta = choice.get("delta") or {}
                piece = delta.get("content")
                if isinstance(piece, str):
                    content.append(piece)
                has_calls = has_calls or bool(delta.get("tool_calls"))
                finish = finish or bool(choice.get("finish_reason"))
        except (ValueError, TypeError, AttributeError):
            pass
        if finish or deferred:
            # 连同 usage / [DONE] 保持原顺序；失败时绝不先发成功的 finish。
            deferred.append(raw)
        else:
            yield raw
    if not has_calls:
        _raise_unstructured_tool_echo("".join(content), allowed_names)
    yield from deferred


def _sse_guard_empty_tool_turn(frames, allowed_names=None, audit=None):
    """No visible answer and no executable call is not successful completion.

    Only tool-enabled requests opt in to strict empty-turn rejection. When audit
    is provided, non-tool turns still observe structural output/reasoning/tool
    metadata (never raising EmptyToolEcho) for the Agent Debug View.
    """
    enforce = bool(allowed_names)
    if not enforce and not isinstance(audit, dict):
        yield from frames
        return
    visible, has_call, reasoning_chars, finish, seen = False, False, 0, None, False
    content_chars = 0
    content_prefix = ""
    tool_names = []
    tool_call_count = 0

    def validate():
        if isinstance(audit, dict):
            audit.update(output_content_chars=content_chars, output_reasoning_chars=reasoning_chars,
                         output_has_tool_call=bool(has_call), output_finish_reason=finish or "eof")
            if tool_call_count > 0:
                audit["tool_call_count"] = tool_call_count
            else:
                audit.pop("tool_call_count", None)
            if tool_names:
                audit["tool_names"] = list(tool_names)
            else:
                audit.pop("tool_names", None)
            if enforce:
                audit["output_code_without_tools"] = bool(not has_call and content_prefix.lstrip().startswith(chr(96)*3))
        if not enforce:
            return
        if seen and not visible and not has_call and finish not in ("length", "content_filter"):
            raise EmptyToolEcho(0, "reasoning_only" if reasoning_chars else "empty_tool_turn")
        if finish in ("tool_calls", "function_call") and not has_call:
            raise EmptyToolEcho(0, "missing_tool_call")

    for raw in frames:
        terminal = False
        try:
            text = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else raw
            data = strip_data_prefix(text)
            if data == "[DONE]":
                terminal = True
            elif data:
                payload = json.loads(data)
                for choice in payload.get("choices") or []:
                    seen = True
                    delta = choice.get("delta") or {}
                    content = delta.get("content")
                    if isinstance(content, str):
                        content_chars += len(content)
                        if len(content_prefix) < 80:
                            content_prefix = (content_prefix + content)[:80]
                    visible = visible or (isinstance(content, str) and bool(content.strip()))
                    if isinstance(content, list):
                        visible = visible or any(isinstance(v, dict) and bool(str(v.get("text") or "").strip()) for v in content)
                    reasoning = delta.get("reasoning_content")
                    if not isinstance(reasoning, str) or not reasoning:
                        reasoning = delta.get("reasoning")
                    if isinstance(reasoning, str):
                        reasoning_chars += len(reasoning)
                    for tc in delta.get("tool_calls") or []:
                        if isinstance(tc, dict):
                            nm = str((tc.get("function") or {}).get("name") or "").strip()[:64]
                            if nm:
                                has_call = True
                                tool_call_count += 1
                                if nm not in tool_names and len(tool_names) < 20:
                                    tool_names.append(nm)
                    fc_name = str((delta.get("function_call") or {}).get("name") or "").strip()[:64]
                    if fc_name:
                        has_call = True
                        tool_call_count += 1
                        if fc_name not in tool_names and len(tool_names) < 20:
                            tool_names.append(fc_name)
                    if choice.get("finish_reason"):
                        finish = choice["finish_reason"]
                        terminal = True
        except (ValueError, TypeError, AttributeError):
            pass
        if terminal:
            validate()
        yield raw
    validate()


def recover_leaked_tool_calls(frames, allowed_names=None, audit=None):
    """流式出口：回读（issue #8 / #51 / #137）+ **tool_call id 保证**（issue #47）
    + 截断参数守卫（issue #112）。

    保持同名：三条调用点（chat 主链路 / Anthropic / Responses）都不用改。
    各阶段都是生成器，顺序即数据流方向；用具名中间变量而非层层嵌套 ——
    出口是包装器这一事实要能被静态断言钉住（见 _test_stream_tool_ids 第 7 节）。
    """
    frames = _sse_normalize_tool_call_indices(frames)
    leaked = _recover_leaked_tool_calls_inner(frames, allowed_names)
    dsml = _sse_recover_dsml(leaked, allowed_names)
    tagged = _sse_recover_tool_tags(dsml, allowed_names)
    with_ids = _sse_fill_tool_call_ids(tagged)
    named = _sse_guard_nameless_tool_calls(with_ids)
    checked = _sse_guard_truncated_tool_args(named)
    guarded = _sse_guard_unstructured_tool_echo(checked, allowed_names)
    for frame in _sse_guard_empty_tool_turn(guarded, allowed_names, audit=audit):
        yield frame
