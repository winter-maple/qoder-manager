"""Local hosted web tools (web_search / web_fetch) helpers and HTTP route mixin.

Extracted from qoder_proxy.py. Handler inherits WebToolsRoutesMixin so
_handle_web_tools remains a native Handler method while top-level helpers stay
re-exported on qoder_proxy.
"""
import copy
import json
import os
import sys
import time
import urllib.error

import qoder_anthropic_web
import qoder_routing
import qoder_settings
import qoder_traffic_guard
import qoder_web_response
import qoder_webtools

from qoder_models import _chat_display_model
from qoder_request_norm import (
    clean_responses_frame,
    normalize_tool_choice,
    translate_max_completion_tokens,
)
from qoder_responses import (
    _flatten_ns_tools,
    _responses_tool_declarations,
    _tool_declared_name,
    chat_to_response,
    custom_tool_names,
    responses_to_chat,
    stream_responses_events,
)
from qoder_tool_recovery import UpstreamStatus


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


def open_upstream(*args, **kwargs):
    return _p().open_upstream(*args, **kwargs)


def aggregate_stream(*args, **kwargs):
    return _p().aggregate_stream(*args, **kwargs)


def record_usage(*args, **kwargs):
    return _p().record_usage(*args, **kwargs)


def friendly_upstream_error(*args, **kwargs):
    return _p().friendly_upstream_error(*args, **kwargs)


def _inference_realm(*args, **kwargs):
    return _p()._inference_realm(*args, **kwargs)


def _model_names_for_gate(*args, **kwargs):
    return _p()._model_names_for_gate(*args, **kwargs)


def _capture_chat_obj_trace(*args, **kwargs):
    return _p()._capture_chat_obj_trace(*args, **kwargs)


def extract_session_key(*args, **kwargs):
    return _p().extract_session_key(*args, **kwargs)


def _to_int_status(*args, **kwargs):
    return _p()._to_int_status(*args, **kwargs)


def _client_error_status(*args, **kwargs):
    return _p()._client_error_status(*args, **kwargs)


def _is_upstream_model_rejection(*args, **kwargs):
    return _p()._is_upstream_model_rejection(*args, **kwargs)


# ---------------------------------------------------------------------------
# 本地 web 工具（web_search / web_fetch 由网关本地执行）
# ---------------------------------------------------------------------------
WEB_TOOLS_MAX_ROUNDS = int(os.environ.get("QD_WEB_TOOLS_ROUNDS") or 3)


def web_tools_enabled():
    """是否开启本地 web 工具：QD_WEB_TOOLS 优先，其次面板持久化开关。"""
    enabled_env, _, _ = qoder_settings.web_tools_environment()
    if enabled_env is not None:
        return enabled_env
    try:
        return qoder_settings.web_tools_enabled(_p().ACCOUNTS_DIR)
    except Exception:
        return False


def web_tools_settings_view():
    """Panel-only configuration view: API keys are never returned."""
    import qoder_external_web
    config = qoder_settings.web_tools_config(_p().ACCOUNTS_DIR)
    _, enabled_env, backend_env = qoder_settings.web_tools_environment()
    return {"web_tools_backend": backend_env or config["backend"],
            "web_tools_backend_env": backend_env,
            "web_tools_enabled_env": enabled_env,
            "web_fetch_backend": config["fetch_backend"],
            "web_fetch_external": qoder_external_web.public_profile(config["external_fetch"]),
            "web_tools_external": qoder_external_web.public_profile(config["external"]),
            "web_tools_external_profiles": {name: qoder_external_web.public_profile(profile)
                for name, profile in config["external_profiles"].items()}}


def builtin_web_tool_names(tools):
    """客户端声明的内置 web 工具名集合（web_search / web_fetch）。"""
    names = set()
    for tool in tools or []:
        if not isinstance(tool, dict):
            continue
        kind = str(tool.get("type") or "")
        if kind in qoder_webtools.SEARCH_DECL_TYPES:
            names.add(qoder_webtools.WEB_SEARCH_NAME)
        elif kind in qoder_webtools.FETCH_DECL_TYPES:
            names.add(qoder_webtools.WEB_FETCH_NAME)
    return names


