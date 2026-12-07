# -*- coding: utf-8 -*-
"""Batch 4 code review remediation tests: updater, UMID, Docker, CI, scripts, Desktop & Setup.

    python tests/_test_review_batch4_delivery.py
"""
import gzip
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
import urllib.request
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _suite_head import ROOT, bootstrap, check, declare_suite, finish

P, A = bootstrap()
import _install_umid as UMID       # noqa: E402
import qoder_updater as UPD        # noqa: E402

declare_suite(__file__, [
    "qoder_updater.py",
    "_install_umid.py",
    "Dockerfile",
    ".dockerignore",
    "docker-compose.yml",
    "scripts/docker-entrypoint.sh",
    ".github/workflows/docker-publish.yml",
    ".github/workflows/release.yml",
    ".github/workflows/tests.yml",
    "start-qoder-proxy-lan.sh",
    "stop-qoder-proxy.bat",
    "stop-qoder-proxy.sh",
    "allow-firewall.sh",
    "windows/desktop/QoderManager.cs",
    "windows/installer/QoderManagerSetup.cs",
    "windows/installer/build-setup.ps1",
])


class _FakeResponse:
    def __init__(self, payload, headers=None):
        self._buf = io.BytesIO(payload)
        self.headers = dict(headers or {})

    def read(self, n=-1):
        return self._buf.read(n)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


# ================================================================ 1) H-18 qoder_updater.py
print("[1] H-18 qoder_updater: deterministic update tarball, checksums, URL/redirect/size guards, restart")
check("PROTECTED_TOP protects desktop-runtime, desktop-data, umid, .env",
      all(k in UPD.PROTECTED_TOP for k in ("desktop-runtime", "desktop-data", "umid", ".env")))
check("COPY_SUFFIXES includes .webmanifest", ".webmanifest" in UPD.COPY_SUFFIXES)

_rel_data = {
    "tag_name": "v1.2.3",
    "html_url": "https://github.com/winter-maple/qoder-manager/releases/tag/v1.2.3",
    "assets": [
        {
            "name": "QoderManager-v1.2.3-windows-x64.zip",
            "browser_download_url": "https://github.com/winter-maple/qoder-manager/releases/download/v1.2.3/QoderManager-v1.2.3-windows-x64.zip",
        },
        {
            "name": "qoder-manager-v1.2.3-update.tar.gz",
            "browser_download_url": "https://github.com/winter-maple/qoder-manager/releases/download/v1.2.3/qoder-manager-v1.2.3-update.tar.gz",
        },
        {
            "name": "SHA256SUMS.txt",
            "browser_download_url": "https://github.com/winter-maple/qoder-manager/releases/download/v1.2.3/SHA256SUMS.txt",
        },
    ],
}
_parsed_rel = UPD._parse_release_payload(_rel_data)
check("_parse_release_payload selects deterministic -update.tar.gz asset and tarball_name",
      _parsed_rel["tarball"].endswith("/qoder-manager-v1.2.3-update.tar.gz")
      and _parsed_rel["tarball_name"] == "qoder-manager-v1.2.3-update.tar.gz"
      and _parsed_rel["checksums_url"].endswith("/SHA256SUMS.txt"),
      _parsed_rel)

_fake_hash = "a" * 64
_sums_txt = (
    ("b" * 64) + "  QoderManager-v1.2.3-windows-x64.zip\n"
    + ("c" * 64) + "  QoderManagerSetup.exe\n"
    + _fake_hash + "  qoder-manager-v1.2.3-update.tar.gz\n"
).encode("utf-8")
with mock.patch.object(UPD.urllib.request, "urlopen", return_value=_FakeResponse(_sums_txt)):
    _got_sha = UPD._resolve_release_tarball_sha256(_parsed_rel)
check("_resolve_release_tarball_sha256 resolves qoder-manager-<tag>-update.tar.gz from SHA256SUMS.txt",
      _got_sha == _fake_hash, _got_sha)

