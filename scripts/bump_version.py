#!/usr/bin/env python3
"""Unified version checker and bumper for qoder2api.

Keeps every version declaration across Python, C# desktop/installer, XML manifests,
Next.js package/lockfile, and deployment docs strictly synchronized.

Usage:
    python scripts/bump_version.py --check
    python scripts/bump_version.py --check --require-changelog
    python scripts/bump_version.py 1.1.5 --dry-run
    python scripts/bump_version.py 1.1.5
"""

import argparse
import io
import json
import os
import re
import sys

SEMVER_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")
ROOT_DEFAULT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _read_text(path):
    with io.open(path, "r", encoding="utf-8", newline="") as fh:
        return fh.read()


def _write_text(path, text):
    with io.open(path, "w", encoding="utf-8", newline="") as fh:
        fh.write(text)


def _normalize_version(raw):
    ver = (raw or "").strip()
    if ver.startswith(("v", "V")):
        ver = ver[1:]
    if not SEMVER_RE.match(ver):
        raise ValueError("invalid semver %r: expected X.Y.Z" % (raw,))
    return ver


def _extract_regex(text, pattern, label):
    m = re.search(pattern, text)
    if not m:
        raise ValueError("pattern not found for %s" % label)
    return m.group(1)


def _replace_regex_exact(text, pattern, repl_fn, label, expected_count=1):
    count = [0]

    def _sub(match):
        count[0] += 1
        return repl_fn(match)

    out = re.sub(pattern, _sub, text)
    if count[0] != expected_count:
        raise ValueError(
            "%s: expected %d match(es), found %d" % (label, expected_count, count[0])
        )
    return out


def collect_versions(root):
    """Return ordered list of (slot_name, rel_path, actual_version, normalized_semver)."""
    slots = []

    def _add(slot, rel, actual, norm):
        slots.append((slot, rel, actual, norm))

    def _p(rel):
        return os.path.join(root, *rel.split("/"))

    # 1. qoder_proxy.py
    proxy_rel = "qoder_proxy.py"
    proxy_ver = _extract_regex(
        _read_text(_p(proxy_rel)), r'VERSION\s*=\s*"([^"]+)"', proxy_rel
    )
    _add("qoder_proxy.VERSION", proxy_rel, proxy_ver, proxy_ver)

    # 2. windows/desktop/qoder2api.cs
    desk_rel = "windows/desktop/qoder2api.cs"
    desk_txt = _read_text(_p(desk_rel))
    for attr in ("AssemblyVersion", "AssemblyFileVersion"):
        v = _extract_regex(desk_txt, r'%s\("([^"]+)"\)' % attr, "%s:%s" % (desk_rel, attr))
        _add("desktop.%s" % attr, desk_rel, v, v[:-2] if v.endswith(".0") else v)

    # 3. windows/desktop/qoder2api.manifest
    dman_rel = "windows/desktop/qoder2api.manifest"
    dman_v = _extract_regex(
        _read_text(_p(dman_rel)), r'assemblyIdentity\s+version="([^"]+)"', dman_rel
    )
    _add("desktop.manifest", dman_rel, dman_v, dman_v[:-2] if dman_v.endswith(".0") else dman_v)

    # 4. windows/installer/qoder2apiSetup.cs
    setup_rel = "windows/installer/qoder2apiSetup.cs"
    setup_txt = _read_text(_p(setup_rel))
    for attr in ("AssemblyVersion", "AssemblyFileVersion"):
        v = _extract_regex(setup_txt, r'%s\("([^"]+)"\)' % attr, "%s:%s" % (setup_rel, attr))
        _add("installer.%s" % attr, setup_rel, v, v[:-2] if v.endswith(".0") else v)

    # 5. windows/installer/qoder2apiSetup.manifest
    sman_rel = "windows/installer/qoder2apiSetup.manifest"
    sman_v = _extract_regex(
        _read_text(_p(sman_rel)), r'assemblyIdentity\s+version="([^"]+)"', sman_rel
    )
    _add("installer.manifest", sman_rel, sman_v, sman_v[:-2] if sman_v.endswith(".0") else sman_v)

    # 6. web/package.json
    pkg_rel = "web/package.json"
    pkg_v = str(json.loads(_read_text(_p(pkg_rel))).get("version") or "")
    _add("web/package.json", pkg_rel, pkg_v, pkg_v)

    # 7. web/package-lock.json
    lock_rel = "web/package-lock.json"
    lock_data = json.loads(_read_text(_p(lock_rel)))
    lock_root = str(lock_data.get("version") or "")
    lock_pkg = str(((lock_data.get("packages") or {}).get("") or {}).get("version") or "")
    _add("web/package-lock.json:version", lock_rel, lock_root, lock_root)
    _add("web/package-lock.json:packages['']", lock_rel, lock_pkg, lock_pkg)

    # 8. docs/deployment.md (pinned tag row)
    dep_rel = "docs/deployment.md"
    dep_txt = _read_text(_p(dep_rel))
    dep_v = _extract_regex(dep_txt, r"\|\s*`(\d+\.\d+\.\d+)`\s*\|\s*固定版本", dep_rel)
    _add("docs/deployment.md:fixed_tag", dep_rel, dep_v, dep_v)

    return slots


