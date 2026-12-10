"""Gateway CLI entry point, process/server lifecycle, log buffer & update helpers.

Extracted from ``qoder_proxy.py`` to separate operational lifecycle (PID files,
exclusive port binding, SIGTERM / Windows CTRL_CLOSE handling, shutdown/update
orchestration, log ring buffer, keepalive bridge, local account backup, and
``main()``) from the core HTTP gateway facade.

Zero external dependencies (Python standard library only).
"""

import argparse
import atexit
import getpass
import json
import os
import signal
import socket
import sys
import threading
import time
import urllib.request
from http.server import ThreadingHTTPServer

import qoder_accounts
import qoder_fingerprint
import qoder_keepalive
import qoder_logpaths
import qoder_net_policy
import qoder_settings
import qoder_updater
from qoder_runtime import get_runtime


IS_WINDOWS = os.name == "nt"
START_SCRIPT = "start-qoder-proxy.bat" if IS_WINDOWS else "start-qoder-proxy.sh"
FIREWALL_SCRIPT = "allow-firewall.bat" if IS_WINDOWS else "allow-firewall.sh"


# ---------------------------------------------------------------------------
# Console Close, Exclusive Listener, PID File & SIGTERM Serving
# ---------------------------------------------------------------------------

def install_console_close_handler(on_close=None):
    """Release the port when the console window is closed by the user on Windows."""
    if os.name != "nt":
        return None
    try:
        import ctypes
        from ctypes import wintypes

        PHANDLER_ROUTINE = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.DWORD)
        CTRL_CLOSE_EVENT = 2
        CTRL_LOGOFF_EVENT = 5
        CTRL_SHUTDOWN_EVENT = 6

        def _handler(event):
            if event in (CTRL_CLOSE_EVENT, CTRL_LOGOFF_EVENT, CTRL_SHUTDOWN_EVENT):
                if on_close is not None:
                    try:
                        on_close()
                    except Exception:
                        pass
                try:
                    sys.stdout.flush()
                except Exception:
                    pass
                os._exit(0)
            return False

        handler = PHANDLER_ROUTINE(_handler)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.SetConsoleCtrlHandler.argtypes = [PHANDLER_ROUTINE, wintypes.BOOL]
        kernel32.SetConsoleCtrlHandler.restype = wintypes.BOOL
        if not kernel32.SetConsoleCtrlHandler(handler, True):
            return None
        return handler
    except Exception:
        return None


def port_owner_hint(port):
    """One-liner(s) the user can paste to see which process holds *port*."""
    return (
        ["netstat -ano | findstr :%d" % port]
        if IS_WINDOWS
        else ["ss -ltnp | grep :%d" % port, "lsof -iTCP:%d -sTCP:LISTEN" % port]
    )


class _ExclusiveHTTPServer(ThreadingHTTPServer):
    """Exclusive port binding (uses SO_EXCLUSIVEADDRUSE on Windows to stop double-launch)."""

    allow_reuse_address = not IS_WINDOWS
    daemon_threads = True
    request_queue_size = 64

    if IS_WINDOWS:  # pragma: no cover - platform branch
        def server_bind(self):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            super().server_bind()


def _register_pid_file(pid_file, rt=None):
    """Write current PID to *pid_file* and register an owner-checked cleanup."""
    r = get_runtime(rt)
    owner_pid = str(os.getpid())
    try:
        parent = os.path.dirname(os.path.abspath(pid_file))
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(pid_file, "w", encoding="utf-8") as pf:
            pf.write(owner_pid)
    except Exception as exc:
        r.log("pid file write failed (%s): %s" % (pid_file, exc), level="WARN")
        return None

    def _drop_pid_file(path=pid_file, expected=owner_pid):
        try:
            with open(path, "r", encoding="utf-8") as pf:
                if pf.read().strip() != expected:
                    return
        except OSError:
            return
        try:
            os.remove(path)
        except OSError:
            pass

    atexit.register(_drop_pid_file)
    return _drop_pid_file


def serve_http_server(server, rt=None):
    """Handle PID 1 SIGTERM cleanly without deadlocking HTTPServer.shutdown()."""
    r = get_runtime(rt)
    previous = None
    previous_break = None
    installed = False
    installed_break = False
    stopping = False

    def terminate(signum, frame):
        nonlocal stopping
        if not stopping:
            stopping = True
            raise SystemExit(0)

    try:
        if threading.current_thread() is threading.main_thread():
            previous = signal.signal(signal.SIGTERM, terminate)
            installed = True
            if hasattr(signal, "SIGBREAK"):
                previous_break = signal.signal(signal.SIGBREAK, terminate)
                installed_break = True
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            r.log("bye")
    finally:
        stopping = True
        try:
            server.server_close()
        finally:
            if installed:
                signal.signal(signal.SIGTERM, previous)
            if installed_break:
                signal.signal(signal.SIGBREAK, previous_break)


