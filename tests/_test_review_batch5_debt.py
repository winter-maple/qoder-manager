# -*- coding: utf-8 -*-
"""Batch 5 engineering debt & modularity regression tests.

    python tests/_test_review_batch5_debt.py
"""
import ast
import json
import os
import sys
import tempfile
import types
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _suite_head import ROOT, bootstrap, check, declare_suite, finish

P, A = bootstrap()
import qoder_agents as AG          # noqa: E402
import qoder_catalog as CAT        # noqa: E402
import qoder_external_web as EW    # noqa: E402
import qoder_fingerprint as FP     # noqa: E402
import qoder_net_policy as NP      # noqa: E402
import qoder_settings as ST        # noqa: E402
import qoder_sign as SG            # noqa: E402
import qoder_webtools as WT        # noqa: E402
import run_all as RUNNER           # noqa: E402

declare_suite(__file__, [
    "qoder_net_policy.py",
    "qoder_proxy.py",
    "qoder_accounts.py",
    "qoder_settings.py",
    "qoder_webtools.py",
    "qoder_external_web.py",
    "qoder_sign.py",
    "qoder_agents.py",
    "qoder_catalog.py",
    "Dockerfile",
    "README.md",
    "tests/run_all.py",
    "tests/_test_issue85_bat_spaces.py",
    "web/package.json",
])


# ================================================================ 1) Test runner isolation & timeout
print("[1] tests/run_all.py env sanitization, per-suite isolation, timeout & _test_issue85 cmd /d /c")
_dirty_env = {
    "PATH": os.environ.get("PATH", ""),
    "QD_TEAM_MAX_CONCURRENCY": "4",
    "QD_CN_VPC_ENDPOINT": "evil-corp",
    "QD_TESTS_JOBS": "2",
    "QD_TESTS_TIMEOUT": "90",
    "HTTP_PROXY": "http://127.0.0.1:7890",
    "HTTPS_PROXY": "http://127.0.0.1:7890",
    "ACCOUNTS_DIR": "/dirty/accounts",
    "API_KEY": "sk-dirty",
}
_clean = RUNNER.build_base_env(_dirty_env)
check("build_base_env strips QD_* (except QD_TESTS_*), proxy vars, ACCOUNTS_DIR, API_KEY",
      "QD_TEAM_MAX_CONCURRENCY" not in _clean
      and "QD_CN_VPC_ENDPOINT" not in _clean
      and "HTTP_PROXY" not in _clean
      and "HTTPS_PROXY" not in _clean
      and "ACCOUNTS_DIR" not in _clean
      and "API_KEY" not in _clean
      and _clean.get("QD_TESTS_JOBS") == "2"
      and _clean.get("QD_TESTS_TIMEOUT") == "90",
      sorted(k for k in _clean if k.startswith(("QD_", "HTTP", "ACC", "API"))))

with tempfile.TemporaryDirectory(prefix="b5-timeout-") as _tlog:
    with mock.patch.object(RUNNER, "command", return_value=[sys.executable, "-c", "import time; time.sleep(5)"]):
        _tn, _trc, _tpath = RUNNER.run_one("_fake_hang.py", _tlog, _clean, timeout=1)
        _tcontent = open(_tpath, encoding="utf-8").read()
    check("run_one enforces timeout, returns rc=124, and logs TIMEOUT marker",
          _trc == 124 and "TIMEOUT" in _tcontent, (_trc, _tcontent.strip()))

_bat_test_src = open(os.path.join(ROOT, "tests", "_test_issue85_bat_spaces.py"), encoding="utf-8").read()
check("_test_issue85_bat_spaces.py uses cmd /d /c with explicit .\\ path and cleans up temp dir",
      '["cmd", "/d", "/c", ".\\\\start-qoder-proxy.bat"' in _bat_test_src
      and "shutil.rmtree(_tmp" in _bat_test_src)


# ================================================================ 2) qoder_net_policy.py
print("[2] qoder_net_policy.py: zero qoder_* imports + unified SSRF/IP/Fake-IP/proxy/loopback/env_bool")
_np_tree = ast.parse(open(os.path.join(ROOT, "qoder_net_policy.py"), encoding="utf-8").read())
_np_imports = set()
for _node in ast.walk(_np_tree):
    if isinstance(_node, ast.Import):
        for _al in _node.names:
            _np_imports.add(_al.name)
    elif isinstance(_node, ast.ImportFrom) and _node.module:
        _np_imports.add(_node.module)
check("qoder_net_policy.py has zero qoder_* module imports (stdlib only)",
      not any(m.startswith("qoder_") for m in _np_imports), sorted(_np_imports))

