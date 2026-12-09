"""Account check-in, campaigns, credit-quota fetching/probing, and background refreshers.

Extracted from qoder_accounts.py. Account inherits AccountQuotaMixin so all
check-in, campaign, and credit endpoints remain native Account methods while
CreditsRefresher and CreditsUsageRefresher stay re-exported on qoder_accounts.
"""
import json
import os
import sys
import threading
import time
import urllib.error

from qoder_machine_identity import (
    MACHINE_HEADERS_OMITTED,
    MACHINE_IDENTITY_NATIVE,
)


def _a():
    mod = sys.modules.get("qoder_accounts")
    if mod is None:
        import qoder_accounts as mod
    return mod


def _campaign_list_needs_retry(*args, **kwargs):
    return _a()._campaign_list_needs_retry(*args, **kwargs)

def _identity_cache_log(*args, **kwargs):
    return _a()._identity_cache_log(*args, **kwargs)

def _machine_minimal_disabled(*args, **kwargs):
    return _a()._machine_minimal_disabled(*args, **kwargs)

def _pool_accounts_snapshot(*args, **kwargs):
    return _a()._pool_accounts_snapshot(*args, **kwargs)

def _truthy(*args, **kwargs):
    return _a()._truthy(*args, **kwargs)

def account_proxy_scope(*args, **kwargs):
    return _a().account_proxy_scope(*args, **kwargs)

def campaign_needs_achievement(*args, **kwargs):
    return _a().campaign_needs_achievement(*args, **kwargs)

def effective_remain(*args, **kwargs):
    return _a().effective_remain(*args, **kwargs)

def get_realm_config(*args, **kwargs):
    return _a().get_realm_config(*args, **kwargs)

def http_json(*args, **kwargs):
    return _a().http_json(*args, **kwargs)

def in_current_checkin_cycle(*args, **kwargs):
    return _a().in_current_checkin_cycle(*args, **kwargs)

def is_daily_campaign(*args, **kwargs):
    return _a().is_daily_campaign(*args, **kwargs)

def load_credits_sources(*args, **kwargs):
    return _a().load_credits_sources(*args, **kwargs)

def mark_openapi_missing(*args, **kwargs):
    return _a().mark_openapi_missing(*args, **kwargs)

def native_machine_identity(*args, **kwargs):
    return _a().native_machine_identity(*args, **kwargs)

def next_checkin_window(*args, **kwargs):
    return _a().next_checkin_window(*args, **kwargs)

def normalize_epoch(*args, **kwargs):
    return _a().normalize_epoch(*args, **kwargs)

def normalize_quota_payload(*args, **kwargs):
    return _a().normalize_quota_payload(*args, **kwargs)

def openapi_candidates(*args, **kwargs):
    return _a().openapi_candidates(*args, **kwargs)

def openapi_missing(*args, **kwargs):
    return _a().openapi_missing(*args, **kwargs)

def save_credits_source(*args, **kwargs):
    return _a().save_credits_source(*args, **kwargs)

def shared_unlimited(*args, **kwargs):
    return _a().shared_unlimited(*args, **kwargs)