# ---------------------------------------------------------------------------
# In-Memory Log Ring Buffer
# ---------------------------------------------------------------------------

def add_log_entry(msg, level=None, tag=None, rt=None):
    r = get_runtime(rt)
    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    t_short = time.strftime("%H:%M:%S")
    msg_str = str(msg).rstrip()
    if not level:
        lower = msg_str.lower()
        if any(
            k in lower
            for k in (
                "error",
                "exception",
                "failed",
                "traceback",
                "errno",
                "fatal",
                "token_expire",
                "12153",
            )
        ):
            level = "ERROR"
        elif any(k in lower for k in ("warn", "warning", "retry", "timeout")):
            level = "WARN"
        else:
            level = "INFO"
    if not tag:
        lower = msg_str.lower()
        if (
            "chat:" in lower
            or "chat done" in lower
            or "/v1/chat" in lower
            or "/chat/completions" in lower
            or "responses" in lower
        ):
            tag = "chat"
        elif "scheduler" in lower or "调度器" in lower:
            tag = "scheduler"
        elif (
            "task" in lower
            or "任务" in lower
            or "签到" in lower
            or "checkin" in lower
            or "福利" in lower
        ):
            tag = "tasks"
        elif "account" in lower or "账号" in lower or "pool" in lower or "imported" in lower:
            tag = "accounts"
        elif "model" in lower or "catalog" in lower or "模型" in lower:
            tag = "catalog"
        elif "auth" in lower or "token" in lower or "oauth" in lower:
            tag = "auth"
        elif "settings" in lower or "设置" in lower:
            tag = "settings"
        else:
            tag = "system"
    with r._LOG_LOCK:
        r._LOG_COUNTER = int(r._LOG_COUNTER) + 1
        entry = {
            "id": r._LOG_COUNTER,
            "ts": ts,
            "time": t_short,
            "level": level,
            "tag": tag,
            "msg": msg_str,
        }
        r.LOG_BUFFER.append(entry)
    return entry


def log(msg, level=None, tag=None, rt=None):
    sys.stderr.write("[qd-proxy] %s %s\n" % (time.strftime("%H:%M:%S"), msg))
    sys.stderr.flush()
    add_log_entry(msg, level=level, tag=tag, rt=rt)


def get_logs(limit=200, level="", tag="", search="", since_id=0, rt=None):
    r = get_runtime(rt)
    with r._LOG_LOCK:
        items = list(r.LOG_BUFFER)
    if since_id > 0:
        items = [x for x in items if x["id"] > since_id]
    if level:
        items = [x for x in items if x["level"] == level.upper()]
    if tag:
        items = [x for x in items if x["tag"].lower() == tag.lower()]
    if search:
        s = search.lower()
        items = [x for x in items if s in x["msg"].lower() or s in x["tag"].lower()]
    total = len(items)
    if limit and limit > 0 and since_id == 0:
        items = items[-limit:]
    max_id = items[-1]["id"] if items else since_id
    return {"total": total, "logs": items, "max_id": max_id}


def clear_logs(rt=None):
    r = get_runtime(rt)
    with r._LOG_LOCK:
        r.LOG_BUFFER.clear()


# ---------------------------------------------------------------------------
# Self-Update, Graceful Shutdown, PID Inspection & Local IP Discovery
# ---------------------------------------------------------------------------

def _sanitize_restart_argv(argv):
    """Strip one-shot secret bootstrap flags (--panel-password) before self-update restart."""
    out = []
    skip_next = False
    for arg in list(argv or []):
        if skip_next:
            skip_next = False
            continue
        s = str(arg)
        if s == "--panel-password":
            skip_next = True
            continue
        if s.startswith("--panel-password="):
            continue
        out.append(arg)
    return out


def _update_allow_remote():
    return qoder_net_policy.env_bool("QD_UPDATE_ALLOW_REMOTE", default=False)


def _is_loopback(host):
    return qoder_net_policy.is_loopback_host(host)


def _before_forced_exit(rt=None):
    """Flush buffered usage summary, remove PID file and close listening socket before os._exit."""
    r = get_runtime(rt)
    try:
        r.flush_usage_summary(force=True)
    except Exception:
        pass
    drop = r._ACTIVE_DROP_PID
    if callable(drop):
        try:
            drop()
        except Exception:
            pass
    srv = r._ACTIVE_SERVER
    if srv is not None:
        try:
            srv.socket.close()
        except Exception:
            pass


def _shutdown_allow_remote():
    return str(os.environ.get("QD_SHUTDOWN_ALLOW_REMOTE") or "").strip().lower() in (
        "1",
        "on",
        "true",
        "yes",
        "enable",
        "enabled",
    )


