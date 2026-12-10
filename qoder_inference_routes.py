"""Inference HTTP route mixin (Anthropic /v1/messages & OpenAI /v1/responses).

Extracted from qoder_proxy.py. Handler inherits InferenceRoutesMixin so
_handle_anthropic and _handle_responses remain native Handler methods with full
runtime monkeypatch transparency on qoder_proxy.
"""
import json
import sys
import time
import urllib.error

import qoder_anthropic
import qoder_anthropic_web
import qoder_traffic_guard

from qoder_tool_recovery import (
    InvalidToolArguments,
    UpstreamStatus,
)


def _p():
    mod = sys.modules.get("qoder_proxy")
    if mod is None:
        import qoder_proxy as mod
    return mod


def _abort_upstream(*args, **kwargs):
    return _p()._abort_upstream(*args, **kwargs)

def _alt_realm_ready(*args, **kwargs):
    return _p()._alt_realm_ready(*args, **kwargs)

def _anthropic_sys_src(*args, **kwargs):
    return _p()._anthropic_sys_src(*args, **kwargs)

def _as_rate_limited_for_queue(*args, **kwargs):
    return _p()._as_rate_limited_for_queue(*args, **kwargs)

def _capture_chat_obj_trace(*args, **kwargs):
    return _p()._capture_chat_obj_trace(*args, **kwargs)

def _client_error_status(*args, **kwargs):
    return _p()._client_error_status(*args, **kwargs)

def _envelope_queue_wait(*args, **kwargs):
    return _p()._envelope_queue_wait(*args, **kwargs)

def _envelope_retry_wait(*args, **kwargs):
    return _p()._envelope_retry_wait(*args, **kwargs)

def _exc_http_status(*args, **kwargs):
    return _p()._exc_http_status(*args, **kwargs)

def _handle_envelope_account_cooldown(*args, **kwargs):
    return _p()._handle_envelope_account_cooldown(*args, **kwargs)

def _is_empty_upstream(*args, **kwargs):
    return _p()._is_empty_upstream(*args, **kwargs)

def _is_image_conversion_timeout(*args, **kwargs):
    return _p()._is_image_conversion_timeout(*args, **kwargs)

def _peek_or_none(*args, **kwargs):
    return _p()._peek_or_none(*args, **kwargs)

def _prepend(*args, **kwargs):
    return _p()._prepend(*args, **kwargs)

def _queue_budget(*args, **kwargs):
    return _p()._queue_budget(*args, **kwargs)

def _responses_completed_quiet(*args, **kwargs):
    return _p()._responses_completed_quiet(*args, **kwargs)

def _responses_failed_frame(*args, **kwargs):
    return _p()._responses_failed_frame(*args, **kwargs)

def _responses_tool_declarations(*args, **kwargs):
    return _p()._responses_tool_declarations(*args, **kwargs)

def _to_int_status(*args, **kwargs):
    return _p()._to_int_status(*args, **kwargs)

def _tool_names_from_payload(*args, **kwargs):
    return _p()._tool_names_from_payload(*args, **kwargs)

def aggregate_with_envelope_retry(*args, **kwargs):
    return _p().aggregate_with_envelope_retry(*args, **kwargs)

def anthropic_thinking_mode(*args, **kwargs):
    return _p().anthropic_thinking_mode(*args, **kwargs)

def catalog_meta_for(*args, **kwargs):
    return _p().catalog_meta_for(*args, **kwargs)

def chat_to_response(*args, **kwargs):
    return _p().chat_to_response(*args, **kwargs)

def clean_responses_frame(*args, **kwargs):
    return _p().clean_responses_frame(*args, **kwargs)

def custom_tool_names(*args, **kwargs):
    return _p().custom_tool_names(*args, **kwargs)

def detect_model_realm(*args, **kwargs):
    return _p().detect_model_realm(*args, **kwargs)

def extract_session_key(*args, **kwargs):
    return _p().extract_session_key(*args, **kwargs)

def friendly_upstream_error(*args, **kwargs):
    return _p().friendly_upstream_error(*args, **kwargs)

def iter_inner_sse(*args, **kwargs):
    return _p().iter_inner_sse(*args, **kwargs)

def log(*args, **kwargs):
    return _p().log(*args, **kwargs)

def open_upstream(*args, **kwargs):
    return _p().open_upstream(*args, **kwargs)

def prompt_fingerprint(*args, **kwargs):
    return _p().prompt_fingerprint(*args, **kwargs)

def queue_mode(*args, **kwargs):
    return _p().queue_mode(*args, **kwargs)

def record_error(*args, **kwargs):
    return _p().record_error(*args, **kwargs)

def record_usage(*args, **kwargs):
    return _p().record_usage(*args, **kwargs)

def recover_leaked_tool_calls(*args, **kwargs):
    return _p().recover_leaked_tool_calls(*args, **kwargs)

def resolve_model_key(*args, **kwargs):
    return _p().resolve_model_key(*args, **kwargs)

def responses_to_chat(*args, **kwargs):
    return _p().responses_to_chat(*args, **kwargs)

