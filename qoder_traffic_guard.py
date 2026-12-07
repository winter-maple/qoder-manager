"""qoder_traffic_guard.py —— 单号并发租约（心跳续租 + 软上限）、滑动窗口自适应节流与签到稳定错峰。

纯 Python 标准库实现，无第三方依赖：
1. AdaptiveThrottle：60 桶环形滑动窗口统计排队率与 429 频控率，带迟滞（只紧不松）
   自动降档收紧并发与最小间隔，连续两个干净窗口后逐级恢复。
2. 并发租约（acquire_lease / touch_lease / release_lease）：
   - 活跃长流式响应通过 touch_lease 刷新心跳，避免 10+ 分钟思考/工具流被误判为泄漏租约；
   - 等待超时后启用**有上限**的软放行（limit * QD_TRAFFIC_SOFT_LIMIT_MULT，默认 2 倍），
     耗尽即抛 TrafficGuardRejected（HTTP 429 + Retry-After），防止无限击穿把单号打挂。
3. checkin_stagger_offset：按账号 UID SHA-256 哈希在错峰窗口内分配跨天稳定的偏移，
   避免多账号同一秒齐刷签到，也不让单账号行为画像逐日漂移。
"""
import hashlib
import os
import secrets
import struct
import threading
import time
import weakref

_SYS_RAND = secrets.SystemRandom()

THROTTLE_NORMAL = 0
THROTTLE_TIGHT = 1
THROTTLE_STRICT = 2

_LEVEL_NAMES = {
    THROTTLE_NORMAL: "normal",
    THROTTLE_TIGHT: "tight",
    THROTTLE_STRICT: "strict",
}

_ENV_ON = frozenset(("1", "on", "true", "yes", "enable", "enabled"))
_ENV_OFF = frozenset(("0", "off", "false", "no", "disable", "disabled"))


class TrafficGuardRejected(Exception):
    """并发硬上限已满（主租约 + 软放行上限均耗尽）时抛出。"""

    def __init__(self, retry_after=5, detail="account concurrency hard cap reached"):
        super().__init__(detail)
        self.retry_after = max(1, int(retry_after or 5))
        self.detail = str(detail or "account concurrency hard cap reached")


def adaptive_throttle_enabled(traffic_guard_mode=""):
    """QD_ADAPTIVE_THROTTLE 显式开关优先；未设置时在 QD_TRAFFIC_GUARD=on 下默认启用。"""
    raw = str(os.environ.get("QD_ADAPTIVE_THROTTLE") or "").strip().lower()
    if raw in _ENV_ON:
        return True
    if raw in _ENV_OFF:
        return False
    return str(traffic_guard_mode or "").strip().lower() == "on"


def soft_limit_multiplier():
    """等待超时后软放行上限倍率（QD_TRAFFIC_SOFT_LIMIT_MULT，默认 2，<=0 表示严格不软放行）。"""
    raw = os.environ.get("QD_TRAFFIC_SOFT_LIMIT_MULT")
    if raw is None or not str(raw).strip():
        return 2
    try:
        return max(0, int(raw))
    except (TypeError, ValueError):
        return 2


def true_random_uniform(lo, hi):
    """使用操作系统真随机源（secrets.SystemRandom）生成 [lo, hi] 抖动。"""
    if hi <= lo:
        return float(lo)
    return _SYS_RAND.uniform(float(lo), float(hi))


def checkin_stagger_secs():
    """签到稳定错峰窗口秒数（QD_CHECKIN_STAGGER_SECS，默认 0；调度器可传入窗口值）。"""
    raw = os.environ.get("QD_CHECKIN_STAGGER_SECS")
    if raw is None or not str(raw).strip():
        return 0
    try:
        return max(0, min(600, int(raw)))
    except (TypeError, ValueError):
        return 0


def checkin_stagger_offset(uid, window_secs=60):
    """按账号 UID 稳定派生 [0, window_secs] 内的固定错峰偏移（秒）。

    同一账号每天落点稳定（避免画像漂移），不同账号在窗口内均匀打散。
    """
    window = max(0, int(window_secs or 0))
    if window <= 0:
        return 0.0
    digest = hashlib.sha256(("checkin-stagger:" + str(uid or "")).encode("utf-8")).digest()
    val = struct.unpack(">Q", digest[:8])[0]
    return float(val % (window * 10 + 1)) / 10.0