class AccountQuotaMixin(object):
    def _mark_checkin_capability(self, available, reason=""):
        self._checkin_cap = bool(available)
        self._checkin_cap_reason = reason or ""
        self._checkin_cap_at = time.time()

    def checkin_capability(self):
        """签到能力（运行时探测结果）。

        None  = 尚未探测（调用方应实际尝试一次）
        True  = 本账号所在区域存在 /daily-check-in 接口
        False = 接口不存在（404/405/410，实测国际版即如此）——缓存 TTL 内跳过
        """
        if self._checkin_cap is None:
            return None, ""
        if time.time() - self._checkin_cap_at > _a().CHECKIN_PROBE_TTL:
            return None, self._checkin_cap_reason
        return self._checkin_cap, self._checkin_cap_reason

    def can_checkin(self):
        """今日是否还需要签到（能力由运行时探测，不再按区域硬编码）。"""
        capable, _ = self.checkin_capability()
        if capable is False:
            return False
        if not self.last_checkin:
            return True
        return not self._checkin_stamped_today()

    def checkin_status(self):
        """GET daily-check-in/status -> (ok, summary|error)。

        接口在本区域不存在时返回 (False, {"unavailable": True, reason:...})，
        并记录能力探测结果（活动上线后 TTL 到期会自动重探）。
        """
        # issue: 国际版签不到到 —— 基址走候选（openapi.qoder.sh 在部分网络不可达），
        # 只在连接失败 / 404 时换下一个，业务 4xx 不换。
        PATH_CHECKIN_STATUS = _a().PATH_CHECKIN_STATUS
        q, _code, _err = self._openapi_json(PATH_CHECKIN_STATUS,
                                            headers=self.headers(),
                                            timeout=8, retries=1,
                                            fallback=False)
        if q is None:
            body = _err or ""
            if _code in (404, 405, 410):
                mark_openapi_missing(self.endpoint_scope(), _a().PATH_CHECKIN_STATUS)
                self._mark_checkin_capability(
                    False, "%s (HTTP %d)" % (_a().CHECKIN_REASON_NOT_FOUND, _code))
                return False, {
                    "unavailable": True,
                    "reason": _a().CHECKIN_REASON_NOT_FOUND,
                    "http": _code,
                    "error": "HTTP %d %s" % (_code, body[:160]),
                }
            if _code == 403:
                # issue #40：403 多为**出口/WAF 拦截**（国际版该接口本来就不存在，
                # 正常应 404）。不写能力缓存（下次仍重探），给出可读原因——
                # 面板显示「上游拒绝访问」而不是一句裸 HTTP 403。
                return False, {
                    "unavailable": True,
                    "reason": "上游拒绝访问（HTTP 403）：可能是出口 IP/代理被拦截，"
                              "或本区域未开放该接口",
                    "http": 403,
                    "error": "HTTP 403 %s" % body[:160],
                }
            return False, {"unavailable": False,
                           "error": "HTTP %s %s" % (_code or "?", body[:160])}
        self._mark_checkin_capability(True, "")
        last = ""
        if q.get("lastClaimedAt"):
            try:
                last = time.strftime("%Y-%m-%d",
                                     time.localtime(int(q["lastClaimedAt"])))
            except Exception:
                last = ""
        today = time.strftime("%Y-%m-%d")
        status = str(q.get("status") or "")
        return True, {
            "status": status,
            "active": status in ("CLAIMABLE", "CLAIMED"),
            "today_checked_in": status == "CLAIMED" and last == today,
            "streak_days": int(q.get("currentStreakDays") or 0),
            "total_claim_days": int(q.get("totalClaimDays") or 0),
            "reward_credits": int(q.get("rewardCredits") or 0),
            "total_reward_credits": int(q.get("totalRewardCredits") or 0),
            "next_claim_at": int(q.get("nextClaimAt") or 0),
            "last_claimed_at": int(q.get("lastClaimedAt") or 0),
            "reward_expires_at": int(q.get("rewardExpiresAt") or 0),
        }

    def checkin(self):
        """每日签到：先查状态，未签则领取。返回 {ok, msg, ...}。

        不再按区域门控：接口不存在（国际版 404）按"本区域无此接口"跳过并给
        出明确原因，而不是静默什么都不做（历史问题：看板点签到毫无反应）。
        """
        ok, st = self.checkin_status()
        if not ok:
            if st.get("unavailable"):
                return {"ok": True, "unavailable": True,
                        "reason": st.get("reason"),
                        "msg": "本区域未开放 /sash/api/v1/me/daily-check-in 接口"
                               "（HTTP %s）：每日领取活动改由官方客户端承接"
                               % st.get("http")}
            return {"ok": False, "error": st.get("error") or str(st)}
        if st["today_checked_in"]:
            # #25-e：上游已领 -> 本地同步盖章（否则 lastCheckin 恒 null，
            # can_checkin 恒 True，调度器每轮重走该号——naonao 实测）。
            if not self._checkin_stamped_today():
                self._stamp_checkin()
            return {"ok": True, "already": True, "msg": "今日已签到",
                    "streak_days": st["streak_days"], "reward_credits": st["reward_credits"]}
        if not st["active"]:
            # CLAIMABLE / CLAIMED 之外的状态（如 DISABLED：活动批次下线），
            # 不发起无意义的 claim，按"活动未开放"成功跳过。
            return {"ok": True, "disabled": True, "status": st.get("status"),
                    "msg": "官方签到活动未开放 (status=%s)" % (st.get("status") or "?")}
        # 同上：基址走候选（只在连接失败/404 时换下一个）
        PATH_CHECKIN_CLAIM = _a().PATH_CHECKIN_CLAIM
        res, _code, _err = self._openapi_json(PATH_CHECKIN_CLAIM, method="POST",
                                              data=b"{}",
                                              headers=self.headers(),
                                              timeout=15, retries=1,
                                              fallback=False)
        if res is None:
            body = _err or ""
            # 上游并发/重复领取返回 409 ALREADY_CLAIMED —— 归一化为“已签”
            if "ALREADY_CLAIMED" in body:
                self._stamp_checkin()
                self._refresh_credits_quietly()
                return {"ok": True, "already": True, "msg": "今日已签到"}
            return {"ok": False, "error": "HTTP %s %s"
                    % (_code or "?", body[:160])}
        if str(res.get("result") or "") == "ALREADY_CLAIMED" or res.get("success") is False and "ALREADY" in str(res.get("error") or ""):
            self._stamp_checkin()
            self._refresh_credits_quietly()
            return {"ok": True, "already": True, "msg": "今日已签到"}
        if res.get("success") is False:
            # 复查一次：上游可能已记账
            ok2, st2 = self.checkin_status()
            if ok2 and st2["today_checked_in"]:
                self._stamp_checkin()
                return {"ok": True, "already": True, "msg": "今日已签到（复查确认）"}
            return {"ok": False, "error": str(res.get("error") or res)[:160]}
        reward = int(res.get("rewardCredits") or 0)
        self._stamp_checkin()
        # issue #40 后续：签到发的积分要**立刻反映到面板**。上游把奖励记进
        # addOnQuota，不刷余额的话面板仍显示旧值（报告者看到的
        # 「提示 +100 积分但余额不显示」）。失败不影响签到结果本身。
        self._refresh_credits_quietly()
        return {"ok": True, "msg": "签到成功 +%d 积分" % reward,
                "reward_credits": reward}

    def fetch_credit_usage(self, days=365, force=False):
        """官方积分消耗（0.4.3 客户端新增接口）。

        返回 {ok, total, peak, peak_date, daily:[{date, value}], unit, error?}：
          total      —— 窗口内累计消耗积分（官方口径，不是我们的 token 估算）
          peak       —— 单日峰值；peak_date 对应日期
          daily      —— 逐日消耗，可直接画热力图
        结果缓存 CREDIT_USAGE_TTL 秒（该接口是全量聚合，别跟着 5 秒轮询打）。
        """
        now = time.time()
        if not force and self._credit_usage_cache \
                and now - self._credit_usage_cache[0] < _a().CREDIT_USAGE_TTL:
            return self._credit_usage_cache[1]
        q_sum, code, err = self._openapi_json(_a().PATH_CREDIT_SUMMARY,
                                              headers=self.desktop_headers(),
                                              timeout=15, retries=1)
        if not isinstance(q_sum, dict):
            out = {"ok": False, "error": err or ("HTTP %s" % code),
                   "total": 0, "peak": 0, "peak_date": "", "daily": [],
                   "unit": "credits"}
            self._credit_usage_cache = (now, out)
            return out
        q_heat, _c2, _e2 = self._openapi_json(_a().PATH_CREDIT_HEATMAP,
                                              headers=self.desktop_headers(),
                                              timeout=20, retries=1)
        daily = []
        if isinstance(q_heat, dict):
            for item in (q_heat.get("items") or []):
                if not isinstance(item, dict):
                    continue
                try:
                    daily.append({"date": str(item.get("date") or ""),
                                  "value": float(item.get("value") or 0)})
                except (TypeError, ValueError):
                    continue
        out = {
            "ok": True,
            "total": float(q_sum.get("totalCredits") or 0),
            "peak": float(q_sum.get("peakCredits") or 0),
            "peak_date": str(q_sum.get("peakDate") or ""),
            "unit": str(q_sum.get("unit") or "credits"),
            "daily": daily[-int(days):] if days else daily,
        }
        self._credit_usage_cache = (now, out)
        return out

    def fetch_achievements(self, force=False):
        """已获得的成就 key 列表（用于解释活动「需先完成某成就」）。"""
        now = time.time()
        if not force and self._achievements_cache \
                and now - self._achievements_cache[0] < _a().CREDIT_USAGE_TTL:
            return self._achievements_cache[1]
        q, code, err = self._openapi_json(_a().PATH_ACHIEVEMENTS,
                                          headers=self.headers(),
                                          timeout=15, retries=1)
        keys = []
        if isinstance(q, dict):
            for item in (q.get("achievements") or []):
                if isinstance(item, dict) and item.get("achievementKey"):
                    keys.append(str(item["achievementKey"]))
        out = {"ok": isinstance(q, dict), "keys": keys,
               "error": "" if isinstance(q, dict) else (err or ("HTTP %s" % code))}
        self._achievements_cache = (now, out)
        return out

    def _refresh_credits_quietly(self):
        """签到/领奖后顺手刷新余额（best-effort，绝不抛）。"""
        try:
            return self.fetch_credits()
        except Exception:
            return {"ok": False, "error": "credits refresh after checkin failed"}

    def _openapi_json(self, path, method="GET", headers=None, data=None, fallback=True,
                      timeout=15, retries=1):
        """按 openapi 候选基址依次请求（仅连接失败/404 换下一个）。

        返回 (payload|None, code, error)。业务 4xx（401/403/429）不换基址——
        那说明地址是对的，只是这次被拒。fallback=False 时只探主基址（legacy
        端点在国际版必然 404，多探一个基址就是白等一个 RTT）。
        """
        last = (None, 0, "no openapi candidate")
        # 已知 404：直接返回（否则 intl 的 legacy 端点每次都要 0.x~10s 才失败，
        # 签到因此慢到不可用；TTL 6h 后允许重探，端点上线仍能被发现）。
        if openapi_missing(self.endpoint_scope(), path):
            return None, 404, "cached 404 (known missing in %s)" % self.realm
        tried = 0
        _bases = openapi_candidates(self.realm, self.realm_config())
        if not fallback:
            _bases = _bases[:1]
        for base in _bases:
            url = base + path
            tried += 1
            try:
                with account_proxy_scope(self):
                    return http_json(url, method=method, headers=headers,
                                     data=data, timeout=timeout,
                                     retries=retries), 200, ""
            except urllib.error.HTTPError as exc:
                body = ""
                try:
                    body = exc.read().decode("utf-8", "replace")
                except Exception:
                    pass
                last = (None, exc.code, "HTTP %d %s" % (exc.code, body[:120]))
                if exc.code in (404, 405, 410):
                    if tried >= 2:
                        mark_openapi_missing(self.endpoint_scope(), path)
                        return last
                    continue          # 首个基址 404：再试一个候选
                return last
            except Exception as exc:
                last = (None, 0, "%s @ %s" % (str(exc)[:100], base))
                continue              # 连接层失败：换下一个基址
        return last


    def _campaigns_get(self):
        """一次活动列表请求（桌面端头 -> 401/403 回退普通头，基址走候选）。

        返回 (payload|None, http_code, error_str)；payload 为服务端 JSON。
        """
        PATH_CAMPAIGNS = _a().PATH_CAMPAIGNS
        q, code, err = self._openapi_json(PATH_CAMPAIGNS,
                                          headers=self.desktop_headers())
        if q is None and code in (401, 403):
            q2, code2, err2 = self._openapi_json(_a().PATH_CAMPAIGNS,
                                                 headers=self.headers())
            if q2 is not None:
                return q2, 200, ""
            return None, code2, ("HTTP %d (desktop) / HTTP %d (plain)"
                                 % (code, code2))
        return q, code, err


    def campaigns(self, force=False):
        """GET /sash/api/v1/me/campaigns -> 官方活动平台状态（双区域通用）。

        官方把"每日领取 100 Credits"等限时活动搬到了 campaign 平台，取列表要
        **两层都对**：① 桌面端请求头（`desktop_headers()`）；② 服务端认可的
        **真实机器身份**（原生桥取，见 `native_machine_identity`）。两者任一
        不对都表现为 HTTP 200 + 列表里少活动（不报错），这正是"领不到"的根因。

        身份被拒时的自愈：若本次 `showCampaign=false`（通常意味着身份被判定为
        非官方客户端），清掉组件种子、强制换一个**新的**身份并重试，避免被拒
        的身份一直卡到重建容器（#18：同种子下组件只会返回同一个身份）。
        结果短缓存 CAMPAIGNS_TTL 秒（force=True 绕过）——该请求是上游最慢的
        一环，看板切换视图时不该重复等它。

        返回 {ok, available, show_campaign, claimable, campaign_url, campaigns,
              identity}，每条活动含 action_type / claim_status / benefit / end_at。
        """
        now = time.time()
        if not force and self._campaigns_cache \
                and now - self._campaigns_cache[0] < _a().CAMPAIGNS_TTL:
            return self._campaigns_cache[1]
        q, code, err = self._campaigns_get()
        # issue: intl 签不到到 —— 列表被隐藏且本机无原生身份时，用「最小机器头」
        # （只 os+hostname）再试一次；实测这一组合仍被服务端视为官方客户端。
        if isinstance(q, dict) and not q.get("showCampaign") \
                and getattr(self, "machine_headers_state", "") == MACHINE_HEADERS_OMITTED \
                and not _machine_minimal_disabled():
            try:
                with account_proxy_scope(self):
                    q2 = http_json(self.realm_config()["openapi"] + _a().PATH_CAMPAIGNS,
                                   method="GET",
                                   headers=self.desktop_headers(minimal=True),
                                   timeout=15, retries=1)
            except Exception:
                q2 = None
            if isinstance(q2, dict) and q2.get("showCampaign"):
                _identity_cache_log(
                    "INFO",
                    "campaigns: hidden list recovered with minimal machine headers (realm=%s)" % self.realm,
                )
                q, code, err = q2, 200, ""
        # 自愈条件必须与生产端同源：machine_identity_source 的合法值是
        # MACHINE_IDENTITY_NATIVE("runtime-info") 或 "derived"；"native" 仅为
        # 历史/测试桩别名。此前误用 native 字面量做等值判断，导致此分支永不命中
        # （口径分裂，已按 Lead 裁决统一到 runtime-info）。
        # 取舍留痕（勿误读为漏写）：此处**不做**缓存新鲜度节流。曾评估"仅当
        # _native_ident_cache 缺失或 ≥NATIVE_IDENTITY_TTL 才自愈"的方案，未采纳：
        # 该阈值会在"缓存新鲜但身份已被服务端作废"时阻止自愈，把用户重新打回
        # "整天领不到"的原始故障；宁可多一次刷新（原生桥实测 3.7s，且触发条件
        # 仅为服务端明确返回 showCampaign=false、并非高频路径），也不制造
        # "为什么没自愈"的新谜题（Lead 裁决，不实施）。
        if isinstance(q, dict) and not q.get("showCampaign") \
                and getattr(self, "machine_identity_source", "") in \
                (MACHINE_IDENTITY_NATIVE, "native"):
            # 服务端已不认当前身份，必须换一个**新的**：force 跳过全部缓存并
            # **覆盖落盘**（设计 §9.1/§9.2 写入点②），否则重建后仍会用被拒的旧身份。
            native_machine_identity(self.realm, self.uid, force=True)
            q2, code2, err2 = self._campaigns_get()
            if isinstance(q2, dict) and q2.get("showCampaign"):
                q, code, err = q2, code2, err2
        if not isinstance(q, dict):
            return {"ok": False, "available": code not in (404, 405, 410),
                    "error": err or ("HTTP %d" % code),
                    "machine_headers": getattr(self, "machine_headers_state",
                                               MACHINE_HEADERS_OMITTED),
                    "hint": self._machine_headers_hint()}
        items = []
        raw = q.get("campaigns")
        for c in (raw if isinstance(raw, list) else []):
            if not isinstance(c, dict):
                continue
            placements = c.get("placements")
            benefit = c.get("benefit") if isinstance(c.get("benefit"), dict) else {}
            # 官方中文标题/说明/详情页（placements[].content.zh）——活动名直接显示中文
            title_zh = title_en = desc_zh = detail = button = ""
            for pl in (placements if isinstance(placements, list) else []):
                cont = (pl or {}).get("content")
                if not isinstance(cont, dict):
                    continue
                zh = cont.get("zh") if isinstance(cont.get("zh"), dict) else {}
                en = cont.get("en") if isinstance(cont.get("en"), dict) else {}
                title_zh = title_zh or str(zh.get("title") or "")
                title_en = title_en or str(en.get("title") or "")
                desc_zh = desc_zh or str(zh.get("description") or "")
                detail = detail or str(zh.get("detailUrl") or en.get("detailUrl") or "")
                button = button or str(zh.get("buttonText") or en.get("buttonText") or "")
                if title_zh and desc_zh and detail:
                    break
            achievement_completed = c.get("achievementCompleted")
            items.append({
                "title_zh": title_zh,
                "title_en": title_en,
                "desc_zh": desc_zh,
                "detail_url": detail,
                "button_text": button,
                "campaign_id": str(c.get("campaignId") or c.get("campaign_id") or ""),
                "campaign_key": str(c.get("campaignKey") or c.get("campaign_key") or ""),
                "action_type": str(c.get("actionType") or c.get("action_type") or ""),
                "claim_status": str(c.get("claimStatus") or c.get("claim_status") or ""),
                "start_at": normalize_epoch(c.get("startAt") or c.get("start_at")),
                "end_at": normalize_epoch(c.get("endAt") or c.get("end_at")),
                "benefit": {
                    "kind": str(benefit.get("kind") or ""),
                    "amount": int(benefit.get("amount") or 0),
                },
                "required_achievement_key": str(
                    c.get("requiredAchievementKey") or ""),
                "achievement_completed": (achievement_completed
                                          if isinstance(achievement_completed, bool) else None),
                "unavailable_reason": str(c.get("unavailableReason") or ""),
                "placements": placements if isinstance(placements, list) else [],
            })
        st = {
            "ok": True,
            "available": True,
            "show_campaign": bool(q.get("showCampaign")),
            "claimable": bool(q.get("claimable")),
            "campaign_url": str(q.get("campaignUrl") or ""),
            "campaigns": items,
            # 身份来源（runtime-info=原生桥 / derived=派生回退；与下面的
            # machine_headers 正交——derived 时本次根本不发机器头，issue #10）
            "identity": getattr(self, "machine_identity_source", "derived"),
            # 本次实际是否携带 cosy-machine* 机器头：native / omitted
            "machine_headers": getattr(self, "machine_headers_state",
                                       MACHINE_HEADERS_OMITTED),
            # INTL+omitted 时的"已知限制"提示；其余场景为空串（CN 不发提示）
            "hint": self._machine_headers_hint(),
        }
        self.campaign_status = st
        self._campaigns_cache = (time.time(), st)
        return st

    def campaign_reward(self, campaign_id):
        """GET …/campaigns/{id}/reward -> 该活动的发放状态（幂等，只读）。"""
        cfg = self.realm_config()
        url = cfg["openapi"] + (_a().PATH_CAMPAIGN_REWARD % campaign_id)
        try:
            with account_proxy_scope(self):
                return http_json(url, method="GET", headers=self.desktop_headers(),
                                 timeout=20, retries=1)
        except Exception as exc:
            return {"error": str(exc)}

    def claim_campaign(self, campaign_id):
        """POST …/campaigns/{id}/claim -> 领取该活动奖励（官方幂等语义）。

        返回 {ok, status, replayed, failure_code, grant_id, amount, message}。
        服务端按"人"去重（同一机器指纹下的多账号合并为一人）：
          - 已领取 -> status=CLAIMED + replayed=true（幂等，不重复发放）；
          - 同人已领 -> status=BLOCKED + failureCode=SAME_PERSON_ALREADY_CLAIMED
            （实测：同机多号共享每轮一次的额度，第二个号会被 BLOCKED 且列表里
            隐藏该活动——官方文档写"每账号"，实际执行是"每人"）。
        """
        cfg = self.realm_config()
        url = cfg["openapi"] + (_a().PATH_CAMPAIGN_CLAIM % campaign_id)
        try:
            headers = self.desktop_headers()
            headers["Content-Type"] = "application/json"
            with account_proxy_scope(self):
                r = http_json(url, data=b"{}", method="POST",
                              headers=headers, timeout=20, retries=1)
        except urllib.error.HTTPError as exc:
            try:
                body = exc.read().decode("utf-8", "replace")
            except Exception:
                body = ""
            code = ""
            try:
                detail = json.loads(body)
                code = str(detail.get("failureCode") or detail.get("errorCode") or "").upper()
            except (AttributeError, ValueError):
                pass
            if code in ("ALREADY_CLAIMED", "REPLAYED"):
                return {"ok": True, "status": "CLAIMED", "replayed": True,
                        "message": "今日已领取（上游幂等确认）"}
            if code == "SAME_PERSON_ALREADY_CLAIMED":
                return {"ok": False, "blocked": True, "failure_code": code}
            if code in _a()._CAMPAIGN_FAILURE_CN:
                return {"ok": False, "failure_code": code,
                        "message": _a()._CAMPAIGN_FAILURE_CN[code]}
            return {"ok": False, "error": "活动领取请求被拒绝（HTTP %d）" % exc.code}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
        status = str(r.get("status") or "").upper()
        failure = str(r.get("failureCode") or "").upper()
        if failure == "SAME_PERSON_ALREADY_CLAIMED":
            return {"ok": False, "blocked": True, "status": status or "BLOCKED",
                    "replayed": False, "failure_code": failure or "BLOCKED",
                    "amount": int(((r.get("benefit") or {})
                                   if isinstance(r.get("benefit"), dict)
                                   else {}).get("amount") or 0),
                    "message": "同人已领取（同一设备/身份下其他账号本轮已领，"
                               "服务端按人去重）",
                    "raw": r}
        if not status and r.get("success") is False:
            return {"ok": False, "error": str(r.get("error") or r)[:160]}
        # 兑换码类奖励（REDEMPTION_CODE）：官方客户端语义 = CLAIMED 且
        # redemptionCode 非空才算拿到；仅 CLAIMED 无码 = 发放确认中。
        code = str(r.get("redemptionCode") or "").strip()
        if code:
            self.campaign_codes[campaign_id] = code
            if self.path and os.path.exists(os.path.dirname(self.path)):
                self.save(os.path.dirname(self.path))
        if failure in _a()._CAMPAIGN_FAILURE_CN:
            return {"ok": False, "status": status or "NOT_ELIGIBLE",
                    "failure_code": failure, "replayed": False,
                    "redemption_code": code,
                    "message": _a()._CAMPAIGN_FAILURE_CN[failure], "raw": r}
        benefit = r.get("benefit")
        amount = benefit.get("amount") if isinstance(benefit, dict) else None
        if amount is None:
            amount = r.get("amount")
        try:
            amount = max(0, int(amount)) if amount is not None else None
        except (TypeError, ValueError, OverflowError):
            amount = 0  # malformed receipt is not evidence of a positive grant
        return {
            "ok": not failure and r.get("success") is not False
                  and status in ("CLAIMED", "GRANTED", "SUCCESS"),
            "status": status,
            "replayed": bool(r.get("replayed")),
            "failure_code": failure or "",
            "grant_id": str(r.get("grantId") or ""),
            "redemption_code": code,
            "confirming": bool(status == "CLAIMED" and not code),
            "amount": amount if amount is not None else 0,
            "amount_reported": amount is not None,
            "message": ("已领取" if r.get("replayed") else "领取成功")
                       + (("，兑换码：%s" % code) if code else
                          ("，兑换码发放确认中" if status == "CLAIMED" else "")),
            "raw": r,
        }

    # 兼容类内调用：self.campaign_label(c) / qoder_accounts.campaign_label(c)
    @staticmethod
    def campaign_label(*args, **kwargs):
        return _a().campaign_label(*args, **kwargs)

    def campaign_checkin(self, gap=None, only_kinds=None):
        """活动平台签到：领取所有 CLAIMABLE 的 Credits 活动（每日 100 等）。

        先取一次机器身份（内存 → 落盘 → 组件；**不**强制换新——避免把
        「重建不换」的落盘缓存刷掉，设计 §9.1），再列活动、逐个领取。
        多账户场景下每个账号独立走这一遍。

        only_kinds: 只领这些 benefit.kind 的活动（如 ("", "CREDITS") 表示只做
                    每日签到领积分，不动兑换码/券类福利）。
        gap: 相邻两次 claim 请求之间的间隔（秒）；None=使用模块级安全默认
             CLAIM_GAP_DEFAULT（>=1.0s），显式传入时按传入值（下限 0）。

        返回 {ok, claimed:[...], already:[...], earned, message, campaigns,
              next_available_at, next_available_note}
          - 已是 CLAIMED 的活动计入 already（"今日已领取"）
          - 无可领取项且没有任何活动 -> ok=True + message 说明
          - next_available_at / next_available_note：下一个「每日 10:00（UTC+8）」
            的 epoch 秒与可读文本（见 next_checkin_window）；**无论本次是否真的
            领到都给出**，前端只在"没到账"时渲染。
        """
        claim_gap = _a().CLAIM_GAP_DEFAULT if gap is None else max(0.0, float(gap))
        # 领取前只需"身份有效"（内存 → 落盘 → 组件），**不要** force 刷新：
        # force 会让每次签到都换一套身份并把落盘缓存刷掉，「重建不换」就失效了
        # （设计 §9.1）。身份真被服务端作废时由 campaigns() 的自愈兜底刷新。
        native_machine_identity(self.realm, self.uid)
        # issue #130：同一请求上游偶发返回「没有每日活动 / claimable=false」
        # （报告者实测 10 次里 2 次），一次空结果就放弃会让当天签到直接丢掉。
        # 这里对**空结果/无可领项**重试两次（0.8s、2.0s 退避），拿到可领项即停。
        st = self.campaigns(force=True)      # 领取路径必须绕过缓存，看最新状态
        for _wait in (0.8, 2.0):
            if not _campaign_list_needs_retry(st, only_kinds):
                break
            try:
                time.sleep(_wait)
            except Exception:
                pass
            _retry = self.campaigns(force=True)
            if _retry.get("ok"):
                st = _retry
        if not st.get("ok"):
            next_at, next_note = next_checkin_window()
            return {"ok": False, "error": st.get("error") or "campaigns 查询失败",
                    "earned": 0, "claimed": [], "already": [], "blocked": [],
                    "pending": [], "locked": [], "codes": [], "views": [],
                    "next_available_at": next_at,
                    "next_available_note": next_note}
        claimed, already, earned, errors, blocked = [], [], 0, [], []
        pending, locked, codes, views = [], [], [], []   # 券/成就/详情类
        for c in st["campaigns"]:
            if only_kinds is not None:
                kind = str((c.get("benefit") or {}).get("kind") or "").upper()
                if kind not in only_kinds:
                    continue      # 只要"每日签到领积分"时跳过券类/其它奖励
            cid = c["campaign_id"]
            cname = c["campaign_key"] or cid
            label = self.campaign_label(c)
            reason = str(c.get("unavailable_reason") or "").upper()
            action_type = str(c.get("action_type") or "")
            try:
                amount = int((c.get("benefit") or {}).get("amount") or 0)
            except (TypeError, ValueError):
                amount = 0
            if c["claim_status"] == "CLAIMED":
                # #25 遗留：**归类先于 action_type 过滤**——官方在领取后会把
                # actionType 降级成 VIEW_DETAILS（intl 实测），若先按 action_type
                # 过滤会把「已领」事实丢掉，兜底成「当前账号暂无可领取的官方
                # 活动」（报告者看到的那句日志）。归类判据与 tasks 侧同源：
                # 有奖励（amount>0）或 action_type 仍是可领类 -> 已领取；
                # 真·详情类（无奖励）以及跨多日一次性活动（如 5 天限时会员福利）
                # 不计入每日签到「今日已领取」，避免每日活动暂缺时误盖签到章。
                if (amount > 0 or action_type in ("", "CLAIM_BENEFIT")) and is_daily_campaign(c):
                    already.append(c)
                    # #25-e：已领 = 当前签到周期已完成——循环后统一盖章（见下），
                    # 不在循环内 save（多活动时不重复写盘）。
                else:
                    views.append(c)      # 详情类或非每日一次性活动：不算每日"已领取"
                if self.campaign_codes.get(cid):
                    codes.append({"campaign": label, "code": self.campaign_codes[cid]})
                continue
            # 以下只针对"还没领"的活动：详情类无奖励，不参与领取/归类
            if action_type not in ("", "CLAIM_BENEFIT"):
                continue
            if c["claim_status"] != "CLAIMABLE":
                # 不可领取但并非"与我们无关"：名额发完 / 成就未完成要如实报出来
                # （官方前端状态机：REDEMPTION_CODE_OUT_OF_STOCK=outOfStock，
                #   ACHIEVEMENT_NOT_COMPLETED=locked）
                if reason == "REDEMPTION_CODE_OUT_OF_STOCK":
                    pending.append(c)
                elif campaign_needs_achievement(c):
                    locked.append(c)
                elif reason in _a()._CAMPAIGN_FAILURE_CN:
                    errors.append("%s: %s（%s）" % (cname, _a()._CAMPAIGN_FAILURE_CN[reason], reason))
                continue
            if c["action_type"] and c["action_type"] != "CLAIM_BENEFIT":
                continue      # VIEW_DETAILS 类活动无需（也不能）领取
            if self.campaign_blocked_until.get(cid, 0) > time.time():
                blocked.append({"campaign": cname,
                                "failure_code": "SAME_PERSON_ALREADY_CLAIMED",
                                "cooldown": True})
                continue      # 同人已领（冷却中）：不再重复 POST
            res = self.claim_campaign(cid)
            if res.get("ok"):
                amount = res.get("amount")
                if amount is None or res.get("amount_reported") is False:
                    amount = (c.get("benefit") or {}).get("amount") or 0
                if is_daily_campaign(c):
                    self._stamp_checkin()
                if res.get("replayed"):
                    if is_daily_campaign(c):
                        already.append(c)
                    else:
                        views.append(c)
                else:
                    claimed.append(c)
                    earned += int(amount or 0)
                if res.get("redemption_code"):
                    codes.append({"campaign": label,
                                  "code": res["redemption_code"]})
            elif res.get("blocked"):
                # 服务端按"人"去重：同机器/同身份下其他账号本轮已领。
                # 记 6 小时冷却（多账号同机器时不必每轮都试），并保留原因。
                self.campaign_blocked_until[cid] = time.time() + 6 * 3600
                if self.path and os.path.exists(os.path.dirname(self.path)):
                    self.save(os.path.dirname(self.path))
                blocked.append({"campaign": label,
                                "failure_code": res.get("failure_code")})
            elif res.get("failure_code") == "REDEMPTION_CODE_OUT_OF_STOCK":
                pending.append(c)
            elif res.get("failure_code") == "ACHIEVEMENT_NOT_COMPLETED":
                locked.append(c)
            else:
                code = res.get("failure_code")
                detail = _a()._CAMPAIGN_FAILURE_CN.get(code) or res.get("error")
                if not detail:
                    detail = "上游未确认领取（status=%s）" % (res.get("status") or "?")
                if code in _a()._CAMPAIGN_FAILURE_CN:
                    detail += "（%s）" % code
                errors.append("%s: %s" % (cname, detail))
            # 每个 claim 请求之后统一等待一次：成功/被挡/失败都刚打过上游，
            # 相邻请求间隔由 gap 保证（默认 CLAIM_GAP_DEFAULT，防风控）。
            time.sleep(claim_gap)
        if already and not self._checkin_stamped_today():
            # #25-e：已有 CLAIMED 的签到类活动 = 今日已领 -> 本地盖章一次。
            self._stamp_checkin()
        if claimed:
            labels = "、".join(self.campaign_label(c) for c in claimed)
            if earned == 0 and only_kinds == ("", "CREDITS"):
                msg = "上游确认处理（%s），本次未新增积分" % labels
            else:
                msg = "活动领取成功 +%d Credits（%s）" % (earned, labels)
        elif blocked:
            msg = ("同人已领取：同一设备/身份下的其他账号本轮已领过（服务端按人去重，"
                   "failureCode=%s）" % blocked[0].get("failure_code"))
        elif already:
            msg = "今日活动奖励已领取（%s）" % "、".join(
                self.campaign_label(c) for c in already)
        elif errors:
            msg = "活动领取未成功：%s" % "; ".join(errors)[:200]
        elif pending:
            msg = ("名额已发完，次日 10:00 后可再领：%s（活动 %s）" % (
                "、".join(c["required_achievement_key"] or "无门槛任务"
                          for c in pending),
                ", ".join(c["campaign_key"] or c["campaign_id"] for c in pending)))
        elif locked:
            msg = ("需先在官方桌面端完成新人任务后可领：%s（活动 %s）" % (
                ", ".join(c["required_achievement_key"] or "?"
                          for c in locked),
                ", ".join(c["campaign_key"] or c["campaign_id"] for c in locked)))
        else:
            msg = "当前账号暂无可领取的官方活动。" + _a().CAMPAIGN_DESKTOP_LOGIN_HINT
        # 有待补货/待完成任务的活动时，把它们附在结论里（一键签到日志要能看到）
        extra = ""
        if pending:
            extra = "；另有活动今日名额已发完、次日 10:00 后重试：%s" % "、".join(
                self.campaign_label(c) for c in pending)
        elif locked:
            extra = "；另有活动需先完成新人任务（%s）：%s" % (", ".join(
                c.get("required_achievement_key") or "?" for c in locked),
                "、".join(self.campaign_label(c) for c in locked))
        if extra and "名额已发完" not in msg and "新人任务" not in msg:
            msg += extra
        # 领取动作会改变活动状态：让下一次列表查询重新拉取（不吃 20s 缓存）
        self._campaigns_cache = None
        # 「下次可签到时间」无条件给出（真领取 / 已领 / 被挡 / 名额发完 / 任务未完成 /
        # 无可领项 全部走这一个出口）：是否渲染由前端按需决定，后端不替前端判断。
        next_at, next_note = next_checkin_window()
        return {"ok": not errors, "claimed": claimed, "already": already,
                "blocked": blocked, "earned": earned, "message": msg,
                "pending": pending, "locked": locked, "codes": codes,
                "views": views,
                "campaigns": st["campaigns"], "errors": errors,
                "next_available_at": next_at,
                "next_available_note": next_note}


    def _checkin_stamped_today(self):
        """#25-e：本地当前签到周期（每日 10:00 UTC+8 刷新）是否已盖章。

        注意：Qoder 每日 100 Credits 按每日 10:00（UTC+8）换轮，不能按自然日 00:00
        判定——否则 05:45/09:00（10:00 换轮前）命中上一轮已领取并盖章后，会把
        10:00 之后真正开启的新一轮锁成「今日已签」。
        """
        return in_current_checkin_cycle(self.last_checkin)

    def _note_quota_anomaly(self, raw, reason):
        """#25-d：记录一次「不可信的 quota 响应」并**保留旧快照**。

        落盘 lastQuotaAnomaly（含截断 raw 摘要）——下次能把「上游真说
        超额」与「解析失败」一眼分开（报告者最贵的教训：没有原始响应，
        那次写入至今无法回溯）。返回 ok=False 的调用方语义。
        """
        try:
            if isinstance(raw, (str, bytes)):
                raw_digest = str(raw)[:400]
            else:
                raw_digest = json.dumps(raw, ensure_ascii=False)[:400]
        except Exception:
            raw_digest = repr(raw)[:400]
        anomaly = {"at": time.strftime("%Y-%m-%d %H:%M:%S"),
                   "reason": reason, "raw": raw_digest}
        self.last_quota_anomaly = anomaly
        # issue #40 后续：全 0 退化体（团队/免费号常见）此前只在日志里留痕，
        # 面板一片空白看不出"上游确实返回了 0"。这里单独记一个**降级标记**，
        # 面板据此显示「0*（上游返回空额度）」而不是假装没查过。
        self.credits_degraded = {
            "at": anomaly["at"],
            "reason": str(reason or ""),
            "raw": raw_digest[:200],
        }
        if self.path and os.path.exists(os.path.dirname(self.path)):
            self.save(os.path.dirname(self.path))
        return {"ok": False,
                "error": "degenerate quota body (%s); kept previous snapshot"
                         % reason,
                "anomaly": anomaly}

    def _stamp_checkin(self):
        self.last_checkin = time.strftime("%Y-%m-%d %H:%M:%S")
        if self.path and os.path.exists(os.path.dirname(self.path)):
            self.save(os.path.dirname(self.path))

    def _other_realm_quota_hint(self):
        """issue #40 探测：令牌是否属于**另一个区域**（realm 标记错误）。

        部分 403 是「账号标了 intl、令牌却是国内版」导致的——同一个 token
        打另一区的 quota 会成功。只在 403 时探测一次，不发任何写操作。
        返回可读提示字符串；不属于该情形返回空串。
        """
        if self.realm_config().get("vpc_instance") or get_realm_config(
                "cn" if self.realm != "cn" else "intl").get("vpc_instance"):
            return ""  # 不将任何令牌用于 VPC / 公网之间的跨区试探。
        other = "cn" if self.realm != "cn" else "intl"
        try:
            url = get_realm_config(other)["openapi"] + _a().PATH_QUOTA
            with account_proxy_scope(self):
                q = http_json(url, method="GET", headers=self.headers(),
                              timeout=20, retries=1)
        except Exception:
            return ""
        if not isinstance(q, dict):
            return ""
        if not any(k in q for k in ("userQuota", "addOnQuota")):
            return ""
        name = "国内版" if other == "cn" else "国际版"
        return ("该账号的令牌在%s可用，本区 403 很可能是**区域标记错误**："
                "请在面板重新扫描/导入该账号（或把 realm 改成 %s）"
                % (name, other))

    # -- 用量端点自动探测（issue #141） -------------------------------
    def probe_credits_endpoints(self, accounts_dir=None, limit=None):
        """按「主机 × 路径」候选矩阵探测额度接口，返回逐项结果。

        limit: 只探测前 N 个候选（None = 全部）。命中者写入
        accounts/credits-source.json，之后 fetch_credits 优先用它。
        """
        cfg = self.realm_config()
        hosts = []
        _cand_hosts = [cfg.get("openapi")]
        if not cfg.get("vpc_instance"):
            _cand_hosts.extend(cfg.get("openapi_fallbacks") or ())
        _cand_hosts.append(cfg.get("website"))
        for h in _cand_hosts:
            h = str(h or "").rstrip("/")
            if h and h not in hosts:
                hosts.append(h)
        # 已知来源优先：命中过就第一个试，正常情况下 1 次请求就返回。
        known = load_credits_sources(accounts_dir or "").get(self.endpoint_scope())
        order = []
        if (isinstance(known, dict) and known.get("host") and known.get("path")
                and self._credits_source_allowed(str(known["host"]).rstrip("/"))):
            order.append((str(known["host"]).rstrip("/"), str(known["path"])))
        for host in hosts:
            for path in _a().CREDITS_PATHS:
                if (host, path) not in order:
                    order.append((host, path))
        if limit is None:
            limit = 4          # 默认只试 4 个：面板 90s 超时之外的候选没意义
        rows = []
        hit = None
        tried = 0
        for host, path in order:
            if True:
                if limit is not None and tried >= limit:
                    break
                tried += 1
                url = host + path
                row = {"url": url, "host": host, "path": path,
                       "status": None, "ok": False, "fields": []}
                try:
                    with account_proxy_scope(self):
                        body = http_json(url, method="GET",
                                         headers=self.headers(url=url),
                                         timeout=8, retries=0)
                except urllib.error.HTTPError as exc:
                    row["status"] = exc.code
                    rows.append(row)
                    continue
                except Exception as exc:
                    row["status"] = 0
                    row["error"] = str(exc)[:120]
                    rows.append(row)
                    continue
                row["status"] = 200
                norm = normalize_quota_payload(body, self.realm)
                if norm:
                    row["ok"] = True
                    row["fields"] = norm["fields"]
                    row["composition"] = norm["composition"]
                    if hit is None:
                        hit = (host, path, norm)
                else:
                    row["note"] = "200 but no recognizable quota fields"
                rows.append(row)
            if limit is not None and tried >= limit:
                break
        if hit and accounts_dir:
            save_credits_source(accounts_dir, self.endpoint_scope(), hit[0], hit[1],
                                hit[2]["fields"])
        return {"ok": bool(hit), "realm": self.realm, "rows": rows,
                "hit": ({"host": hit[0], "path": hit[1],
                         "composition": hit[2]["composition"]}
                        if hit else None)}

    def _credits_from_composition(self, norm):
        """把归一化的「构成」落成 credits 结构（issue #141）。"""
        comp = list(norm.get("composition") or [])
        shared = next((b for b in comp if b.get("kind") == "shared"), None)
        shared_remain = int(shared.get("remain") or 0) if (
            shared and shared.get("available", True)
            and not shared.get("unlimited")) else 0
        previous = effective_remain(self.credits)
        packages = []
        for b in comp:
            if b.get("kind") == "shared":
                continue
            item = {"name": b.get("name") or "额度",
                    "remain": int(b.get("remain") or 0),
                    "used": int(b.get("used") or 0),
                    "size": int(b.get("size") or 0),
                    "kind": b.get("kind") or "pack"}
            for key in ("expires_at", "days_left", "no_expiry", "models",
                        "available", "unlimited", "package_code", "is_expired"):
                if b.get(key) is not None:
                    item[key] = b[key]
            packages.append(item)
        self.credits = {
            "remain": int(norm.get("remain") or 0),
            "remain_effective": int(norm.get("remain") or 0) + shared_remain,
            "used": int(norm.get("used") or 0),
            "size": int(norm.get("size") or 0),
            "exceeded": bool(norm.get("exceeded")),
            "usage_pct": norm.get("usage_pct"),
            "expires_at": norm.get("expires_at"),
            "shared": shared,
            "packages": packages,
            # issue #141：构成明细（套餐内 / 资源包 / SOTA / 共享池）
            "composition": comp,
            "source": norm.get("source") or "",
            "updated_at": time.time(),
            "updated_iso": time.strftime("%Y-%m-%d %H:%M:%S"),
        }
        current = self.credits["remain_effective"]
        try:
            if previous is not None and int(previous) != current:
                self.last_credits_delta = current - int(previous)
                self.last_credits_delta_at = time.time()
        except (TypeError, ValueError, OverflowError):
            pass  # 旧快照的坏数值不能阻止本次有效查询。
        self.last_quota_anomaly = None
        self.credits_degraded = None
        self.revive_balance_cooldown()
        if self.path and os.path.exists(os.path.dirname(self.path)):
            _acc_dir = os.path.dirname(self.path)
            self.save(_acc_dir)
            try:
                import qoder_webhooks as _qw
                _qw.evaluate_account_credits(
                    _acc_dir,
                    uid=self.uid,
                    nickname=self.nickname or "",
                    realm=self.realm or "",
                    effective_remain=self.credits.get("remain_effective"),
                    soonest_days=self.soonest_expiring_days(),
                    is_unknown=False,
                    is_unlimited=shared_unlimited(self.credits),
                )
            except Exception:
                pass
        return {"ok": True, "credits": self.credits}

    def _fetch_credits_via_source(self, accounts_dir, src):
        """按已探测到的端点取额度；失败返回 None（调用方回退默认路径）。"""
        if not isinstance(src, dict):
            return None
        host = str(src.get("host") or "").rstrip("/")
        path = str(src.get("path") or "")
        if not host or not path:
            return None
        cfg = self.realm_config()
        if not self._credits_source_allowed(host):
            return None  # 忽略公网或其它实例遗留的额度来源缓存。
        try:
            with account_proxy_scope(self):
                body = http_json(host + path, method="GET", headers=self.headers(),
                                 timeout=20, retries=0)
        except Exception:
            return None
        norm = normalize_quota_payload(body, self.realm)
        # size 不含共享池：仅共享额度时为 0；个人全 0 退化体仍不采纳。
        if not norm or (not norm.get("size") and "shared" not in norm["fields"]):
            return None
        norm["source"] = host + path
        return self._credits_from_composition(norm)

    def fetch_credits(self):
        """GET /api/v2/quota/usage -> 聚合基础额度 + 赠送/签到额度。

        issue #141：INTL 上这个端点经常 404/403，所以先用**自动探测**到的
        （主机, 路径）组合；没有记录或取不到时再走默认路径，全部失败则
        触发一次探测并重试——探测结果按区域缓存 6 小时。
        """
        _dir = os.path.dirname(self.path) if self.path else None
        _srcs = load_credits_sources(_dir) if _dir else {}
        _src = _srcs.get(self.endpoint_scope())
        if _src:
            _hit = self._fetch_credits_via_source(_dir, _src)
            if _hit:
                return _hit
        cfg = self.realm_config()
        url = cfg["openapi"] + _a().PATH_QUOTA
        hint = ""
        try:
            with account_proxy_scope(self):
                q = http_json(url, method="GET", headers=self.headers(), timeout=30)
        except urllib.error.HTTPError as exc:
            if exc.code in (401, 403):
                # issue #40：403 常见于 WAF/出口被拦、或令牌区域标记错误。
                # 先用**桌面端同款头**重试一次（官方客户端会用这套），仍失败
                # 再给出可操作说明——不再把裸 403 当唯一信息。
                try:
                    with account_proxy_scope(self):
                        q = http_json(url, method="GET",
                                      headers=self.desktop_headers(), timeout=30)
                except Exception as exc2:
                    # issue #141：默认端点失败 -> 主动探测一次（限 6 个候选），
                    # 命中就立刻改用新端点，别让 INTL 用户一直看到 0/0。
                    if _dir:
                        _probe = self.probe_credits_endpoints(_dir, limit=6)
                        if _probe.get("hit"):
                            _retry = self._fetch_credits_via_source(
                                _dir, _probe["hit"])
                            if _retry:
                                return _retry
                    hint = self._other_realm_quota_hint()
                    return {
                        "ok": False,
                        "http": exc.code,
                        "error": "HTTP %s %s%s"
                                 % (exc.code, str(exc2)[:160],
                                    (" ｜ " + hint) if hint else ""),
                    }
            else:
                if _dir:
                    _probe = self.probe_credits_endpoints(_dir, limit=6)
                    if _probe.get("hit"):
                        _retry = self._fetch_credits_via_source(
                            _dir, _probe["hit"])
                        if _retry:
                            return _retry
                return {"ok": False, "http": exc.code, "error": str(exc)}
        except Exception as exc:
            if _dir:
                _probe = self.probe_credits_endpoints(_dir, limit=6)
                if _probe.get("hit"):
                    _retry = self._fetch_credits_via_source(_dir, _probe["hit"])
                    if _retry:
                        return _retry
            return {"ok": False, "error": str(exc)}
        # #25-d：非 dict 响应（解析失败形态）直接走退化路径——旧实现会在这里
        # 抛 AttributeError，且不留任何现场。
        if not isinstance(q, dict):
            return self._note_quota_anomaly(q, "non-dict response")
        uq = q.get("userQuota") or {}
        aq = q.get("addOnQuota") or {}

        def _num(d, k):
            try:
                return float(d.get(k) or 0)
            except Exception:
                return 0.0

        def _expiry_of(src):
            """把上游额度对象里的到期信息**防御性透传**进 packages（存在才写）。

            S1 实测（2026-10）：上游 userQuota / addOnQuota 内部**没有**任何
            到期字段，只有响应顶层 expiresAt（归属未证实，刻意不映射到包级——
            误贴会把「按月重置」的额度算成临期，反向消耗）。本函数只做透传、
            不臆造：哪天上游补上 expiresAt / daysLeft / packageCode，
            soonest_expiring_days 无需改码即可生效。
            """
            if not isinstance(src, dict):
                return {}
            out = {}
            for key in ("expiresAt", "expireAt", "expires_at"):
                if src.get(key) is not None:
                    out["expires_at"] = normalize_epoch(src[key])
                    break
            for key in ("daysLeft", "days_left"):
                if src.get(key) is not None:
                    out["days_left"] = src[key]
                    break
            if src.get("noExpiry") is not None:
                out["no_expiry"] = bool(src.get("noExpiry"))
            code = src.get("packageCode") or src.get("package_code")
            if code:
                out["package_code"] = str(code)
            return out

        remain = int(_num(uq, "remaining") + _num(aq, "remaining"))
        used = int(_num(uq, "used") + _num(aq, "used"))
        size = int(_num(uq, "total") + _num(aq, "total"))
        # issue #141 后续：老口径只累加 userQuota + addOnQuota，**漏掉 SOTA 专属积分**
        # 之类的新容器（INTL 实测 1800 资源包 + 2000 SOTA，面板却只显示 1800）。
        # 归一器认得这些容器，就用它的合计覆盖；共享池照旧单列（组织级去重）。
        _norm = normalize_quota_payload(q, self.realm) or {}
        _comp = _norm.get("composition") or []
        if _comp:
            remain = int(_norm.get("remain") or remain)
            size = int(_norm.get("size") or size)
            used = int(_norm.get("used") or used)
        # ---- #25-d：退化 body 合理性守卫（保守）--------------------------
        # 形态（naonao 实测）：isQuotaExceeded=true + 两个 quota 全 0/缺键。
        # 判定**不依赖** expiresAt=253402214400——那是 CN 号「永不过期」的
        # 正常占位，健康号同样返回它，拿它当判据会误伤。
        # 判据：exceeded=true 且 remain 合计=0 且 size 合计=0（「从没有过
        # 额度」；真·耗尽的特征是 size>0 而 remain=0，会被放行）；或两个
        # quota 键都缺失（解析不了 -> 拒绝写入比写 0 诚实）。
        # 保守性：任一信号单独出现都放行——真·余额归零与新号不受影响。
        both_missing = (not isinstance(q.get("userQuota"), dict)
                        and not isinstance(q.get("addOnQuota"), dict))
        if both_missing and _comp:
            # 组织成员可只返回 orgResourcePackage，缺个人额度不代表查询失败。
            _norm["source"] = url
            return self._credits_from_composition(_norm)
        has_shared = any(b.get("kind") == "shared" for b in _comp)
        degenerate = both_missing or (bool(q.get("isQuotaExceeded"))
                                      and remain == 0 and size == 0
                                      and not has_shared)
        if degenerate:
            return self._note_quota_anomaly(
                q, "both quota objects missing" if both_missing
                else "exceeded=true with zero size/remain")
        # issue #39：上游若有**共享额度池**（团队/企业/池化），原样纳入
        # packages 与 credits.shared——此前只显示套餐内 + 赠送，共享额度被漏掉。
        # 字段名按常见形态兼容；不存在就不编造（面板不显示该行）。
        # 实测字段（issue #39 报告者提供）：团队账号返回
        #   "orgResourcePackage": {"used":1548,"remaining":952,"percentage":0.62,
        #                          "unit":"credits","cap":2500,"available":true}
        # 注意它用 cap（不是 total），且带 available——不可用时不计入有效余额。
        shared = None
        for _key in ("orgResourcePackage", "sharedQuota", "teamQuota",
                     "poolQuota", "sharedCredits", "sharedCredit"):
            _src = q.get(_key)
            if isinstance(_src, dict):
                shared = {
                    "remain": int(_num(_src, "remaining")),
                    "used": int(_num(_src, "used")),
                    # issue #67：cap=-1 是「不设上限」的哨兵值，不是真实额度；
                    # remaining 往往只是占位填数（used 恒 0、同组织各账号回显一致）。
                    "size": int(_num(_src, "cap") or _num(_src, "total")),
                    # 缺键 = "没声明不可用" = 可用（与原 bool(_src.get("available", True)) 等价）；
                    # 显式 null / "false" / 0 = 不可用。写成 .get(k, True) + 默认 True
                    # 才保留原语义——只写 _truthy(_src.get("available")) 会把缺键
                    # 变成 False，共享额度白有（issue #39 的症状原样回来）。
                    "available": _truthy(_src.get("available", True), default=True),
                    "source": _key,
                    **_expiry_of(_src),
                }
                if shared["size"] < 0:
                    # 无限池：display 与护栏都不应把占位的 remaining 当余额
                    shared["unlimited"] = True
                break
            if isinstance(_src, (int, float)) and not isinstance(_src, bool):
                shared = {"remain": int(_src), "used": 0, "size": int(_src),
                          "available": True, "source": _key}
                break
        _pkgs = [
            {"name": "基础额度", "remain": int(_num(uq, "remaining")),
             "used": int(_num(uq, "used")), "size": int(_num(uq, "total")),
             **_expiry_of(uq)},
            {"name": "赠送/签到额度", "remain": int(_num(aq, "remaining")),
             "used": int(_num(aq, "used")), "size": int(_num(aq, "total")),
             **_expiry_of(aq)},
        ]
        if shared:
            _pkgs.append({"name": "共享额度", **shared})
        # issue #39：团队账号的 userQuota 可能已用满（remain=0）而共享池仍有余额
        # ——有效余额 = 套餐 remain + 可用的共享 remain。护栏与汇总按它判断，
        # 否则「套餐用满但共享池还有 952」会被误判为余额耗尽。
        _shared_avail = (shared.get("remain") or 0) \
            if (shared and shared.get("available", True)
                and not shared.get("unlimited")) else 0
        remain_effective = int(remain + _shared_avail)
        _prev_eff = None
        try:
            _prev_eff = (self.credits or {}).get("remain_effective")
        except Exception:
            _prev_eff = None
        self.credits = {
            "remain": remain,
            "remain_effective": remain_effective,
            "used": used,
            "size": size,
            "exceeded": bool(q.get("isQuotaExceeded")),
            "usage_pct": q.get("totalUsagePercentage"),
            "expires_at": normalize_epoch(q.get("expiresAt")),
            "shared": shared,
            "packages": _pkgs,
            # issue #141：把响应归一成「构成」（套餐内 / 资源包 / SOTA / 共享池）。
            # 归一器认得字段名，认不出就为空——不臆造。
            "composition": _comp,
            "source": url,
            "updated_at": time.time(),
            "updated_iso": time.strftime("%Y-%m-%d %H:%M:%S"),
        }
        # 旧解析只认 userQuota + addOnQuota，SOTA 等容器会被漏掉，于是面板
        # 「剩余」比官方少一块（现场：官方 1800+2000=3800，网关只显示 1800）。
        # 有构成时以构成为准重算主数字（不含共享池——组织级、单独去重）。
        _comp = [b for b in (self.credits.get("composition") or [])
                 if b.get("kind") != "shared" and b.get("available", True)]
        if _comp:
            _r = sum(int(b.get("remain") or 0) for b in _comp)
            _u = sum(int(b.get("used") or 0) for b in _comp)
            _s = sum(int(b.get("size") or 0) for b in _comp)
            if _r or _s:
                self.credits["remain"] = _r
                self.credits["used"] = _u
                self.credits["size"] = _s
                _shared_remain = int((shared or {}).get("remain") or 0) \
                    if (shared and shared.get("available", True)
                        and not shared.get("unlimited")) else 0
                remain_effective = int(_r) + _shared_remain
                self.credits["remain_effective"] = remain_effective
        # 面板用：积分变化（正=进账、负=消耗）。只在数值真的变了时更新，
        # 同日多次刷新保留最后一次，避免签到 +100 被后续刷新覆盖成 0。
        try:
            if _prev_eff is not None and int(_prev_eff) != int(remain_effective):
                self.last_credits_delta = int(remain_effective) - int(_prev_eff)
                self.last_credits_delta_at = time.time()
        except Exception:
            pass
        self.last_quota_anomaly = None    # 正常体：清掉上次异常标记
        self.credits_degraded = None
        # task-61：余额刷新是 402 停放的**唯一**解封路径（remain > 0 才解）。
        self.revive_balance_cooldown()
        if self.path and os.path.exists(os.path.dirname(self.path)):
            _acc_dir = os.path.dirname(self.path)
            self.save(_acc_dir)
            try:
                import qoder_webhooks as _qw
                _qw.evaluate_account_credits(
                    _acc_dir,
                    uid=self.uid,
                    nickname=self.nickname or "",
                    realm=self.realm or "",
                    effective_remain=self.credits.get("remain_effective"),
                    soonest_days=self.soonest_expiring_days(),
                    is_unknown=False,
                    is_unlimited=shared_unlimited(self.credits),
                )
            except Exception:
                pass
        return {"ok": True, "credits": self.credits}

    def fetch_plan(self):
        """GET /api/v2/user/plan -> 套餐名（Pro Trial 等）。"""
        cfg = self.realm_config()
        url = cfg["openapi"] + _a().PATH_PLAN
        try:
            with account_proxy_scope(self):
                p = http_json(url, method="GET", headers=self.headers(), timeout=15,
                              retries=1)
        except Exception:
            return self.plan
        name = str(p.get("plan_tier_name") or p.get("user_type") or "")
        if name and name != self.plan:
            self.plan = name
            if self.path and os.path.exists(os.path.dirname(self.path)):
                self.save(os.path.dirname(self.path))
        return name

    # -- Pro 升级包（一次性 +1800） ---------------------------------------
    def pro_eligibility(self):
        cfg = self.realm_config()
        url = cfg["openapi"] + _a().PATH_PRO_ELIGIBILITY
        try:
            with account_proxy_scope(self):
                m = http_json(url, method="GET", headers=self.headers(), timeout=15,
                              retries=1)
            return True, bool(m.get("eligible"))
        except urllib.error.HTTPError as exc:
            if exc.code in (404, 403, 410):
                # 端点不存在 / 活动已下线：查询成功，只是不可领取
                return True, False
            return False, "HTTP %d" % exc.code
        except Exception as exc:
            return False, str(exc)

    def pro_claim(self):
        cfg = self.realm_config()
        url = cfg["openapi"] + _a().PATH_PRO_CLAIM
        try:
            with account_proxy_scope(self):
                m = http_json(url, data=b"{}", method="POST", headers=self.headers(),
                              timeout=15, retries=1)
        except urllib.error.HTTPError as exc:
            try:
                body = exc.read().decode("utf-8", "replace")
            except Exception:
                body = ""
            if exc.code == 409 or "ALREADY" in body:
                return {"ok": True, "already": True, "msg": "Pro 升级包已领取过"}
            return {"ok": False, "error": "HTTP %d %s" % (exc.code, body[:160])}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
        if m.get("success") is False:
            return {"ok": False, "error": str(m.get("message") or m)[:160]}
        return {"ok": True, "msg": "Pro 升级包领取成功", "data": m}


