# -*- coding: utf-8 -*-
"""一键更新（面板「一键更新」按钮）。

设计约束（这是**改自己代码**的操作，宁可失败也不能半更新）：

1. 来源固定：只从 GitHub 官方 release 的源码 tarball 拉取，不接受任意 URL。
2. 先校验后落盘：解压到临时目录 -> 逐个 compile 校验 -> 读 VERSION 必须等于目标
   tag -> 才开始替换。
3. 先备份后替换：本次会被覆盖的每个文件都先复制到 backups/update-<from>-<ts>/；
   任何一步失败就从备份回滚。
4. 不碰数据：accounts/、python/ 运行时、backups/、.git/、日志/PID 一律跳过。
5. 容器不自杀：Docker 里替换代码没有意义（镜像重建会覆盖），直接给指令。
6. 单飞：同一时刻只允许一个更新任务。
"""
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.request

REPO = "winter-maple/qoder-manager"
TARBALL_URL = "https://github.com/%s/archive/refs/tags/%s.tar.gz" % (REPO, "%s")

PROTECTED_TOP = {
    ".git", "accounts", "backups", "python", "_acc", "logs", "usage", "node_modules",
    ".venv", "venv", "__pycache__", ".idea", ".vscode",
}

COPY_SUFFIXES = (".py", ".html", ".md", ".json", ".bat", ".sh", ".txt",
                 ".yml", ".yaml", ".cfg", ".toml", ".ini", ".css", ".js",
                 ".mjs", ".ts", ".tsx", ".svg", ".png", ".ico", ".woff",
                 ".woff2", ".webp")

_TAG_RE = re.compile(r"^v?\d+\.\d+\.\d+(?:[-+][A-Za-z0-9._-]+)?$")
_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_CHECKSUM_ASSET_NAMES = ("sha256sums", "sha256sums.txt", "checksums.txt")

_LOCK = threading.Lock()
_STATE = {"running": False, "last": None}


def _log(msg, level="INFO"):
    try:
        print("[updater] %s %s" % (level, msg), flush=True)
    except Exception:
        pass


def _version_tuple(value):
    out = []
    for chunk in str(value or "").lstrip("vV").split("."):
        digits = ""
        for ch in chunk:
            if ch.isdigit():
                digits += ch
            else:
                break
        out.append(int(digits or 0))
    while len(out) < 3:
        out.append(0)
    return tuple(out[:3])


def _in_container():
    try:
        if os.path.exists("/.dockerenv"):
            return True
        with open("/proc/1/cgroup", encoding="utf-8", errors="ignore") as fh:
            blob = fh.read()
        return ("docker" in blob) or ("containerd" in blob) or ("kubepods" in blob)
    except Exception:
        return False


def validate_tag(tag):
    """Validate release tag format before embedding in GitHub tarball URL."""
    val = str(tag or "").strip()
    if not val or not _TAG_RE.fullmatch(val):
        raise ValueError("invalid release tag: %r" % (val,))
    return val