def rewrite_web_tools(tools, names):
    """把内置声明换成网关自己的同名 function 声明（其它工具原样保留）。"""
    out = []
    for tool in tools or []:
        if not isinstance(tool, dict):
            continue
        kind = str(tool.get("type") or "")
        if kind in qoder_webtools.SEARCH_DECL_TYPES \
                or kind in qoder_webtools.FETCH_DECL_TYPES:
            continue
        out.append(tool)
    for decl in qoder_webtools.tool_declarations():
        if decl["function"]["name"] in names:
            out.append(decl)
    return out


def _chat_chunks(obj, model, *, chat_display=False):
    """把聚合好的 chat 对象摊成 SSE 分片（web 工具路径用：内容是整段回放）。"""
    obj = obj or {}
    choice = (obj.get("choices") or [{}])[0]
    message = choice.get("message") or {}
    reported_model = obj.get("resolved_model") if "resolved_model" in obj else obj.get("model") or model
    if chat_display and reported_model:
        reported_model = obj.get("model") or reported_model
    base = {"id": obj.get("id") or "chatcmpl-web", "object": "chat.completion.chunk",
            "created": int(obj.get("created") or time.time()),
            "model": reported_model or ""}

    def chunk(delta, finish_reason=None):
        return dict(base, choices=[{"index": 0, "delta": delta, "finish_reason": finish_reason}])

    yield chunk({"role": "assistant"})
    for field in ("reasoning_content", "content"):
        if message.get(field):
            yield chunk({field: message[field]})
    calls = message.get("tool_calls") or []
    if calls:
        yield chunk({"tool_calls": [dict(call, index=index) for index, call in enumerate(calls)]})
    tail = chunk({}, choice.get("finish_reason") or "stop")
    if obj.get("usage"):
        tail["usage"] = obj["usage"]
    yield tail


def _chat_chunks_iter(obj, model, *, chat_display=False):
    for chunk in _chat_chunks(obj, model, chat_display=chat_display):
        yield ("data: " + json.dumps(chunk, ensure_ascii=False) + "\n\n").encode("utf-8")