# URL / redirect validation
check("_validate_release_url accepts github.com and *.githubusercontent.com",
      UPD._validate_release_url("https://github.com/winter-maple/qoder-manager/releases/download/v1.0.0/a.tar.gz").startswith("https://")
      and UPD._validate_release_url("https://objects.githubusercontent.com/github-production-release-asset/foo").startswith("https://"))

_bad_upd_urls = [
    "http://github.com/a/b.tar.gz",
    "file:///etc/passwd",
    "https://evil.example/a.tar.gz",
    "https://github.com/a b.tar.gz",
]
_upd_url_rejected = True
for _u in _bad_upd_urls:
    try:
        UPD._validate_release_url(_u)
        _upd_url_rejected = False
    except RuntimeError:
        pass
check("_validate_release_url rejects http://, file://, untrusted hosts, and whitespace", _upd_url_rejected)

_rh_upd = UPD._SafeGitHubRedirectHandler()
_fake_req_upd = urllib.request.Request("https://github.com/winter-maple/qoder-manager/releases/download/v1.0.0/a.tar.gz")
_upd_redir_blocked = False
try:
    _rh_upd.redirect_request(_fake_req_upd, None, 302, "Found", {}, "https://evil.example/payload.tar.gz")
except RuntimeError:
    _upd_redir_blocked = True
check("_SafeGitHubRedirectHandler blocks redirect to untrusted host", _upd_redir_blocked)

# Download size cap
with tempfile.TemporaryDirectory(prefix="b4-upd-dl-") as _dl_tmp:
    _dl_dst = os.path.join(_dl_tmp, "big.tar.gz")
    with mock.patch.object(UPD, "_MAX_RELEASE_BYTES", 1024), \
         mock.patch.object(UPD.urllib.request, "urlopen", return_value=_FakeResponse(b"x" * 2048)):
        _over_blocked = False
        try:
            UPD._download("https://github.com/winter-maple/qoder-manager/releases/download/v1.0.0/big.tar.gz", _dl_dst)
        except RuntimeError as _exc:
            _over_blocked = "size" in str(_exc).lower()
        check("_download rejects payloads exceeding _MAX_RELEASE_BYTES and cleans up partial file",
              _over_blocked and not os.path.exists(_dl_dst))

# schedule_restart hardening
_spawn_kw = UPD._restart_spawn_kwargs(os.getcwd())
check("schedule_restart uses parent-exit trampoline and Windows CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP",
      "WaitForSingleObject" in UPD._RESTART_TRAMPOLINE
      and "os.kill(ppid, 0)" in UPD._RESTART_TRAMPOLINE
      and "QD_LOG_REDIRECTED" in UPD._RESTART_TRAMPOLINE
      and (os.name != "nt" or bool(_spawn_kw.get("creationflags", 0) & getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000))),
      _spawn_kw)


# ================================================================ 2) H-19 _install_umid.py
print("[2] H-19 _install_umid: pinned version, HTTPS/host/redirect allowlist, size caps, sha256, mkstemp")
check("PINNED_QODERCLI_VERSION is pinned semver (not latest)",
      bool(re.fullmatch(r"\d+\.\d+\.\d+", UMID.PINNED_QODERCLI_VERSION)),
      UMID.PINNED_QODERCLI_VERSION)

_requested_urls = []


def _fake_npm_urlopen(req, timeout=60.0):
    _requested_urls.append(req.full_url)
    doc = {
        "version": "1.1.106",
        "dist": {
            "tarball": "https://registry.npmjs.org/@qoder-ai/qodercli/-/qodercli-1.1.106.tgz",
            "integrity": "sha512-AAAA",
        },
    }
    return _FakeResponse(json.dumps(doc).encode("utf-8"))


with mock.patch.dict(os.environ, {}, clear=False), \
     mock.patch.object(UMID.urllib.request, "urlopen", side_effect=_fake_npm_urlopen):
    os.environ.pop("QD_QODERCLI_VERSION", None)
    _ver, _turl, _intg = UMID.resolve_tarball()
