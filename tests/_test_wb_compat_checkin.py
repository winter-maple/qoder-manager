"""WebUI / qoder_wb_compat 每日签到周期（10:00 UTC+8）与结果分类回归测试。"""
import datetime
import io
import json
import os
import sys
import tempfile
import time as _time
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _suite_head import *          # noqa: F401,F403

P, A = bootstrap()
declare_suite(__file__, [
    "qoder_accounts.py",
    "qoder_tasks.py",
    "qoder_scheduler.py",
    "qoder_wb_compat.py",
])
import qoder_activity as ACT       # noqa: E402
import qoder_scheduler as S        # noqa: E402
import qoder_wb_compat as WB       # noqa: E402

_REAL_STRFTIME = _time.strftime
_REAL_LOCALTIME = _time.localtime
UTC8 = datetime.timezone(datetime.timedelta(hours=8))

TS_DEC4_2100 = datetime.datetime(2026, 12, 4, 21, 0, 17, tzinfo=UTC8).timestamp()
TS_DEC5_0545 = datetime.datetime(2026, 12, 5, 5, 45, 53, tzinfo=UTC8).timestamp()
TS_DEC5_0959 = datetime.datetime(2026, 12, 5, 9, 59, 59, tzinfo=UTC8).timestamp()
TS_DEC5_1000 = datetime.datetime(2026, 12, 5, 10, 0, 0, tzinfo=UTC8).timestamp()
TS_DEC5_1345 = datetime.datetime(2026, 12, 5, 13, 45, 0, tzinfo=UTC8).timestamp()
TS_DEC4_0929 = datetime.datetime(2026, 12, 4, 9, 29, 0, tzinfo=UTC8).timestamp()
TS_DEC4_1031 = datetime.datetime(2026, 12, 4, 10, 31, 0, tzinfo=UTC8).timestamp()


def fake_strftime(ts):
    def _fn(fmt, t=None):
        return _REAL_STRFTIME(fmt, _REAL_LOCALTIME(ts) if t is None else t)
    return _fn


DAILY_DEC4_CLAIMED = {
    "campaign_key": "act-20261201-949",
    "campaign_id": "cid-daily-dec4",
    "title_zh": "每天领 100 Credits",
    "claim_status": "CLAIMED",
    "action_type": "CLAIM_BENEFIT",
    "benefit": {"kind": "CREDITS", "amount": 100},
    "start_at": int(datetime.datetime(2026, 12, 4, 10, 0, 0, tzinfo=UTC8).timestamp()),
    "end_at": int(datetime.datetime(2026, 12, 5, 9, 59, 0, tzinfo=UTC8).timestamp()),
    "unavailable_reason": "",
}

DAILY_DEC5_CLAIMABLE = {
    "campaign_key": "act-20261201-949",
    "campaign_id": "cid-daily-dec5",
    "title_zh": "每天领 100 Credits",
    "claim_status": "CLAIMABLE",
    "action_type": "CLAIM_BENEFIT",
    "benefit": {"kind": "CREDITS", "amount": 100},
    "start_at": int(datetime.datetime(2026, 12, 5, 10, 0, 0, tzinfo=UTC8).timestamp()),
    "end_at": int(datetime.datetime(2026, 12, 6, 9, 59, 0, tzinfo=UTC8).timestamp()),
    "unavailable_reason": "",
}

ONE_TIME_BONUS_CLAIMED = {
    "campaign_key": "act-20261203-307",
    "campaign_id": "cid-bonus",
    "title_zh": "限时会员福利",
    "claim_status": "CLAIMED",
    "action_type": "CLAIM_BENEFIT",
    "benefit": {"kind": "CREDITS", "amount": 10000},
    "start_at": int(datetime.datetime(2026, 12, 3, 0, 0, 0, tzinfo=UTC8).timestamp()),
    "end_at": int(datetime.datetime(2026, 12, 7, 23, 59, 0, tzinfo=UTC8).timestamp()),
    "unavailable_reason": "",
}


