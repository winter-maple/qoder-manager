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
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.parse
import urllib.request

REPO = "winter-maple/qoder2api"
TARBALL_URL = "https://github.com/%s/archive/refs/tags/%s.tar.gz" % (REPO, "%s")
_ORIG_URLOPEN = urllib.request.urlopen
_TRUSTED_RELEASE_HOSTS = (
    "github.com",
    "api.github.com",
    "codeload.github.com",
    "objects.githubusercontent.com",
    "release-assets.githubusercontent.com",
)

PROTECTED_TOP = {
    ".git", "accounts", "backups", "python", "_acc", "logs", "usage", "node_modules",
    ".venv", "venv", "__pycache__", ".idea", ".vscode",
    "desktop-runtime", "desktop-data", "umid", ".env",
}

COPY_SUFFIXES = (".py", ".html", ".md", ".json", ".bat", ".sh", ".txt",
                 ".yml", ".yaml", ".cfg", ".toml", ".ini", ".css", ".js",
                 ".mjs", ".ts", ".tsx", ".svg", ".png", ".ico", ".woff",
                 ".woff2", ".webp", ".webmanifest")

_TAG_RE = re.compile(r"^v?\d+\.\d+\.\d+(?:[-+][A-Za-z0-9._-]+)?$")
_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_CHECKSUM_ASSET_NAMES = ("sha256sums", "sha256sums.txt", "checksums.txt")

_LOCK = threading.Lock()
_STATE = {"running": False, "last": None, "installer_proc": None}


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


def _validate_release_url(url):
    raw = str(url or "").strip()
    if not raw or any(c.isspace() or ord(c) < 32 for c in raw):
        raise RuntimeError("release URL is invalid")
    parsed = urllib.parse.urlsplit(raw)
    if parsed.scheme.lower() != "https":
        raise RuntimeError("release URL must use https://")
    host = (parsed.hostname or "").lower().rstrip(".")
    if not host:
        raise RuntimeError("release URL missing hostname")
    if host not in _TRUSTED_RELEASE_HOSTS:
        raise RuntimeError("release URL host not trusted: %s" % host)
    return parsed.geturl()


class _SafeGitHubRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        resolved = urllib.parse.urljoin(req.full_url, newurl)
        _validate_release_url(resolved)
        return super().redirect_request(req, fp, code, msg, headers, resolved)


def _proxy_handler_for_updater():
    """Honor configured gateway outbound proxy if present (best-effort, zero hard coupling)."""
    try:
        import qoder_accounts as _qa
        proxies = _qa.effective_global_proxy_map()
        if isinstance(proxies, dict) and proxies:
            return urllib.request.ProxyHandler(proxies)
    except Exception:
        pass
    return None


def _open_release_url(url, headers, timeout):
    safe_url = _validate_release_url(url)
    req = urllib.request.Request(safe_url, headers=headers)
    if urllib.request.urlopen is not _ORIG_URLOPEN:
        return urllib.request.urlopen(req, timeout=timeout)
    handlers = [_SafeGitHubRedirectHandler()]
    ph = _proxy_handler_for_updater()
    if ph is not None:
        handlers.insert(0, ph)
    opener = urllib.request.build_opener(*handlers)
    return opener.open(req, timeout=timeout)


