"""qoder_accounts.py —— Qoder 双区域账号池、OAuth 设备授权与凭证生命周期

覆盖与 WorkBuddy 网关同等完整的账号能力：

  - 双区域常量表 REALM_CONFIGS（国内 qoder.com.cn / 国际 qoder.com）
  - OAuth 设备授权（PKCE S256，浏览器授权 + /deviceToken/poll 轮询，
    dt- 30 天 / drt- 1 年）——免桌面客户端一键登录
  - PAT 导入（pt- 长期令牌 -> jobToken 交换 jt-/jrt-）
  - 按 token 前缀路由的刷新（drt- -> deviceToken/refresh；
    jrt- -> jobToken/refresh，失败回落 PAT 重新交换）
  - 每日签到 / 额度（quota）/ 套餐（plan）查询
  - 会话亲和（同一对话固定落到同一账号）与轮询负载
  - 账号导入导出（Dry-Run 预检）与 JSON 持久化（原子写）
"""
import base64
import collections
import copy
import datetime
import fnmatch
import hashlib
import ipaddress
import json
import os
import re
import secrets
import socket
import ssl
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
import uuid
import weakref

import qoder_net_policy
from qoder_fingerprint import (derive_id, generate_request_id,
                               derive_machine_token, derive_machine_type,
                               vm_status)
from qoder_sign import COSY_MACHINE_OS, resolve_qoder_region

# ---------------------------------------------------------------------------
# 区域常量（逆向自官方桌面/CLI 客户端）
# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# 用量/积分：跨区域自动探测（issue #141）
# ---------------------------------------------------------------------------
# INTL 的额度接口与 CN 不是一套：实测 openapi.qoder.sh 上 /api/v2/quota/usage
# 常返回 404/403，而官网会话侧的 /sash/api/v1/me/* 才有数据。与其逐个区域写死，
# 这里维护一份**候选矩阵**（主机 × 路径），按顺序试，第一个解析出数字的就记住：
#   accounts/credits-source.json = {"intl": {"host": ..., "path": ..., "at": ...}}
# 之后 fetch_credits 优先用它；探测失败再回退到默认 /api/v2/quota/usage。
CREDITS_PATHS = (
    "/api/v2/quota/usage",
    "/sash/api/v2/me/usage",
    "/api/v1/quota/usage",
    "/api/v2/quota",
    "/api/v2/user/quota",
    "/api/v2/me/quota",
    "/api/v2/credits/usage",
    "/api/v2/credits",
    "/api/v2/billing/quota",
    "/sash/api/v1/me/quota",
    "/sash/api/v1/me/credits",
    "/sash/api/v1/me/usage",
)
CREDITS_SOURCE_FILE = "credits-source.json"
_CREDITS_PROBE_TTL = 6 * 3600
_CREDITS_SOURCE_LOCK = threading.Lock()


def credits_source_path(accounts_dir):
    return os.path.join(accounts_dir, CREDITS_SOURCE_FILE)


def load_credits_sources(accounts_dir):
    try:
        with open(credits_source_path(accounts_dir), encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_credits_source(accounts_dir, realm, host, path, fields=None):
    with _CREDITS_SOURCE_LOCK:
        data = load_credits_sources(accounts_dir)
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
            os.replace(tmp, credits_source_path(accounts_dir))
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


VPC_DOMAIN_SUFFIX = "vpc.qoder.com.cn"


def parse_vpc_endpoint(value):
    """把 QD_CN_VPC_ENDPOINT 解析成企业 VPC 的三个官方主机。

    接受实例名（acme）或三个按服务拆分的域名（acme.vpc.qoder.com.cn /
    acme-openapi.vpc.qoder.com.cn / acme-gateway.vpc.qoder.com.cn）。
    空值返回 None；路径、端口、凭据、query、fragment 或空白一律拒绝，
    避免一个值只改掉流程里的一部分端点。
    """
    raw = str(value or "")
    if not raw.strip():
        return None
    if raw != raw.strip() or any(ch in raw for ch in "\r\n\t"):
        raise ValueError("invalid VPC endpoint: surrounding whitespace or "
                         "control characters")
    target = raw if "://" in raw else "https://" + raw
    try:
        parsed = urllib.parse.urlsplit(target)
        port = parsed.port
    except ValueError:
        raise ValueError("invalid VPC endpoint: malformed host or port")
    if (parsed.scheme not in ("http", "https") or not parsed.hostname
            or ":" in parsed.netloc or "?" in raw
            or port is not None or parsed.username is not None
            or parsed.password is not None or parsed.query
            or parsed.fragment or "#" in raw
            or parsed.path not in ("", "/")):
        raise ValueError("invalid VPC endpoint: expected an instance name or a "
                         "domain under %s" % VPC_DOMAIN_SUFFIX)
    host = parsed.hostname.lower()
    instance = host
    if host.endswith("." + VPC_DOMAIN_SUFFIX):
        instance = host[:-len("." + VPC_DOMAIN_SUFFIX)]
        if instance.endswith("-openapi"):
            instance = instance[:-len("-openapi")]
        elif instance.endswith("-gateway"):
            instance = instance[:-len("-gateway")]
    elif "." in host:
        raise ValueError("invalid VPC endpoint: expected an instance name or a "
                         "domain under %s" % VPC_DOMAIN_SUFFIX)
    # 最长服务后缀 -gateway 占 8 字节，推导后的 DNS label 不能超过 63。
    if not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,53}[a-z0-9])?", instance):
        raise ValueError("invalid VPC endpoint: bad instance name %r" % instance)
    domain = instance + "." + VPC_DOMAIN_SUFFIX
    return {
        "instance": instance,
        "domain": domain,
        "website": "https://" + domain,
        "openapi": "https://" + instance + "-openapi." + VPC_DOMAIN_SUFFIX,
        "gateway": "https://" + instance + "-gateway." + VPC_DOMAIN_SUFFIX,
    }


_VPC_CN = None
VPC_CONFIG_ERROR = ""
try:
    _VPC_CN = parse_vpc_endpoint(os.environ.get("QD_CN_VPC_ENDPOINT"))
except ValueError as exc:
    VPC_CONFIG_ERROR = str(exc)

_VPC_HOSTS = frozenset(
    urllib.parse.urlsplit(_VPC_CN[key]).hostname.lower()
    for key in ("website", "openapi", "gateway")
    if _VPC_CN and urllib.parse.urlsplit(_VPC_CN[key]).hostname
)


def vpc_configured():
    return _VPC_CN is not None


def vpc_instance():
    return (_VPC_CN or {}).get("instance", "")


def vpc_config_error():
    return VPC_CONFIG_ERROR


_VPC_ACCOUNTS = weakref.WeakSet()
_VPC_SCOPES = weakref.WeakSet()
_VPC_LOCK = threading.RLock()


def _vpc_hosts(config):
    return frozenset(urllib.parse.urlsplit(config[key]).hostname
                     for key in ("website", "openapi", "gateway"))


class _VpcEndpointScope:
    """Keep an instance registered while a pre-account credential flow runs."""
    def __init__(self, config):
        self.config = dict(config)
        with _VPC_LOCK:
            _VPC_SCOPES.add(self)


def _configured_vpc_groups():
    groups = []
    if _VPC_CN:
        groups.append(_vpc_hosts(_VPC_CN))
    with _VPC_LOCK:
        accounts = list(_VPC_ACCOUNTS)
        scopes = list(_VPC_SCOPES)
    for scope in scopes:
        if scope.config.get("vpc_instance"):
            groups.append(_vpc_hosts(scope.config))
    for account in accounts:
        cfg = account.realm_config()
        if cfg.get("vpc_instance"):
            groups.append(_vpc_hosts(cfg))
    pool = globals().get("_ACTIVE_POOL")
    if pool is not None:
        with pool._lock:
            pending = list(pool.logins.values())
        for info in pending:
            if time.time() - info.get("created", 0) <= LOGIN_TTL_SECONDS:
                cfg = info.get("endpoint_config") or {}
                if cfg.get("vpc_instance"):
                    groups.append(_vpc_hosts(cfg))
    return groups


def vpc_endpoint_hosts():
    return frozenset(host for group in _configured_vpc_groups() for host in group)


def is_configured_vpc_host(host):
    """仅对 QD_CN_VPC_ENDPOINT 推导出的三个主机放行解析级 SSRF 校验。

    企业 VPC 域名通常解析到公司内网地址，通用规则会把它当内网目标拒绝；
    但这是用户显式配置的固定主机，不是请求里可注入的 URL。
    """
    name = str(host or "").strip().strip("[]").lower()
    return bool(name) and name in vpc_endpoint_hosts()


REALM_CONFIGS = {
    "cn": {
        "name": "国内版 (China)",
        "openapi": (_VPC_CN or {}).get("openapi")
                   or "https://openapi.qoder.com.cn",
        "gateway": (_VPC_CN or {}).get("gateway")
                   or "https://gateway.qoder.com.cn",
        "website": (_VPC_CN or {}).get("website") or "https://qoder.com.cn",
        "domain": (_VPC_CN or {}).get("domain") or "qoder.com.cn",
        "vpc_instance": (_VPC_CN or {}).get("instance", ""),
        "client_id": "1c5e33e1-364d-4ce6-b02c-acaa81274a5c",
        "redirect_uri": "qoder-work-cn://",
        "ua": "QoderWork/1.1.109",
        # has_checkin 只是"历史上该区域曾开放 sash 签到"的提示位，**不再作为
        # 门控**：能力改为运行时探测（见 Account.checkin_capability）。官方把
        # 每日领取活动搬到 campaign 平台后，任何区域都可能新增/下线接口。
        "has_checkin": True,
        "send_client_id": True,    # CN 设备授权 URL: client_id + machine_id + redirect_uri
        "send_redirect_uri": True,
        "nonce_dashed": True,      # CN nonce 使用带横线 uuid
        "home_dir": ".qoder-cn",   # 官方客户端本地目录（凭证 / 模型目录缓存）
        "app_dir": "com.qodercn.app.stable",   # 桌面 App Roaming 数据目录
    },
    "intl": {
        "name": "国际版 (Global)",
        "openapi": "https://openapi.qoder.sh",
        "openapi_fallbacks": ("https://api.qoder.sh",),
        # 对齐 qodercli 1.1.106 (Tps/bps)：国际版统一推理与 OpenAPI 入口为
        # https://api.qoder.sh（配 X-Qoder-Region: 2），同时保留 api3/api2/api1
        # 故障切换候选以兜底特定网络对 api.qoder.sh 的连通性问题。
        "gateway": os.environ.get("QD_INTL_GATEWAY") or "https://api.qoder.sh",
        "gateway_fallbacks": ("https://api3.qoder.sh", "https://api2.qoder.sh",
                              "https://api1.qoder.sh", "https://api.qoder.sh"),
        # 官方另有 securityInference 用途端点（intl=api2）；网关不主动调用，仅记录。
        "security_inference": "https://api2.qoder.sh",
        "website": "https://qoder.com",
        "client_id": "e883ade2-e6e3-4d6d-adf7-f92ceff5fdcb",
        "redirect_uri": "qoder://aicoding.aicoding-agent/login-success",
        "domain": "qoder.com",
        "ua": "Qoder/1.1.109",
        # 国际版目前 /sash/api/v1/me/daily-check-in/* 返回 404（实测），但活动
        # 页面同样挂着"每日领取 100 Credits"。该字段仅作提示，门控靠运行时探测。
        "has_checkin": False,
        "send_client_id": True,    # Intl 设备授权 URL: client_id + machine_id (无 redirect_uri)
        "send_redirect_uri": False,
        "nonce_dashed": False,     # intl nonce 为 32-hex uuid-simple
        "home_dir": ".qoder",
        "app_dir": "com.qoder.app.stable",
    },
}

CLIENT_UA = "Go-http-client/2.0"
LOGIN_TTL_SECONDS = 600
# 账号文件写入锁（/tasks 并行刷新时多个字段各自 save，必须串行落盘）
_SAVE_LOCK = threading.RLock()
# 按稳定 UID 共享的运行期状态（刷新互斥锁、账号状态锁、并发租约表与条件变量）。
# 账号被重导入、删除或 set_vpc() 替换快照后，同 UID 的新旧对象共享同一互斥边界，
# 避免刷新锁与并发槽位被拆成两套；WeakValueDictionary 在全部引用释放后自动回收。
_UID_RUNTIME_LOCK = threading.Lock()
_UID_RUNTIME = weakref.WeakValueDictionary()


class _UidRuntimeState(object):
    __slots__ = (
        "__weakref__",
        "refresh_lock",
        "state_lock",
        "team_lock",
        "team_cond",
        "team_leases",
        "team_soft_leases",
        "team_leases_mono",
        "team_soft_leases_mono",
        "team_last_start",
        "team_last_start_mono",
        "team_client_ips",
    )

    def __init__(self):
        self.refresh_lock = threading.Lock()
        self.state_lock = threading.RLock()
        self.team_lock = threading.RLock()
        self.team_cond = threading.Condition(self.team_lock)
        self.team_leases = {}
        self.team_soft_leases = {}
        self.team_leases_mono = {}
        self.team_soft_leases_mono = {}
        self.team_last_start = 0.0
        self.team_last_start_mono = 0.0
        self.team_client_ips = {}


def _uid_runtime_for(uid):
    key = str(uid or "").strip()
    if not key:
        return _UidRuntimeState()
    with _UID_RUNTIME_LOCK:
        state = _UID_RUNTIME.get(key)
        if state is None:
            state = _UidRuntimeState()
            _UID_RUNTIME[key] = state
        return state
