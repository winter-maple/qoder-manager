"""Phase 1 & Phase 2 后端模块化回归与架构守卫测试。

验证：
  1. GatewayRuntime 隔离覆盖与 qoder_proxy 门面透明性
  2. qoder_runtime.py 是唯一的 qoder_proxy 动态边界（各领域模块不再复制 sys.modules.get）
  3. qoder_proxy.py / qoder_accounts.py 行数预算、Mixin 组合与向后兼容重导出
  4. Phase 2 账号拆分模块对 qoder_accounts 运行期 mock/patch 的透明透传
  5. 全部新增模块保持纯 Python 标准库（零第三方依赖）
"""
import ast
import io
import os
import sys
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _suite_head import *          # noqa: F401,F403

P, A = bootstrap()
declare_suite(__file__, [
    "qoder_proxy.py",
    "qoder_runtime.py",
    "qoder_http_security.py",
    "qoder_usage_store.py",
    "qoder_http_base.py",
    "qoder_chat_routes.py",
    "qoder_panel_routes.py",
    "qoder_cli.py",
    "qoder_accounts.py",
    "qoder_account_net.py",
    "qoder_account_helpers.py",
    "qoder_account_pool.py",
])

import qoder_runtime as RT
import qoder_http_base
import qoder_chat_routes
import qoder_panel_routes
import qoder_web_tools
import qoder_inference_routes
import qoder_admin_routes
import qoder_account_helpers
import qoder_account_quota

print("[modular] 1. GatewayRuntime 隔离与透明代理")
rt_default = RT.get_runtime()
check("get_runtime() 返回 GatewayRuntime 实例", isinstance(rt_default, RT.GatewayRuntime))
check("GatewayRuntime 透传读取 qoder_proxy 属性", rt_default.VERSION == P.VERSION)

orig_realm = P.CURRENT_REALM
isolated = RT.GatewayRuntime(overrides={"CURRENT_REALM": "intl", "MAX_PAYLOAD_BYTES": 12345})
check("overrides 覆盖读值生效",
      isolated.CURRENT_REALM == "intl" and isolated.MAX_PAYLOAD_BYTES == 12345)
check("overrides 不污染 qoder_proxy 全局状态", P.CURRENT_REALM == orig_realm)

isolated.TEMP_MARKER_FOR_TEST = "local-only"
check("isolated 写入停留在 overrides 中", isolated.TEMP_MARKER_FOR_TEST == "local-only")
check("isolated 写入不泄漏到 qoder_proxy", not hasattr(P, "TEMP_MARKER_FOR_TEST"))

del isolated.CURRENT_REALM
check("删除 override 后恢复透传 qoder_proxy", isolated.CURRENT_REALM == orig_realm)

with mock.patch.object(P, "CURRENT_REALM", "intl"):
    check("mock.patch.object(qoder_proxy, ...) 实时透传给 get_runtime()",
          RT.get_runtime().CURRENT_REALM == "intl")

print("[modular] 2. 单一运行时边界（无复制粘贴 sys.modules.get('qoder_proxy')）")
_DOMAIN_PROXY_MODULES = (
    "qoder_admin_routes.py",
    "qoder_body_builder.py",
    "qoder_chat_routes.py",
    "qoder_cli.py",
    "qoder_http_base.py",
    "qoder_http_security.py",
    "qoder_inference_routes.py",
    "qoder_models.py",
    "qoder_panel_routes.py",
    "qoder_request_norm.py",
    "qoder_stream.py",
    "qoder_upstream_client.py",
    "qoder_upstream_policy.py",
    "qoder_usage_stats.py",
    "qoder_usage_store.py",
    "qoder_web_tools.py",
)
_leaking_backrefs = []
for _fname in _DOMAIN_PROXY_MODULES:
    _txt = io.open(os.path.join(ROOT, _fname), encoding="utf-8").read()
    if 'sys.modules.get("qoder_proxy")' in _txt or "sys.modules.get('qoder_proxy')" in _txt:
        _leaking_backrefs.append(_fname)
