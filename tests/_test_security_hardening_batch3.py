# -*- coding: utf-8 -*-
"""Batch 3 regressions: CORS tightening, updater/UMID integrity, CSRF, JSON 400, read-only GET credits, desktop & WebUI hardening."""
import hashlib
import http.client
import io
import json
import os
import sys
import tarfile
import tempfile
import threading
import time
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _suite_head import ROOT, bootstrap, check, declare_suite, finish

P, A = bootstrap()
import _install_umid as UMID       # noqa: E402
import qoder_updater as UPD        # noqa: E402
import qoder_wb_compat as WB       # noqa: E402

declare_suite(__file__, [
    "qoder_proxy.py",
    "qoder_updater.py",
    "_install_umid.py",
    "qoder_wb_compat.py",
    "windows/desktop/qoder2api.cs",
    "web/components/common/accounts/AddAccountDialog.tsx",
    "web/lib/api.ts",
])


# ---------------------------------------------------------------- 1) CORS tightening
print("[1] CORS tightening: no wildcard '*' by default on localhost")
with mock.patch.dict(os.environ, {}, clear=False):
    os.environ.pop("QD_CORS_ORIGINS", None)
    check("default CORS blocks untrusted external origin",
          P.cors_allowed_origin("/v1/chat/completions", "https://evil.example") == "")
    check("default CORS emits nothing when Origin header absent",
          P.cors_allowed_origin("/v1/models", "") == "")
    check("default CORS allows loopback browser origins",
          P.cors_allowed_origin("/v1/chat/completions", "http://127.0.0.1:3000") == "http://127.0.0.1:3000"
          and P.cors_allowed_origin("/v1/models", "http://localhost:8790") == "http://localhost:8790")
    check("management routes never emit CORS even for loopback",
          P.cors_allowed_origin("/accounts", "http://localhost:8790") == ""
          and P.cors_allowed_origin("/v1/usage", "http://127.0.0.1:8790") == "")

with mock.patch.dict(os.environ, {"QD_CORS_ORIGINS": "https://chat.trusted.example"}):
    check("QD_CORS_ORIGINS allowlist permits configured origin only",
          P.cors_allowed_origin("/v1/models", "https://chat.trusted.example") == "https://chat.trusted.example"
          and P.cors_allowed_origin("/v1/models", "https://evil.example") == ""
          and P.cors_allowed_origin("/v1/models", "http://localhost:3000") == "")

with mock.patch.dict(os.environ, {"QD_CORS_ORIGINS": "*"}):
    check("explicit QD_CORS_ORIGINS=* restores wildcard on API routes only",
          P.cors_allowed_origin("/v1/models", "https://any.example") == "*"
          and P.cors_allowed_origin("/accounts", "https://any.example") == "")

