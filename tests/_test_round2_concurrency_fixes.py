# -*- coding: utf-8 -*-
"""Round 2 concurrency & state-machine audit regression suite (all 15 findings + hot concurrency setting)."""
import io
import json
import os
import sys
import tempfile
import threading
import time
import types
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _suite_head import *  # noqa: F401,F403

P, A = bootstrap()
import qoder_http_pool as HP
import qoder_keepalive as K
import qoder_scheduler as S
import qoder_settings as ST
import qoder_traffic_guard as TG
import qoder_wb_compat as WB

declare_suite(
    __file__,
    [
        "qoder_accounts.py",
        "qoder_proxy.py",
        "qoder_traffic_guard.py",
        "qoder_http_pool.py",
        "qoder_scheduler.py",
        "qoder_keepalive.py",
        "qoder_settings.py",
        "qoder_wb_compat.py",
    ],
)


# ----------------------------------------------------------------------------
# #1 Account.save() builds snapshot inside _SAVE_LOCK (no stale overwrite)
# ----------------------------------------------------------------------------
print("[1] Account.save(): snapshot generated inside _SAVE_LOCK")
with tempfile.TemporaryDirectory(prefix="r2-save-") as tmp:
    acc = A.Account({
        "uid": "u-save-race",
        "realm": "cn",
        "accessToken": "dt-old",
        "refreshToken": "drt-old",
        "enabled": True,
    })
    acc.save(tmp)

    entered_save_a = threading.Event()
    orig_to_dict = acc.to_dict
    to_dict_held_lock = []

    def _spy_to_dict():
        # Must already hold _SAVE_LOCK when snapshot is built
        acquired = A._SAVE_LOCK.acquire(blocking=False)
        # Note: RLock is reentrant for same thread, so check via thread ownership:
        # We verify serialization via Thread B holding _SAVE_LOCK while Thread A blocks before to_dict.
        if acquired:
            A._SAVE_LOCK.release()
        to_dict_held_lock.append(threading.current_thread().name)
        return orig_to_dict()

    acc.to_dict = _spy_to_dict

    # Thread B acquires _SAVE_LOCK first; Thread A calls acc.save(tmp) and MUST wait
    # before calling to_dict(). Thread B updates credentials + enabled=False and saves,
    # then releases _SAVE_LOCK so Thread A proceeds with fresh fields.
    b_locked = threading.Event()
    b_done = threading.Event()

    def _thread_b():
        with A._SAVE_LOCK:
            b_locked.set()
            entered_save_a.wait(timeout=2.0)
            time.sleep(0.05)  # Give Thread A time to reach _SAVE_LOCK
            # Thread A must NOT have called to_dict() yet while B holds _SAVE_LOCK
            with acc._state_lock:
                acc.access_token = "dt-new"
                acc.refresh_token = "drt-new"
                acc.enabled = False
            acc.save(tmp)
        b_done.set()

    def _thread_a():
        b_locked.wait(timeout=2.0)
        entered_save_a.set()
        acc.save(tmp)

    tb = threading.Thread(target=_thread_b, name="B")
    ta = threading.Thread(target=_thread_a, name="A")
    tb.start()
    ta.start()
    tb.join(3.0)
    ta.join(3.0)

    disk = json.loads(open(os.path.join(tmp, "u-save-race.json"), encoding="utf-8").read())
    check(
        "#1 stale save cannot roll back newer token or enabled=False",
        disk["accessToken"] == "dt-new"
        and disk["refreshToken"] == "drt-new"
        and disk["enabled"] is False
        and to_dict_held_lock == ["B", "A"],
        (disk.get("accessToken"), disk.get("refreshToken"), disk.get("enabled"), to_dict_held_lock),
    )