class FakeHandler:
    def __init__(self, path, method="GET", body=None):
        self.path = path
        self.command = method
        self.headers = {}
        self.rfile = io.BytesIO(json.dumps(body).encode("utf-8") if body is not None else b"")
        if body is not None:
            self.headers["Content-Length"] = str(len(self.rfile.getvalue()))
        self.status = None
        self.payload = None

    def _panel_ok(self):
        return True

    def _json(self, code, data):
        self.status = code
        self.payload = data


def make_px(tmpdir, accounts):
    pool = SimpleNamespace(
        accounts=accounts,
        get=lambda uid: next((a for a in accounts if a.uid == uid), None),
    )
    return SimpleNamespace(
        POOL=pool,
        USAGE_DIR=tmpdir,
        ACCOUNTS_DIR=tmpdir,
        CHECKIN_MIN_GAP=0,
        qoder_activity=ACT,
        qoder_accounts=A,
        SCHEDULER=None,
        STARTED_AT=TS_DEC5_0545,
    )


print("[1] 10:00 UTC+8 周期边界判定")
check("Dec4 21:00 在 Dec5 05:45 仍属同一周期 -> True",
      A.in_current_checkin_cycle(TS_DEC4_2100, now=TS_DEC5_0545) is True)
check("Dec4 21:00 在 Dec5 09:59:59 仍属同一周期 -> True",
      A.in_current_checkin_cycle(TS_DEC4_2100, now=TS_DEC5_0959) is True)
check("Dec5 05:45 在 Dec5 10:00:00 换轮后不再算本轮已签 -> False",
      A.in_current_checkin_cycle(TS_DEC5_0545, now=TS_DEC5_1000) is False)
check("Dec5 10:00:00 在 Dec5 13:45 属于新周期 -> True",
      A.in_current_checkin_cycle(TS_DEC5_1000, now=TS_DEC5_1345) is True)

print("[2] 10:00 前签到命中 already_claimed：不虚报成功且 10:00 后自动解锁")
with tempfile.TemporaryDirectory(prefix="wb-ck-") as tmp:
    uid = "11112222-3333-4444-5555-666677778888"
    acc = A.Account({"uid": uid, "nickname": "demo-user", "realm": "intl", "accessToken": "tok"})
    acc.enabled = True
    px = make_px(tmp, [acc])

    with patch.object(_time, "time", return_value=TS_DEC5_0545), \
         patch.object(_time, "strftime", side_effect=fake_strftime(TS_DEC5_0545)), \
         patch.object(A, "native_machine_identity", return_value={}), \
         patch.object(_time, "sleep"), \
         patch.object(acc, "campaigns", return_value={"ok": True, "show_campaign": True, "claimable": False, "campaigns": [DAILY_DEC4_CLAIMED, ONE_TIME_BONUS_CLAIMED]}), \
         patch.object(acc, "fetch_credits", return_value={"ok": False}), \
         patch.object(acc, "fetch_plan", return_value=""):
        h = FakeHandler("/api/accounts/checkin-all", "POST")
        WB.handle_api(px, h, "POST", "/api/accounts/checkin-all", {})
        resp = h.payload
        check("05:45 already_claimed: succeeded=0, already=1, credit_added=0",
              resp["succeeded"] == 0 and resp["already"] == 1 and resp["credit_added"] == 0, resp)
        r0 = (resp.get("results") or [{}])[0]
        check("05:45 already_claimed: 透传 state 与下次 10:00 窗口",
              r0.get("state") == "already_claimed" and r0.get("already") is True
              and "12-05 10:00" in str(r0.get("next_available_note") or ""), r0)

    # 10:00 换轮后（13:45）：不应被 05:45 的旧周期戳锁成「本轮已签」
    with patch.object(_time, "time", return_value=TS_DEC5_1345), \
         patch.object(_time, "strftime", side_effect=fake_strftime(TS_DEC5_1345)):
        h_get = FakeHandler("/api/accounts", "GET")
        WB.handle_api(px, h_get, "GET", "/api/accounts", {})
        mapped = h_get.payload["accounts"][0]
        check("13:45 GET /api/accounts: checkin_today=None（已解锁）",
              mapped["checkin_today"] is None, mapped["checkin_today"])
        check("13:45 Account.can_checkin() == True",
              acc.can_checkin() is True, acc.last_checkin)

    # 13:45 发起真正领取 -> succeeded=1, credit_added=100, 随后本轮锁为已签
    with patch.object(_time, "time", return_value=TS_DEC5_1345), \
         patch.object(_time, "strftime", side_effect=fake_strftime(TS_DEC5_1345)), \
         patch.object(A, "native_machine_identity", return_value={}), \
         patch.object(_time, "sleep"), \
         patch.object(acc, "campaigns", return_value={"ok": True, "show_campaign": True, "claimable": True, "campaigns": [DAILY_DEC5_CLAIMABLE, ONE_TIME_BONUS_CLAIMED]}), \
         patch.object(acc, "claim_campaign", return_value={"ok": True, "status": "CLAIMED", "replayed": False, "amount": 100, "amount_reported": True}), \
         patch.object(acc, "fetch_credits", return_value={"ok": False}), \
         patch.object(acc, "fetch_plan", return_value=""):
        h_claim = FakeHandler("/api/accounts/checkin-all", "POST")
        WB.handle_api(px, h_claim, "POST", "/api/accounts/checkin-all", {"realm": ["global"]})
        check("13:45 真正领到 +100: succeeded=1, credit_added=100",
              h_claim.payload["succeeded"] == 1 and h_claim.payload["credit_added"] == 100, h_claim.payload)
        h_after = FakeHandler("/api/accounts", "GET")
        WB.handle_api(px, h_after, "GET", "/api/accounts", {})
        check("13:45 领取成功后本轮 checkin_today 非空",
              h_after.payload["accounts"][0]["checkin_today"] is not None,
              h_after.payload["accounts"][0]["checkin_today"])