class WebToolsRoutesMixin:
    def _handle_web_tools(self, path, payload, names, anthropic=None):
        """Execute declared hosted web tools without client-side orchestration."""
        is_responses = path.endswith("/responses")
        web_request, anthropic_chat, thinking_mode = anthropic or (None, None, None)
        want_stream = bool(payload.get("stream"))
        names = set(names)
        # Responses web_search includes opening sources, not just a query.
        if is_responses and qoder_webtools.WEB_SEARCH_NAME in names:
            names.add(qoder_webtools.WEB_FETCH_NAME)
        try:
            if is_responses:
                declared_tools, _ = _flatten_ns_tools(_responses_tool_declarations(payload))
            else:
                declared_tools = list(payload.get("tools") or [])
            evidence = web_request.evidence if web_request else qoder_web_response.WebEvidence(declared_tools)
            call_limit = sum(web_request.limits.values()) if web_request else payload.get("max_tool_calls", 8)
            if type(call_limit) is not int or call_limit < 0:
                raise ValueError("max_tool_calls must be a non-negative integer")
            call_limit = min(call_limit, 32)
            if is_responses and (payload.get("previous_response_id") or payload.get("background")):
                raise ValueError("stateful/background web responses are not supported; send full input history")
            if web_request:
                chat_req = anthropic_chat
            elif is_responses:
                chat_req = responses_to_chat(payload, hosted_web=True)
            else:
                chat_req = payload
            chat_req = dict(chat_req)
            original_tools = chat_req.get("tools") or []
            ordinary_names = {_tool_declared_name(t) for t in original_tools
                              if isinstance(t, dict) and t.get("type") in (None, "function")}
            ordinary_names.discard("")
            if ordinary_names & names:
                raise ValueError("client function names conflict with hosted web tools")
            chat_req["tools"] = rewrite_web_tools(original_tools, names)
            choice = chat_req.get("tool_choice")
            choice_kind = choice.get("type") if isinstance(choice, dict) else None
            web_disabled_by_choice = (str(choice_kind or choice or "").strip().lower() == "none")
            anthropic_forced = (choice["function"]["name"]
                                if web_request and choice_kind == "function" else None)
            ready_names = names
            if web_request:
                ready_names = {name for name, uses in web_request.limits.items() if uses > 0}
                # A named client tool stops the request. A named web tool can
                # still be followed by other hosted tools on later rounds.
                if anthropic_forced and anthropic_forced not in names and not web_request.resume:
                    ready_names.clear()
            web_config = (None if web_request and web_disabled_by_choice else
                          qoder_webtools.backend_config(_p().ACCOUNTS_DIR,
                              ready=not (web_request and web_request.resume), names=ready_names))
            forced_web = (qoder_webtools.WEB_SEARCH_NAME if choice_kind in qoder_webtools.SEARCH_DECL_TYPES
                          else qoder_webtools.WEB_FETCH_NAME if choice_kind in qoder_webtools.FETCH_DECL_TYPES
                          else None)
            if forced_web in names:
                chat_req["tool_choice"] = {"type": "function", "function": {"name": forced_web}}
            normalize_tool_choice(chat_req)
            translate_max_completion_tokens(chat_req)
        except (ValueError, TypeError) as exc:
            if web_request:
                return self._json(400, qoder_anthropic_web.error_body(400, str(exc)))
            return self._error(400, "invalid web request: %s" % exc, "invalid_request_error")
        chat_req["stream"] = False
        if ordinary_names and "parallel_tool_calls" not in payload:
            chat_req["parallel_tool_calls"] = False
        disable_parallel = (web_request and isinstance(payload.get("tool_choice"), dict)
                            and payload["tool_choice"].get("disable_parallel_tool_use") is True)
        if disable_parallel:
            chat_req["parallel_tool_calls"] = False
        requested_tool = chat_req.get("tool_choice")
        forced_web = requested_tool if isinstance(requested_tool, str) and requested_tool in names else None
        forced_tool = anthropic_forced if web_request else forced_web
        required_tool = web_request and not forced_tool and requested_tool == "required"
        tokens_left = int(chat_req["max_tokens"]) if web_request else None
        if not web_request:
            self._apply_context_header(chat_req)
        model = str(chat_req.get("model") or "")
        # issue #131-2: authorise before inference, independent of protocol/tools.
        _blocked = self._model_precheck(model, self._request_realm())
        if _blocked:
            if web_request:
                return self._json(400, qoder_anthropic_web.error_body(400, _blocked))
            return self._error(400, _blocked, "invalid_request_error")
        web_output = (qoder_web_response.ResponsesWebOutput(
            dict(payload, tools=declared_tools, parallel_tool_calls=chat_req["parallel_tool_calls"]),
            model, evidence, self._sse_begin if want_stream else None,
            self._sse_write if want_stream else None) if is_responses else None)
        if is_responses:
            web_output.start()
        elif web_request:
            web_output = qoder_anthropic_web.WebOutput(
                web_request, model, thinking_mode,
                self._sse_begin if want_stream else None, self._sse_write if want_stream else None)

        def fail(status, message, kind="upstream_error"):
            if web_output and web_output.started:
                web_output.fail(message, status)
                return None
            if web_request:
                status = _client_error_status(status, kind)
                return self._json(status, qoder_anthropic_web.error_body(status, message))
            return self._error(status, message, kind)

        session_key = extract_session_key(self.headers, chat_req if web_request else payload)
        messages = list(chat_req.get("messages") or [])
        realm = self._request_realm()
        usage_ctx = {"tenant_scope": self._key_id_for_usage(), "_key_entry": getattr(self, "key_entry", None)}
        obj = None
        rounds = 0
        calls_used = 0
        _acc = {}
        _details = {"prompt_tokens_details": {}, "completion_tokens_details": {}}
        all_names = names | ordinary_names
        round_limit = max(1, _px("WEB_TOOLS_MAX_ROUNDS", WEB_TOOLS_MAX_ROUNDS))
        resume = web_request.resume if web_request else None
        content_emitted = False
        if web_request and forced_tool and forced_tool not in all_names:
            return fail(400, "tool_choice names an undeclared tool", "invalid_request_error")

        def web_error(name, arguments):
            if calls_used >= call_limit:
                return "max_uses_exceeded"
            params = qoder_web_response.parse_arguments(arguments)
            if name == qoder_webtools.WEB_SEARCH_NAME:
                query = params.get("query")
                if not isinstance(query, str) or not query.strip():
                    return "invalid_tool_input"
            else:
                url = params.get("url")
                if not isinstance(url, str) or not url.strip():
                    return "invalid_tool_input"
            return web_request.unavailable(name, params) if web_request else None

        def count_web(name):
            nonlocal calls_used
            calls_used += 1
            if web_request:
                web_request.usage[name] = web_request.usage.get(name, 0) + 1

        def execute_web(name, arguments, account, error):
            if error:
                message = "web tool budget exhausted" if not web_request and error == "max_uses_exceeded" else error
                return (json.dumps({"error": message}),
                        {"ok": False, "error_code": error})
            count_web(name)
            observed = []
            try:
                result = qoder_webtools.run_tool(name, arguments, account=account,
                    context=evidence, on_result=observed.append, config=web_config)
            except Exception:
                # Response writes happen in the caller. A socket failure here
                # belongs to the tool backend, not the client's HTTP connection.
                result = json.dumps({"error": "web tool execution failed"})
            return result, observed[-1] if observed else {"ok": False}

        if resume:
            account = resume.account
            rounds = resume.rounds
            if rounds > round_limit:
                return fail(400, "pending web tools exceed the current round limit")
            relevant_names = {block["name"] for block in resume.blocks}
            if rounds < round_limit and sum(resume.usage.values()) < call_limit:
                relevant_names.update(name for name, limit in web_request.limits.items()
                                      if resume.usage.get(name, 0) < limit)
            operational = qoder_webtools.operational_config
            if web_disabled_by_choice or operational(web_config, relevant_names) != operational(resume.config, relevant_names):
                return fail(400, "pending web tools require unchanged web settings")
            tokens_left = min(tokens_left, resume.tokens_left)
            web_request.used_before = resume.usage
            calls_used = sum(resume.usage.values())
            pending = {"role": "assistant", "content": "", "tool_calls": []}
            tool_results = []
            output_blocks = []
            # Cache completed calls of this batch so concurrent continuations do not
            # re-run search before receiving their own synthesis response.
            with resume.lock:
                if _p().POOL is not None:
                    if _p().POOL.get(account.uid) is not account or not account.enabled:
                        return fail(403, "pending web tool account is no longer available")
                    try:
                        _route_names = _model_names_for_gate(
                            model, realm=realm, include_raw_on_resolve=False)
                        route = qoder_routing.resolve(
                            _p().ACCOUNTS_DIR, list(_p().POOL.accounts), model,
                            key=usage_ctx["_key_entry"] or {}, explicit_realm=realm,
                            model_names=_route_names)
                        allowed = route["allowed_uids"]
                        live_realm = _inference_realm(model, route["realm"], allowed)
                    except (ValueError, UpstreamStatus):
                        return fail(403, "pending web tool account is outside routing scope")
                    if live_realm != account.realm or (allowed is not None and account.uid not in allowed):
                        return fail(403, "pending web tool account is outside routing scope")
                    if not account.ready(model=model):
                        return fail(403, "pending web tool account is no longer available")
                realm = account.realm
                self.realm_used = realm
                tool_account = copy.copy(account)
                if resume.account_identity(tool_account) != resume.identity:
                    return fail(409, "pending web tool account credentials changed")
                for index, block in enumerate(resume.blocks):
                    name, arguments = block["name"], block["input"]
                    if index < len(resume.results):
                        result, observed, admitted = resume.results[index]
                        if admitted:
                            count_web(name)
                        observed = evidence.observe(name, observed)
                        if name == qoder_webtools.WEB_SEARCH_NAME and observed.get("ok"):
                            result = qoder_webtools.format_search_result(observed)
                    else:
                        error = web_error(name, arguments)
                        result, observed = execute_web(name, arguments, tool_account, error)
                        resume.results.append((result, observed, error is None))
                    pending["tool_calls"].append({"id": block["id"], "type": "function",
                        "function": {"name": name, "arguments": json.dumps(arguments, ensure_ascii=False)}})
                    tool_results.append({"role": "tool", "tool_call_id": block["id"], "content": result})
                    output_blocks.append((block, observed))
            for block, observed in output_blocks:
                web_output.tool_result(block, observed)
            insert_at = len(messages) - 1 if messages and messages[-1].get("role") == "user" else len(messages)
            messages[insert_at:insert_at] = [pending] + tool_results
        # Reserve a synthesis turn after the last allowed tool round. Previously
        # the last tool results were discarded and its pending calls leaked out.
        for turn in range(round_limit + 1):
            req = dict(chat_req, messages=messages)
            first = turn == 0 and resume is None
            no_web = rounds >= round_limit or calls_used >= call_limit or web_disabled_by_choice
            if web_request:
                req["max_tokens"] = tokens_left
            if web_request and web_disabled_by_choice:
                req.update(tools=[], tool_choice="none")
            elif no_web:
                req["tools"] = [t for t in (req.get("tools") or [])
                                if _tool_declared_name(t) not in names]
                req["tool_choice"] = ("none" if web_disabled_by_choice
                                      or not req["tools"] else "auto")
            elif not first:
                # A required/forced search applies to the first turn, not forever.
                req["tool_choice"] = "auto"
            if web_request and not web_disabled_by_choice:
                used = web_request.used_before
                current = web_request.usage
                req["tools"] = [t for t in (req.get("tools") or [])
                                if _tool_declared_name(t) not in names or
                                used.get(_tool_declared_name(t), 0) + current.get(_tool_declared_name(t), 0)
                                < web_request.limits[_tool_declared_name(t)]]
            round_names = ({_tool_declared_name(t) for t in (req.get("tools") or [])}
                           if web_request else all_names)
            if first and forced_tool and (web_request or not no_web):
                # Qoder accepts schemas but has no wire-level tool_choice. Hide
                # other choices on the first round and verify the returned call.
                req["tools"] = [t for t in req["tools"] if _tool_declared_name(t) == forced_tool]
                if not req["tools"]:
                    return fail(400, "the requested tool is unavailable", "invalid_request_error")
                req["tool_choice"] = forced_tool
            elif first and required_tool:
                if not req["tools"]:
                    return fail(400, "tool_choice any requires an available tool", "invalid_request_error")
                req["tool_choice"] = "required"
            try:
                resp, account, _ = open_upstream(
                    req, target_realm=realm, usage_ctx=usage_ctx,
                    session_key=session_key, **({"only_account": resume.account} if resume else {}))
            except qoder_traffic_guard.TrafficGuardRejected as exc:
                if web_output and web_output.started:
                    return fail(429, "本地并发保护已达上限，请稍后重试", "rate_limit_error")
                _ra = max(1, int(getattr(exc, "retry_after", 2) or 2))
                if web_request:
                    return self._json(429, qoder_anthropic_web.error_body(429, "local concurrency limit reached"),
                                      extra_headers={"Retry-After": _ra})
                return self._error(429, "本地并发保护已达上限，请稍后重试: %s" % exc.detail,
                                   "rate_limit_error", retry_after=_ra)
            except _p().RateLimited as exc:
                if web_output and web_output.started:
                    return fail(429, "upstream rate limit reached")
                if web_request:
                    return self._json(429, qoder_anthropic_web.error_body(429, "upstream rate limit reached"),
                                      extra_headers={"Retry-After": max(1, int(exc.wait or 60))})
                return self._rate_limited(exc)
            except urllib.error.HTTPError as exc:
                detail = getattr(exc, "qoder_detail", "") or ""
                msg, etype = friendly_upstream_error(exc.code, detail)
                return fail(exc.code, msg, etype)
            except UpstreamStatus as exc:
                status = _to_int_status(exc.status)
                msg, etype = friendly_upstream_error(status, exc.detail)
                return fail(status, msg, etype)
            except Exception:
                return fail(502, "upstream request failed")
            self.realm_used = usage_ctx.get("realm") or realm or ""
            _round_t0 = time.time()
            try:
                with resp:
                    obj = aggregate_stream(resp, model, holder={
                        "usage": None, "_hosted_web_fail_on_inner_error": True},
                        allowed_names=round_names, require_terminal=True)
            except UpstreamStatus as exc:
                code = _to_int_status(exc.status)
                if _is_upstream_model_rejection(code, exc.detail):
                    msg, kind = friendly_upstream_error(code, exc.detail)
                    return fail(code, msg, kind)
                return fail(502, "upstream stream failed")
            except Exception:
                # This block only consumes the upstream body. Socket errors
                # here are source failures. Client write errors propagate.
                return fail(502, "upstream stream failed")
            _u = obj.get("usage") or {}
            if _u:
                try:
                    round_trace = dict(usage_ctx)
                    round_trace["protocol"] = (
                        "openai_responses" if is_responses
                        else ("anthropic" if web_request else "openai_chat")
                    )
                    _capture_chat_obj_trace(obj, round_trace)
                    record_usage(model, _u, stream=want_stream,
                                 elapsed_ms=int((time.time() - _round_t0) * 1000),
                                 account=account.uid if account else None,
                                 effort=usage_ctx.get("effort"),
                                 effort_requested=usage_ctx.get("effort_requested"),
                                 key_id=self._key_id_for_usage(),
                                 realm_reason=usage_ctx.get("realm_reason", ""),
                                 session_trace=round_trace)
                except Exception as exc:
                    log("web tools: record_usage failed: %s" % exc,
                        level="WARN", tag="webtools")
                for key in ("prompt_tokens", "completion_tokens", "total_tokens", "cached_tokens",
                            "credits", "credit", "original_credits"):
                    if _u.get(key) is not None:
                        try:
                            value = float(_u[key]) if key in ("credits", "credit", "original_credits") else int(_u[key])
                            _acc[key] = _acc.get(key, 0) + value
                        except (TypeError, ValueError):
                            pass
                for key, details in _details.items():
                    for name, value in (_u.get(key) or {}).items():
                        if type(value) is int:
                            details[name] = details.get(name, 0) + value
            choice = (obj.get("choices") or [{}])[0]
            msg = choice.get("message") or {}
            if web_request:
                reported_output = _u.get("completion_tokens")
                if "completion_tokens" in _u and (type(reported_output) is not int
                                                     or not 0 <= reported_output <= tokens_left):
                    return fail(502, "upstream output usage is outside the remaining token budget")
                tokens_left -= qoder_anthropic_web.completion_tokens(_u, msg)
            if choice.get("finish_reason") == "content_filter":
                msg.pop("tool_calls", None)
                break
            all_calls = msg.get("tool_calls") or []
            if web_request and web_disabled_by_choice and all_calls:
                return fail(502, "upstream returned a tool call when tool_choice is none")
            if disable_parallel and len(all_calls) > 1:
                return fail(502, "upstream returned parallel tool calls with parallel tool use disabled")
            declared_calls = [call for call in all_calls
                              if (call.get("function") or {}).get("name") in round_names]
            if len(declared_calls) != len(all_calls):
                if choice.get("finish_reason") != "length":
                    return fail(502, "upstream returned an undeclared tool call")
                all_calls = declared_calls
                msg["tool_calls"] = all_calls
            if first and forced_tool and (web_request or not no_web):
                matching = [c for c in all_calls if c["function"]["name"] == forced_tool]
                if choice.get("finish_reason") == "length":
                    if web_request and len(matching) != len(all_calls):
                        all_calls = msg["tool_calls"] = matching
                elif not matching or len(matching) != len(all_calls):
                    kind = "tool" if web_request else "hosted web tool"
                    return fail(502, "upstream did not call the requested " + kind)
            if first and required_tool and not all_calls and choice.get("finish_reason") != "length":
                return fail(502, "upstream did not call a required tool")
            calls = [c for c in all_calls if (c.get("function") or {}).get("name") in names]
            if not calls:
                break
            if web_request and tokens_left <= 0:
                choice["finish_reason"] = "length"
            if choice.get("finish_reason") == "length":
                client_calls = [c for c in all_calls if (c.get("function") or {}).get("name") not in names]
                if client_calls:
                    msg["tool_calls"] = client_calls
                else:
                    msg.pop("tool_calls", None)
                break
            if no_web:
                return fail(502, "upstream requested a disabled web tool")
            client_calls = [call for call in all_calls if call not in calls]
            rounds += 1
            if client_calls and web_request:
                client_ids = {call.get("id") for call in client_calls}
                if None in client_ids or "" in client_ids or len(client_ids) != len(client_calls):
                    return fail(502, "upstream client tool calls require unique IDs")
                deferred = web_request.defer(calls, client_calls, account, web_config,
                                             rounds=rounds, tokens_left=tokens_left)
                web_output.tool_round(obj, names, deferred)
                content_emitted = True
                choice["finish_reason"] = "tool_calls"
                break
            if web_request:
                web_output.tool_round(obj, names)
            log("web tools: round %d, %d call(s) -> gateway execution" % (rounds, len(calls)), tag="webtools")
            assistant = {"role": "assistant", "content": msg.get("content") or "", "tool_calls": calls}
            if msg.get("reasoning_content"):
                assistant["reasoning_content"] = msg["reasoning_content"]
            messages.append(assistant)
            for call in calls:
                fn = call.get("function") or {}
                name, arguments = fn.get("name"), fn.get("arguments")
                error_code = web_error(name, arguments)
                index = web_output.tool_start(name, arguments, executing=error_code is None) if web_output else None
                result, observed = execute_web(name, arguments, account, error_code)
                if web_output:
                    web_output.tool_done(index, observed)
                messages.append({"role": "tool", "tool_call_id": call.get("id") or "", "content": result})
            if client_calls:
                msg["tool_calls"] = client_calls
                choice["finish_reason"] = "tool_calls"
                break
        obj = copy.deepcopy(obj or {"choices": [{"index": 0, "message": {"role": "assistant", "content": ""}, "finish_reason": "stop"}]})
        if _acc:
            _usage = dict(obj.get("usage") or {})
            _usage.update(_acc)
            _usage.update({k: v for k, v in _details.items() if v})
            obj = dict(obj, usage=_usage)
        if web_request:
            message = web_output.finish(obj, content_emitted=content_emitted)
            return None if want_stream else self._json(200, message)
        for choice in obj.get("choices") or []:
            message = choice.get("message") or {}
            if isinstance(message.get("content"), str):
                message["content"] = evidence.render(message["content"])
                citations = evidence.annotations(message["content"])
                if citations:
                    message["annotations"] = [{"type": "url_citation", "url_citation": {
                        k: v for k, v in citation.items() if k != "type"}} for citation in citations]
        if is_responses:
            custom_names = custom_tool_names(declared_tools)
            tool_ns = chat_req.get("_qd_tool_ns") or {}
            if not want_stream:
                return self._json(200, web_output.enhance(chat_to_response(obj, model,
                    custom_names=custom_names, ns_map=tool_ns, allowed_names=all_names)))
            frames = stream_responses_events(_chat_chunks_iter(obj, model), model, {
                "usage": obj.get("usage"), "resolved_model": obj.get("resolved_model"),
                "custom_names": custom_names, "tool_ns": tool_ns, "allowed_names": all_names,
            })
            web_output.stream_final(clean_responses_frame(frame) for frame in frames)
            return
        obj["model"] = _chat_display_model(obj.get("model"), usage_ctx)
        if not want_stream:
            return self._json(200, obj)
        self._sse_begin()
        for frame in _chat_chunks_iter(obj, model, chat_display=True):
            self._sse_write(frame)
        self._sse_write(b"data: [DONE]\n\n")