check("全部 16 个 proxy 领域模块均通过 qoder_runtime 访问，无手写 sys.modules.get",
      _leaking_backrefs == [], _leaking_backrefs)

print("[modular] 3. 主门面行数预算、Mixin 组合与向后兼容导出")
_proxy_loc = len(io.open(os.path.join(ROOT, "qoder_proxy.py"), encoding="utf-8").read().splitlines())
_accounts_loc = len(io.open(os.path.join(ROOT, "qoder_accounts.py"), encoding="utf-8").read().splitlines())
check("qoder_proxy.py 保持精简（< 1350 行）", _proxy_loc < 1350, _proxy_loc)
check("qoder_accounts.py 保持精简（< 1650 行）", _accounts_loc < 1650, _accounts_loc)

for _mixin in (
    qoder_http_base.HttpBaseMixin,
    qoder_chat_routes.ChatRoutesMixin,
    qoder_panel_routes.PanelRoutesMixin,
    qoder_web_tools.WebToolsRoutesMixin,
    qoder_inference_routes.InferenceRoutesMixin,
    qoder_admin_routes.AdminRoutesMixin,
):
    check("Handler 继承 %s" % _mixin.__name__, issubclass(P.Handler, _mixin))

check("Account 继承 AccountAuthMixin", issubclass(A.Account, qoder_account_helpers.AccountAuthMixin))
check("Account 继承 AccountQuotaMixin", issubclass(A.Account, qoder_account_quota.AccountQuotaMixin))

_PROXY_REQUIRED_EXPORTS = (
    "Handler", "GatewayRuntime", "get_runtime",
    "record_usage", "record_error", "flush_usage_summary",
    "validate_public_http_url", "configured_keys", "auth_required", "identify_key",
    "add_log_entry", "log", "get_logs", "clear_logs",
    "check_for_update", "serve_http_server", "main",
)
_missing_p = [s for s in _PROXY_REQUIRED_EXPORTS if not hasattr(P, s)]
check("qoder_proxy 核心兼容门面导出完整", _missing_p == [], _missing_p)

_ACCOUNTS_REQUIRED_EXPORTS = (
    "Account", "AccountAuthMixin", "AccountQuotaMixin",
    "AccountPool", "SessionAffinity", "add_to_pool",
    "http_json", "validate_public_http_url", "parse_vpc_endpoint",
    "normalize_quota_payload", "fold_daily_usage", "token_family",
    "effective_global_proxy_map", "_opener_for_request", "upstream_clock_skew",
)
_missing_a = [s for s in _ACCOUNTS_REQUIRED_EXPORTS if not hasattr(A, s)]
check("qoder_accounts 核心兼容门面导出完整", _missing_a == [], _missing_a)

print("[modular] 4. Phase 2 账号模块 mock/patch 透传验证")
with mock.patch.object(A, "_VPC_CN", {
    "instance": "acme",
    "domain": "acme.vpc.qoder.com.cn",
    "website": "https://acme.vpc.qoder.com.cn",
    "openapi": "https://acme-openapi.vpc.qoder.com.cn",
    "gateway": "https://acme-gateway.vpc.qoder.com.cn",
}):
    check("patch A._VPC_CN -> vpc_configured() 为 True", A.vpc_configured() is True)
    check("patch A._VPC_CN -> vpc_instance() 为 acme", A.vpc_instance() == "acme")

with mock.patch.object(A, "USAGE_LOG_OVERRIDE", "/tmp/mock-usage.jsonl"):
    check("patch A.USAGE_LOG_OVERRIDE -> usage_log_path() 立即生效",
          A.usage_log_path() == "/tmp/mock-usage.jsonl")