def _resolve_release_installer_sha256(rel, expected_sha256="", timeout=15):
    """Resolve expected Windows installer SHA-256 from arg, env, SHA256SUMS, or .sha256 asset."""
    direct = str(expected_sha256 or os.environ.get("QD_UPDATE_SHA256") or "").strip()
    if direct:
        return direct
    if rel.get("installer_sha256"):
        return str(rel["installer_sha256"]).strip()
    installer_name = str(rel.get("installer_name") or "qoder2apiSetup.exe").strip()
    sums_url = str(rel.get("checksums_url") or "").strip()
    if sums_url:
        try:
            with _open_release_url(sums_url, {"User-Agent": "qoder-proxy-updater"}, timeout=timeout) as resp:
                text = resp.read(256 * 1024).decode("utf-8", "replace")
            entries = _parse_sha256sums(text)
            entries_lower = {k.lower(): v for k, v in entries.items()}
            for cand in (installer_name, "qoder2apiSetup.exe", "QoderManagerSetup.exe"):
                if not cand:
                    continue
                if cand in entries:
                    return entries[cand]
                if cand.lower() in entries_lower:
                    return entries_lower[cand.lower()]
        except Exception:
            pass
    sha_url = str(rel.get("installer_sha256_url") or "").strip()
    if sha_url:
        try:
            with _open_release_url(sha_url, {"User-Agent": "qoder-proxy-updater"}, timeout=timeout) as resp:
                text = resp.read(16 * 1024).decode("utf-8", "replace")
            entries = _parse_sha256sums(text)
            if entries:
                for cand in (installer_name, "qoder2apiSetup.exe", "QoderManagerSetup.exe"):
                    for k, v in entries.items():
                        if k.lower() == cand.lower():
                            return v
                return next(iter(entries.values()))
            m = re.search(r"\b([0-9a-fA-F]{64})\b", text)
            if m:
                return m.group(1).lower()
        except Exception:
            pass
    return ""


def detect_install_mode(app_root):
    """Detect deployment mode: docker | windows_installer | windows_portable | source."""
    if _in_container() and not os.environ.get("QD_UPDATE_ALLOW_CONTAINER"):
        return "docker"
    if os.name == "nt" and app_root:
        has_desktop_exe = os.path.isfile(os.path.join(app_root, "qoder2api.exe"))
        if has_desktop_exe:
            has_manifest = os.path.isfile(os.path.join(app_root, "install-manifest.txt"))
            has_bundled_py = os.path.isfile(os.path.join(app_root, "python", "python.exe"))
            if has_manifest or has_bundled_py:
                return "windows_installer"
            return "windows_portable"
    return "source"


def build_desktop_launch_args():
    """Rebuild safe launch args for restarted desktop qoder2api.exe from provenance env."""
    parts = []
    if str(os.environ.get("QD_DESKTOP_TRAY") or "").strip().lower() in ("1", "true", "yes", "on"):
        parts.append("--tray")
    port_raw = str(os.environ.get("QD_DESKTOP_PORT") or "").strip()
    if port_raw.isdigit():
        p = int(port_raw)
        if 1024 <= p <= 65535 and p != 8790:
            parts.extend(["--port", str(p)])
    return " ".join(parts)


def _sanitize_launch_args(raw):
    tokens = str(raw or "").split()
    safe = []
    i = 0
    while i < len(tokens):
        t = tokens[i].strip().lower()
        if t in ("--tray", "--silent", "--devtools", "--debug"):
            safe.append(t)
        elif t == "--port" and i + 1 < len(tokens):
            p_raw = tokens[i + 1].strip()
            if p_raw.isdigit() and 1024 <= int(p_raw) <= 65535:
                safe.extend(["--port", p_raw])
            i += 1
        i += 1
    return " ".join(safe)


def _cleanup_stale_setup_temps(max_age_secs=86400):
    try:
        base = tempfile.gettempdir()
        now = time.time()
        for name in os.listdir(base):
            if not name.startswith("qd-setup-update-"):
                continue
            full = os.path.join(base, name)
            try:
                if _is_link_or_reparse(full):
                    continue
                if os.path.isdir(full) and (now - os.path.getmtime(full)) > max_age_secs:
                    shutil.rmtree(full, ignore_errors=True)
            except OSError:
                pass
    except OSError:
        pass


def read_persisted_status(status_file):
    if not status_file or not os.path.isfile(status_file):
        return None
    try:
        with io.open(status_file, encoding="utf-8", errors="replace") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def write_persisted_status(status_file, payload):
    if not status_file:
        return
    try:
        parent = os.path.dirname(os.path.abspath(status_file))
        if parent:
            os.makedirs(parent, exist_ok=True)
        tmp = status_file + ".tmp"
        with io.open(tmp, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False)
        os.replace(tmp, status_file)
    except Exception:
        pass