DEFAULT_USER_TYPE = "personal_professional_trial"

# 业务端点（全部挂 openapi 基址，纯 Bearer，无 COSY 签名）
PATH_DEVICE_POLL = "/api/v1/deviceToken/poll"
PATH_DEVICE_REFRESH = "/api/v1/deviceToken/refresh"
PATH_JOB_EXCHANGE = "/api/v1/jobToken/exchange"
PATH_JOB_REFRESH = "/api/v1/jobToken/refresh"
PATH_USERINFO = "/api/v1/userinfo"
PATH_QUOTA = "/api/v2/quota/usage"
PATH_PLAN = "/api/v2/user/plan"
PATH_CHECKIN_STATUS = "/sash/api/v1/me/daily-check-in/status"
PATH_CHECKIN_CLAIM = "/sash/api/v1/me/daily-check-in/claim"
PATH_PRO_ELIGIBILITY = "/sash/api/v1/me/pro-upgrade/eligibility"
PATH_PRO_CLAIM = "/sash/api/v1/me/pro-upgrade/claim"
# 官方新活动平台（双区域通用，实测 cn/intl 均 200）：服务端下发活动列表与
# campaignUrl/JS，领取动作由桌面客户端承接；网关用它做状态呈现与提示。
PATH_CAMPAIGNS = "/sash/api/v1/me/campaigns"
# 单个活动的奖励查询 / 领取（逆向自官方 growth-page/activity-iframe 页面：
#   GET  /sash/api/v1/me/campaigns/{campaignId}/reward
#   POST /sash/api/v1/me/campaigns/{campaignId}/claim   —— 领取（幂等：
#        已领取返回 {"status":"CLAIMED","replayed":true}，不会重复发放）
PATH_CAMPAIGN_REWARD = "/sash/api/v1/me/campaigns/%s/reward"
PATH_CAMPAIGN_CLAIM = "/sash/api/v1/me/campaigns/%s/claim"
# 官方积分消耗（0.4.3 客户端新增；cn/intl 实测均 200）：
#   summary -> {totalCredits, peakCredits, peakDate, unit}
#   heatmap -> {items: [{date, value}...]}（近 365 天，按天积分消耗）
PATH_CREDIT_SUMMARY = "/sash/api/v1/ai-conversations/credits-summary"
PATH_CREDIT_HEATMAP = "/sash/api/v1/ai-conversations/credits-heatmap"
PATH_ACHIEVEMENTS = "/sash/api/v1/me/achievements"

# 桌面端专用请求头（活动平台必需；CLI=5 / QoderWork=6 / 桌面端=10）
DESKTOP_CLIENT_TYPE = "10"
DESKTOP_CLIENT_VERSION = "0.6.2"      # 可用 QD_DESKTOP_VERSION 覆盖
MACHINE_OS = COSY_MACHINE_OS          # 与推理链路共用同一取值

# 主机名规整规则逐字复刻官方桌面端 / CLI：可打印 ASCII 原样用，否则先试 IDNA，
# 再不行就把非法字符折成 "-" 并加 sha256 前 8 位；超过 96 字符截断加哈希。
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


# 官方桌面端在活动请求里发本机真实主机名（规整后）。Docker 每次重建容器
# 主机名都会变，想固定可用 `docker run --hostname` / compose 的 hostname:。
MACHINE_HOSTNAME = _header_safe_hostname(socket.gethostname())


def desktop_version():
    """桌面端版本号（Cosy-Version）；客户端更新后可用环境变量覆盖，
    或直接跑 `python _refresh_catalog.py` 时按已安装客户端自动对齐。"""
    return (os.environ.get("QD_DESKTOP_VERSION") or DESKTOP_CLIENT_VERSION).strip() \
        or DESKTOP_CLIENT_VERSION


# Native desktop/CLI machine identity, UMID bridge, and disk cache live in qoder_machine_identity.py.
from qoder_machine_identity import (  # noqa: E402,F401
    IDENTITY_VOTE_EXTEND_ROUNDS,
    IDENTITY_VOTE_ROUNDS,
    MACHINE_HEADERS_NATIVE,
    MACHINE_HEADERS_OMITTED,
    MACHINE_IDENTITY_NATIVE,
    NATIVE_IDENTITY_TTL,
    _IDENTITY_CACHE_LOCK,
    _NATIVE_IDENT_LOCK,
    _VM_CACHE_LOCK,
    _cli_umid_candidates,
    _consume_identity_reset,
    _first_identity_with_vote,
    _identity_branch_label,
    _identity_cache_corrupt_warned,
    _identity_cache_diff_warned,
    _identity_cache_enabled,
    _identity_cache_expired_entry_exists,
    _identity_cache_log,
    _identity_cache_reuse_logged,
    _identity_cache_ttl,
    _identity_cache_warn_corrupt,
    _identity_entry_expired,
    _identity_entry_to_ident,
    _identity_reset_done,
    _identity_vote_enabled,
    _identity_vote_key,
    _load_identity_cache,
    _localappdata,
    _native_exe_cache,
    _native_ident_cache,
    _purge_identity_seed,
    _read_identity_cache_doc,
    _read_ini,
    _runtime_info_env,
    _runtime_info_warn,
    _runtime_info_warned,
    _sample_identity,
    _save_identity_cache,
    _vm_cache,
    _write_identity_cache_doc,
    desktop_install_dir,
    local_vm_status,
    machine_identity_cache_path,
    native_machine_identity,
    read_cli_umid_cache,
    run_runtime_info,
    runtime_info_exe,
)


# 签到能力探测缓存：404（接口不存在）后 N 秒内不再重复探测，避免每次巡检都
# 打一个必然失败的请求；到期自动重探，官方上线即可自动恢复。
CHECKIN_PROBE_TTL = 6 * 3600
# 活动列表缓存 TTL：活动状态变化很慢（每日一轮），20 秒内复用可让看板切换视图
# /账号不再等那 1–4 秒的上游请求；领取动作会强制绕过并立即失效缓存。
CAMPAIGNS_TTL = 20
# 官方积分消耗/成就属于全量聚合接口：缓存 5 分钟，别跟着面板轮询打
CREDIT_USAGE_TTL = 300

# 活动平台 claim 请求之间的默认间隔（秒）：调用方（qoder_tasks.run_checkin）的
# gap 未透传时的安全默认，保持「>= 1.0s 防风控」语义（见 qoder_tasks 模块声明）。
CLAIM_GAP_DEFAULT = 1.0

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
    return str(c.get("title_zh") or "").strip() or         str(c.get("campaign_key") or c.get("campaign_id") or "")


CAMPAIGN_DESKTOP_LOGIN_HINT = (
    "若仅在网页注册且从未登录，请用同一账号登录最新版 Qoder 官方桌面端，"
    "确认新人权益与活动后再刷新；实际资格和积分以上游为准。"
)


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


# 活动领取失败码 -> 中文说明（与官方 growth-page/activity-iframe 前端一致）
_CAMPAIGN_FAILURE_CN = {
    "REDEMPTION_CODE_OUT_OF_STOCK": "今日名额已发完（每日 10:00 刷新，次日再来）",
    "ACHIEVEMENT_NOT_COMPLETED": "需先完成新人任务（成就未完成）",
    "CAMPAIGN_NOT_ACTIVE": "活动已结束/未开始",
    "RISK_BLOCKED": "风控拦截（当前设备/账号不可领取）",
    "RISK_DEPENDENCY_UNAVAILABLE": "风控服务不可用，稍后重试",
}
CHECKIN_REASON_NOT_FOUND = "checkin_endpoint_not_found"

# 会话死亡标记：上游主动吊销离线会话，刷新已无意义，需要重新登录。
SESSION_DEAD_MARKERS = ("TOKEN_EXPIRE", "12153", "Offline user session not found")


def session_dead(msg):
    s = str(msg or "")
    return any(m in s for m in SESSION_DEAD_MARKERS)


_OPENAPI_404_LOCK = threading.Lock()
_OPENAPI_404 = {}          # (realm, path) -> ts；已知该端点在此区域不存在
_OPENAPI_404_TTL = 6 * 3600
_OPENAPI_404_MAX = 512


def openapi_missing(realm, path):
    """该 (区域, 路径) 是否已被判定为 404（TTL 6h）。"""
    key = (str(realm or "cn"), str(path or ""))
    now = time.time()
    with _OPENAPI_404_LOCK:
        ts = _OPENAPI_404.get(key) or 0
        if ts and (now - ts) < _OPENAPI_404_TTL:
            return True
        if ts:
            _OPENAPI_404.pop(key, None)
        return False


def mark_openapi_missing(realm, path):
    key = (str(realm or "cn"), str(path or ""))
    now = time.time()
    with _OPENAPI_404_LOCK:
        if len(_OPENAPI_404) >= _OPENAPI_404_MAX:
            expired = [k for k, t in _OPENAPI_404.items() if (now - t) >= _OPENAPI_404_TTL]
            for k in expired:
                _OPENAPI_404.pop(k, None)
            if len(_OPENAPI_404) >= _OPENAPI_404_MAX:
                oldest = min(_OPENAPI_404, key=_OPENAPI_404.get)
                _OPENAPI_404.pop(oldest, None)
        _OPENAPI_404[key] = now


def _machine_minimal_disabled():
    raw = str(os.environ.get("QD_INTL_MACHINE_FALLBACK") or "").strip().lower()
    return raw in ("0", "off", "false", "no", "disable", "disabled")


def openapi_candidates(realm, cfg=None):
    """该区域 openapi 基址候选（issue: 国际版签不到到）。

    官方把业务端点都挂在 openapi 基址上；国际版历史上是 openapi.qoder.sh，
    但该域名在部分网络/时期不可达，表现为「活动列表拿不到 -> 签到无效」。
    这里给出候选顺序，调用方**只在连接失败或 404 时**换下一个，业务错误不重试。
    """
    cfg = cfg if cfg is not None else get_realm_config(realm)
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
    return REALM_CONFIGS.get(realm) or REALM_CONFIGS["cn"]


