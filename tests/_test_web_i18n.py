# -*- coding: utf-8 -*-
"""Regression suite: Web UI i18n dictionary parity, placeholder integrity, and hardcoded-CJK guard.

    python tests/_test_web_i18n.py
"""
import json
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _suite_head import *  # noqa: F401,F403

P, A = bootstrap()
declare_suite(__file__, ["web/lib/i18n/locales/zh-CN.json"])

REPO_ROOT = Path(__file__).resolve().parent.parent
WEB_ROOT = REPO_ROOT / "web"
LOCALES_DIR = WEB_ROOT / "lib" / "i18n" / "locales"
LOCALES = ["zh-CN", "zh-TW", "en", "ja", "ko"]
CJK_RE = re.compile(r"[\u4e00-\u9fff]")
PLACEHOLDER_RE = re.compile(r"\{(\w+)\}")
T_CALL_RE = re.compile(r"""\b(?:t|tStatic)\(\s*['"]([a-zA-Z0-9_.-]+)['"]""")
PLURAL_KEYS = {"zero", "one", "two", "few", "many", "other"}


def _flatten_messages(obj, prefix=""):
    """Flatten nested dict into dotted key -> string | plural-dict (excluding phrases)."""
    out = {}
    if not isinstance(obj, dict):
        return out
    for k, v in obj.items():
        if not prefix and k == "phrases":
            continue
        full = f"{prefix}.{k}" if prefix else k
        if isinstance(v, dict):
            if v and set(v.keys()).issubset(PLURAL_KEYS) and "other" in v:
                out[full] = v
            else:
                out.update(_flatten_messages(v, full))
        else:
            out[full] = v
    return out


def _placeholders(val):
    if isinstance(val, str):
        return set(PLACEHOLDER_RE.findall(val))
    if isinstance(val, dict):
        # Plural objects may omit {count} in `one` ("1 day") while using it in `other`
        # or pass {n}; compare the union across forms.
        ph = set()
        for form_val in val.values():
            if isinstance(form_val, str):
                ph.update(PLACEHOLDER_RE.findall(form_val))
        return ph
    return set()


def _is_simplified_only(ch):
    try:
        ch.encode("big5")
        return False
    except UnicodeEncodeError:
        try:
            ch.encode("gb2312")
            return True
        except UnicodeEncodeError:
            return False


def _strip_comments(text):
    """Strip JS/TS //, /* ... */ and JSX {/* ... */} comments while preserving strings & regexes."""
    out = []
    i = 0
    n = len(text)
    in_str = None
    prev_sig = ""
    REGEX_PRECEDERS = set("=(,[!:?&|;{+\n")
    while i < n:
        ch = text[i]
        if in_str:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(text[i + 1])
                i += 2
                continue
            if ch == in_str:
                in_str = None
                prev_sig = '"'
            i += 1
            continue
        if ch in ('"', "'", "`"):
            in_str = ch
            out.append(ch)
            i += 1
            continue
        if ch == "/" and i + 1 < n and text[i + 1] == "/":
            while i < n and text[i] != "\n":
                i += 1
            continue
        if ch == "/" and i + 1 < n and text[i + 1] == "*":
            i += 2
            while i + 1 < n and not (text[i] == "*" and text[i + 1] == "/"):
                if text[i] == "\n":
                    out.append("\n")
                i += 1
            i += 2
            continue
        if ch == "/" and prev_sig in REGEX_PRECEDERS:
            # Skip JS regex literal /.../flags so quotes/backticks inside regexes don't desync
            out.append(ch)
            i += 1
            in_class = False
            while i < n and text[i] != "\n":
                rc = text[i]
                out.append(rc)
                if rc == "\\" and i + 1 < n:
                    out.append(text[i + 1])
                    i += 2
                    continue
                if rc == "[":
                    in_class = True
                elif rc == "]":
                    in_class = False
                elif rc == "/" and not in_class:
                    i += 1
                    break
                i += 1
            prev_sig = "/"
            continue
        out.append(ch)
        if not ch.isspace():
            prev_sig = ch
        i += 1
    return "".join(out)


# 1) Load & validate all 5 locale files
print("[1] Locale JSON loading and structural parity")
dicts = {}
flat = {}
for loc in LOCALES:
    path = LOCALES_DIR / f"{loc}.json"
    check(f"{loc}.json exists", path.is_file(), str(path))
    data = json.loads(path.read_text(encoding="utf-8"))
    dicts[loc] = data
    flat[loc] = _flatten_messages(data)

zh_keys = set(flat["zh-CN"].keys())
for loc in LOCALES[1:]:
    loc_keys = set(flat[loc].keys())
    missing = sorted(zh_keys - loc_keys)
    extra = sorted(loc_keys - zh_keys)
    check(f"{loc}: no missing structured keys vs zh-CN", not missing, missing[:10])
    check(f"{loc}: no stray extra structured keys vs zh-CN", not extra, extra[:10])

# 2) Placeholder consistency across locales
print("[2] Interpolation placeholder consistency across locales")
for loc in LOCALES[1:]:
    mismatches = []
    for k in sorted(zh_keys & set(flat[loc].keys())):
        ph_zh = _placeholders(flat["zh-CN"][k])
        ph_loc = _placeholders(flat[loc][k])
        if ph_zh != ph_loc:
            mismatches.append((k, sorted(ph_zh), sorted(ph_loc)))
    check(f"{loc}: placeholders match zh-CN", not mismatches, mismatches[:10])