print("[3] 单账号签到、no_credit 保护与 8 位 UID 流水匹配")
with tempfile.TemporaryDirectory(prefix="wb-ck2-") as tmp:
    uid_nc = "11223344-aaaa-bbbb-cccc-ddddeeeeffff"
    acc_nc = A.Account({"uid": uid_nc, "nickname": "nc", "realm": "intl", "accessToken": "tok"})
    acc_nc.enabled = True
    px_nc = make_px(tmp, [acc_nc])

    with patch.object(_time, "time", return_value=TS_DEC5_1345), \
         patch.object(_time, "strftime", side_effect=fake_strftime(TS_DEC5_1345)), \
         patch.object(A, "native_machine_identity", return_value={}), \
         patch.object(_time, "sleep"), \
         patch.object(acc_nc, "campaigns", return_value={"ok": True, "show_campaign": False, "claimable": False, "campaigns": []}), \
         patch.object(acc_nc, "fetch_credits", return_value={"ok": False}), \
         patch.object(acc_nc, "fetch_plan", return_value=""):
        h_nc = FakeHandler("/api/accounts/checkin-all", "POST")
        WB.handle_api(px_nc, h_nc, "POST", "/api/accounts/checkin-all", {})
        check("no_credit 不计入 succeeded 且计入 no_credit=1",
              h_nc.payload["succeeded"] == 0 and h_nc.payload["no_credit"] == 1, h_nc.payload)
        h_nc_get = FakeHandler("/api/accounts", "GET")
        WB.handle_api(px_nc, h_nc_get, "GET", "/api/accounts", {})
        check("no_credit 流水不会污染 checkin_today",
              h_nc_get.payload["accounts"][0]["checkin_today"] is None,
              h_nc_get.payload["accounts"][0]["checkin_today"])

    # 单账号签到对 already_claimed 正确置 already=True
    with patch.object(_time, "time", return_value=TS_DEC5_1345), \
         patch.object(_time, "strftime", side_effect=fake_strftime(TS_DEC5_1345)), \
         patch.object(A, "native_machine_identity", return_value={}), \
         patch.object(_time, "sleep"), \
         patch.object(acc_nc, "campaigns", return_value={"ok": True, "show_campaign": True, "claimable": False, "campaigns": [DAILY_DEC4_CLAIMED]}), \
         patch.object(acc_nc, "fetch_credits", return_value={"ok": False}), \
         patch.object(acc_nc, "fetch_plan", return_value=""):
        h_one = FakeHandler(f"/api/accounts/{uid_nc}/checkin", "POST")
        WB.handle_api(px_nc, h_one, "POST", f"/api/accounts/{uid_nc}/checkin", {})
        check("单账号签到 already_claimed -> already=True + state=already_claimed + next_available_note",
              h_one.payload["already"] is True
              and h_one.payload["state"] == "already_claimed"
              and bool(h_one.payload.get("next_available_note")), h_one.payload)

    # 8 位 UID 活动流水可匹配 36 位 UUID 账号
    uid_act = "aabbccdd-1111-2222-3333-444455556666"
    acc_act = A.Account({"uid": uid_act, "nickname": "u", "realm": "intl", "accessToken": "tok"})
    acc_act.enabled = True
    px_act = make_px(tmp + "_act", [acc_act])
    os.makedirs(px_act.USAGE_DIR, exist_ok=True)
    with patch.object(_time, "time", return_value=TS_DEC5_1345), \
         patch.object(_time, "strftime", side_effect=fake_strftime(TS_DEC5_1345)):
        ACT.record(px_act.USAGE_DIR, "checkin", True, uid=uid_act, nickname="u", realm="intl",
                   detail="claimed +100", amount=100, outcome="claimed")
        h_act = FakeHandler("/api/accounts", "GET")
        WB.handle_api(px_act, h_act, "GET", "/api/accounts", {})
        check("8 位 activity uid 正确匹配 36 位账号 UUID",
              h_act.payload["accounts"][0]["checkin_today"] is not None,
              h_act.payload["accounts"][0]["checkin_today"])

