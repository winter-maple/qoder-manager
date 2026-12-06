# -*- coding: utf-8 -*-
"""Batch 1 gateway P0 regressions: lease release, __main__ identity, shutdown & PID lifecycle."""
import http.client
import io
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _suite_head import ROOT, bootstrap, check, declare_suite, finish

P, A = bootstrap()
import qoder_scheduler as S          # noqa: E402
import qoder_traffic_guard as TG     # noqa: E402

declare_suite(__file__, ["qoder_proxy.py", "qoder_scheduler.py"])


# ---------------------------------------------------------------- 1) UpstreamQueued lease release
print("[1] open_upstream releases team lease on UpstreamQueued (visible & fast modes)")
_QUEUE_JSON = json.dumps({"code": "10605", "isQueued": True, "retryAfterSeconds": 10})
for _mode in ("visible", "fast"):
    with tempfile.TemporaryDirectory(prefix="p0-lease-") as _tmp:
        _acct = A.Account(
            {
                "uid": "team-p0-user-0001",
                "accessToken": "tok-fixture",
                "refreshToken": "ref-fixture",
                "expiresAt": int(time.time()) + 3600,
                "realm": "cn",
                "enabled": True,
            },
            path=os.path.join(_tmp, "acct.json"),
        )
        _acct.team_plan = True
        _pool = A.AccountPool(_tmp, log=lambda *a, **k: None)
        _pool.accounts.append(_acct)

        def _queued_403(*args, **kwargs):
            raise urllib.error.HTTPError(
                "https://gateway.invalid/chat", 403, "queued", {},
                io.BytesIO(_QUEUE_JSON.encode("utf-8")),
            )

        with mock.patch.dict(os.environ, {
            "QD_QUEUE_WAIT_MODE": _mode,
            "QD_TRAFFIC_GUARD": "on",
            "QD_TEAM_MAX_CONCURRENCY": "1",
            "QD_TEAM_MIN_GAP_SECS": "0",
            "QD_TEAM_WAIT_SECS": "2",
        }):
            with mock.patch.object(P, "POOL", _pool), \
                 mock.patch.object(P, "build_qoder_body", return_value={"parameters": {}}), \
                 mock.patch.object(P, "resolve_model_key", return_value="dfmodel"), \
                 mock.patch.object(P, "exclusive_realm", return_value=""), \
                 mock.patch.object(P, "conversation_identity", return_value=None), \
                 mock.patch.object(P, "assign_prefix_session"), \
                 mock.patch.object(P, "validate_public_http_url", side_effect=lambda u: u), \
                 mock.patch.object(P.SESSIONS, "get", return_value=SimpleNamespace(headers=lambda *a, **k: {})), \
                 mock.patch.object(P.urllib.request, "urlopen", side_effect=_queued_403):
                _raised = None
                try:
                    P.open_upstream(
                        {"model": "DeepSeek-Flash", "messages": []},
                        only_account=_acct, target_realm="cn",
                    )
                except P.UpstreamQueued as exc:
                    _raised = exc
                check("%s mode raises UpstreamQueued" % _mode, isinstance(_raised, P.UpstreamQueued))
                # Immediate re-acquire must succeed without waiting on a leaked lease.
                _t0 = time.monotonic()
                _lid, _soft = TG.acquire_lease(
                    _acct, base_limit=1, base_gap=0.0, wait_secs=2.0,
                    soft_mult=2.0, throttle=P._ADAPTIVE_THROTTLE, throttle_enabled=False,
                )
                _dt = time.monotonic() - _t0
                TG.release_lease(_acct, _lid)
                check(
                    "%s mode released lease immediately (no self-lock)" % _mode,
                    _soft is False and _dt < 0.5,
                    (_soft, round(_dt, 3)),
                )


# ---------------------------------------------------------------- 2) Server flags & idle keep-alive timeout
print("[2] _ExclusiveHTTPServer daemon threads & idle HTTP/1.1 keep-alive timeout")
check("_ExclusiveHTTPServer uses daemon_threads=True", P._ExclusiveHTTPServer.daemon_threads is True)
check("_ExclusiveHTTPServer raises request_queue_size >= 64", P._ExclusiveHTTPServer.request_queue_size >= 64)
check("Handler defines finite default socket timeout", isinstance(P.Handler.timeout, float) and P.Handler.timeout > 0)


class _FastTimeoutHandler(P.Handler):
    timeout = 0.25