def shutdown_plan_info(rt=None):
    """Read-only readiness check for panel gateway shutdown."""
    r = get_runtime(rt)
    codes, reasons = [], []
    if r.SHUTDOWN_DISABLED:
        codes.append("disabled")
        reasons.append("已禁用（QD_SHUTDOWN_DISABLE=1）")
    if r._SHUTDOWN_STARTED:
        codes.append("stopping")
        reasons.append("网关正在关闭")
    if r._ACTIVE_SERVER is None:
        codes.append("no_listener")
        reasons.append("当前进程未持有监听器（可能是测试或子进程）")
    return {
        "can_shutdown": not reasons,
        "disabled": r.SHUTDOWN_DISABLED,
        "allow_remote": _shutdown_allow_remote(),
        "blocked_codes": codes,
        "blocked_reasons": reasons,
        "restart_hint": (
            "Windows: start-qoder-proxy.bat"
            if IS_WINDOWS
            else "Linux/macOS: ./start-qoder-proxy.sh"
        ),
    }


def schedule_shutdown(delay=0.4, rt=None):
    """Schedule a delayed graceful HTTPServer.shutdown() on a daemon thread."""
    r = get_runtime(rt)

    def _run():
        time.sleep(delay)
        try:
            server.shutdown()
        except Exception as exc:
            with r._SHUTDOWN_LOCK:
                r._SHUTDOWN_STARTED = False
            r.log("shutdown: server.shutdown() failed: %s" % exc, level="WARN", tag="system")

    with r._SHUTDOWN_LOCK:
        if r._SHUTDOWN_STARTED:
            return False
        server = r._ACTIVE_SERVER
        if server is None:
            return False
        r._SHUTDOWN_STARTED = True
        try:
            threading.Thread(target=_run, name="qd-shutdown", daemon=True).start()
        except Exception:
            r._SHUTDOWN_STARTED = False
            raise
    return True


def update_plan_info(rt=None):
    """Preflight info for one-click update (never downloads or mutates files)."""
    r = get_runtime(rt)
    cur = r.VERSION
    latest = ""
    err = ""
    lookup_failed = False
    try:
        latest = qoder_updater.latest_release().get("version") or ""
    except Exception as exc:
        err = str(exc)[:160]
        try:
            cached = r.check_for_update()
        except Exception:
            cached = None
        if isinstance(cached, dict):
            latest = str(cached.get("latest") or "").strip().lstrip("vV")
            err = err or str(cached.get("error") or "")
        if not latest:
            lookup_failed = True
    has = bool(latest) and version_tuple(latest) > version_tuple(cur)
    return {
        "ok": True,
        "current": cur,
        "latest": latest,
        "has_update": has,
        "lookup_failed": lookup_failed,
        "container": qoder_updater._in_container(),
        "disabled": r.UPDATE_DISABLED,
        "can_apply": bool(has) and not r.UPDATE_DISABLED,
        "state": qoder_updater.state(),
        "error": err,
    }


def apply_update_now(tag=None, rt=None):
    """Run blocking self-update under ``_UPDATE_LOCK``."""
    r = get_runtime(rt)
    with r._UPDATE_LOCK:
        return qoder_updater.apply_update(r.APP_ROOT, tag=tag)


def _pid_alive(pid):
    """Cross-platform PID liveness probe (uses Win32 OpenProcess on Windows)."""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    if pid == os.getpid():
        return True
    if os.name == "nt":
        if pid > 0xFFFFFFFF:
            return False
        try:
            import ctypes
            from ctypes import wintypes

            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            STILL_ACTIVE = 259
            ERROR_ACCESS_DENIED = 5
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            kernel32.OpenProcess.restype = wintypes.HANDLE
            kernel32.GetExitCodeProcess.argtypes = [
                wintypes.HANDLE,
                ctypes.POINTER(wintypes.DWORD),
            ]
            kernel32.GetExitCodeProcess.restype = wintypes.BOOL
            kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
            kernel32.CloseHandle.restype = wintypes.BOOL
            handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
            if not handle:
                return ctypes.get_last_error() == ERROR_ACCESS_DENIED
            try:
                exit_code = wintypes.DWORD()
                if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                    return True
                return exit_code.value == STILL_ACTIVE
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except OSError:
        return False
    except Exception:
        return False


def classify_existing_instance(existing, pid_alive=None):
    """Classify a ``/health`` probe payload into ``foreign|healthy|stale|none``."""
    if not isinstance(existing, dict):
        return "none"
    if existing.get("service") not in (None, "qoder-proxy") or "accounts" not in existing:
        return "foreign"
    alive = pid_alive or _pid_alive
    pid = existing.get("pid")
    if pid and not alive(pid):
        return "stale"
    return "healthy"


def version_tuple(value):
    """Parse ``'v1.2.3'`` -> ``(1, 2, 3)``."""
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