def has_changelog_entry(root, version):
    path = os.path.join(root, "CHANGELOG.md")
    if not os.path.isfile(path):
        return False
    text = _read_text(path)
    return bool(re.search(r"^##\s+\[?v?%s\]?(?:\s|$|—|-)" % re.escape(version), text, re.M))


def check_versions(root, expected_tag="", require_changelog=False):
    slots = collect_versions(root)
    base = slots[0][3]
    errors = []
    if not SEMVER_RE.match(base):
        errors.append("qoder_proxy.py VERSION is not valid semver: %r" % (base,))
    for slot, rel, actual, norm in slots:
        if norm != base:
            errors.append("%s (%s) = %s (normalized %s) != %s" % (slot, rel, actual, norm, base))
        if slot.startswith(("desktop.", "installer.")) and actual != ("%s.0" % base):
            errors.append("%s (%s) = %s != %s.0" % (slot, rel, actual, base))
    if expected_tag:
        want = _normalize_version(expected_tag)
        if want != base:
            errors.append("tag %s != source version %s" % (expected_tag, base))
    if require_changelog and not has_changelog_entry(root, base):
        errors.append("CHANGELOG.md missing section header for v%s" % base)
    return base, slots, errors


def bump_versions(root, new_version, dry_run=False):
    ver = _normalize_version(new_version)
    ver4 = "%s.0" % ver
    m = SEMVER_RE.match(ver)
    minor = "%s.%s" % (m.group(1), m.group(2))

    def _p(rel):
        return os.path.join(root, *rel.split("/"))

    changes = []

    def _apply(rel, updater):
        path = _p(rel)
        before = _read_text(path)
        after = updater(before)
        changed = before != after
        changes.append((rel, changed))
        if changed and not dry_run:
            _write_text(path, after)

    # 1. qoder_proxy.py
    _apply(
        "qoder_proxy.py",
        lambda s: _replace_regex_exact(
            s, r'(VERSION\s*=\s*")([^"]+)(")', lambda g: g.group(1) + ver + g.group(3), "qoder_proxy.py"
        ),
    )

    # 2 & 4. C# desktop + installer
    for cs_rel in ("windows/desktop/qoder2api.cs", "windows/installer/qoder2apiSetup.cs"):
        def _upd_cs(s, _rel=cs_rel):
            s = _replace_regex_exact(
                s, r'(AssemblyVersion\(")([^"]+)("\))',
                lambda g: g.group(1) + ver4 + g.group(3), _rel + ":AssemblyVersion"
            )
            s = _replace_regex_exact(
                s, r'(AssemblyFileVersion\(")([^"]+)("\))',
                lambda g: g.group(1) + ver4 + g.group(3), _rel + ":AssemblyFileVersion"
            )
            return s
        _apply(cs_rel, _upd_cs)

    # 3 & 5. XML manifests
    for man_rel in ("windows/desktop/qoder2api.manifest", "windows/installer/qoder2apiSetup.manifest"):
        _apply(
            man_rel,
            lambda s, _rel=man_rel: _replace_regex_exact(
                s, r'(assemblyIdentity\s+version=")([^"]+)(")',
                lambda g: g.group(1) + ver4 + g.group(3), _rel
            ),
        )

    # 6. web/package.json
    _apply(
        "web/package.json",
        lambda s: _replace_regex_exact(
            s, r'("name"\s*:\s*"qoder2api-web"\s*,\s*\r?\n\s*"version"\s*:\s*")([^"]+)(")',
            lambda g: g.group(1) + ver + g.group(3), "web/package.json"
        ),
    )

    # 7. web/package-lock.json (root version + packages[""].version only)
    def _upd_lock(s):
        s = _replace_regex_exact(
            s, r'(\A\{\s*\r?\n\s*"name"\s*:\s*"qoder2api-web"\s*,\s*\r?\n\s*"version"\s*:\s*")([^"]+)(")',
            lambda g: g.group(1) + ver + g.group(3), "web/package-lock.json:root"
        )
        s = _replace_regex_exact(
            s, r'("packages"\s*:\s*\{\s*\r?\n\s*""\s*:\s*\{\s*\r?\n\s*"name"\s*:\s*"qoder2api-web"\s*,\s*\r?\n\s*"version"\s*:\s*")([^"]+)(")',
            lambda g: g.group(1) + ver + g.group(3), "web/package-lock.json:packages['']"
        )
        return s

    _apply("web/package-lock.json", _upd_lock)

    # 8. docs/deployment.md (minor series + fixed tag rows)
    def _upd_dep(s):
        s = _replace_regex_exact(
            s, r'(\|\s*`)(\d+\.\d+)(`\s*\|\s*)(\d+\.\d+)(\.x 系列的最新版)',
            lambda g: g.group(1) + minor + g.group(3) + minor + g.group(5),
            "docs/deployment.md:minor"
        )
        s = _replace_regex_exact(
            s, r'(\|\s*`)(\d+\.\d+\.\d+)(`\s*\|\s*固定版本)',
            lambda g: g.group(1) + ver + g.group(3),
            "docs/deployment.md:fixed"
        )
        return s

    _apply("docs/deployment.md", _upd_dep)
    return ver, changes