# ----------------------------------------------------------------------------
# #2 Delete & re-import supersede old Account and preserve shared UID locks/leases
# ----------------------------------------------------------------------------
print("[2] Delete & re-import supersede old Account & share per-UID runtime state")
with tempfile.TemporaryDirectory(prefix="r2-life-") as tmp:
    pool = A.AccountPool(tmp)
    old_acc = A.Account({
        "uid": "u-life-del",
        "realm": "cn",
        "accessToken": "dt-1",
        "refreshToken": "drt-1",
    })
    pool.add(old_acc)
    fpath = old_acc.path
    check("#2a account file created", bool(fpath) and os.path.exists(fpath))
    removed = pool.remove("u-life-del")
    check(
        "#2a remove marks old account superseded & clears path",
        removed and old_acc._superseded is True and old_acc.path is None and not os.path.exists(fpath),
        (removed, old_acc._superseded, old_acc.path),
    )
    old_acc.save(tmp)
    check("#2a stale save after delete does not revive file", not os.path.exists(fpath))

    # Re-import same UID
    acc_v1 = A.Account({
        "uid": "u-life-reimp",
        "realm": "cn",
        "accessToken": "dt-old",
        "refreshToken": "drt-old",
    })
    pool.add(acc_v1)
    lid_v1, _ = TG.acquire_lease(acc_v1, base_limit=1, base_gap=0.0, wait_secs=0.0, soft_mult=0)

    acc_v2 = A.Account({
        "uid": "u-life-reimp",
        "realm": "cn",
        "accessToken": "dt-fresh",
        "refreshToken": "drt-fresh",
    })
    pool.add(acc_v2)
    check(
        "#2b re-import supersedes old object and shares locks + lease table",
        acc_v1._superseded is True
        and acc_v1.path is None
        and acc_v1._refresh_lock is acc_v2._refresh_lock
        and acc_v1._team_lock is acc_v2._team_lock
        and lid_v1 in acc_v2.team_leases,
        (acc_v1._superseded, acc_v1._refresh_lock is acc_v2._refresh_lock, dict(acc_v2.team_leases)),
    )
    # Old object trying to save cannot overwrite new credentials on disk
    acc_v1.save(tmp)
    disk2 = json.loads(open(os.path.join(tmp, "u-life-reimp.json"), encoding="utf-8").read())
    check(
        "#2b old object save cannot overwrite re-imported credentials",
        disk2["accessToken"] == "dt-fresh" and disk2["refreshToken"] == "drt-fresh",
        (disk2.get("accessToken"), disk2.get("refreshToken")),
    )
    # New object must respect lease still held via old object
    rejected_reimp = False
    try:
        TG.acquire_lease(acc_v2, base_limit=1, base_gap=0.0, wait_secs=0.0, soft_mult=0)
    except TG.TrafficGuardRejected:
        rejected_reimp = True
    check("#2b new object respects active lease from old object (unified mutex boundary)", rejected_reimp)
    TG.release_lease(acc_v1, lid_v1)


# ----------------------------------------------------------------------------
# #3 set_vpc() serializes with in-flight Account.refresh() (rotated refreshToken preserved)
# ----------------------------------------------------------------------------
print("[3] set_vpc() vs Account.refresh(): rotated refreshToken is never lost")
with tempfile.TemporaryDirectory(prefix="r2-vpc-") as tmp:
    pool = A.AccountPool(tmp)
    acc = A.Account({
        "uid": "u-vpc-rot",
        "realm": "cn",
        "accessToken": "dt-v1",
        "refreshToken": "drt-v1",
        "expiresAt": time.time() + 60,
    })
    pool.add(acc)

    in_http = threading.Event()
    release_http = threading.Event()
    vpc_finished = threading.Event()
    refresh_ok = []

    def _fake_http_json(url, data=None, method="POST", headers=None, timeout=30):
        in_http.set()
        release_http.wait(timeout=3.0)
        return {
            "token": "dt-v2-rotated",
            "refresh_token": "drt-v2-rotated",
            "expires_in": 7200 * 1000,
        }

    def _do_refresh():
        refresh_ok.append(acc.refresh())

    def _do_vpc():
        pool.set_vpc("u-vpc-rot", "")
        vpc_finished.set()

    with mock.patch.object(A, "http_json", side_effect=_fake_http_json):
        tr = threading.Thread(target=_do_refresh)
        tr.start()
        check("#3 refresh entered upstream HTTP call", in_http.wait(timeout=2.0))
        tv = threading.Thread(target=_do_vpc)
        tv.start()
        time.sleep(0.08)
        waited_for_refresh = not vpc_finished.is_set()
        release_http.set()
        tr.join(3.0)
        tv.join(3.0)

    live = pool.get("u-vpc-rot")
    disk = json.loads(open(os.path.join(tmp, "u-vpc-rot.json"), encoding="utf-8").read())
    check(
        "#3 set_vpc waited for refresh and both pool & disk keep rotated refreshToken",
        waited_for_refresh
        and refresh_ok == [True]
        and live is not None
        and live.access_token == "dt-v2-rotated"
        and live.refresh_token == "drt-v2-rotated"
        and disk["accessToken"] == "dt-v2-rotated"
        and disk["refreshToken"] == "drt-v2-rotated",
        (waited_for_refresh, refresh_ok, live.refresh_token if live else None, disk.get("refreshToken")),
    )


# ----------------------------------------------------------------------------
# #4 In-stream retry closes old cur (releases lease) BEFORE sleep & reopen
# ----------------------------------------------------------------------------
print("[4] In-stream retry releases old lease before reopening (strict single-slot)")
team_acc = A.Account({
    "uid": "u-retry-slot",
    "realm": "cn",
    "accessToken": "dt-r",
    "organizationId": "org-1",
})
lid_orig, _ = TG.acquire_lease(team_acc, base_limit=1, base_gap=0.0, wait_secs=0.0, soft_mult=0)
raw_418 = io.BytesIO(
    (
        "data: "
        + json.dumps({"statusCodeValue": 418, "body": '{"message":"temporary tea"}'})
        + "\n\n"
    ).encode("utf-8")
)
first_resp = P._TeamLeaseResp(raw_418, team_acc, lid_orig)
reopen_seen_leases = []


