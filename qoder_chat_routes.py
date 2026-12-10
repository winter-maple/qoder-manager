"""OpenAI Chat Completions & Model Discovery routes mixin for Handler.

Extracted from ``qoder_proxy.py`` so ``/v1/models``, ``/v1/models/refresh``,
and ``/v1/chat/completions`` (both streaming SSE with in-stream envelope retry
and non-streaming aggregation) live in a dedicated, cohesive inference module.

Zero external dependencies (Python standard library only).
"""

import json
import time
import urllib.error

import qoder_catalog
import qoder_traffic_guard
from qoder_runtime import get_runtime


class ChatRoutesMixin(object):
    """OpenAI-compatible ``/v1/models`` and ``/v1/chat/completions`` endpoints."""

    def _handle_models_refresh_get(self):
        r = get_runtime()
        if not self._authorized():
            return
        req_realm = self._request_realm() or r.CURRENT_REALM
        with r._lock:
            r._models_cache.pop(req_realm, None)
        try:
            live = r.read_dynamic_models(realm=req_realm)
        except Exception as exc:
            return self._error(502, "model refresh failed: %s" % exc)
        if not live:
            return self._json(
                200,
                {
                    "ok": False,
                    "realm": req_realm,
                    "error": "upstream returned no models (check account/network)",
                },
            )
        r._save_models_cache(req_realm, live)
        entries = r.merge_catalog(live, realm=req_realm)
        r._register_live_names(entries)
        with r._lock:
            r._models_cache[req_realm] = {"at": time.time(), "data": entries}
            r._offline_models_cache.pop(req_realm, None)
        visible = self._filter_models_for_request(
            [r.model_entry(mid, meta, realm=req_realm) for mid, meta in entries]
        )
        return self._json(
            200,
            {
                "ok": True,
                "realm": req_realm,
                "count": len(visible),
                "ids": [item["upstream_key"] for item in visible],
            },
        )

    def _handle_models_get(self, query):
        r = get_runtime()
        if not self._authorized():
            return
        bound_realm = self._key_realm()
        req_realm = self._request_realm() or r.CURRENT_REALM
        merge = str((query.get("merge_realms") or [""])[0]).lower() in ("1", "true", "yes", "on")
        if merge and not bound_realm:
            try:
                merged = r.fetch_models_merged()
            except Exception as exc:
                return self._error(502, str(exc))
            data = self._filter_models_for_request(
                [r.model_entry(mid, meta, realm=rm) for mid, meta, rm in merged]
            )
            return self._json(
                200,
                {
                    "object": "list",
                    "data": data,
                    "realm": "all",
                    "merged": True,
                    "realms": ["cn", "intl"],
                },
            )
        try:
            entries = r.fetch_models(realm=req_realm)
        except Exception as exc:
            return self._error(502, str(exc))
        data = self._filter_models_for_request(
            [r.model_entry(mid, meta, realm=req_realm) for mid, meta in entries]
        )
        try:
            catalog_source = qoder_catalog.snapshot_source(req_realm)
        except Exception as exc:
            catalog_source = "unknown"
            r.log("catalog source probe failed: %s" % exc, level="WARN")
        return self._json(
            200,
            {
                "object": "list",
                "data": data,
                "realm": req_realm or r.CURRENT_REALM,
                "catalog_source": catalog_source,
            },
        )

    def _handle_chat_completions(self, payload):
        r = get_runtime()
        r.normalize_tool_choice(payload)
        r.normalize_tools(payload)
        r.translate_max_completion_tokens(payload)
        model = payload.get("model") or "auto"
        payload.setdefault("stream", False)
        want_stream = bool(payload.get("stream"))
        session_key = r.extract_session_key(self.headers, payload)
        fp = r.prompt_fingerprint(payload.get("messages"))
        t_start = time.time()
        effort, intent = r.reasoning_request(payload)
        self._apply_context_header(payload)
        r.log(
            "chat: model=%r client_effort=%r reasoning_intent=%s stream=%s msgs=%d"
            % (
                str(model)[:120],
                effort,
                intent,
                want_stream,
                len(payload.get("messages") or []),
            )
        )
        account = None
        usage_ctx = {
            "tenant_scope": self._key_id_for_usage(),
            "_key_entry": getattr(self, "key_entry", None),
            "protocol": "openai_chat",
        }
        try:
            req_realm = self._request_realm()
            blocked = self._model_precheck(model, req_realm)
            if blocked:
                return self._error(400, blocked, "invalid_request_error")
            upstream, account, _ = r.open_upstream(
                payload,
                session_key=session_key,
                target_realm=req_realm,
                usage_ctx=usage_ctx,
            )
            self.realm_used = usage_ctx.get("realm") or req_realm
            self.realm_reason = usage_ctx.get("realm_reason") or ""
        except qoder_traffic_guard.TrafficGuardRejected as exc:
            return self._error(
                429,
                "本地并发保护已达上限，请稍后重试: %s" % exc.detail,
                "rate_limit_error",
                retry_after=exc.retry_after,
            )
        except r.UpstreamQueued as exc:
            _msg, _et = r.friendly_upstream_error(503, exc.detail)
            if not want_stream or r.queue_mode() != "visible":
                return self._error(503, _msg, _et, retry_after=exc.retry_after)
            self._sse_begin()
            _q0 = time.time()

            def _emit_q(kind, info):
                info = dict(info or {})
                info["model"] = model
                if kind == "queue":
                    self._queue_notice("chat", info)
                else:
                    self._queue_error_frame(
                        "chat",
                        info.get("message") or _msg,
                        info.get("waited_seconds") or int(time.time() - _q0),
                        info.get("budget_seconds") or r.QUEUE_WAIT_BUDGET_SECS,
                    )

            _got = r.visible_queue_acquire(
                exc,
                lambda: r.open_upstream(
                    payload,
                    session_key=session_key,
                    target_realm=req_realm,
                    usage_ctx=usage_ctx,
                ),
                _emit_q,
                started=_q0,
            )
            if _got is None:
                self._sse_end()
                return
            upstream, account, _ = _got
            self.realm_used = usage_ctx.get("realm") or req_realm
            self.realm_reason = usage_ctx.get("realm_reason") or ""
        except r.RateLimited as exc:
            r.record_error(
                model,
                429,
                exc.detail[:200],
                elapsed_ms=int((time.time() - t_start) * 1000),
                stream=want_stream,
                account=account.uid if account else None,
                key_id=self._key_id_for_usage(),
                session_trace=usage_ctx,
            )
            return self._rate_limited(exc)
        except r.UpstreamStatus as exc:
            _code = r._to_int_status(exc.status)
            r.record_error(
                model,
                _code,
                exc.detail,
                elapsed_ms=int((time.time() - t_start) * 1000),
                stream=want_stream,
                account=account.uid if account else None,
                key_id=self._key_id_for_usage(),
                session_trace=usage_ctx,
            )
            _msg, _etype = r.friendly_upstream_error(_code, exc.detail)
            return self._error(_code, _msg, _etype)
        except urllib.error.HTTPError as exc:
            detail = getattr(exc, "qoder_detail", "")
            if not detail:
                try:
                    detail = exc.read(600).decode("utf-8", "replace")
                except Exception:
                    detail = ""
            r.record_error(
                model,
                exc.code,
                detail,
                elapsed_ms=int((time.time() - t_start) * 1000),
                stream=want_stream,
                account=account.uid if account else None,
                key_id=self._key_id_for_usage(),
                session_trace=usage_ctx,
            )
            msg, etype = r.friendly_upstream_error(exc.code, detail)
            return self._error(exc.code, msg, etype)
        except Exception as exc:
            message = str(exc)
            r.record_error(
                model,
                502,
                message,
                elapsed_ms=int((time.time() - t_start) * 1000),
                stream=want_stream,
                account=account.uid if account else None,
                key_id=self._key_id_for_usage(),
                session_trace=usage_ctx,
            )
            if message.startswith("no usable account"):
                return self._error(503, message + " - add or enable one at the dashboard (/)")
            return self._error(502, "upstream unreachable: %s" % exc)

        with upstream:
            holder = {"usage": None}
            if want_stream:
                committed = bool(getattr(self, "_chunked", False))
                emitted = False
                first_ms = None

                def _commit():
                    nonlocal committed
                    if not committed:
                        self._sse_begin()
                        committed = True

                def _heartbeat(data):
                    if not committed:
                        _commit()
                    self._sse_write(data)

                attempts = 0
                cur = upstream
                pump_exc = None
                fast_queue, fast_wait = False, 0
                _switched71 = False
                try:
                    while True:
                        try:
                            for line in r.sse_with_heartbeat(
                                r.recover_leaked_tool_calls(
                                    r.iter_inner_sse(cur, holder=holder, chat_display=True),
                                    allowed_names=r._tool_names_from_payload(payload),
                                    audit=usage_ctx,
                                ),
                                _heartbeat,
                                on_cancel=lambda _c=cur: r._abort_upstream(_c),
                            ):
                                if first_ms is None:
                                    first_ms = int((time.time() - t_start) * 1000)
                                _commit()
                                emitted = True
                                self._sse_write(line)
                            break
                        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                            r.record_error(
                                model,
                                499,
                                "client disconnected while writing SSE",
                                elapsed_ms=int((time.time() - t_start) * 1000),
                                stream=True,
                                account=account.uid if account else None,
                                key_id=self._key_id_for_usage(),
                                session_trace=usage_ctx,
                            )
                            return
                        except r.UpstreamStatus as exc:
                            r._handle_envelope_account_cooldown(
                                account, exc, model=model, session_key=session_key
                            )
                            _q_wait = r._envelope_queue_wait(exc)
                            if _q_wait > 0 and r.queue_mode() == "fast" and not committed and not emitted:
                                pump_exc, fast_queue, fast_wait = exc, True, _q_wait
                                break
                            if r.should_retry_envelope(exc, emitted, attempts, usage_ctx=usage_ctx):
                                attempts += 1
                                r.log(
                                    "chat in-stream envelope status %s on "
                                    "model '%s' (try %d/%d), reopening upstream"
                                    % (
                                        exc.status,
                                        model,
                                        min(attempts + 1, r._queue_budget()),
                                        r._queue_budget(),
                                    ),
                                    level="WARN",
                                    tag="chat",
                                )
                                try:
                                    cur.close()
                                except Exception:
                                    pass
                                _notice = None
                                if _q_wait > 0 and r.queue_mode() == "visible":
                                    _notice = {
                                        "queued": True,
                                        "waited_seconds": int(time.time() - t_start),
                                        "wait_seconds": int(_q_wait),
                                        "budget_seconds": r.QUEUE_WAIT_BUDGET_SECS,
                                        "message": r.QUEUE_MSG_WAIT_ZH % int(time.time() - t_start),
                                    }
                                if _notice is not None:
                                    _commit()
                                if not self._wait_for_upstream_retry(
                                    r._envelope_retry_wait(exc, attempts), info=_notice
                                ):
                                    r.record_error(
                                        model,
                                        499,
                                        "client disconnected while waiting in queue",
                                        elapsed_ms=int((time.time() - t_start) * 1000),
                                        stream=True,
                                        account=account.uid if account else None,
                                        key_id=self._key_id_for_usage(),
                                        session_trace=usage_ctx,
                                    )
                                    return
                                try:
                                    cur2, account, _ = r.open_upstream(
                                        payload,
                                        session_key=session_key,
                                        target_realm=req_realm,
                                        usage_ctx=usage_ctx,
                                        **(
                                            {"only_account": account}
                                            if r._is_image_conversion_timeout(exc.detail)
                                            else {}
                                        ),
                                    )
                                except Exception as rex:
                                    r.log("chat reopen failed: %s" % str(rex)[:160], level="WARN")
                                    pump_exc = exc
                                    break
                                cur = cur2
                                continue
                            _alt71 = (
                                ""
                                if (req_realm or self.headers.get("X-Realm"))
                                else r._alt_realm_ready(usage_ctx.get("realm") or req_realm, model)
                            )
                            if r._envelope_queue_wait(exc) > 0 and _alt71 and not _switched71:
                                r.log(
                                    "queue exhausted -> failing over to %s (issue #71)" % _alt71,
                                    level="WARN",
                                    tag="chat",
                                )
                                _switched71 = True
                                try:
                                    cur.close()
                                except Exception:
                                    pass
                                try:
                                    cur2, account, _ = r.open_upstream(
                                        payload,
                                        session_key=session_key,
                                        target_realm=_alt71,
                                        usage_ctx=usage_ctx,
                                    )
                                except Exception as rex:
                                    r.log(
                                        "cross-realm reopen failed: %s" % str(rex)[:120],
                                        level="WARN",
                                    )
                                    pump_exc = r._as_rate_limited_for_queue(exc, model)
                                    break
                                cur = cur2
                                continue
                            pump_exc = r._as_rate_limited_for_queue(exc, model)
                            break
                finally:
                    if cur is not upstream:
                        try:
                            cur.close()
                        except Exception:
                            pass
                if pump_exc is not None:
                    exc = pump_exc
                    if fast_queue and not committed:
                        r.record_error(
                            model,
                            503,
                            exc.detail,
                            elapsed_ms=int((time.time() - t_start) * 1000),
                            stream=True,
                            account=account.uid if account else None,
                            key_id=self._key_id_for_usage(),
                            session_trace=usage_ctx,
                        )
                        _msg, _et = r.friendly_upstream_error(503, exc.detail)
                        return self._error(503, _msg, _et, retry_after=int(fast_wait))
                    _cst = r._exc_http_status(exc, 429)
                    wall = int((time.time() - t_start) * 1000)
                    r.record_error(
                        model,
                        _cst,
                        exc.detail,
                        elapsed_ms=wall,
                        stream=True,
                        account=account.uid if account else None,
                        key_id=self._key_id_for_usage(),
                        session_trace=usage_ctx,
                    )
                    msg, etype = r.friendly_upstream_error(r._to_int_status(_cst), exc.detail)
                    if not committed:
                        return self._error(
                            r._to_int_status(_cst),
                            msg,
                            etype,
                            retry_after=(
                                getattr(exc, "wait", None) or getattr(exc, "retry_after", None)
                            ),
                        )
                    err = json.dumps(
                        {
                            "error": {
                                "message": msg,
                                "type": etype,
                                "code": r._client_error_status(_cst, etype),
                            }
                        },
                        ensure_ascii=False,
                    )
                    try:
                        self._sse_write(("data: %s\n\n" % err).encode("utf-8"))
                        self._sse_write(b"data: [DONE]\n\n")
                    except Exception:
                        pass
                    self._sse_end()
                    return
                if not emitted:
                    r.record_error(
                        model,
                        502,
                        "empty upstream stream",
                        elapsed_ms=int((time.time() - t_start) * 1000),
                        stream=True,
                        account=account.uid if account else None,
                        key_id=self._key_id_for_usage(),
                        session_trace=usage_ctx,
                    )
                    if not committed:
                        return self._error(502, r.EMPTY_UPSTREAM_STREAM_MESSAGE, "server_error")
                    err = json.dumps(
                        {"error": {"message": "empty upstream stream", "type": "server_error"}}
                    )
                    self._sse_write(("data: %s\n\n" % err).encode("utf-8"))
                    self._sse_write(b"data: [DONE]\n\n")
                    self._sse_end()
                    return
                self._sse_write(b"data: [DONE]\n\n")
                wall = int((time.time() - t_start) * 1000)
                usage_ctx["protocol"] = "openai_chat"
                r.record_usage(
                    model,
                    holder.get("usage"),
                    stream=True,
                    elapsed_ms=wall,
                    ttft_ms=first_ms,
                    gen_ms=(wall - first_ms) if first_ms is not None else None,
                    fp=fp,
                    account=account.uid,
                    effort=usage_ctx.get("effort"),
                    effort_requested=usage_ctx.get("effort_requested"),
                    key_id=self._key_id_for_usage(),
                    realm_reason=usage_ctx.get("realm_reason", ""),
                    session_trace=usage_ctx,
                )
                self._sse_end()
                return

            try:
                result, account = r.aggregate_with_envelope_retry(
                    upstream,
                    payload,
                    session_key,
                    req_realm,
                    model,
                    holder,
                    account,
                    usage_ctx=usage_ctx,
                )
            except r.RateLimited as exc:
                r.record_error(
                    model,
                    429,
                    exc.detail,
                    elapsed_ms=int((time.time() - t_start) * 1000),
                    stream=want_stream,
                    account=account.uid if account else None,
                    key_id=self._key_id_for_usage(),
                    session_trace=usage_ctx,
                )
                msg, etype = r.friendly_upstream_error(429, exc.detail)
                return self._error(429, msg, etype, retry_after=getattr(exc, "wait", None))
            except r.UpstreamStatus as exc:
                r.record_error(
                    model,
                    exc.status,
                    exc.detail,
                    elapsed_ms=int((time.time() - t_start) * 1000),
                    stream=want_stream,
                    account=account.uid if account else None,
                    key_id=self._key_id_for_usage(),
                    session_trace=usage_ctx,
                )
                code = exc.status if str(exc.status).isdigit() else 502
                try:
                    code = int(code)
                except Exception:
                    code = 502
                if code < 400 or code > 599:
                    code = 502
                msg, etype = r.friendly_upstream_error(r._to_int_status(exc.status), exc.detail)
                return self._error(code, msg, etype)
            except Exception as exc:
                r.record_error(
                    model,
                    502,
                    str(exc),
                    elapsed_ms=int((time.time() - t_start) * 1000),
                    stream=want_stream,
                    account=account.uid if account else None,
                    key_id=self._key_id_for_usage(),
                    session_trace=usage_ctx,
                )
                return self._error(502, "upstream stream error: %s" % exc)
            if r._is_empty_upstream(holder):
                r.record_error(
                    model,
                    502,
                    "empty upstream stream",
                    elapsed_ms=int((time.time() - t_start) * 1000),
                    stream=False,
                    account=account.uid if account else None,
                    key_id=self._key_id_for_usage(),
                    session_trace=usage_ctx,
                )
                return self._error(502, r.EMPTY_UPSTREAM_STREAM_MESSAGE, "server_error")
            wall = int((time.time() - t_start) * 1000)
            r._capture_chat_obj_trace(result, usage_ctx)
            usage_ctx["protocol"] = "openai_chat"
            first_at = result.get("first_chunk_at")
            first_ms = int((first_at - t_start) * 1000) if first_at else None
            r.record_usage(
                model,
                result.get("usage"),
                stream=False,
                elapsed_ms=wall,
                ttft_ms=first_ms,
                gen_ms=(wall - first_ms) if first_ms is not None else None,
                fp=fp,
                account=account.uid,
                effort=usage_ctx.get("effort"),
                effort_requested=usage_ctx.get("effort_requested"),
                key_id=self._key_id_for_usage(),
                realm_reason=usage_ctx.get("realm_reason", ""),
                session_trace=usage_ctx,
            )
            result["model"] = r._chat_display_model(result.get("model"), usage_ctx)
            return self._json(200, result)
