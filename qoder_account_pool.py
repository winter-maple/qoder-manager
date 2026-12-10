"""qoder_account_pool.py —— Qoder 会话亲和与多账号池调度、导入与登录流

从 qoder_accounts.py 拆出，保持纯 Python 标准库与零行为变更：
  - SessionAffinity：LRU + TTL 对话级账号亲和表
  - add_to_pool / _pool_accounts_snapshot：活动账号池全局辅助
  - AccountPool：加载/持久化、限额护栏应用、临期加权与降权轮转选号、
    VPC 快照切换、批量导入预检、OAuth 设备授权登录与 PAT 交换导入
"""

import collections
import copy
import json
import os
import secrets
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid


def _acc():
    mod = sys.modules.get("qoder_accounts")
    if mod is None:
        import qoder_accounts as mod
    return mod


# ---------------------------------------------------------------------------
# 会话亲和（同一对话固定同一账号，上游按账号缓存 prompt prefix）
# ---------------------------------------------------------------------------
class SessionAffinity(object):
    def __init__(self, ttl=7200, max_entries=5000):
        self.ttl = ttl
        self.max_entries = max_entries
        self.bindings = collections.OrderedDict()
        self._lock = threading.Lock()

    def get(self, key):
        if not key:
            return None
        with self._lock:
            entry = self.bindings.get(key)
            if not entry:
                return None
            uid, exp = entry
            now = time.time()
            if now > exp:
                self.bindings.pop(key, None)
                return None
            self.bindings[key] = (uid, now + self.ttl)
            self.bindings.move_to_end(key)
            return uid

    def bind(self, key, uid):
        if not key or not uid:
            return
        limit = int(self.max_entries or 0)
        if limit <= 0:
            return
        with self._lock:
            now = time.time()
            if key in self.bindings:
                self.bindings[key] = (uid, now + self.ttl)
                self.bindings.move_to_end(key)
                return
            if len(self.bindings) >= limit:
                # 先从最久未用端清理已过期项，仍满时按 LRU 淘汰最旧项以严格守住硬上限。
                while self.bindings:
                    _, oldest_v = next(iter(self.bindings.items()))
                    if oldest_v[1] <= now:
                        self.bindings.popitem(last=False)
                    else:
                        break
                while len(self.bindings) >= limit:
                    self.bindings.popitem(last=False)
            self.bindings[key] = (uid, now + self.ttl)
            self.bindings.move_to_end(key)

    def unbind(self, key):
        if not key:
            return
        with self._lock:
            self.bindings.pop(key, None)


# ---------------------------------------------------------------------------
# 活动账号池辅助
# ---------------------------------------------------------------------------
def add_to_pool(account):
    """把导入的账号写入活动账号池（AccountPool 构造时自注册）。"""
    pool = _acc()._ACTIVE_POOL
    if pool is None:
        raise RuntimeError("account pool not initialised")
    return pool.add(account)


def _pool_accounts_snapshot(pool):
    if pool is None:
        return []
    lock = getattr(pool, "_lock", None)
    if lock is not None:
        with lock:
            return list(getattr(pool, "accounts", None) or ())
    return list(getattr(pool, "accounts", None) or ())