check("resolve_tarball fetches pinned version URL by default",
      _ver == UMID.PINNED_QODERCLI_VERSION
      and _requested_urls == ["%s/%s" % (UMID.REGISTRY_URL, UMID.PINNED_QODERCLI_VERSION)]
      and _turl.startswith("https://registry.npmjs.org/"),
      (_ver, _requested_urls, _turl))

_bad_vers_rejected = True
for _bv in ("../etc/passwd", "1.0.0?x=1", "1.0.0#frag", "v1.0.0"):
    try:
        UMID._validate_version_spec(_bv)
        _bad_vers_rejected = False
    except ValueError:
        pass
check("_validate_version_spec rejects malformed/traversal versions", _bad_vers_rejected)

_bad_npm_urls = [
    "http://registry.npmjs.org/@qoder-ai/qodercli/-/a.tgz",
    "file:///etc/passwd",
    "https://127.0.0.1/pkg.tgz",
    "https://169.254.169.254/latest/meta-data/",
    "https://evil.example/pkg.tgz",
    "https://registry.npmjs.org.evil.example/pkg.tgz",
]
_npm_url_rejected = True
for _u in _bad_npm_urls:
    try:
        UMID.validate_download_url(_u)
        _npm_url_rejected = False
    except ValueError:
        pass
check("validate_download_url rejects http://, file://, IPs, and non-npmjs hosts", _npm_url_rejected)

_rh_npm = UMID._SafeNpmRedirectHandler()
_fake_req_npm = urllib.request.Request("https://registry.npmjs.org/@qoder-ai/qodercli/1.1.106")
_npm_redir_blocked = False
try:
    _rh_npm.redirect_request(_fake_req_npm, None, 302, "Found", {}, "http://registry.npmjs.org/downgrade.tgz")
except ValueError:
    _npm_redir_blocked = True
check("_SafeNpmRedirectHandler blocks https->http downgrade redirect", _npm_redir_blocked)

with mock.patch.object(UMID, "MAX_TARBALL_BYTES", 512), \
     mock.patch.object(UMID.urllib.request, "urlopen", return_value=_FakeResponse(b"z" * 1024)):
    _umid_dl_cap = False
    try:
        UMID.download_tarball("https://registry.npmjs.org/@qoder-ai/qodercli/-/qodercli-1.1.106.tgz", log=lambda *a: None)
    except RuntimeError:
        _umid_dl_cap = True
check("download_tarball enforces MAX_TARBALL_BYTES limit", _umid_dl_cap)

# Bundle extraction size cap
_b_buf = io.BytesIO()
with tarfile.open(fileobj=_b_buf, mode="w:gz") as _tf:
    _info = tarfile.TarInfo(UMID.BUNDLE_MEMBER)
    _payload = b"A" * 2048
    _info.size = len(_payload)
    _tf.addfile(_info, io.BytesIO(_payload))
with mock.patch.object(UMID, "MAX_BUNDLE_BYTES", 1024):
    _bundle_cap = False
    try:
        UMID.extract_runtime_bundle(_b_buf.getvalue())
    except RuntimeError:
        _bundle_cap = True
check("extract_runtime_bundle enforces MAX_BUNDLE_BYTES limit", _bundle_cap)

_sample = b"hello-umid"
_sample_sha = hashlib.sha256(_sample).hexdigest()
check("verify_component_sha256 checks exact SHA-256 hex digest",
      UMID.verify_component_sha256(_sample, "") is None
      and UMID.verify_component_sha256(_sample, _sample_sha) is True
      and UMID.verify_component_sha256(_sample, "0" * 64) is False
      and UMID.verify_component_sha256(_sample, "not-hex") is False)

with tempfile.TemporaryDirectory(prefix="b4-umid-inst-") as _inst_tmp:
    _out_p = UMID.install(b"ELFDATA", _inst_tmp, filename="runtime-info")
    _leftovers = [f for f in os.listdir(_inst_tmp) if f.endswith(".tmp")]
    check("install writes atomically via mkstemp and leaves zero .tmp files",
          open(_out_p, "rb").read() == b"ELFDATA" and not _leftovers
          and "mkstemp(" in open(os.path.join(ROOT, "_install_umid.py"), encoding="utf-8").read(),
          (_leftovers,))