def check_for_update(force=False, rt=None):
    """Check GitHub Releases latest tag (cached for ``UPDATE_CHECK_TTL``)."""
    r = get_runtime(rt)
    now = time.time()
    with r._UPDATE_CACHE_LOCK:
        cached = r._update_cache.get("data")
        if cached and not force and now - r._update_cache.get("at", 0) < r.UPDATE_CHECK_TTL:
            return cached
    info = {
        "ok": False,
        "current": r.VERSION,
        "latest": "",
        "has_update": False,
        "url": "",
        "published_at": "",
        "name": "",
        "checked_at": int(now),
        "error": "",
    }
    try:
        url = r.validate_public_http_url(r.UPDATE_CHECK_URL)
        req = urllib.request.Request(
            url,
            headers={
                "Accept": "application/vnd.github+json",
                "User-Agent": "qoder-proxy-update-check",
            },
        )
        with urllib.request.urlopen(req, timeout=8) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        tag = str(data.get("tag_name") or "").strip()
        info.update({
            "ok": True,
            "latest": tag,
            "url": str(data.get("html_url") or ""),
            "published_at": str(data.get("published_at") or ""),
            "name": str(data.get("name") or ""),
            "has_update": bool(tag) and version_tuple(tag) > version_tuple(r.VERSION),
        })
    except Exception as exc:
        info["error"] = str(exc)[:160]
    with r._UPDATE_CACHE_LOCK:
        r._update_cache.update({"at": now, "data": info})
    return info


def local_ip_addresses():
    """Every non-loopback IPv4 address this machine answers on."""
    found = []
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if ip not in found and not ip.startswith("127."):
                found.append(ip)
    except Exception:
        pass
    if not found:
        try:
            probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            probe.connect(("8.8.8.8", 80))
            found.append(probe.getsockname()[0])
            probe.close()
        except Exception:
            pass
    return found


# ---------------------------------------------------------------------------
# Keepalive Bridge & Local Account Backup
# ---------------------------------------------------------------------------

def acc_realm(account, rt=None):
    r = get_runtime(rt)
    return account.realm if account else r.CURRENT_REALM


def open_upstream_for_ready_account(
    payload, account, session_key=None, target_realm=None, usage_ctx=None, rt=None
):
    """Open an upstream stream strictly for a live, enabled, ready account."""
    r = get_runtime(rt)
    model = str((payload or {}).get("model") or "")
    live = r.POOL.get(account.uid) if (r.POOL is not None and account is not None) else account
    if (
        account is None
        or live is not account
        or getattr(account, "_superseded", False)
        or not account.enabled
        or not account.ready(model=model, allow_refresh=True)
    ):
        uid_prefix = (getattr(account, "uid", "") or "")[:8]
        raise LookupError("account %s unavailable or not ready" % uid_prefix)
    ctx = {} if usage_ctx is None else usage_ctx
    ctx["_only_account_require_ready"] = True
    try:
        return r.open_upstream(
            payload,
            session_key=session_key,
            target_realm=target_realm,
            usage_ctx=ctx,
            only_account=account,
        )
    finally:
        ctx.pop("_only_account_require_ready", None)


def _keepalive_send(entry, rt=None):
    """Send a minimal max_tokens=1 keepalive turn to renew upstream prompt cache TTL."""
    r = get_runtime(rt)
    acc = r.POOL.get(entry["account_uid"]) if r.POOL else None
    if (
        acc is None
        or getattr(acc, "_superseded", False)
        or not acc.enabled
        or not acc.ready(model=entry["model"], allow_refresh=True)
    ):
        raise LookupError(
            "keepalive: account %s unavailable or not ready" % (entry["account_uid"] or "")[:8]
        )
    payload = dict(entry["payload"])
    payload["stream"] = False
    payload["max_tokens"] = 1
    usage_ctx = {"_keepalive_session_id": entry["session_id"]}
    resp, used, _enc = r.open_upstream_for_ready_account(
        payload,
        acc,
        session_key=entry["session_id"],
        target_realm=entry["realm"] or None,
        usage_ctx=usage_ctx,
    )
    try:
        obj = r.aggregate_stream(resp, entry["model"], holder={"usage": None})
    finally:
        try:
            resp.close()
        except Exception:
            pass
    usage = obj.get("usage") or {}
    if usage:
        try:
            r.record_usage(
                entry["model"],
                usage,
                stream=False,
                account=(used.uid if used else None) or entry["account_uid"],
                key_id="keepalive",
                realm_reason=usage_ctx.get("realm_reason", ""),
                session_trace=usage_ctx,
            )
        except Exception:
            pass
    return usage


