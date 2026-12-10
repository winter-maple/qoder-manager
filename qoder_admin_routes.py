"""Control-plane HTTP route mixin (settings, panel auth, admin, diagnostics, accounts).

Extracted from qoder_proxy.py. Handler inherits AdminRoutesMixin so all
management endpoints remain native Handler methods while keeping qoder_proxy.py
focused on core transport and dispatch.
"""
import os
import random
import re
import sys
import time
import urllib.error

import qoder_accounts
import qoder_activity
import qoder_admin
import qoder_catalog
import qoder_routing
import qoder_settings

from qoder_tool_recovery import UpstreamStatus


def _p():
    mod = sys.modules.get("qoder_proxy")
    if mod is None:
        import qoder_proxy as mod
    return mod


def _default_test_model(*args, **kwargs):
    return _p()._default_test_model(*args, **kwargs)

def _finish_login_slot(*args, **kwargs):
    return _p()._finish_login_slot(*args, **kwargs)

def _friendly_net_error(*args, **kwargs):
    return _p()._friendly_net_error(*args, **kwargs)

def _is_loopback(*args, **kwargs):
    return _p()._is_loopback(*args, **kwargs)

def _iter_usage_rows_window(*args, **kwargs):
    return _p()._iter_usage_rows_window(*args, **kwargs)

def _quota_cooldown(*args, **kwargs):
    return _p()._quota_cooldown(*args, **kwargs)

def _quota_hint(*args, **kwargs):
    return _p()._quota_hint(*args, **kwargs)

def _refreshable_accounts(*args, **kwargs):
    return _p()._refreshable_accounts(*args, **kwargs)

def _reserve_login_slot(*args, **kwargs):
    return _p()._reserve_login_slot(*args, **kwargs)

def _shutdown_allow_remote(*args, **kwargs):
    return _p()._shutdown_allow_remote(*args, **kwargs)

def _usage_log_fingerprint(*args, **kwargs):
    return _p()._usage_log_fingerprint(*args, **kwargs)

def acc_realm(*args, **kwargs):
    return _p().acc_realm(*args, **kwargs)

def account_views(*args, **kwargs):
    return _p().account_views(*args, **kwargs)

def aggregate_stream(*args, **kwargs):
    return _p().aggregate_stream(*args, **kwargs)

def clear_logs(*args, **kwargs):
    return _p().clear_logs(*args, **kwargs)

def configured_keys(*args, **kwargs):
    return _p().configured_keys(*args, **kwargs)

def detect_model_realm(*args, **kwargs):
    return _p().detect_model_realm(*args, **kwargs)

def exclusive_realm(*args, **kwargs):
    return _p().exclusive_realm(*args, **kwargs)

def free_model_names(*args, **kwargs):
    return _p().free_model_names(*args, **kwargs)

def log(*args, **kwargs):
    return _p().log(*args, **kwargs)

def open_upstream(*args, **kwargs):
    return _p().open_upstream(*args, **kwargs)

def queue_fields(*args, **kwargs):
    return _p().queue_fields(*args, **kwargs)

def queue_observation_snapshot(*args, **kwargs):
    return _p().queue_observation_snapshot(*args, **kwargs)

def record_usage(*args, **kwargs):
    return _p().record_usage(*args, **kwargs)

def runtime_settings_view(*args, **kwargs):
    return _p().runtime_settings_view(*args, **kwargs)

def save_persisted_realm(*args, **kwargs):
    return _p().save_persisted_realm(*args, **kwargs)

def schedule_shutdown(*args, **kwargs):
    return _p().schedule_shutdown(*args, **kwargs)

def shutdown_plan_info(*args, **kwargs):
    return _p().shutdown_plan_info(*args, **kwargs)