# 3) Phrase table parity across non-zh-CN locales
print("[3] Phrase table parity across zh-TW, en, ja, ko")
base_phrases = set(dicts["en"].get("phrases", {}).keys())
check("en.json has Qoder phrases loaded", len(base_phrases) >= 350, len(base_phrases))
for loc in ["zh-TW", "ja", "ko"]:
    pkeys = set(dicts[loc].get("phrases", {}).keys())
    diff = sorted(base_phrases ^ pkeys)
    check(f"{loc}: phrase keys match en.json", not diff, diff[:10])

# 4) All static t(...) calls in web source exist in all 5 locales
print("[4] Static t(...) keys referenced in web source exist in all locales")
missing_refs = {}
for sub in ["app", "components", "hooks", "lib"]:
    base = WEB_ROOT / sub
    if not base.exists():
        continue
    for p in sorted(base.rglob("*")):
        if not p.is_file() or p.suffix not in (".ts", ".tsx") or "locales" in p.parts:
            continue
        rel = p.relative_to(WEB_ROOT).as_posix()
        text = p.read_text(encoding="utf-8")
        for m in T_CALL_RE.finditer(text):
            key = m.group(1)
            for loc in LOCALES:
                if key not in flat[loc]:
                    missing_refs.setdefault(loc, []).append((key, rel))
for loc in LOCALES:
    check(f"{loc}: zero missing t() references", loc not in missing_refs, missing_refs.get(loc, [])[:10])

# 5) Script & brand hygiene (no Simplified in zh-TW, no CJK in en/ko, no WorkBuddy drift)
print("[5] Script purity and Qoder brand alignment")
tw_simp = []
for k, v in flat["zh-TW"].items():
    vals = [v] if isinstance(v, str) else list(v.values())
    for s in vals:
        if isinstance(s, str):
            bad = [ch for ch in s if CJK_RE.match(ch) and _is_simplified_only(ch)]
            if bad:
                tw_simp.append((k, "".join(sorted(set(bad)))))
for src, s in dicts["zh-TW"].get("phrases", {}).items():
    if isinstance(s, str):
        bad = [ch for ch in s if CJK_RE.match(ch) and _is_simplified_only(ch)]
        if bad:
            tw_simp.append((f"phrases.{src[:30]}", "".join(sorted(set(bad)))))
check("zh-TW contains zero simplified-only characters", not tw_simp, tw_simp[:10])

for loc in ["en", "ko"]:
    stray_cjk = []
    for k, v in flat[loc].items():
        vals = [v] if isinstance(v, str) else list(v.values())
        for s in vals:
            if isinstance(s, str) and CJK_RE.search(s):
                stray_cjk.append((k, s[:60]))
    for src, s in dicts[loc].get("phrases", {}).items():
        if isinstance(s, str) and CJK_RE.search(s):
            stray_cjk.append((f"phrases.{src[:30]}", s[:60]))
    check(f"{loc} contains zero stray CJK characters", not stray_cjk, stray_cjk[:10])

BRAND_RE = re.compile(r"workbuddy|codebuddy|tencent|腾讯|騰訊|テンセント|텐센트", re.I)
for loc in ["zh-TW", "en", "ja", "ko"]:
    drift = []
    for k in sorted(zh_keys & set(flat[loc].keys())):
        zh_v = flat["zh-CN"][k]
        loc_v = flat[loc][k]
        if isinstance(zh_v, str) and isinstance(loc_v, str):
            if BRAND_RE.search(loc_v) and not BRAND_RE.search(zh_v):
                drift.append((k, loc_v[:80]))
    check(f"{loc}: zero legacy WorkBuddy/Tencent brand drift", not drift, drift[:10])

# 6) Hardcoded Chinese UI text guard across web/app & web/components
print("[6] Hardcoded Chinese UI text guard in web/app and web/components")
# Explicit allowlist for non-display backend data key matchers / anchors
ALLOW_LINE_PATTERNS = [
    re.compile(r"startsWith\('手动冷却'\)"),
    re.compile(r"['\"]?智谱 GLM['\"]?\s*:"),
    re.compile(r"腾讯混元\s*:"),
    re.compile(r"自动选择\s*:"),
    re.compile(r"其他\s*:"),
    re.compile(r"s\s*===\s*'免费'"),
    re.compile(r"rawLabel\s*===\s*'(已封禁|限时免费)'"),
    re.compile(r"^(安全|安全加固|新增|新功能|修复|修复与优化|改进|说明|计划中)\s*:"),
    re.compile(r"#免责声明"),
]

ui_leaks = []
for sub in ["app", "components"]:
    base = WEB_ROOT / sub
    for p in sorted(base.rglob("*.tsx")):
        rel = p.relative_to(WEB_ROOT).as_posix()
        cleaned = _strip_comments(p.read_text(encoding="utf-8"))
        for lineno, line in enumerate(cleaned.splitlines(), 1):
            stripped = line.strip()
            if not CJK_RE.search(stripped):
                continue
            if any(pat.search(stripped) for pat in ALLOW_LINE_PATTERNS):
                continue
            ui_leaks.append(f"{rel}:{lineno}: {stripped[:100]}")

check("zero hardcoded Chinese UI strings in web/app and web/components", not ui_leaks, ui_leaks[:15])

finish()