def _strict_reopen(*args, **kwargs):
    reopen_seen_leases.append(len(team_acc.team_leases))
    # Must succeed under strict 1-slot / no-soft-lease guard!
    lid2, soft2 = TG.acquire_lease(team_acc, base_limit=1, base_gap=0.0, wait_secs=0.0, soft_mult=0)
    ok_stream = io.BytesIO(
        (
            "data: "
            + json.dumps({
                "statusCodeValue": 200,
                "body": json.dumps({"choices": [{"delta": {"content": "hello"}, "finish_reason": "stop"}]}),
            })
            + "\n\n"
            + "data: "
            + json.dumps({"body": "[DONE]"})
            + "\n\n"
        ).encode("utf-8")
    )
    return P._TeamLeaseResp(ok_stream, team_acc, lid2), team_acc, ""


with mock.patch.object(P, "open_upstream", side_effect=_strict_reopen), \
     mock.patch.object(P.time, "sleep"):
    try:
        obj, _acc = P.aggregate_with_envelope_retry(
            first_resp, {"model": "Qwen3.8-Flash"}, "sk-1", "cn", "Qwen3.8-Flash",
            {"usage": None}, team_acc, usage_ctx={},
        )
    finally:
        first_resp.close()

check(
    "#4a 418 envelope retry released old lease before reopen and succeeded",
    reopen_seen_leases == [0]
    and obj["choices"][0]["message"]["content"] == "hello"
    and len(team_acc.team_leases) == 0,
    (reopen_seen_leases, obj, dict(team_acc.team_leases)),
)

# Transport retry path also releases old lease before reopen
lid_tr, _ = TG.acquire_lease(team_acc, base_limit=1, base_gap=0.0, wait_secs=0.0, soft_mult=0)


class _ResetStream:
    def __init__(self):
        self.closed = False

    def __iter__(self):
        raise ConnectionResetError("peer reset")

    def close(self):
        self.closed = True


first_tr = P._TeamLeaseResp(_ResetStream(), team_acc, lid_tr)
tr_seen_leases = []


def _strict_tr_reopen(*args, **kwargs):
    tr_seen_leases.append(len(team_acc.team_leases))
    lid2, _ = TG.acquire_lease(team_acc, base_limit=1, base_gap=0.0, wait_secs=0.0, soft_mult=0)
    ok_stream = io.BytesIO(
        (
            "data: "
            + json.dumps({
                "statusCodeValue": 200,
                "body": json.dumps({"choices": [{"delta": {"content": "recovered"}, "finish_reason": "stop"}]}),
            })
            + "\n\n"
            + "data: "
            + json.dumps({"body": "[DONE]"})
            + "\n\n"
        ).encode("utf-8")
    )
    return P._TeamLeaseResp(ok_stream, team_acc, lid2), team_acc, ""


with mock.patch.object(P, "open_upstream", side_effect=_strict_tr_reopen), \
     mock.patch.object(P.time, "sleep"):
    try:
        obj2, _ = P.aggregate_with_envelope_retry(
            first_tr, {"model": "Qwen3.8-Flash"}, "sk-1", "cn", "Qwen3.8-Flash",
            {"usage": None}, team_acc, usage_ctx={},
        )
    finally:
        first_tr.close()

check(
    "#4b transient transport retry released old lease before reopen",
    tr_seen_leases == [0]
    and obj2["choices"][0]["message"]["content"] == "recovered"
    and len(team_acc.team_leases) == 0,
    (tr_seen_leases, len(team_acc.team_leases)),
)


# ----------------------------------------------------------------------------
# #5 Keepalive must NOT bypass disabled / cooldown / breaker / balance guards
# ----------------------------------------------------------------------------
print("[5] Keepalive enforces ready(model) & rejects disabled/cooled/breaker/balance accounts")
with tempfile.TemporaryDirectory(prefix="r2-ka-guard-") as tmp:
    pool = A.AccountPool(tmp)
    ka_acc = A.Account({
        "uid": "u-ka-guard",
        "realm": "cn",
        "accessToken": "dt-ka",
        "expiresAt": time.time() + 3600,
        "enabled": True,
    })
    pool.add(ka_acc)
    open_calls = []

    def _spy_open_upstream(*args, **kwargs):
        open_calls.append(kwargs)
        raise AssertionError("keepalive must not call open_upstream on unready account")

    entry = {
        "payload": {"model": "Qwen3.8-Flash", "messages": [{"role": "user", "content": "hi"}]},
        "session_id": "win:ka-guard",
        "account_uid": "u-ka-guard",
        "realm": "cn",
        "model": "Qwen3.8-Flash",
    }

    with mock.patch.object(P, "POOL", pool), \
         mock.patch.object(P, "open_upstream", side_effect=_spy_open_upstream):
        for label, mutate in (
            ("disabled", lambda a: setattr(a, "enabled", False)),
            ("breaker", lambda a: (setattr(a, "enabled", True), setattr(a, "breaker_until", time.time() + 600))),
            ("balance", lambda a: (setattr(a, "breaker_until", 0.0), setattr(a, "balance_until", time.time() + 600))),
            ("cooldown", lambda a: (setattr(a, "balance_until", 0.0), setattr(a, "cooldown_until", time.time() + 600))),
        ):
            mutate(ka_acc)
            raised = False
            try:
                P._keepalive_send(entry)
            except LookupError:
                raised = True
            check("#5a _keepalive_send rejects %s account with 0 open_upstream calls" % label,
                  raised and len(open_calls) == 0, (label, raised, len(open_calls)))

    # Also verify open_upstream_for_ready_account() directly refuses disabled account with 0 network calls
    ka_acc.cooldown_until = 0.0
    ka_acc.enabled = False
    http_calls = []
    with mock.patch.object(P, "POOL", pool), \
         mock.patch.object(P.urllib.request, "urlopen", side_effect=lambda *a, **k: http_calls.append(1)):
        refused = False
        try:
            P.open_upstream_for_ready_account(
                {"model": "Qwen3.8-Flash", "messages": [{"role": "user", "content": "hi"}]},
                ka_acc,
                target_realm="cn",
            )
        except LookupError:
            refused = True
        check("#5b open_upstream_for_ready_account blocks disabled account with 0 network calls",
              refused and len(http_calls) == 0, (refused, len(http_calls)))