class AdminRoutesMixin:
    def _handle_settings_save(self):
        """Persist panel-managed settings from the web settings tab."""
        try:
            return self._save_settings_payload()
        except OSError as exc:
            # A failed read is not a fresh install: the file was left untouched.
            return self._error(500, "settings could not be read or saved: %s" % exc)

    def _save_settings_payload(self):
        payload = self._payload_or_error()
        if payload is None:
            return
        if _p().NETWORK_AUTH_REQUIRED and payload.get("auth_disabled"):
            return self._error(403, "API key authentication is required on a network listener",
                               "permission_error")
        if ("omit_default_system_prompt" in payload
                and type(payload["omit_default_system_prompt"]) is not bool):
            return self._error(400, "omit_default_system_prompt must be a boolean",
                               "invalid_request_error")
        if ("identity_guard" in payload
                and type(payload["identity_guard"]) is not bool):
            return self._error(400, "identity_guard must be a boolean",
                               "invalid_request_error")
        # Pre-validate every constrained field in the payload before persisting any setting
        # so an invalid field (400) never leaves earlier fields partially written to disk.
        cleaned_api_keys = None
        if "api_keys" in payload:
            raw = payload.get("api_keys")
            if not isinstance(raw, list):
                return self._error(400, "api_keys must be a list",
                                   "invalid_request_error")
            # 面板只画掩码 Key：空值表示“保留原值”，不是“清空”。
            existing = {entry.get("id"): entry for entry in configured_keys()}
            cleaned = []
            for index, item in enumerate(raw):
                if not isinstance(item, dict):
                    return self._error(400, "each api key must be an object",
                                       "invalid_request_error")
                entry_id = str(item.get("id") or "").strip()
                value = str(item.get("key") or "").strip()
                if not value and entry_id and entry_id in existing:
                    value = existing[entry_id].get("key") or ""
                if not entry_id:
                    entry_id = "k%d" % index
                if value and len(value) < 4:
                    return self._error(400,
                                       "api key must be at least 4 characters",
                                       "invalid_request_error")
                if not value:
                    return self._error(400,
                                       "a key entry is empty - fill it in or "
                                       "remove the row",
                                       "invalid_request_error")
                realm = str(item.get("realm") or "").strip().lower()
                if realm not in ("", "intl", "cn"):
                    return self._error(400, "realm must be intl, cn or empty",
                                       "invalid_request_error")
                created_at = item.get("created_at") \
                    or (existing.get(entry_id, {}).get("created_at")
                        if entry_id in existing else None) \
                    or time.strftime("%Y/%m/%d %H:%M")
                # issue #131-1：区分「字段没提交」与「显式提交空列表」。
                # 老客户端/精简载荷不含 models 时保留旧白名单，只有明确写
                # [] 才表示「清除限制」——否则一次改名就能把授权范围放大。
                _prev = existing.get(entry_id) or {}
                if "models" in item:
                    models_val = item.get("models")
                else:
                    models_val = _prev.get("models")
                note_val = (str(item.get("note")).strip()
                            if "note" in item else (_prev.get("note") or ""))
                candidate = {
                    "id": entry_id,
                    "name": str(item.get("name") or "").strip(),
                    "key": value,
                    "realm": realm,
                    "enabled": item.get("enabled", True) is not False,
                    "created_at": created_at,
                    # P1-4：每 Key 模型白名单（规范化统一在
                    # qoder_settings._clean_key_entry 一处完成）。
                    "models": models_val,
                    "note": note_val,
                    "anthropic_thinking": (item.get("anthropic_thinking", _prev.get("anthropic_thinking") or "")),
                    "account_ids": item.get("account_ids", _prev.get("account_ids") or []),
                    "account_groups": item.get("account_groups", _prev.get("account_groups") or []),
                    "usage_reset_at": item.get("usage_reset_at", _prev.get("usage_reset_at")),
                }
                try:
                    qoder_settings._clean_key_entry(candidate)
                except ValueError as error:
                    return self._error(400, str(error), "invalid_request_error")
                cleaned.append(candidate)
            cleaned_api_keys = cleaned

        new_key = payload.get("api_key")
        if new_key is not None:
            new_key = str(new_key).strip()
            if new_key and len(new_key) < 4:
                return self._error(400, "api key must be at least 4 characters",
                                   "invalid_request_error")

        limit_updates = None
        if "limits" in payload:
            raw_limits = payload.get("limits")
            if not isinstance(raw_limits, dict):
                return self._error(400, "limits must be an object",
                                   "invalid_request_error")
            limit_updates = []
            for key, scopes in raw_limits.items():
                if key not in qoder_settings.LIMIT_KEYS:
                    return self._error(400, "unknown limit: %s" % key,
                                       "invalid_request_error")
                if not isinstance(scopes, dict):
                    return self._error(400, "limits.%s must be an object" % key,
                                       "invalid_request_error")
                for scope, value in scopes.items():
                    if scope not in qoder_settings.LIMIT_SCOPES:
                        return self._error(400, "unknown scope: %s" % scope,
                                           "invalid_request_error")
                    limit_updates.append((key, scope, value))

        if "team_max_concurrency" in payload:
            try:
                qoder_settings.parse_team_max_concurrency(payload["team_max_concurrency"])
            except ValueError as exc:
                return self._error(400, str(exc), "invalid_request_error")

        reply = {}
        if cleaned_api_keys is not None:
            try:
                qoder_settings.set_api_keys(_p().ACCOUNTS_DIR, cleaned_api_keys)
            except ValueError as error:
                return self._error(400, str(error), "invalid_request_error")
            reply["api_keys_saved"] = len(cleaned_api_keys)
        if "anthropic_thinking" in payload:
            # issue #146：全局 Anthropic thinking 输出模式（empty/off/空串回退）
            reply["anthropic_thinking"] = qoder_settings.set_anthropic_thinking(
                _p().ACCOUNTS_DIR, payload.get("anthropic_thinking"))
        if "banned_models" in payload:
            # P1-4：全局封禁列表（逗号/分号/换行分隔均可，清洗在 qoder_settings）。
            reply["banned_models"] = qoder_settings.set_banned_models(
                _p().ACCOUNTS_DIR, payload.get("banned_models"))
        if "auth_disabled" in payload:
            qoder_settings.set_auth_disabled(_p().ACCOUNTS_DIR,
                                             payload.get("auth_disabled"))
            reply["auth_disabled"] = bool(payload.get("auth_disabled"))
        if new_key is not None:
            qoder_settings.set_api_key(_p().ACCOUNTS_DIR, new_key)
            _p().API_KEY = new_key
            _p().API_KEY_FILE_SET = True
            reply["api_key_set"] = bool(new_key)
        if limit_updates is not None:
            for key, scope, value in limit_updates:
                qoder_settings.set_limit(_p().ACCOUNTS_DIR, key, scope, value)
            reply["limits"] = qoder_settings.limits_data(_p().ACCOUNTS_DIR)
            # task-61：保存后立刻推给池（阈值 + free 名单同批），让配置真正生效；
            # 推完若某个阈值 > 0，池会自行惰性启动后台余额刷新线程。
            try:
                _p().POOL.apply_settings(limits_data=reply["limits"],
                                    free_models=free_model_names(_p().CURRENT_REALM))
            except Exception as exc:
                reply["limits_apply_error"] = str(exc)
                log("quota limits apply failed after save: %s" % exc,
                    level="WARN")
        if "omit_default_system_prompt" in payload:
            try:
                qoder_settings.set_omit_default_system_prompt(
                    _p().ACCOUNTS_DIR, payload["omit_default_system_prompt"])
            except OSError as exc:
                return self._error(500, "save failed: %s" % exc)
        if "identity_guard" in payload:
            try:
                qoder_settings.set_identity_guard(
                    _p().ACCOUNTS_DIR, payload["identity_guard"])
            except OSError as exc:
                return self._error(500, "save failed: %s" % exc)
        if "team_max_concurrency" in payload:
            try:
                qoder_settings.set_team_max_concurrency(
                    _p().ACCOUNTS_DIR, payload["team_max_concurrency"])
            except ValueError as exc:
                return self._error(400, str(exc), "invalid_request_error")
            except OSError as exc:
                return self._error(500, "save failed: %s" % exc)
        if payload.get("restart_scheduler"):
            if _p().SCHEDULER:
                _p().SCHEDULER.stop()
                _p().SCHEDULER.start()
            reply["scheduler"] = "restarted"
        reply.update(runtime_settings_view())
        return self._json(200, reply)

    def _handle_panel(self, path):
        """Panel login, logout and the settings screen (password)."""
        PANEL = _p().PANEL
        payload = self._payload_or_error()
        if payload is None:
            return
        if path == "/panel/login":
            if qoder_settings.panel_password_is_default(_p().ACCOUNTS_DIR):
                return self._error(403, "panel locked: provision a password on the server with --set-panel-password",
                                   "permission_error")
            client_ip = self.client_address[0]
            now = time.time()
            allowed, wait_sec = _reserve_login_slot(client_ip, now)
            if not allowed:
                return self._error(429,
                                   "too many login attempts, please wait %ds"
                                   % max(1, wait_sec),
                                   "rate_limit_error")
            binding = ""
            completed = False
            try:
                binding = qoder_settings.verified_panel_password_binding(
                    _p().ACCOUNTS_DIR, payload.get("password"))
                completed = True
            finally:
                _finish_login_slot(client_ip, bool(binding), now, record_failure=completed)
            if not binding:
                time.sleep(0.5)   # 撞库缓解
                return self._error(401, "invalid panel password",
                                   "invalid_request_error")
            return self._json(200, {"ok": True, "token": PANEL.create(binding),
                                    "using_default_password": False},
                              extra_headers={"Cache-Control": "no-store"})
        if path == "/panel/logout":
            # issue #131-5：先认证再吊销。revoke_all() 会换签名密钥，等于把
            # **所有**已登录浏览器踢下线；此前它在 _panel_ok() 之前执行，任
            # 何能连到端口的人不带任何凭据就能做到这件事。
            if not self._panel_ok():
                return self._error(401, "panel password required",
                                   "invalid_request_error")
            if PANEL.revoke_all() is False:
                return self._error(500, "failed to persist session revocation",
                                   "server_error")
            return self._json(200, {"ok": True})
        # 之后所有路由都要面板会话
        if not self._panel_ok():
            return self._error(401, "panel password required",
                               "invalid_request_error")
        if path == "/panel/password":
            client_ip = self.client_address[0]
            now = time.time()
            allowed, wait_sec = _reserve_login_slot(client_ip, now)
            if not allowed:
                return self._error(429,
                                   "too many password attempts, please wait %ds"
                                   % max(1, wait_sec),
                                   "rate_limit_error",
                                   retry_after=max(1, wait_sec))
            current = ""
            completed = False
            try:
                current = qoder_settings.verified_panel_password_binding(
                    _p().ACCOUNTS_DIR, payload.get("current"))
                completed = True
            finally:
                _finish_login_slot(client_ip, bool(current), now, record_failure=completed)
            if not current or not PANEL.valid(self._panel_token(), current):
                # issue #41：原密码错是**业务校验失败**，不是会话失效。
                # 401 会让前端弹回登录遮罩（用户看到「登录 UI」而不是原因）；
                # 403 保持「已登录但不允许」的语义，前端直接显示 msg。
                return self._error(403, "当前密码不正确",
                                   "invalid_request_error")
            try:
                binding = qoder_settings.set_panel_password(
                    _p().ACCOUNTS_DIR, payload.get("new"), expected_binding=current)
            except ValueError as exc:
                return self._error(400, str(exc), "invalid_request_error")
            except OSError:
                return self._error(500, "could not save panel password")
            # The old credential revision no longer verifies across processes.
            return self._json(200, {"ok": True, "token": PANEL.create(binding)},
                              extra_headers={"Cache-Control": "no-store"})
        return self._unknown_path_error(path)

    # issue #121：/diag/model-billing 已移除——上游对网关身份一律回报 "auto"，    # 该字段不携带计费信息，据此提示用户只会误导（用户实测国际版同样如此）。
    def _admin_account_views(self):
        return [a.public() for a in (_p().POOL.accounts if _p().POOL else [])]

    def _handle_admin_get(self, path, query):
        accounts = list(_p().POOL.accounts) if _p().POOL else []
        if path == "/admin/overview":
            stamp = _usage_log_fingerprint()
            metadata = tuple((a.uid, a.nickname, getattr(a, "group", ""), a.realm,
                              bool(a.enabled), bool(a.access_token), a.cooldown_until,
                              a.expires_at) for a in accounts)
            now = time.time()
            key = ("admin-overview", stamp, int(now//10), metadata)
            result = _p()._USAGE_REPORT_CACHE.get(key, lambda: qoder_admin.build_overview(
                _iter_usage_rows_window(now-6*3600-600), accounts, now=now), ttl=10,
                valid=lambda: _usage_log_fingerprint() == stamp)
            result.update(version=_p().VERSION, realm=_p().CURRENT_REALM,
                          keys=sum(k.get("enabled", True) is not False for k in configured_keys()),
                          models=len({qoder_catalog.display_id(m) for r in ("cn", "intl")
                                      for m in qoder_catalog.models_for_realm(r)}),
                          routing_rules=len(qoder_routing.load_rules(_p().ACCOUNTS_DIR)),
                          log_dir=_p().LOG_DIR, uptime_seconds=max(0, int(now-_p().STARTED_AT)))
            return self._json(200, result)
        if path == "/admin/groups":
            return self._json(200, {"ok": True, "groups": qoder_admin.groups_view(accounts),
                                    "accounts": self._admin_account_views()})
        if path == "/admin/routing":
            try:
                config = qoder_routing.load_config(_p().ACCOUNTS_DIR)
            except ValueError as error:
                return self._error(500, str(error), "configuration_error")
            return self._json(200, dict(config, ok=True,
                                    models=[{"id":mid,"realm":r} for r in ("cn","intl") for mid in qoder_catalog.display_names(r)],
                                    strategies=list(qoder_routing.STRATEGIES),
                                    groups=qoder_admin.groups_view(accounts),
                                    accounts=self._admin_account_views()))
        if path == "/admin/jobs":
            value = _p()._ADMIN_JOBS.get((query.get("id") or [""])[0])
            if not value:
                return self._error(404, "job not found", "invalid_request_error")
            return self._json(200, {"ok": True, "job": value})
        return self._unknown_path_error(path)

    def _admin_test_account(self, account):
        model = _default_test_model(account.realm)
        started = time.time()
        try:
            response, used, _ = open_upstream({"model": model, "max_tokens": 32,
                "messages": [{"role": "user", "content": "hi"}]},
                target_realm=account.realm, only_account=account)
            with response:
                obj = aggregate_stream(response, model, holder={"usage": None})
            record_usage(model, obj.get("usage"), stream=False,
                         account=used.uid, key_id="panel-group-test",
                         elapsed_ms=int((time.time()-started)*1000))
            return {"ok": True, "model": model, "elapsed_ms": int((time.time()-started)*1000)}
        except Exception as error:
            detail = str(getattr(error, "detail", "") or getattr(error, "qoder_detail", "") or error)
            return {"ok": False, "model": model, "error": detail[:300], "hint": _quota_hint(detail)}

    def _handle_admin(self, path, payload):
        if not isinstance(payload, dict):
            return self._error(400, "expected a JSON object", "invalid_request_error")
        if path == "/admin/shutdown":
            # 关闭网关：面板会话（已在 do_POST 校验）+ 本机 + 显式 confirm。
            # 与 /update/apply 同一套闸门；动作本身不可撤销，所以要求 confirm
            # 为布尔 true，而不是任何真值（裸 POST 不能关掉网关）。
            if _p().SHUTDOWN_DISABLED:
                return self._error(403, "shutdown is disabled "
                                        "(QD_SHUTDOWN_DISABLE=1)",
                                   "invalid_request_error")
            # Local reverse proxies must not silently turn remote users into
            # local operators. Ignore spoofed values; reject proxy provenance
            # altogether unless remote shutdown was explicitly enabled.
            proxy_headers = ("Forwarded", "X-Forwarded-For", "X-Real-IP",
                             "CF-Connecting-IP")
            if not _shutdown_allow_remote() and any(
                    name in self.headers for name in proxy_headers):
                return self._error(403, "shutdown rejects forwarded requests "
                                        "(set QD_SHUTDOWN_ALLOW_REMOTE=1 to allow)",
                                   "invalid_request_error")
            if not _shutdown_allow_remote() and not _is_loopback(
                    (self.client_address or ["?"])[0]):
                return self._error(403, "shutdown is loopback-only "
                                        "(set QD_SHUTDOWN_ALLOW_REMOTE=1 to allow)",
                                   "invalid_request_error")
            if payload.get("confirm") is not True:
                return self._error(400, "confirm must be true "
                                        "(body: {\"confirm\": true})",
                                   "invalid_request_error")
            try:
                scheduled = schedule_shutdown()
            except Exception as exc:
                log("shutdown: could not start worker: %s" % exc, level="WARN", tag="system")
                return self._error(503, "could not start shutdown worker; retry",
                                   "server_error")
            if not scheduled:
                return self._error(409, "no active listener in this process "
                                        "(already shutting down?)",
                                   "invalid_request_error")
            log("panel: shutdown requested by %s - stopping after this response"
                % ((self.client_address or ["?"])[0]), level="WARN", tag="system")
            return self._json(200, {"ok": True, "stopping": True,
                                    "restart_hint":
                                        shutdown_plan_info()["restart_hint"]})
        if path == "/admin/routing/save":
            try:
                config = qoder_routing.save_config(_p().ACCOUNTS_DIR,
                    rules=payload.get("rules"), tiers=payload.get("tiers"),
                    policy=payload.get("policy"), expected_revision=payload.get("revision"))
            except ValueError as error:
                return self._error(400, str(error), "invalid_request_error")
            return self._json(200, dict(config, ok=True))
        if path == "/admin/routing/preview":
            key_id = str(payload.get("key_id") or "")
            key = next((k for k in configured_keys() if k.get("id") == key_id), None)
            if key_id and key is None:
                return self._error(404, "API Key not found", "invalid_request_error")
            try:
                result = qoder_routing.preview(_p().ACCOUNTS_DIR, list(_p().POOL.accounts) if _p().POOL else [],
                    str(payload.get("model") or "auto"), key=key,
                    realm=(payload.get("realm") or (key or {}).get("realm")
                           or exclusive_realm(str(payload.get("model") or "auto"))),
                    fallback_realm=detect_model_realm(str(payload.get("model") or "auto")) or _p().CURRENT_REALM,
                    config=({"rules": qoder_routing.normalize_rules(payload["draft"].get("rules", [])),
                             "tiers": qoder_routing.normalize_tiers(payload["draft"].get("tiers", [])),
                             "policy": qoder_routing.normalize_policy(payload["draft"].get("policy")),
                             "configured": True, "board_enabled": True} if isinstance(payload.get("draft"), dict) else None))
            except ValueError as error:
                return self._error(400, str(error), "invalid_request_error")
            return self._json(200, result)
        if _p().POOL is None:
            return self._error(503, "account pool unavailable")
        if path == "/admin/accounts/group":
            uids = payload.get("uids")
            if not isinstance(uids, list) or not uids or len(uids) > 500:
                return self._error(400, "uids must contain 1..500 account ids", "invalid_request_error")
            group = payload.get("group", "")
            if not isinstance(group, str) or len(group.strip()) > 64 or any(ord(c) < 32 for c in group):
                return self._error(400, "invalid account group", "invalid_request_error")
            targets = [_p().POOL.get(str(uid)) for uid in dict.fromkeys(uids)]
            if any(a is None for a in targets):
                return self._error(404, "account not found", "invalid_request_error")
            for account in targets:
                account.group = group.strip()
                account.save(_p().ACCOUNTS_DIR)
            return self._json(200, {"ok": True, "changed": len(targets),
                                    "accounts": self._admin_account_views()})
        if path == "/admin/groups/action":
            if "group" not in payload or not isinstance(payload["group"], str):
                return self._error(400, "group is required", "invalid_request_error")
            group = payload["group"].strip()
            action = str(payload.get("action") or "")
            if action not in ("enable", "disable", "refresh", "test", "checkin", "credits"):
                return self._error(400, "unsupported group action", "invalid_request_error")
            targets = [a for a in list(_p().POOL.accounts) if getattr(a, "group", "") == group]
            if not targets:
                return self._error(404, "account group is empty", "invalid_request_error")
            if action in ("enable", "disable"):
                for account in targets:
                    account.enabled = action == "enable"
                    account.save(_p().ACCOUNTS_DIR)
                return self._json(200, {"ok": True, "action": action, "group": group,
                    "results": [{"uid": a.uid, "ok": True} for a in targets],
                    "accounts": self._admin_account_views()})
            # Snapshot only the requested group; jobs never fall back to the whole pool.
            def worker(account):
                if action == "test":
                    return self._admin_test_account(account)
                if action == "refresh":
                    ok = account.refresh()
                    account.save(_p().ACCOUNTS_DIR)
                    return {"ok": bool(ok), "error": account.last_error if not ok else ""}
                if action == "credits":
                    return account.fetch_credits()
                import qoder_tasks
                return qoder_tasks.run_checkin(account, gap=0)
            try:
                job_id = _p()._ADMIN_JOBS.submit(action, group, targets, worker)
            except RuntimeError as error:
                return self._error(409, str(error), "conflict")
            return self._json(202, {"ok": True, "action": action, "group": group,
                                    "job_id": job_id, "job": _p()._ADMIN_JOBS.get(job_id)})
        return self._unknown_path_error(path)

    def _handle_credits_probe(self, payload):
        # issue #141：额度端点自动探测（主机 × 路径矩阵）。
        # 用于确认某个区域到底哪个端点有数据（INTL 的 /api/v2/quota/usage
        # 经常 404/403）。只读：不改账号，只写探测结果缓存。
        if not self._panel_ok():
            return self._error(401, "panel password required",
                               "invalid_request_error")
        uid = str((payload or {}).get("uid") or "").strip()
        realm = (payload or {}).get("realm") or None
        limit = (payload or {}).get("limit")
        try:
            limit = int(limit) if limit is not None else None
        except (TypeError, ValueError):
            limit = None
        accs = []
        if uid and _p().POOL:
            a = _p().POOL.get(uid)
            if a is not None:
                accs = [a]
        elif _p().POOL:
            accs = [a for a in _p().POOL.accounts
                    if (not realm or a.realm == realm)][:3]
        if not accs:
            return self._error(404, "no account to probe",
                               "invalid_request_error")
        results = []
        for a in accs:
            try:
                res = a.probe_credits_endpoints(_p().ACCOUNTS_DIR, limit=limit)
            except Exception as exc:
                res = {"ok": False, "error": str(exc)[:160], "rows": []}
            results.append({"uid": a.uid, "nickname": a.nickname,
                            "realm": a.realm, **res})
        return self._json(200, {"ok": any(r.get("ok") for r in results),
                                "results": results})

    def _handle_diag_queue(self, payload):
        # issue #139：上游排队（10605）诊断——一次最小探测，把业务码、
        # retryAfterSeconds、queueCount 与机器身份来源一起回显。
        # 排队字段只作观测，不据此断言容量、账号或身份被针对。
        model = str((payload or {}).get("model") or "").strip() or "auto"
        realm = (payload or {}).get("realm") or self._request_realm()
        uid = str((payload or {}).get("uid") or "").strip()
        acc = _p().POOL.get(uid) if uid and _p().POOL else None
        if uid and acc is None:
            return self._error(404, "no such account")
        if realm is not None and realm not in ("cn", "intl"):
            return self._error(400, "invalid realm")
        if acc is not None and realm is not None and acc.realm != realm:
            return self._error(400, "account realm does not match requested realm")
        probe = {
            "model": model,
            "messages": [{"role": "user", "content": "ping"}],
            "stream": False,
            "max_tokens": 8,
        }
        out = {"ok": True, "model": model, "realm": realm,
               "account": (acc.uid[:8] if acc else None),
               "code": None, "kind": "", "retry_after": None,
               "queue_count": None, "queue_type": "unknown",
               "service_available": None, "reason": "unknown",
               "detail": "", "hint": ""}
        t0 = time.time()
        probe_ctx = {"_queue_probe_once": True}
        try:
            resp, used, _ = open_upstream(
                probe, target_realm=realm,
                only_account=acc if acc else None,
                usage_ctx=probe_ctx)
            out["account"] = used.uid[:8] if used else out["account"]
            out["realm"] = used.realm if used else realm
            acc = used or acc
            try:
                holder = {"_queue_probe_once": True}
                aggregate_stream(resp, model, holder=holder)  # HTTP 200 is not success
                if not holder.get("_upstream_finished"):
                    raise UpstreamStatus(502, "upstream ended without a completed response")
            finally:
                resp.close()
            out["code"] = 200
            out["kind"] = "ok"
            out["account"] = used.uid[:8] if used else out["account"]
        except UpstreamStatus as exc:
            acc = probe_ctx.get("_queue_probe_account") or acc
            if acc is not None:
                out["account"], out["realm"] = acc.uid[:8], acc.realm
            detail = str(getattr(exc, "detail", "") or "")
            out["code"] = exc.status
            out["kind"] = "error"
            out["detail"] = detail[:400]
            out["hint"] = _quota_hint(detail)
            if "10605" in detail or "isQueued" in detail:
                out["kind"] = "queued"
            elif _quota_cooldown(detail)[0]:
                out["kind"] = _quota_cooldown(detail)[0]
            m = re.search(r"retryAfterSeconds\D+(\d+)", detail)
            if m:
                out["retry_after"] = int(m.group(1))
            mc = re.search(r"queueCount\D+(\d+)", detail)
            if mc:
                out["queue_count"] = int(mc.group(1))
        except Exception as exc:
            out["code"] = 0
            out["kind"] = "error"
            out["detail"] = str(exc)[:200]
        out["elapsed_ms"] = int((time.time() - t0) * 1000)
        # 机器身份来源：native（官方桥）还是 derived（派生值）。
        # 上游对「陌生设备」可能更倾向排队，这个字段能帮用户判断。
        try:
            _realm = realm if realm in ("cn", "intl") else _p().CURRENT_REALM
            _native = qoder_accounts.native_machine_identity(
                _realm, acc.uid if acc else "")
            out["identity_source"] = "native" if _native else "derived"
        except Exception:
            out["identity_source"] = "unknown"
        out["queue_observation"] = queue_observation_snapshot()
        if out["kind"] == "queued":
            fields = queue_fields(detail) or {}
            out.update(fields)
            out["detail"] = ""  # never expose arbitrary provider body in queue telemetry
            _cnt = out.get("queue_count")
            out["advice"] = ("上游排队原因未确认；p4 与 serviceAvailable:true 不足以确认风控或容量。"
                             "请按 retryAfterSeconds 退避并避免无限重试，使用官方客户端做同账号同时间对照，"
                             "必要时向上游支持确认。QD_QUEUE_WAIT_MODE=fast 仅改变本地等待策略，"
                             "初始排队快速返回 503，不会解除限制。")
            if _cnt:
                out["advice"] += " 当前队列长度约 %d。" % _cnt
        elif out["kind"] in ("exhausted", "daily"):
            out["advice"] = ("上游模型额度/套餐权限或次数限制，不等于总余额耗尽；"
                             "先核对实际账号、区域、模型和额度更新时间，再决定是否充值或换号。")
        return self._json(200, out)

    def _handle_diag_checkin(self, payload):
        """issue #123：签到诊断——把每一步的上游结果原样吐出来，便于定位。

        只读：不发 claim（不会误领/重复领）。回显内容不含 token，只给状态与
        活动 key/标题，够用来比对"官方客户端能领、网关看不到"的差异。
        """
        uid = str((payload or {}).get("uid") or "").strip()
        acc = _p().POOL.get(uid) if uid else None
        if acc is None:
            return self._error(404, "no such account: %s" % (uid or "-"))
        out = {"ok": True, "uid": acc.uid[:8], "realm": acc.realm,
               "enabled": bool(acc.enabled),
               "capability": None, "capability_reason": "",
               "status": None, "campaigns": None, "can_checkin": None,
               "last_checkin": acc.last_checkin}
        try:
            cap, reason = acc.checkin_capability()
            out["capability"] = cap
            out["capability_reason"] = reason
        except Exception as exc:
            out["capability_reason"] = "probe failed: %s" % str(exc)[:120]
        try:
            ok, st = acc.checkin_status()
            out["status"] = {"ok": ok, "detail": st}
        except Exception as exc:
            out["status"] = {"ok": False, "error": str(exc)[:200]}
        try:
            out["can_checkin"] = bool(acc.can_checkin())
        except Exception:
            pass
        try:
            res = acc.campaigns()
            items = res if isinstance(res, list) else (
                (res or {}).get("campaigns") or (res or {}).get("list")
                or (res or {}).get("data") or [])
            if not isinstance(items, list):
                items = []
            out["campaigns"] = {
                "count": len(items),
                # 字段名各区域不同（campaignId/id/title/name/...），这里把
                # 标量字段原样列出来，比猜字段名对定位更有用；token 不在活动
                # 对象里，回显安全。
                "items": [{"keys": sorted(c.keys())[:12],
                           "scalars": {k: v for k, v in c.items()
                                        if isinstance(v, (str, int, bool))}
                           if isinstance(c, dict) else {},
                           "label": qoder_accounts.campaign_label(c)}
                          for c in items[:8] if isinstance(c, dict)],
            }
        except Exception as exc:
            out["campaigns"] = {"error": str(exc)[:200]}
        return self._json(200, out)


    def _handle_accounts(self, path, payload):
        """Account-management endpoints (dashboard uses these)."""
        POOL = _p().POOL
        SCHEDULER = _p().SCHEDULER
        CHECKIN_MIN_GAP = _p().CHECKIN_MIN_GAP
        if POOL is None:
            return self._error(503, "account pool unavailable")
        if path == "/accounts/import" and isinstance(payload, list):
            payload = {"data": payload}
        if not isinstance(payload, dict):
            return self._error(400, "expected a JSON object",
                               "invalid_request_error")
        if path in ("/accounts/credits", "/accounts/credits/fetch"):
            uid = payload.get("uid")
            realm = payload.get("realm")
            if uid:
                targets = [POOL.get(uid)]
            elif realm and realm != "all":
                targets = [a for a in POOL.accounts if a.realm == realm]
            else:
                targets = list(POOL.accounts)
            # #25：与 GET 同一条守卫（显式 uid 指向禁用号时也会落到 skipped）
            targets, skipped = _refreshable_accounts(targets)
            results = []
            for account in targets:
                res = account.fetch_credits()
                account.fetch_plan()
                results.append({"uid": account.uid, "ok": res.get("ok", False),
                                "credits": account.credits,
                                "plan": account.plan,
                                "error": res.get("error", "")})
            return self._json(200, {"results": results, "skipped": skipped,
                                    "accounts": account_views()})
        if path == "/tasks/run":
            import qoder_tasks
            if not POOL:
                return self._json(200, {"ok": False, "msg": "账号池不可用"})
            uid = payload.get("uid")
            if uid and uid != "all":
                target = POOL.get(uid)
                if not target:
                    return self._json(200, {"ok": False,
                                            "msg": "未找到指定的账号"})
                targets = [target]
            else:
                # 不再按区域过滤：签到能力运行时探测，接口不存在的账号会在
                # 日志里给出明确原因（历史问题：国际版点签到完全没反应）。
                # issue #102：签到与「是否接推理」解耦——禁用但开了
                # checkinWhenDisabled 的账号仍参与（凭证缺失的仍排除）
                targets = [a for a in POOL.accounts if a.checkin_eligible()]
            if not targets:
                return self._json(200, {"ok": False, "msg": "未找到可用账号（账号已禁用或缺少凭证）"})
            res = qoder_tasks.run_batch_checkin(targets, gap=1.0)
            for item in (res.get("results") or []):
                qoder_activity.record(
                    _p().USAGE_DIR, "checkin", bool(item.get("ok")),
                    uid=item.get("uid") or "",
                    nickname=item.get("nickname") or "",
                    realm=item.get("realm") or "",
                    detail=item.get("detail") or "",
                    amount=int(item.get("earned_credit") or 0),
                    outcome=item.get("state") or "",
                    source="manual",
                )
            qoder_tasks.invalidate_panel_cache()   # 写操作后失效面板短缓存
            return self._json(200, {
                "ok": res["ok"],
                "credit_added": res["credit_added"],
                "logs": res["logs"],
                "accounts_count": res["accounts_count"],
            })
        if path == "/tasks/travel":
            # 看板福利按钮的对应动作：批量领取 Pro 福利包（官方仅国内版 sash 活动）
            import qoder_tasks
            if not POOL:
                return self._json(200, {"ok": False, "msg": "账号池不可用"})
            uid = payload.get("uid")
            if uid and uid != "all":
                target = POOL.get(uid)
                if not target:
                    return self._json(200, {"ok": False,
                                            "msg": "未找到指定的账号"})
                targets = [target]
            else:
                # issue #102：签到与「是否接推理」解耦——禁用但开了
                # checkinWhenDisabled 的账号仍参与（凭证缺失的仍排除）
                targets = [a for a in POOL.accounts if a.checkin_eligible()]
            if not targets:
                return self._json(200, {"ok": False, "msg": "未找到可用账号（账号已禁用或缺少凭证）"})
            res = qoder_tasks.run_batch_pro_claim(targets)
            qoder_tasks.invalidate_panel_cache()   # 写操作后失效面板短缓存
            return self._json(200, {
                "ok": True,
                "results": res["results"],
                "msg": res["msg"],
                "logs": res["logs"],
                "accounts_count": res["accounts_count"],
            })
        if path == "/scheduler/config":
            # issue #70 后续：/scheduler/* 走的是账号路由前缀（is_account_route），
            # 端点必须在这里，否则会被兜底成「unknown account endpoint」。
            if not SCHEDULER:
                return self._error(503, "scheduler not running",
                                   "invalid_request_error")
            try:
                st = SCHEDULER.set_schedule(
                    checkin_times=(payload or {}).get("checkin_times"),
                    keepalive_times=(payload or {}).get("keepalive_times"),
                    cron=(payload or {}).get("cron"),
                    jitter_secs=(payload or {}).get("jitter_secs"))
            except Exception as exc:
                return self._error(400, "schedule update failed: %s" % exc,
                                   "invalid_request_error")
            return self._json(200, {"ok": True, "scheduler": st})
        if path == "/scheduler/trigger":
            if SCHEDULER:
                return self._json(200, SCHEDULER.trigger_now())
            return self._json(200, {"ok": False, "msg": "调度器未初始化"})
        if path == "/scheduler/toggle":
            if SCHEDULER:
                return self._json(200, SCHEDULER.toggle())
            return self._json(200, {"ok": False, "msg": "调度器未初始化"})
        if path == "/logs/clear":
            clear_logs()
            return self._json(200, {"ok": True})
        if path == "/realm":
            if not self._panel_ok():
                return self._error(401, "panel password required", "invalid_request_error")
            new_realm = payload.get("realm")
            if new_realm in ("intl", "cn"):
                save_persisted_realm(new_realm)
            return self._json(200, {"ok": True, "current": _p().CURRENT_REALM,
                                    "persisted": True})
        if path == "/accounts/checkin-when-disabled":
            # issue #102：禁用只表示不接推理流量；允许该账号在禁用期间照常签到
            uid = payload.get("uid")
            target = POOL.get(uid) if uid else None
            if not target:
                return self._json(200, {"ok": False, "msg": "未找到指定的账号"})
            target.checkin_when_disabled = bool(payload.get("value"))
            if target.path:
                target.save(os.path.dirname(target.path))
            return self._json(200, {"ok": True, "uid": target.uid,
                                    "checkinWhenDisabled": target.checkin_when_disabled,
                                    "accounts": account_views()})
        if path == "/accounts/checkin":
            # 账号面板的「每日签到」按钮：**只做每日签到领积分**——Credits 类活动
            # （如"每天领 100 Credits"，旧 sash 接口兜底），不领券/兑换码类活动，
            # 也不领 Pro 福利包（那些走签到与福利中心的按钮）。
            #
            # 并发：签到是「每账号一次上游往返」，串行时 N 个账号 = N 个 RTT +
            # N 次间隔，面板上就是「点了没反应」。现在默认 3 并发
            # （QD_CHECKIN_CONCURRENCY 1–8），启动前加 0~0.8s 抖动错开。
            import qoder_tasks
            from concurrent.futures import ThreadPoolExecutor, as_completed
            uid = payload.get("uid")
            targets = [POOL.get(uid)] if uid else list(POOL.accounts)
            targets = [a for a in targets
                       if a is not None and a.checkin_eligible()]
            results = [None] * len(targets)

            def _one(idx, account):
                # 首个任务立即开始，其余 0~0.3s 错开（避免机器枪特征又不拖慢整批）
                if idx:
                    try:
                        time.sleep(random.uniform(0, 0.3))
                    except Exception:
                        pass
                res = qoder_tasks.run_checkin(account, gap=CHECKIN_MIN_GAP,
                                              only_daily=True)
                amount = res.get("earned_credit") or 0
                outcome = ("failed" if not res.get("ok") else res.get("state")
                           or ("claimed" if amount > 0 else "no_credit"))
                detail = (res.get("message") or res.get("error") or res.get("msg")
                          or res.get("reason") or (res.get("logs") or [""])[0])
                qoder_activity.record(
                    _p().USAGE_DIR, "checkin", bool(res.get("ok")),
                    uid=account.uid, nickname=account.nickname,
                    realm=getattr(account, "realm", "") or "",
                    detail=detail, amount=amount, outcome=outcome,
                    source="manual")
                return {
                    "uid": account.uid,
                    "nickname": account.nickname,
                    "ok": bool(res.get("ok")),
                    "earned_credit": amount,
                    "state": outcome,
                    "msg": detail,
                    "logs": res.get("logs") or [],
                    "credits": res.get("credits"),
                    # issue #20：透传活动平台的精确结论（前端一直在读）。
                    "message": res.get("message"),
                    "claimed": res.get("claimed") or [],
                    "next_available_at": res.get("next_available_at"),
                    "next_available_note": res.get("next_available_note"),
                }

            if targets:
                try:
                    workers = max(1, min(8, int(
                        os.environ.get("QD_CHECKIN_CONCURRENCY") or 3)))
                except Exception:
                    workers = 3
                with ThreadPoolExecutor(max_workers=workers) as pool:
                    futures = {pool.submit(_one, i, a): i
                               for i, a in enumerate(targets)}
                    for fut in as_completed(futures):
                        idx = futures[fut]
                        try:
                            results[idx] = fut.result()
                        except Exception as exc:
                            acc = targets[idx]
                            results[idx] = {
                                "uid": acc.uid, "nickname": acc.nickname,
                                "ok": False, "earned_credit": 0, "state": "failed",
                                "msg": "签到异常: %s" % str(exc)[:120],
                                "logs": [], "credits": None,
                                "message": None, "claimed": [],
                                "next_available_at": None,
                                "next_available_note": None}
            results = [r for r in results if r]
            qoder_tasks.invalidate_panel_cache()   # 写操作后失效面板短缓存
            return self._json(200, {"results": results,
                                    "credit_added": sum(r["earned_credit"] for r in results),
                                    "accounts": account_views()})
        if path == "/accounts/login/start":
            platform = payload.get("platform") or "CLI"
            target_realm = payload.get("realm") or _p().CURRENT_REALM
            if target_realm not in ("intl", "cn"):
                target_realm = "cn"
            try:
                started = POOL.start_login(realm=target_realm,
                                           platform=platform, vpc=payload.get("vpc"))
            except ValueError as exc:
                return self._error(400, str(exc), "invalid_request_error")
            except Exception as exc:
                return self._error(502, "could not start login: %s" % exc)
            log("oauth device login started (realm=%s, state=%s)"
                % (target_realm, started["state"][:8]))
            return self._json(200, started)
        if path == "/accounts/login/cancel":
            state = payload.get("state") or ""
            return self._json(200, {"cancelled": POOL.cancel_login(state)})
        if path in ("/accounts/import/pat", "/accounts/import-pat"):
            pat = payload.get("pat") or ""
            realm = payload.get("realm") or _p().CURRENT_REALM
            if realm not in ("intl", "cn"):
                realm = "cn"
            try:
                account = POOL.import_pat(pat, realm=realm, vpc=payload.get("vpc"))
            except Exception as exc:
                return self._error(400, "PAT import failed: %s" % exc)
            log("imported PAT account %s (realm=%s)"
                % (account.uid[:8], realm))
            return self._json(200, {"imported": [account.public()],
                                    "accounts": account_views()})
        if path == "/accounts/import/desktop":
            if not self._client_is_direct_loopback():
                return self._error(
                    403,
                    "desktop credential import is loopback-only",
                    "permission_error")
            # 两步确认：{} 只读扫描（双区：桌面 App auth.v1.dat + CLI user）；
            # {"path":...} 按确认导入该凭证；{"all":true} 导入全部有效项。
            target_path = payload.get("path")
            if target_path:
                realm = payload.get("realm")
                try:
                    account = qoder_accounts.import_desktop_credential(
                        path=target_path, realm=realm)
                except Exception as exc:
                    return self._error(400, "import failed: %s" % exc)
                log("imported %s (%s) from local client credential"
                    % (account.uid[:8], account.realm), tag="accounts")
                return self._json(200, {
                    "imported": [account.public()],
                    "accounts": account_views(),
                    "pool_uids": [a.uid for a in POOL.accounts],
                })
            if payload.get("all"):
                try:
                    imported = qoder_accounts.import_desktop_credential()
                except Exception as exc:
                    return self._error(400, "import failed: %s" % exc)
                for account in imported:
                    log("imported %s (%s) from local client credential"
                        % (account.uid[:8], account.realm), tag="accounts")
                return self._json(200, {
                    "imported": [a.public() for a in imported],
                    "accounts": account_views(),
                    "pool_uids": [a.uid for a in POOL.accounts],
                })
            try:
                detected = qoder_accounts.scan_desktop_credentials()
            except Exception as exc:
                detected = []
                log("desktop credential scan failed: %s" % exc)
            return self._json(200, {
                "detected": detected,
                "accounts": account_views(),
                "pool_uids": [a.uid for a in POOL.accounts],
            })
        if path == "/accounts/refresh":
            uid = payload.get("uid")
            targets = [POOL.get(uid)] if uid else list(POOL.accounts)
            # #25：第三个同类入口 —— 同样只对 enabled 且有凭证的号打上游
            # （refresh 会打 OAuth 端点并 save 落盘，对禁用号纯属副作用）。
            targets, skipped = _refreshable_accounts(targets)
            results = []
            for account in targets:
                ok = account.refresh()
                account.save(_p().ACCOUNTS_DIR)
                results.append({"uid": account.uid, "ok": ok,
                                "error": account.last_error})
            return self._json(200, {"results": results, "skipped": skipped})
        if path == "/accounts/test":
            uid = payload.get("uid")
            if not uid:
                return self._error(400, "uid required")
            account = POOL.get(uid)
            if not account:
                return self._error(404, "no such account")
            # issue #134：默认用免费模型探活，零额度号也能测出凭证好坏；
            # 显式传 model 时仍以调用方为准。
            test_model = (payload.get("model")
                          or _default_test_model(acc_realm(account)))
            test_payload = {
                "model": test_model,
                "messages": [{"role": "user", "content": "hi"}],
                "stream": False,
            }
            t0 = time.time()
            try:
                # issue #86：必须测试被点的那个号（此前会落到池里任意账号）
                resp, acc, _ = open_upstream(
                    test_payload, target_realm=acc_realm(account),
                    only_account=account)
                with resp:
                    chat_obj = aggregate_stream(resp, test_model, None)
                wall_ms = int((time.time() - t0) * 1000)
                choices = chat_obj.get("choices") or []
                msg = (choices[0].get("message") or {}) if choices else {}
                reply_text = (msg.get("content") or msg.get("reasoning_content")
                              or "OK").strip()
                if len(reply_text) > 80:
                    reply_text = reply_text[:77] + "..."
                acc.clear_error()      # 清的是**实际**被测账号（issue #86）
                log("account test: uid=%s model=%s wall=%dms ok=True"
                    % (account.uid[:8], test_model, wall_ms), tag="accounts")
                return self._json(200, {"ok": True, "uid": account.uid,
                                        "model": test_model,
                                        "elapsed_ms": wall_ms,
                                        "reply": reply_text})
            except _p().RateLimited as exc:
                wall_ms = int((time.time() - t0) * 1000)
                return self._json(200, {"ok": False, "uid": account.uid,
                                        "status": 429,
                                        "error": "rate limited: %s" % exc.detail[:150],
                                        "elapsed_ms": wall_ms})
            except UpstreamStatus as exc:
                # issue #123 后续：信封层 403/429 以前落到通用分支，只显示
                # "upstream status 403"，看不到业务码（10605/112/110）——
                # 把 detail 原样带回面板，并按已知码给出人话解释。
                wall_ms = int((time.time() - t0) * 1000)
                _detail = str(getattr(exc, "detail", "") or "")[:400]
                _hint = _quota_hint(_detail)
                # issue #134：额度耗尽的号本来就不能服务请求，**测试**再去给它
                # 叠一分钟冷却纯属副作用（连点两次测试就把它压住了）。
                # 只有真正的凭证/服务端故障才记冷却。
                if "112" not in _detail and "110" not in _detail \
                        and "10605" not in _detail and "isQueued" not in _detail:
                    account.note_error(
                        "HTTP %s: %s" % (exc.status, _detail[:80]), cooldown=60)
                log("account test: uid=%s model=%s wall=%dms upstream=%s %s"
                    % (account.uid[:8], test_model, wall_ms, exc.status,
                       _hint or _detail[:120]), level="WARN", tag="accounts")
                return self._json(200, {"ok": False, "uid": account.uid,
                                        "status": exc.status,
                                        "error": "upstream HTTP %s: %s"
                                        % (exc.status, _detail[:200]),
                                        "detail": _detail,
                                        "hint": _hint,
                                        "queued": bool("10605" in _detail
                                                       or "isQueued" in _detail),
                                        "elapsed_ms": wall_ms})
            except urllib.error.HTTPError as exc:
                wall_ms = int((time.time() - t0) * 1000)
                try:
                    detail = exc.read(400).decode("utf-8", "replace")
                except Exception:
                    detail = ""
                account.note_error("HTTP %d: %s" % (exc.code, detail[:80]),
                                   cooldown=60)
                log("account test: uid=%s model=%s wall=%dms error=%d"
                    % (account.uid[:8], test_model, wall_ms, exc.code),
                    level="WARN", tag="accounts")
                return self._json(200, {"ok": False, "uid": account.uid,
                                        "status": exc.code,
                                        "error": "HTTP %d: %s"
                                        % (exc.code, detail[:150]),
                                        "elapsed_ms": wall_ms})
            except Exception as exc:
                wall_ms = int((time.time() - t0) * 1000)
                account.note_error(str(exc)[:80], cooldown=60)
                log("account test: uid=%s model=%s wall=%dms exc=%s"
                    % (account.uid[:8], test_model, wall_ms, exc),
                    level="WARN", tag="accounts")
                return self._json(200, {
                    "ok": False, "uid": account.uid, "status": 500,
                    "error": _friendly_net_error(
                        exc,
                        qoder_accounts.account_realm_config(account)["gateway"]),
                    "elapsed_ms": wall_ms})
        if path == "/accounts/set":
            uid = payload.get("uid")
            if not uid:
                return self._error(400, "uid required")
            if "vpcEndpoint" in payload:
                try:
                    changed = POOL.set_vpc(uid, payload["vpcEndpoint"])
                except ValueError as exc:
                    return self._error(400, str(exc), "invalid_request_error")
                if changed is None:
                    return self._error(404, "no such account")
                import qoder_tasks
                qoder_tasks.invalidate_panel_cache()
                return self._json(200, {"account": changed})
            updated = POOL.set_enabled(uid, bool(payload.get("enabled")))
            if updated is None:
                return self._error(404, "no such account")
            log("account %s %s" % (uid[:8],
                                   "enabled" if payload.get("enabled")
                                   else "disabled"))
            return self._json(200, {"account": updated})
        if path == "/accounts/set-all":
            POOL.set_all_enabled(bool(payload.get("enabled")))
            return self._json(200, {"accounts": account_views()})
        if path == "/accounts/delete":
            uid = payload.get("uid")
            if not uid:
                return self._error(400, "uid required")
            removed = POOL.remove(uid)
            log("account %s deleted" % uid[:8])
            return self._json(200, {"deleted": removed,
                                    "accounts": account_views()})
        if path == "/accounts/import":
            # 支持的文档形态见 qoder_accounts._coerce_account_rows。
            # 选项：dryRun / overwrite / realm ("intl"|"cn")
            blob = payload.get("data") if "data" in payload else payload
            if not isinstance(blob, (dict, list)):
                return self._error(400, "the document must be a JSON object "
                                   "or array", "invalid_request_error")
            rows, problem = qoder_accounts._coerce_account_rows(blob)
            if problem:
                return self._error(400, "cannot read the document: %s" % problem,
                                   "invalid_request_error")
            dry_run = bool(payload.get("dryRun"))
            overwrite = bool(payload.get("overwrite"))
            forced_realm = (payload.get("realm") or "").strip().lower() or None
            if forced_realm and forced_realm not in ("intl", "cn"):
                return self._error(400, "realm must be intl or cn",
                                   "invalid_request_error")
            if dry_run:
                return self._json(200, {
                    "dryRun": True,
                    "count": len(rows),
                    "result": POOL.preview_import_rows(rows, realm=forced_realm,
                                                       group=payload.get("group"),
                                                       overwrite=overwrite),
                    "accounts": account_views(),
                })
            report = POOL.import_rows(rows, realm=forced_realm, group=payload.get("group"),
                                      overwrite=overwrite)
            log("account import: %d added, %d updated, %d skipped, %d invalid"
                % (len(report["added"]), len(report["updated"]),
                   len(report["skipped"]), len(report["invalid"])))
            return self._json(200, {
                "count": len(rows),
                "result": report,
                "accounts": account_views(),
            })
        return self._error(404, "unknown account endpoint",
                           "invalid_request_error")
