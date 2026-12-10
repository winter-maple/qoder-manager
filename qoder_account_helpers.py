"""qoder_account_helpers.py —— Qoder 账号纯辅助工具、配额/签到计算与 OAuth 认证混入

从 qoder_accounts.py 拆出，保持纯 Python 标准库与零行为变更：
  - 额度来源探测缓存与多区域配额响应归一化（normalize_quota_payload）
  - 主机名规整、活动/签到周期判定、退避数学、当日 usage.jsonl 折叠
  - 区域/VPC 端点候选解析、UID 保留名校验、Token/PKCE 辅助
  - AccountAuthMixin（出站头、桌面端机器头、OAuth/PAT token 刷新）
"""

import base64
import collections
import datetime
import hashlib
import json
import os
import re
import sys
import tempfile
import threading
import time
import urllib.error


def _acc():
    mod = sys.modules.get("qoder_accounts")
    if mod is None:
        import qoder_accounts as mod
    return mod


# ---------------------------------------------------------------------------
# 用量/积分：跨区域自动探测缓存与归一化（issue #141）
# ---------------------------------------------------------------------------
def credits_source_path(accounts_dir):
    return os.path.join(accounts_dir, _acc().CREDITS_SOURCE_FILE)


def load_credits_sources(accounts_dir):
    a = _acc()
    try:
        with open(a.credits_source_path(accounts_dir), encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_credits_source(accounts_dir, realm, host, path, fields=None):
    a = _acc()
    with a._CREDITS_SOURCE_LOCK:
        data = a.load_credits_sources(accounts_dir)
        data[str(realm or "cn")] = {"host": host, "path": path,
                                    "fields": list(fields or []),
                                    "at": time.time()}
        tmp = None
        try:
            os.makedirs(accounts_dir, exist_ok=True)
            fd, tmp = tempfile.mkstemp(prefix=".credits-src-", suffix=".tmp",
                                       dir=accounts_dir)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(data, fh, ensure_ascii=False, indent=2)
            os.replace(tmp, a.credits_source_path(accounts_dir))
            tmp = None
        except Exception:
            pass
        finally:
            if tmp:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
        return data.get(str(realm or "cn"))


def _num_or_none(value):
    try:
        if value is None or isinstance(value, bool):
            return None
        return float(value)
    except (TypeError, ValueError):
        return None


def _bucket_from(src, kind, name):
    """把上游任意额度对象归一成 {name, kind, remain, used, size, expires_at}。"""
    if isinstance(src, (int, float)) and not isinstance(src, bool):
        return {"name": name, "kind": kind, "remain": int(src),
                "used": 0, "size": int(src)}
    if not isinstance(src, dict):
        return None
    remain = _num_or_none(src.get("remaining"))
    if remain is None:
        remain = _num_or_none(src.get("remain"))
    if remain is None:
        remain = _num_or_none(src.get("balance"))
    used = _num_or_none(src.get("used"))
    # 共享池 cap 是成员使用上限（-1 表示不限量），优先于 total。
    size = _num_or_none(src.get("cap")) if kind == "shared" else None
    if size is None:
        size = _num_or_none(src.get("total"))
    if size is None:
        size = _num_or_none(src.get("cap"))
    if size is None:
        size = _num_or_none(src.get("size"))
    if size is None and remain is not None and used is not None:
        size = remain + used
    if remain is None and size is not None and used is not None:
        remain = max(0.0, size - used)
    if remain is None and size is None:
        return None
    # 上游把展示名放在 displayLabels[].valueI18n（zh-CN / en-US），优先用它；
    # 这样「SOTA 专属积分」这类活动包能显示成人话，而不是容器名。
    label = ""
    for dl in (src.get("displayLabels") or []):
        if not isinstance(dl, dict):
            continue
        if str(dl.get("dimension") or "") != "title":
            continue
        i18n = dl.get("valueI18n") if isinstance(dl.get("valueI18n"), dict) else {}
        label = str(i18n.get("zh-CN") or i18n.get("en-US")
                      or dl.get("value") or "").strip()
        if label:
            break
    if not label:
        label = str(src.get("name") or "").strip()
    out = {"name": (label or name), "kind": kind,
           "remain": int(remain or 0), "used": int(used or 0),
           "size": int(size or 0)}
    if src.get("available") is not None:
        out["available"] = _truthy(src.get("available"))
    if kind == "shared" and out["size"] < 0:
        out["unlimited"] = True
    for key in ("expiresAt", "expireAt", "expires_at", "expiredAt",
                "validUntil", "dueAt"):
        if src.get(key) is not None:
            out["expires_at"] = normalize_epoch(src[key])
            break
    for key in ("daysLeft", "days_left"):
        if src.get(key) is not None:
            out["days_left"] = src[key]
            break
    if src.get("noExpiry") is not None:
        out["no_expiry"] = bool(src.get("noExpiry"))
    for key in ("models", "applicableModels", "applicable_models",
                "exclusiveModels", "exclusive_models", "modelScopes"):
        mval = src.get(key)
        if isinstance(mval, (list, tuple)):
            cleaned_models = [str(m).strip() for m in mval if isinstance(m, str) and m.strip()]
            if cleaned_models:
                out["models"] = cleaned_models
                break
    return out


_QUOTA_BUCKETS = (
    # (字段名匹配, kind, 展示名) —— 顺序即优先级
    (("userquota", "planquota", "subscriptionquota", "basequota", "plan"),
     "plan", "套餐内 Credits"),
    (("sota", "sotacredits", "sotaquota", "sotaspecial"),
     "sota", "SOTA 专属积分"),
    (("addonquota", "resourcepackage", "resourcepackages", "addon",
      "package", "packages", "bonus"),
     "pack", "资源包"),
    # issue: INTL 实测 —— SOTA 专属积分在 dedicatedResourcePackages 里（数组），
    # 名字在 displayLabels[].valueI18n（zh-CN: "SOTA 专属积分"）。
    (("dedicatedresourcepackages", "dedicatedresourcepackage",
      "exclusivepackages", "sotapackages"),
     "sota", "专属积分包"),
    (("orgresourcepackage", "sharedquota", "teamquota", "poolquota",
      "sharedcredits"),
     "shared", "共享额度池"),
)


def normalize_quota_payload(payload, realm=""):
    """把任意区域的额度响应归一成「构成」列表（issue #141）。

    策略：广度优先遍历 JSON，命中字段名（见 _QUOTA_BUCKETS）的 dict/数字就归一成
    一个 bucket；同一 kind 的多个对象都保留（资源包可能有多份，各有有效期）。
    返回 {"composition": [...], "remain": N, "used": N, "size": N, "fields": [...]}；
    一个能识别的都没有时返回 None（调用方据此判「这个端点不适用」）。
    """
    if not isinstance(payload, (dict, list)):
        return None
    found = []
    seen = set()
    queue = [("", payload)]
    while queue:
        prefix, node = queue.pop(0)
        if isinstance(node, dict):
            for key, val in node.items():
                low = str(key).lower()
                kind = name = None
                for keys, k, label in _QUOTA_BUCKETS:
                    if low in keys:
                        kind, name = k, label
                        break
                if kind and isinstance(val, (dict, list, int, float)) \
                        and not isinstance(val, bool):
                    items = val if isinstance(val, list) else [val]
                    for idx, item in enumerate(items):
                        bucket = _bucket_from(item, kind, name)
                        if bucket:
                            if len(items) > 1 and bucket["name"] == name:
                                bucket["name"] = "%s #%d" % (name, idx + 1)
                            sig = (bucket["kind"], bucket.get("size"),
                                   bucket.get("remain"), bucket.get("expires_at"))
                            if sig not in seen:
                                seen.add(sig)
                                found.append(bucket)
                if isinstance(val, (dict, list)):
                    queue.append((prefix + "/" + low, val))
        elif isinstance(node, list):
            for item in node:
                if isinstance(item, (dict, list)):
                    queue.append((prefix, item))
    if not found:
        return None
    # 顶层用量百分比 / 到期时间（兼容 /sash/api/v2/me/usage 的 qoderUsage 包装层）
    top = payload if isinstance(payload, dict) else {}
    if isinstance(top.get("qoderUsage"), dict):
        top = top["qoderUsage"]
    out = {
        "composition": found,
        "remain": sum(b["remain"] for b in found
                       if b["kind"] != "shared" and b.get("available", True)),
        "used": sum(b["used"] for b in found
                     if b["kind"] != "shared" and b.get("available", True)),
        "size": sum(b["size"] for b in found
                     if b["kind"] != "shared" and b.get("available", True)),
        "fields": sorted({b["kind"] for b in found}),
    }
    for key in ("expiresAt", "expireAt", "expires_at"):
        if top.get(key) is not None:
            out["expires_at"] = normalize_epoch(top[key])
            break
    if top.get("totalUsagePercentage") is not None:
        out["usage_pct"] = top.get("totalUsagePercentage")
    if top.get("isQuotaExceeded") is not None:
        out["exceeded"] = bool(top.get("isQuotaExceeded"))
    return out


# ---------------------------------------------------------------------------
# 主机名规整与桌面端版本
# ---------------------------------------------------------------------------
_HEADER_SAFE_RE = re.compile(r"[\x21-\x7e](?:[\x20-\x7e]*[\x21-\x7e])?")
_HOSTNAME_MAX_LEN = 96
_HOSTNAME_HASH_LEN = 8


def _hostname_hash(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:_HOSTNAME_HASH_LEN]


def _cap_hostname(text):
    if len(text) <= _HOSTNAME_MAX_LEN:
        return text
    head = re.sub(r"[-\s]+$", "", text[:_HOSTNAME_MAX_LEN - _HOSTNAME_HASH_LEN - 1])
    return "%s-%s" % (head or "unknown", _hostname_hash(text))


def _header_safe_hostname(raw):
    """把主机名规整成可放进请求头的值；空主机名返回空串（此时不发该头）。"""
    name = (raw or "").strip()
    if not name:
        return ""
    if _HEADER_SAFE_RE.fullmatch(name):
        return _cap_hostname(name)
    try:
        ascii_name = name.encode("idna").decode("ascii")
    except UnicodeError:
        ascii_name = ""
    if ascii_name and _HEADER_SAFE_RE.fullmatch(ascii_name):
        return _cap_hostname(ascii_name)
    slug = re.sub(r"-{2,}", "-", re.sub(r"[^\x21-\x7e]+", "-", name)).strip("-")
    return _cap_hostname("%s-%s" % (slug or "unknown", _hostname_hash(name)))


def desktop_version():
    """桌面端版本号（Cosy-Version）；客户端更新后可用环境变量覆盖，
    或直接跑 `python _refresh_catalog.py` 时按已安装客户端自动对齐。"""
    default_ver = _acc().DESKTOP_CLIENT_VERSION
    return (os.environ.get("QD_DESKTOP_VERSION") or default_ver).strip() or default_ver


# ---------------------------------------------------------------------------
# 活动 / 签到 / 会话判定 / 端点路由 / 退避 / 当日用量折叠
# ---------------------------------------------------------------------------
def _campaign_list_needs_retry(st, only_kinds=None):
    """活动列表要不要重试（issue #130）。

    只在「查询成功但**没有可领项**」时重试：空列表、showCampaign=false、
    或列表里没有任何 claim_status=CLAIMABLE 且属于 only_kinds 的活动。
    查询本身失败不在这里重试（上层有自己的错误路径）。
    """
    if not isinstance(st, dict) or not st.get("ok"):
        return False
    items = st.get("campaigns") or []
    if not items:
        return True
    if st.get("show_campaign") is False and not st.get("claimable"):
        return True
    for c in items:
        if not isinstance(c, dict):
            continue
        if str(c.get("claim_status") or "").upper() != "CLAIMABLE":
            continue
        if only_kinds is not None:
            kind = str((c.get("benefit") or {}).get("kind") or "").upper()
            if kind not in only_kinds:
                continue
        return False
    return True


def campaign_label(c):
    """活动显示名：官方中文标题（placements content.zh.title）优先，其次 key。"""
    c = c or {}
    return str(c.get("title_zh") or "").strip() or \
        str(c.get("campaign_key") or c.get("campaign_id") or "")


def campaign_needs_achievement(c):
    """Only infer a prerequisite from explicit upstream evidence."""
    reason = str(c.get("unavailable_reason") or "").upper()
    status = str(c.get("claim_status") or "").upper()
    if status in ("CLAIMED", "CLAIMABLE"):
        return False
    if reason:
        return reason == "ACHIEVEMENT_NOT_COMPLETED"
    return (status == "ACHIEVEMENT_NOT_COMPLETED"
            or (bool(str(c.get("required_achievement_key") or "").strip())
                and c.get("achievement_completed") is False))


def session_dead(msg):
    s = str(msg or "")
    return any(m in s for m in _acc().SESSION_DEAD_MARKERS)


def openapi_missing(realm, path):
    """该 (区域, 路径) 是否已被判定为 404（TTL 6h）。"""
    a = _acc()
    key = (str(realm or "cn"), str(path or ""))
    now = time.time()
    with a._OPENAPI_404_LOCK:
        ts = a._OPENAPI_404.get(key) or 0
        if ts and (now - ts) < a._OPENAPI_404_TTL:
            return True
        if ts:
            a._OPENAPI_404.pop(key, None)
        return False


def mark_openapi_missing(realm, path):
    a = _acc()
    key = (str(realm or "cn"), str(path or ""))
    now = time.time()
    with a._OPENAPI_404_LOCK:
        if len(a._OPENAPI_404) >= a._OPENAPI_404_MAX:
            expired = [k for k, t in a._OPENAPI_404.items() if (now - t) >= a._OPENAPI_404_TTL]
            for k in expired:
                a._OPENAPI_404.pop(k, None)
            if len(a._OPENAPI_404) >= a._OPENAPI_404_MAX:
                oldest = min(a._OPENAPI_404, key=a._OPENAPI_404.get)
                a._OPENAPI_404.pop(oldest, None)
        a._OPENAPI_404[key] = now


def _machine_minimal_disabled():
    raw = str(os.environ.get("QD_INTL_MACHINE_FALLBACK") or "").strip().lower()
    return raw in ("0", "off", "false", "no", "disable", "disabled")


def openapi_candidates(realm, cfg=None):
    """该区域 openapi 基址候选（issue: 国际版签不到到）。

    官方把业务端点都挂在 openapi 基址上；国际版历史上是 openapi.qoder.sh，
    但该域名在部分网络/时期不可达，表现为「活动列表拿不到 -> 签到无效」。
    这里给出候选顺序，调用方**只在连接失败或 404 时**换下一个，业务错误不重试。
    """
    a = _acc()
    cfg = cfg if cfg is not None else a.get_realm_config(realm)
    r = str(realm or "cn")
    # 专属实例配置优先于遗留的 OPENAPI 覆盖；不得将企业凭据先送往公网。
    if cfg.get("vpc_instance"):
        return [str(cfg["openapi"]).rstrip("/")]
    out = []
    env = str(os.environ.get("QD_%s_OPENAPI" % r.upper()) or "").strip()
    if env:
        out.append(env.rstrip("/"))
    base = str(cfg.get("openapi") or "").rstrip("/")
    if base:
        out.append(base)
    domain = str(cfg.get("domain") or "").strip()
    # 国际版活动平台另有一个可用入口 center.qoder.sh（0.4.3 客户端仍引用；实测
    # intl=200 / cn=401），放在官网域名之前作为回退。
    _extra = ("https://center.qoder.sh",) if r == "intl" else ()
    for host in _extra + ((("https://openapi." + domain) if domain else ""),
                          str(cfg.get("website") or "").rstrip("/")):
        if host and host not in out:
            out.append(host)
    return out


def get_realm_config(realm):
    configs = _acc().REALM_CONFIGS
    return configs.get(realm) or configs["cn"]


def normalize_vpc_override(value):
    """None inherits the deployment default; empty string explicitly uses public CN."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("VPC endpoint must be a string or null")
    parsed = _acc().parse_vpc_endpoint(value)
    return parsed["instance"] if parsed else ""


def realm_config_for(realm, vpc=None):
    a = _acc()
    override = a.normalize_vpc_override(vpc)
    if realm != "cn":
        if override:
            raise ValueError("VPC is only available for CN accounts")
        return dict(a.get_realm_config(realm))
    if override is None:
        if a.VPC_CONFIG_ERROR:
            raise ValueError(a.VPC_CONFIG_ERROR)
        return dict(a.get_realm_config("cn"))
    cfg = dict(a.get_realm_config("cn"))
    parsed = a.parse_vpc_endpoint(override)
    cfg.update({"openapi": "https://openapi.qoder.com.cn",
                "gateway": "https://gateway.qoder.com.cn",
                "website": "https://qoder.com.cn", "domain": "qoder.com.cn",
                "vpc_instance": "", "gateway_fallbacks": ()})
    if parsed:
        cfg.update({key: parsed[key] for key in ("openapi", "gateway", "website", "domain")})
        cfg["vpc_instance"] = parsed["instance"]
    return cfg


def account_realm_config(account):
    # Legacy integrations may pass a minimal account stub without the method.
    method = getattr(account, "realm_config", None)
    return method() if callable(method) else _acc().get_realm_config(account.realm)


def gateway_candidates(realm, cfg=None):
    """该区域的推理主机候选列表（官方客户端同款：主选 + 故障切换域名）。

    签名只覆盖 path，因此同一请求换主机后签名依旧有效。
    """
    a = _acc()
    cfg = cfg if cfg is not None else a.get_realm_config(realm)
    out = [cfg["gateway"]]
    # 企业 VPC 只有实例专属推理域，公网 api1/api2/api3 不能作为故障回退。
    if cfg.get("vpc_instance"):
        return out
    for host in cfg.get("gateway_fallbacks") or ():
        if host and host not in out:
            out.append(host)
    return out


def cli_auth_dirs(realm, vpc=None):
    """官方 CLI 的凭据目录：公网 ``.auth`` +（VPC 模式）实例专属 ``.auth``。

    企业 VPC 账号可能由官方 CLI 登录在 ``~/.qoder-cn/.auth``，也可能按
    实例隔离在 ``~/.qoder-cn/.vpc/<instance>/.auth``；扫描两者，导入时
    的 realm 仍是 cn。
    """
    cfg = _acc().realm_config_for(realm, vpc)
    root = os.path.join(os.path.expanduser("~"), cfg["home_dir"])
    out = []
    instance = str(cfg.get("vpc_instance") or "")
    if instance:
        out.append(os.path.join(root, ".vpc", instance, ".auth"))
    out.append(os.path.join(root, ".auth"))
    return out


def detect_realm_from_domain(domain):
    d = str(domain or "").lower()
    if "qoder.sh" in d or (d.endswith("qoder.com") and "qoder.com.cn" not in d) \
            or "qoder.com/" in d:
        return "intl"
    return "cn"


def normalize_epoch(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0
    if number > 1e11:      # 毫秒
        number /= 1000.0
    return int(number)


def shared_unlimited(credits):
    """共享池是否是「不设上限」（cap=-1，issue #67）。"""
    if not isinstance(credits, dict):
        return False
    shared = credits.get("shared")
    return bool(isinstance(shared, dict) and shared.get("unlimited"))


def effective_remain(credits):
    """有效余额 = 套餐 remain + 可用的共享池 remain（issue #39）。

    团队账号「套餐已用满（remain=0）+ 共享池仍有余额」时，只看 remain 会把
    可用账号误判成余额耗尽（护栏停号、402 不解除、汇总显示 0）——所以额度
    判定与展示一律走本函数。快照里没有 remain_effective 的（旧数据 / 非 dict）
    回退 remain，与本字段引入前的行为完全一致。
    """
    if not isinstance(credits, dict):
        return None
    value = credits.get("remain_effective")
    return credits.get("remain") if value is None else value


def _truthy(value, default=False):
    """上游布尔字段的防御性解读：字符串 "false" / "0" / "no" 也算假。

    `bool("false")` 是 True——共享池的 available 若从 JSON 布尔漂移成字符串，
    就会把「不可用」当成「可用」，凭空多算额度（issue #39 的字段形态）。
    value 为 None（显式 null）时取 default：**缺键语义必须由调用方决定**，
    因为「没这个字段」和「字段是 null」在额度语义上并不等价。
    """
    if value is None:
        return default
    if isinstance(value, str):
        return value.strip().lower() not in (
            "", "0", "false", "no", "off", "none", "null")
    return bool(value)


CHECKIN_WINDOW_HOUR_UTC8 = 10
_UTC8 = datetime.timezone(datetime.timedelta(hours=8))
DAILY_CAMPAIGN_MAX_SPAN_SECS = 36 * 3600


def next_checkin_window(now=None):
    """下一个「每日 10:00（UTC+8）」窗口 → (epoch 秒:int, 人类可读:str)。

    边界（与 issue #20 的口径一致）：
      · 今天 10:00 **之前**（now < 当日 10:00）→ 今天 10:00；
      · 到达/晚于 10:00（含刚领取成功的情形）→ 明天 10:00。
      取「到达即算下一轮」是为了不返回一个已经到点的时刻。
    note 形如 "10-05 10:00（UTC+8）"，始终以 UTC+8 呈现；两个返回值同源，
    调用方只需调一次即可拿到成对的字段，避免两处各算一遍导致不一致。
    """
    ts = time.time() if now is None else float(now)
    now8 = datetime.datetime.fromtimestamp(ts, _UTC8)
    boundary = now8.replace(hour=CHECKIN_WINDOW_HOUR_UTC8, minute=0,
                            second=0, microsecond=0)
    if now8 >= boundary:
        boundary += datetime.timedelta(days=1)
    return int(boundary.timestamp()), boundary.strftime("%m-%d %H:%M") + "（UTC+8）"


def checkin_cycle_bounds(now=None):
    """当前「每日 10:00（UTC+8）」签到周期 → (start_epoch:int, end_epoch:int, cycle_date:str)。

    官方「每天领 100 Credits」每轮为 [当日 10:00, 次日 10:00)（UTC+8）：
      · 00:00–09:59（UTC+8）属于昨日 10:00 开启的周期，cycle_date 为昨日日期；
      · 10:00–23:59（UTC+8）属于今日 10:00 开启的新周期，cycle_date 为今日日期。
    """
    ts = time.time() if now is None else float(now)
    now8 = datetime.datetime.fromtimestamp(ts, _UTC8)
    start = now8.replace(hour=CHECKIN_WINDOW_HOUR_UTC8, minute=0,
                         second=0, microsecond=0)
    if now8 < start:
        start -= datetime.timedelta(days=1)
    end = start + datetime.timedelta(days=1)
    return int(start.timestamp()), int(end.timestamp()), start.strftime("%Y-%m-%d")


def parse_checkin_epoch(value):
    """把 lastCheckin（"YYYY-MM-DD HH:MM:SS" / ISO / epoch）解析为 epoch 秒。"""
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        v = float(value)
        return v / 1000.0 if v > 1e12 else (v if v > 0 else None)
    s = str(value).strip()
    if not s:
        return None
    try:
        v = float(s)
        return v / 1000.0 if v > 1e12 else (v if v > 0 else None)
    except ValueError:
        pass
    try:
        dt = datetime.datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            return time.mktime(dt.timetuple())
        return dt.timestamp()
    except Exception:
        pass
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d"):
        try:
            return time.mktime(time.strptime(s[:19], fmt))
        except Exception:
            continue
    return None


def in_current_checkin_cycle(ts_or_str, now=None):
    """判断给定时间是否落在当前 10:00（UTC+8）签到周期内。"""
    if ts_or_str is None or ts_or_str == "":
        return False
    if isinstance(ts_or_str, str):
        s = ts_or_str.strip()
        if len(s) == 10 and s[4:5] == "-" and s[7:8] == "-":
            return s == checkin_cycle_bounds(now=now)[2]
    ep = parse_checkin_epoch(ts_or_str)
    if ep is None:
        return False
    start, end, _ = checkin_cycle_bounds(now=now)
    return start <= ep < end


def is_daily_campaign(c):
    """判断活动是否为每日周期活动（跨度 > 36 小时的多日一次性活动如限时会员福利不算每日签到）。"""
    if not isinstance(c, dict):
        return True
    try:
        start = float(c.get("start_at") or 0)
        end = float(c.get("end_at") or 0)
    except (TypeError, ValueError):
        return True
    if start > 0 and end > start and (end - start) > DAILY_CAMPAIGN_MAX_SPAN_SECS:
        return False
    return True


def _exponential_backoff(count, base, cap, offset):
    """base * 2 ** (count - offset)，封顶 cap、最多放大 20 步（wb:391 同式）。"""
    step = max(0, int(count) - int(offset))
    return min(float(base) * (2 ** min(step, 20)), float(cap))


def soft_backoff(streak):
    """连续 streak 次软限流对应的退避秒数。"""
    a = _acc()
    return _exponential_backoff(streak, a.SOFT_RATE_BASE, a.SOFT_RATE_MAX, 1)


def breaker_backoff(fails):
    """连续 fails 次硬失败对应的熔断窗口秒数。"""
    a = _acc()
    return _exponential_backoff(fails, a.BREAKER_COOLDOWN, a.BREAKER_COOLDOWN_MAX,
                                a.BREAKER_THRESHOLD)


def degrade_backoff(fails):
    """连续 fails 次未知失败对应的降权窗口秒数。"""
    a = _acc()
    return _exponential_backoff(fails, a.DEGRADE_COOLDOWN, a.DEGRADE_COOLDOWN_MAX,
                                a.DEGRADE_THRESHOLD)


def _scope_limit_value(scope, realm):
    """三级作用域取值：realm override > global > 0（与 qoder_settings.limit_value 同语义）。

    也接受扁平数值，便于调用方直接给标量。非法/负数一律归 0（= 关闭该护栏）。
    """
    val = scope
    if isinstance(scope, dict):
        val = scope.get(realm)
        if val is None:
            val = scope.get("global")
    if val is None:
        return 0
    try:
        return max(0, int(val))
    except (TypeError, ValueError):
        return 0


def usage_log_path():
    """usage.jsonl 的路径。

    优先级：USAGE_LOG_OVERRIDE（显式注入，测试/CLI）> QD_PROXY_USAGE_DIR
    > 本文件目录下的 usage/（与 qoder_proxy 的默认值一致）。
    """
    a = _acc()
    if a.USAGE_LOG_OVERRIDE:
        return str(a.USAGE_LOG_OVERRIDE)
    import qoder_logpaths
    d = qoder_logpaths.resolve_usage_dir(os.path.dirname(os.path.abspath(a.__file__)))
    return os.path.join(d, "usage.jsonl")


def _canonical_usage_model_key(model, realm=None):
    """Normalize model names/aliases/case/provider-prefix to a stable daily-quota key."""
    raw = str(model or "").strip()
    if not raw:
        return ""
    try:
        import qoder_catalog as _qc
        resolved = _qc.resolve_upstream_key(raw, realm=realm)
        if resolved and str(resolved).strip():
            raw = str(resolved).strip()
    except Exception:
        pass
    if "/" in raw:
        tail = raw.rsplit("/", 1)[-1].strip()
        if tail:
            raw = tail
    return raw.lower()


def fold_daily_usage(log_path=None, day=None, max_lines=200000):
    """折叠「当日、按 uid」的 token / credit（只读本地 usage.jsonl，**不联网**）。

    返回 {"day", "tokens"{uid:int}, "credits"{uid:float},
          "model_tokens"{uid:{model:int}}, "rows", "skipped"}。
    · 跨日自动归零：只统计 iso 日期 == day 的行（新的一天 -> 新桶）。
    · 文件缺失/不可读 -> 空桶（不是 None）；调用方据此把「有账号但今日无记录」
      折叠为 0（D4：默认 0 而不是 None，避免当天没流量的号永远 fail-open）。
    · max_lines 只保留文件末尾 N 行（大日志保护）。
    """
    a = _acc()
    day = day or time.strftime("%Y-%m-%d")
    out = {"day": day, "tokens": {}, "credits": {}, "model_tokens": {},
           "rows": 0, "skipped": 0}
    path = log_path or a.usage_log_path()
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            keep = int(max_lines) if max_lines and int(max_lines) > 0 else None
            tail = collections.deque(fh, maxlen=keep)
    except Exception:
        return out
    for line in tail:
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except Exception:
            out["skipped"] += 1
            continue
        if not isinstance(row, dict) or row.get("error"):
            continue
        if str(row.get("iso") or "")[:10] != day:
            continue
        uid = str(row.get("account") or "")
        try:
            tokens = int(row.get("total_tokens") or 0)
        except (TypeError, ValueError):
            tokens = 0
        try:
            credit = float(row.get("credit") or 0)
        except (TypeError, ValueError):
            credit = 0.0
        out["rows"] += 1
        if not uid:
            continue
        out["tokens"][uid] = out["tokens"].get(uid, 0) + tokens
        out["credits"][uid] = round(out["credits"].get(uid, 0.0) + credit, 6)
        raw_model = str(row.get("upstream_model_key") or row.get("model") or "")
        model = a._canonical_usage_model_key(raw_model, realm=row.get("realm") or None)
        if model:
            per = out["model_tokens"].setdefault(uid, {})
            per[model] = per.get(model, 0) + tokens
    return out


def is_reserved_account_uid(uid):
    """该 uid 会不会撞上 accounts/ 里的系统文件或 Windows 保留设备名（issue #131-4）。"""
    low = str(uid or "").strip().lower()
    if not low:
        return False
    if low in _acc().RESERVED_ACCOUNT_UIDS:
        return True
    # 前缀撞车也要挡：models-cache-cn / usage-2026 之类同样是系统命名空间
    return any(low.startswith(prefix + "-") for prefix in (
        "models-cache", "max-output-limits", "usage"))


# ---------------------------------------------------------------------------
# Token / PKCE / 人类可读时间辅助
# ---------------------------------------------------------------------------
def token_family(acc):
    """返回账号当前的凭证族：device(OAuth) / job(PAT交换) / pat。"""
    rt = acc.refresh_token or ""
    if rt.startswith("drt-"):
        return "device"
    if rt.startswith("jrt-"):
        return "job"
    if (acc.access_token or "").startswith("pt-"):
        return "pat"
    return "unknown"


def _parse_rfc3339_epoch(raw):
    """解析 RFC3339 时间戳为 UTC epoch 秒（无时区后缀默认按 UTC 解析）。"""
    s = str(raw or "").strip()
    if not s:
        return 0
    try:
        iso = (s[:-1] + "+00:00") if s.endswith(("Z", "z")) else s
        dt = datetime.datetime.fromisoformat(iso)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return int(dt.timestamp())
    except Exception:
        pass
    try:
        dt = datetime.datetime.strptime(s[:19], "%Y-%m-%dT%H:%M:%S")
        dt = dt.replace(tzinfo=datetime.timezone.utc)
        return int(dt.timestamp())
    except Exception:
        return 0


def _device_expiry(data):
    """deviceToken 响应的过期时间：expires_in(ms) / expires_at(RFC3339)，默认 30 天。"""
    if data.get("expires_in"):
        return int(time.time() + int(data["expires_in"]) / 1000)
    if data.get("expires_at"):
        parsed = _parse_rfc3339_epoch(data["expires_at"])
        if parsed > 0:
            return parsed
    return int(time.time()) + 30 * 86400


def _human_delta(seconds):
    if seconds is None:
        return None
    if seconds <= 0:
        return "expired"
    days = seconds / 86400.0
    if days >= 1:
        return "%.0f days" % days
    hours = seconds / 3600.0
    if hours >= 1:
        return "%.1f hours" % hours
    return "%d min" % int(seconds / 60)


def _make_pkce():
    """RFC 7636 S256: (verifier, challenge)。"""
    alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~"
    raw = os.urandom(64)
    verifier = "".join(alphabet[b % len(alphabet)] for b in raw)
    challenge = hashlib.sha256(verifier.encode("ascii")).digest()
    return verifier, base64.urlsafe_b64encode(challenge).decode("ascii").rstrip("=")


# ---------------------------------------------------------------------------
# AccountAuthMixin：出站头、桌面端机器头与 OAuth/PAT token 刷新
# ---------------------------------------------------------------------------
class AccountAuthMixin(object):
    def headers(self, purpose="openapi", url=None):
        a = _acc()
        cfg = self.realm_config()
        h = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/plain, */*",
            # UA 必须与所属区域的官方客户端一致。此前这里用全局 CLIENT_UA
            # （Go 语言 HTTP 客户端的默认值 "Go-http-client/2.0"），而 Qoder
            # 官方客户端是 Electron/Node 应用，绝不可能发出这个 UA —— 等于在
            # 每个 openapi 请求上自报「我是脚本」。REALM_CONFIGS 里本来就有
            # 按区域的官方 UA（CN: QoderWork/…，INTL: Qoder/…），直接用。
            "User-Agent": cfg.get("ua") or a.CLIENT_UA,
            "Authorization": "Bearer " + self.access_token,
            "X-Request-ID": a.generate_request_id(self.uid),
            "X-Machine-ID": a.derive_id(self.uid, "machine"),
            "X-Session-ID": a.derive_id(self.uid, "session"),
            "Origin": cfg["website"],
            "Referer": cfg["website"] + "/",
        }
        # 对齐 qodercli 1.1.106：面向国际版 *.qoder.sh 的 OpenAPI 调用附带 X-Qoder-Region
        # （CN 及企业 VPC 域名不会生成该头）。
        region = a.resolve_qoder_region(url or cfg.get("openapi") or "")
        if region:
            h["X-Qoder-Region"] = region
        return h

    def desktop_headers(self, minimal=False):
        """桌面端同款出站头（活动平台 /sash/... 必需）。

        对齐官方桌面端 0.4.8 主进程调用 `/sash/api/v1/me/campaigns` 的完整头集合
        （createRequestHeaders + createAuthorizedHeaders），不多不少：
          Accept: application/json
          User-Agent: Qoder
          Authorization: Bearer <token>
          Cosy-ClientType: 10（桌面端；CLI 是 5、QoderWork 是 6）
          Cosy-Version: <桌面端版本>
          Cosy-MachineOS / MachineHostname（本机主机名）/ MachineId /
          MachineToken / MachineType / MachineCode
        没有 Content-Type / X-Request-ID / X-Machine-ID / Origin / Referer；
        带请求体的调用（claim）由调用方自行补 Content-Type。

        两层坑（都已踩过）：
          1. 缺 UA / cosy-clienttype / cosy-version → 服务端不报错但返回
             **空活动列表**（实测这三个是展示活动所必需）。
          2. 机器头「半套」问题（issue #10，Linux/Docker 实测）：服务端把
             **全套派生** cosy-machine* 六头判定为非官方客户端，把 CLAIMABLE 的
             「每日领取 100 Credits」**整条过滤**，列表只剩 VIEW_DETAILS 类；
             已领取账号不受影响（所以首次领取时最易误判为"本来就没活动"）。
             逐头隔离实测：六头任一个**单独**出现 → 活动可见；六头全发 →
             被过滤；去掉 machinetoken 或 machineid → 可见。
        因此本函数的策略（issue #10 修复）：
          - 原生桥给出真身份（machineToken 非空）→ 发全套六头，保持官方
            客户端同款行为（真头是否额外解锁设备定向活动未验证，维持现状）；
          - derived 分支（无原生桥，如 Linux/Docker）→ **一律不发** cosy-machine*
            六头，只发 UA / cosy-clienttype / cosy-version。
        machine_identity_source 依旧如实记录（看板与诊断在用）。
        """
        a = _acc()
        h = {
            "Accept": "application/json",
            "User-Agent": "Qoder",
            "Authorization": "Bearer " + self.access_token,
            "cosy-clienttype": a.DESKTOP_CLIENT_TYPE,
            "cosy-version": a.desktop_version(),
        }
        ident = a.native_machine_identity(self.realm, self.uid) or {}
        # 原生桥失败时可能返回 None（容器里常见）：当空 dict 处理，
        # 走 derived 分支，而不是崩在 ident.get。
        if ident.get("machineToken"):
            # 仅原生身份可用时发送机器头（issue #10：派生六头会被服务端判定
            # 为非官方客户端并整条过滤 CLAIMABLE 活动；详见上方 docstring）。
            h["cosy-machineid"] = a.derive_id(self.uid, "machine")
            h["cosy-machinetoken"] = ident.get("machineToken") or \
                a.derive_machine_token(self.uid)
            h["cosy-machinetype"] = ident.get("machineType") or \
                a.derive_machine_type(self.uid)
            h["cosy-machinecode"] = ident.get("machineCode") or \
                a.derive_id(self.uid, "machinecode")
            h["cosy-machineos"] = a.MACHINE_OS
            if a.MACHINE_HOSTNAME:
                h["cosy-machinehostname"] = a.MACHINE_HOSTNAME
            self.machine_headers_state = a.MACHINE_HEADERS_NATIVE
        else:
            # 无原生桥：默认一个机器头都不发（issue #10）。状态如实登记，供
            # campaigns().machine_headers 与 INTL 已知限制提示使用。
            self.machine_headers_state = a.MACHINE_HEADERS_OMITTED
            if minimal and not a._machine_minimal_disabled():
                # issue: intl 签不到到的兜底 —— 实测「只发 os+hostname」时活动列表
                # 仍可见（六头全发才会被判定为非官方客户端）。仅在
                # showCampaign=false 时用一次，属于「让列表回来」的最小代价。
                h["cosy-machineos"] = a.MACHINE_OS
                if a.MACHINE_HOSTNAME:
                    h["cosy-machinehostname"] = a.MACHINE_HOSTNAME
        self.machine_identity_source = ident.get("source") or "derived"
        return h

    def _machine_headers_hint(self):
        """机器头状态相关的可读提示；当前只在 INTL + 未发送机器头时非空。

        国际版服务端要求真实的 UMID 机器身份（官方客户端组件生成、每 50 分钟
        刷新）。本机无该组件时必须"不发头"（issue #10），服务端可能因此不返回
        活动——这是**已知限制**，不要误报成"今天没有活动"。CN 侧不发头是正确
        行为，不给提示。
        """
        if self.realm == "intl" and \
                getattr(self, "machine_headers_state", "") == _acc().MACHINE_HEADERS_OMITTED:
            return ("国际版服务端要求真实的 UMID 机器身份（由官方客户端组件生成、"
                    "每 50 分钟刷新），本机没有该组件、本次未发送机器头：活动列表"
                    "可能不可见、领取可能失败。这是已知限制，不等于今天没有活动。")
        return ""

    def refresh(self, *, min_valid_secs=0):
        """刷新 access token。drt- 走 deviceToken，jrt-/PAT 走 jobToken。

        PAT 永不覆盖活跃的 OAuth 会话，只做 jrt- 过期后的最终兜底。
        账号级互斥锁 + 双重检查：并发临期请求合并为单次刷新，避免轮换 refresh_token
        被并发消耗触发误杀 401/TOKEN_EXPIRE。
        """
        a = _acc()
        rlock = getattr(self, "_refresh_lock", None)
        if rlock is None:
            rlock = threading.Lock()
            self._refresh_lock = rlock
        with rlock:
            if getattr(self, "_superseded", False):
                return False
            if min_valid_secs and min_valid_secs > 0:
                if not self.enabled:
                    return False
                exp = self.expires_at
                if exp and (exp - time.time()) > float(min_valid_secs):
                    return True
            cfg = self.realm_config()
            base = cfg["openapi"]
            # 1) OAuth 设备族
            if self.refresh_token.startswith("drt-"):
                return self._post_token(base + a.PATH_DEVICE_REFRESH,
                                        {"refresh_token": self.refresh_token}, kind="device")
            # 2) jobToken 族：jrt- 优先，失败回落 PAT 重新交换
            if self.refresh_token:
                if self._post_token(base + a.PATH_JOB_REFRESH,
                                    {"refresh_token": self.refresh_token}, kind="job"):
                    return True
            if self.personal_token:
                if self._post_token(base + a.PATH_JOB_EXCHANGE,
                                    {"personal_token": self.personal_token}, kind="job"):
                    return True
            if not self.refresh_token and not self.personal_token:
                with self._state_lock:
                    self.last_error = "no refresh token; sign in again"
            return False

    def _post_token(self, url, payload, kind):
        a = _acc()
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            # 与 headers() 同口径：token 刷新同样要发官方客户端 UA。
            "User-Agent": self.realm_config().get("ua") or a.CLIENT_UA,
        }
        try:
            with a.account_proxy_scope(self):
                data = a.http_json(url, data=json.dumps(payload).encode(), method="POST",
                                   headers=headers, timeout=30)
        except urllib.error.HTTPError as exc:
            try:
                body = exc.read().decode("utf-8", "replace")
            except Exception:
                body = ""
            dead = False
            with self._state_lock:
                self.last_error = "refresh failed: HTTP %d %s" % (exc.code, body[:160])
                if exc.code in (401, 403) and a.session_dead(body):
                    self.enabled = False
                    self.last_error = "session dead (TOKEN_EXPIRE): re-login required"
                    dead = True
            if dead:
                target_dir = ""
                with a._SAVE_LOCK:
                    if not getattr(self, "_superseded", False):
                        target_dir = os.path.dirname(self.path) if self.path else ""
                        if target_dir and os.path.exists(target_dir):
                            try:
                                self.save(target_dir)
                            except Exception:
                                pass
                if target_dir:
                    try:
                        import qoder_webhooks as _qw
                        _label = ("%s (%s)" % (self.nickname, self.uid[:8])) if self.nickname else self.uid[:8]
                        _qw.emit(
                            target_dir,
                            "needs_relogin",
                            "账号会话失效需重新登录",
                            "账号 %s 刷新凭证返回 TOKEN_EXPIRE，已自动停用并等待重新登录。" % _label,
                            subject="relogin:%s" % self.uid,
                            severity="error",
                            details={"account": _label, "realm": self.realm, "http": exc.code},
                        )
                    except Exception:
                        pass
            return False
        except Exception as exc:
            with self._state_lock:
                self.last_error = "refresh failed: %s" % exc
            return False

        if kind == "device":
            token = data.get("token") or data.get("device_token") or ""
            refresh = data.get("refresh_token") or self.refresh_token
            exp = a._device_expiry(data)
        else:
            token = data.get("token") or ""
            refresh = data.get("refresh_token") or self.refresh_token
            if data.get("expires_in"):
                exp = int(time.time() + int(data["expires_in"]) / 1000)
            else:
                exp = self.expires_at
        if not token:
            with self._state_lock:
                self.last_error = "refresh returned no token"
            return False
        with a._SAVE_LOCK:
            if getattr(self, "_superseded", False):
                return False
            with self._state_lock:
                self.access_token = token
                self.refresh_token = refresh
                self.expires_at = exp or self.expires_at
                self.last_error = ""
                self.cooldown_until = 0
            target_dir = os.path.dirname(self.path) if self.path else ""
            if target_dir and os.path.exists(target_dir):
                self.save(target_dir)
        try:
            from qoder_sign import SESSIONS
            SESSIONS.invalidate(self.uid)   # 旧 COSY 会话携带旧 token，必须重建
        except Exception:
            pass
        return True