# ----------------------------------------------------------------------------
# #6 SSE heartbeat bridge enforces bounded queue backpressure & cancellation
# ----------------------------------------------------------------------------
print("[6] sse_with_heartbeat(): bounded queue backpressure & clean reader shutdown")
produced = [0]
gen_closed = threading.Event()


def _fast_source():
    try:
        for i in range(5000):
            produced[0] += 1
            yield ("data: %d\n\n" % i).encode("utf-8")
    finally:
        gen_closed.set()


it = P.sse_with_heartbeat(_fast_source(), lambda b: None, interval=0.5, idle_limit=5.0, maxsize=8)
first_item = next(it)
time.sleep(0.15)
backpressured_count = produced[0]
it.close()
closed_promptly = gen_closed.wait(timeout=1.5)
check(
    "#6 bounded queue limits pre-read backlog & closes reader promptly on consumer exit",
    first_item == b"data: 0\n\n" and backpressured_count <= 12 and closed_promptly,
    (first_item, backpressured_count, closed_promptly),
)


# ----------------------------------------------------------------------------
# #7 Monotonic lease TTL (immune to wall-clock jump) + background heartbeat
# ----------------------------------------------------------------------------
print("[7] Lease monotonic clock immunity & background heartbeat during silent waits")
acc_hb = A.Account({"uid": "u-hb-test", "realm": "cn", "accessToken": "dt-hb"})
fake_mono = [100.0]
lid_m, _ = TG.acquire_lease(
    acc_hb, base_limit=1, base_gap=0.0, wait_secs=0.0, soft_mult=0, lease_ttl=600.0,
    clock=lambda: fake_mono[0],
)
# Wall clock jumps forward +3600s while monotonic only advances +10s -> lease MUST survive!
fake_mono[0] = 110.0
real_wall = time.time()
rejected_after_wall_jump = False
with mock.patch.object(TG.time, "time", return_value=real_wall + 3600.0):
    try:
        TG.acquire_lease(
            acc_hb, base_limit=1, base_gap=0.0, wait_secs=0.0, soft_mult=0, lease_ttl=600.0,
            clock=lambda: fake_mono[0],
        )
    except TG.TrafficGuardRejected:
        rejected_after_wall_jump = True
check("#7a wall-clock jump (+3600s) does not evict active monotonic lease", rejected_after_wall_jump)
TG.release_lease(acc_hb, lid_m)

# Real background heartbeat keeps lease alive past lease_ttl without receiving any data chunks
lid_bg, _ = TG.acquire_lease(acc_hb, base_limit=1, base_gap=0.0, wait_secs=0.0, soft_mult=0, lease_ttl=0.25)
hb_tok = TG.register_heartbeat(acc_hb, lid_bg, interval=0.05)
try:
    time.sleep(0.45)  # Longer than 0.25s lease_ttl, with ZERO data chunks!
    still_protected = False
    try:
        TG.acquire_lease(acc_hb, base_limit=1, base_gap=0.0, wait_secs=0.0, soft_mult=0, lease_ttl=0.25)
    except TG.TrafficGuardRejected:
        still_protected = True
    touch_ok = TG.touch_lease(acc_hb, lid_bg)
    check(
        "#7b background heartbeat keeps active lease alive across silent wait > lease_ttl",
        still_protected and touch_ok,
        (still_protected, touch_ok),
    )
finally:
    TG.unregister_heartbeat(hb_tok)
    TG.release_lease(acc_hb, lid_bg)