def _sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(64 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest().lower()


def _parse_sha256sums(text):
    """Parse standard `<64-hex>  <filename>` SHA256SUMS lines -> {name: hex}."""
    out = {}
    for line in str(text or "").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split(None, 1)
        if len(parts) != 2:
            continue
        digest, name = parts[0].strip().lower(), parts[1].strip().lstrip("*")
        if _SHA256_RE.fullmatch(digest) and name:
            out[name.replace("\\", "/").lstrip("./")] = digest
    return out


def verify_tarball_sha256(tar_path, expected_sha256):
    """Verify downloaded release tarball against expected SHA-256 hex digest."""
    want = str(expected_sha256 or "").strip().lower()
    if not _SHA256_RE.fullmatch(want):
        return "invalid expected SHA-256 digest"
    got = _sha256_file(tar_path)
    if got != want:
        return "release tarball SHA-256 mismatch: expected=%s got=%s" % (want[:16], got[:16])
    return ""


def verify_release_manifest(release_root):
    """If the extracted release ships a SHA256SUMS manifest, verify all entries fail-closed."""
    manifest_path = None
    for cand in ("SHA256SUMS", "SHA256SUMS.txt"):
        p = os.path.join(release_root, cand)
        if os.path.isfile(p):
            manifest_path = p
            break
    if not manifest_path:
        return ""
    try:
        with io.open(manifest_path, encoding="utf-8") as fh:
            entries = _parse_sha256sums(fh.read())
    except Exception as exc:
        return "cannot read release SHA256SUMS: %s" % exc
    if not entries:
        return "release SHA256SUMS is empty or invalid"
    root_abs = os.path.abspath(release_root)
    for rel, expected in entries.items():
        if rel.startswith("/") or ".." in rel.split("/"):
            return "release SHA256SUMS contains invalid path: %s" % rel
        full = os.path.abspath(os.path.join(release_root, rel))
        if not (full == root_abs or full.startswith(root_abs + os.sep)):
            return "release SHA256SUMS escapes release root: %s" % rel
        if not os.path.isfile(full):
            return "release SHA256SUMS missing file: %s" % rel
        got = _sha256_file(full)
        if got != expected:
            return "release SHA256SUMS mismatch for %s" % rel
    return ""


def _resolve_release_tarball_sha256(rel, expected_sha256="", timeout=15):
    """Resolve expected tarball SHA-256 from arg, env, or release SHA256SUMS asset."""
    direct = str(expected_sha256 or os.environ.get("QD_UPDATE_SHA256") or "").strip()
    if direct:
        return direct
    if rel.get("sha256"):
        return str(rel["sha256"]).strip()
    sums_url = str(rel.get("checksums_url") or "").strip()
    if not sums_url:
        return ""
    req = urllib.request.Request(sums_url, headers={"User-Agent": "qoder-proxy-updater"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        text = resp.read(256 * 1024).decode("utf-8", "replace")
    entries = _parse_sha256sums(text)
    tag = str(rel.get("tag") or "")
    for key in (
        "%s.tar.gz" % tag,
        "%s.tar.gz" % tag.lstrip("vV"),
        "source.tar.gz",
        "release.tar.gz",
    ):
        if key in entries:
            return entries[key]
    for name, digest in entries.items():
        if name.endswith(".tar.gz") and (not tag or tag in name or tag.lstrip("vV") in name):
            return digest
    return ""


def latest_release(timeout=8):
    """读 GitHub 最新 release（tag / 页面地址 / tarball 地址 / 可选校验资产）。"""
    url = "https://api.github.com/repos/%s/releases/latest" % REPO
    req = urllib.request.Request(url, headers={
        "Accept": "application/vnd.github+json",
        "User-Agent": "qoder-proxy-updater",
    })
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    tag = validate_tag(data.get("tag_name"))
    checksums_url = ""
    for asset in data.get("assets") or []:
        if not isinstance(asset, dict):
            continue
        aname = str(asset.get("name") or "").strip().lower()
        aurl = str(asset.get("browser_download_url") or "").strip()
        if aname in _CHECKSUM_ASSET_NAMES and aurl.startswith("https://"):
            checksums_url = aurl
            break
    return {"tag": tag, "version": tag.lstrip("vV"),
            "url": str(data.get("html_url") or ""),
            "tarball": TARBALL_URL % tag,
            "checksums_url": checksums_url}


def _download(url, dest, timeout=120):
    req = urllib.request.Request(url, headers={"User-Agent": "qoder-proxy-updater"})
    with urllib.request.urlopen(req, timeout=timeout) as resp, open(dest, "wb") as fh:
        shutil.copyfileobj(resp, fh)
    return dest


_SPECIAL_WINDOWS_NAME = re.compile(r"^(?:CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³])$", re.I)
_MAX_RELEASE_BYTES = 256 * 1024 * 1024


def _safe_members(tar):
    out, seen = [], set()
    total = 0
    for m in tar:
        name = m.name.rstrip("/") if m.isdir() else m.name
        parts = name.split("/")
        if not (m.isdir() or m.type in (tarfile.REGTYPE, tarfile.AREGTYPE)):
            raise RuntimeError("release archive contains unsupported member types")
        if any(not p or p in (".", "..") or p.endswith((".", " "))
               or _SPECIAL_WINDOWS_NAME.fullmatch(p.split(".", 1)[0])
               or any(c in '\\:*?"<>|' or ord(c) < 32 for c in p) for p in parts):
            raise RuntimeError("release archive contains an invalid path")
        normalized = name.casefold()
        if normalized in seen or (len(parts) == 1 and not m.isdir()):
            raise RuntimeError("release archive contains conflicting paths")
        seen.add(normalized)
        total += m.size
        if len(out) >= 20_000 or m.size < 0 or total > _MAX_RELEASE_BYTES:
            raise RuntimeError("release archive exceeds size limits")
        out.append((m, parts))
    return out


def _extract(tarball, dest):
    """Copy only regular file bytes and create directories in a new staging area."""
    with tarfile.open(tarball, "r:*") as tar:
        members = _safe_members(tar)
        roots = {parts[0] for _m, parts in members}
        if len(roots) != 1:
            raise RuntimeError("unexpected release archive layout")
        os.mkdir(dest, mode=0o700)
        for member, parts in members:
            path = os.path.join(dest, *parts)
            if member.isdir():
                os.makedirs(path, exist_ok=True)
                continue
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with tar.extractfile(member) as source, open(path, "xb") as output:
                shutil.copyfileobj(source, output, 64 * 1024)
            if member.mode & 0o111:
                os.chmod(path, os.stat(path).st_mode | 0o100)
    return os.path.join(dest, roots.pop())


def _read_version(path):
    try:
        with io.open(path, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if line.startswith("VERSION") and "=" in line:
                    return line.split("=", 1)[1].strip().strip(chr(34) + chr(39))
    except Exception:
        return ""
    return ""


def plan_update(release_root, root=None):
    """列出会被替换的文件（相对路径），跳过保护路径与非代码文件。"""
    out = []
    for dirpath, dirnames, filenames in os.walk(release_root):
        dirnames[:] = [d for d in dirnames if d not in PROTECTED_TOP
                       and not d.startswith(".tmp")]
        for name in filenames:
            if name.startswith(".tmp"):
                continue
            full = os.path.join(dirpath, name)
            rel = os.path.relpath(full, release_root).replace("\\", "/")
            if rel.split("/")[0] in PROTECTED_TOP:
                continue
            if not name.lower().endswith(COPY_SUFFIXES):
                continue
            out.append(rel)
    return sorted(out)


def _verify_release(release_root, tag):
    """解压后的 release 必须能编译、且 VERSION 与 tag 一致。"""
    main = os.path.join(release_root, "qoder_proxy.py")
    if not os.path.isfile(main):
        return "release has no qoder_proxy.py"
    want = str(tag or "").lstrip("vV")
    got = _read_version(main)
    if not got:
        return "cannot read VERSION from release"
    if _version_tuple(got) != _version_tuple(want):
        return "version mismatch: release=%s tag=%s" % (got, want)
    bad = []
    for dirpath, dirnames, filenames in os.walk(release_root):
        dirnames[:] = [d for d in dirnames if d not in PROTECTED_TOP]
        for name in filenames:
            if not name.endswith(".py"):
                continue
            full = os.path.join(dirpath, name)
            try:
                with io.open(full, encoding="utf-8") as fh:
                    compile(fh.read(), full, "exec")
            except Exception as exc:
                bad.append("%s: %s" % (os.path.relpath(full, release_root),
                                       str(exc)[:80]))
    if bad:
        return "release has broken python files: " + "; ".join(bad[:3])
    manifest_err = verify_release_manifest(release_root)
    if manifest_err:
        return manifest_err
    return ""


def apply_update(root, tag=None, progress=None, expected_sha256="", allow_unverified=None):
    """下载 -> 强校验 -> 备份 -> 替换。返回 {ok, from, to, files, backup, error}。"""
    say = progress or (lambda *a, **k: None)
    if _in_container() and not os.environ.get("QD_UPDATE_ALLOW_CONTAINER"):
        return {"ok": False, "error":
                "运行在容器里：镜像重建会覆盖本地改动，请在宿主机执行 "
                "docker compose pull && docker compose up -d"}
    if allow_unverified is None:
        allow_unverified = str(os.environ.get("QD_UPDATE_ALLOW_UNVERIFIED") or "").strip().lower() \
            in ("1", "on", "true", "yes")
    with _LOCK:
        if _STATE["running"]:
            return {"ok": False, "error": "another update is already running"}
        _STATE["running"] = True
    tmp = tempfile.mkdtemp(prefix="qd-update-")
    backup = ""
    replaced = []
    try:
        rel = latest_release()
        if tag:
            safe_tag = validate_tag(tag)
            if safe_tag.lstrip("vV") != rel["version"]:
                rel = dict(rel, tag=safe_tag, version=safe_tag.lstrip("vV"),
                           tarball=TARBALL_URL % safe_tag, checksums_url="")
        else:
            validate_tag(rel.get("tag"))
        cur = _read_version(os.path.join(root, "qoder_proxy.py"))
        if _version_tuple(cur) >= _version_tuple(rel["version"]):
            return {"ok": True, "from": cur, "to": rel["version"],
                    "files": [], "backup": "", "noop": True,
                    "message": "already up to date"}
        want_sha = _resolve_release_tarball_sha256(rel, expected_sha256=expected_sha256)
        if not want_sha and not allow_unverified:
            return {"ok": False, "error":
                    "release lacks SHA-256 checksum verification (fail-closed); "
                    "publish SHA256SUMS, set QD_UPDATE_SHA256=<sha256>, or set "
                    "QD_UPDATE_ALLOW_UNVERIFIED=1 to override"}
        say("downloading %s" % rel["tarball"])
        tar_path = _download(rel["tarball"], os.path.join(tmp, "rel.tar.gz"))
        if want_sha:
            say("verifying sha256")
            sha_err = verify_tarball_sha256(tar_path, want_sha)
            if sha_err:
                return {"ok": False, "error": sha_err}
        say("extracting")
        release_root = _extract(tar_path, os.path.join(tmp, "x"))
        say("verifying")
        err = _verify_release(release_root, rel["version"])
        if err:
            return {"ok": False, "error": err}
        files = plan_update(release_root, root)
        if not files:
            return {"ok": False, "error": "release contains no updatable files"}
        stamp = time.strftime("%Y%m%d-%H%M%S")
        backup = os.path.join(root, "backups",
                              "update-%s-%s" % (cur or "unknown", stamp))
        say("backing up %d files -> %s" % (len(files), backup))
        for rel_path in files:
            src_old = os.path.join(root, rel_path)
            if not os.path.isfile(src_old):
                continue
            dst = os.path.join(backup, rel_path)
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.copy2(src_old, dst)
        say("replacing")
        for rel_path in files:
            src = os.path.join(release_root, rel_path)
            dst = os.path.join(root, rel_path)
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            replaced.append(rel_path)
            shutil.copy2(src, dst)
        new_ver = _read_version(os.path.join(root, "qoder_proxy.py"))
        if _version_tuple(new_ver) != _version_tuple(rel["version"]):
            raise RuntimeError("post-update version mismatch: %s" % new_ver)
        _STATE["last"] = {"at": time.time(), "from": cur, "to": new_ver,
                          "files": len(files), "backup": backup}
        return {"ok": True, "from": cur, "to": new_ver, "files": files,
                "backup": backup}
    except Exception as exc:
        _log("update failed: %s" % exc, level="ERROR")
        if replaced and backup and os.path.isdir(backup):
            say("rolling back %d files" % len(replaced))
            for rel_path in replaced:
                src = os.path.join(backup, rel_path)
                if os.path.isfile(src):
                    try:
                        shutil.copy2(src, os.path.join(root, rel_path))
                    except Exception:
                        pass
        return {"ok": False, "error": str(exc)[:300],
                "rolled_back": bool(replaced and backup)}
    finally:
        with _LOCK:
            _STATE["running"] = False
        shutil.rmtree(tmp, ignore_errors=True)


def schedule_restart(argv, delay=1.2):
    """延迟重启自己：起一个新进程（同一 argv/cwd），然后退出当前进程。"""
    args = [sys.executable]
    for item in (argv or []):
        args.append(item)
    if len(args) < 2:
        return False

    def _run():
        time.sleep(delay)
        try:
            subprocess.Popen(args, cwd=os.getcwd(), close_fds=True)
        except Exception as exc:
            _log("restart failed: %s" % exc, level="ERROR")
            return
        os._exit(0)

    threading.Thread(target=_run, daemon=True).start()
    return True


def state():
    return {"running": _STATE["running"], "last": _STATE["last"]}