def clear_persisted_status(status_file):
    if not status_file:
        return
    try:
        if os.path.isfile(status_file):
            os.unlink(status_file)
    except OSError:
        pass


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
    with _open_release_url(sums_url, {"User-Agent": "qoder-proxy-updater"}, timeout=timeout) as resp:
        text = resp.read(256 * 1024).decode("utf-8", "replace")
    entries = _parse_sha256sums(text)
    entries_lower = {k.lower(): v for k, v in entries.items()}
    tag = str(rel.get("tag") or "")
    clean_ver = tag.lstrip("vV")
    tarball_name = str(rel.get("tarball_name") or "").strip()
    candidates = []
    if tarball_name:
        candidates.append(tarball_name)
    if tag:
        candidates.append("qoder2api-%s-update.tar.gz" % tag)
        candidates.append("qoder2api-v%s-update.tar.gz" % clean_ver)
        candidates.append("qoder-manager-%s-update.tar.gz" % tag)
        candidates.append("qoder-manager-v%s-update.tar.gz" % clean_ver)
    candidates.extend([
        "%s.tar.gz" % tag,
        "%s.tar.gz" % clean_ver,
        "source.tar.gz",
        "release.tar.gz",
    ])
    for key in candidates:
        if not key:
            continue
        if key in entries:
            return entries[key]
        if key.lower() in entries_lower:
            return entries_lower[key.lower()]
    for name, digest in entries.items():
        if name.lower().endswith(".tar.gz") and (not tag or tag in name or clean_ver in name):
            return digest
    return ""


def _parse_release_payload(data):
    tag = validate_tag(data.get("tag_name"))
    checksums_url = ""
    update_tarball_url = ""
    update_tarball_name = ""
    installer_url = ""
    installer_name = ""
    installer_sha256_url = ""
    preferred_name = ("qoder2api-%s-update.tar.gz" % tag).lower()
    legacy_preferred_name = ("qoder-manager-%s-update.tar.gz" % tag).lower()
    best_priority = 0
    best_installer_prio = 0
    best_installer_sha_prio = 0
    for asset in data.get("assets") or []:
        if not isinstance(asset, dict):
            continue
        raw_name = str(asset.get("name") or "").strip()
        aname = raw_name.lower()
        aurl = str(asset.get("browser_download_url") or "").strip()
        if not aurl.startswith("https://"):
            continue
        if aname in _CHECKSUM_ASSET_NAMES and not checksums_url:
            checksums_url = aurl
        if aname == preferred_name:
            update_tarball_url = aurl
            update_tarball_name = raw_name
            best_priority = 3
        elif best_priority < 2 and aname == legacy_preferred_name:
            update_tarball_url = aurl
            update_tarball_name = raw_name
            best_priority = 2
        elif best_priority < 1 and aname.endswith("-update.tar.gz"):
            update_tarball_url = aurl
            update_tarball_name = raw_name
            best_priority = 1
        if aname == "qoder2apisetup.exe":
            installer_url = aurl
            installer_name = raw_name
            best_installer_prio = 2
        elif best_installer_prio < 1 and aname == "qodermanagersetup.exe":
            installer_url = aurl
            installer_name = raw_name
            best_installer_prio = 1
        if aname == "qoder2apisetup.exe.sha256":
            installer_sha256_url = aurl
            best_installer_sha_prio = 2
        elif best_installer_sha_prio < 1 and aname == "qodermanagersetup.exe.sha256":
            installer_sha256_url = aurl
            best_installer_sha_prio = 1
    return {
        "tag": tag,
        "version": tag.lstrip("vV"),
        "url": str(data.get("html_url") or ""),
        "tarball": update_tarball_url or (TARBALL_URL % tag),
        "tarball_name": update_tarball_name or ("%s.tar.gz" % tag),
        "checksums_url": checksums_url,
        "installer_url": installer_url,
        "installer_name": installer_name,
        "installer_sha256_url": installer_sha256_url,
        "release_notes": str(data.get("body") or "")[:4000],
    }