# ================================================================ 3) H-20 Docker, .dockerignore, CI workflows
print("[3] H-20 Docker entrypoint, least-privilege code ownership, .dockerignore, CI pinning & update tarball")
_ep_bytes = open(os.path.join(ROOT, "scripts", "docker-entrypoint.sh"), "rb").read()
_ep_txt = _ep_bytes.decode("utf-8")
check("scripts/docker-entrypoint.sh is pure LF, drops root via exec su-exec appuser, never chowns /app or /app/usage",
      b"\r" not in _ep_bytes
      and 'exec su-exec appuser "$@"' in _ep_txt
      and "/app/accounts /app/logs /app/logs/usage /app/backups" in _ep_txt
      and "chown -R appuser:appuser /app " not in _ep_txt
      and "/app/usage" not in _ep_txt)

_docker = open(os.path.join(ROOT, "Dockerfile"), encoding="utf-8").read()
check("Dockerfile pins QODERCLI_VERSION, installs su-exec, keeps /app code root-owned, sets ENTRYPOINT",
      "ARG QODERCLI_VERSION=1.1.106" in _docker
      and '--version "$QODERCLI_VERSION"' in _docker
      and "su-exec" in _docker
      and "chown -R appuser:appuser /app\n" not in _docker.replace("\r\n", "\n")
      and "chown -R appuser:appuser /app/accounts" in _docker
      and 'ENTRYPOINT ["/usr/local/bin/docker-entrypoint.sh"]' in _docker)

_dignore = open(os.path.join(ROOT, ".dockerignore"), encoding="utf-8").read()
check(".dockerignore excludes web/node_modules, web/.next, web/out, dist, desktop-runtime, tests, .env.*, *.exe",
      all(p in _dignore for p in (
          "web/node_modules/", "web/.next/", "web/out/", "dist/",
          "desktop-runtime/", "desktop-data/", "backups/", "tests/", "*.exe", ".env.*",
      )))

_dpub = open(os.path.join(ROOT, ".github", "workflows", "docker-publish.yml"), encoding="utf-8").read()
check("docker-publish.yml gates :latest on stable v* tag and smoke-tests bind mounts + privilege drop",
      "type=raw,value=latest,enable=${{ startsWith(github.ref, 'refs/tags/v') && !contains(github.ref_name, '-') }}" in _dpub
      and "os.getuid() == 1000" in _dpub
      and "st_uid == 0" in _dpub
      and '-v "$SMOKE_DIR/accounts:/app/accounts"' in _dpub
      and '-v "$SMOKE_DIR/logs:/app/logs"' in _dpub)

_rel_yml = open(os.path.join(ROOT, ".github", "workflows", "release.yml"), encoding="utf-8").read()
_tests_yml = open(os.path.join(ROOT, ".github", "workflows", "tests.yml"), encoding="utf-8").read()
check("release.yml pins pywebview==5.4, checks AssemblyVersion + AssemblyFileVersion fail-closed",
      '"pywebview==5.4"' in _rel_yml
      and "-notmatch 'AssemblyVersion" in _rel_yml
      and "-notmatch 'AssemblyFileVersion" in _rel_yml
      and "$csContent -match 'AssemblyVersion" not in _rel_yml)
check("release.yml builds deterministic update tarball, hashes into SHA256SUMS.txt, and uploads to Release",
      "qoder-manager-$tag-update.tar.gz" in _rel_yml
      and "$updateTarHash  $updateTarName" in _rel_yml
      and "UPDATE_TAR_PATH" in _rel_yml
      and "$updateTarPath" in _rel_yml)