_fake_pool = mock.MagicMock()
with mock.patch.object(A, "_ACTIVE_POOL", _fake_pool):
    _dummy_acc = A.Account({"uid": "mod-u1", "realm": "cn", "accessToken": "dt-1"})
    A.add_to_pool(_dummy_acc)
    check("patch A._ACTIVE_POOL -> add_to_pool() 调用新 pool.add",
          _fake_pool.add.called and _fake_pool.add.call_args[0][0] is _dummy_acc)

_http_calls = []


def _fake_http_json(url, **kwargs):
    _http_calls.append(url)
    return {"token": "dt-refreshed", "refresh_token": "drt-refreshed", "expires_in": 3600000}


with mock.patch.object(A, "http_json", side_effect=_fake_http_json):
    _acc = A.Account({"uid": "mod-u2", "realm": "cn", "accessToken": "dt-old",
                      "refreshToken": "drt-old", "expiresAt": 1})
    _ok = _acc.refresh()
    check("patch A.http_json -> AccountAuthMixin.refresh() 被正确拦截",
          _ok is True and len(_http_calls) == 1 and _acc.access_token == "dt-refreshed")

print("[modular] 5. 新增 10 个模块保持纯 Python 标准库（零第三方依赖）")
_NEW_MODULES = (
    "qoder_runtime.py",
    "qoder_http_security.py",
    "qoder_usage_store.py",
    "qoder_http_base.py",
    "qoder_chat_routes.py",
    "qoder_panel_routes.py",
    "qoder_cli.py",
    "qoder_account_net.py",
    "qoder_account_helpers.py",
    "qoder_account_pool.py",
)
_STDLIB = set(getattr(sys, "stdlib_module_names", ())) | set(sys.builtin_module_names) | {
    # Platform-specific stdlib modules (e.g. winreg on Linux) & Python 3.9 fallback
    "argparse", "atexit", "base64", "collections", "concurrent", "copy", "ctypes",
    "datetime", "email", "errno", "fnmatch", "getpass", "hashlib", "http", "io",
    "ipaddress", "json", "os", "pathlib", "re", "secrets", "shutil", "signal",
    "socket", "socketserver", "ssl", "sys", "tempfile", "threading", "time",
    "traceback", "urllib", "uuid", "weakref", "winreg",
}
if not hasattr(sys, "stdlib_module_names"):
    import importlib.util as _ilu
    import sysconfig as _sc
    _stdlib_dir = os.path.normcase(os.path.realpath(_sc.get_paths().get("stdlib") or ""))
    _platlib_dir = os.path.normcase(os.path.realpath(_sc.get_paths().get("platstdlib") or ""))

    def _is_stdlib(mod_name):
        if mod_name in _STDLIB:
            return True
        spec = _ilu.find_spec(mod_name)
        if spec is None:
            return False
        origin = getattr(spec, "origin", None) or ""
        if origin in ("built-in", "frozen"):
            return True
        norm = os.path.normcase(os.path.realpath(origin))
        return bool(
            (_stdlib_dir and norm.startswith(_stdlib_dir))
            or (_platlib_dir and norm.startswith(_platlib_dir))
        )
else:
    def _is_stdlib(mod_name):
        return mod_name in _STDLIB

_third_party = []
for _fname in _NEW_MODULES:
    _tree = ast.parse(io.open(os.path.join(ROOT, _fname), encoding="utf-8").read(), filename=_fname)
    for _node in ast.walk(_tree):
        if isinstance(_node, ast.Import):
            for _alias in _node.names:
                _top = _alias.name.split(".")[0]
                if not _top.startswith("qoder_") and not _is_stdlib(_top):
                    _third_party.append((_fname, _top))
        elif isinstance(_node, ast.ImportFrom) and _node.module:
            _top = _node.module.split(".")[0]
            if not _top.startswith("qoder_") and not _is_stdlib(_top):
                _third_party.append((_fname, _top))
check("10 个新模块零第三方依赖", _third_party == [], _third_party)

finish()
