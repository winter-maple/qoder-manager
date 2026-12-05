"""统计概览（新版数据看板）：后端聚合 + 页面结构 + 交互。"""
import io
import json
import os
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _suite_head import *          # noqa: F401,F403

P, A = bootstrap()
declare_suite(__file__, ["qoder_proxy.py"])

print("[stats] 后端聚合")
_tmp = tempfile.mkdtemp(prefix="stats-")
_log = os.path.join(_tmp, "usage.jsonl")
_now = time.time()
# 时间无关夹具（#70 同款教训）：把「今天的行」钉在本地零点之后，
# 而不是 now-5h —— 否则在本地零点附近跑，部分行会掉进昨天，
# 热力图峰值/活跃天数随跑测时刻漂移（CI 03:31 UTC 就红过）。
_lt = time.localtime(_now)
_midnight = time.mktime((_lt.tm_year, _lt.tm_mon, _lt.tm_mday, 0, 0, 0, 0, 0, -1))
_today_at = lambda i: _midnight + 60 * (i + 1)      # 今天 00:01, 00:02 ...
_yday_at = lambda i: _midnight - 3600 - 60 * i      # 昨天 23:00 起
_rows = []
# 3 天、3 个模型（两家厂商）、含 1 条错误行
for i in range(5):
    _rows.append({"at": _today_at(i), "iso": "", "model": "claude-4-sonnet",
                  "prompt_tokens": 1000, "completion_tokens": 100,
                  "total_tokens": 1100, "cached_tokens": 600,
                  "account": "acct-1", "realm": "cn"})
for i in range(3):
    _rows.append({"at": _yday_at(i), "iso": "", "model": "gpt-5",
                  "prompt_tokens": 500, "completion_tokens": 50,
                  "total_tokens": 550, "cached_tokens": 0,
                  "account": "acct-2", "realm": "cn"})
_rows.append({"at": _now - 2 * 86400, "iso": "", "model": "qwen3-max",
              "prompt_tokens": 10, "completion_tokens": 1, "total_tokens": 11,
              "cached_tokens": 0, "account": "acct-1", "realm": "cn"})
_rows.append({"at": _now - 60, "iso": "", "model": "claude-4-sonnet",
              "error": "upstream 500", "account": "acct-1", "realm": "cn"})
with io.open(_log, "w", encoding="utf-8") as fh:
    for r in _rows:
        fh.write(json.dumps(r) + "\n")

_orig = P.USAGE_LOG
P.USAGE_LOG = _log
try:
    _d = P.compute_usage_stats(range="all")
finally:
    P.USAGE_LOG = _orig

check("KPI 成功数=9 / 失败=1",
      _d["kpi"]["requests"] == 9 and _d["kpi"]["errors"] == 1,
      (_d["kpi"]["requests"], _d["kpi"]["errors"]))
check("总 Token 汇总正确", _d["kpi"]["tokens"] == 5 * 1100 + 3 * 550 + 11,
      _d["kpi"]["tokens"])
check("活跃天数=3", _d["kpi"]["active_days"] == 3, _d["kpi"]["active_days"])
check("Top 模型按 token 排序",
      _d["kpi"]["top_model"]["key"] == "claude-4-sonnet", _d["kpi"]["top_model"])
check("Top 账号聚合", len(_d["top_accounts"]) == 2
      and _d["top_accounts"][0]["key"] == "acct-1", _d["top_accounts"][:1])
check("厂商归并 claude -> Anthropic / gpt -> OpenAI",
      {r["key"] for r in _d["providers"]} == {"Anthropic", "OpenAI", "通义千问"},
      [r["key"] for r in _d["providers"]])
check("缓存窗口 7 天命中率有值",
      _d["cache"]["windows"][3]["pct"] is not None)
check("24h 曲线 24 个点", len(_d["hourly"]["points"]) == 24)
check("热力图覆盖 365 天", len(_d["heatmap"]["days"]) == 365,
      len(_d["heatmap"]["days"]))
check("热力图峰值 = 单日最大 token", _d["heatmap"]["max"] >= 5500,
      _d["heatmap"]["max"])

print("[stats] 窗口语义")
_t = tempfile.mkdtemp(prefix="stats2-")
_log2 = os.path.join(_t, "usage.jsonl")
with io.open(_log2, "w", encoding="utf-8") as fh:
    for r in _rows:
        fh.write(json.dumps(r) + "\n")
P.USAGE_LOG = _log2
try:
    _today = P.compute_usage_stats(range="today")
    _all = P.compute_usage_stats(range="all")
finally:
    P.USAGE_LOG = _orig
check("today 只含今天的行", _today["kpi"]["requests"] < _all["kpi"]["requests"],
      (_today["kpi"]["requests"], _all["kpi"]["requests"]))
check("custom 区间按 since/until 过滤",
      P.compute_usage_stats(range="custom", since=_now - 7200,
                            until=_now)["kpi"]["requests"] <= 3)

check("统计接口已挂路由", "/usage/stats" in io.open(
      os.path.join(ROOT, "qoder_proxy.py"), encoding="utf-8").read())

finish()