def should_retry_envelope(*args, **kwargs):
    return _p().should_retry_envelope(*args, **kwargs)

def sse_with_heartbeat(*args, **kwargs):
    return _p().sse_with_heartbeat(*args, **kwargs)

def stream_responses_events(*args, **kwargs):
    return _p().stream_responses_events(*args, **kwargs)

def structured_tool_history_enabled(*args, **kwargs):
    return _p().structured_tool_history_enabled(*args, **kwargs)

def supported_efforts(*args, **kwargs):
    return _p().supported_efforts(*args, **kwargs)

def tool_echo_mode(*args, **kwargs):
    return _p().tool_echo_mode(*args, **kwargs)

def visible_queue_acquire(*args, **kwargs):
    return _p().visible_queue_acquire(*args, **kwargs)

def web_tools_enabled(*args, **kwargs):
    return _p().web_tools_enabled(*args, **kwargs)


class InferenceRoutesMixin:
    def _handle_anthropic(self, path, payload):
        """Anthropic /v1/messages（task-78 接线；设计文档 .team/72-ANTHROPIC-BRIDGE-DESIGN.md §7）。

        三条易错点逐条落地：
          1) 形态决策**只算一次**（写进 chat_req["_qd_structured"] 下传）；
          2) 流式守卫链与 chat 链逐字一致，allowed_names 取**转换后的 chat_req**；
          3) 出站只做协议翻译，不在本层重写吞掉/回读。
        能力差异（有意）：流式**不做流内信封重开** —— Anthropic 客户端对重复
        message_start 的容忍度未知，宁可给明确的 event: error 收尾；非流式仍走
        aggregate_with_envelope_retry（此时尚未向客户端写任何字节，重试安全）。
        """
        CURRENT_REALM = _p().CURRENT_REALM
        RateLimited = _p().RateLimited
        UpstreamQueued = _p().UpstreamQueued
        if path.endswith("/count_tokens"):
            # 纯本地估算：**不发上游**（判据 4）
            return self._json(
                200, qoder_anthropic.estimate_anthropic_tokens(payload))
        ok, problem = qoder_anthropic.validate_request(payload)
        if not ok:
            return self._error(400, problem, "invalid_request_error")
        req_realm = self._request_realm()
        web_request = None
        if qoder_anthropic_web.applies(payload):
            try:
                raw_choice = payload.get("tool_choice")
                if isinstance(raw_choice, dict) and raw_choice.get("type") == "tool":
                    name = raw_choice.get("name")
                    if not isinstance(name, str) or not name.strip():
                        raise ValueError("tool_choice tool requires a non-empty name")
                scope = json.dumps([self._key_id_for_usage(), req_realm or ""])
                web_request = qoder_anthropic_web.WebRequest(payload, scope, _p().ACCOUNTS_DIR)
                if (web_request.limits
                        and qoder_anthropic._tool_choice_to_chat(payload.get("tool_choice")) != "none"
                        and not web_tools_enabled()):
                    raise ValueError("hosted web tools are disabled")
                payload = web_request.payload
            except (ValueError, TypeError) as exc:
                return self._json(400, qoder_anthropic_web.error_body(400, str(exc)))
        model_hint = payload.get("model") or "auto"
        # 与 open_upstream 同一解析器（含动态显示名兜底）：官方改显示名窗口期
        # Anthropic 首条请求才不会原样透传（meta 取不到 -> 思考档位被静默丢弃）。
        model_key = resolve_model_key(model_hint, realm=req_realm)
        # 传 supported 档位表，否则 effort_from_anthropic 会静默丢弃思考档位。
        meta = catalog_meta_for(model_key, req_realm)
        # issue #146 的「请求驱动」：客户端显式要思考才输出（空签名）thinking；同一请
        # 求的流式/非流式必须用同一个决策，避免两条出口行为分叉。
        thinking_mode = anthropic_thinking_mode(
            getattr(self, "key_entry", None), payload)
        chat_req = qoder_anthropic.messages_to_chat(
            payload, catalog_meta=meta, supported=supported_efforts(meta))
        self._apply_context_header(chat_req)  # issue #106
        model = chat_req.get("model") or payload.get("model") or "auto"
        want_stream = bool(payload.get("stream"))
        session_key = extract_session_key(self.headers, chat_req)
        # issue #55：带上 system 来源与 messages 内 system 条数（缓存问题可自证）
        fp = prompt_fingerprint(
            chat_req.get("messages"),
            sys_src=_anthropic_sys_src(payload),
            n_msg_system=qoder_anthropic.count_msg_system(payload))
        t_start = time.time()
        # ---- 形态决策单点：在这里算唯一一次，随 chat_req 下传 ----
        # issue #79：realm 未显式指定时（#76 起入口传 None），形态判定必须和
        # open_upstream 用同一个兜底 —— auto 模式要求 realm == "cn"，None 会让
        # DeepSeek / Qwen 等白名单永远不生效，历史工具调用回退文本化并被模型复述。
        _realm_for_shape = (req_realm or detect_model_realm(model)
                            or CURRENT_REALM)
        chat_req["_qd_structured"] = structured_tool_history_enabled(
            model=model, model_key=model_key, realm=_realm_for_shape,
            messages=chat_req.get("messages"))
        if web_request and web_request.limits:
            return self._handle_web_tools(path, payload, set(web_request.limits),
                                          anthropic=(web_request, chat_req, thinking_mode))
        holder = {"usage": None,
                  "allowed_names": _tool_names_from_payload(chat_req)}
        log("anthropic: model=%s stream=%s msgs=%d effort=%r structured=%s"
            % (model, want_stream, len(chat_req.get("messages") or []),
               chat_req.get("reasoning_effort"),
               bool(chat_req.get("_qd_structured"))))
        # account 预置在 try 之外：下面所有 except 里的 record_error 都会引用它，
        # 而选号成功前它就是 None。必须在任何可能抛异常的语句之前。
        account = None
        usage_ctx = {"tenant_scope": self._key_id_for_usage(), "_key_entry": getattr(self, "key_entry", None),
                     "protocol": "anthropic"}
        try:
            blocked = self._model_precheck(chat_req.get("model"), req_realm)
            if blocked:
                return self._error(400, blocked, "invalid_request_error")
            upstream, account, _ = open_upstream(
                chat_req, session_key=session_key, target_realm=req_realm,
                usage_ctx=usage_ctx)
            # #26：记录实际出口（自动路由后可能与 req_realm 不同）→ 响应头可见
            self.realm_used = usage_ctx.get("realm") or req_realm
            self.realm_reason = usage_ctx.get("realm_reason") or ""
        except RateLimited as exc:
            record_error(model, 429, exc.detail[:200],
                         elapsed_ms=int((time.time() - t_start) * 1000),
                         stream=want_stream,
                         account=account.uid if account else None,
                         key_id=self._key_id_for_usage(),
                         session_trace=usage_ctx)
            return self._rate_limited(exc)
        except qoder_traffic_guard.TrafficGuardRejected as exc:
            return self._error(429, "本地并发保护已达上限，请稍后重试: %s" % exc.detail,
                               "rate_limit_error", retry_after=exc.retry_after)
        except UpstreamQueued as exc:
            # issue #99：这个入口以前没接 #87 的排队分支，10605 排队会零等待
            # 直接 503 且丢掉 Retry-After。此刻**还没写过任何字节**
            # （_sse_begin 尚未调用），所以流内等待不存在「重复 message_start」
            # 的顾虑——docstring 里那条能力差异只适用于 aggregate_stream 之后。
            _msg, _et = friendly_upstream_error(503, exc.detail)
            if not want_stream or queue_mode() != "visible":
                return self._error(503, _msg, _et, retry_after=exc.retry_after)
            self._sse_begin()
            _q0 = time.time()

            def _emit_q(kind, info):
                info = dict(info or {})
                info["model"] = model
                if kind == "queue":
                    self._queue_notice("anthropic", info)
                else:
                    self._queue_error_frame(
                        "anthropic", info.get("message") or _msg,
                        info.get("waited_seconds") or int(time.time() - _q0),
                        info.get("budget_seconds") or _p().QUEUE_WAIT_BUDGET_SECS)

            _got = visible_queue_acquire(
                exc,
                lambda: open_upstream(chat_req, session_key=session_key,
                                      target_realm=req_realm,
                                      usage_ctx=usage_ctx),
                _emit_q, started=_q0)
            if _got is None:
                self._sse_end()
                return
            upstream, account, _ = _got
            self.realm_used = usage_ctx.get("realm") or req_realm
            self.realm_reason = usage_ctx.get("realm_reason") or ""
        except UpstreamStatus as exc:
            # issue #59：PayloadTooLarge(413) 等本地拦下的错误——明确状态码，
            # 不进账号冷却/重试链路（上游根本没收到这个请求）。
            _code = _to_int_status(exc.status)
            record_error(model, _code, exc.detail,
                         elapsed_ms=int((time.time() - t_start) * 1000),
                         stream=want_stream,
                         account=account.uid if account else None,
                         key_id=self._key_id_for_usage(),
                         session_trace=usage_ctx)
            _msg, _etype = friendly_upstream_error(_code, exc.detail)
            # issue #99：即使走到兜底分支，也把上游建议的重试间隔透传出去
            return self._error(_code, _msg, _etype,
                               retry_after=getattr(exc, "retry_after", None))
        except urllib.error.HTTPError as exc:
            detail = getattr(exc, "qoder_detail", "")
            if not detail:
                try:
                    detail = exc.read(600).decode("utf-8", "replace")
                except Exception:
                    detail = ""
            record_error(model, exc.code, detail,
                         elapsed_ms=int((time.time() - t_start) * 1000),
                         stream=want_stream,
                         account=account.uid if account else None,
                         key_id=self._key_id_for_usage(),
                         session_trace=usage_ctx)
            msg, etype = friendly_upstream_error(exc.code, detail)
            return self._error(exc.code, msg, etype)
        except Exception as exc:
            message = str(exc)
            record_error(model, 502, message,
                         elapsed_ms=int((time.time() - t_start) * 1000),
                         stream=want_stream,
                         account=account.uid if account else None,
                         key_id=self._key_id_for_usage(),
                         session_trace=usage_ctx)
            if message.startswith("no usable account"):
                return self._error(503, message
                                   + " - add or enable one at the dashboard (/)")
            return self._error(502, "upstream unreachable: %s" % exc)
        with upstream:
            if want_stream:
                self._sse_begin()
                first_ms = None
                try:
                    # 守卫链与 chat 主链路**逐字一致**（顺序与参数都不能改）：
                    #   sse_with_heartbeat(recover_leaked_tool_calls(
                    #       iter_inner_sse(...), allowed_names=...))
                    # allowed_names 必须来自**转换后的 chat_req**；用 Anthropic
                    # 原始 payload 会取不到工具名 -> 回读守卫失效 -> #9/#11 泄漏回归。
                    inner = iter(sse_with_heartbeat(
                        recover_leaked_tool_calls(
                            iter_inner_sse(upstream, holder=holder),
                            allowed_names=_tool_names_from_payload(chat_req), audit=usage_ctx),
                        self._sse_write,
                        on_cancel=lambda: _abort_upstream(upstream)))
                    first_line = _peek_or_none(inner)
                    if first_line is None:
                        # issue #178：上游一条数据行都没有。必须在事件生成器启动前判断：
                        # 它会把空流收成 message_stop（成功终态），客户端就当成空回合。
                        record_error(model, 502, "empty upstream stream",
                                     elapsed_ms=int((time.time() - t_start) * 1000), stream=True,
                                     account=account.uid if account else None,
                                     key_id=self._key_id_for_usage(),
                                     session_trace=usage_ctx)
                        self._sse_write(qoder_anthropic.anthropic_error_frame(_p().EMPTY_UPSTREAM_STREAM_MESSAGE))
                        self._sse_end()
                        return
                    for frame in qoder_anthropic.stream_anthropic_events(
                            _prepend(first_line, inner), model, holder,
                            thinking_mode_override=thinking_mode):
                        if first_ms is None:
                            first_ms = int((time.time() - t_start) * 1000)
                        self._sse_write(frame)
                except (BrokenPipeError, ConnectionResetError,
                        ConnectionAbortedError):
                    record_error(model, 499, "client disconnected while writing SSE",
                                 elapsed_ms=int((time.time() - t_start) * 1000),
                                 stream=True, account=account.uid if account else None,
                                 key_id=self._key_id_for_usage(),
                                 session_trace=usage_ctx)
                    return
                except UpstreamStatus as exc:
                    # Anthropic 侧不重开（见 docstring）：直接给终态 error 事件。
                    _handle_envelope_account_cooldown(account, exc, model=model,
                                                      session_key=session_key)
                    wall = int((time.time() - t_start) * 1000)
                    record_error(model, exc.status, exc.detail,
                                 elapsed_ms=wall, stream=True,
                                 account=account.uid if account else None,
                                 key_id=self._key_id_for_usage(),
                                 session_trace=usage_ctx)
                    msg, _ = friendly_upstream_error(_to_int_status(exc.status),
                                                     exc.detail)
                    log("anthropic upstream status %s: %s"
                        % (exc.status, msg[:200]), level="ERROR", tag="chat")
                    self._sse_write(qoder_anthropic.anthropic_error_frame(msg))
                    self._sse_end()
                    return
                wall = int((time.time() - t_start) * 1000)
                usage_ctx["protocol"] = "anthropic"
                record_usage(model, holder.get("usage"), stream=True,
                             elapsed_ms=wall, ttft_ms=first_ms,
                             gen_ms=(wall - first_ms)
                             if first_ms is not None else None,
                             fp=fp, account=account.uid,
                             effort=usage_ctx.get("effort"),
                             effort_requested=usage_ctx.get("effort_requested"),
                             key_id=self._key_id_for_usage(),
                             realm_reason=usage_ctx.get("realm_reason", ""),
                             session_trace=usage_ctx)
                self._sse_end()
                return
            try:
                chat_obj, account = aggregate_with_envelope_retry(
                    upstream, chat_req, session_key, req_realm, model,
                    holder, account, usage_ctx=usage_ctx)
            except UpstreamStatus as exc:
                record_error(model, exc.status, exc.detail,
                             elapsed_ms=int((time.time() - t_start) * 1000),
                             stream=want_stream,
                             account=account.uid if account else None,
                             key_id=self._key_id_for_usage(),
                             session_trace=usage_ctx)
                msg, etype = friendly_upstream_error(_to_int_status(exc.status),
                                                     exc.detail)
                return self._error(
                    exc.status if str(exc.status).isdigit() else 502, msg, etype)
            except RateLimited as exc:
                # issue #71 / #178：排队或限速耗尽 -> 429 + Retry-After + 可读原因。
                # RateLimited 不是 UpstreamStatus 的子类，落到通用分支会变成 502 原始文本。
                record_error(model, 429, exc.detail,
                             elapsed_ms=int((time.time() - t_start) * 1000),
                             stream=want_stream,
                             account=account.uid if account else None,
                             key_id=self._key_id_for_usage(),
                             session_trace=usage_ctx)
                msg, etype = friendly_upstream_error(429, exc.detail)
                return self._error(429, msg, etype,
                                   retry_after=getattr(exc, "wait", None))
            except Exception as exc:
                record_error(model, 502, str(exc),
                             elapsed_ms=int((time.time() - t_start) * 1000),
                             stream=want_stream,
                             account=account.uid if account else None,
                             key_id=self._key_id_for_usage(),
                             session_trace=usage_ctx)
                return self._error(502, "upstream stream error: %s" % exc)
            if _is_empty_upstream(holder):
                # issue #178：上游一条 chunk 都没有，不能按“成功但没有内容”返回
                record_error(model, 502, "empty upstream stream",
                             elapsed_ms=int((time.time() - t_start) * 1000), stream=False,
                             account=account.uid if account else None,
                             key_id=self._key_id_for_usage(),
                             session_trace=usage_ctx)
                return self._error(502, _p().EMPTY_UPSTREAM_STREAM_MESSAGE, "server_error")
            wall = int((time.time() - t_start) * 1000)
            _capture_chat_obj_trace(chat_obj, usage_ctx)
            usage_ctx["protocol"] = "anthropic"
            result = qoder_anthropic.chat_to_messages(
                chat_obj, model=model, thinking_mode_override=thinking_mode)
            record_usage(model, chat_obj.get("usage"), stream=False,
                         elapsed_ms=wall, fp=fp, account=account.uid,
                         effort=usage_ctx.get("effort"),
                         effort_requested=usage_ctx.get("effort_requested"),
                         key_id=self._key_id_for_usage(),
                         realm_reason=usage_ctx.get("realm_reason", ""),
                         session_trace=usage_ctx)
            return self._json(200, result)

    def _handle_responses(self, payload):
        """Serve /v1/responses by translating to chat completions upstream."""
        CURRENT_REALM = _p().CURRENT_REALM
        RateLimited = _p().RateLimited
        UpstreamQueued = _p().UpstreamQueued
        session_key = extract_session_key(self.headers, payload)
        # issue #127：在转换成 chat 请求前保留原始 custom 类型。
        custom_names = custom_tool_names(_responses_tool_declarations(payload))
        chat_req = responses_to_chat(payload)
        tool_ns = chat_req.get("_qd_tool_ns") or {}
        self._apply_context_header(chat_req)  # issue #106
        model = payload.get("model") or "auto"
        want_stream = bool(payload.get("stream"))
        t_start = time.time()
        fp = prompt_fingerprint(chat_req.get("messages"))
        log("responses: model=%s stream=%s msgs=%d effort=%r custom_tools=%s"
            % (model, want_stream, len(chat_req.get("messages") or []),
               chat_req.get("reasoning_effort"),
               sorted(custom_names) or "-"))
        holder = {"usage": None, "custom_names": custom_names,
                  "tool_ns": tool_ns,
                  "allowed_names": _tool_names_from_payload(chat_req)}
        # account 预置在 try 之外：下面所有 except 里的 record_error 都会引用它，
        # 而选号成功前它就是 None。放在 try 内、open_upstream 之前也行 —— 只要
        # 在**任何可能抛异常的语句之前**（_request_realm 也不保证不抛）。
        account = None
        usage_ctx = {"tenant_scope": self._key_id_for_usage(), "_key_entry": getattr(self, "key_entry", None),
                     "protocol": "openai_responses"}          # P1-3：推理档位审计出参（下传给 open_upstream）
        try:
            req_realm = self._request_realm()
            blocked = self._model_precheck(chat_req.get("model"), req_realm)
            if blocked:
                return self._error(400, blocked, "invalid_request_error")
            upstream, account, _ = open_upstream(
                chat_req, session_key=session_key, target_realm=req_realm,
                usage_ctx=usage_ctx)
            # #26：记录实际出口（自动路由后可能与 req_realm 不同）→ 响应头可见
            self.realm_used = usage_ctx.get("realm") or req_realm
            self.realm_reason = usage_ctx.get("realm_reason") or ""
        except qoder_traffic_guard.TrafficGuardRejected as exc:
            return self._error(429, "本地并发保护已达上限，请稍后重试: %s" % exc.detail,
                               "rate_limit_error", retry_after=exc.retry_after)
        except UpstreamQueued as exc:
            # issue #87：排队——visible 在流内等待并持续报告进度；
            # fast / 非流式直接 503 + Retry-After + 中文原因。
            _msg, _et = friendly_upstream_error(503, exc.detail)
            if not want_stream or queue_mode() != "visible":
                return self._error(503, _msg, _et, retry_after=exc.retry_after)
            self._sse_begin()
            _q0 = time.time()

            def _emit_q(kind, info):
                info = dict(info or {})
                info["model"] = chat_req.get("model") or ""
                if kind == "queue":
                    self._queue_notice("responses", info)
                else:
                    self._queue_error_frame(
                        "responses", info.get("message") or _msg,
                        info.get("waited_seconds") or int(time.time() - _q0),
                        info.get("budget_seconds") or _p().QUEUE_WAIT_BUDGET_SECS)

            _got = visible_queue_acquire(
                exc,
                lambda: open_upstream(chat_req, session_key=session_key,
                                      target_realm=req_realm,
                                      usage_ctx=usage_ctx),
                _emit_q, started=_q0)
            if _got is None:
                self._sse_end()
                return
            upstream, account, _ = _got
            self.realm_used = usage_ctx.get("realm") or req_realm
            self.realm_reason = usage_ctx.get("realm_reason") or ""
        except RateLimited as exc:
            t = time.time() - t_start
            record_error(model, 429, exc.detail[:200],
                         elapsed_ms=int(t * 1000), stream=want_stream,
                         account=account.uid if account else None,
                         key_id=self._key_id_for_usage(),
                         session_trace=usage_ctx)
            return self._rate_limited(exc)
        except UpstreamStatus as exc:
            # issue #59：PayloadTooLarge(413) 等**上游未收到**的错误走这里——
            # 明确状态码 + 可读文案，且不进入账号冷却/重试链路。
            _code = _to_int_status(exc.status)
            record_error(model, _code, exc.detail,
                         elapsed_ms=int((time.time() - t_start) * 1000),
                         stream=want_stream,
                         account=account.uid if account else None,
                         key_id=self._key_id_for_usage(),
                         session_trace=usage_ctx)
            _msg, _etype = friendly_upstream_error(_code, exc.detail)
            return self._error(_code, _msg, _etype)
        except urllib.error.HTTPError as exc:
            # 错误体在 open_upstream 中已读过（挂在 qoder_detail），二次 read
            # 会拿到残缺内容——优先取挂载值。
            detail = getattr(exc, "qoder_detail", "")
            if not detail:
                try:
                    detail = exc.read(600).decode("utf-8", "replace")
                except Exception:
                    detail = ""
            record_error(model, exc.code, detail,
                         elapsed_ms=int((time.time() - t_start) * 1000),
                         stream=want_stream,
                         account=account.uid if account else None,
                         key_id=self._key_id_for_usage(),
                         session_trace=usage_ctx)
            msg, etype = friendly_upstream_error(exc.code, detail)
            return self._error(exc.code, msg, etype)
        except Exception as exc:
            message = str(exc)
            record_error(model, 502, message,
                         elapsed_ms=int((time.time() - t_start) * 1000),
                         stream=want_stream,
                         account=account.uid if account else None,
                         key_id=self._key_id_for_usage(),
                         session_trace=usage_ctx)
            if message.startswith("no usable account"):
                return self._error(503, message
                                   + " - add or enable one at the dashboard (/)")
            return self._error(502, "upstream unreachable: %s" % exc)
        with upstream:
            if want_stream:
                self._sse_begin()
                first_ms = None
                # 流内信封重试：上游可能 HTTP200 建流后在信封里投 418
                # （access log 记 200 + 业务错 418 即此形态）。只要还没向
                # 客户端写出任何上游字节，就重开上游再试。
                attempts = 0
                cur = upstream
                pump_exc = None
                # issue #83: cross-realm failover at most once per request
                _switched71 = False
                try:
                    while True:
                        try:
                            # 统计已消费的上游数据行：错误信封本身不产出
                            # 行，故 n==0 表示还没消费到任何上游数据 → 可重开
                            consumed = {"n": 0}

                            def _count_src(src, _c=consumed):
                                for item in src:
                                    _c["n"] += 1
                                    yield item

                            # issue #87：Responses 与 chat 走**同一条**回读链
                            # （此前只有 chat/Anthropic 有，Codex 侧泄漏型工具
                            # 调用只能等流末才被解析出来）。
                            inner = iter(_count_src(
                                sse_with_heartbeat(
                                    recover_leaked_tool_calls(
                                        iter_inner_sse(cur, holder=holder),
                                        allowed_names=_tool_names_from_payload(chat_req), audit=usage_ctx),
                                    self._sse_write,
                                    on_cancel=lambda _c=cur: _abort_upstream(_c))))
                            first_line = _peek_or_none(inner)
                            if first_line is None:
                                # issue #178：上游一条数据行都没有。必须在事件生成器启动前判断：
                                # 它会把空流收成 response.completed（成功终态），客户端就当成空回合。
                                record_error(model, 502, "empty upstream stream",
                                             elapsed_ms=int((time.time() - t_start) * 1000), stream=True,
                                             account=account.uid if account else None,
                                             key_id=self._key_id_for_usage(),
                                             session_trace=usage_ctx)
                                self._sse_write(_responses_failed_frame(holder, 502, _p().EMPTY_UPSTREAM_STREAM_MESSAGE))
                                self._sse_end()
                                return
                            for frame in stream_responses_events(_prepend(first_line, inner), model, holder):
                                if first_ms is None:
                                    first_ms = int((time.time() - t_start) * 1000)
                                self._sse_write(clean_responses_frame(frame))
                            break
                        except (BrokenPipeError, ConnectionResetError,
                                ConnectionAbortedError):
                            record_error(model, 499, "client disconnected while writing SSE",
                                         elapsed_ms=int((time.time() - t_start) * 1000),
                                         stream=True, account=account.uid if account else None,
                                         key_id=self._key_id_for_usage(),
                                         session_trace=usage_ctx)
                            return
                        except UpstreamStatus as exc:
                            _handle_envelope_account_cooldown(account, exc, model=model, session_key=session_key)
                            # 控制帧（response.created 等）先于数据，不能算
                            # “已输出”；以上游数据行计数判断能否重开。
                            if consumed.get("n", 0) == 0 and should_retry_envelope(
                                    exc, False, attempts, usage_ctx=usage_ctx):
                                attempts += 1
                                log("responses in-stream envelope status %s "
                                    "(try %d/%d), reopening upstream"
                                    % (exc.status,
                                       min(attempts + 1, _queue_budget()),
                                       _queue_budget()),
                                    level="WARN", tag="chat")
                                # 决定放弃当前上游后先无条件关闭 cur（含原始 upstream），
                                # 立刻释放旧连接和并发租约，防止重试等待与重开期间自阻塞。
                                try:
                                    cur.close()
                                except Exception:
                                    pass
                                _notice = None
                                _q_wait = _envelope_queue_wait(exc)
                                if _q_wait > 0 and queue_mode() == "visible":
                                    _notice = {
                                        "queued": True,
                                        "waited_seconds": int(time.time() - t_start),
                                        "wait_seconds": int(_q_wait),
                                        "budget_seconds": _p().QUEUE_WAIT_BUDGET_SECS,
                                        "message": _p().QUEUE_MSG_WAIT_ZH % int(time.time() - t_start),
                                    }
                                if not self._wait_for_upstream_retry(
                                        _envelope_retry_wait(exc, attempts),
                                        info=_notice, flavor="responses"):
                                    record_error(model, 499, "client disconnected while waiting in queue",
                                                 elapsed_ms=int((time.time() - t_start) * 1000),
                                                 stream=True, account=account.uid if account else None,
                                                 key_id=self._key_id_for_usage(),
                                                 session_trace=usage_ctx)
                                    return
                                try:
                                    # 必须用转换后的 chat 请求体重开：原始
                                    # Responses 体的会话在 input 字段里，而
                                    # build_qoder_body 只读 messages -> 空会话。
                                    cur2, account, _ = open_upstream(
                                        chat_req, session_key=session_key,
                                        target_realm=req_realm,
                                        usage_ctx=usage_ctx,
                                        **({"only_account": account} if
                                           _is_image_conversion_timeout(exc.detail) else {}))
                                except Exception as rex:
                                    log("responses reopen failed: %s"
                                        % str(rex)[:160], level="WARN")
                                    pump_exc = exc
                                    break
                                cur = cur2
                                continue
                            # issue #71：排队耗尽 -> 先试另一区（同一模型、区域级排队），
                            # 仍不行再转成 429 + Retry-After，而不是把 403 丢给客户端。
                            _alt71 = ("" if (req_realm or self.headers.get("X-Realm")) else
                                      _alt_realm_ready(usage_ctx.get("realm") or req_realm, model))
                            if (_envelope_queue_wait(exc) > 0 and _alt71
                                    and not _switched71):
                                log("queue exhausted -> failing over to %s (issue #71)"
                                    % _alt71, level="WARN", tag="chat")
                                _switched71 = True
                                try:
                                    cur.close()
                                except Exception:
                                    pass
                                try:
                                    cur2, account, _ = open_upstream(
                                        chat_req, session_key=session_key,
                                        target_realm=_alt71,
                                        usage_ctx=usage_ctx)
                                except Exception as rex:
                                    log("cross-realm reopen failed: %s"
                                        % str(rex)[:120], level="WARN")
                                    pump_exc = _as_rate_limited_for_queue(exc, model)
                                    break
                                cur = cur2
                                continue
                            pump_exc = _as_rate_limited_for_queue(exc, model)
                            break
                finally:
                    if cur is not upstream:
                        try:
                            cur.close()
                        except Exception:
                            pass
                if pump_exc is not None and isinstance(
                        pump_exc, InvalidToolArguments) \
                        and not getattr(pump_exc, "integrity_failure", False) \
                        and tool_echo_mode() == "lenient":
                    # issue #135：上游只吐了工具协议残片（Qwen3.8-Flash 实测高频）。
                    # strict（默认）会让这一轮流以 response.failed 结束，某些客户端
                    # （Codex）收到后直接静默结束对话 —— 用户看到的就是「话说到一半
                    # 突然没了，而且没有任何提示」。lenient 下改为正常收尾：保留已产生
                    # 的正文，本轮算完成，用户可以直接继续。
                    log("lenient tool-echo: converting fail-closed to normal "
                        "completion (%s) - issue #135" % str(pump_exc)[:160],
                        level="WARN", tag="chat")
                    record_error(model, 200, "lenient_tool_echo: %s"
                                 % str(pump_exc)[:160],
                                 elapsed_ms=int((time.time() - t_start) * 1000),
                                 stream=True,
                                 account=account.uid if account else None,
                                 key_id=self._key_id_for_usage(),
                                 session_trace=usage_ctx)
                    try:
                        self._sse_write(_responses_completed_quiet(holder, model))
                    except Exception:
                        pass
                    self._sse_end()
                    return
                if pump_exc is not None:
                    # issue #100：pump 出来的可能是 RateLimited（排队耗尽），
                    # 它没有 .status —— 统一经 _exc_http_status 取，别再裸读。
                    _pst = _exc_http_status(pump_exc, 429)
                    record_error(model, _pst, pump_exc.detail,
                                 elapsed_ms=int((time.time() - t_start) * 1000),
                                 stream=True,
                                 account=account.uid if account else None,
                                 key_id=self._key_id_for_usage(),
                                 session_trace=usage_ctx)
                    msg, _etype = friendly_upstream_error(_to_int_status(_pst),
                                                          pump_exc.detail)
                    log("responses upstream status %s: %s"
                        % (_pst, msg[:200]), level="ERROR", tag="chat")
                    # Responses 协议靠终态事件收尾：只关流会让客户端一直等。
                    try:
                        self._sse_write(_responses_failed_frame(
                            holder,
                            _client_error_status(_to_int_status(_pst), _etype),
                            msg))
                    except Exception:
                        pass
                    self._sse_end()
                    return
                wall = int((time.time() - t_start) * 1000)
                usage_ctx["protocol"] = "openai_responses"
                record_usage(model, holder.get("usage"), stream=True,
                             elapsed_ms=wall, ttft_ms=first_ms,
                             gen_ms=(wall - first_ms)
                             if first_ms is not None else None,
                             fp=fp, account=account.uid,
                             effort=usage_ctx.get("effort"),
                             effort_requested=usage_ctx.get("effort_requested"),
                             key_id=self._key_id_for_usage(),
                             realm_reason=usage_ctx.get("realm_reason", ""),
                             session_trace=usage_ctx)
                self._sse_end()
                return
            try:
                chat_obj, account = aggregate_with_envelope_retry(
                    upstream, chat_req, session_key, req_realm, model,
                    holder, account, usage_ctx=usage_ctx)
            except UpstreamStatus as exc:
                record_error(model, exc.status, exc.detail,
                             elapsed_ms=int((time.time() - t_start) * 1000),
                             stream=want_stream,
                             account=account.uid if account else None,
                             key_id=self._key_id_for_usage(),
                             session_trace=usage_ctx)
                msg, etype = friendly_upstream_error(_to_int_status(exc.status),
                                                     exc.detail)
                return self._error(exc.status if str(exc.status).isdigit() else 502,
                                   msg, etype)
            except RateLimited as exc:
                # issue #71 / #178：排队或限速耗尽 -> 429 + Retry-After + 可读原因。
                # RateLimited 不是 UpstreamStatus 的子类，落到通用分支会变成 502 原始文本。
                record_error(model, 429, exc.detail,
                             elapsed_ms=int((time.time() - t_start) * 1000),
                             stream=want_stream,
                             account=account.uid if account else None,
                             key_id=self._key_id_for_usage(),
                             session_trace=usage_ctx)
                msg, etype = friendly_upstream_error(429, exc.detail)
                return self._error(429, msg, etype,
                                   retry_after=getattr(exc, "wait", None))
            except Exception as exc:
                record_error(model, 502, str(exc),
                             elapsed_ms=int((time.time() - t_start) * 1000),
                             stream=want_stream,
                             account=account.uid if account else None,
                             key_id=self._key_id_for_usage(),
                             session_trace=usage_ctx)
                return self._error(502, "upstream stream error: %s" % exc)
            if _is_empty_upstream(holder):
                # issue #178：上游一条 chunk 都没有，不能按“成功但没有内容”返回
                record_error(model, 502, "empty upstream stream",
                             elapsed_ms=int((time.time() - t_start) * 1000), stream=False,
                             account=account.uid if account else None,
                             key_id=self._key_id_for_usage(),
                             session_trace=usage_ctx)
                return self._error(502, _p().EMPTY_UPSTREAM_STREAM_MESSAGE, "server_error")
            wall = int((time.time() - t_start) * 1000)
            _capture_chat_obj_trace(chat_obj, usage_ctx)
            usage_ctx["protocol"] = "openai_responses"
            result = chat_to_response(chat_obj, model, custom_names,
                                       ns_map=tool_ns,
                                       allowed_names=_tool_names_from_payload(chat_req))
            record_usage(model, chat_obj.get("usage"), stream=False,
                         elapsed_ms=wall, fp=fp, account=account.uid,
                         effort=usage_ctx.get("effort"),
                         effort_requested=usage_ctx.get("effort_requested"),
                         key_id=self._key_id_for_usage(),
                         realm_reason=usage_ctx.get("realm_reason", ""),
                         session_trace=usage_ctx)
            return self._json(200, result)