# ----------------------------------------------------------------------------
# #8 Minimum request gap serialized atomically inside cond
# ----------------------------------------------------------------------------
print("[8] acquire_lease(): concurrent callers respect min-gap atomically")
acc_gap = A.Account({"uid": "u-gap-atomic", "realm": "cn", "accessToken": "dt-g"})
barrier = threading.Barrier(3)
start_times = []
got_leases = []
st_lock = threading.Lock()


def _gap_worker():
    barrier.wait(timeout=3.0)
    lid, is_soft = TG.acquire_lease(acc_gap, base_limit=3, base_gap=0.16, wait_secs=3.0, soft_mult=0)
    ts = time.monotonic()
    with st_lock:
        start_times.append(ts)
        got_leases.append((lid, is_soft))


workers = [threading.Thread(target=_gap_worker) for _ in range(3)]
for w in workers:
    w.start()
for w in workers:
    w.join(5.0)
for lid, _ in got_leases:
    TG.release_lease(acc_gap, lid)

start_times.sort()
deltas = [start_times[i + 1] - start_times[i] for i in range(len(start_times) - 1)]
check(
    "#8 concurrent acquire_lease honors minimum start gap between all callers",
    len(got_leases) == 3 and all(not s for _, s in got_leases) and all(d >= 0.13 for d in deltas),
    ([round(d, 3) for d in deltas], got_leases),
)


# ----------------------------------------------------------------------------
# #9 SessionAffinity hard cap (max_entries) with LRU eviction
# ----------------------------------------------------------------------------
print("[9] SessionAffinity: strict max_entries hard cap with LRU eviction")
aff = A.SessionAffinity(ttl=3600, max_entries=4)
for i in range(4):
    aff.bind("k%d" % i, "u%d" % i)
# Touch k0 so k1 becomes LRU oldest
check("#9a LRU touch keeps k0 active", aff.get("k0") == "u0")
max_seen = len(aff.bindings)
for i in range(4, 10):
    aff.bind("k%d" % i, "u%d" % i)
    max_seen = max(max_seen, len(aff.bindings))
check(
    "#9b SessionAffinity never exceeds max_entries even when all entries are unexpired",
    max_seen == 4 and len(aff.bindings) == 4 and "k1" not in aff.bindings and "k9" in aff.bindings,
    (max_seen, list(aff.bindings.keys())),
)


# ----------------------------------------------------------------------------
# #10 UpstreamHTTPPool global idle cap, cross-bucket sweep, clear/evict_proxy generation
# ----------------------------------------------------------------------------
print("[10] UpstreamHTTPPool: global idle cap, cross-bucket sweep & clear/evict generation")


class _TrackedConn:
    def __init__(self, tag):
        self.tag = tag
        self.sock = object()
        self.closed = False

    def close(self):
        self.closed = True
        self.sock = None


hp = HP.UpstreamHTTPPool(max_idle_per_key=2, idle_ttl=5.0, max_total_idle=3)
conns = []
for i in range(5):
    c = _TrackedConn("c%d" % i)
    conns.append(c)
    hp._release(("https", "api.qoder.sh", 443, "http://p%d:8080" % i), c)
    time.sleep(0.005)
st_hp = hp.status()
check(
    "#10a global max_total_idle=3 caps total idle connections and closes evicted oldest sockets",
    st_hp["idle_connections"] == 3 and conns[0].closed and conns[1].closed and not conns[4].closed,
    (st_hp, [c.closed for c in conns]),
)

# Pre-clear checked-out connection cannot return after clear()
k_clr = ("https", "api.qoder.sh", 443, "http://p-clr:8080")
_, _, gen_before = hp._checkout_with_gen(k_clr)
hp.clear()
c_stale = _TrackedConn("stale-return")
hp._release(k_clr, c_stale, pool_gen=gen_before)
check(
    "#10b pre-clear connection is discarded instead of returning to cleared pool",
    c_stale.closed and hp.status()["idle_connections"] == 0,
    (c_stale.closed, hp.status()),
)

# evict_proxy() evicts only target proxy bucket and rejects pre-evict returns
k_old = ("https", "api.qoder.sh", 443, "http://old-p:8080")
k_keep = ("https", "api.qoder.sh", 443, "http://keep-p:8080")
_, _, gen_old = hp._checkout_with_gen(k_old)
c_old = _TrackedConn("old")
c_keep = _TrackedConn("keep")
hp._release(k_old, c_old, pool_gen=gen_old)
hp._release(k_keep, c_keep)
hp.evict_proxy("http://old-p:8080")
c_old_inflight = _TrackedConn("old-inflight")
hp._release(k_old, c_old_inflight, pool_gen=gen_old)
check(
    "#10c evict_proxy closes old proxy bucket, blocks stale return, keeps unrelated proxy bucket",
    c_old.closed and c_old_inflight.closed and not c_keep.closed and hp.status()["idle_connections"] == 1,
    (c_old.closed, c_old_inflight.closed, c_keep.closed, hp.status()),
)