# ---------------------------------------------------------------------------
# AccountPool
# ---------------------------------------------------------------------------
class AccountPool(object):
    def __init__(self, directory, log=None):
        a = _acc()
        self.dir = directory
        self.log = log or (lambda msg: None)
        self.accounts = []
        self.logins = {}
        self._lock = threading.RLock()
        self._cursor = 0
        self.affinity = SessionAffinity()
        # task-61：后台余额刷新（惰性启动，见 apply_quota_limits）
        self.quota_refresher = None
        # task-61 §2.6：临期加权轮询的运行期状态（uid -> 当前累计权重，重启即重置）
        self._expiry_weights = {}
        a._ACTIVE_POOL = self

    def load(self):
        a = _acc()
        with self._lock:
            self.accounts = []
            if not os.path.isdir(self.dir):
                return self.accounts
            for name in sorted(os.listdir(self.dir)):
                if not name.endswith(".json"):
                    continue
                stem = name[:-5]
                if a.is_reserved_account_uid(stem):
                    continue
                path = os.path.join(self.dir, name)
                try:
                    with open(path, encoding="utf-8") as fh:
                        account = a.Account(json.load(fh), path)
                except Exception as exc:
                    self.log("account %s unreadable: %s" % (name, exc))
                    continue
                if account.uid:
                    self.accounts.append(account)
            return self.accounts

    def list_public(self, realm=None, group=None):
        with self._lock:
            accs = self.accounts if (not realm or realm == "all") else \
                [a for a in self.accounts if a.realm == realm]
            return [a.public() for a in accs
                    if group is None or a.group == str(group).strip()]

    def get(self, uid):
        with self._lock:
            for account in self.accounts:
                if account.uid == uid:
                    return account
        return None

    def add(self, account):
        a = _acc()
        replaced = False
        with self._lock:
            existing = self.get(account.uid)
            if existing is not None:
                if existing.realm_config()["domain"] != account.realm_config()["domain"]:
                    raise ValueError("account uid already belongs to a different endpoint; use a distinct uid")
                with existing._state_lock:
                    account.added_at = existing.added_at
                    account.path = existing.path
                    if not account.credits and existing.credits:
                        account.credits = existing.credits
                    if not account.plan and existing.plan:
                        account.plan = existing.plan
                    if not account.last_checkin and existing.last_checkin:
                        account.last_checkin = existing.last_checkin
                    if not account.personal_token and existing.personal_token:
                        account.personal_token = existing.personal_token
                    if not account.proxy_url and existing.proxy_url:
                        account.proxy_url = existing.proxy_url
                        account.proxy_error = existing.proxy_error
                with a._SAVE_LOCK:
                    account._superseded = False
                    account.save(self.dir)
                    if existing is not account:
                        existing._superseded = True
                        existing.path = None
                        replaced = True
                    self.accounts[self.accounts.index(existing)] = account
            else:
                with a._SAVE_LOCK:
                    account._superseded = False
                    account.save(self.dir)
                    self.accounts.append(account)
        if replaced:
            try:
                from qoder_sign import SESSIONS
                SESSIONS.invalidate(account.uid)
            except Exception:
                pass
        return account

    def remove(self, uid):
        with self._lock:
            account = self.get(uid)
            if account is None:
                return False
            account.delete()
            self.accounts.remove(account)
        try:
            from qoder_sign import SESSIONS
            SESSIONS.invalidate(uid)
        except Exception:
            pass
        return True

    # -- 限额护栏（task-61）------------------------------------------------
    def apply_quota_limits(self, limits=None, usage=None, free_models=None):
        """一次 apply 推送四条护栏的配置 + 计数 + free 名单（R3 必须同批）。

        limits   : {"reserve_credits","daily_token_limit","daily_credit_limit",
                    "model_daily_token_limit"}（缺省键保持原值；<=0 = 关闭）
        usage    : fold_daily_usage() 的产物。**None 保留上次计数**——设置改动
                   不会把已折叠的计数打回未知（D2）；传 dict 时，有账号但今日
                   无记录的 uid 折叠为 **0 而不是 None**（D4）。
        free_models : 与守卫同批推送的免费名单（R3：空集会拦住全部模型）。
        返回状态翻转列表（was/now），调用方据此只打印翻转（D3）。
        """
        a_mod = _acc()
        flips = []
        with a_mod._QUOTA_LOCK:
            accounts = list(self.accounts)
            # D3：翻转比对覆盖四条护栏（含 reserve 与 free 名单改动），
            # 快照必须取在应用之前 —— 只有状态真的变化才产生一条日志。
            was_state = {a.uid: (a.reserve_blocked(), a.daily_limit_blocked(),
                                 a.credit_limit_reached(),
                                 bool(a.blocked_model_names()))
                         for a in accounts}
            if limits:
                for key in ("reserve_credits", "daily_token_limit",
                            "daily_credit_limit", "model_daily_token_limit",
                            "expiring_window_days"):
                    if key not in limits:
                        continue
                    try:
                        val = max(0, int(limits.get(key) or 0))
                    except (TypeError, ValueError):
                        val = 0
                    for a in accounts:
                        setattr(a, key, val)
            if free_models is not None:
                names = frozenset(str(x) for x in (free_models or ()) if x)
                for a in accounts:
                    a.free_models = names
            if usage is not None:
                day = str(usage.get("day") or time.strftime("%Y-%m-%d"))[:10]
                tokens = usage.get("tokens") or {}
                credits = usage.get("credits") or {}
                per_model = usage.get("model_tokens") or {}
                for a in accounts:
                    uid = a.uid
                    a._daily_usage_day = day
                    a.daily_tokens_today = int(tokens.get(uid, 0) or 0)
                    a.daily_credits_today = float(credits.get(uid, 0) or 0)
                    a.model_daily_tokens = dict(per_model.get(uid) or {})
            for a in accounts:
                now = (a.reserve_blocked(), a.daily_limit_blocked(),
                       a.credit_limit_reached(),
                       bool(a.blocked_model_names()))
                if was_state.get(a.uid) != now:
                    flips.append({"uid": a.uid, "was": was_state.get(a.uid),
                                  "now": now})
            needs_refresher = any(
                a.reserve_credits or a.daily_token_limit
                or a.daily_credit_limit or a.model_daily_token_limit
                for a in accounts)
            credit_on = any(a.daily_credit_limit > 0 for a in accounts)
            free_count = len(accounts[0].free_models) if accounts else 0
        for f in flips:
            self.log("quota guard flip: %s was=%s now=%s"
                     % (f["uid"][:8], f["was"], f["now"]))
        if credit_on and free_count == 0:
            self.log("quota guard: daily_credit_limit 已启用但 free 名单为空 —— "
                     "credit 守卫会拦住**全部**模型（R3，请与守卫同批推送 is_free）",
                     level="WARN")
        if needs_refresher:
            self._ensure_quota_refresher()
        return flips

    def apply_settings(self, limits_data=None, free_models=None):
        """把运行设置里的护栏阈值推给全池（启动时 + 每次设置保存后各一次）。

        limits_data: qoder_settings.limits_data() 的三级作用域结构
                     （{"reserve_credits": {"global":0,"intl":0,"cn":0}, ...}）；
                     缺键/None 按 0 处理（= 关闭该护栏）。
        free_models: is_free 名单，**与阈值同批推送**（R3：空集会拦住全部模型）；
                     None = 保持池内现值（不覆盖）。

        逐账号按自己的 realm 取值（realm override > global），再复用
        apply_quota_limits 做翻转日志与「惰性启动后台刷新」。
        """
        a_mod = _acc()
        keys = ("reserve_credits", "daily_token_limit", "daily_credit_limit",
                "model_daily_token_limit", "expiring_window_days")
        limits = limits_data if isinstance(limits_data, dict) else {}
        flips = []
        with a_mod._QUOTA_LOCK:
            accounts = list(self.accounts)
            # 快照取在设值之前：这样通过设置页改阈值也会产生翻转日志（D3）。
            was_state = {a.uid: (a.reserve_blocked(), a.daily_limit_blocked(),
                                 a.credit_limit_reached(),
                                 bool(a.blocked_model_names()))
                         for a in accounts}
            for a in accounts:
                for key in keys:
                    setattr(a, key, a_mod._scope_limit_value(limits.get(key), a.realm))
            for a in accounts:
                now = (a.reserve_blocked(), a.daily_limit_blocked(),
                       a.credit_limit_reached(),
                       bool(a.blocked_model_names()))
                if was_state.get(a.uid) != now:
                    flips.append({"uid": a.uid, "was": was_state.get(a.uid),
                                  "now": now})
        for f in flips:
            self.log("quota guard flip (settings): %s was=%s now=%s"
                     % (f["uid"][:8], f["was"], f["now"]))
        return self.apply_quota_limits(free_models=free_models)

    def refresh_daily_usage(self, log_path=None):
        """折叠本地 usage -> 各账号当日计数（只读文件，不联网）。

        log_path 优先级（与 fold_daily_usage 同一套）：
          显式参数 > qoder_accounts.USAGE_LOG_OVERRIDE > QD_PROXY_USAGE_DIR
          > <包目录>/usage/usage.jsonl（与 qoder_proxy.USAGE_DIR 默认同源）。
        生产链路（CreditsRefresher）不传参 —— 夹具注入请用
        `QD_PROXY_USAGE_DIR=<dir>` 或 `qoder_accounts.USAGE_LOG_OVERRIDE=<file>`。
        """
        data = _acc().fold_daily_usage(log_path)
        self.apply_quota_limits(usage=data)
        return data

    def quota_enabled(self):
        """是否有账号开着至少一条护栏（决定 refresher 是否值得启动）。"""
        return any(a.reserve_credits or a.daily_token_limit
                   or a.daily_credit_limit or a.model_daily_token_limit
                   for a in self.accounts)

    def _ensure_quota_refresher(self):
        """惰性启动后台刷新（G1 的唯一周期性恢复路径，不能省）。"""
        if self.quota_refresher is None:
            self.quota_refresher = _acc().CreditsRefresher(self, log=self.log)
        if self.quota_enabled() and not self.quota_refresher.running():
            self.quota_refresher.start()
            self.log("quota refresher started (tick=%ds ttl=%.1fh)"
                     % (self.quota_refresher.interval_seconds,
                        self.quota_refresher.ttl_seconds / 3600.0))
        return self.quota_refresher

    # -- 选择与健康 --------------------------------------------------------
    def scope_uids(self, account_ids=None, account_groups=None, realm=None):
        """Resolve selectors: IDs OR groups, intersected with realm.

        Empty/missing selectors mean unrestricted (None); a configured selector
        with no matching accounts returns an empty set, never an unrestricted pool.
        The caller must recompute this scope for every request after group edits.
        """
        def values(raw):
            if raw is None:
                return set()
            if isinstance(raw, str):
                raw = [raw]
            if not isinstance(raw, (list, tuple, set, frozenset)):
                raise ValueError("account selectors must be lists")
            if any(not isinstance(value, str) for value in raw):
                raise ValueError("account selectors must contain strings")
            return {value.strip() for value in raw}

        ids, groups = values(account_ids), values(account_groups)
        if not ids and not groups:
            return None
        with self._lock:
            return {a.uid for a in self.accounts
                    if (not realm or realm == "all" or a.realm == realm)
                    and (a.uid in ids or a.group in groups)}

    def count_ready(self, realm=None, model=None, allowed_uids=None, allow_refresh=False):
        with self._lock:
            snapshot = [a for a in self.accounts
                        if (not realm or a.realm == realm)
                        and (allowed_uids is None or a.uid in allowed_uids)]
        ready_count = 0
        for a in snapshot:
            if not (a.enabled and a.access_token):
                continue
            try:
                ok = a.ready(model=model, allow_refresh=allow_refresh)
            except TypeError:
                ok = a.ready(model=model)
            if ok:
                ready_count += 1
        return ready_count

    def pick_for_session(self, realm=None, session_key=None, exclude=None, model=None,
                         allowed_uids=None):
        exclude = exclude or set()
        allowed = None if allowed_uids is None else frozenset(allowed_uids)
        if session_key:
            bound_uid = self.affinity.get(session_key)
            if bound_uid:
                account = self.get(bound_uid)
                if (bound_uid not in exclude and
                        (allowed is None or bound_uid in allowed) and account and
                        (not realm or account.realm == realm) and
                        account.ready(model=model)):
                    return account
                self.affinity.unbind(session_key)
        account = self.pick(realm=realm, exclude=exclude, model=model,
                            allowed_uids=allowed)
        if account and session_key:
            self.affinity.bind(session_key, account.uid)
        return account

    def _expiry_weight(self, account, model=None, window_days=None):
        """临期权重 = max(1, int(round(window - soonest_days)) + 1)（专属/SOTA 命中时 ×2）。

        离过期越近权重越大（线性）；地板 1 防止窗口边缘的号被饿死。
        window <= 0 或无法判断（soonest is None）-> 1，等同普通轮转。
        """
        window = window_days if (window_days is not None and window_days > 0) else (account.expiring_window_days or 0)
        if window <= 0:
            return 1
        summary = account.expiring_credit_summary(model=model)
        soonest = summary.get("soonest_days")
        if soonest is None:
            return 1
        try:
            base = max(1, int(round(float(window) - float(soonest))) + 1)
            return base * 2 if summary.get("matched_exclusive") else base
        except (TypeError, ValueError):
            return 1

    def _weighted_pick(self, candidates, model=None, window_days=None):
        """nginx smooth weighted round-robin（wb:2422 同算法）。

        每轮各账号累加权重、最大者胜、胜者回吐本轮总权重 —— 等权时退化为严格轮转。
        状态在 self._lock 内读写；_expiry_weights 是运行期状态（重启重置）。
        """
        if not candidates:
            return None
        weights = [self._expiry_weight(a, model=model, window_days=window_days) for a in candidates]
        total = sum(weights) or 1
        with self._lock:
            state = self._expiry_weights
            best_i, best_cur = 0, None
            for i, a in enumerate(candidates):
                cur = state.get(a.uid, 0) + weights[i]
                state[a.uid] = cur
                if best_cur is None or cur > best_cur:
                    best_i, best_cur = i, cur
            winner = candidates[best_i]
            state[winner.uid] = best_cur - total
            if len(state) > 256:        # 防无界增长：清掉不在本轮候选里的 uid
                keep = {a.uid for a in candidates}
                for uid in [u for u in state if u not in keep]:
                    state.pop(uid, None)
        return winner

    def _pick_expiring_first(self, realm=None, exclude=None, model=None, allowed_uids=None):
        """窗口内（临期）的可用账号里做加权轮询；没有候选 -> None（由 pick 回落）。"""
        exclude = exclude or set()
        with self._lock:
            snapshot = [a for a in self.accounts
                        if (not realm or a.realm == realm)
                        and (allowed_uids is None or a.uid in allowed_uids)]
        cands = [a for a in snapshot
                 if a.uid not in exclude and a.in_expiring_window(model=model)
                 and a.ready(model=model)]
        if not cands:
            return None
        return self._weighted_pick(cands, model=model)

    def _rotate_pick(self, realm=None, exclude=None, model=None, allowed_uids=None):
        """纯 round-robin + 两轮降权扫描（task-74 三族之三）。

        第一轮先跳过降权窗口内的账号（degraded()），第二轮不跳过——降权号仍然
        可用（不是封禁），只是没有更健康候选时才回落使用（不楔死）。无降权号
        的池行为与原实现逐字节一致。
        """
        exclude = exclude or set()
        with self._lock:
            snapshot = [a for a in self.accounts
                        if (not realm or a.realm == realm)
                        and (allowed_uids is None or a.uid in allowed_uids)]
            start = self._cursor
        total = len(snapshot)
        if total == 0:
            return None
        now = time.time()
        for skip_degraded in (True, False):
            for offset in range(total):
                index = (start + offset) % total
                account = snapshot[index]
                if account.uid in exclude:
                    continue
                if skip_degraded and account.degraded(now):
                    continue
                if account.ready(model=model):
                    with self._lock:
                        self._cursor = (index + 1) % total
                    return account
        return None

    def pick(self, realm=None, exclude=None, model=None, allowed_uids=None):
        """选号：临期积分优先（平滑加权），否则回落普通轮转。

        `expiring_window_days` 默认 0（R7）-> in_expiring_window() 恒 False ->
        _pick_expiring_first 返回 None -> 与旧的纯 round-robin **完全一致**。
        """
        account = self._pick_expiring_first(realm=realm, exclude=exclude,
                                            model=model, allowed_uids=allowed_uids)
        if account is not None:
            return account
        return self._rotate_pick(realm=realm, exclude=exclude, model=model,
                                 allowed_uids=allowed_uids)

    def representative(self, realm=None, allowed_uids=None):
        with self._lock:
            candidates = [a for a in self.accounts
                          if (not realm or a.realm == realm)
                          and (allowed_uids is None or a.uid in allowed_uids)]
            for account in candidates:
                if account.access_token:
                    return account
            return candidates[0] if candidates else None

    def set_enabled(self, uid, enabled):
        a = _acc()
        with self._lock:
            account = self.get(uid)
            if account is None:
                return None
            with a._SAVE_LOCK:
                with account._state_lock:
                    account.enabled = bool(enabled)
                    if enabled:
                        account.clear_error()
                account.save(self.dir)
            return account.public()

    def set_vpc(self, uid, value):
        """Publish a snapshot so in-flight requests keep their original endpoint.

        Serializes with the account's refresh lock (acquired BEFORE pool._lock to
        preserve strict lock order: _refresh_lock -> pool._lock -> _SAVE_LOCK ->
        _state_lock) so an in-flight token rotation never commits to a superseded
        snapshot and gets dropped.
        """
        a = _acc()
        override = a.normalize_vpc_override(value)
        with self._lock:
            existing = self.get(uid)
            if existing is None:
                return None
            a.realm_config_for(existing.realm, override)
            rlock = existing._refresh_lock
        with rlock:
            with self._lock:
                existing = self.get(uid)
                if existing is None:
                    return None
                a.realm_config_for(existing.realm, override)
                with existing._state_lock:
                    data = existing.to_dict()
                    data["vpcEndpoint"] = override
                    validated = a.Account(data, existing.path)
                    replacement = copy.copy(existing)
                    replacement._superseded = False
                    replacement.vpc_override = validated.vpc_override
                    replacement.vpc_endpoint = validated.vpc_endpoint
                    replacement.vpc_source = validated.vpc_source
                    replacement.domain = validated.domain
                    if existing.realm_config()["domain"] != replacement.realm_config()["domain"]:
                        replacement.credits = replacement.plan = None
                        replacement.last_checkin = ""
                        replacement.last_error = ""
                        replacement.cooldown_until = 0
                with a._VPC_LOCK:
                    a._VPC_ACCOUNTS.add(replacement)
                with a._SAVE_LOCK:
                    replacement.save(self.dir)
                    existing._superseded = True
                    existing.path = None
                    self.accounts[self.accounts.index(existing)] = replacement
            from qoder_sign import SESSIONS
            SESSIONS.invalidate(uid)
            return replacement.public()

    def set_all_enabled(self, enabled, realm=None):
        a = _acc()
        with self._lock:
            for account in self.accounts:
                if realm and account.realm != realm:
                    continue
                with a._SAVE_LOCK:
                    with account._state_lock:
                        account.enabled = bool(enabled)
                        if enabled:
                            account.clear_error()
                    account.save(self.dir)

    # -- 导入 / 导出 -------------------------------------------------------
    def preview_import_rows(self, rows, realm=None, overwrite=False, group=None):
        """报告 import_rows() 会做什么，不触碰账号池（Dry-Run）。"""
        a = _acc()
        preview = {"added": [], "updated": [], "skipped": [], "invalid": []}
        known = {acc.uid for acc in self.accounts}
        seen = set()
        for index, row in enumerate(rows):
            try:
                kwargs = a.normalise_import_row(row, realm=realm, group=group)
            except Exception as exc:
                preview["invalid"].append({"index": index + 1, "reason": str(exc)})
                continue
            uid = kwargs["uid"]
            if uid in seen:
                preview["skipped"].append({"uid": uid,
                                           "reason": "duplicate inside the document"})
            elif uid in known and not overwrite:
                preview["skipped"].append({"uid": uid, "reason": "already exists"})
            elif uid in known:
                preview["updated"].append(uid)
            else:
                preview["added"].append(uid)
            seen.add(uid)
        return preview

    def import_rows(self, rows, realm=None, overwrite=False, group=None):
        """从导出/外部文档批量导入账号。

        返回报告：added / updated / skipped / invalid。
        一行解析失败不影响其余行；全部解析通过才写盘。
        """
        a = _acc()
        added, updated, skipped, invalid = [], [], [], []
        seen = set()
        for index, row in enumerate(rows):
            try:
                kwargs = a.normalise_import_row(row, realm=realm, group=group)
            except Exception as exc:
                invalid.append({"index": index + 1, "reason": str(exc)})
                continue
            uid = kwargs["uid"]
            if uid in seen:
                skipped.append({"uid": uid,
                                "reason": "duplicate inside the document"})
                continue
            seen.add(uid)
            existing = self.get(uid) is not None
            if existing and not overwrite:
                skipped.append({"uid": uid, "reason": "already exists"})
                continue
            try:
                self.add(a.Account(kwargs))
            except Exception as exc:
                invalid.append({"index": index + 1, "reason": str(exc)})
                continue
            (updated if existing else added).append(uid)
        return {
            "added": added,
            "updated": updated,
            "skipped": skipped,
            "invalid": invalid,
        }

    # -- OAuth 设备授权登录 ------------------------------------------------
    @staticmethod
    def _local_machine_id(realm, vpc=None):
        """读取本机官方客户端的 machine_id（优先，保持设备一致），缺则生成。"""
        for auth_dir in _acc().cli_auth_dirs(realm, vpc):
            try:
                with open(os.path.join(auth_dir, "machine_id"),
                          encoding="utf-8") as fh:
                    mid = fh.read().strip()
                if mid:
                    return mid
            except Exception:
                pass
        return str(uuid.uuid4())

    def start_login(self, realm="cn", platform="CLI", vpc=None):
        """构造 PKCE 设备授权 URL（浏览器打开完成授权）。

        双区 URL 参数差异（官方逆向）：
          CN   : challenge, challenge_method, nonce(带横线), redirect_uri,
                 client_id, machine_id
          Intl : challenge, challenge_method, nonce(32-hex), client_id,
                 machine_id（新协议带 client_id/machine_id、不带 redirect_uri）
        """
        a = _acc()
        cfg = a.realm_config_for(realm, vpc)
        verifier, challenge = a._make_pkce()
        nonce = uuid.uuid4().hex if not cfg["nonce_dashed"] else str(uuid.uuid4())
        q = {
            "challenge": challenge,
            "challenge_method": "S256",
            "nonce": nonce,
        }
        if cfg.get("send_redirect_uri"):
            q["redirect_uri"] = cfg["redirect_uri"]
        if cfg.get("send_client_id"):
            q["client_id"] = cfg["client_id"]
            q["machine_id"] = self._local_machine_id(realm, vpc)
        auth_url = cfg["website"] + "/device/selectAccounts?" + urllib.parse.urlencode(q)
        state = "qd-" + secrets.token_urlsafe(16)
        now = time.time()
        with self._lock:
            expired = [k for k, v in self.logins.items()
                       if now - float(v.get("created") or 0) > a.LOGIN_TTL_SECONDS]
            for k in expired:
                self.logins.pop(k, None)
            while len(self.logins) >= 128:
                oldest = min(self.logins.items(),
                             key=lambda kv: float(kv[1].get("created") or 0))[0]
                self.logins.pop(oldest, None)
            self.logins[state] = {
                "created": now,
                "verifier": verifier,
                "nonce": nonce,
                "region": realm,
                "platform": platform,
                "endpoint_config": dict(cfg),
                "vpc_override": a.normalize_vpc_override(vpc),
            }
        return {"state": state, "authUrl": auth_url, "realm": realm,
                "platform": platform, "vpcEndpoint": cfg.get("vpc_instance", "")}

    def poll_login(self, state, expected_uid=None):
        a = _acc()
        state = str(state or "").strip()
        with self._lock:
            info = self.logins.get(state)
        if not info:
            return {"status": "unknown",
                    "message": "state not recognised - start the login again"}
        if time.time() - info["created"] > a.LOGIN_TTL_SECONDS:
            with self._lock:
                self.logins.pop(state, None)
            return {"status": "expired", "message": "login window expired - start again"}
        realm = info.get("region") or "cn"
        cfg = info.get("endpoint_config") or a.get_realm_config(realm)
        q = urllib.parse.urlencode({
            "nonce": info["nonce"],
            "verifier": info["verifier"],
            "challenge_method": "S256",
        })
        url = cfg["openapi"] + a.PATH_DEVICE_POLL + "?" + q
        a.validate_public_http_url(url)
        # task-80 判定：本调用**不带账号凭证**（device flow 的 nonce/verifier
        # challenge，无 Authorization），且依赖原始 HTTPError 语义
        # （404/202 = 尚未授权 -> pending）——**故意保留直连**，不收口。
        req = urllib.request.Request(url, method="GET", headers={
            "Accept": "application/json",
            "User-Agent": "QoderWork",
        })
        try:
            with a._opener_for_request().open(req, timeout=20) as resp:
                raw = resp.read().decode("utf-8")
                status = resp.status
        except urllib.error.HTTPError as exc:
            # 404 / 202 = 用户尚未完成授权（继续轮询）
            if exc.code in (404, 202):
                return {"status": "pending",
                        "message": "等待浏览器完成 Qoder 设备授权"}
            try:
                body = exc.read().decode("utf-8", "replace")
            except Exception:
                body = ""
            return {"status": "error", "message": "poll http %d %s" % (exc.code, body[:160])}
        except Exception as exc:
            return {"status": "pending", "message": "poll error: %s" % exc}
        if status in (404, 202):
            return {"status": "pending", "message": "等待浏览器完成 Qoder 设备授权"}
        try:
            data = json.loads(raw)
        except Exception:
            return {"status": "pending", "message": "waiting for grant"}
        token = data.get("token") or data.get("device_token") or ""
        if not token:
            return {"status": "pending", "message": "waiting for token"}

        uid = str(data.get("user_id") or "")
        nickname = ""
        # 拉取 userinfo 补全昵称/用户类型（尽力而为，不阻塞入库）
        try:
            ui_url = cfg["openapi"] + a.PATH_USERINFO
            # task-80 收口（P1-2 第一步）：本调用**携带账号凭证**
            # （Authorization: Bearer <token>），必须走统一出站函数 http_json
            # ——它是「所有带凭证调用都过同一出口」的唯一保证点（未来若上
            # 出站代理/审计，自动覆盖）。语义保持：retries=1（原实现单次）、
            # URL 校验由 http_json 内部执行、失败仍由外层 except 兜底。
            ui = a.http_json(ui_url, method="GET", headers={
                "Accept": "application/json",
                "User-Agent": cfg.get("ua") or a.CLIENT_UA,
                "Authorization": "Bearer " + token,
            }, timeout=15, retries=1)
            uid = str(ui.get("id") or uid)
            nickname = str(ui.get("name") or "")
            user_type = str(ui.get("user_type") or "") or a.DEFAULT_USER_TYPE
            org_id = str(ui.get("organization_id") or ui.get("organizationId") or "")
            org_name = str(ui.get("organization_name") or ui.get("organizationName") or "")
        except Exception:
            user_type, org_id, org_name = a.DEFAULT_USER_TYPE, "", ""

        account = a.Account({
            "uid": uid or ("q-" + uuid.uuid4().hex[:24]),
            "nickname": nickname or ("u" + (uid[-8:] if uid else "")),
            "domain": cfg["domain"],
            "realm": realm,
            "vpcEndpoint": info.get("vpc_override"),
            "platform": info.get("platform") or "CLI",
            "accessToken": token,
            "refreshToken": data.get("refresh_token") or "",
            "expiresAt": a._device_expiry(data),
            "source": "oauth",
            "enabled": True,
            "userType": user_type,
            "organizationId": org_id,
            "organizationName": org_name,
        })
        want_uid = str(expected_uid or "").strip()
        with self._lock:
            if self.logins.get(state) is not info:
                return {"status": "cancelled", "message": "login was cancelled"}
            if want_uid and account.uid != want_uid:
                self.logins.pop(state, None)
                return {
                    "status": "account_mismatch",
                    "expected_uid": want_uid,
                    "got_uid": account.uid,
                    "account": account.public(),
                }
            self.add(account)
            self.logins.pop(state, None)
        return {"status": "ok", "account": account.public()}

    def cancel_login(self, state):
        with self._lock:
            return self.logins.pop(state, None) is not None

    # -- PAT 导入 ----------------------------------------------------------
    def import_pat(self, pat, realm="cn", vpc=None):
        """导入 pt- 个人访问令牌：交换 jobToken 并拉取身份后入库。"""
        a = _acc()
        pat = str(pat or "").strip()
        if not pat.startswith("pt-"):
            raise ValueError("PAT must start with pt-")
        cfg = a.realm_config_for(realm, vpc)
        endpoint_scope = a._VpcEndpointScope(cfg)  # retain until exchange and save finish
        data = a.http_json(cfg["openapi"] + a.PATH_JOB_EXCHANGE,
                           data=json.dumps({"personal_token": pat}).encode(),
                           method="POST",
                           headers={"Content-Type": "application/json",
                                    "Accept": "application/json",
                                    "User-Agent": cfg.get("ua") or a.CLIENT_UA},
                           timeout=30)
        token = data.get("token") or ""
        if not token:
            raise ValueError("jobToken exchange returned no token")
        uid, nickname, user_type, org_id, org_name = "", "", a.DEFAULT_USER_TYPE, "", ""
        try:
            ui = a.http_json(cfg["openapi"] + a.PATH_USERINFO, method="GET",
                             headers={"Accept": "application/json",
                                      "User-Agent": cfg.get("ua") or a.CLIENT_UA,
                                      "Authorization": "Bearer " + token},
                             timeout=15, retries=2)
            uid = str(ui.get("id") or "")
            nickname = str(ui.get("name") or "")
            user_type = str(ui.get("user_type") or "") or a.DEFAULT_USER_TYPE
            org_id = str(ui.get("organization_id") or ui.get("organizationId") or "")
            org_name = str(ui.get("organization_name") or ui.get("organizationName") or "")
        except Exception:
            pass
        if data.get("expires_in"):
            exp = int(time.time() + int(data["expires_in"]) / 1000)
        else:
            exp = int(time.time()) + 24 * 3600
        account = a.Account({
            "uid": uid or ("p-" + uuid.uuid4().hex[:24]),
            "nickname": nickname or ("u" + (uid[-8:] if uid else uid[:8])),
            "domain": cfg["domain"],
            "realm": realm,
            "vpcEndpoint": a.normalize_vpc_override(vpc),
            "platform": "CLI",
            "accessToken": token,
            "refreshToken": data.get("refresh_token") or "",
            "personalToken": pat,
            "expiresAt": exp,
            "source": "pat",
            "enabled": True,
            "userType": user_type,
            "organizationId": org_id,
            "organizationName": org_name,
        })
        self.add(account)
        return account