_srv = P._ExclusiveHTTPServer(("127.0.0.1", 0), _FastTimeoutHandler)
_srv_thread = threading.Thread(target=_srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
_srv_thread.start()
try:
    _log_before = len(P.LOG_BUFFER)
    _sock = socket.create_connection(("127.0.0.1", _srv.server_port), timeout=3.0)
    try:
        _sock.sendall(b"GET /ping HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: keep-alive\r\n\r\n")
        _sock.settimeout(2.0)
        _resp = b""
        while b"pong" not in _resp:
            _chunk = _sock.recv(4096)
            if not _chunk:
                break
            _resp += _chunk
        check("keep-alive /ping returns 200", b"200 OK" in _resp and b"pong" in _resp, _resp[:120])
        # Wait past Handler.timeout; server must close idle keep-alive socket cleanly.
        _sock.settimeout(2.0)
        _eof = _sock.recv(16)
        check("idle keep-alive socket closed by server timeout", _eof == b"", _eof)
    finally:
        _sock.close()
    _new_logs = list(P.LOG_BUFFER)[_log_before:]
    check(
        "idle keep-alive timeout does not spam gateway logs",
        not any("Request timed out" in str(entry.get("msg") or "") for entry in _new_logs),
        _new_logs,
    )
finally:
    _srv.shutdown()
    _srv.server_close()
    _srv_thread.join(3.0)


# ---------------------------------------------------------------- 3) PID owner check & Scheduler.log without re-import
print("[3] _register_pid_file ownership check & Scheduler.log import safety")
with tempfile.TemporaryDirectory(prefix="p0-pid-") as _tmp:
    _pid_path = os.path.join(_tmp, "gw.pid")
    _drop = P._register_pid_file(_pid_path)
    check("_register_pid_file writes current PID",
          callable(_drop) and open(_pid_path, encoding="utf-8").read().strip() == str(os.getpid()))
    with open(_pid_path, "w", encoding="utf-8") as _fh:
        _fh.write("999999")
    _drop()
    check("cleanup refuses to remove PID file owned by another process",
          os.path.exists(_pid_path) and open(_pid_path, encoding="utf-8").read().strip() == "999999")
    with open(_pid_path, "w", encoding="utf-8") as _fh:
        _fh.write(str(os.getpid()))
    _drop()
    check("cleanup removes PID file when still owned by current process", not os.path.exists(_pid_path))

    # Scheduler.log must not re-import qoder_proxy if it is absent from sys.modules.
    _pool = A.AccountPool(_tmp, log=lambda *a, **k: None)
    _sched = S.Scheduler(_pool, state_dir=_tmp)
    _saved_mod = sys.modules.pop("qoder_proxy", None)
    try:
        _sched.log("isolated scheduler log check")
        check("Scheduler.log does not trigger fresh import of qoder_proxy", "qoder_proxy" not in sys.modules)
    finally:
        if _saved_mod is not None:
            sys.modules["qoder_proxy"] = _saved_mod


# ---------------------------------------------------------------- 4) End-to-end subprocess: __main__ logs + duplicate PID + shutdown with idle keep-alive
print("[4] Real `python qoder_proxy.py` __main__ logs, duplicate-launch PID safety & graceful shutdown")
with tempfile.TemporaryDirectory(prefix="p0-e2e-") as _tmp:
    # Reserve an ephemeral port then release it for the subprocess.
    _probe_sock = socket.socket()
    _probe_sock.bind(("127.0.0.1", 0))
    _port = _probe_sock.getsockname()[1]
    _probe_sock.close()

    # Enforce strict offline boundary inside the child process via sitecustomize.py.
    _site_dir = os.path.join(_tmp, "site")
    os.makedirs(_site_dir, exist_ok=True)
    with open(os.path.join(_site_dir, "sitecustomize.py"), "w", encoding="utf-8") as _sf:
        _sf.write(
            "import socket\n"
            "_LOOPBACK = {'127.0.0.1', '::1', 'localhost', ''}\n"
            "_orig_gai = socket.getaddrinfo\n"
            "def _safe_gai(host, *args, **kwargs):\n"
            "    if host is not None and str(host).lower() not in _LOOPBACK:\n"
            "        raise OSError('offline test guard blocked DNS: %s' % host)\n"
            "    return _orig_gai(host, *args, **kwargs)\n"
            "socket.getaddrinfo = _safe_gai\n"
        )

    _pidfile = os.path.join(_tmp, "qoder-proxy.pid")
    _env = dict(os.environ)
    for _k in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "all_proxy", "no_proxy"):
        _env.pop(_k, None)
    _env["ACCOUNTS_DIR"] = os.path.join(_tmp, "accounts")
    _env["QD_PROXY_USAGE_DIR"] = os.path.join(_tmp, "usage")
    _env["QD_LOG_DIR"] = os.path.join(_tmp, "logs")
    _env["QD_NO_PAUSE"] = "1"
    _env["PYTHONIOENCODING"] = "utf-8"
    _env["PYTHONPATH"] = _site_dir + (os.pathsep + _env["PYTHONPATH"] if _env.get("PYTHONPATH") else "")

    _proc = subprocess.Popen(
        [sys.executable, os.path.join(ROOT, "qoder_proxy.py"),
         "--port", str(_port), "--panel-password", "p0-test-panel-password",
         "--pid-file", _pidfile],
        cwd=ROOT, env=_env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    _idle_sock = None
    try:
        _ready = False
        _deadline = time.monotonic() + 15.0
        while time.monotonic() < _deadline and _proc.poll() is None:
            try:
                _conn = http.client.HTTPConnection("127.0.0.1", _port, timeout=1.5)
                _conn.request("GET", "/ping")
                _r = _conn.getresponse()
                _r.read()
                _conn.close()
                if _r.status == 200:
                    _ready = True
                    break
            except Exception:
                time.sleep(0.1)
        check("subprocess gateway started on ephemeral port", _ready, _proc.poll())

        if _ready:
            # Wait briefly for pidfile & scheduler startup log
            _pid_txt = open(_pidfile, encoding="utf-8").read().strip() if os.path.exists(_pidfile) else ""
            check("gateway wrote its own PID file after bind", _pid_txt == str(_proc.pid), (_pid_txt, _proc.pid))

            # Log in to panel to authenticate /logs and /admin/shutdown
            _conn = http.client.HTTPConnection("127.0.0.1", _port, timeout=3.0)
            _login_body = json.dumps({"password": "p0-test-panel-password"}).encode("utf-8")
            _conn.request("POST", "/panel/login", body=_login_body,
                          headers={"Content-Type": "application/json"})
            _login_r = _conn.getresponse()
            _login_json = json.loads(_login_r.read().decode("utf-8"))
            _panel_cookie = (_login_r.getheader("Set-Cookie") or "").split(";", 1)[0]
            _conn.close()
            _panel_headers = {"Cookie": _panel_cookie} if _panel_cookie else {
                "X-Panel-Token": str(_login_json.get("token") or "")
            }

            # Check /logs sees [调度器] logs (proves no __main__ split-brain!)
            _conn = http.client.HTTPConnection("127.0.0.1", _port, timeout=3.0)
            _conn.request("GET", "/logs", headers=_panel_headers)
            _lr = _conn.getresponse()
            _logs_data = json.loads(_lr.read().decode("utf-8"))
            _conn.close()
            _entries = _logs_data.get("logs") or _logs_data.get("entries") or []
            _has_sched = any("[调度器]" in str(item.get("msg") if isinstance(item, dict) else item)
                             for item in _entries)
            check("__main__ startup routes Scheduler logs into live /logs buffer",
                  _lr.status == 200 and _has_sched, (_lr.status, _entries[-5:]))

            # Launch duplicate instance with the SAME --pid-file; must exit 0 and preserve live PID file
            _dup = subprocess.run(
                [sys.executable, os.path.join(ROOT, "qoder_proxy.py"),
                 "--port", str(_port), "--pid-file", _pidfile],
                cwd=ROOT, env=_env, capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=15,
            )
            _pid_after_dup = open(_pidfile, encoding="utf-8").read().strip() if os.path.exists(_pidfile) else ""
            check("duplicate launch exits cleanly without clobbering or deleting live PID file",
                  _dup.returncode == 0 and _pid_after_dup == str(_proc.pid),
                  (_dup.returncode, _pid_after_dup, _proc.pid))

            # Keep an idle HTTP/1.1 keep-alive connection open across shutdown!
            _idle_sock = socket.create_connection(("127.0.0.1", _port), timeout=3.0)
            _idle_sock.sendall(b"GET /ping HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: keep-alive\r\n\r\n")
            _idle_resp = b""
            while b"pong" not in _idle_resp:
                _chunk = _idle_sock.recv(4096)
                if not _chunk:
                    break
                _idle_resp += _chunk
            check("idle HTTP/1.1 keep-alive client established", b"200 OK" in _idle_resp and b"pong" in _idle_resp)

            # Trigger /admin/shutdown while idle keep-alive socket stays open
            _t_shut = time.monotonic()
            _conn = http.client.HTTPConnection("127.0.0.1", _port, timeout=3.0)
            _body = json.dumps({"confirm": True}).encode("utf-8")
            _shut_headers = dict(_panel_headers)
            _shut_headers["Content-Type"] = "application/json"
            _conn.request("POST", "/admin/shutdown", body=_body, headers=_shut_headers)
            _sr = _conn.getresponse()
            _sbody = json.loads(_sr.read().decode("utf-8"))
            _conn.close()
            check("/admin/shutdown accepted", _sr.status == 200 and _sbody.get("stopping") is True, (_sr.status, _sbody))

            _rc = None
            try:
                _rc = _proc.wait(timeout=5.0)
            except subprocess.TimeoutExpired:
                _rc = "timeout"
            _shut_dt = time.monotonic() - _t_shut
            check("gateway exits cleanly despite open idle keep-alive socket (< 5s)",
                  _rc == 0 and _shut_dt < 5.0, (_rc, round(_shut_dt, 2)))
            check("graceful shutdown removes PID file via atexit", not os.path.exists(_pidfile))
    finally:
        if _idle_sock is not None:
            try:
                _idle_sock.close()
            except Exception:
                pass
        if _proc.poll() is None:
            _proc.kill()
            _proc.communicate(timeout=5)

finish()