# Cross-bucket expired sweep via status() cleans unvisited buckets
with hp._lock:
    hp._idle[k_keep] = [(c_keep, time.monotonic() - 100.0)]
st_after = hp.status()
check(
    "#10d unvisited expired bucket is swept and closed",
    c_keep.closed and st_after["idle_connections"] == 0 and st_after["idle_keys"] == 0,
    (c_keep.closed, st_after),
)


# ----------------------------------------------------------------------------
# #11 & #12 Scheduler: atomic partial schedule update & lock-acquired _fired/focus
# ----------------------------------------------------------------------------
print("[11-12] Scheduler: atomic set_schedule() & lock-gated _fired / explicit focus")
with tempfile.TemporaryDirectory(prefix="r2-sched-") as tmp:
    pool_s = A.AccountPool(tmp)
    sched = S.Scheduler(pool_s, state_dir=tmp)

    # #11 Concurrent partial updates to disjoint fields must preserve both fields
    b_sched = threading.Barrier(2)
    errs = []

    def _upd_checkin():
        try:
            b_sched.wait(timeout=2.0)
            for _ in range(15):
                sched.set_schedule(checkin_times="08:30,20:30")
        except Exception as exc:
            errs.append(exc)

    def _upd_keepalive():
        try:
            b_sched.wait(timeout=2.0)
            for _ in range(15):
                sched.set_schedule(keepalive_times="23:15", jitter_secs=12)
        except Exception as exc:
            errs.append(exc)

    t1 = threading.Thread(target=_upd_checkin)
    t2 = threading.Thread(target=_upd_keepalive)
    t1.start()
    t2.start()
    t1.join(5.0)
    t2.join(5.0)
    st_s = sched.status()
    check(
        "#11 concurrent partial set_schedule updates preserve all fields atomically",
        not errs
        and st_s["checkin_times"] == "08:30,20:30"
        and st_s["keepalive_times"] == "23:15"
        and st_s["jitter_secs"] == 12,
        (errs, st_s["checkin_times"], st_s["keepalive_times"], st_s["jitter_secs"]),
    )

    # #12 Busy _run_lock must NOT mark _fired[ts] or leave stray _pending_focus
    seen_focus = []
    with mock.patch.object(sched, "_run_cycle", side_effect=lambda r, k, focus="": seen_focus.append(focus)):
        sched._run_lock.acquire()
        try:
            ran_busy = sched._execute_cycle(
                "整点排程命中 (保活期 23:15)", S.CYCLE_HOUR,
                focus="保活期 23:15", fired_ts=999001.0,
            )
        finally:
            sched._run_lock.release()
        check(
            "#12a skipped busy cycle does not mark _fired or leak _pending_focus",
            ran_busy is False
            and 999001.0 not in sched._fired
            and not getattr(sched, "_pending_focus", "")
            and seen_focus == [],
            (ran_busy, 999001.0 in sched._fired, seen_focus),
        )
        ran_free = sched._execute_cycle(
            "整点排程命中 (保活期 23:15)", S.CYCLE_HOUR,
            focus="保活期 23:15", fired_ts=999001.0,
        )
        check(
            "#12b accepted cycle marks _fired and delivers explicit focus cleanly",
            ran_free is True and 999001.0 in sched._fired and seen_focus == ["保活期 23:15"],
            (ran_free, 999001.0 in sched._fired, seen_focus),
        )