class CreditsRefresher(object):
    """后台余额刷新 + 当日用量折叠（task-61 / §2.5，G1 的自动恢复路径）。

    · 每个 tick **最多**刷新一个账号（最陈旧且已过 TTL）—— 上游计费调用有界：
      默认 30min tick + 12h TTL -> 每账号每天约 2 次，与池大小无关。
    · 同一 tick 顺带折叠本地 usage（不联网），把当日 token/credit 推给守卫。
    · 刷新失败的账号停放 6h（§2.5），避免对着坏凭证连打。
    · **惰性启动**：只有某个账号的护栏阈值 > 0 时（apply_quota_limits 内）才
      start；阈值全 0 时线程根本不存在，测试 / CLI 场景零副作用。
    """

    def __init__(self, pool, interval_seconds=None,
                 ttl_seconds=None, log=None):
        self.pool = pool
        self.interval_seconds = max(60, int(interval_seconds
                                        or _a()._QUOTA_REFRESHER_INTERVAL))
        hours = _a().DEFAULT_CREDITS_REFRESH_HOURS if ttl_seconds is None \
            else float(ttl_seconds) / 3600.0
        self.ttl_seconds = max(0.0, float(hours) * 3600.0)
        self._log = log or (lambda *a, **k: None)
        self._parked = {}
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._state_lock = threading.Lock()
        self._thread = None

    # -- 生命周期 ---------------------------------------------------------
    def start(self):
        if self._thread and self._thread.is_alive():
            return False
        self._stop.clear()
        self._thread = threading.Thread(target=self._run,
                                        name="credits-refresher", daemon=True)
        self._thread.start()
        return True

    def stop(self, timeout=2.0):
        self._stop.set()
        self._wake.set()
        th = self._thread
        if th and th.is_alive():
            th.join(timeout=timeout)
        self._thread = None

    def wake(self):
        self._wake.set()

    def running(self):
        return bool(self._thread and self._thread.is_alive())

    # -- 单次动作 ---------------------------------------------------------
    def stalest_account(self, now=None):
        """最陈旧且已过 TTL 的可用账号；都没过期 -> None（不产生上游调用）。"""
        now = now if now is not None else time.time()
        best, best_age = None, None
        for a in _pool_accounts_snapshot(self.pool):
            if not a.enabled or not a.access_token:
                continue
            if self._parked.get(a.uid, 0.0) > now:
                continue
            cred = a.credits if isinstance(a.credits, dict) else {}
            updated = cred.get("updated_at")
            try:
                age = now - float(updated)
            except (TypeError, ValueError):
                age = float("inf")      # 从未取过余额 -> 最陈旧（优先填充）
            if age < self.ttl_seconds:
                continue
            if best_age is None or age > best_age:
                best, best_age = a, age
        return best

    def refresh_once(self, now=None):
        """刷新一个账号的余额；无可刷账号返回 None（零上游调用）。"""
        if self.ttl_seconds <= 0:
            return None                 # TTL=0 -> 关闭（§5.5 E1）
        acct = self.stalest_account(now=now)
        if acct is None:
            return None
        try:
            res = acct.fetch_credits()
        except Exception as exc:
            res = {"ok": False, "error": str(exc)}
        if isinstance(res, dict) and res.get("ok"):
            self._parked.pop(acct.uid, None)
            self._log_msg("quota refresher: %s refreshed (remain=%s)"
                          % (acct.uid[:8], (acct.credits or {}).get("remain")))
        else:
            self._parked[acct.uid] = (now if now is not None else time.time()) \
                + _a()._QUOTA_REFRESHER_PARK
            self._log_msg("quota refresher: %s failed -> parked 6h (%s)"
                          % (acct.uid[:8], (res or {}).get("error")),
                          level="WARN")
        return res

    def _log_msg(self, msg, level=None):
        """容错日志：AccountPool.log 默认是 `lambda msg: None`（只吃一个位置参数），

        直接传 level= 会 TypeError —— 那会在 daemon 线程里静默炸掉整条刷新链路
        （实测踩过：线程 Exception 后 running() 变 False）。
        """
        try:
            self._log(msg, level=level)
            return
        except TypeError:
            pass
        except Exception:
            return
        try:
            self._log(msg)
        except Exception:
            pass

    def _run(self):
        while not self._stop.is_set():
            try:
                self.refresh_once()
                if self.pool is not None:
                    self.pool.refresh_daily_usage()
            except Exception as exc:
                self._log_msg("quota refresher tick failed: %s" % exc,
                              level="WARN")
            self._wake.wait(self.interval_seconds)
            self._wake.clear()