check("host_boundary_violation & ip_is_public block private/loopback/CGNAT/NAT64/IPv4-mapped and allow public",
      all(NP.host_boundary_violation(x, allow_local=False) and not NP.ip_is_public(x) for x in (
          "127.0.0.1", "::1", "::ffff:127.0.0.1", "10.0.0.1", "169.254.169.254",
          "100.64.0.1", "::ffff:100.64.0.1", "64:ff9b::100.64.0.1", "64:ff9b::10.0.0.1",
          "0.0.0.0", "224.0.0.1", "not-an-ip",
      ))
      and NP.host_boundary_violation("127.0.0.1", allow_local=True) is False
      and NP.host_boundary_violation("1.1.1.1", allow_local=False) is False
      and NP.ip_is_public("1.1.1.1") is True
      and NP.ip_is_public("2606:4700:4700::1111") is True)

check("is_fake_ip detects RFC 2544, IPv4-mapped, macOS IPv4-translated, and fdfe:dcba:9876::/48",
      NP.is_fake_ip("198.18.0.1") is True
      and NP.is_fake_ip("::ffff:198.18.0.1") is True
      and NP.is_fake_ip("::ffff:0:c612:2d") is True
      and NP.is_fake_ip("fdfe:dcba:9876::1") is True
      and NP.is_fake_ip("1.1.1.1") is False)

check("is_loopback_host handles localhost, 127.0.0.1, ::1, [::1], ::ffff:127.0.0.1",
      all(NP.is_loopback_host(h) for h in ("localhost", "127.0.0.1", "::1", "[::1]", "::ffff:127.0.0.1"))
      and not NP.is_loopback_host("10.0.0.1")
      and not NP.is_loopback_host(""))

check("validate_http_proxy_url & mask_proxy_url unify http-only checks and credential masking",
      NP.validate_http_proxy_url("http://u:p@127.0.0.1:7890")[1] == ""
      and bool(NP.validate_http_proxy_url("https://u:p@127.0.0.1:8443")[1])
      and bool(NP.validate_http_proxy_url("socks5://127.0.0.1:1080")[1])
      and NP.validate_http_proxy_url("none", allow_direct=True) == ("direct", "")
      and NP.mask_proxy_url("http://alice:secret@proxy.local:8080/path") == "http://***@proxy.local:8080")

with mock.patch.dict(os.environ, {"QD_TEST_B5_ON": "yes", "QD_TEST_B5_OFF": "0", "QD_TEST_B5_BAD": "maybe"}):
    check("env_bool handles truthy, falsy, missing, and unknown values consistently",
          NP.env_bool("QD_TEST_B5_ON", False) is True
          and NP.env_bool("QD_TEST_B5_OFF", True) is False
          and NP.env_bool("QD_TEST_B5_MISSING", True) is True
          and NP.env_bool("QD_TEST_B5_BAD", False) is False)

check("core modules wire through qoder_net_policy and Dockerfile copies qoder_net_policy.py",
      P._is_fake_ip is NP.is_fake_ip
      and P._host_boundary_violation is NP.host_boundary_violation
      and A._is_fake_ip is NP.is_fake_ip
      and A._host_boundary_violation is NP.host_boundary_violation
      and WT._ip_is_public("64:ff9b::100.64.0.1") is False
      and EW._ip_is_public("64:ff9b::100.64.0.1") is False
      and ST._mask_proxy_url("http://u:p@1.2.3.4:8080") == "http://***@1.2.3.4:8080"
      and "qoder_net_policy.py" in open(os.path.join(ROOT, "Dockerfile"), encoding="utf-8").read())


# ================================================================ 3) qoder_sign, qoder_agents, qoder_catalog, README
print("[3] qoder_sign DPAPI/CosySessionCache, qoder_agents CLI/0o600, qoder_catalog paren fallback, README")
_sign_src = open(os.path.join(ROOT, "qoder_sign.py"), encoding="utf-8").read()
check("qoder_sign uses WinDLL('crypt32', use_last_error=True) for both protect and unprotect",
      _sign_src.count('WinDLL("crypt32", use_last_error=True)') == 2
      and "windll.crypt32" not in _sign_src)

