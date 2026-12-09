"""P2 review hygiene regression suite: unified version bumper, WebUI dead-code/Radix/bundle
splitting invariants, locale placeholder cleanup, and stale doc removal.
"""
import importlib.util
import io
import json
import os
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _suite_head import *  # noqa: F401,F403

P, A = bootstrap()
declare_suite(
    __file__,
    [
        "scripts/bump_version.py",
        "web/package.json",
        "web/lib/api.ts",
        "web/app/(main)/dashboard/page.tsx",
        "web/app/(main)/stats/page.tsx",
        "web/app/(main)/accounts/page.tsx",
        "web/components/common/layout/ManagementBar.tsx",
    ],
)

_spec = importlib.util.spec_from_file_location(
    "bump_version", os.path.join(ROOT, "scripts", "bump_version.py")
)
BV = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(BV)

print("[P2-1] Unified version checker & bumper (scripts/bump_version.py)")
_base, _slots, _errs = BV.check_versions(ROOT, require_changelog=True)
check("live repo passes bump_version --check --require-changelog",
      not _errs and len(_slots) == 11 and _base == P.VERSION,
      {"base": _base, "slots": len(_slots), "errors": _errs})

with tempfile.TemporaryDirectory(prefix="p2-bump-") as td:
    for rel in (
        "qoder_proxy.py",
        "windows/desktop/qoder2api.cs",
        "windows/desktop/qoder2api.manifest",
        "windows/installer/qoder2apiSetup.cs",
        "windows/installer/qoder2apiSetup.manifest",
        "web/package.json",
        "web/package-lock.json",
        "docs/deployment.md",
        "CHANGELOG.md",
    ):
        src = os.path.join(ROOT, *rel.split("/"))
        dst = os.path.join(td, *rel.split("/"))
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.copy2(src, dst)

    _bad_rejected = False
    try:
        BV.bump_versions(td, "not-a-semver")
    except ValueError:
        _bad_rejected = True
    check("bump_versions rejects invalid semver", _bad_rejected)

    _ver, _changes = BV.bump_versions(td, "v2.3.4", dry_run=False)
    _b2, _s2, _e2 = BV.check_versions(td, expected_tag="v2.3.4")
    _dep_txt = io.open(os.path.join(td, "docs", "deployment.md"), encoding="utf-8").read()
    check("bump_versions updates all 8 files / 11 slots cleanly to 2.3.4",
          _ver == "2.3.4" and _b2 == "2.3.4" and not _e2
          and len(_changes) == 8 and "`2.3`" in _dep_txt and "`2.3.4`" in _dep_txt,
          {"ver": _ver, "errors": _e2})

print("[P2-2] WebUI dead code, Radix unification & dynamic code-splitting")
_pkg = json.loads(io.open(os.path.join(ROOT, "web", "package.json"), encoding="utf-8").read())
_deps = _pkg.get("dependencies") or {}
_legacy_radix = [k for k in _deps if k.startswith("@radix-ui/")]
check("web/package.json unified on radix-ui (zero duplicate @radix-ui/* direct deps)",
      "radix-ui" in _deps and not _legacy_radix, _legacy_radix)

_api_txt = io.open(os.path.join(ROOT, "web", "lib", "api.ts"), encoding="utf-8").read()
_dead_apis = [
    name for name in (
        "redPacketApi", "claimApi", "tokenApi", "tapApi",
        "securityApi", "watchdogApi", "pgSyncApi", "maintenanceApi",
    )
    if name in _api_txt
]
check("dead WorkBuddy API objects removed from web/lib/api.ts", not _dead_apis, _dead_apis)

for _rel in (
    "web/lib/reload-state.ts",
    "web/lib/schedule-validation.ts",
    "web/lib/tap.ts",
    "web/lib/upstream-schedule.ts",
):
    check("dead WorkBuddy lib removed: %s" % _rel, not os.path.exists(os.path.join(ROOT, *_rel.split("/"))))

_dash_txt = io.open(os.path.join(ROOT, "web", "app", "(main)", "dashboard", "page.tsx"), encoding="utf-8").read()
_stats_txt = io.open(os.path.join(ROOT, "web", "app", "(main)", "stats", "page.tsx"), encoding="utf-8").read()
_accts_txt = io.open(os.path.join(ROOT, "web", "app", "(main)", "accounts", "page.tsx"), encoding="utf-8").read()
_bar_txt = io.open(os.path.join(ROOT, "web", "components", "common", "layout", "ManagementBar.tsx"), encoding="utf-8").read()
check("dashboard and stats dynamically split Recharts instead of static import",
      "from 'recharts'" not in _dash_txt
      and "from 'recharts'" not in _stats_txt
      and "next/dynamic" in _dash_txt
      and "next/dynamic" in _stats_txt)
check("accounts page and ManagementBar dynamically load heavy dialogs",
      "next/dynamic" in _accts_txt and "next/dynamic" in _bar_txt)

print("[P2-3] Locale placeholders & stale docs cleanup")
_wb_hits = []
for _loc in ("zh-CN", "zh-TW", "en", "ja", "ko"):
    _lt = io.open(os.path.join(ROOT, "web", "lib", "i18n", "locales", "%s.json" % _loc), encoding="utf-8").read()
    if "workbuddy2api-g2" in _lt:
        _wb_hits.append(_loc)
check("zero workbuddy2api-g2 placeholders remain across all 5 locales", not _wb_hits, _wb_hits)

_stale = [
    rel for rel in (
        "docs/claude-autostop-validation.md",
        "docs/admin-redesign-local.md",
        "docs/routing-workbench-local.md",
        "docs/release-v1.8.1.md",
        "docs/release-v1.9.0.md",
        "docs/release-v1.9.1.md",
        "docs/release-v1.9.2.md",
        "docs/release-v1.9.3.md",
    )
    if os.path.exists(os.path.join(ROOT, *rel.split("/")))
]
check("stale upstream local drafts and legacy v1.8/v1.9 release docs removed", not _stale, _stale)

finish()