class AdaptiveThrottle(object):
    """基于 60 桶环形滑动窗口的全局自适应节流器（只紧不松 + 迟滞恢复）。"""

    BUCKETS = 60

    def __init__(self, window_sec=None, hold_ms=None,
                 queue_tight_pct=5.0, rate_tight_pct=2.0,
                 queue_recover_pct=1.0, rate_recover_pct=0.5,
                 consec_queue_trigger=3, recover_clean_windows=2,
                 clock=None):
        if window_sec is None:
            try:
                window_sec = max(10, int(os.environ.get("QD_THROTTLE_WINDOW_SEC") or 300))
            except (TypeError, ValueError):
                window_sec = 300
        if hold_ms is None:
            try:
                hold_ms = max(100, int(os.environ.get("QD_THROTTLE_HOLD_MS") or 1500))
            except (TypeError, ValueError):
                hold_ms = 1500
        self.window_sec = max(6.0, float(window_sec))
        self.bucket_sec = max(0.1, self.window_sec / float(self.BUCKETS))
        self.hold_sec = float(hold_ms) / 1000.0
        self.queue_tight_pct = float(queue_tight_pct)
        self.rate_tight_pct = float(rate_tight_pct)
        self.queue_recover_pct = float(queue_recover_pct)
        self.rate_recover_pct = float(rate_recover_pct)
        self.consec_queue_trigger = max(1, int(consec_queue_trigger))
        self.recover_clean_windows = max(1, int(recover_clean_windows))
        self._clock = clock or time.monotonic
        self._lock = threading.Lock()
        self._buckets = [[0, 0, 0, 0, 0] for _ in range(self.BUCKETS)]  # [epoch, req, ok, queue, rate]
        self._level = THROTTLE_NORMAL
        self._level_changed_at = self._clock()
        self._last_dirty_at = self._level_changed_at
        self._consec_queue = 0
        self._consec_rate = 0

    def _slot(self, now):
        epoch = int(now / self.bucket_sec)
        idx = epoch % self.BUCKETS
        b = self._buckets[idx]
        if b[0] != epoch:
            b[0] = epoch
            b[1] = b[2] = b[3] = b[4] = 0
        return b, epoch

    def _totals_locked(self, now):
        cur_epoch = int(now / self.bucket_sec)
        cutoff = cur_epoch - self.BUCKETS + 1
        req = ok = q = r = 0
        for b in self._buckets:
            if b[0] >= cutoff and b[0] <= cur_epoch and b[0] > 0:
                req += b[1]
                ok += b[2]
                q += b[3]
                r += b[4]
        return req, ok, q, r

    def _evaluate_locked(self, now):
        req, _ok, q, r = self._totals_locked(now)
        denom = max(req, q + r)
        q_pct = (100.0 * q / denom) if denom > 0 else 0.0
        r_pct = (100.0 * r / denom) if denom > 0 else 0.0

        severe = (
            (denom >= 5 and (q_pct >= self.queue_tight_pct * 3.0 or r_pct >= self.rate_tight_pct * 3.0))
            or self._consec_queue >= self.consec_queue_trigger * 2
            or self._consec_rate >= self.consec_queue_trigger
        )
        tight = (
            (denom >= 3 and (q_pct >= self.queue_tight_pct or r_pct >= self.rate_tight_pct))
            or self._consec_queue >= self.consec_queue_trigger
            or self._consec_rate >= 2
        )

        if severe and self._level < THROTTLE_STRICT:
            self._level = THROTTLE_STRICT
            self._level_changed_at = now
            self._last_dirty_at = now
        elif tight and self._level < THROTTLE_TIGHT:
            self._level = THROTTLE_TIGHT
            self._level_changed_at = now
            self._last_dirty_at = now
        elif self._level > THROTTLE_NORMAL:
            rates_clean = (q_pct < self.queue_recover_pct and r_pct < self.rate_recover_pct)
            if not rates_clean:
                self._last_dirty_at = now
                return
            if self._consec_queue != 0 or self._consec_rate != 0:
                return
            since = max(self._level_changed_at, self._last_dirty_at)
            elapsed = now - since
            need = self.window_sec * self.recover_clean_windows
            if elapsed >= need:
                self._level -= 1
                self._level_changed_at = now

    def note_request(self):
        with self._lock:
            now = self._clock()
            b, _ = self._slot(now)
            b[1] += 1
            self._evaluate_locked(now)

    def note_success(self):
        with self._lock:
            now = self._clock()
            b, _ = self._slot(now)
            b[2] += 1
            self._consec_queue = 0
            self._consec_rate = 0
            self._evaluate_locked(now)

    def note_queue(self):
        with self._lock:
            now = self._clock()
            b, _ = self._slot(now)
            b[3] += 1
            self._consec_queue += 1
            self._last_dirty_at = now
            self._evaluate_locked(now)

    def note_rate(self):
        with self._lock:
            now = self._clock()
            b, _ = self._slot(now)
            b[4] += 1
            self._consec_rate += 1
            self._last_dirty_at = now
            self._evaluate_locked(now)

    def level(self):
        with self._lock:
            now = self._clock()
            self._evaluate_locked(now)
            return self._level

    def effective_limits(self, base_concurrency, base_min_gap, *, enabled=True):
        """只紧不松：在基础并发和间隔之上按当前节流档位收紧。"""
        base_c = max(1, int(base_concurrency or 1))
        base_g = max(0.0, float(base_min_gap or 0.0))
        if not enabled:
            return base_c, base_g
        lvl = self.level()
        if lvl == THROTTLE_NORMAL:
            return base_c, base_g
        if lvl == THROTTLE_TIGHT:
            return min(base_c, max(1, base_c // 2)), max(base_g, self.hold_sec)
        return 1, max(base_g, self.hold_sec * 2.0)

    def snapshot(self, *, enabled=True):
        with self._lock:
            now = self._clock()
            self._evaluate_locked(now)
            req, ok, q, r = self._totals_locked(now)
            denom = max(req, q + r)
            return {
                "enabled": bool(enabled),
                "level": self._level,
                "level_name": _LEVEL_NAMES.get(self._level, "normal"),
                "window_sec": int(self.window_sec),
                "requests": req,
                "success": ok,
                "queue": q,
                "rate": r,
                "queue_pct": round(100.0 * q / denom, 2) if denom > 0 else 0.0,
                "rate_pct": round(100.0 * r / denom, 2) if denom > 0 else 0.0,
                "consec_queue": self._consec_queue,
                "consec_rate": self._consec_rate,
            }


def _get_mono_map(account, attr):
    m = getattr(account, attr, None)
    if isinstance(m, dict):
        return m
    m = {}
    try:
        setattr(account, attr, m)
    except Exception:
        pass
    return m


def _prune_expired_locked(account, mono_now, wall_now, lease_ttl):
    """在锁内原地清理过期租约（不替换字典对象，维持同 UID 共享引用）。

    运行期租约统一按 monotonic 时钟判定 TTL，免疫系统墙钟前后跳变；
    若遇到外部手工注入、缺少单调时间戳的条目，则安全回退到墙钟判定。
    """
    leases = getattr(account, "team_leases", None)
    if not isinstance(leases, dict):
        leases = {}
        account.team_leases = leases
    soft = getattr(account, "team_soft_leases", None)
    if not isinstance(soft, dict):
        soft = {}
        account.team_soft_leases = soft
    leases_mono = _get_mono_map(account, "_team_leases_mono")
    soft_mono = _get_mono_map(account, "_team_soft_leases_mono")

    for store, mono_store in ((leases, leases_mono), (soft, soft_mono)):
        dead = []
        for lid, wall_ts in list(store.items()):
            m_ts = mono_store.get(lid)
            if m_ts is not None:
                if mono_now - m_ts >= lease_ttl:
                    dead.append(lid)
            else:
                try:
                    if wall_now - float(wall_ts) >= lease_ttl:
                        dead.append(lid)
                except (TypeError, ValueError):
                    dead.append(lid)
        for lid in dead:
            store.pop(lid, None)
            mono_store.pop(lid, None)
        for lid in list(mono_store):
            if lid not in store:
                mono_store.pop(lid, None)
    return leases, soft, leases_mono, soft_mono


def touch_lease(account, lease_id, now=None, clock=None):
    """刷新活跃租约心跳，防止长建流/长思考/读阻塞被 lease_ttl 清理误回收。"""
    if not lease_id or account is None:
        return False
    lock = getattr(account, "_team_lock", None)
    if lock is None:
        return False
    mono_fn = clock or time.monotonic
    mono_ts = float(mono_fn()) if now is None else float(now)
    wall_ts = time.time() if now is None else float(now)
    with lock:
        leases = getattr(account, "team_leases", None)
        if isinstance(leases, dict) and lease_id in leases:
            leases[lease_id] = wall_ts
            _get_mono_map(account, "_team_leases_mono")[lease_id] = mono_ts
            return True
        soft = getattr(account, "team_soft_leases", None)
        if isinstance(soft, dict) and lease_id in soft:
            soft[lease_id] = wall_ts
            _get_mono_map(account, "_team_soft_leases_mono")[lease_id] = mono_ts
            return True
    return False


def _get_team_cond(account):
    """Return a Condition bound to account._team_lock (lazily created for stub accounts)."""
    lock = getattr(account, "_team_lock", None)
    if lock is None:
        return None
    cond = getattr(account, "_team_cond", None)
    if cond is not None:
        return cond
    with lock:
        cond = getattr(account, "_team_cond", None)
        if cond is None:
            cond = threading.Condition(lock)
            try:
                account._team_cond = cond
            except Exception:
                return None
        return cond


def release_lease(account, lease_id):
    """释放主租约或软放行租约（幂等），并立即唤醒等待队列。"""
    if not lease_id or account is None:
        return
    cond = _get_team_cond(account)
    if cond is not None:
        with cond:
            leases = getattr(account, "team_leases", None)
            if isinstance(leases, dict):
                leases.pop(lease_id, None)
            soft = getattr(account, "team_soft_leases", None)
            if isinstance(soft, dict):
                soft.pop(lease_id, None)
            leases_mono = getattr(account, "_team_leases_mono", None)
            if isinstance(leases_mono, dict):
                leases_mono.pop(lease_id, None)
            soft_mono = getattr(account, "_team_soft_leases_mono", None)
            if isinstance(soft_mono, dict):
                soft_mono.pop(lease_id, None)
            cond.notify_all()
        return
    lock = getattr(account, "_team_lock", None)
    if lock is None:
        return
    with lock:
        leases = getattr(account, "team_leases", None)
        if isinstance(leases, dict):
            leases.pop(lease_id, None)
        soft = getattr(account, "team_soft_leases", None)
        if isinstance(soft, dict):
            soft.pop(lease_id, None)
        leases_mono = getattr(account, "_team_leases_mono", None)
        if isinstance(leases_mono, dict):
            leases_mono.pop(lease_id, None)
        soft_mono = getattr(account, "_team_soft_leases_mono", None)
        if isinstance(soft_mono, dict):
            soft_mono.pop(lease_id, None)


class _LeaseHeartbeater(object):
    """全局单线程活跃租约心跳器（按需启停），覆盖建流、重试等待与静默读阻塞全过程。"""

    def __init__(self):
        self._lock = threading.RLock()
        self._cond = threading.Condition(self._lock)
        self._entries = {}      # token -> [account, lease_id, interval, next_due, clock]
        self._finalizers = {}   # token -> weakref.finalize
        self._next_token = 0
        self._thread = None

    def register(self, account, lease_id, interval=30.0, clock=None, owner=None):
        if not lease_id or account is None or getattr(account, "_team_lock", None) is None:
            return None
        iv = max(0.02, float(interval or 30.0))
        clk = clock or time.monotonic
        with self._cond:
            self._next_token += 1
            token = self._next_token
            self._entries[token] = [account, lease_id, iv, float(clk()) + iv, clk]
            if owner is not None:
                try:
                    self._finalizers[token] = weakref.finalize(owner, self.unregister, token)
                except TypeError:
                    pass
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(
                    target=self._run, name="qd-lease-heartbeat", daemon=True)
                self._thread.start()
            self._cond.notify_all()
            return token

    def bind_owner(self, token, owner):
        if token is None or owner is None:
            return
        with self._cond:
            if token not in self._entries:
                return
            old = self._finalizers.pop(token, None)
            if old is not None:
                old.detach()
            try:
                self._finalizers[token] = weakref.finalize(owner, self.unregister, token)
            except TypeError:
                pass

    def unregister(self, token):
        if token is None:
            return
        with self._cond:
            self._entries.pop(token, None)
            fin = self._finalizers.pop(token, None)
            if fin is not None:
                fin.detach()
            self._cond.notify_all()

    def _run(self):
        while True:
            due_items = []
            with self._cond:
                if not self._entries:
                    self._cond.wait(timeout=30.0)
                    if not self._entries:
                        self._thread = None
                        return
                    continue
                wait_s = None
                for token, rec in list(self._entries.items()):
                    account, lease_id, iv, next_due, clk = rec
                    now = float(clk())
                    rem = next_due - now
                    if rem <= 0.0:
                        due_items.append((token, account, lease_id, clk))
                        rec[3] = now + iv
                    elif wait_s is None or rem < wait_s:
                        wait_s = rem
                if not due_items:
                    self._cond.wait(timeout=min(wait_s if wait_s is not None else 5.0, 5.0))
                    continue
            dead_tokens = []
            for token, account, lease_id, clk in due_items:
                try:
                    alive = touch_lease(account, lease_id, clock=clk)
                except Exception:
                    alive = False
                if not alive:
                    dead_tokens.append(token)
            if dead_tokens:
                with self._cond:
                    for token in dead_tokens:
                        self._entries.pop(token, None)
                        fin = self._finalizers.pop(token, None)
                        if fin is not None:
                            fin.detach()


_HEARTBEATER = _LeaseHeartbeater()


def register_heartbeat(account, lease_id, interval=30.0, clock=None, owner=None):
    return _HEARTBEATER.register(account, lease_id, interval=interval, clock=clock, owner=owner)


def bind_heartbeat_owner(token, owner):
    _HEARTBEATER.bind_owner(token, owner)


def unregister_heartbeat(token):
    _HEARTBEATER.unregister(token)


def acquire_lease(account, *, base_limit=1, base_gap=0.4, wait_secs=30.0,
                  soft_mult=2, lease_ttl=600.0, throttle=None,
                  throttle_enabled=False, log_warn=None, clock=None):
    """获取单账号并发租约（单调时钟 TTL + 锁内最小间隔守卫 + 自适应节流 + 有上限软放行）。

    返回 (lease_id, is_soft)；当主租约与软放行硬上限均满时抛出 TrafficGuardRejected。
    """
    import uuid
    eff_limit, eff_gap = (
        throttle.effective_limits(base_limit, base_gap, enabled=throttle_enabled)
        if throttle is not None else (max(1, int(base_limit or 1)), max(0.0, float(base_gap or 0.0)))
    )
    mono_fn = clock or time.monotonic
    mono_start = float(mono_fn())
    slot_deadline = mono_start + max(0.0, float(wait_secs))
    # 最小间隔在同一临界区内检查，即使 wait_secs=0 也会尊重 eff_gap（总上限 5s 防止极端配置卡死）
    gap_deadline = max(
        slot_deadline,
        mono_start + min(max(0.0, eff_gap) * max(1, eff_limit) + 0.1, 5.0),
    )
    cond = _get_team_cond(account)
    if cond is None:
        cond = threading.Condition(account._team_lock)

    warn_args = None
    with cond:
        while True:
            mono_now = float(mono_fn())
            wall_now = time.time()
            leases, soft, leases_mono, soft_mono = _prune_expired_locked(
                account, mono_now, wall_now, lease_ttl)
            last_mono = float(getattr(account, "_team_last_start_mono", 0.0) or 0.0)
            gap_rem = (last_mono + eff_gap - mono_now) if (last_mono > 0.0 and eff_gap > 0.0) else 0.0
            if len(leases) < eff_limit:
                if gap_rem <= 0.0 or mono_now >= gap_deadline:
                    lid = uuid.uuid4().hex
                    leases[lid] = wall_now
                    leases_mono[lid] = mono_now
                    account.team_last_start = wall_now
                    account._team_last_start_mono = mono_now
                    return lid, False
                wait_for = min(gap_rem, max(0.001, gap_deadline - mono_now), 0.5)
                cond.wait(timeout=wait_for)
                continue
            remaining = slot_deadline - mono_now
            if remaining <= 0.0:
                break
            cond.wait(timeout=min(remaining, 0.5))

        # 等待超时：检查有上限的软放行配额（总并发上限 = eff_limit * soft_mult）
        mult = max(0, int(soft_mult))
        hard_cap = eff_limit * mult if mult > 1 else eff_limit
        mono_now = float(mono_fn())
        wall_now = time.time()
        leases, soft, leases_mono, soft_mono = _prune_expired_locked(
            account, mono_now, wall_now, lease_ttl)
        total_active = len(leases) + len(soft)
        if mult >= 2 and total_active < hard_cap:
            lid = "soft-" + uuid.uuid4().hex
            soft[lid] = wall_now
            soft_mono[lid] = mono_now
            account.team_last_start = wall_now
            account._team_last_start_mono = mono_now
            warn_args = ("soft", eff_limit, total_active + 1, hard_cap)
            soft_result = (lid, True)
        else:
            warn_args = ("reject", eff_limit, total_active, hard_cap)
            soft_result = None

    if warn_args is not None and callable(log_warn):
        log_warn(*warn_args)
    if soft_result is not None:
        return soft_result
    retry_after = max(2, int(round(max(eff_gap * 2.0, 3.0))))
    raise TrafficGuardRejected(
        retry_after=retry_after,
        detail="account concurrency hard cap reached (%d/%d)" % (total_active, hard_cap),
    )