def main(argv=None):
    ap = argparse.ArgumentParser(description="Check or bump qoder2api version across all release files.")
    ap.add_argument("version", nargs="?", help="New semantic version (e.g. 1.1.5 or v1.1.5)")
    ap.add_argument("--check", action="store_true", help="Verify all version files are synchronized")
    ap.add_argument("--tag", default="", help="Optional git tag to assert against source VERSION")
    ap.add_argument("--require-changelog", action="store_true", help="Fail --check if CHANGELOG.md lacks current version")
    ap.add_argument("--dry-run", action="store_true", help="Preview bump changes without writing files")
    ap.add_argument("--root", default=ROOT_DEFAULT, help="Repository root directory")
    args = ap.parse_args(argv)

    if args.check or not args.version:
        base, slots, errors = check_versions(
            args.root, expected_tag=args.tag, require_changelog=args.require_changelog
        )
        for slot, rel, actual, _ in slots:
            print("  %-36s %s (%s)" % (slot, actual, rel))
        if errors:
            for err in errors:
                print("ERROR: %s" % err, file=sys.stderr)
            return 1
        print("OK: all %d version slots match %s" % (len(slots), base))
        return 0

    ver, changes = bump_versions(args.root, args.version, dry_run=args.dry_run)
    prefix = "[dry-run] " if args.dry_run else ""
    for rel, changed in changes:
        print("%s%s: %s" % (prefix, rel, "updated" if changed else "unchanged"))
    if not args.dry_run:
        _, _, errors = check_versions(args.root, expected_tag=ver)
        if errors:
            for err in errors:
                print("ERROR: %s" % err, file=sys.stderr)
            return 1
        print("OK: bumped all release files to %s" % ver)
        if not has_changelog_entry(args.root, ver):
            print("NOTE: remember to add a `## v%s` section to CHANGELOG.md before tagging." % ver)
    return 0


if __name__ == "__main__":
    sys.exit(main())