print("[4] 多日一次性福利（限时会员福利）不误盖每日签到章")
acc_ot = A.Account({"uid": "99887766-1111-2222-3333-444455556666", "nickname": "ot", "realm": "intl", "accessToken": "tok"})
with patch.object(_time, "time", return_value=TS_DEC5_1345), \
     patch.object(_time, "strftime", side_effect=fake_strftime(TS_DEC5_1345)), \
     patch.object(A, "native_machine_identity", return_value={}), \
     patch.object(_time, "sleep"), \
     patch.object(acc_ot, "campaigns", return_value={"ok": True, "show_campaign": True, "claimable": False, "campaigns": [ONE_TIME_BONUS_CLAIMED]}):
    res_ot = acc_ot.campaign_checkin(gap=0, only_kinds=("", "CREDITS"))
    check("仅存在多日已领一次性活动时，不盖 lastCheckin 且不报每日已领",
          acc_ot.last_checkin is None and not res_ot.get("already"),
          (acc_ot.last_checkin, res_ot.get("already"), res_ot.get("message")))

print("[5] 调度器启动补签闸门跨 10:00 UTC+8 自动放行")
with tempfile.TemporaryDirectory(prefix="wb-sched-") as sdir:
    pool_s = A.AccountPool(sdir, log=lambda *a, **k: None)
    with patch.object(_time, "time", return_value=TS_DEC4_0929), \
         patch.object(_time, "strftime", side_effect=fake_strftime(TS_DEC4_0929)):
        s1 = S.Scheduler(pool_s, state_dir=sdir)
        g1 = s1._allow_complement_checkin(S.CYCLE_STARTUP)
        g1_dup = s1._allow_complement_checkin(S.CYCLE_STARTUP)
    with patch.object(_time, "time", return_value=TS_DEC4_1031), \
         patch.object(_time, "strftime", side_effect=fake_strftime(TS_DEC4_1031)):
        s2 = S.Scheduler(pool_s, state_dir=sdir)
        g2 = s2._allow_complement_checkin(S.CYCLE_STARTUP)
        g2_dup = s2._allow_complement_checkin(S.CYCLE_STARTUP)
    check("09:29 首次允许、同周期去重、10:31 换轮后重新放行再同周期去重",
          (g1, g1_dup, g2, g2_dup) == (True, False, True, False),
          (g1, g1_dup, g2, g2_dup))