def latest_release(timeout=8):
    """读 GitHub 最新 release（tag / 页面地址 / 自更新 tarball 资产 / 可选校验资产）。"""
    url = "https://api.github.com/repos/%s/releases/latest" % REPO
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "qoder-proxy-updater",
    }
    with _open_release_url(url, headers, timeout=timeout) as resp:
        data = json.loads(resp.read(4 * 1024 * 1024).decode("utf-8"))
    return _parse_release_payload(data)


def release_for_tag(tag, timeout=8):
    """读 GitHub 指定 tag 的 release 资产与校验信息。"""
    safe_tag = validate_tag(tag)
    url = "https://api.github.com/repos/%s/releases/tags/%s" % (REPO, safe_tag)
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "qoder-proxy-updater",
    }
    with _open_release_url(url, headers, timeout=timeout) as resp:
        data = json.loads(resp.read(4 * 1024 * 1024).decode("utf-8"))
    return _parse_release_payload(data)


def _download(url, dest, timeout=120):
    headers = {"User-Agent": "qoder-proxy-updater"}
    total = 0
    try:
        with _open_release_url(url, headers, timeout=timeout) as resp, open(dest, "wb") as fh:
            try:
                clen = int(resp.headers.get("Content-Length") or 0)
            except Exception:
                clen = 0
            if clen > _MAX_RELEASE_BYTES:
                raise RuntimeError("release archive exceeds size limits")
            while True:
                chunk = resp.read(64 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > _MAX_RELEASE_BYTES:
                    raise RuntimeError("release archive exceeds size limits")
                fh.write(chunk)
    except Exception:
        try:
            if os.path.exists(dest):
                os.unlink(dest)
        except OSError:
            pass
        raise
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


_PROTECTED_TOP_LOWER = {p.lower() for p in PROTECTED_TOP}


def _is_link_or_reparse(path):
    """True when path is a symlink or (on Windows) a junction / reparse point."""
    try:
        if os.path.islink(path):
            return True
    except OSError:
        return False
    isjunction = getattr(os.path, "isjunction", None)
    if callable(isjunction):
        try:
            if isjunction(path):
                return True
        except OSError:
            pass
    if os.name == "nt":
        try:
            st = os.lstat(path)
            if getattr(st, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400):
                return True
        except OSError:
            pass
    return False


def _validate_update_target(root, rel_path):
    """Validate that root/rel_path stays inside install root and never traverses links."""
    rel = str(rel_path or "")
    if not rel or "\\" in rel or rel.startswith("/") or os.path.isabs(rel):
        raise RuntimeError("invalid update target path: %r" % (rel,))
    parts = rel.split("/")
    if any(seg in ("", ".", "..") or ":" in seg for seg in parts):
        raise RuntimeError("unsafe update target path: %r" % (rel,))
    if parts[0] in PROTECTED_TOP or parts[0].lower() in _PROTECTED_TOP_LOWER:
        raise RuntimeError("refusing to update protected path: %s" % rel)

    root_real = os.path.realpath(root)
    cur = root
    for idx, seg in enumerate(parts):
        cur = os.path.join(cur, seg)
        if os.path.lexists(cur):
            if _is_link_or_reparse(cur):
                raise RuntimeError("refusing to update through symlink/junction: %s" % rel)
            is_last = (idx == len(parts) - 1)
            if is_last and os.path.isdir(cur):
                raise RuntimeError("update target is a directory: %s" % rel)
            if not is_last and not os.path.isdir(cur):
                raise RuntimeError("update target parent is not a directory: %s" % rel)

    dst = os.path.join(root, *parts)
    dst_real = os.path.realpath(dst)
    try:
        common = os.path.commonpath([root_real, dst_real])
    except ValueError:
        common = ""
    if common != root_real or dst_real == root_real:
        raise RuntimeError("update target escapes install directory: %s" % rel)
    resolved_rel = os.path.relpath(dst_real, root_real).replace("\\", "/")
    resolved_top = resolved_rel.split("/")[0]
    if resolved_top in PROTECTED_TOP or resolved_top.lower() in _PROTECTED_TOP_LOWER:
        raise RuntimeError("update target resolves into protected directory: %s" % rel)
    return dst


def _atomic_copy(src, dst):
    """Copy src to dst via a same-directory temp file + os.replace (never writes through links)."""
    parent = os.path.dirname(dst)
    os.makedirs(parent, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".qd-upd-", suffix=".tmp", dir=parent)
    os.close(fd)
    try:
        shutil.copy2(src, tmp_path)
        os.replace(tmp_path, dst)
    finally:
        if os.path.lexists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def plan_update(release_root, root=None):
    """列出会被替换的文件（相对路径），跳过保护路径与非代码文件。"""
    out = []
    for dirpath, dirnames, filenames in os.walk(release_root):
        dirnames[:] = [d for d in dirnames if d.lower() not in _PROTECTED_TOP_LOWER
                       and not d.startswith(".tmp")
                       and not _is_link_or_reparse(os.path.join(dirpath, d))]
        for name in filenames:
            if name.startswith(".tmp"):
                continue
            full = os.path.join(dirpath, name)
            if _is_link_or_reparse(full):
                continue
            rel = os.path.relpath(full, release_root).replace("\\", "/")
            if rel.split("/")[0].lower() in _PROTECTED_TOP_LOWER:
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
    existed_before = {}
    created_dirs = []
    try:
        rel = latest_release()
        if tag:
            safe_tag = validate_tag(tag)
            if safe_tag.lstrip("vV") != rel["version"]:
                try:
                    rel = release_for_tag(safe_tag)
                except Exception:
                    rel = dict(rel, tag=safe_tag, version=safe_tag.lstrip("vV"),
                               tarball=TARBALL_URL % safe_tag,
                               tarball_name="%s.tar.gz" % safe_tag,
                               checksums_url="")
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
        # Identify obsolete managed files removed in this release (deleted root qoder_*.py
        # modules and stale web/out/* files when the release ships web/out/).
        new_file_set = set(files)
        obsolete_files = []
        for name in os.listdir(root):
            if name.startswith("qoder_") and name.endswith(".py") and name not in new_file_set:
                full = os.path.join(root, name)
                if os.path.isfile(full) and not _is_link_or_reparse(full):
                    obsolete_files.append(name)
        has_new_web_out = any(p.startswith("web/out/") for p in files)
        web_out_dir = os.path.join(root, "web", "out")
        if has_new_web_out and os.path.isdir(web_out_dir) and not _is_link_or_reparse(web_out_dir):
            for dirpath, dirnames, filenames in os.walk(web_out_dir):
                dirnames[:] = [d for d in dirnames if not _is_link_or_reparse(os.path.join(dirpath, d))]
                for fname in filenames:
                    full = os.path.join(dirpath, fname)
                    if _is_link_or_reparse(full):
                        continue
                    rel_old = os.path.relpath(full, root).replace("\\", "/")
                    if rel_old not in new_file_set:
                        obsolete_files.append(rel_old)
        obsolete_files.sort()
        # Pre-validate all target paths before creating backups or modifying files.
        validated_targets = {}
        for rel_path in files:
            validated_targets[rel_path] = _validate_update_target(root, rel_path)
        for rel_path in obsolete_files:
            validated_targets[rel_path] = _validate_update_target(root, rel_path)
        backups_root = os.path.join(root, "backups")
        if os.path.lexists(backups_root) and _is_link_or_reparse(backups_root):
            raise ValueError("refusing backup into symlink/reparse dir: backups")
        stamp = time.strftime("%Y%m%d-%H%M%S")
        backup = os.path.join(backups_root,
                              "update-%s-%s" % (cur or "unknown", stamp))
        say("backing up %d files -> %s" % (len(files) + len(obsolete_files), backup))
        for rel_path in files + obsolete_files:
            src_old = _validate_update_target(root, rel_path)
            if not os.path.isfile(src_old):
                existed_before[rel_path] = False
                continue
            existed_before[rel_path] = True
            dst = os.path.join(backup, *rel_path.split("/"))
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.copy2(src_old, dst)
        say("replacing")
        for rel_path in files:
            src = os.path.join(release_root, *rel_path.split("/"))
            dst = _validate_update_target(root, rel_path)
            # Track newly created parent directories so rollback leaves no stray dirs.
            cur_dir = root
            for seg in rel_path.split("/")[:-1]:
                cur_dir = os.path.join(cur_dir, seg)
                if not os.path.lexists(cur_dir):
                    os.mkdir(cur_dir)
                    created_dirs.append(cur_dir)
            replaced.append(rel_path)
            _atomic_copy(src, dst)
        for rel_path in obsolete_files:
            dst = _validate_update_target(root, rel_path)
            if os.path.isfile(dst) and not _is_link_or_reparse(dst):
                replaced.append(rel_path)
                os.unlink(dst)
        # Best-effort prune empty obsolete directories under web/out/
        if obsolete_files and has_new_web_out and os.path.isdir(web_out_dir):
            for dirpath, _dirnames, _filenames in os.walk(web_out_dir, topdown=False):
                if dirpath == web_out_dir:
                    continue
                try:
                    os.rmdir(dirpath)
                except OSError:
                    pass
        new_ver = _read_version(os.path.join(root, "qoder_proxy.py"))
        if _version_tuple(new_ver) != _version_tuple(rel["version"]):
            raise RuntimeError("post-update version mismatch: %s" % new_ver)
        _STATE["last"] = {"at": time.time(), "from": cur, "to": new_ver,
                          "files": len(files), "removed": len(obsolete_files), "backup": backup}
        return {"ok": True, "from": cur, "to": new_ver, "files": files,
                "removed": obsolete_files, "backup": backup}
    except Exception as exc:
        _log("update failed: %s" % exc, level="ERROR")
        rollback_errors = []
        did_rollback = False
        if replaced:
            say("rolling back %d files" % len(replaced))
            for rel_path in reversed(replaced):
                dst = os.path.join(root, *rel_path.split("/"))
                if existed_before.get(rel_path):
                    src = os.path.join(backup, *rel_path.split("/")) if backup else ""
                    if src and os.path.isfile(src):
                        try:
                            _validate_update_target(root, rel_path)
                            _atomic_copy(src, dst)
                        except Exception as rb_exc:
                            rollback_errors.append("%s: %s" % (rel_path, rb_exc))
                    else:
                        rollback_errors.append("%s: backup file missing" % rel_path)
                else:
                    try:
                        if os.path.lexists(dst):
                            os.unlink(dst)
                    except Exception as rb_exc:
                        rollback_errors.append("%s: %s" % (rel_path, rb_exc))
            for d in reversed(created_dirs):
                try:
                    os.rmdir(d)
                except OSError:
                    pass
            did_rollback = len(rollback_errors) == 0
        out = {"ok": False, "error": str(exc)[:300], "rolled_back": did_rollback}
        if rollback_errors:
            out["rollback_errors"] = rollback_errors
        return out
    finally:
        with _LOCK:
            _STATE["running"] = False
        shutil.rmtree(tmp, ignore_errors=True)


_RESTART_TRAMPOLINE = (
    "import json, os, subprocess, sys, time\n"
    "ppid = int(sys.argv[1])\n"
    "cwd = sys.argv[2]\n"
    "cmd = json.loads(sys.argv[3])\n"
    "deadline = time.monotonic() + 10.0\n"
    "if os.name == 'nt':\n"
    "    import ctypes\n"
    "    from ctypes import wintypes\n"
    "    k32 = ctypes.WinDLL('kernel32', use_last_error=True)\n"
    "    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]\n"
    "    k32.OpenProcess.restype = wintypes.HANDLE\n"
    "    k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]\n"
    "    k32.WaitForSingleObject.restype = wintypes.DWORD\n"
    "    k32.CloseHandle.argtypes = [wintypes.HANDLE]\n"
    "    k32.CloseHandle.restype = wintypes.BOOL\n"
    "    h = k32.OpenProcess(0x00100000, False, ppid)\n"
    "    if h:\n"
    "        try:\n"
    "            k32.WaitForSingleObject(h, 10000)\n"
    "        finally:\n"
    "            k32.CloseHandle(h)\n"
    "else:\n"
    "    while time.monotonic() < deadline:\n"
    "        try:\n"
    "            os.kill(ppid, 0)\n"
    "        except OSError:\n"
    "            break\n"
    "        time.sleep(0.05)\n"
    "time.sleep(0.15)\n"
    "env = dict(os.environ)\n"
    "env.pop('QD_LOG_REDIRECTED', None)\n"
    "kw = {'cwd': cwd, 'env': env, 'close_fds': True, "
    "'stdin': subprocess.DEVNULL, 'stdout': subprocess.DEVNULL, 'stderr': subprocess.DEVNULL}\n"
    "if os.name == 'nt':\n"
    "    kw['creationflags'] = getattr(subprocess, 'CREATE_NO_WINDOW', 0x08000000) | getattr(subprocess, 'CREATE_NEW_PROCESS_GROUP', 0x00000200)\n"
    "subprocess.Popen(cmd, **kw)\n"
)


def _restart_spawn_kwargs(cwd):
    kw = {
        "cwd": cwd,
        "close_fds": True,
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
    }
    if os.name == "nt":
        kw["creationflags"] = (
            getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
        )
    return kw


def schedule_restart(argv, delay=1.2, on_exit=None):
    """延迟重启自己：通过等待父进程退出的短跳板进程重启（避免 EADDRINUSE 与 Windows 闪黑窗）。"""
    args = [sys.executable]
    skip_next = False
    for item in (argv or []):
        if skip_next:
            skip_next = False
            continue
        s = str(item)
        if s == "--panel-password":
            skip_next = True
            continue
        if s.startswith("--panel-password="):
            continue
        args.append(item)
    if len(args) < 2:
        return False

    cwd = os.getcwd()
    parent_pid = os.getpid()
    trampoline_cmd = [
        sys.executable, "-c", _RESTART_TRAMPOLINE,
        str(parent_pid), cwd, json.dumps(args),
    ]

    def _run():
        time.sleep(delay)
        try:
            subprocess.Popen(trampoline_cmd, **_restart_spawn_kwargs(cwd))
        except Exception as exc:
            _log("restart failed: %s" % exc, level="ERROR")
            return
        if callable(on_exit):
            try:
                on_exit()
            except Exception:
                pass
        for stream in (sys.stdout, sys.stderr):
            try:
                if stream is not None:
                    stream.flush()
            except Exception:
                pass
        os._exit(0)

    threading.Thread(target=_run, daemon=True).start()
    return True


def _installer_spawn_kwargs(cwd):
    kw = {
        "cwd": cwd,
        "close_fds": True,
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
    }
    if os.name == "nt":
        kw["creationflags"] = (
            getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
            | getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
        )
    return kw


def apply_windows_installer_update(
    root,
    tag=None,
    progress=None,
    expected_sha256="",
    allow_unverified=None,
    status_file="",
    launch_args=None,
    register_uninstall=True,
    wait_pid=None,
):
    """Windows 桌面端一键热更新：下载 qoder2apiSetup.exe -> SHA-256 强校验 -> 脱离启动静默事务升级。"""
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

    _cleanup_stale_setup_temps()
    tmp = tempfile.mkdtemp(prefix="qd-setup-update-")
    keep_tmp = False
    try:
        say("checking release metadata")
        rel = latest_release()
        if tag:
            safe_tag = validate_tag(tag)
            if safe_tag.lstrip("vV") != rel["version"]:
                rel = release_for_tag(safe_tag)
        else:
            validate_tag(rel.get("tag"))

        cur = _read_version(os.path.join(root, "qoder_proxy.py"))
        if _version_tuple(cur) >= _version_tuple(rel["version"]):
            return {"ok": True, "mode": "windows_installer", "from": cur, "to": rel["version"],
                    "files": [], "backup": "", "noop": True, "message": "already up to date"}

        installer_url = str(rel.get("installer_url") or "").strip()
        if not installer_url:
            return {"ok": False, "mode": "windows_installer",
                    "error": "release does not provide Windows installer asset (qoder2apiSetup.exe)"}
        _validate_release_url(installer_url)

        want_sha = _resolve_release_installer_sha256(rel, expected_sha256=expected_sha256)
        if not want_sha and not allow_unverified:
            return {"ok": False, "mode": "windows_installer",
                    "error": "Windows installer lacks SHA-256 checksum verification (fail-closed); "
                             "publish SHA256SUMS.txt or qoder2apiSetup.exe.sha256"}

        installer_name = os.path.basename(str(rel.get("installer_name") or "qoder2apiSetup.exe"))
        if not installer_name.lower().endswith(".exe"):
            installer_name = "qoder2apiSetup.exe"
        exe_path = os.path.join(tmp, installer_name)

        say("downloading %s" % installer_name)
        _download(installer_url, exe_path, timeout=180)

        if want_sha:
            say("verifying sha256")
            sha_err = verify_tarball_sha256(exe_path, want_sha)
            if sha_err:
                return {"ok": False, "mode": "windows_installer", "error": sha_err}

        safe_args = _sanitize_launch_args(build_desktop_launch_args() if launch_args is None else launch_args)
        cmd = [
            exe_path,
            "--silent",
            "--dir", os.path.abspath(root),
            "--no-shortcuts",
            "--wait-pid", str(int(wait_pid) if wait_pid else os.getpid()),
        ]
        if not register_uninstall:
            cmd.append("--no-register")
        if safe_args:
            cmd.extend(["--launch-args", safe_args])
        if status_file:
            cmd.extend(["--status-file", os.path.abspath(status_file)])

        say("launching installer")
        if status_file:
            write_persisted_status(status_file, {
                "ok": None,
                "running": True,
                "step": "launching_installer",
                "mode": "windows_installer",
                "from": cur,
                "to": rel["version"],
                "version": rel["version"],
                "started_at": int(time.time()),
                "restarting": True,
                "error": "",
                "logs": ["正在启动事务化静默安装包，桌面端与网关将自动重启…"],
            })

        proc = subprocess.Popen(cmd, **_installer_spawn_kwargs(tmp))
        keep_tmp = True
        with _LOCK:
            _STATE["installer_proc"] = proc
            _STATE["last"] = {
                "at": time.time(),
                "from": cur,
                "to": rel["version"],
                "mode": "windows_installer",
                "installer": installer_name,
                "pid": getattr(proc, "pid", None),
            }
        return {
            "ok": True,
            "mode": "windows_installer",
            "from": cur,
            "to": rel["version"],
            "installer": installer_name,
            "restarting": True,
            "pid": getattr(proc, "pid", None),
            "_proc": proc,
        }
    except Exception as exc:
        _log("windows installer update failed: %s" % exc, level="ERROR")
        return {"ok": False, "mode": "windows_installer", "error": str(exc)[:300]}
    finally:
        with _LOCK:
            _STATE["running"] = False
        if not keep_tmp:
            shutil.rmtree(tmp, ignore_errors=True)


def installer_proc():
    with _LOCK:
        return _STATE.get("installer_proc")


def clear_installer_proc():
    with _LOCK:
        _STATE["installer_proc"] = None


def state():
    with _LOCK:
        return {"running": _STATE["running"], "last": _STATE["last"]}