# Real HTTP OPTIONS & panel CSRF ordering check
import qoder_settings as ST          # noqa: E402
_srv = P._ExclusiveHTTPServer(("127.0.0.1", 0), P.Handler)
_thr = threading.Thread(target=_srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
_thr.start()
try:
    with mock.patch.dict(os.environ, {}, clear=False), \
         tempfile.TemporaryDirectory(prefix="p3-csrf-") as _csrf_tmp:
        os.environ.pop("QD_CORS_ORIGINS", None)
        _c = http.client.HTTPConnection("127.0.0.1", _srv.server_port, timeout=3.0)
        _c.request("OPTIONS", "/v1/models", headers={"Origin": "https://evil.example"})
        _r1 = _c.getresponse()
        _r1.read()
        check("HTTP OPTIONS /v1/models omits ACAO for untrusted Origin",
              _r1.status == 204 and _r1.getheader("Access-Control-Allow-Origin") is None,
              (_r1.status, _r1.getheader("Access-Control-Allow-Origin")))
        _c.request("OPTIONS", "/v1/models", headers={"Origin": "http://localhost:3000"})
        _r2 = _c.getresponse()
        _r2.read()
        check("HTTP OPTIONS /v1/models echoes loopback Origin with Vary: Origin",
              _r2.status == 204
              and _r2.getheader("Access-Control-Allow-Origin") == "http://localhost:3000"
              and _r2.getheader("Vary") == "Origin",
              (_r2.status, _r2.getheader("Access-Control-Allow-Origin"), _r2.getheader("Vary")))

        _orig_acc_dir, _orig_panel = P.ACCOUNTS_DIR, P.PANEL
        try:
            P.ACCOUNTS_DIR = _csrf_tmp
            P.PANEL = ST.PanelSessions(lambda: _csrf_tmp)
            ST.set_panel_password(_csrf_tmp, "batch3-panel-secret")
            _ptok = P.PANEL.create()

            _c.request("POST", "/admin/shutdown", body=b'{"confirm":true}',
                       headers={"Origin": "https://evil.example", "Content-Type": "application/json"})
            _r3 = _c.getresponse()
            _r3.read()
            check("unauthenticated POST /admin/shutdown with foreign Origin returns 401 before CSRF",
                  _r3.status == 401, _r3.status)

            _c.request("POST", "/admin/shutdown", body=b'{"confirm":true}',
                       headers={"Origin": "https://evil.example", "X-Panel-Token": _ptok,
                                "Content-Type": "application/json"})
            _r4 = _c.getresponse()
            _r4.read()
            check("authenticated POST /admin/shutdown with foreign Origin blocked with 403 CSRF",
                  _r4.status == 403, _r4.status)

            _c.request("POST", "/panel/login", body=b'{"password":"batch3-panel-secret"}',
                       headers={"Origin": "https://evil.example", "Content-Type": "application/json"})
            _r5 = _c.getresponse()
            _r5.read()
            check("POST /panel/login with foreign Origin blocked with 403 CSRF",
                  _r5.status == 403, _r5.status)
        finally:
            P.ACCOUNTS_DIR, P.PANEL = _orig_acc_dir, _orig_panel
        _c.close()
finally:
    _srv.shutdown()
    _srv.server_close()
    _thr.join(3.0)


# ---------------------------------------------------------------- 2) Updater integrity & tag validation
print("[2] qoder_updater: strict tag validation, expanded COPY_SUFFIXES & fail-closed SHA-256")
check("validate_tag accepts semver tags",
      UPD.validate_tag("v1.0.3") == "v1.0.3" and UPD.validate_tag("1.2.3-rc.1") == "1.2.3-rc.1")
_bad_tags_rejected = True
for _bt in ("", "../evil", "v1.0.0?foo=1", "v1.0.0#frag", "v1.0.0/../../x"):
    try:
        UPD.validate_tag(_bt)
        _bad_tags_rejected = False
    except ValueError:
        pass
check("validate_tag rejects malformed or traversal tags", _bad_tags_rejected)
check("COPY_SUFFIXES includes WebUI asset extensions (.mjs/.woff2/.png/.ico/.svg) and excludes .exe",
      all(ext in UPD.COPY_SUFFIXES for ext in (".mjs", ".woff2", ".png", ".ico", ".svg", ".tsx"))
      and ".exe" not in UPD.COPY_SUFFIXES)

with tempfile.TemporaryDirectory(prefix="p3-upd-") as _tmp:
    _app = os.path.join(_tmp, "app")
    os.makedirs(_app)
    with open(os.path.join(_app, "qoder_proxy.py"), "w", encoding="utf-8") as _fh:
        _fh.write('VERSION = "1.0.2"\n')

    # Build a valid v1.0.3 tarball with internal SHA256SUMS
    _src = os.path.join(_tmp, "src")
    os.makedirs(_src)
    _py_bytes = b'VERSION = "1.0.3"\n'
    _py_sha = hashlib.sha256(_py_bytes).hexdigest()
    with open(os.path.join(_src, "qoder_proxy.py"), "wb") as _fh:
        _fh.write(_py_bytes)
    with open(os.path.join(_src, "SHA256SUMS"), "w", encoding="utf-8") as _fh:
        _fh.write("%s  qoder_proxy.py\n" % _py_sha)
    _tar_path = os.path.join(_tmp, "v1.0.3.tar.gz")
    with tarfile.open(_tar_path, "w:gz") as _tf:
        _tf.add(os.path.join(_src, "qoder_proxy.py"), arcname="repo-1.0.3/qoder_proxy.py")
        _tf.add(os.path.join(_src, "SHA256SUMS"), arcname="repo-1.0.3/SHA256SUMS")
    _tar_sha = hashlib.sha256(open(_tar_path, "rb").read()).hexdigest()

    def _fake_dl(url, dest, timeout=120):
        with open(_tar_path, "rb") as _s, open(dest, "wb") as _d:
            _d.write(_s.read())
        return dest

    with mock.patch.object(UPD, "_in_container", return_value=False), \
         mock.patch.object(UPD, "latest_release", return_value={
             "tag": "v1.0.3", "version": "1.0.3", "url": "", "tarball": "https://example.invalid/v1.0.3.tar.gz", "checksums_url": "",
         }), \
         mock.patch.object(UPD, "_download", side_effect=_fake_dl) as _dl_mock:
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("QD_UPDATE_SHA256", None)
            os.environ.pop("QD_UPDATE_ALLOW_UNVERIFIED", None)
            _no_sha = UPD.apply_update(_app)
            check("apply_update fails closed when no SHA-256 verification source is present",
                  _no_sha.get("ok") is False and "SHA-256" in (_no_sha.get("error") or "")
                  and _dl_mock.call_count == 0,
                  _no_sha)
            _bad_sha = UPD.apply_update(_app, expected_sha256="0" * 64)
            check("apply_update fails closed on SHA-256 mismatch",
                  _bad_sha.get("ok") is False and "mismatch" in (_bad_sha.get("error") or ""),
                  _bad_sha)
            _good_res = UPD.apply_update(_app, expected_sha256=_tar_sha)
            check("apply_update succeeds with matching SHA-256 and valid SHA256SUMS manifest",
                  _good_res.get("ok") is True and _good_res.get("to") == "1.0.3",
                  _good_res)

    # Tampered file inside SHA256SUMS must fail verify_release_manifest
    with open(os.path.join(_src, "qoder_proxy.py"), "wb") as _fh:
        _fh.write(b'VERSION = "1.0.3"\n# tampered\n')
    check("verify_release_manifest detects tampered file",
          "mismatch" in UPD.verify_release_manifest(_src))


# ---------------------------------------------------------------- 3) _install_umid fail-closed integrity
print("[3] _install_umid: fail-closed when npm integrity is missing")
with mock.patch.object(UMID, "resolve_tarball", return_value=("1.1.106", "https://registry.invalid/pkg.tgz", None)), \
     mock.patch.object(UMID, "download_tarball", return_value=b"fake-tgz"), \
     mock.patch.object(UMID, "extract_runtime_bundle", return_value="bundle") as _ext_mock, \
     mock.patch.object(UMID, "scan_bundle_candidates", return_value=[]):
    _r_closed = UMID.fetch_candidates()
    check("fetch_candidates fails closed by default when integrity is None",
          _r_closed is None and _ext_mock.call_count == 0)
    _r_opt = UMID.fetch_candidates(allow_unverified=True)
    check("fetch_candidates proceeds only when allow_unverified=True",
          _r_opt == [] and _ext_mock.call_count == 1)

with mock.patch.object(UMID, "resolve_tarball", return_value=("1.1.106", "https://registry.invalid/pkg.tgz", "sha512-AAAA")), \
     mock.patch.object(UMID, "download_tarball", return_value=b"fake-tgz"), \
     mock.patch.object(UMID, "extract_runtime_bundle") as _ext_mock2:
    check("fetch_candidates still aborts on bad sha512 even if allow_unverified=True",
          UMID.fetch_candidates(allow_unverified=True) is None and _ext_mock2.call_count == 0)


# ---------------------------------------------------------------- 4) qoder_wb_compat CSRF, JSON 400 & read-only GET credits
print("[4] qoder_wb_compat: CSRF guard, malformed JSON 400 & read-only GET /api/accounts/<uid>/credits")


class _MiniHandler:
    def __init__(self, headers=None, raw_body=b""):
        self.headers = dict(headers or {})
        if raw_body and "Content-Length" not in self.headers:
            self.headers["Content-Length"] = str(len(raw_body))
        self.rfile = io.BytesIO(raw_body)
        self.client_address = ("127.0.0.1", 54321)
        self.status = None
        self.payload = None

    def _panel_ok(self):
        return True

    def _json(self, code, obj, extra_headers=None):
        self.status = code
        self.payload = obj


# CSRF checks
_h_csrf1 = _MiniHandler(headers={"Host": "127.0.0.1:8790", "Origin": "https://evil.example"}, raw_body=b"{}")
WB.handle_api(P, _h_csrf1, "POST", "/api/accounts/u1/refresh", {})
check("cross-origin Origin on POST /api/* blocked with 403", _h_csrf1.status == 403, _h_csrf1.status)

_h_csrf2 = _MiniHandler(headers={"Host": "127.0.0.1:8790", "Sec-Fetch-Site": "cross-site"}, raw_body=b"{}")
WB.handle_api(P, _h_csrf2, "DELETE", "/api/keys/k1", {})
check("Sec-Fetch-Site: cross-site on DELETE /api/* blocked with 403", _h_csrf2.status == 403, _h_csrf2.status)

check("_same_origin_request_ok accepts same-port loopback and rejects cross-port / null Origin",
      P._same_origin_request_ok({"Host": "127.0.0.1:8790", "Origin": "http://localhost:8790"}) is True
      and P._same_origin_request_ok({"Host": "127.0.0.1:8790", "Origin": "http://localhost:9999"}) is False
      and P._same_origin_request_ok({"Host": "127.0.0.1:8790", "Origin": "null"}) is False)

# Malformed JSON / Content-Length returns 400 instead of 500
_h_badjson = _MiniHandler(headers={"Host": "127.0.0.1:8790"}, raw_body=b"{not-valid-json")
WB.handle_api(P, _h_badjson, "POST", "/api/keys", {})
check("malformed JSON body returns 400 (not unhandled 500)", _h_badjson.status == 400, (_h_badjson.status, _h_badjson.payload))

_h_badlen = _MiniHandler(headers={"Host": "127.0.0.1:8790", "Content-Length": "abc"})
WB.handle_api(P, _h_badlen, "POST", "/api/keys", {})
check("non-integer Content-Length returns 400", _h_badlen.status == 400, _h_badlen.status)

_h_neglen = _MiniHandler(headers={"Host": "127.0.0.1:8790", "Content-Length": "-10"})
WB.handle_api(P, _h_neglen, "POST", "/api/keys", {})
check("negative Content-Length returns 400", _h_neglen.status == 400, _h_neglen.status)

_h_arr = _MiniHandler(headers={"Host": "127.0.0.1:8790"}, raw_body=b"[1, 2, 3]")
WB.handle_api(P, _h_arr, "POST", "/api/keys", {})
check("non-object JSON array returns 400", _h_arr.status == 400, _h_arr.status)

# Read-only GET vs stateful POST on /api/accounts/<uid>/credits
with tempfile.TemporaryDirectory(prefix="p3-cred-") as _tmp:
    _acct = A.Account({"uid": "u-cred-1", "realm": "cn", "accessToken": "tok"})
    _acct.credits = {"remain": 321, "remain_effective": 321, "updated_at": time.time() - 30}
    _fetch_calls = []

    def _fake_fetch():
        _fetch_calls.append(1)
        _acct.credits = {"remain": 654, "remain_effective": 654, "updated_at": time.time()}
        return {"ok": True}

    _acct.fetch_credits = _fake_fetch
    _pool = A.AccountPool(_tmp, log=lambda *a, **k: None)
    _pool.accounts.append(_acct)
    with mock.patch.object(P, "POOL", _pool):
        _h_get = _MiniHandler(headers={"Host": "127.0.0.1:8790"})
        WB.handle_api(P, _h_get, "GET", "/api/accounts/u-cred-1/credits", {})
        check("GET /api/accounts/<uid>/credits is strictly read-only (0 upstream calls, cached=True)",
              _h_get.status == 200 and len(_fetch_calls) == 0
              and _h_get.payload.get("cached") is True and _h_get.payload.get("credits") == 321,
              (_h_get.status, _fetch_calls, _h_get.payload))

        _h_post = _MiniHandler(headers={"Host": "127.0.0.1:8790", "Origin": "http://127.0.0.1:8790"})
        WB.handle_api(P, _h_post, "POST", "/api/accounts/u-cred-1/credits", {})
        check("POST /api/accounts/<uid>/credits refreshes live credits",
              _h_post.status == 200 and len(_fetch_calls) == 1
              and _h_post.payload.get("cached") is False and _h_post.payload.get("credits") == 654,
              (_h_post.status, _fetch_calls, _h_post.payload))


# ---------------------------------------------------------------- 5) Windows Desktop & WebUI security invariants
print("[5] Windows Desktop qoder2api.cs/manifest & WebUI AddAccountDialog/api.ts invariants")
_cs = open(os.path.join(ROOT, "windows", "desktop", "qoder2api.cs"), encoding="utf-8").read()
_manifest = open(os.path.join(ROOT, "windows", "desktop", "qoder2api.manifest"), encoding="utf-8").read()
_dlg = open(os.path.join(ROOT, "web", "components", "common", "accounts", "AddAccountDialog.tsx"), encoding="utf-8").read()
_api = open(os.path.join(ROOT, "web", "lib", "api.ts"), encoding="utf-8").read()

check("qoder2api.manifest version synced to qoder_proxy.VERSION",
      ('version="%s.0"' % P.VERSION) in _manifest, P.VERSION)
check("qoder2api.cs hooks NavigationStarting and restricts to IsLocalGatewayUri",
      "core.NavigationStarting += OnNavigationStarting;" in _cs and "IsLocalGatewayUri(" in _cs)
check("qoder2api.cs validates http/https scheme before ShellExecute",
      "IsSafeExternalBrowserUrl(" in _cs and 'scheme != "http" && scheme != "https"' in _cs)
check("qoder2api.cs disables DevTools by default (opt-in via DevToolsEnabled)",
      "internal static bool DevToolsEnabled = false;" in _cs
      and "core.Settings.AreDevToolsEnabled = allowDevTools;" in _cs)
check("qoder2api.cs uses boundary-checked repo match & graceful CTRL_BREAK_EVENT before Kill",
      "ContainsPathWithBoundary(" in _cs and "TrySendGracefulBreak(" in _cs)
check("AddAccountDialog passes targetUid on both OAuth retry buttons",
      "startOAuth(realm)" not in _dlg and _dlg.count("startOAuth(realm, targetUid)") >= 3)
check("AddAccountDialog masks PAT input with password type by default",
      "type={patVisible ? 'text' : 'password'}" in _dlg and "useState(false)" in _dlg)
_acct_block = _api[_api.index("export const accountApi"):_api.index("export const upstreamApi")]
_rc_block = _acct_block[_acct_block.index("refreshCredits:"):_acct_block.index("checkinAll:")]
check("web/lib/api.ts credits refresh uses POST (no state-changing GET)",
      "post<{" in _rc_block
      and "get<{" not in _rc_block
      and "/credits" not in _acct_block)

finish()