def normalize_vpc_override(value):
    """None inherits the deployment default; empty string explicitly uses public CN."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("VPC endpoint must be a string or null")
    parsed = parse_vpc_endpoint(value)
    return parsed["instance"] if parsed else ""


def realm_config_for(realm, vpc=None):
    override = normalize_vpc_override(vpc)
    if realm != "cn":
        if override:
            raise ValueError("VPC is only available for CN accounts")
        return dict(get_realm_config(realm))
    if override is None:
        if VPC_CONFIG_ERROR:
            raise ValueError(VPC_CONFIG_ERROR)
        return dict(get_realm_config("cn"))
    cfg = dict(get_realm_config("cn"))
    parsed = parse_vpc_endpoint(override)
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
    return method() if callable(method) else get_realm_config(account.realm)


def gateway_candidates(realm, cfg=None):
    """该区域的推理主机候选列表（官方客户端同款：主选 + 故障切换域名）。

    签名只覆盖 path，因此同一请求换主机后签名依旧有效。
    """
    cfg = cfg if cfg is not None else get_realm_config(realm)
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
    cfg = realm_config_for(realm, vpc)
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


# ---------------------------------------------------------------------------
# 每日签到的「下次可签到时间」
# ---------------------------------------------------------------------------
# 官方规则：每日 10:00（UTC+8）刷新，错过不补。因此这条时间**必须**按固定
# UTC+8 计算与呈现，**不能**用系统本地时区——容器里常是 UTC，若按本地渲染，
# 用户看到的「下次」会和官方说明差 8 小时，对不上。
CHECKIN_WINDOW_HOUR_UTC8 = 10
_UTC8 = datetime.timezone(datetime.timedelta(hours=8))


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


DAILY_CAMPAIGN_MAX_SPAN_SECS = 36 * 3600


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


# ---------------------------------------------------------------------------
# 账号级预算护栏（task-61）：常量 + 当日用量折叠
# ---------------------------------------------------------------------------
# 设计来源：.team/_gap/03-candidate-deep-dive.md（wb 六个守卫的等价移植）。
# 四条护栏 G1 余额地板 / G2 当日 token / G3 当日 credit（free 豁免）/
# G4 单模型当日 token —— 全部**纯内存读**（R1，ready() 在选号热路径上），
# 阈值默认 0 = 关闭（R4：量纲未核对，上线由使用方显式开）。
_QUOTA_LOCK = threading.Lock()          # R6：限额字段专用锁（不是 _SAVE_LOCK）

# ---------------------------------------------------------------------------
# 账号级失败治理（task-74）：软限流退避 / 硬错误熔断 / 未知错误降权
# ---------------------------------------------------------------------------
# 移植自 wb_accounts.py:376-411（三族 + 常量）。**不另起冷却系统**：
#   · note_soft_rate 复用 cooldown_until（与普通冷却同字段、同判定路径）；
#   · note_failure / note_unknown_failure 各占一个新窗口字段，但在
#     ready() / throttle_wait() 里与既有冷却**同一处**取用（不是并行判定）；
#   · 全部状态读写走同一把 _QUOTA_LOCK（与护栏同锁；不用 _SAVE_LOCK 文件锁）。
# 复位路径（每族）见各方法 docstring；统一入口 Account.note_success()。
SOFT_RATE_BASE = 600.0          # 账号级 429 首次退避：10 分钟
SOFT_RATE_MAX = 7200.0          # …按 2 的幂翻倍，封顶 2 小时
BREAKER_THRESHOLD = 3           # 连续硬失败达到该次数才起跳熔断
BREAKER_COOLDOWN = 1800.0       # 首次熔断窗口：30 分钟
BREAKER_COOLDOWN_MAX = 21600.0  # …封顶 6 小时
DEGRADE_THRESHOLD = 5           # 连续未知失败达到该次数才降权
DEGRADE_COOLDOWN = 600.0        # 首次降权窗口：10 分钟
DEGRADE_COOLDOWN_MAX = 7200.0   # …封顶 2 小时


def _exponential_backoff(count, base, cap, offset):
    """base * 2 ** (count - offset)，封顶 cap、最多放大 20 步（wb:391 同式）。"""
    step = max(0, int(count) - int(offset))
    return min(float(base) * (2 ** min(step, 20)), float(cap))


def soft_backoff(streak):
    """连续 streak 次软限流对应的退避秒数。"""
    return _exponential_backoff(streak, SOFT_RATE_BASE, SOFT_RATE_MAX, 1)


def breaker_backoff(fails):
    """连续 fails 次硬失败对应的熔断窗口秒数。"""
    return _exponential_backoff(fails, BREAKER_COOLDOWN, BREAKER_COOLDOWN_MAX,
                                BREAKER_THRESHOLD)


def degrade_backoff(fails):
    """连续 fails 次未知失败对应的降权窗口秒数。"""
    return _exponential_backoff(fails, DEGRADE_COOLDOWN, DEGRADE_COOLDOWN_MAX,
                                DEGRADE_THRESHOLD)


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
DEFAULT_CREDITS_REFRESH_HOURS = 12.0    # §2.5：与 wb 同默认
_QUOTA_REFRESHER_INTERVAL = 1800        # 每 tick 只刷一个账号 -> 每天 ≤48 次计费调用
_QUOTA_REFRESHER_PARK = 6 * 3600        # 刷新失败的账号停放 6h（§2.5）

# issue #43：**使用驱动**的余额刷新（与额度护栏解耦）。
# 护栏刷新器只在「某条护栏阈值 > 0」时惰性启动、且 30min/tick + 12h TTL，
# 阈值全 0（默认）时根本没有线程——持续使用两三个小时面板余额也不会变。
# 这里只刷新**本窗口内真正用过**的账号，默认 5 分钟合并一次、空闲不轮询。
_CREDITS_USAGE_INTERVAL = int(os.environ.get("QD_CREDITS_USAGE_INTERVAL") or 300)
_CREDITS_USAGE_BACKOFF_BASE = 60        # 失败退避：60s 起
_CREDITS_USAGE_BACKOFF_MAX = 900        # 上限 15min
_CREDITS_USAGE_MAX_PER_TICK = 8         # 单 tick 最多查几个号（限制上游调用）


# 测试/CLI 可显式指定 usage.jsonl（优先于环境变量）：注入夹具用。
# 生产链路（CreditsRefresher -> refresh_daily_usage()）走 QD_PROXY_USAGE_DIR，
# 与 qoder_proxy.USAGE_DIR 同源；唯一例外是 proxy 的 --usage-dir（只改 proxy 侧）。
USAGE_LOG_OVERRIDE = None
# 9999-12-31T00:00:00Z：官方给 CN 号的「永不过期」占位值（质检 E4 实测）——
# 临期权重与 soonest_expiring_days 必须跳过它，否则 CN 号会被算成"很久以后到期"。
_EXPIRY_NEVER_EPOCH = 253402214400


def usage_log_path():
    """usage.jsonl 的路径。

    优先级：USAGE_LOG_OVERRIDE（显式注入，测试/CLI）> QD_PROXY_USAGE_DIR
    > 本文件目录下的 usage/（与 qoder_proxy 的默认值一致）。
    """
    if USAGE_LOG_OVERRIDE:
        return str(USAGE_LOG_OVERRIDE)
    import qoder_logpaths
    d = qoder_logpaths.resolve_usage_dir(os.path.dirname(os.path.abspath(__file__)))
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
    day = day or time.strftime("%Y-%m-%d")
    out = {"day": day, "tokens": {}, "credits": {}, "model_tokens": {},
           "rows": 0, "skipped": 0}
    path = log_path or usage_log_path()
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
        model = _canonical_usage_model_key(raw_model, realm=row.get("realm") or None)
        if model:
            per = out["model_tokens"].setdefault(uid, {})
            per[model] = per.get(model, 0) + tokens
    return out


# ---------------------------------------------------------------------------
# 带重试的 HTTP JSON 工具
# ---------------------------------------------------------------------------
_FAKEIP_NETS = qoder_net_policy.FAKEIP_NETS
_FAKEIP_V4_TRANSLATED = qoder_net_policy.FAKEIP_V4_TRANSLATED
_is_fake_ip = qoder_net_policy.is_fake_ip
_host_boundary_violation = qoder_net_policy.host_boundary_violation


_ORIG_GETADDRINFO = socket.getaddrinfo
_OFFICIAL_QODER_HOSTS = frozenset({
    "api.qoder.sh",
    "api1.qoder.sh",
    "api2.qoder.sh",
    "api3.qoder.sh",
    "openapi.qoder.sh",
    "gateway.qoder.com.cn",
    "openapi.qoder.com.cn",
})
_DNS_PUBLIC_CACHE = {}
_DNS_PUBLIC_CACHE_LOCK = threading.Lock()
_DNS_PUBLIC_CACHE_TTL = 60.0


def validate_public_http_url(url, allow_local=False):
    """SSRF 防护：仅允许 http/https，且 host 不得指向本机/私有/保留网段。

    上游网关与 openapi 域名均为公网地址；任何指向 localhost、回环、内网或
    保留地址的 URL 一律拒绝，防止上游配置或导入数据把请求引向内网。
    allow_local 仅供显式面向本机网关的开发/验证脚本开启（如 _verify_models.py），
    服务端请求路径一律使用默认 False。
    """
    parsed = urllib.parse.urlsplit(str(url or ""))
    if parsed.scheme not in ("http", "https"):
        raise ValueError("only http/https URLs are allowed")
    host = (parsed.hostname or "").strip().strip("[]").lower()
    if not host:
        raise ValueError("URL host is required")
    # 企业 VPC 专属域通常解析到公司内网，不能按公网目标拒绝；只放行
    # QD_CN_VPC_ENDPOINT 推导出的固定主机。
    if is_configured_vpc_host(host):
        return url
    if host == "localhost" or host.endswith(".localhost") or host.endswith(".local"):
        if not allow_local:
            raise ValueError("requests to localhost are not allowed")
        return url
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    if literal is not None:
        if _host_boundary_violation(literal, allow_local):
            raise ValueError(
                "requests to private/reserved address %s are not allowed" % literal)
        return url
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    use_cache = (not allow_local and host in _OFFICIAL_QODER_HOSTS
                 and socket.getaddrinfo is _ORIG_GETADDRINFO)
    if use_cache:
        with _DNS_PUBLIC_CACHE_LOCK:
            exp_ts = _DNS_PUBLIC_CACHE.get((host, port), 0.0)
        if exp_ts > time.monotonic():
            return url
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise ValueError("cannot resolve URL host %r: %s" % (host, exc)) from exc
    addrs = []
    for info in infos:
        addr = str(info[4][0]).strip("[]")
        try:
            addrs.append(ipaddress.ip_address(addr))
        except ValueError:
            raise ValueError("URL host resolved to a non-IP address: %r" % addr)
    if addrs and all(_is_fake_ip(ip) for ip in addrs):
        if use_cache:
            with _DNS_PUBLIC_CACHE_LOCK:
                _DNS_PUBLIC_CACHE[(host, port)] = time.monotonic() + _DNS_PUBLIC_CACHE_TTL
        return url  # fake-IP DNS：真实 IP 不可见，名称级校验已通过
    for ip in addrs:
        if _host_boundary_violation(ip, allow_local):
            raise ValueError(
                "requests to private/reserved address %s are not allowed" % ip)
    if use_cache and addrs:
        with _DNS_PUBLIC_CACHE_LOCK:
            _DNS_PUBLIC_CACHE[(host, port)] = time.monotonic() + _DNS_PUBLIC_CACHE_TTL
    return url


def _retryable(exc):
    """Transient network faults worth another attempt (TLS resets, timeouts, DNS, 5xx)."""
    if isinstance(exc, ssl.SSLError):
        return True
    if isinstance(exc, urllib.error.HTTPError):
        return exc.code >= 500
    if isinstance(exc, urllib.error.URLError):
        return True
    if isinstance(exc, ValueError):
        if isinstance(getattr(exc, "__cause__", None), socket.gaierror):
            return True
        if str(exc).lower().startswith("cannot resolve url host "):
            return True
        return False
    if isinstance(exc, (TimeoutError, ConnectionResetError, ConnectionAbortedError, OSError)):
        return True
    return False


# ---------------------------------------------------------------------------
# 出站代理策略（#27）：**只看环境变量，忽略 Windows 注册表；每请求现读、不固化**。
# ---------------------------------------------------------------------------
# 背景（Windows 实测根因）：urllib 的 getproxies() 在环境变量缺失时会回退读
# WinINET 注册表（Internet Settings 的 ProxyEnable/ProxyServer）；而**默认
# opener 在进程首次请求时就固化了当时的代理配置**。后果：网关启动时系统代理
# 开着（如 Clash 127.0.0.1:7897），之后用户关掉代理工具 -> 长驻进程仍去连那个
# 已无人监听的端口（WinError 10061），token 刷新与全部模型调用全挂到重启。
#
# 本仓策略（一句话）：显式设置了 HTTPS_PROXY / HTTP_PROXY / ALL_PROXY（任一
# 大小写）-> 走该代理；**没设 -> 直连**（不回退注册表）。每请求现读环境变量、
# 现建 opener——没有「首次请求固化」，用户中途开关代理立即生效。
#
# 依赖系统代理才能上网的用户：设 HTTPS_PROXY=http://127.0.0.1:7897 即可恢复
# （docs/deployment.md「出口代理」节有完整说明）；TUN / fake-ip 型代理（Clash
# 等）在网络层透明转发，无需任何设置。
_PROXY_SCHEMES = (("https", ("HTTPS_PROXY", "https_proxy")),
                  ("http", ("HTTP_PROXY", "http_proxy")),
                  ("all", ("ALL_PROXY", "all_proxy")))


def _proxy_map_from_env():
    """只从环境变量收集代理映射（http/https；ALL_PROXY 落到两者）。

    刻意**不调用** urllib.getproxies()——它在 Windows 上会回退读注册表，
    那正是 #27 的根因路径。没有环境变量 -> {}（直连）。
    """
    out = {}
    for scheme, keys in _PROXY_SCHEMES:
        for key in keys:
            value = (os.environ.get(key) or "").strip()
            if value:
                out[scheme] = value
                break
    all_proxy = out.pop("all", "")
    if all_proxy:
        out.setdefault("https", all_proxy)
        out.setdefault("http", all_proxy)
    return out


_GLOBAL_PROXY_LOCK = threading.Lock()
_GLOBAL_PROXY_CFG = {"mode": "env", "url": ""}
_SYS_PROXY_CACHE = {"ts": 0.0, "map": {}}
_SYS_PROXY_CACHE_TTL = 2.0


def _parse_windows_proxy_server(server):
    """把 Windows Internet Settings 的 ProxyServer 字符串解析为 http/https 代理映射。"""
    raw = str(server or "").strip()
    if not raw:
        return {}
    out = {}
    if "=" in raw:
        for seg in raw.split(";"):
            s = seg.strip()
            if not s or "=" not in s:
                continue
            proto, val = s.split("=", 1)
            proto = proto.strip().lower()
            val = val.strip()
            if proto in ("http", "https") and val:
                if "://" not in val:
                    val = "http://" + val
                norm, err = validate_proxy_url(val)
                if not err and norm not in ("", "direct"):
                    out[proto] = norm
        if "https" in out and "http" not in out:
            out["http"] = out["https"]
        elif "http" in out and "https" not in out:
            out["https"] = out["http"]
        return out
    val = raw if "://" in raw else ("http://" + raw)
    norm, err = validate_proxy_url(val)
    if err or norm in ("", "direct"):
        return {}
    return {"http": norm, "https": norm}


def read_system_proxy_map(force=False):
    """按需读取 Windows 系统代理配置（仅在显式启用 system 模式或面板展示时调用）。"""
    if os.name != "nt":
        return {}
    now = time.monotonic()
    with _GLOBAL_PROXY_LOCK:
        if not force and (now - _SYS_PROXY_CACHE["ts"]) < _SYS_PROXY_CACHE_TTL:
            return dict(_SYS_PROXY_CACHE["map"])
    result = {}
    try:
        import winreg
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Internet Settings",
        ) as rk:
            enabled, _ = winreg.QueryValueEx(rk, "ProxyEnable")
            if int(enabled or 0):
                server, _ = winreg.QueryValueEx(rk, "ProxyServer")
                result = _parse_windows_proxy_server(server)
    except Exception:
        result = {}
    with _GLOBAL_PROXY_LOCK:
        _SYS_PROXY_CACHE["ts"] = now
        _SYS_PROXY_CACHE["map"] = dict(result)
    return dict(result)


def set_global_proxy_config(mode="env", url=""):
    """更新进程内生效的全局出站代理策略（立即生效，无需重启）。"""
    m = str(mode or "env").strip().lower()
    if m not in ("env", "direct", "system", "custom"):
        m = "env"
    u = str(url or "").strip()
    if u:
        if "://" not in u and m == "custom":
            u = "http://" + u
        norm, err = validate_proxy_url(u)
        u = "" if (err or norm == "direct") else norm
    if m == "custom" and not u:
        m = "env"
    with _GLOBAL_PROXY_LOCK:
        _GLOBAL_PROXY_CFG["mode"] = m
        _GLOBAL_PROXY_CFG["url"] = u
        _SYS_PROXY_CACHE["ts"] = 0.0
    return {"mode": m, "url": u}


def get_global_proxy_config():
    """返回当前生效的全局出站代理策略副本。"""
    with _GLOBAL_PROXY_LOCK:
        return dict(_GLOBAL_PROXY_CFG)


def effective_global_proxy_map(mode=None, url=None, force_system=False):
    """计算当前（或指定候选）全局出站代理映射：

    - mode='env'（默认）: 严格遵守 #27，只读 HTTPS_PROXY/HTTP_PROXY/ALL_PROXY，不读注册表；
    - mode='direct'     : 强制直连（忽略环境变量代理）；
    - mode='system'     : 跟随系统代理（Windows 实时读注册表；未开启时回退环境变量）；
    - mode='custom'     : 使用面板配置的固定 HTTP/HTTPS 代理 URL。
    """
    if mode is None:
        cfg = get_global_proxy_config()
        m = cfg["mode"]
        u = cfg["url"]
    else:
        m = str(mode or "env").strip().lower()
        u = str(url or "").strip()
    if m == "direct":
        return {}
    if m == "custom":
        if not u:
            return {}
        if "://" not in u:
            u = "http://" + u
        norm, err = validate_proxy_url(u)
        if err or norm in ("", "direct"):
            return {}
        return {"http": norm, "https": norm}
    if m == "system":
        sys_map = read_system_proxy_map(force=force_system)
        if sys_map:
            return sys_map
        return _proxy_map_from_env()
    return _proxy_map_from_env()


class _VpcRedirectHandler(urllib.request.HTTPRedirectHandler):
    """VPC 请求只允许在本实例的 HTTPS 默认端口之间重定向。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        source = urllib.parse.urlsplit(req.full_url)
        if is_configured_vpc_host(source.hostname):
            target = urllib.parse.urlsplit(newurl)
            try:
                allowed = (target.scheme == "https"
                           and target.port in (None, 443)
                           and target.username is None and target.password is None
                           and any(source.hostname in group and target.hostname in group
                                   for group in _configured_vpc_groups()))
            except ValueError:
                allowed = False
            if not allowed:
                raise urllib.error.HTTPError(req.full_url, code,
                                             "VPC redirect outside configured instance",
                                             headers, fp)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def validate_proxy_url(raw):
    """校验账号级代理 URL，返回 (规范化值, 错误说明)。"""
    return qoder_net_policy.validate_http_proxy_url(
        raw, allow_direct=True, default_http_scheme=False, zh_errors=False
    )