print("[6] 调度器自动签到写入 activity.jsonl 且 /api/checkin-logs 标注 auto=True")
with tempfile.TemporaryDirectory(prefix="wb-sched-act-") as sdir:
    acc_auto = A.Account({"uid": "55667788-1111-2222-3333-444455556666",
                          "nickname": "auto-user", "realm": "intl", "accessToken": "tok"})
    acc_auto.enabled = True
    pool_auto = SimpleNamespace(dir=sdir, accounts=[acc_auto])
    sched_auto = S.Scheduler(pool_auto, state_dir=sdir, usage_dir=sdir)
    with patch.object(_time, "time", return_value=TS_DEC5_1345), \
         patch.object(_time, "strftime", side_effect=fake_strftime(TS_DEC5_1345)), \
         patch.object(_time, "sleep"), \
         patch.object(S, "run_keepalive", return_value={"refreshed": 0, "failed": 0, "logs": []}), \
         patch.object(A, "native_machine_identity", return_value={}), \
         patch.object(acc_auto, "campaigns", return_value={"ok": True, "show_campaign": True, "claimable": True, "campaigns": [DAILY_DEC5_CLAIMABLE]}), \
         patch.object(acc_auto, "claim_campaign", return_value={"ok": True, "status": "CLAIMED", "replayed": False, "amount": 100, "amount_reported": True}), \
         patch.object(acc_auto, "fetch_credits", return_value={"ok": False}), \
         patch.object(acc_auto, "fetch_plan", return_value=""):
        sched_auto._run_cycle("自动巡检", S.CYCLE_STARTUP)
    rows_auto = ACT.recent(sdir, limit=20)
    check("调度器自动签到已写入 activity.jsonl（amount=100, outcome=claimed, source=scheduler）",
          len(rows_auto) == 1
          and rows_auto[0].get("amount") == 100
          and rows_auto[0].get("outcome") == "claimed"
          and rows_auto[0].get("source") == "scheduler",
          rows_auto)
    px_auto = make_px(sdir, [acc_auto])
    px_auto.SCHEDULER = sched_auto
    h_logs = FakeHandler("/api/checkin-logs", "GET")
    WB.handle_api(px_auto, h_logs, "GET", "/api/checkin-logs", {})
    check("/api/checkin-logs 正确区分调度自动流水 auto=True / auto_total=1",
          h_logs.payload["auto_total"] == 1
          and h_logs.payload["local_total"] == 0
          and h_logs.payload["items"][0]["auto"] is True
          and h_logs.payload["items"][0]["source"] == "scheduler",
          h_logs.payload)

print("[7] 旧默认排程 09:00,21:00 自动迁移至 10:05,21:00，用户显式配置不受覆盖")
with tempfile.TemporaryDirectory(prefix="wb-sched-mig-") as mdir:
    os.makedirs(os.path.join(mdir, "scheduler"), exist_ok=True)
    with open(os.path.join(mdir, "scheduler", "state.json"), "w", encoding="utf-8") as fh:
        json.dump({"enabled": True, "checkin_times": "09:00,21:00", "keepalive_times": "22:00"}, fh)
    pool_m = SimpleNamespace(dir=mdir, accounts=[])
    s_mig = S.Scheduler(pool_m, state_dir=mdir)
    check("旧默认 09:00,21:00 自动迁移为 10:05,21:00",
          s_mig.status()["checkin_times"] == "10:05,21:00",
          s_mig.status()["checkin_times"])
    # 用户显式改回 09:00,21:00 后重启不应再被覆盖
    s_mig.set_schedule(checkin_times="09:00,21:00")
    s_mig2 = S.Scheduler(pool_m, state_dir=mdir)
    check("显式保存的 09:00,21:00 在重启后保留",
          s_mig2.status()["checkin_times"] == "09:00,21:00",
          s_mig2.status()["checkin_times"])