check("tests.yml pins pywebview==5.4 and checks AssemblyVersion + AssemblyFileVersion fail-closed",
      '"pywebview==5.4"' in _tests_yml
      and "AssemblyFileVersion" in _tests_yml
      and '[ -z "$DESK" ] || [ "$DESK"' in _tests_yml
      and '[ -z "$SETUP_FILE" ] || [ "$SETUP_FILE"' in _tests_yml)


# ================================================================ 4) Shell & BAT scripts
print("[4] Shell & BAT scripts: env API_KEY, PID preservation on RC=4, strict port boundaries, exit codes")
_lan_sh_bytes = open(os.path.join(ROOT, "start-qoder-proxy-lan.sh"), "rb").read()
_lan_sh = _lan_sh_bytes.decode("utf-8")
check("start-qoder-proxy-lan.sh passes API_KEY via env (not --api-key CLI arg), validates port, LF-only",
      b"\r" not in _lan_sh_bytes
      and 'API_KEY="$KEY" exec' in _lan_sh
      and '--api-key "$KEY"' not in _lan_sh
      and "invalid port" in _lan_sh)

_stop_bat = open(os.path.join(ROOT, "stop-qoder-proxy.bat"), encoding="ascii").read()
check("stop-qoder-proxy.bat is ASCII-only, preserves PID file and exits non-zero on RC=3/RC=4",
      all(ord(c) < 128 for c in _stop_bat)
      and 'set "EXIT_CODE=%RC%"' in _stop_bat
      and "exit /b %EXIT_CODE%" in _stop_bat
      and 'if "%RC%"=="0"' in _stop_bat)

_stop_sh_bytes = open(os.path.join(ROOT, "stop-qoder-proxy.sh"), "rb").read()
_stop_sh = _stop_sh_bytes.decode("utf-8")
check("stop-qoder-proxy.sh validates positive int PID, validates port, uses token-bounded awk matching",
      b"\r" not in _stop_sh_bytes
      and "invalid pid" in _stop_sh
      and "invalid port" in _stop_sh
      and 'awk -v port="$PORT"' in _stop_sh
      and "([[:space:]]|$)" in _stop_sh)

_fw_sh_bytes = open(os.path.join(ROOT, "allow-firewall.sh"), "rb").read()
_fw_sh = _fw_sh_bytes.decode("utf-8")
check("allow-firewall.sh validates port 1..65535 and checks firewall command exit status",
      b"\r" not in _fw_sh_bytes
      and "invalid port" in _fw_sh
      and "if ! ufw allow" in _fw_sh
      and "if ! firewall-cmd --permanent" in _fw_sh
      and "if ! nft add rule" in _fw_sh
      and "if ! iptables -I INPUT" in _fw_sh)


# ================================================================ 5) Windows Desktop QoderManager.cs
print("[5] Windows Desktop QoderManager.cs: popup lockdown, desktop-data folder, supervisor locking & PID match")
_desk_cs = open(os.path.join(ROOT, "windows", "desktop", "QoderManager.cs"), encoding="utf-8").read()
check("QoderManager.cs locks down NewWindowRequested unconditionally, hooks FrameNavigationStarting, uses AbsoluteUri",
      "core.FrameNavigationStarting += OnFrameNavigationStarting;" in _desk_cs
      and "private void OnFrameNavigationStarting(" in _desk_cs
      and "e.Handled = true;" in _desk_cs[_desk_cs.index("private void OnNewWindowRequested"):_desk_cs.index("private void OnNewWindowRequested") + 400]
      and "parsed.AbsoluteUri" in _desk_cs)
check("QoderManager.cs moves WebView2 UserDataFolder out of logs\\ to desktop-data\\webview2",
      'Path.Combine(_repoDir, "desktop-data", "webview2")' in _desk_cs
      and "desktop-webview2" not in _desk_cs)
check("GatewaySupervisor serializes ops with SemaphoreSlim, watches hProcess exit, and checks h.Pid == spawnedPid",
      "SemaphoreSlim _opLock = new SemaphoreSlim(1, 1);" in _desk_cs
      and "WaitForSingleObject(hProcess, 0)" in _desk_cs
      and "GetExitCodeProcess(hProcess, out exitCode)" in _desk_cs
      and "h.Pid == spawnedPid" in _desk_cs)