def _write_local_account_backup(accounts_dir, destination):
    """Save a restorable backup with exclusive creation and private POSIX mode."""
    base = os.path.realpath(accounts_dir)
    target = os.path.realpath(destination)
    try:
        inside = os.path.normcase(os.path.commonpath((base, target))) == os.path.normcase(base)
    except ValueError:
        inside = False
    if inside:
        raise ValueError("backup destination must be outside the account directory")
    if not os.path.isdir(base):
        raise ValueError("account directory does not exist")
    failures = []
    accounts = qoder_accounts.AccountPool(base, log=failures.append).load()
    if failures:
        raise OSError("some account files could not be read; no backup written")
    doc = qoder_accounts.build_export_document(accounts, include_secrets=True)
    body = (json.dumps(doc, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    fd = os.open(
        destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600
    )
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(body)
    except BaseException:
        try:
            os.unlink(destination)
        except OSError:
            pass
        raise
    return doc["count"]


# ---------------------------------------------------------------------------
# CLI Entry Point
# ---------------------------------------------------------------------------

def main(rt=None):
    r = get_runtime(rt)
    ap = argparse.ArgumentParser(
        description="Qoder (qoder.com.cn / qoder.com) -> OpenAI-compatible proxy"
    )
    ap.add_argument("--host", default=os.environ.get("HOST") or "127.0.0.1")
    ap.add_argument("--port", type=int, default=int(os.environ.get("PORT") or "8790"))
    ap.add_argument(
        "--lan",
        action="store_true",
        help="listen on every interface so other devices on the "
             "LAN can reach it (implies --host 0.0.0.0 and forces "
             "an api key)",
    )
    ap.add_argument(
        "--api-key",
        default=os.environ.get("API_KEY") or os.environ.get("QD_PROXY_KEY") or None,
        help="require this bearer token on /v1/* (optional)",
    )
    ap.add_argument(
        "--system-prompt",
        help="system message used when the request has none "
             "(if omitted, follow the panel's template prompt setting)",
    )
    ap.add_argument(
        "--usage-dir",
        default=None,
        help="where to store usage.jsonl / usage-summary.json (default: ./usage)",
    )
    ap.add_argument(
        "--accounts-dir",
        default=os.environ.get("ACCOUNTS_DIR") or None,
        help="where the per-account credential files live (default: ./accounts)",
    )
    ap.add_argument(
        "--panel-password",
        default=None,
        help="set an explicit panel password on startup (prefer the local prompt)",
    )
    offline = ap.add_mutually_exclusive_group()
    offline.add_argument(
        "--set-panel-password",
        action="store_true",
        help="set or reset the panel password interactively, without starting the server",
    )
    offline.add_argument(
        "--backup-accounts",
        metavar="FILE",
        help="write a restorable account backup to a new file without starting the server",
    )
    offline.add_argument(
        "--import-local-credential",
        metavar="FILE",
        help="import a local credentials file without starting the server",
    )
    offline.add_argument(
        "--encrypt-accounts",
        action="store_true",
        help="encrypt stored account tokens on disk using Windows DPAPI without starting the server",
    )
    offline.add_argument(
        "--decrypt-accounts",
        action="store_true",
        help="decrypt Windows DPAPI-protected account tokens back to plaintext without starting the server",
    )
    ap.add_argument(
        "--credential-format",
        choices=("cli", "app"),
        default=None,
        help="input format for --import-local-credential (default: cli)",
    )
    ap.add_argument(
        "--credential-realm",
        choices=("cn", "intl"),
        default=None,
        help="required input realm for --import-local-credential",
    )
    ap.add_argument(
        "--pid-file",
        default=None,
        help="write the server PID to this file (stop.bat uses it; removed on exit)",
    )
    args = ap.parse_args()
    if args.accounts_dir:
        r.ACCOUNTS_DIR = os.path.abspath(args.accounts_dir)
    if args.import_local_credential is None and (args.credential_realm or args.credential_format):
        ap.error("credential options require --import-local-credential")
    if (
        args.set_panel_password
        or args.backup_accounts is not None
        or args.import_local_credential is not None
        or args.encrypt_accounts
        or args.decrypt_accounts
    ):
        if args.panel_password is not None:
            ap.error("--panel-password is a server startup option")
        try:
            if args.set_panel_password:
                if not sys.stdin.isatty():
                    ap.error("--set-panel-password needs an interactive terminal")
                password = getpass.getpass("New panel password: ")
                if password != getpass.getpass("Confirm panel password: "):
                    ap.error("passwords did not match")
                qoder_settings.set_panel_password(r.ACCOUNTS_DIR, password)
                print("Panel password set; existing panel sessions are invalidated.")
            elif args.backup_accounts is not None:
                count = _write_local_account_backup(r.ACCOUNTS_DIR, args.backup_accounts)
                print("Local backup written (%d accounts)." % count)
            elif args.encrypt_accounts:
                count = qoder_accounts.encrypt_accounts_in_dir(r.ACCOUNTS_DIR)
                print("Encrypted %d account file(s) with Windows DPAPI." % count)
            elif args.decrypt_accounts:
                count = qoder_accounts.decrypt_accounts_in_dir(r.ACCOUNTS_DIR)
                print("Decrypted %d account file(s) back to plaintext." % count)
            else:
                if not args.credential_realm:
                    ap.error("--import-local-credential requires --credential-realm")
                try:
                    pool = qoder_accounts.AccountPool(r.ACCOUNTS_DIR)
                    pool.load()
                    qoder_accounts.import_local_credential_file(
                        args.import_local_credential,
                        args.credential_realm,
                        args.credential_format or "cli",
                    )
                except Exception:
                    ap.error(
                        "local credential import failed: check path, permissions, format and companion files"
                    )
                print("Local credential imported. Restart the gateway to reload accounts.")
        except (ValueError, OSError, EOFError) as exc:
            ap.error(str(exc))
        return
    if not qoder_fingerprint.no_machine_salt_env():
        try:
            _msalt = qoder_settings.ensure_machine_salt(r.ACCOUNTS_DIR)
            qoder_fingerprint.set_install_salt(_msalt)
        except Exception:
            pass
    if qoder_accounts.vpc_config_error():
        sys.stderr.write(
            "[ERROR] invalid QD_CN_VPC_ENDPOINT: %s\n"
            "        expected an instance name (e.g. acme) or one of\n"
            "        acme.vpc.qoder.com.cn / acme-openapi.vpc.qoder.com.cn /\n"
            "        acme-gateway.vpc.qoder.com.cn\n" % qoder_accounts.vpc_config_error()
        )
        raise SystemExit(1)
    app_root = r.APP_ROOT
    qoder_logpaths.install_stream_logging(app_root)
    if not args.usage_dir and not os.environ.get("QD_PROXY_USAGE_DIR"):
        _migration = qoder_logpaths.migrate_legacy_usage(app_root, r.USAGE_DIR)
        if _migration["copied"] or _migration["conflicts"]:
            r.log(
                "legacy usage preserved: copied=%s conflicts=%s"
                % (_migration["copied"], _migration["conflicts"]),
                tag="system",
            )

    if args.lan and args.host == "127.0.0.1":
        args.host = "0.0.0.0"
    if args.usage_dir:
        r.USAGE_DIR = os.path.abspath(args.usage_dir)
        r.USAGE_LOG = os.path.join(r.USAGE_DIR, "usage.jsonl")
        r.USAGE_SUMMARY = os.path.join(r.USAGE_DIR, "usage-summary.json")

    def _probe_health(timeout=2.0):
        try:
            url = "http://%s:%d/health" % (
                "127.0.0.1" if args.host == "0.0.0.0" else args.host,
                args.port,
            )
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with opener.open(url, timeout=timeout) as probe:
                return json.loads(probe.read().decode("utf-8"))
        except Exception:
            return None

    existing = None
    for _attempt in range(3):
        existing = _probe_health()
        if classify_existing_instance(existing) != "stale":
            break
        print()
        print("  [WARN] %d 端口仍有人在应答 /health，但它的进程已经退出" % args.port)
        print("         （旧实例正在释放端口）。继续启动新实例：等待 %d/3 ..." % (_attempt + 1))
        sys.stdout.flush()
        time.sleep(1.2)
        existing = None
    _kind = classify_existing_instance(existing)
    if _kind == "foreign":
        who = (existing or {}).get("service") or "an unknown HTTP service"
        print()
        print("  [ERROR] port %d is already taken by another program: %s" % (args.port, who))
        print("          qd-proxy itself is NOT running - nothing was started.")
        print()
        print("  Fix: start qoder-proxy on a different port, e.g.")
        print("          %s %d" % (START_SCRIPT, args.port + 1))
        print("          python qoder_proxy.py --port %d" % (args.port + 1))
        print()
        for cmd in port_owner_hint(args.port):
            print("  Check who owns the port:  %s" % cmd)
        print()
        raise SystemExit(1)
    if _kind == "healthy":
        print()
        print("  [已有一个反代在 %d 端口运行，无需重复启动]" % args.port)
        print(
            "  PID: %s · 版本: %s · 启动于: %s"
            % (
                existing.get("pid") or "?",
                existing.get("version") or "?",
                existing.get("started_iso") or "?",
            )
        )
        print("  账号: %s @ %s" % (existing.get("uid", "?"), existing.get("domain", "?")))
        print("  看板: http://127.0.0.1:%d/" % args.port)
        print()
        print(
            "  如果要重启: 用 stop 脚本（Windows: stop-qoder-proxy.bat /"
            " Linux·macOS: ./stop-qoder-proxy.sh），再启动本程序。"
        )
        print()
        return

    r.API_KEY = args.api_key
    r.SYSTEM_PROMPT = args.system_prompt
    r.NETWORK_AUTH_REQUIRED = args.lan or not _is_loopback(args.host)
    saved_key, key_from_panel = qoder_settings.api_key_override(r.ACCOUNTS_DIR)
    if key_from_panel and not args.api_key:
        r.API_KEY = saved_key
        r.API_KEY_FILE_SET = True
    if r.NETWORK_AUTH_REQUIRED and not r.API_KEY:
        try:
            r.API_KEY, _ = qoder_settings.ensure_launcher_key(r.ACCOUNTS_DIR)
        except OSError:
            ap.error("could not read or save gateway settings; server not started")
    if args.panel_password is not None:
        try:
            qoder_settings.set_panel_password(r.ACCOUNTS_DIR, args.panel_password)
        except (OSError, ValueError) as exc:
            ap.error(str(exc))
        r.log("panel      : password set from --panel-password")
    elif qoder_settings.panel_password_is_default(r.ACCOUNTS_DIR):
        r.log(
            "panel locked: run python qoder_proxy.py --set-panel-password "
            "locally with the same accounts directory",
            level="WARN",
        )

    r.POOL = qoder_accounts.AccountPool(r.ACCOUNTS_DIR, log=r.log)
    r.POOL.load()
    r.load_persisted_realm()
    r.load_persisted_outbound_proxy()
    try:
        r.POOL.apply_settings(
            limits_data=qoder_settings.limits_data(r.ACCOUNTS_DIR),
            free_models=r.free_model_names(r.CURRENT_REALM),
        )
    except Exception as exc:
        r.log("quota limits apply failed at startup: %s" % exc, level="WARN")
    try:
        r.CREDITS_USAGE_REFRESHER = qoder_accounts.CreditsUsageRefresher(r.POOL, log=r.log)
        r.CREDITS_USAGE_REFRESHER.start()
        r.log(
            "credits usage refresher started (interval=%ds)"
            % r.CREDITS_USAGE_REFRESHER.interval_seconds,
            tag="credits",
        )
    except Exception as exc:
        r.CREDITS_USAGE_REFRESHER = None
        r.log("credits usage refresher failed to start: %s" % exc, level="WARN")
    try:
        _intl = [
            a
            for a in (r.POOL.accounts if r.POOL else [])
            if getattr(a, "realm", "") == "intl" and a.enabled
        ]
        if _intl and r._in_container():
            r.log(
                "container egress + intl accounts detected (%d): upstream may "
                "rate-limit or queue the intl gateway from datacenter IPs. "
                "Prefer a residential egress or the CN realm (issue #57)." % len(_intl),
                level="WARN",
                tag="realm",
            )
    except Exception:
        pass
    try:
        _env = r.env_report()
        r.log(
            "env: container=%s proxy=%s accounts_writable=%s identity_cached=%s "
            "clock_skew=%ss traffic_guard=%s"
            % (
                _env["container"],
                _env["proxy"],
                _env["accounts_writable"],
                _env["identity_cached"],
                "?" if _env["clock_skew_s"] is None else _env["clock_skew_s"],
                _env["traffic_guard"],
            ),
            tag="realm",
        )
        if not _env["accounts_writable"]:
            r.log(
                "accounts dir is not writable: device identity cannot persist, "
                "container rebuild will look like a new device (issue #18)",
                level="WARN",
                tag="realm",
            )
    except Exception:
        pass
    from qoder_scheduler import Scheduler

    r.SCHEDULER = Scheduler(r.POOL, usage_dir=r.USAGE_DIR)
    r.SCHEDULER.start()

    if not r.POOL.accounts:
        try:
            detected = qoder_accounts.scan_desktop_credentials()
        except Exception:
            detected = []
        usable = [d for d in detected if d.get("valid")]
        if usable:
            r.log("no accounts yet - detected %d local credential(s), NOT importing" % len(usable))
            for d in usable:
                r.log(
                    "  available: %s  %s  %s"
                    % (
                        (d.get("uid") or "?")[:8],
                        d.get("nickname") or "(no name)",
                        d.get("realmName") or d.get("realm"),
                    )
                )
            r.log("open the dashboard and click [Scan local credentials] to import")
        else:
            r.log("no accounts yet - no local Qoder credentials found on this machine")
    rep = r.current_account()
    r.log("accounts   : %d total, %d usable" % (len(r.POOL.accounts), r.POOL.count_ready()))
    for account in r.POOL.accounts:
        r.log(
            "  - %s  %s  %s  %s"
            % (account.uid[:8], account.nickname or "(no name)", account.realm, account.domain)
        )
    r.log("store      : %s" % r.ACCOUNTS_DIR)
    r.log("credential : %s" % (rep.path if rep else "-"))
    r.log("account    : %s @ %s" % (rep.uid if rep else "-", rep.domain if rep else "-"))
    r.log(
        "realm      : %s (%s)"
        % (
            r.CURRENT_REALM,
            qoder_accounts.get_realm_config(r.CURRENT_REALM).get("domain") or "qoder.com.cn",
        )
    )
    if qoder_accounts.vpc_configured():
        _cn = qoder_accounts.get_realm_config("cn")
        r.log(
            "vpc        : %s (openapi=%s gateway=%s)"
            % (qoder_accounts.vpc_instance(), _cn["openapi"], _cn["gateway"]),
            tag="realm",
        )
        if r.CURRENT_REALM != "cn":
            r.log(
                "VPC endpoint is CN-only, but the current realm is %s - "
                "switch to CN in the dashboard or set QD_PROXY_DEFAULT_REALM=cn"
                % r.CURRENT_REALM,
                level="WARN",
                tag="realm",
            )
    r.log("catalog    : %s" % (r.BASEPROMPT_PATH if r.BASEPROMPT else "baseprompt.json MISSING"))

    if args.host == "0.0.0.0":
        ips = local_ip_addresses() or ["<this-pc-ip>"]
        print()
        print("  " + "=" * 62)
        print("  LAN MODE - reachable from other devices")
        print()
        for ip in ips:
            print("    API       : http://%s:%s/v1" % (ip, args.port))
            print("    Dashboard : http://%s:%s/" % (ip, args.port))
        print()
        print("    Clients: use the API address and a configured API key.")
        print("    Manage keys in the authenticated panel. If auto-generated,")
        print("    the launcher key is stored in the server's accounts/settings.json.")
        print()
        if IS_WINDOWS:
            print("    If nothing can connect, allow python through the")
            print("    firewall: run %s once as administrator." % FIREWALL_SCRIPT)
        else:
            print("    If nothing can connect, open the port in the firewall")
            print("    once:  sudo ./%s %d" % (FIREWALL_SCRIPT, args.port))
        print("  " + "=" * 62)
        print()
        sys.stdout.flush()

    if not r.POOL.accounts:
        print()
        print("  " + "=" * 62)
        print("  NO ACCOUNTS YET")
        print()
        print("  Open the dashboard and click [+ 添加账号 (OAuth)]:")
        print("      http://127.0.0.1:%d/" % args.port)
        print()
        print("  The browser flow adds the account automatically.")
        print("  This window must stay open.")
        print("  " + "=" * 62)
        print()
        sys.stdout.flush()

    server = None
    for _attempt in range(3):
        try:
            server = _ExclusiveHTTPServer((args.host, args.port), r.Handler)
            break
        except OSError as exc:
            _kind2 = classify_existing_instance(_probe_health(1.0))
            if _kind2 == "healthy":
                print()
                print("  [已有一个反代在 %d 端口运行，无需重复启动]" % args.port)
                print("  看板: http://127.0.0.1:%d/" % args.port)
                print()
                return
            if _attempt < 2:
                print(
                    "  [WARN] bind %s:%d 失败（%s）——端口可能仍在释放，重试 %d/3 ..."
                    % (args.host, args.port, exc, _attempt + 1)
                )
                sys.stdout.flush()
                time.sleep(1.5)
                continue
            print()
            print("  [ERROR] failed to listen on %s:%d - %s" % (args.host, args.port, exc))
            print("          the port is reserved or held by another program")
            print("          (possibly a qd-proxy instance that is still shutting down);")
            print("          qd-proxy did NOT start.")
            print()
            print("  Fix: wait a second and retry, stop the program holding the")
            print("       port, or pick another port:")
            for cmd in port_owner_hint(args.port):
                print("          %s" % cmd)
            print("          %s %d" % (START_SCRIPT, args.port + 1))
            print()
            raise SystemExit(1)
    r.log(
        "listening  : http://%s:%d/v1  (api key: %s)"
        % (args.host, args.port, "on" if r.auth_required() else "off")
    )
    r.log("dashboard  : http://%s:%d/" % (args.host, args.port))
    r._ACTIVE_SERVER = server
    _drop_pid = _register_pid_file(args.pid_file, r) if args.pid_file else None
    r._ACTIVE_DROP_PID = _drop_pid

    def _warm_models():
        for _realm in ("cn", "intl"):
            try:
                r.fetch_models(realm=_realm)
            except Exception:
                pass
        try:
            if r.POOL is not None:
                r.POOL.apply_quota_limits(free_models=r.free_model_names(r.CURRENT_REALM))
        except Exception:
            pass
        try:
            _skew = r._measure_clock_skew()
            if _skew is not None and abs(_skew) > 120:
                r.log(
                    "clock skew %ss detected: COSY signatures are time-based and will "
                    "fail with 401 - fix container time sync (issue #64)" % _skew,
                    level="WARN",
                    tag="realm",
                )
        except Exception:
            pass

    threading.Thread(target=_warm_models, name="qd-models-warm", daemon=True).start()
    if qoder_keepalive.enabled():
        qoder_keepalive.configure(r._keepalive_send)
        qoder_keepalive.start_loop()
        r.log(
            "cache keepalive on: interval=%ss max_age=%ss max_convs=%s"
            % (
                qoder_keepalive.interval(),
                qoder_keepalive.max_age(),
                qoder_keepalive.max_convs(),
            ),
            tag="keepalive",
        )

    def _console_close_cleanup():
        r._before_forced_exit()

    _ctrl_handler = install_console_close_handler(on_close=_console_close_cleanup)  # noqa: F841
    serve_http_server(server, r)