print("[8] CYCLE_STARTUP 在排程小时内不绕过防重闸门，CYCLE_HOUR 跳过本轮已签账号")
with tempfile.TemporaryDirectory(prefix="wb-sched-guard-") as gdir:
    acc_g = A.Account({"uid": "77889900-1111-2222-3333-444455556666",
                       "nickname": "guard-user", "realm": "intl", "accessToken": "tok"})
    acc_g.enabled = True
    # 已在 12-05 10:05 签过
    acc_g.last_checkin = "2026-12-05 10:05:10"
    pool_g = SimpleNamespace(dir=gdir, accounts=[acc_g])
    s_g = S.Scheduler(pool_g, state_dir=gdir)
    TS_DEC5_2100 = datetime.datetime(2026, 12, 5, 21, 0, 5, tzinfo=UTC8).timestamp()
    with patch.object(_time, "time", return_value=TS_DEC5_2100), \
         patch.object(_time, "strftime", side_effect=fake_strftime(TS_DEC5_2100)), \
         patch.object(S.time, "localtime", return_value=SimpleNamespace(tm_hour=21)), \
         patch.object(S, "run_keepalive", return_value={"refreshed": 0, "failed": 0, "logs": []}), \
         patch.object(S, "run_batch_checkin", return_value={"accounts_count": 1, "credit_added": 0, "logs": []}) as m_batch, \
         patch.object(acc_g, "fetch_credits"), \
         patch.object(S.time, "sleep"):
        # 21:00 启动巡检：尽管 tm_hour=21 命中排程小时，本轮已签账号不得再跑
        s_g._run_cycle("启动初次初始化巡检", S.CYCLE_STARTUP)
        check("CYCLE_STARTUP 在排程小时(21:xx)不绕过 can_checkin()",
              m_batch.call_count == 0, m_batch.call_count)
        # 21:00 定时排程命中：本轮已签账号同样跳过
        s_g._pending_focus = "签到期 21:00"
        s_g._run_cycle("整点排程命中 (签到期 21:00)", S.CYCLE_HOUR)
        check("CYCLE_HOUR(21:00) 跳过本轮 10:00 周期内已签账号",
              m_batch.call_count == 0, m_batch.call_count)

print("[9] GET /api/tasks/qoder 返回 cycle 周期与下次 10:00 刷新信息")
with tempfile.TemporaryDirectory(prefix="wb-tasks-cycle-") as tdir:
    acc_t = A.Account({"uid": "12345678-1111-2222-3333-444455556666",
                       "nickname": "t-user", "realm": "intl", "accessToken": "tok"})
    acc_t.enabled = True
    px_t = make_px(tdir, [acc_t])
    with patch.object(_time, "time", return_value=TS_DEC5_0959), \
         patch.object(_time, "strftime", side_effect=fake_strftime(TS_DEC5_0959)), \
         patch.object(acc_t, "campaigns", return_value={"ok": True, "show_campaign": True, "claimable": False, "campaigns": [DAILY_DEC4_CLAIMED]}):
        h_q = FakeHandler("/api/tasks/qoder", "GET")
        WB.handle_api(px_t, h_q, "GET", "/api/tasks/qoder", {"realm": ["global"]})
        cyc = (h_q.payload or {}).get("cycle") or {}
        check("GET /api/tasks/qoder 携带 cycle（09:59 时 cycle_date=2026-12-04，下次 12-05 10:00）",
              cyc.get("cycle_date") == "2026-12-04"
              and "12-05 10:00" in str(cyc.get("next_available_note") or ""),
              cyc)

finish()