class CreditsUsageRefresher(object):
    """使用驱动的余额刷新（issue #43）——**与额度护栏完全解耦**。

    为什么需要它：护栏刷新器（CreditsRefresher）只在某个阈值 > 0 时才启动，
    且 30min/tick + 12h TTL；阈值全 0（默认）时线程根本不存在，于是连续使用
    两三个小时后面板余额一直是旧快照，界面上也没有「最后成功查询时间」。

    语义（报告者的验收口径）：
      · mark_used(uid)：请求线程只做一次轻量打标（dict 写 + Event.set），
        **绝不**在请求路径上等余额接口；
      · 同一窗口内多次使用 -> 合并成一次查询；
      · 无待刷新 -> 不发请求（空闲不轮询）；用完之后仍会补完最后一次；
      · 失败保留旧快照与最后成功时间，退避重试（60s 起，翻倍到 15min）；
      · 手动刷新覆盖到了同一账号 -> 清 pending，避免紧接着重复查询。
    """

    def __init__(self, pool, interval_seconds=None, log=None, fetcher=None):
        self.pool = pool
        self.interval_seconds = max(30, int(interval_seconds
                                            or _a()._CREDITS_USAGE_INTERVAL))
        self._log = log or (lambda *a, **k: None)
        self._fetcher = fetcher or (lambda acc: self._default_fetch(acc))
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._state_lock = threading.Lock()
        self._thread = None

    @staticmethod
    def _default_fetch(acc):
        return acc.fetch_credits()

    # -- 生命周期 ---------------------------------------------------------
    def start(self):
        if self._thread and self._thread.is_alive():
            return False
        self._stop.clear()
        self._thread = threading.Thread(target=self._run,
                                        name="credits-usage-refresher",
                                        daemon=True)
        self._thread.start()
        return True

    def stop(self, timeout=2.0):
        self._stop.set()
        self._wake.set()
        th = self._thread
        if th and th.is_alive():
            th.join(timeout=timeout)
        self._thread = None

    def wake(self):
        self._wake.set()

    def running(self):
        return bool(self._thread and self._thread.is_alive())

    # -- 打标 / 选择 -------------------------------------------------------
    def _find(self, uid):
        for a in _pool_accounts_snapshot(self.pool):
            if a.uid == uid:
                return a
        return None

    def mark_used(self, uid, now=None):
        """请求线程调用：只打标，不联网。返回是否真的产生了待刷新。"""
        if not uid:
            return False
        a = self._find(uid)
        if a is None or not a.enabled or not a.access_token:
            return False
        with self._state_lock:
            a._credits_dirty_gen = int(getattr(a, "_credits_dirty_gen", 0) or 0) + 1
            if getattr(a, "credits_pending", False):
                return False          # 已待刷新：本窗口内多次使用合并成一次（代数已推进，避免在途刷新结束后误清）
            a.credits_pending = True
            a.credits_refresh_state = "pending"
        self._wake.set()
        return True

    def mark_manual(self, uid, at=None):
        """手动查询成功后调用：清掉 pending 与失败计数（避免立刻重复查）。"""
        a = self._find(uid)
        if a is None:
            return False
        with self._state_lock:
            a.credits_pending = False
            a.credits_refresh_state = "idle"
            a.credits_refresh_error = ""
            a.credits_refresh_failures = 0
            a.credits_refresh_next = 0.0
        return True

    def due_accounts(self, now=None):
        """本 tick 该刷新的账号（到期 + 启用 + 有凭证）。"""
        now = time.time() if now is None else now
        out = []
        for a in _pool_accounts_snapshot(self.pool):
            with self._state_lock:
                pending = bool(getattr(a, "credits_pending", False))
                next_at = float(getattr(a, "credits_refresh_next", 0) or 0)
            if not pending:
                continue
            if not a.enabled or not a.access_token:
                continue
            if next_at > now:
                continue
            out.append(a)
            if len(out) >= _a()._CREDITS_USAGE_MAX_PER_TICK:
                break
        return out

    def tick_once(self, now=None):
        """刷新一批待处理账号；返回 {"refreshed": n, "failed": n}。"""
        now = time.time() if now is None else now
        stats = {"refreshed": 0, "failed": 0}
        for a in self.due_accounts(now):
            with self._state_lock:
                gen_before = int(getattr(a, "_credits_dirty_gen", 0) or 0)
                a.credits_refresh_state = "refreshing"
            try:
                res = self._fetcher(a)
            except Exception as exc:
                res = {"ok": False, "error": str(exc)}
            ok = bool(isinstance(res, dict) and res.get("ok"))
            if ok:
                need_wake = False
                with self._state_lock:
                    a.credits_refresh_error = ""
                    a.credits_refresh_failures = 0
                    a.credits_refresh_next = 0.0
                    if int(getattr(a, "_credits_dirty_gen", 0) or 0) == gen_before:
                        a.credits_pending = False
                        a.credits_refresh_state = "idle"
                    else:
                        a.credits_pending = True
                        a.credits_refresh_state = "pending"
                        need_wake = True
                if need_wake:
                    self._wake.set()
                stats["refreshed"] += 1
            else:
                with self._state_lock:
                    failures = int(getattr(a, "credits_refresh_failures", 0) or 0) + 1
                    a.credits_refresh_failures = failures
                    a.credits_refresh_state = "failed"
                    err = ""
                    if isinstance(res, dict):
                        err = str(res.get("error") or "")
                    a.credits_refresh_error = err[:200]
                    delay = min(_a()._CREDITS_USAGE_BACKOFF_MAX,
                                _a()._CREDITS_USAGE_BACKOFF_BASE * (2 ** (failures - 1)))
                    a.credits_refresh_next = time.time() + delay
                stats["failed"] += 1
                self._log("credits refresh failed for %s (try %d): %s - retry in %ds"
                          % (a.uid[:8], failures, err[:120], delay))
        return stats

    def _run(self):
        while not self._stop.is_set():
            try:
                self.tick_once()
            except Exception as exc:
                self._log("credits usage refresher tick failed: %s" % exc)
            self._wake.wait(self.interval_seconds)
            self._wake.clear()