def sanitize_proxy_url(raw):
    """脱敏代理 URL（隐藏密码与 query/path），用于日志和面板展示。"""
    return qoder_net_policy.mask_proxy_url(
        raw, invalid_placeholder="<invalid-proxy>", allow_direct=True
    )


ENCRYPTED_ACCOUNT_FIELDS = ("accessToken", "refreshToken", "personalToken")


def encrypt_accounts_enabled():
    """QD_ENCRYPT_ACCOUNTS=1 时，落盘 accounts/*.json 用 Windows DPAPI 加密凭证字段。"""
    return qoder_net_policy.env_bool("QD_ENCRYPT_ACCOUNTS", default=False)


_ACCOUNT_PROXY_CTX = threading.local()


class _AccountProxyScope(object):
    """线程局部账号代理作用域：让账号名下所有 http_json 调用走同一代理。"""

    def __init__(self, account):
        self._account = account
        self._prev = None

    def __enter__(self):
        self._prev = getattr(_ACCOUNT_PROXY_CTX, "proxy_map", None)
        _ACCOUNT_PROXY_CTX.proxy_map = self._account.effective_proxy_map()
        return _ACCOUNT_PROXY_CTX.proxy_map

    def __exit__(self, *exc):
        _ACCOUNT_PROXY_CTX.proxy_map = self._prev
        return False


def account_proxy_scope(account):
    return _AccountProxyScope(account)


def _validate_effective_proxy_map(proxies):
    """Fail closed before opening any socket if a proxy map carries an unsupported scheme."""
    for target_scheme, proxy_raw in (proxies or {}).items():
        val = str(proxy_raw or "").strip()
        if not val:
            continue
        parsed = urllib.parse.urlsplit(val if "://" in val else ("http://" + val))
        pscheme = (parsed.scheme or "").lower()
        if pscheme == "https":
            raise urllib.error.URLError(
                "unsupported proxy scheme 'https' for %s proxy "
                "(stdlib sends CONNECT and proxy credentials in cleartext before TLS; "
                "use http:// proxy instead)" % target_scheme
            )
        if pscheme != "http":
            raise urllib.error.URLError(
                "unsupported proxy scheme %r for %s proxy (only http:// is supported)"
                % (pscheme or "", target_scheme)
            )


def _opener_for_request(*, follow_redirects=True, proxy_map=None):
    """每请求现建 opener：代理 = 显式 proxy_map > 账号线程作用域 > 全局环境变量（空 = 直连）。

    「现建」是对 #27 固化行为的修复——默认 opener（urllib.request.urlopen）
    首次使用时缓存代理配置；本函数让每次请求看到的环境变化立即生效。
    """
    if proxy_map is None:
        scoped = getattr(_ACCOUNT_PROXY_CTX, "proxy_map", None)
        proxies = effective_global_proxy_map() if scoped is None else dict(scoped)
    else:
        proxies = dict(proxy_map)
    _validate_effective_proxy_map(proxies)
    redirects = _VpcRedirectHandler() if follow_redirects else _NoRedirectHandler()
    return urllib.request.build_opener(urllib.request.ProxyHandler(proxies), redirects)


def upstream_clock_skew(timeout=4.0):
    """用上游 Date 头测本机时钟漂移（秒）。无鉴权、只发 HEAD、走代理感知 opener。

    issue #64：COSY 签名带时间戳，容器时钟漂移会直接 401；这是「容器里莫名失效」
    的常见原因，必须在启动自检里看得见。失败返回 None（fail-open）。
    """
    from email.utils import parsedate_to_datetime
    try:
        base = openapi_candidates("cn")[0]
        req = urllib.request.Request(base.rstrip("/") + "/", method="HEAD")
        with _opener_for_request().open(req, timeout=timeout) as resp:
            date_hdr = resp.headers.get("Date")
        if not date_hdr:
            return None
        return int(parsedate_to_datetime(date_hdr).timestamp() - time.time())
    except Exception:
        return None


