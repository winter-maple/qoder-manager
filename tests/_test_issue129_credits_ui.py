"""#129 每次调用的积分消耗可视化（最近请求新增积分列 + 本页合计）。"""
import io
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _suite_head import *          # noqa: F401,F403

P, A = bootstrap()
declare_suite(__file__, ["qoder_proxy.py"])

_src = io.open(os.path.join(ROOT, "qoder_proxy.py"), encoding="utf-8").read()

print("[#129] 后端已经把积分写进每一行")
check("_extract_usage 读 credits（复数优先，兼容单数）",
      'usage.get("credits") or usage.get("credit")' in _src)
check("保留 original_credits（折扣前价格）",
      '"original_credits": usage.get("original_credits")' in _src)
check("credit/original_credits 进入统计字段", '"credit"' in _src)

finish()
