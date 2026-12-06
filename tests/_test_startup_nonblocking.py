# -*- coding: utf-8 -*-
"""Regression suite: gateway startup must bind /health immediately without blocking on upstream network.

    python tests/_test_startup_nonblocking.py
"""
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _suite_head import *  # noqa: F401,F403

P, A = bootstrap()
declare_suite(__file__, ["qoder_proxy.py", "windows/desktop/QoderManager.cs"])


def _free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


# 1) free_model_names must stay strictly offline (never call read_dynamic_models)
print("[1] free_model_names() stays strictly offline")
with P._lock:
    _saved_cache = dict(P._models_cache)
    _saved_offline = dict(P._offline_models_cache)
    P._models_cache.clear()
    P._offline_models_cache.clear()
_net_calls = []
try:
    with mock.patch.object(P, "read_dynamic_models",
                           side_effect=lambda *a, **k: (_net_calls.append((a, k)) or [])):
        _names = P.free_model_names("intl")
    check("free_model_names does not trigger read_dynamic_models network call",
          len(_net_calls) == 0 and isinstance(_names, set), (_net_calls, _names))
finally:
    with P._lock:
        P._models_cache.clear()
        P._models_cache.update(_saved_cache)
        P._offline_models_cache.clear()
        P._offline_models_cache.update(_saved_offline)


# 2) Real subprocess startup must answer /health rapidly even when QD_INTL_GATEWAY fails DNS
print("[2] Real gateway subprocess answers /health quickly despite unresolvable upstream DNS")
with tempfile.TemporaryDirectory(prefix="qd-start-fast-") as _tmp:
    _acc_dir = os.path.join(_tmp, "accounts")
    _log_dir = os.path.join(_tmp, "logs")
    os.makedirs(_acc_dir, exist_ok=True)
    os.makedirs(_log_dir, exist_ok=True)
    # Seed an enabled intl account so startup previously triggered read_dynamic_models("intl")
    with open(os.path.join(_acc_dir, "u-fast-1.json"), "w", encoding="utf-8") as fh:
        json.dump({
            "uid": "u-fast-1",
            "nickname": "fast-test",
            "realm": "intl",
            "accessToken": "dt-fake-token",
            "refreshToken": "drt-fake-token",
            "expiresAt": int(time.time()) + 7200,
            "enabled": True,
        }, fh)
    _port = _free_port()
    _env = dict(os.environ)
    _env["ACCOUNTS_DIR"] = _acc_dir
    _env["QD_LOG_DIR"] = _log_dir
    _env["QD_PROXY_USAGE_DIR"] = os.path.join(_log_dir, "usage")
    _env["QD_PROXY_DEFAULT_REALM"] = "intl"
    _env["QD_INTL_GATEWAY"] = "https://nonexistent.invalid"
    _env["QD_LOG_REDIRECTED"] = "1"
    for _k in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        _env.pop(_k, None)

    _t0 = time.monotonic()
    _proc = subprocess.Popen(
        [sys.executable, os.path.join(ROOT, "qoder_proxy.py"),
         "--host", "127.0.0.1", "--port", str(_port)],
        cwd=ROOT,
        env=_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    _ready_elapsed = None
    _health = None
    _opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        while time.monotonic() - _t0 < 8.0:
            if _proc.poll() is not None:
                break
            try:
                with _opener.open("http://127.0.0.1:%d/health" % _port, timeout=1.0) as r:
                    _health = json.loads(r.read().decode("utf-8"))
                    if _health.get("ok"):
                        _ready_elapsed = time.monotonic() - _t0
                        break
            except Exception:
                time.sleep(0.1)
    finally:
        try:
            _proc.terminate()
            _proc.wait(timeout=3.0)
        except Exception:
            try:
                _proc.kill()
                _proc.wait(timeout=2.0)
            except Exception:
                pass
        if _proc.stdout:
            _proc.stdout.close()
        if _proc.stderr:
            _proc.stderr.close()

    check("gateway answers /health ok=True within 8s despite unresolvable QD_INTL_GATEWAY",
          _ready_elapsed is not None and _ready_elapsed < 8.0 and bool((_health or {}).get("ok")),
          (_ready_elapsed, _health))
    check("gateway startup completes fast (< 5s, no synchronous DNS/clock-skew block)",
          _ready_elapsed is not None and _ready_elapsed < 5.0,
          _ready_elapsed)


# 3) Desktop shell avoids duplicate log tee and allows ample readiness headroom
print("[3] QoderManager.cs sets QD_LOG_REDIRECTED=1 and 25s readiness headroom")
_desktop_src = open(os.path.join(ROOT, "windows", "desktop", "QoderManager.cs"), encoding="utf-8").read()
check("QoderManager.cs sets QD_LOG_REDIRECTED=1 to prevent duplicate gateway log lines",
      'envMap["QD_LOG_REDIRECTED"] = "1";' in _desktop_src)
check("QoderManager.cs waits up to 25s for gateway readiness",
      "sw.ElapsedMilliseconds < 25000" in _desktop_src)

finish()