_cache = SG.CosySessionCache()
_orig_salt = FP.get_install_salt()
try:
    FP.set_install_salt("salt-A")
    _acc_obj = types.SimpleNamespace(
        uid="u-cache-1", nickname="n", access_token="tok-same", refresh_token="r1",
        user_type="personal", organization_id="org-1", organization_name="Org1",
        realm="intl", organization_tags=["t1"],
    )
    _s1 = _cache.get(_acc_obj)
    _s2 = _cache.get(_acc_obj)
    _acc_obj.organization_id = "org-2"
    _s3 = _cache.get(_acc_obj)
    _acc_obj.user_type = "enterprise"
    _s4 = _cache.get(_acc_obj)
    FP.set_install_salt("salt-B")
    _s5 = _cache.get(_acc_obj)
finally:
    FP.set_install_salt(_orig_salt)
check("CosySessionCache invalidates on org_id, user_type, and install_salt change even with same access_token",
      _s1 is _s2 and _s3 is not _s1 and _s4 is not _s3 and _s5 is not _s4)

# qoder_agents CLI flag parsing with --no-models before other options
_captured = {}
def _fake_plan(cid, burl, akey, model=None, models=None):
    _captured.update(client=cid, base_url=burl, api_key=akey, model=model, models=models)
    return {"files": []}

with mock.patch.object(AG, "plan", side_effect=_fake_plan), \
     mock.patch.object(AG, "fetch_models_from_gateway", side_effect=AssertionError("must not fetch with --no-models")):
    _rc_ag = AG.main(["plan", "--no-models", "--client", "aider", "--base-url", "http://127.0.0.1:8790", "--key", "sk-test", "--model", "Qwen3.8-Max"])
check("qoder_agents.main parses --no-models before key-value flags without shifting args",
      _rc_ag == 0
      and _captured.get("client") == "aider"
      and _captured.get("base_url") == "http://127.0.0.1:8790"
      and _captured.get("api_key") == "sk-test"
      and _captured.get("model") == "Qwen3.8-Max"
      and _captured.get("models") == [],
      (_rc_ag, _captured))

_ag_src = open(os.path.join(ROOT, "qoder_agents.py"), encoding="utf-8").read()
check("qoder_agents._atomic_write_bytes enforces 0o600 on POSIX and drops zip(argv[1::2], argv[2::2])",
      "os.chmod(tmp, 0o600)" in _ag_src and "argv[1::2]" not in _ag_src)

# qoder_catalog parenthetical display fallback
_expect_key = CAT.resolve_upstream_key("Qwen3.8-Max")
_paren_key = CAT.resolve_upstream_key("legacy_nonexistent_id (Qwen3.8-Max)")
check("qoder_catalog.resolve_upstream_key falls back to parenthetical display name when prefix key unknown",
      bool(_expect_key) and _paren_key == _expect_key, (_expect_key, _paren_key))

_readme = open(os.path.join(ROOT, "README.md"), encoding="utf-8").read()
check("README.md aligns 5-language support and desktop direct/system-proxy switching",
      "中英双语" not in _readme
      and "一键切换本机/局域网模式" not in _readme
      and "5 种语言" in _readme
      and "直连 / 系统代理" in _readme)


# ================================================================ 4) WebUI deps & i18n cleanup
print("[4] WebUI package.json unused dependency cleanup & dead i18n namespace removal")
_wpkg = json.loads(open(os.path.join(ROOT, "web", "package.json"), encoding="utf-8").read())
_wdeps = set((_wpkg.get("dependencies") or {}).keys())
_removed_deps = (
    "@floating-ui/react", "@radix-ui/react-checkbox", "@radix-ui/react-dialog",
    "@radix-ui/react-dropdown-menu", "@radix-ui/react-hover-card", "@radix-ui/react-progress",
    "@radix-ui/react-toggle", "@radix-ui/react-toggle-group", "@tabler/icons-react",
    "@tanstack/react-table", "@tanstack/react-virtual", "cmdk", "date-fns",
    "embla-carousel-react", "react-day-picker", "react-dropzone", "react-obj-view",
    "react-use-measure",
)
check("web/package.json removes all 18 zero-reference dependencies",
      not (_wdeps & set(_removed_deps)), sorted(_wdeps & set(_removed_deps)))

_dead_ns = ("claim", "dbMaintenance", "gatewayCors", "pgSync", "redPacket", "region", "security", "update", "updatePanel", "watchdog")
_locales_clean = True
for _loc in ("zh-CN", "zh-TW", "en", "ja", "ko"):
    _ld = json.loads(open(os.path.join(ROOT, "web", "lib", "i18n", "locales", _loc + ".json"), encoding="utf-8").read())
    if any(ns in _ld for ns in _dead_ns):
        _locales_clean = False
check("all 5 locale JSONs remove dead legacy namespaces while preserving phrases",
      _locales_clean)

finish()