# ----------------------------------------------------------------------------
# #13, #14, #15 qoder_keepalive state machine & lifecycle
# ----------------------------------------------------------------------------
print("[13-15] qoder_keepalive: true max_age, inflight+gen isolation & start/stop lifecycle")
with mock.patch.dict(os.environ, {
    "QD_CACHE_KEEPALIVE": "1",
    "QD_CACHE_KEEPALIVE_INTERVAL": "60",
    "QD_CACHE_KEEPALIVE_MAX_AGE": "120",
    "QD_CACHE_KEEPALIVE_MAX_CONVS": "2",
}):
    K.stop_loop(timeout=1.0)
    with K._LOCK:
        K._ENTRIES.clear()

    # #13 max_age enforced against last_real_at even after successful pings
    ping_calls = []
    K.configure(lambda e: ping_calls.append(e["session_id"]) or {"prompt_tokens": 1})
    K.observe({"model": "m", "messages": []}, "sid-age", "u1", "cn", "m")
    t0 = K._ENTRIES["sid-age"]["last_real_at"]
    r1 = K.tick(now=t0 + 61)
    r2 = K.tick(now=t0 + 121)
    check(
        "#13 repeated pings do not reset last_real_at; session expires once real age >= max_age",
        r1["sent"] == 1 and r2["stale"] == 1 and r2["sent"] == 0 and "sid-age" not in K._ENTRIES,
        (r1, r2, list(K._ENTRIES.keys())),
    )

    # #14a drop() during in-flight ping must not resurrect dropped entry
    with K._LOCK:
        K._ENTRIES.clear()
    ev_in = threading.Event()
    ev_go = threading.Event()

    def _blk_ok(e):
        ev_in.set()
        ev_go.wait(timeout=3.0)
        return {"prompt_tokens": 1}

    K.configure(_blk_ok)
    K.observe({"model": "m", "messages": []}, "sid-drop", "u1", "cn", "m")
    t_drop = K._ENTRIES["sid-drop"]["last_real_at"]
    th_drop = threading.Thread(target=K.tick, kwargs={"now": t_drop + 61})
    th_drop.start()
    ev_in.wait(timeout=2.0)
    K.drop("sid-drop")
    ev_go.set()
    th_drop.join(3.0)
    check("#14a drop() during in-flight ping does not resurrect entry", "sid-drop" not in K._ENTRIES)

    # #14b new real sessions filling max_convs=2 during in-flight ping are never evicted by stale completion
    with K._LOCK:
        K._ENTRIES.clear()
    ev_in.clear()
    ev_go.clear()
    K.observe({"model": "m", "messages": []}, "sid-old", "u1", "cn", "m")
    t_old = K._ENTRIES["sid-old"]["last_real_at"]
    th_lru = threading.Thread(target=K.tick, kwargs={"now": t_old + 61})
    th_lru.start()
    ev_in.wait(timeout=2.0)
    K.observe({"model": "m", "messages": []}, "sid-new-1", "u1", "cn", "m")
    K.observe({"model": "m", "messages": []}, "sid-new-2", "u1", "cn", "m")
    ev_go.set()
    th_lru.join(3.0)
    check(
        "#14b stale ping completion cannot re-insert evicted entry or push out newer real sessions",
        list(K._ENTRIES.keys()) == ["sid-new-1", "sid-new-2"],
        list(K._ENTRIES.keys()),
    )

    # #14c failed in-flight ping cannot delete a newer real observe() for the same sid
    with K._LOCK:
        K._ENTRIES.clear()
    ev_in.clear()
    ev_go.clear()

    def _blk_fail(e):
        ev_in.set()
        ev_go.wait(timeout=3.0)
        raise RuntimeError("transient fail")

    K.configure(_blk_fail)
    K.observe({"model": "m", "messages": [{"role": "user", "content": "v1"}]}, "sid-rep", "u1", "cn", "m")
    t_rep = K._ENTRIES["sid-rep"]["last_real_at"]
    th_rep = threading.Thread(target=K.tick, kwargs={"now": t_rep + 61})
    th_rep.start()
    ev_in.wait(timeout=2.0)
    K.observe({"model": "m", "messages": [{"role": "user", "content": "v2"}]}, "sid-rep", "u1", "cn", "m")
    ev_go.set()
    th_rep.join(3.0)
    check(
        "#14c stale failed ping does not delete newer observe() for same sid",
        "sid-rep" in K._ENTRIES and K._ENTRIES["sid-rep"]["payload"]["messages"][0]["content"] == "v2",
        K._ENTRIES.get("sid-rep"),
    )

    # #15 rapid stop_loop -> start_loop and concurrent start_loop
    t_first = K.start_loop()
    K.stop_loop()
    t_second = K.start_loop()
    check(
        "#15a stop_loop followed immediately by start_loop starts an active new worker",
        t_second is not t_first and t_second.is_alive() and not K._STOP.is_set(),
        (t_second is not t_first, t_second.is_alive(), K._STOP.is_set()),
    )
    K.stop_loop()
    b_start = threading.Barrier(6)
    got_threads = []
    gt_lock = threading.Lock()

    def _race_start():
        b_start.wait(timeout=2.0)
        th = K.start_loop()
        with gt_lock:
            got_threads.append(th)

    starters = [threading.Thread(target=_race_start) for _ in range(6)]
    for s in starters:
        s.start()
    for s in starters:
        s.join(3.0)
    unique_threads = {id(th) for th in got_threads}
    check(
        "#15b concurrent start_loop calls produce exactly one active worker thread",
        len(unique_threads) == 1 and got_threads[0].is_alive(),
        (len(unique_threads), got_threads[0].is_alive() if got_threads else None),
    )
    K.stop_loop(timeout=1.0)


