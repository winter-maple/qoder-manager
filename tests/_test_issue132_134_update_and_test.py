"""#132 一键更新按钮按 can_apply 门控 + #134 账号测试探活与提示。"""
import io
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _suite_head import *          # noqa: F401,F403

P, A = bootstrap()
declare_suite(__file__, ["qoder_proxy.py", "qoder_admin_routes.py", "qoder_body_builder.py"])
import qoder_catalog as C          # noqa: E402

_src = "\n".join(io.open(os.path.join(ROOT, _f), encoding="utf-8").read() for _f in ("qoder_proxy.py", "qoder_admin_routes.py", "qoder_body_builder.py"))

print("[#132] /update/plan 给出权威可执行性")
_i = _src.index('if path == "/update/plan":')
_seg = _src[_i:_i + 1800]
check("回显 client_is_loopback", 'client_is_loopback' in _seg)
check("回显 apply_blocked_reasons", 'apply_blocked_reasons' in _seg)
check("can_apply 被阻断原因覆盖",
      '_info["can_apply"] = bool(_info.get("can_apply")) and not _reasons' in _seg)
for token, why in (("QD_UPDATE_DISABLE=1", "环境变量禁用"),
                   ("容器", "容器内"),
                   ("QD_UPDATE_ALLOW_REMOTE=1", "非本机"),
                   ("已是最新版本", "无新版本")):
    check("阻断原因含：%s" % why, token in _seg)

print("[#134] 测试默认用免费模型探活")
check("有 _default_test_model", "def _default_test_model(" in _src)
check("0 价优先（price_factor == 0）",
      'm.get("price_factor") == 0' in _src)
check("is_free 只作次选（它表示含免费权益，不等于 0 价）",
      'bool(m.get("is_free"))' in _src)
_cn = P._default_test_model("cn")
_intl = P._default_test_model("intl")
check("CN 默认探活模型是真免费模型", "Flash" in _cn or "flash" in _cn, _cn)
check("INTL 默认探活模型同样免费", "Flash" in _intl or "flash" in _intl, _intl)
_i2 = _src.index('if path == "/accounts/test":')
_seg2 = _src[_i2:_i2 + 4500]
check("测试入口用 _default_test_model 兜底", "_default_test_model(" in _seg2)
check("显式 model 仍以调用方为准",
      'payload.get("model")' in _seg2.split("_default_test_model(")[0])

print("[#134] 额度/排队类失败不再给账号叠冷却")
check("112/110/10605 被排除在 note_error 之外",
      '"112" not in _detail' in _src and '"10605" not in _detail' in _src)

print("[#134] 排队结果标记")
check("排队结果带显式标记", '"queued": bool("10605" in _detail' in _seg2)

finish()