check("QoderManager.cs scopes single-instance mutex by exeDir+port and keeps CLI --port non-persistent",
      "ComputeInstanceScopeHash(" in _desk_cs
      and "int effectivePort = portOverride > 0 ? portOverride : prefs.Port;" in _desk_cs
      and "if (portOverride > 0) prefs.Port = portOverride;" not in _desk_cs[_desk_cs.index("private static int RunDesktopUi"):])


# ================================================================ 6) H-21 QoderManagerSetup.cs & build-setup.ps1
print("[6] H-21 Windows Setup: pre-validation, staging+rollback, panel_password_default, uninstall order, build-setup.ps1")
_setup_cs = open(os.path.join(ROOT, "windows", "installer", "QoderManagerSetup.cs"), encoding="utf-8").read()
_build_ps1 = open(os.path.join(ROOT, "windows", "installer", "build-setup.ps1"), encoding="utf-8").read()

check("HasExistingPanelPassword rejects legacy panel_password_default: true",
      "panel_password_default" in _setup_cs
      and "ValidatePanelPassword(" in _setup_cs)
check("RunInstall uses sibling staging + rollback dirs, verifies critical files, and SafeDeleteDir throws IOException",
      ".qm-staging-" in _setup_cs
      and ".qm-rollback-" in _setup_cs
      and "MoveDirectoryWithRetry(" in _setup_cs
      and "throw new IOException(" in _setup_cs[_setup_cs.index("SafeDeleteDir"):_setup_cs.index("MoveDirectoryWithRetry")])
check("StopTargetProcesses includes msedgewebview2.exe and narrows python matching to installDir/qoder_proxy.py",
      "msedgewebview2.exe" in _setup_cs
      and 'cmd.IndexOf("qoder_proxy.py"' in _setup_cs)

_ps_match = re.search(r'string psScript = @"([\s\S]*?)";', _setup_cs)
_ps_script = _ps_match.group(1).replace('""', '"') if _ps_match else ""
check("uninstall.ps1 deletes program files BEFORE removing HKCU Uninstall entry and cleans backups/umid/desktop-data/pid",
      bool(_ps_script)
      and _ps_script.index("install-manifest.txt") < _ps_script.index("HKCU:\\Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\QoderManager")
      and "msedgewebview2.exe" in _ps_script
      and "qoder-proxy.pid" in _ps_script
      and "'backups','umid','desktop-data'" in _ps_script)

check("build-setup.ps1 asserts AssemblyFileVersion fail-closed and preserves developer HKCU Uninstall registry on VerifySilentInstall",
      "-notmatch 'AssemblyFileVersion" in _build_ps1
      and "--no-register" in _build_ps1
      and "$regBackup" in _build_ps1)

if sys.platform == "win32":
    # Verify embedded uninstall.ps1 PowerShell AST has 0 syntax errors
    _ast_cmd = (
        "$src = Get-Content -Raw -Encoding UTF8 '" + os.path.join(ROOT, "windows", "installer", "QoderManagerSetup.cs").replace("'", "''") + "'; "
        "$m = [regex]::Match($src, 'string psScript = @\"([\\s\\S]*?)\";'); "
        "$ps = $m.Groups[1].Value.Replace('\"\"', '\"'); "
        "$t=$null; $e=$null; "
        "[void][System.Management.Automation.Language.Parser]::ParseInput($ps, [ref]$t, [ref]$e); "
        "Write-Output $e.Count"
    )
    _ast_res = subprocess.run(["powershell.exe", "-NoProfile", "-Command", _ast_cmd],
                              capture_output=True, text=True, timeout=15)
    check("embedded uninstall.ps1 passes PowerShell AST syntax check with 0 errors",
          _ast_res.returncode == 0 and _ast_res.stdout.strip() == "0",
          (_ast_res.returncode, _ast_res.stdout.strip(), _ast_res.stderr.strip()))

finish()