# ----------------------------------------------------------------------------
# Feature: Hot-reloading team_max_concurrency setting
# ----------------------------------------------------------------------------
print("[16] Hot-reloading team_max_concurrency setting (settings + proxy + API)")
with tempfile.TemporaryDirectory(prefix="r2-conc-") as tmp:
    with mock.patch.object(P, "ACCOUNTS_DIR", tmp), \
         mock.patch.dict(os.environ, {}, clear=False):
        os.environ.pop("QD_TEAM_MAX_CONCURRENCY", None)
        check("#16a default concurrency is 1", P._team_max_concurrency() == 1)

        os.environ["QD_TEAM_MAX_CONCURRENCY"] = "4"
        check("#16b env QD_TEAM_MAX_CONCURRENCY=4 takes effect when panel unset",
              P._team_max_concurrency() == 4)

        ST.set_team_max_concurrency(tmp, 6)
        view1 = P.runtime_settings_view()
        check(
            "#16c panel setting hot-reloads immediately to 6 without restart",
            P._team_max_concurrency() == 6
            and view1["team_max_concurrency"] == 6
            and view1["team_max_concurrency_setting"] == 6
            and view1["team_max_concurrency_env"] == "4",
            (P._team_max_concurrency(), view1.get("team_max_concurrency"),
             view1.get("team_max_concurrency_setting"), view1.get("team_max_concurrency_env")),
        )

        ST.set_team_max_concurrency(tmp, 0)
        check(
            "#16d resetting panel setting (0) immediately reverts to env QD_TEAM_MAX_CONCURRENCY=4",
            P._team_max_concurrency() == 4 and ST.team_max_concurrency(tmp) is None,
            (P._team_max_concurrency(), ST.team_max_concurrency(tmp)),
        )

        bad_rejected = 0
        for bad in (-1, 17, True, "abc", 1.5):
            try:
                ST.set_team_max_concurrency(tmp, bad)
            except ValueError:
                bad_rejected += 1
        check("#16e invalid concurrency values rejected with ValueError", bad_rejected == 5, bad_rejected)

        # Verify /api/settings POST handler wires team_max_concurrency cleanly
        sent_responses = []

        class _FakeHandler:
            headers = {}

            def _panel_ok(self):
                return True

            def _client_is_loopback(self):
                return True

            def _json(self, code, obj, extra_headers=None):
                sent_responses.append((code, obj))

            def _error(self, code, msg, *a, **k):
                sent_responses.append((code, {"error": msg}))

        with mock.patch.object(WB, "_read_json_body", return_value={"team_max_concurrency": 3}):
            handled = WB.handle_api(P, _FakeHandler(), "POST", "/api/qoder/settings", {})
        check(
            "#16f POST /api/qoder/settings hot-updates team_max_concurrency to 3",
            handled is True
            and bool(sent_responses)
            and sent_responses[-1][0] == 200
            and sent_responses[-1][1]["team_max_concurrency"] == 3
            and P._team_max_concurrency() == 3,
            (handled, sent_responses[-1] if sent_responses else None, P._team_max_concurrency()),
        )

        # Verify /api/stats/realtime scales capacity by team_max_concurrency (not hardcoded 1)
        class _FakePool:
            def __init__(self, accs):
                self.accounts = accs
                self._lock = threading.Lock()

        a1 = A.Account({"uid": "rt_acc_1", "nickname": "A1", "realm": "intl", "accessToken": "tok1", "expiresAt": time.time() + 3600})
        a1.enabled = True
        a1.team_leases = {"l1": time.time()}
        a2 = A.Account({"uid": "rt_acc_2", "nickname": "A2", "realm": "cn", "accessToken": "tok2", "expiresAt": time.time() + 3600})
        a2.enabled = True
        ST.set_team_max_concurrency(tmp, 8)
        sent_rt = []

        class _RtHandler(_FakeHandler):
            def _json(self, code, obj, extra_headers=None):
                sent_rt.append((code, obj))

        with mock.patch.object(P, "POOL", _FakePool([a1, a2])), \
             mock.patch.object(P, "_traffic_guard_mode", return_value="on"):
            WB.handle_api(P, _RtHandler(), "GET", "/api/stats/realtime", {"days": ["1"]})
        rt_body = sent_rt[-1][1] if sent_rt else {}
        check(
            "#16g GET /api/stats/realtime reports capacity = healthy * team_max_concurrency (2*8=16) and live busy_accounts",
            bool(sent_rt)
            and sent_rt[-1][0] == 200
            and rt_body.get("capacity") == 16
            and rt_body.get("per_account_limit") == 8
            and rt_body.get("busy_accounts") == 1
            and rt_body.get("full_accounts") == 0,
            rt_body,
        )

        # Single healthy account with concurrency 8 -> capacity = 8; guard off -> capacity = None
        sent_rt.clear()
        with mock.patch.object(P, "POOL", _FakePool([a1])), \
             mock.patch.object(P, "_traffic_guard_mode", return_value="on"):
            WB.handle_api(P, _RtHandler(), "GET", "/api/stats/realtime", {"days": ["1"]})
        check(
            "#16h single account with team_max_concurrency=8 reports capacity=8",
            bool(sent_rt) and sent_rt[-1][1].get("capacity") == 8,
            sent_rt[-1][1] if sent_rt else None,
        )
        sent_rt.clear()
        with mock.patch.object(P, "POOL", _FakePool([a1])), \
             mock.patch.object(P, "_traffic_guard_mode", return_value="off"):
            WB.handle_api(P, _RtHandler(), "GET", "/api/stats/realtime", {"days": ["1"]})
        check(
            "#16i traffic guard off reports capacity=None (unlimited)",
            bool(sent_rt) and sent_rt[-1][1].get("capacity") is None,
            sent_rt[-1][1] if sent_rt else None,
        )

finish()