def http_json(url, data=None, method=None, headers=None, timeout=30,
              retries=3, backoff=1.0, log=None, *, follow_redirects=True,
              proxy_map=None):
    """urlopen + json decode with retries. 所有 openapi 调用统一走这里。"""
    attempts = max(1, int(retries or 1))
    last = None
    for attempt in range(1, attempts + 1):
        try:
            validate_public_http_url(url)
            req = urllib.request.Request(
                url,
                data=data,
                method=method or ("POST" if data is not None else "GET"),
                headers=headers or {},
            )
            if proxy_map is None:
                opener = _opener_for_request(follow_redirects=follow_redirects)
            else:
                opener = _opener_for_request(follow_redirects=follow_redirects,
                                             proxy_map=proxy_map)
            with opener.open(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except Exception as exc:
            last = exc
            if attempt >= attempts or not _retryable(exc):
                break
            if log:
                log("network retry %d/%d after %s" % (attempt, attempts, exc))
            time.sleep(backoff * attempt)
    raise last


# ---------------------------------------------------------------------------
# Account
# ---------------------------------------------------------------------------
# issue #131-4：accounts/ 下与**系统文件/目录**同名的 uid 必须挡住 —— 否则
# 导入一个 uid="settings" 的账号会写进 accounts/settings.json，把面板密码摘要与
# API Key 列表整体覆盖（实测会导致默认密码 admin 重新可用、Key 全清）。
RESERVED_ACCOUNT_UIDS = frozenset({
    "settings", "machine_identity", "usage", "usage-summary",
    "scheduler", "state", "models-cache", "max-output-limits",
    "agent-state", "credits-source", "account-order", "active_realm",
    # Windows reserved device names (case-insensitive)
    "con", "prn", "aux", "nul",
    "com1", "com2", "com3", "com4", "com5", "com6", "com7", "com8", "com9",
    "lpt1", "lpt2", "lpt3", "lpt4", "lpt5", "lpt6", "lpt7", "lpt8", "lpt9",
})


def is_reserved_account_uid(uid):
    """该 uid 会不会撞上 accounts/ 里的系统文件或 Windows 保留设备名（issue #131-4）。"""
    low = str(uid or "").strip().lower()
    if not low:
        return False
    if low in RESERVED_ACCOUNT_UIDS:
        return True
    # 前缀撞车也要挡：models-cache-cn / usage-2026 之类同样是系统命名空间
    return any(low.startswith(prefix + "-") for prefix in (
        "models-cache", "max-output-limits", "usage"))


# Account check-in, campaign, credits methods and background refreshers live in qoder_account_quota.py.
from qoder_account_quota import (  # noqa: E402,F401
    AccountQuotaMixin,
    CreditsRefresher,
    CreditsUsageRefresher,
)


class Account(AccountQuotaMixin):
    def __init__(self, data, path=None):
        data = data or {}
        self.path = path
        self.uid = str(data.get("uid") or "")
        self.nickname = str(data.get("nickname") or "")
        # issue #69：账号备注（纯展示，不参与任何判定）
        self.note = str(data.get("note") or "")
        self.group = str(data.get("group") or "").strip()
        self.domain = str(data.get("domain") or "")
        self.realm = str(data.get("realm") or detect_realm_from_domain(self.domain))
        if self.realm not in REALM_CONFIGS:
            self.realm = "cn"
        self.vpc_source = "account"
        if "vpcEndpoint" in data:
            override = normalize_vpc_override(data["vpcEndpoint"])
        elif self.realm == "cn" and self.domain.lower().endswith("." + VPC_DOMAIN_SUFFIX):
            override = normalize_vpc_override(self.domain)
            self.vpc_source = "domain"
        else:
            override = None
        self.vpc_override = override
        cfg = realm_config_for(self.realm, override)
        self.vpc_endpoint = cfg.get("vpc_instance", "")
        if override is None:
            self.vpc_source = "default" if self.vpc_endpoint else "public"
        elif not override:
            self.vpc_source = "public"
        self.domain = cfg["domain"]
        with _VPC_LOCK:
            _VPC_ACCOUNTS.add(self)
        self.platform = str(data.get("platform") or "CLI")
        from qoder_sign import DPAPI_SECRET_PREFIX, unprotect_secret_str
        _raw_at = str(data.get("accessToken") or "")
        _raw_rt = str(data.get("refreshToken") or "")
        _raw_pt = str(data.get("personalToken") or "")
        self._encrypted_on_disk = any(
            s.startswith(DPAPI_SECRET_PREFIX) for s in (_raw_at, _raw_rt, _raw_pt)
        )
        self.access_token = unprotect_secret_str(_raw_at)
        self.refresh_token = unprotect_secret_str(_raw_rt)
        self.personal_token = unprotect_secret_str(_raw_pt)
        self.proxy_url, self.proxy_error = validate_proxy_url(data.get("proxyUrl"))
        self.expires_at = normalize_epoch(data.get("expiresAt"))
        self.added_at = data.get("addedAt") or time.time()
        self.source = str(data.get("source") or "oauth")
        self.enabled = data.get("enabled", True)
        self.last_error = str(data.get("lastError") or "")
        self.cooldown_until = float(data.get("cooldownUntil") or 0)
        # 按模型粒度的限流冷却：上游频控只针对单模型，不能拖垮整个账号。
        self.model_cooldowns = {}
        self.credits = data.get("credits") or None
        # #25-d：最近一次「不可信 quota 响应」的记录（含截断 raw 摘要）——
        # 供事后区分「上游真说超额」与「解析失败」（报告者最贵的教训）。
        self.last_quota_anomaly = data.get("lastQuotaAnomaly") or None
        # issue #43：使用驱动的余额刷新状态（**transient，不落盘**）——
        # 面板据此显示「待刷新 / 查询中 / 失败 + 最后成功时间」。
        self.credits_pending = False
        self.credits_refresh_state = "idle"     # idle|pending|refreshing|failed
        self.credits_refresh_error = ""
        self.credits_refresh_failures = 0
        self.credits_refresh_next = 0.0
        # issue #56：团队/企业账号的自用保护（并发闸门 + 最小间隔 + 客户端统计）。
        # 全部绑定到按 UID 共享的 _UidRuntimeState（内存态、不落盘），
        # 确保同 UID 重导入 / set_vpc 快照替换不会拆分刷新锁与并发租约边界。
        self._uid_runtime = _uid_runtime_for(self.uid)
        self._superseded = False
        # issue #40 后续：最近一次「上游返回全 0 退化体」的降级标记（面板显示 0*）
        self.credits_degraded = data.get("creditsDegraded") or None
        # ---- task-61：账号级预算护栏状态（默认全关；计数 None = 未知 -> fail-open）----
        self.reserve_credits = 0            # G1 余额地板（<=0 关）
        self.daily_token_limit = 0          # G2 当日 token 总额（<=0 关）
        self.daily_tokens_today = None      # None = 未折叠 -> 放行
        self.daily_credit_limit = 0         # G3 当日 credit 总额（<=0 关）
        self.daily_credits_today = None
        self.model_daily_token_limit = 0    # G4 单模型当日 token（<=0 关）
        self.model_daily_tokens = {}        # {model: tokens}
        self._daily_usage_day = ""          # 当日计数所属自然日（YYYY-MM-DD，用于跨日安全清零）
        self.free_models = frozenset()      # 目录 is_free 名单（与守卫同批推送，R3）
        self.expiring_window_days = 0       # R7：即将过期窗口（天），默认 0 = 关
        self.balance_until = 0.0            # 402 停放（时钟 = UTC+8 每日 10:00，R5）
        self.balance_reason = ""
        # task-74 失败治理三族（运行期状态，重启重置）：
        self.soft_streak = 0                # 连续软限流（429）计数，喂 cooldown_until
        self.fails = 0                      # 连续硬失败计数（喂熔断）
        self.degrade_count = 0              # 连续未知失败计数
        self.breaker_until = 0.0            # 硬错误熔断窗口截止（ready() 会挡）
        self.degrade_until = 0.0            # 未知错误降权窗口截止（不挡 ready）
        self.plan = str(data.get("plan") or "")
        self.last_checkin = data.get("lastCheckin") or None
        # 面板展示：最近一次积分变化（签到 +100 / 消耗 -35）与时间
        self.last_credits_delta = data.get("lastCreditsDelta")
        try:
            self.last_credits_delta_at = float(data.get("lastCreditsDeltaAt") or 0)
        except (TypeError, ValueError):
            self.last_credits_delta_at = 0.0
        # issue #102：禁用只表示「不接推理流量」，不等于「不签到」。
        # 默认关闭 = 维持历史行为（禁用即全停）。
        self.checkin_when_disabled = bool(data.get("checkinWhenDisabled"))
        self._credit_usage_cache = None   # (ts, payload) 官方积分消耗
        self._achievements_cache = None   # (ts, payload) 已获成就
        # 已领取活动的兑换码（如「奶茶免单卡」REDEMPTION_CODE）：活动只发一次，
        # 必须落盘持久化，否则网关重启后用户就找不回兑换码了。
        self.campaign_codes = dict(data.get("campaignCodes") or {})
        # 被"同人已领取"挡下的活动 -> 冷却截止时间戳。服务端按"人"去重（同机器/
        # 同身份多账号共用一张），被挡后反复重试没有意义，只会刷日志。
        self.campaign_blocked_until = dict(data.get("campaignBlockedUntil") or {})
        self.user_type = str(data.get("userType") or "") or DEFAULT_USER_TYPE
        self.organization_id = str(data.get("organizationId") or "")
        self.organization_name = str(data.get("organizationName") or "")
        _org_tags = data.get("organizationTags")
        if _org_tags is None:
            _org_tags = data.get("organization_tags")
        if isinstance(_org_tags, (list, tuple)):
            self.organization_tags = [str(t).strip() for t in _org_tags if str(t or "").strip()]
        elif isinstance(_org_tags, str) and _org_tags.strip():
            self.organization_tags = [t.strip() for t in _org_tags.split(",") if t.strip()]
        else:
            self.organization_tags = []
        # 签到能力：None=未探测 / True=接口存在 / False=接口不存在（404）。
        # 运行时探测而非按区域硬编码——官方随时可能在任一区域增删活动接口。
        self._checkin_cap = None
        self._checkin_cap_reason = ""
        self._checkin_cap_at = 0.0
        # 最近一次 campaign 平台状态快照（/sash/api/v1/me/campaigns）
        self.campaign_status = None
        # 活动列表短缓存 (at, payload)：该请求约 1–4 秒（上游最慢的一环），
        # 看板切换视图/账号会连续取，缓存后由"领取动作"显式失效。
        self._campaigns_cache = None
        # 活动平台用的机器身份来源：runtime-info(官方原生桥) / derived(派生回退)
        self.machine_identity_source = "derived"
        # 最近一次 desktop_headers() 实际是否携带 cosy-machine* 头：
        # native / omitted（未构造过时按 omitted 保守处理）；与身份来源正交
        self.machine_headers_state = MACHINE_HEADERS_OMITTED

    # -- 持久化 ------------------------------------------------------------
    def realm_config(self):
        return realm_config_for(self.realm, self.vpc_override)

    def endpoint_scope(self):
        cfg = self.realm_config()
        return (self.realm + ":vpc:" + cfg["vpc_instance"]
                if cfg.get("vpc_instance") else self.realm)

    def _credits_source_allowed(self, host):
        cfg = self.realm_config()
        if cfg.get("vpc_instance"):
            return host in (cfg["openapi"], cfg["website"])
        name = (urllib.parse.urlsplit(host).hostname or "").lower()
        return not name.endswith("." + VPC_DOMAIN_SUFFIX)

    # -- 按 UID 共享的运行期锁与租约属性 ----------------------------------
    def _ensure_uid_runtime(self):
        rt = getattr(self, "_uid_runtime", None)
        if rt is None:
            rt = _uid_runtime_for(getattr(self, "uid", ""))
            self._uid_runtime = rt
        return rt

    @property
    def _refresh_lock(self):
        return self._ensure_uid_runtime().refresh_lock

    @_refresh_lock.setter
    def _refresh_lock(self, value):
        self._ensure_uid_runtime().refresh_lock = value

    @property
    def _state_lock(self):
        return self._ensure_uid_runtime().state_lock

    @property
    def _team_lock(self):
        return self._ensure_uid_runtime().team_lock

    @_team_lock.setter
    def _team_lock(self, value):
        rt = self._ensure_uid_runtime()
        rt.team_lock = value
        rt.team_cond = threading.Condition(value) if value is not None else None

    @property
    def _team_cond(self):
        return self._ensure_uid_runtime().team_cond

    @_team_cond.setter
    def _team_cond(self, value):
        self._ensure_uid_runtime().team_cond = value

    @property
    def team_leases(self):
        return self._ensure_uid_runtime().team_leases

    @team_leases.setter
    def team_leases(self, value):
        rt = self._ensure_uid_runtime()
        if isinstance(value, dict):
            rt.team_leases.clear()
            rt.team_leases.update(value)
            for k in list(rt.team_leases_mono):
                if k not in rt.team_leases:
                    rt.team_leases_mono.pop(k, None)
        else:
            rt.team_leases = value

    @property
    def team_soft_leases(self):
        return self._ensure_uid_runtime().team_soft_leases

    @team_soft_leases.setter
    def team_soft_leases(self, value):
        rt = self._ensure_uid_runtime()
        if isinstance(value, dict):
            rt.team_soft_leases.clear()
            rt.team_soft_leases.update(value)
            for k in list(rt.team_soft_leases_mono):
                if k not in rt.team_soft_leases:
                    rt.team_soft_leases_mono.pop(k, None)
        else:
            rt.team_soft_leases = value

    @property
    def _team_leases_mono(self):
        return self._ensure_uid_runtime().team_leases_mono

    @property
    def _team_soft_leases_mono(self):
        return self._ensure_uid_runtime().team_soft_leases_mono

    @property
    def team_last_start(self):
        return self._ensure_uid_runtime().team_last_start

    @team_last_start.setter
    def team_last_start(self, value):
        self._ensure_uid_runtime().team_last_start = value

    @property
    def _team_last_start_mono(self):
        return self._ensure_uid_runtime().team_last_start_mono

    @_team_last_start_mono.setter
    def _team_last_start_mono(self, value):
        self._ensure_uid_runtime().team_last_start_mono = value

    @property
    def team_client_ips(self):
        return self._ensure_uid_runtime().team_client_ips

    @team_client_ips.setter
    def team_client_ips(self, value):
        rt = self._ensure_uid_runtime()
        if isinstance(value, dict):
            rt.team_client_ips.clear()
            rt.team_client_ips.update(value)
        else:
            rt.team_client_ips = value

    def to_dict(self):
        with self._state_lock:
            out = {
                "uid": self.uid,
                "nickname": self.nickname,
                "group": self.group,
                "domain": self.domain,
                "realm": self.realm,
                "vpcEndpoint": self.vpc_override,
                "platform": self.platform,
                "accessToken": self.access_token,
                "refreshToken": self.refresh_token,
                "personalToken": self.personal_token,
                "expiresAt": self.expires_at,
                "addedAt": self.added_at,
                "source": self.source,
                "enabled": self.enabled,
                "lastError": self.last_error,
                "cooldownUntil": self.cooldown_until,
                "credits": self.credits,
                "lastQuotaAnomaly": self.last_quota_anomaly,
                "creditsDegraded": self.credits_degraded,
                "plan": self.plan,
                "lastCheckin": self.last_checkin,
                "lastCreditsDelta": self.last_credits_delta,
                "lastCreditsDeltaAt": self.last_credits_delta_at,
                "checkinWhenDisabled": bool(self.checkin_when_disabled),
                "campaignCodes": dict(self.campaign_codes or {}),
                "campaignBlockedUntil": dict(self.campaign_blocked_until or {}),
                "userType": self.user_type,
                "organizationId": self.organization_id,
                "organizationName": self.organization_name,
                "note": self.note,
            }
            if self.organization_tags:
                out["organizationTags"] = list(self.organization_tags)
            if self.proxy_url:
                out["proxyUrl"] = self.proxy_url
            return out

    def set_proxy(self, raw):
        """设置并校验账号独立代理；非法时抛 ValueError（不修改原值）。"""
        norm, err = validate_proxy_url(raw)
        if err:
            raise ValueError(err)
        with self._state_lock:
            self.proxy_url = norm
            self.proxy_error = ""
            return self.proxy_url

    def effective_proxy_map(self):
        """返回该账号生效的代理映射；配置非法时 fail-closed 抛错（绝不静默直连）。"""
        if self.proxy_error:
            raise ValueError("invalid account proxy (fail-closed): %s" % self.proxy_error)
        if self.proxy_url == "direct":
            return {}
        if self.proxy_url:
            return {"http": self.proxy_url, "https": self.proxy_url}
        return effective_global_proxy_map()

    def inference_eligible(self):
        """能否接推理流量：启用 + 有凭证 + 代理配置合法（非法代理 fail-closed 拒选）。"""
        if self.proxy_error:
            return False
        return bool(self.enabled and self.access_token)

    def checkin_eligible(self):
        """能否参与签到/领福利（issue #102）。

        与推理口径解耦：只要凭证在，禁用账号也可以照常签到（账号级白拿的
        每日奖励），前提是该账号显式打开了「暂停期间仍签到」。
        凭证失效（无 access_token）或代理配置非法（fail-closed）一律不参与。
        """
        if not self.access_token or self.proxy_error:
            return False
        return bool(self.enabled or self.checkin_when_disabled)

    def is_team(self):
        """是否团队 / 企业账号（issue #90）。

        判定与 proxy 侧 _is_team_account 同源，优先级：
          1. userinfo 里带 organization_id / organization_name（OAuth 登录即有）；
          2. userType 含 team / enterprise（PAT 导入等路径）；
          3. 额度快照里有组织共享池（orgResourcePackage 等）。
        三者任一命中即算——企业号即使 userType 是个人风格，只要挂了组织就算。
        """
        if str(self.organization_id or "").strip() or \
                str(self.organization_name or "").strip():
            return True
        ut = str(self.user_type or "").lower()
        if "team" in ut or "enterprise" in ut:
            return True
        cred = self.credits if isinstance(self.credits, dict) else {}
        shared = cred.get("shared")
        if isinstance(shared, dict) and (shared.get("size") or shared.get("unlimited")):
            return True
        for pkg in cred.get("packages") or []:
            if isinstance(pkg, dict) and pkg.get("name") == "共享额度":
                return True
        return False

    def org_label(self):
        """企业/组织展示名（面板徽标用；没有组织返回空串）。"""
        name = str(self.organization_name or "").strip()
        if name:
            return name
        oid = str(self.organization_id or "").strip()
        return ("org " + oid[:8]) if oid else ""

    def public(self):
        exp = self.expires_at
        return {
            "uid": self.uid,
            "nickname": self.nickname or (self.uid[:8] if self.uid else "?"),
            "group": self.group,
            "domain": self.domain,
            "realm": self.realm,
            "vpcEndpoint": self.vpc_endpoint,
            "vpcOverride": self.vpc_override,
            "vpcSource": self.vpc_source,
            "platform": self.platform,
            "enabled": bool(self.enabled),
            "source": self.source,
            "tokenFamily": token_family(self),
            "expiresAt": exp,
            "expiresIn": _human_delta(exp - time.time()) if exp else None,
            "hasRefreshToken": bool(self.refresh_token),
            "hasPAT": bool(self.personal_token),
            "lastError": self.last_error,
            "inCooldown": self.cooldown_until > time.time(),
            "cooldownFor": round(max(0.0, self.cooldown_until - time.time())) or None,
            "addedAt": self.added_at,
            "file": os.path.basename(self.path) if self.path else None,
            "credits": self.credits,
            # issue #43：余额新鲜度（面板显示「最后成功查询时间 + 刷新状态」）
            "creditsUpdatedAt": (self.credits.get("updated_at")
                                 if isinstance(self.credits, dict) else None),
            "creditsUpdatedIso": (self.credits.get("updated_iso")
                                  if isinstance(self.credits, dict) else None),
            "creditsRefreshState": self.credits_refresh_state,
            "creditsRefreshError": self.credits_refresh_error,
            "creditsPending": bool(self.credits_pending),
            "creditsDegraded": self.credits_degraded,
            # task-61 护栏状态（面板三态：没开 / 开了但未知 / 已超额）
            "reserveCredits": self.reserve_credits,
            "reserveBlocked": self.reserve_blocked(),
            "dailyTokenLimit": self.daily_token_limit,
            "dailyTokensToday": self.daily_tokens_today,
            "dailyLimitBlocked": self.daily_limit_blocked(),
            "dailyCreditLimit": self.daily_credit_limit,
            "dailyCreditsToday": self.daily_credits_today,
            "creditLimitReached": self.credit_limit_reached(),
            "modelTokenBlocked": sorted(self.blocked_model_names()),
            "freeModelCount": len(self.free_models or ()),
            "expiringWindowDays": self.expiring_window_days,
            "expiringSoonDays": self.soonest_expiring_days(),
            "inExpiringWindow": self.in_expiring_window(),
            "balanceParked": self.balance_until > time.time(),
            "balanceUntil": self.balance_until or None,
            "softStreak": int(self.soft_streak),
            "breakerFor": round(max(0.0, self.breaker_until - time.time())) or None,
            "degradeFor": round(max(0.0, self.degrade_until - time.time())) or None,
            "plan": self.plan,
            "lastCheckin": self.last_checkin,
            # 运行时探测：None=未探测（照常尝试）/ True / False（本区域无接口）
            "canCheckin": self.can_checkin(),
            "isTeam": self.is_team(),
            "orgLabel": self.org_label(),
            "checkedInToday": self._checkin_stamped_today(),
            "lastCheckinDate": str(self.last_checkin or "")[:10],
            "lastCreditsDelta": self.last_credits_delta,
            "lastCreditsDeltaAt": self.last_credits_delta_at,
            "checkinWhenDisabled": bool(self.checkin_when_disabled),
            "checkinCapability": ("unknown" if self.checkin_capability()[0] is None
                                  else ("available" if self.checkin_capability()[0]
                                        else "not_found")),
            "checkinReason": self.checkin_capability()[1],
            "userType": self.user_type,
            "machineId": derive_id(self.uid, "machine"),
            "sessionId": derive_id(self.uid, "session"),
            # issue #74：#69 只给 to_dict（写文件/导出）加了 note，public()
            # （面板 /accounts 的数据源）漏了——保存后当场能看见，15 秒后
            # 轮询覆盖就消失。纯展示字段，加进来没有副作用。
            "note": self.note,
            "proxyUrl": sanitize_proxy_url(self.proxy_url),
            "proxyError": self.proxy_error,
        }

    def save(self, directory, *, encrypt=None):
        base = Path(directory).resolve()
        base.mkdir(parents=True, exist_ok=True)
        safe_uid = re.sub(r"[^A-Za-z0-9_-]", "_", str(self.uid or "")).strip("_ ")
        if is_reserved_account_uid(safe_uid):
            # 双重防线：即使上游没拦住，落盘这一步也不许覆盖系统文件。
            raise ValueError("reserved account uid: %r" % safe_uid)
        name = (safe_uid or uuid.uuid4().hex) + ".json"
        path = base / name
        tmp = base / (name + ".tmp")
        if not (path.is_relative_to(base) and tmp.is_relative_to(base)):
            raise ValueError("invalid path for account save")
        # 并发保护：快照生成与加密全部移入 _SAVE_LOCK（配合 _state_lock 保证字段一致），
        # 防止锁外构造的旧快照在取得锁后逻辑覆盖已落盘的新凭证或停用状态；
        # 同时拒绝已失效（被删除/替换/VPC 取代）的旧对象写回磁盘。
        with _SAVE_LOCK:
            if getattr(self, "_superseded", False):
                return str(path)  # obsolete/deleted account cannot overwrite disk state
            with self._state_lock:
                payload = self.to_dict()
            use_enc = (
                (encrypt_accounts_enabled() or bool(getattr(self, "_encrypted_on_disk", False)))
                if encrypt is None else bool(encrypt)
            )
            if use_enc:
                from qoder_sign import protect_secret_str
                for field in ENCRYPTED_ACCOUNT_FIELDS:
                    val = payload.get(field)
                    if val:
                        payload[field] = protect_secret_str(val)
            fd, tmp_str = tempfile.mkstemp(prefix=name + ".", suffix=".tmp", dir=str(base))
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    fh.write(json.dumps(payload, ensure_ascii=False, indent=2))
                    fh.flush()
                    try:
                        os.fsync(fh.fileno())
                    except OSError:
                        pass
                try:
                    os.chmod(tmp_str, 0o600)
                except OSError:
                    pass
                os.replace(tmp_str, path)
            except Exception:
                try:
                    os.remove(tmp_str)
                except OSError:
                    pass
                raise
            self._encrypted_on_disk = bool(use_enc)
            self.path = str(path)
        return self.path

    def delete(self):
        with _SAVE_LOCK:
            self._superseded = True
            target = self.path
            self.path = None
            if target and os.path.exists(target):
                os.remove(target)

    # -- 健康与冷却 --------------------------------------------------------
    def ready(self, model=None, allow_refresh=True):
        if not self.enabled or not self.access_token or self.proxy_error:
            return False
        if self.cooldown_until > time.time():
            return False
        if model and self.model_cooldowns.get(model, 0.0) > time.time():
            return False
        # ---- task-61：账号级预算护栏（纯内存读，无网络分支；R1）----
        if self.balance_until > time.time():       # 402 停放（UTC+8 10:00 解封）
            return False
        if self.breaker_until > time.time():       # task-74 硬错误熔断窗口（自动恢复）
            return False
        if self.reserve_blocked():                 # G1 余额地板
            return False
        if self.daily_limit_blocked():             # G2 当日 token 总额
            return False
        if self.credit_limit_blocked(model):       # G3 当日 credit（free 豁免）
            return False
        if self.model_token_limit_blocked(model):  # G4 单模型当日 token
            return False
        # ---- 护栏结束（下面才是 token 过期 -> refresh 的最后手段）----
        exp = self.expires_at
        if not exp:
            return True
        remaining = exp - time.time()
        if remaining > 240:          # 剩余 >4 分钟直接用（jt- 24h / dt- 30d）
            return True
        if not allow_refresh:
            return remaining > 0
        if remaining > 0:
            if self.refresh(min_valid_secs=240):
                return True
            if not self.enabled:
                return False
            return (self.expires_at or 0) > time.time()
        return bool(self.refresh(min_valid_secs=240))

    # -- 账号级预算护栏（task-61，全部纯内存读）------------------------------
    def reserve_blocked(self):
        """G1 余额地板：remain <= reserve 即停（含等号）。三道短路 -> 放行。"""
        reserve = self.reserve_credits
        if not reserve or reserve <= 0:
            return False
        cred = self.credits
        if not isinstance(cred, dict):
            return False
        # issue #39：团队账号「套餐已用满 + 共享池仍有余额」按有效余额判定，
        # 否则共享额度白有、账号被误停。
        if shared_unlimited(cred):
            # issue #67：组织共享池 cap=-1（不设上限）——地板护栏不该拦，
            # 而且必须是**显式**语义，不能靠「数字很大所以碰巧没触发」。
            return False
        remain = effective_remain(cred)
        if remain is None:
            return False
        try:
            return int(float(remain)) <= int(reserve)
        except (TypeError, ValueError):
            return False

    def _daily_usage_stale(self):
        day = getattr(self, "_daily_usage_day", "")
        return bool(day) and day != time.strftime("%Y-%m-%d")

    def note_daily_usage(self, tokens=0, credit=0.0, model=None, day=None):
        """Record an incremental same-day usage update in memory so daily guards fire immediately."""
        today = str(day or time.strftime("%Y-%m-%d"))[:10]
        try:
            t = max(0, int(tokens or 0))
        except (TypeError, ValueError):
            t = 0
        try:
            c = max(0.0, float(credit or 0.0))
        except (TypeError, ValueError):
            c = 0.0
        mkey = _canonical_usage_model_key(model, realm=self.realm) if model else ""
        with _QUOTA_LOCK:
            if self._daily_usage_day and self._daily_usage_day != today:
                self.daily_tokens_today = 0
                self.daily_credits_today = 0.0
                self.model_daily_tokens = {}
            self._daily_usage_day = today
            self.daily_tokens_today = int(self.daily_tokens_today or 0) + t
            self.daily_credits_today = round(float(self.daily_credits_today or 0.0) + c, 6)
            if mkey and t > 0:
                if not isinstance(self.model_daily_tokens, dict):
                    self.model_daily_tokens = {}
                self.model_daily_tokens[mkey] = int(self.model_daily_tokens.get(mkey) or 0) + t

    def daily_limit_blocked(self):
        """G2 当日 token 总额。计数 None = 未折叠 -> fail-open（R2）。"""
        limit = self.daily_token_limit
        if not limit or limit <= 0 or self._daily_usage_stale():
            return False
        used = self.daily_tokens_today
        if used is None:
            return False
        try:
            return int(used) >= int(limit)
        except (TypeError, ValueError):
            return False

    def model_is_free(self, model):
        """目录 is_free 名单命中（空 model 恒 False）。"""
        return bool(model) and model in (self.free_models or ())

    def credit_limit_reached(self):
        """G3a 当日 credit 总额（账号级事实，与模型无关）。"""
        limit = self.daily_credit_limit
        if not limit or limit <= 0 or self._daily_usage_stale():
            return False
        used = self.daily_credits_today
        if used is None:
            return False
        try:
            return float(used) >= float(limit)
        except (TypeError, ValueError):
            return False

    def credit_limit_blocked(self, model=None):
        """G3 当日 credit 的模型感知包装：额度爆了免费模型照跑（唯一反向条件）。"""
        if not model or self.model_is_free(model):
            return False
        return self.credit_limit_reached()

    def model_token_limit_blocked(self, model=None):
        """G4 单模型当日 token 额（按规范模型键汇总与查表，防别名/大小写/前缀绕过）。"""
        limit = self.model_daily_token_limit
        if not limit or limit <= 0 or not model or self._daily_usage_stale():
            return False
        per = self.model_daily_tokens
        if not isinstance(per, dict) or not per:
            return False
        target = _canonical_usage_model_key(model, realm=self.realm)
        if not target:
            return False
        total = 0
        matched = False
        for k, v in list(per.items()):
            if k == target or k == model or _canonical_usage_model_key(k, realm=self.realm) == target:
                try:
                    total += int(v or 0)
                    matched = True
                except (TypeError, ValueError):
                    continue
        if not matched:
            return False
        try:
            return int(total) >= int(limit)
        except (TypeError, ValueError):
            return False

    def blocked_model_names(self):
        """当前超额的模型名集合（只服务日志：状态翻转才打印）。"""
        limit = self.model_daily_token_limit
        if not limit or limit <= 0 or self._daily_usage_stale() \
                or not isinstance(self.model_daily_tokens, dict):
            return set()
        agg = {}
        for name, used in list(self.model_daily_tokens.items()):
            mkey = _canonical_usage_model_key(name, realm=self.realm) or str(name)
            try:
                agg[mkey] = agg.get(mkey, 0) + int(used or 0)
            except (TypeError, ValueError):
                continue
        return {mkey for mkey, total in agg.items() if total >= int(limit)}

    @staticmethod
    def _is_sota_model(model):
        """判断模型是否属于 SOTA / 高阶模型（供专属积分包优先匹配使用）。"""
        m = str(model or "").strip().lower()
        if not m or m == "auto":
            return True
        if any(tok in m for tok in ("lite", "fast", "flash", "mini", "nano", "haiku")):
            return False
        return any(tok in m for tok in (
            "claude", "cmodel", "opus", "sonnet",
            "gpt-5", "gpt5", "gmodel", "o3", "o4",
            "gemini", "kmodel", "ultimate", "performance", "efficient",
            "deepseek-v4", "glm-5", "kimi-k2.5", "minimax-m2.5",
        ))

    def _package_matches_model(self, pkg, model):
        """判断单个积分包是否适用于目标模型，返回 (applicable, exclusive_bonus)。"""
        if not isinstance(pkg, dict):
            return False, False
        raw_models = (
            pkg.get("models")
            or pkg.get("exclusive_models")
            or pkg.get("applicable_models")
        )
        m_low = str(model or "").strip().lower()
        if isinstance(raw_models, (list, tuple)) and raw_models:
            if not m_low or m_low == "auto":
                return True, True
            cands = {m_low}
            try:
                ck = _canonical_usage_model_key(m_low, realm=self.realm)
                if ck:
                    cands.add(str(ck).strip().lower())
            except Exception:
                pass
            for pat in raw_models:
                p = str(pat or "").strip().lower()
                if not p:
                    continue
                if any(fnmatch.fnmatchcase(c, p) for c in cands):
                    return True, True
            return False, False

        kind = str(pkg.get("kind") or "").strip().lower()
        name_low = str(pkg.get("name") or "").strip().lower()
        is_exclusive = (kind == "sota" or "sota" in name_low or "专属" in name_low or "dedicated" in name_low)
        if is_exclusive:
            if not m_low or self._is_sota_model(m_low):
                return True, True
            return False, False
        return True, False

    def expiring_credit_summary(self, now=None, model=None):
        """汇总账号名下所有「还有余额、有限有效期」的积分包（兼容 packages 与 composition）。

        严格守卫：
          · 跳过 no_expiry / package_code == "enterprise" / is_expired / available=False / unlimited；
          · 跳过 remain <= 0、exp >= _EXPIRY_NEVER_EPOCH 或已过期 (days < 0)；
          · 绝不把响应顶层 expiresAt 映射到包级（保留 S1 E3 守卫）；
          · 当传入 model 时，过滤不匹配的专属包，并为命中的专属/SOTA 临期包标记 matched_exclusive。
        """
        cred = self.credits
        empty = {
            "soonest_days": None,
            "soonest_exclusive_days": None,
            "expiring_remain": 0,
            "exclusive_remain": 0,
            "matched_exclusive": False,
            "packages": [],
        }
        if not isinstance(cred, dict):
            return empty
        # Prefer canonical normalized composition (retains models/available/unlimited/package_code)
        # to avoid double-counting against legacy packages with different Chinese display names.
        comp_src = cred.get("composition")
        pkg_src = cred.get("packages")
        if isinstance(comp_src, list) and comp_src:
            sources = list(comp_src)
        elif isinstance(pkg_src, list) and pkg_src:
            sources = list(pkg_src)
        else:
            return empty

        now = now if now is not None else time.time()
        seen = set()
        items = []
        best = None
        best_excl = None
        expiring_remain = 0
        exclusive_remain = 0

        for pkg in sources:
            if not isinstance(pkg, dict):
                continue
            if pkg.get("no_expiry") or pkg.get("is_expired") or pkg.get("unlimited"):
                continue
            if pkg.get("available") is False:
                continue
            if str(pkg.get("package_code") or "").lower() == "enterprise":
                continue
            try:
                remain = float(pkg.get("remain") or 0)
            except (TypeError, ValueError):
                remain = 0.0
            if remain <= 0:
                continue

            # Always prefer dynamic (expires_at - now) over static snapshot days_left
            # so packages age accurately between credit refreshes.
            days = None
            exp_norm = None
            exp = pkg.get("expires_at")
            if exp is None:
                exp = pkg.get("expireAt")
            if exp is not None:
                try:
                    exp_f = float(exp)
                except (TypeError, ValueError):
                    exp_f = None
                if exp_f is not None:
                    if exp_f >= _EXPIRY_NEVER_EPOCH:
                        continue
                    exp_norm = int(round(exp_f))
                    days = (exp_f - now) / 86400.0
            if days is None:
                raw_days = pkg.get("days_left")
                if raw_days is None:
                    continue
                try:
                    days = float(raw_days)
                except (TypeError, ValueError):
                    continue
            if days <= 0:
                continue

            if model is not None:
                applicable, excl_bonus = self._package_matches_model(pkg, model)
                if not applicable:
                    continue
            else:
                _, excl_bonus = self._package_matches_model(pkg, None)

            dedup_key = (
                str(pkg.get("name") or "").strip(),
                int(remain),
                exp_norm if exp_norm is not None else round(days, 2),
            )
            if dedup_key in seen:
                continue
            seen.add(dedup_key)

            items.append({
                "name": str(pkg.get("name") or "额度"),
                "kind": str(pkg.get("kind") or "pack"),
                "remain": int(remain),
                "days_left": round(days, 2),
                "exclusive": bool(excl_bonus),
            })
            expiring_remain += int(remain)
            if best is None or days < best:
                best = days
            if excl_bonus:
                exclusive_remain += int(remain)
                if best_excl is None or days < best_excl:
                    best_excl = days

        items.sort(key=lambda x: (x["days_left"], not x["exclusive"], -x["remain"]))
        return {
            "soonest_days": best,
            "soonest_exclusive_days": best_excl,
            "expiring_remain": expiring_remain,
            "exclusive_remain": exclusive_remain,
            "matched_exclusive": best_excl is not None,
            "packages": items,
        }

    def soonest_expiring_days(self, now=None, model=None):
        """「还有余额、最早到期」的积分包剩余天数；无法判断返回 None。"""
        return self.expiring_credit_summary(now=now, model=model)["soonest_days"]

    def in_expiring_window(self, now=None, model=None, window_days=None):
        """是否落在「即将过期」窗口内（window <= 0 直接 False 短路）。"""
        window = window_days if (window_days is not None and window_days > 0) else self.expiring_window_days
        if not window or window <= 0:
            return False
        soonest = self.soonest_expiring_days(now=now, model=model)
        return soonest is not None and soonest <= float(window)

    def quota_blocked(self, model=None):
        """四条护栏的汇总：返回命中的那条（""=未命中）。面板用。"""
        if self.reserve_blocked():
            return "reserve"
        if self.daily_limit_blocked():
            return "daily_tokens"
        if self.credit_limit_blocked(model):
            return "daily_credits"
        if self.model_token_limit_blocked(model):
            return "model_tokens"
        return ""

    def note_balance_cooled(self, detail="", until=None):
        """402 停放：停到**本仓的额度重置窗口**（UTC+8 每日 10:00，R5）。

        与 G1 是两套机制（G1 预防性、无时钟；这里事后停放）。短冷却无意义——
        额度每日重置，几分钟后放出去只会再撞一次 402。
        """
        deadline = float(until) if until else float(next_checkin_window()[0])
        if deadline > self.balance_until:
            self.balance_until = deadline
        self.balance_reason = str(detail or "")[:200]
        return self.balance_until

    def revive_balance_cooldown(self):
        """只有**余额刷新看到 remain > 0** 才解 402 停放（不是通用 clear_error）。"""
        if not self.balance_until:
            return False
        cred = self.credits
        # issue #39：团队账号可能套餐 remain=0 但共享池仍有余额——按有效余额解封。
        if shared_unlimited(cred):
            # issue #67：无限共享池 = 有可用额度，402 停放应立即解除。
            self.balance_until = 0.0
            self.balance_reason = ""
            return True
        remain = effective_remain(cred)
        try:
            if remain is None or float(remain) <= 0:
                return False
        except (TypeError, ValueError):
            return False
        self.balance_until = 0.0
        self.balance_reason = ""
        return True

    def note_error(self, message, cooldown=60, single_account=False, model=None, until=None):
        """记录一次错误并设置冷却；**返回实际生效的冷却秒数**（#29）。

        日志要打真值：单号池（single_account）会被压到 3s，照请求值打会把
        3s 显示成 60s，误导 429/503 的排查。返回值对既有调用方零影响
        （它们都是语句式调用、忽略返回值）。
        """
        self.last_error = str(message)[:200]
        if model:
            wait = max(1.0, float(until) - time.time()) if until else (
                3.0 if single_account else float(cooldown))
            self.model_cooldowns[model] = time.time() + wait
            return wait
        actual_cooldown = 3 if single_account else cooldown
        self.cooldown_until = time.time() + actual_cooldown
        return actual_cooldown

    def throttle_wait(self, model=None):
        """Seconds until this account can serve `model` again (0 = right now)."""
        if not self.enabled or not self.access_token:
            return 0.0
        now = time.time()
        wait = max(0.0, self.cooldown_until - now,
                   self.breaker_until - now)
        if model:
            wait = max(wait, max(0.0, self.model_cooldowns.get(model, 0.0) - now))
        return wait

    def clear_error(self, model=None):
        if model:
            self.model_cooldowns.pop(model, None)
        else:
            self.model_cooldowns.clear()
        if self.last_error or self.cooldown_until:
            self.last_error = ""
            self.cooldown_until = 0

    # -- 失败治理三族（task-74；状态写入统一走 _QUOTA_LOCK）------------------
    def note_soft_rate(self, message):
        """三族一：账号级软限流（429 类）→ 指数退避，复用 cooldown_until。

        第 n 次连续软限流退避 min(600 * 2^(n-1), 7200) 秒（封顶 2 小时）。
        复位：note_success() 立即清零；或退避自然到期。退避不是封禁——本方
        法绝不改 enabled，账号只是稍后再试。
        """
        with _QUOTA_LOCK:
            self.last_error = str(message)[:200]
            self.soft_streak += 1
            wait = soft_backoff(self.soft_streak)
            deadline = time.time() + wait
            if deadline > self.cooldown_until:
                self.cooldown_until = deadline
        return wait

    def note_failure(self, message):
        """三族二：硬错误熔断——连续 >= BREAKER_THRESHOLD 次才起跳窗口。

        窗口期间 ready() 直接 False（不再重试）；窗口过后自动恢复（连续失败
        越多窗口越长，封顶 6 小时）。复位：note_success() 清计数与窗口。
        注意：凭证永久失效（session dead）仍走既有 enabled=False 路径，不是
        本族——那是必须重新登录，不是稍后自愈。
        """
        with _QUOTA_LOCK:
            self.last_error = str(message)[:200]
            self.fails += 1
            if self.fails >= BREAKER_THRESHOLD:
                wait = breaker_backoff(self.fails)
                deadline = time.time() + wait
                if deadline > self.breaker_until:
                    self.breaker_until = deadline
        return self.breaker_until

    def note_unknown_failure(self, message):
        """三族三：未知错误降权窗口——不是不可用。

        连续 >= DEGRADE_THRESHOLD 次后进入降权窗口：ready() 不受影响（账号仍
        可用），但 AccountPool._rotate_pick 两轮扫描会先跳过降权中的账号，只
        有没有更健康候选时才回落使用它（不楔死）。同时喂熔断计数（未知也可
        能真是硬错误）。复位：note_success() 清零；窗口自然到期隐式恢复。
        """
        with _QUOTA_LOCK:
            self.last_error = str(message)[:200]
            self.degrade_count += 1
            self.fails += 1
            now = time.time()
            if self.degrade_count >= DEGRADE_THRESHOLD:
                wait = degrade_backoff(self.degrade_count)
                deadline = now + wait
                if deadline > self.degrade_until:
                    self.degrade_until = deadline
            if self.fails >= BREAKER_THRESHOLD:
                wait = breaker_backoff(self.fails)
                deadline = now + wait
                if deadline > self.breaker_until:
                    self.breaker_until = deadline
        return self.degrade_until

    def degraded(self, now=None):
        """是否处于降权窗口（供选号排序降权；非阻断，不参与 ready）。"""
        now = now if now is not None else time.time()
        return self.degrade_until > now

    def note_success(self, model=None):
        """一次成功请求清空全部账号级惩罚（三族计数 + 软冷却 + 模型冷却）。

        三族的统一复位入口：成功后 soft_streak / fails / degrade_count 归零、
        breaker / degrade 窗口清零。刻意不动 balance_until——402 停放专属，
        只由 revive_balance_cooldown() 在余额刷新看到 remain>0 时解除（两套
        机制不合并，见 03 文档 2.9.4 的移植约定）。
        """
        with _QUOTA_LOCK:
            if model:
                self.model_cooldowns.pop(model, None)
            self.soft_streak = 0
            self.fails = 0
            self.degrade_count = 0
            self.breaker_until = 0.0
            self.degrade_until = 0.0
            self.last_error = ""
            self.cooldown_until = 0.0

    # -- 出站头 ------------------------------------------------------------
    def headers(self, purpose="openapi", url=None):
        cfg = self.realm_config()
        h = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/plain, */*",
            # UA 必须与所属区域的官方客户端一致。此前这里用全局 CLIENT_UA
            # （Go 语言 HTTP 客户端的默认值 "Go-http-client/2.0"），而 Qoder
            # 官方客户端是 Electron/Node 应用，绝不可能发出这个 UA —— 等于在
            # 每个 openapi 请求上自报「我是脚本」。REALM_CONFIGS 里本来就有
            # 按区域的官方 UA（CN: QoderWork/…，INTL: Qoder/…），直接用。
            "User-Agent": cfg.get("ua") or CLIENT_UA,
            "Authorization": "Bearer " + self.access_token,
            "X-Request-ID": generate_request_id(self.uid),
            "X-Machine-ID": derive_id(self.uid, "machine"),
            "X-Session-ID": derive_id(self.uid, "session"),
            "Origin": cfg["website"],
            "Referer": cfg["website"] + "/",
        }
        # 对齐 qodercli 1.1.106：面向国际版 *.qoder.sh 的 OpenAPI 调用附带 X-Qoder-Region
        # （CN 及企业 VPC 域名不会生成该头）。
        region = resolve_qoder_region(url or cfg.get("openapi") or "")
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
        h = {
            "Accept": "application/json",
            "User-Agent": "Qoder",
            "Authorization": "Bearer " + self.access_token,
            "cosy-clienttype": DESKTOP_CLIENT_TYPE,
            "cosy-version": desktop_version(),
        }
        ident = native_machine_identity(self.realm, self.uid) or {}
        # 原生桥失败时可能返回 None（容器里常见）：当空 dict 处理，
        # 走 derived 分支，而不是崩在 ident.get。
        if ident.get("machineToken"):
            # 仅原生身份可用时发送机器头（issue #10：派生六头会被服务端判定
            # 为非官方客户端并整条过滤 CLAIMABLE 活动；详见上方 docstring）。
            h["cosy-machineid"] = derive_id(self.uid, "machine")
            h["cosy-machinetoken"] = ident.get("machineToken") or \
                derive_machine_token(self.uid)
            h["cosy-machinetype"] = ident.get("machineType") or \
                derive_machine_type(self.uid)
            h["cosy-machinecode"] = ident.get("machineCode") or \
                derive_id(self.uid, "machinecode")
            h["cosy-machineos"] = MACHINE_OS
            if MACHINE_HOSTNAME:
                h["cosy-machinehostname"] = MACHINE_HOSTNAME
            self.machine_headers_state = MACHINE_HEADERS_NATIVE
        else:
            # 无原生桥：默认一个机器头都不发（issue #10）。状态如实登记，供
            # campaigns().machine_headers 与 INTL 已知限制提示使用。
            self.machine_headers_state = MACHINE_HEADERS_OMITTED
            if minimal and not _machine_minimal_disabled():
                # issue: intl 签不到到的兜底 —— 实测「只发 os+hostname」时活动列表
                # 仍可见（六头全发才会被判定为非官方客户端）。仅在
                # showCampaign=false 时用一次，属于「让列表回来」的最小代价。
                h["cosy-machineos"] = MACHINE_OS
                if MACHINE_HOSTNAME:
                    h["cosy-machinehostname"] = MACHINE_HOSTNAME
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
                getattr(self, "machine_headers_state", "") == MACHINE_HEADERS_OMITTED:
            return ("国际版服务端要求真实的 UMID 机器身份（由官方客户端组件生成、"
                    "每 50 分钟刷新），本机没有该组件、本次未发送机器头：活动列表"
                    "可能不可见、领取可能失败。这是已知限制，不等于今天没有活动。")
        return ""

    # -- 刷新（按 token 前缀路由） ----------------------------------------
    def refresh(self, *, min_valid_secs=0):
        """刷新 access token。drt- 走 deviceToken，jrt-/PAT 走 jobToken。

        PAT 永不覆盖活跃的 OAuth 会话，只做 jrt- 过期后的最终兜底。
        账号级互斥锁 + 双重检查：并发临期请求合并为单次刷新，避免轮换 refresh_token
        被并发消耗触发误杀 401/TOKEN_EXPIRE。
        """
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
                return self._post_token(base + PATH_DEVICE_REFRESH,
                                        {"refresh_token": self.refresh_token}, kind="device")
            # 2) jobToken 族：jrt- 优先，失败回落 PAT 重新交换
            if self.refresh_token:
                if self._post_token(base + PATH_JOB_REFRESH,
                                    {"refresh_token": self.refresh_token}, kind="job"):
                    return True
            if self.personal_token:
                if self._post_token(base + PATH_JOB_EXCHANGE,
                                    {"personal_token": self.personal_token}, kind="job"):
                    return True
            if not self.refresh_token and not self.personal_token:
                with self._state_lock:
                    self.last_error = "no refresh token; sign in again"
            return False

    def _post_token(self, url, payload, kind):
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            # 与 headers() 同口径：token 刷新同样要发官方客户端 UA。
            "User-Agent": self.realm_config().get("ua") or CLIENT_UA,
        }
        try:
            with account_proxy_scope(self):
                data = http_json(url, data=json.dumps(payload).encode(), method="POST",
                                 headers=headers, timeout=30)
        except urllib.error.HTTPError as exc:
            try:
                body = exc.read().decode("utf-8", "replace")
            except Exception:
                body = ""
            dead = False
            with self._state_lock:
                self.last_error = "refresh failed: HTTP %d %s" % (exc.code, body[:160])
                if exc.code in (401, 403) and session_dead(body):
                    self.enabled = False
                    self.last_error = "session dead (TOKEN_EXPIRE): re-login required"
                    dead = True
            if dead:
                target_dir = ""
                with _SAVE_LOCK:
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
            exp = _device_expiry(data)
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
        with _SAVE_LOCK:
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

    # -- 签到 / 额度 / 套餐 ------------------------------------------------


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
# AccountPool
# ---------------------------------------------------------------------------
_ACTIVE_POOL = None


def add_to_pool(account):
    """把导入的账号写入活动账号池（AccountPool 构造时自注册）。"""
    if _ACTIVE_POOL is None:
        raise RuntimeError("account pool not initialised")
    return _ACTIVE_POOL.add(account)


def _pool_accounts_snapshot(pool):
    if pool is None:
        return []
    lock = getattr(pool, "_lock", None)
    if lock is not None:
        with lock:
            return list(getattr(pool, "accounts", None) or ())
    return list(getattr(pool, "accounts", None) or ())




class AccountPool(object):
    def __init__(self, directory, log=None):
        global _ACTIVE_POOL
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
        _ACTIVE_POOL = self

    def load(self):
        with self._lock:
            self.accounts = []
            if not os.path.isdir(self.dir):
                return self.accounts
            for name in sorted(os.listdir(self.dir)):
                if not name.endswith(".json"):
                    continue
                stem = name[:-5]
                if is_reserved_account_uid(stem):
                    continue
                path = os.path.join(self.dir, name)
                try:
                    with open(path, encoding="utf-8") as fh:
                        account = Account(json.load(fh), path)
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
                with _SAVE_LOCK:
                    account._superseded = False
                    account.save(self.dir)
                    if existing is not account:
                        existing._superseded = True
                        existing.path = None
                        replaced = True
                    self.accounts[self.accounts.index(existing)] = account
            else:
                with _SAVE_LOCK:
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
        flips = []
        with _QUOTA_LOCK:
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
        keys = ("reserve_credits", "daily_token_limit", "daily_credit_limit",
                "model_daily_token_limit", "expiring_window_days")
        limits = limits_data if isinstance(limits_data, dict) else {}
        flips = []
        with _QUOTA_LOCK:
            accounts = list(self.accounts)
            # 快照取在设值之前：这样通过设置页改阈值也会产生翻转日志（D3）。
            was_state = {a.uid: (a.reserve_blocked(), a.daily_limit_blocked(),
                                 a.credit_limit_reached(),
                                 bool(a.blocked_model_names()))
                         for a in accounts}
            for a in accounts:
                for key in keys:
                    setattr(a, key, _scope_limit_value(limits.get(key), a.realm))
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
        data = fold_daily_usage(log_path)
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
            self.quota_refresher = CreditsRefresher(self, log=self.log)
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
        with self._lock:
            account = self.get(uid)
            if account is None:
                return None
            with _SAVE_LOCK:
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
        override = normalize_vpc_override(value)
        with self._lock:
            existing = self.get(uid)
            if existing is None:
                return None
            realm_config_for(existing.realm, override)
            rlock = existing._refresh_lock
        with rlock:
            with self._lock:
                existing = self.get(uid)
                if existing is None:
                    return None
                realm_config_for(existing.realm, override)
                with existing._state_lock:
                    data = existing.to_dict()
                    data["vpcEndpoint"] = override
                    validated = Account(data, existing.path)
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
                with _VPC_LOCK:
                    _VPC_ACCOUNTS.add(replacement)
                with _SAVE_LOCK:
                    replacement.save(self.dir)
                    existing._superseded = True
                    existing.path = None
                    self.accounts[self.accounts.index(existing)] = replacement
            from qoder_sign import SESSIONS
            SESSIONS.invalidate(uid)
            return replacement.public()

    def set_all_enabled(self, enabled, realm=None):
        with self._lock:
            for account in self.accounts:
                if realm and account.realm != realm:
                    continue
                with _SAVE_LOCK:
                    with account._state_lock:
                        account.enabled = bool(enabled)
                        if enabled:
                            account.clear_error()
                    account.save(self.dir)

    # -- 导入 / 导出 -------------------------------------------------------
    def preview_import_rows(self, rows, realm=None, overwrite=False, group=None):
        """报告 import_rows() 会做什么，不触碰账号池（Dry-Run）。"""
        preview = {"added": [], "updated": [], "skipped": [], "invalid": []}
        known = {a.uid for a in self.accounts}
        seen = set()
        for index, row in enumerate(rows):
            try:
                kwargs = normalise_import_row(row, realm=realm, group=group)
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
        added, updated, skipped, invalid = [], [], [], []
        seen = set()
        for index, row in enumerate(rows):
            try:
                kwargs = normalise_import_row(row, realm=realm, group=group)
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
                self.add(Account(kwargs))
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
        for auth_dir in cli_auth_dirs(realm, vpc):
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
        cfg = realm_config_for(realm, vpc)
        verifier, challenge = _make_pkce()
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
                       if now - float(v.get("created") or 0) > LOGIN_TTL_SECONDS]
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
                "vpc_override": normalize_vpc_override(vpc),
            }
        return {"state": state, "authUrl": auth_url, "realm": realm,
                "platform": platform, "vpcEndpoint": cfg.get("vpc_instance", "")}

    def poll_login(self, state, expected_uid=None):
        state = str(state or "").strip()
        with self._lock:
            info = self.logins.get(state)
        if not info:
            return {"status": "unknown",
                    "message": "state not recognised - start the login again"}
        if time.time() - info["created"] > LOGIN_TTL_SECONDS:
            with self._lock:
                self.logins.pop(state, None)
            return {"status": "expired", "message": "login window expired - start again"}
        realm = info.get("region") or "cn"
        cfg = info.get("endpoint_config") or get_realm_config(realm)
        q = urllib.parse.urlencode({
            "nonce": info["nonce"],
            "verifier": info["verifier"],
            "challenge_method": "S256",
        })
        url = cfg["openapi"] + PATH_DEVICE_POLL + "?" + q
        validate_public_http_url(url)
        # task-80 判定：本调用**不带账号凭证**（device flow 的 nonce/verifier
        # challenge，无 Authorization），且依赖原始 HTTPError 语义
        # （404/202 = 尚未授权 -> pending）——**故意保留直连**，不收口。
        req = urllib.request.Request(url, method="GET", headers={
            "Accept": "application/json",
            "User-Agent": "QoderWork",
        })
        try:
            with _opener_for_request().open(req, timeout=20) as resp:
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
            ui_url = cfg["openapi"] + PATH_USERINFO
            # task-80 收口（P1-2 第一步）：本调用**携带账号凭证**
            # （Authorization: Bearer <token>），必须走统一出站函数 http_json
            # ——它是「所有带凭证调用都过同一出口」的唯一保证点（未来若上
            # 出站代理/审计，自动覆盖）。语义保持：retries=1（原实现单次）、
            # URL 校验由 http_json 内部执行、失败仍由外层 except 兜底。
            ui = http_json(ui_url, method="GET", headers={
                "Accept": "application/json",
                "User-Agent": cfg.get("ua") or CLIENT_UA,
                "Authorization": "Bearer " + token,
            }, timeout=15, retries=1)
            uid = str(ui.get("id") or uid)
            nickname = str(ui.get("name") or "")
            user_type = str(ui.get("user_type") or "") or DEFAULT_USER_TYPE
            org_id = str(ui.get("organization_id") or ui.get("organizationId") or "")
            org_name = str(ui.get("organization_name") or ui.get("organizationName") or "")
        except Exception:
            user_type, org_id, org_name = DEFAULT_USER_TYPE, "", ""

        account = Account({
            "uid": uid or ("q-" + uuid.uuid4().hex[:24]),
            "nickname": nickname or ("u" + (uid[-8:] if uid else "")),
            "domain": cfg["domain"],
            "realm": realm,
            "vpcEndpoint": info.get("vpc_override"),
            "platform": info.get("platform") or "CLI",
            "accessToken": token,
            "refreshToken": data.get("refresh_token") or "",
            "expiresAt": _device_expiry(data),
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
        pat = str(pat or "").strip()
        if not pat.startswith("pt-"):
            raise ValueError("PAT must start with pt-")
        cfg = realm_config_for(realm, vpc)
        endpoint_scope = _VpcEndpointScope(cfg)  # retain until exchange and save finish
        data = http_json(cfg["openapi"] + PATH_JOB_EXCHANGE,
                         data=json.dumps({"personal_token": pat}).encode(),
                         method="POST",
                         headers={"Content-Type": "application/json",
                                  "Accept": "application/json",
                                  "User-Agent": cfg.get("ua") or CLIENT_UA},
                         timeout=30)
        token = data.get("token") or ""
        if not token:
            raise ValueError("jobToken exchange returned no token")
        uid, nickname, user_type, org_id, org_name = "", "", DEFAULT_USER_TYPE, "", ""
        try:
            ui = http_json(cfg["openapi"] + PATH_USERINFO, method="GET",
                           headers={"Accept": "application/json",
                                    "User-Agent": cfg.get("ua") or CLIENT_UA,
                                    "Authorization": "Bearer " + token},
                           timeout=15, retries=2)
            uid = str(ui.get("id") or "")
            nickname = str(ui.get("name") or "")
            user_type = str(ui.get("user_type") or "") or DEFAULT_USER_TYPE
            org_id = str(ui.get("organization_id") or ui.get("organizationId") or "")
            org_name = str(ui.get("organization_name") or ui.get("organizationName") or "")
        except Exception:
            pass
        if data.get("expires_in"):
            exp = int(time.time() + int(data["expires_in"]) / 1000)
        else:
            exp = int(time.time()) + 24 * 3600
        account = Account({
            "uid": uid or ("p-" + uuid.uuid4().hex[:24]),
            "nickname": nickname or ("u" + (uid[-8:] if uid else uid[:8])),
            "domain": cfg["domain"],
            "realm": realm,
            "vpcEndpoint": normalize_vpc_override(vpc),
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


def _make_pkce():
    """RFC 7636 S256: (verifier, challenge)。"""
    alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~"
    raw = os.urandom(64)
    verifier = "".join(alphabet[b % len(alphabet)] for b in raw)
    challenge = __import__("hashlib").sha256(verifier.encode("ascii")).digest()
    import base64 as _b64
    return verifier, _b64.urlsafe_b64encode(challenge).decode("ascii").rstrip("=")


# Local desktop credential scanning and bulk import/export live in qoder_account_import.py.
from qoder_account_import import (  # noqa: E402,F401
    EXPORT_FORMAT,
    EXPORT_VERSION,
    _EXPORT_METADATA_FIELDS,
    _cli_path_vpc,
    _coerce_account_rows,
    _import_desktop_file,
    _import_scanned_desktop_credential,
    _load_app_auth,
    _load_cli_user,
    _read_chromium_os_crypt_key,
    _roaming_app_dir,
    _scan_cli_auth_dirs,
    account_to_export,
    build_export_document,
    decrypt_accounts_in_dir,
    encrypt_accounts_in_dir,
    import_desktop_credential,
    import_local_credential_file,
    normalise_import_row,
    normalize_import_account,
    scan_desktop_credentials,
)
