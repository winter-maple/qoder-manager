"""WebUI auth, upstreams, API keys, settings, pricing, webhooks, routing, changelog & system update routes.

Extracted from ``qoder_wb_compat.py`` as part of the domain-module split.
Zero external dependencies (Python standard library only).
"""
import json
import math
import os
import re
import secrets
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request


def _wb():
    """Return the facade ``qoder_wb_compat`` module lazily (avoids circular imports)."""
    mod = sys.modules.get("qoder_wb_compat")
    if mod is None:
        import qoder_wb_compat as mod
    return mod


_WEBHOOK_TEST_RATE_LOCK = threading.Lock()
_WEBHOOK_TEST_RATE_HITS = {}
_WEBHOOK_TEST_MAX_PER_MIN = 8

_UPDATE_CACHE_LOCK = threading.Lock()
_UPDATE_CACHE = {"at": 0.0, "data": None}

_UPDATE_JOB_LOCK = threading.Lock()
_UPDATE_JOB = {
    "running": False,
    "ok": None,
    "step": "",
    "mode": "",
    "from_version": "",
    "to_version": "",
    "logs": [],
    "started_at": None,
    "finished_at": None,
    "duration": None,
    "pid": None,
    "error": "",
    "restarting": False,
    "rolled_back": False,
    "touched": False,
}


# ---------------------------------------------------------------------------
# API Keys Mapping Helpers
# ---------------------------------------------------------------------------

def _key_reset_map(entries):
    """Build {raw_key_id: usage_reset_at_epoch} for per-key non-destructive usage reset."""
    out = {}
    for e in entries or ():
        kid = str(e.get("id") or "")
        raw = e.get("usage_reset_at")
        if kid and raw is not None and not isinstance(raw, bool):
            try:
                ts = float(raw)
                if math.isfinite(ts) and ts > 0:
                    out[kid] = ts
            except (TypeError, ValueError):
                pass
    return out


def _key_usage_map(rows, reset_map=None):
    wb = _wb()
    today = wb._local_day(time.time())
    resets = reset_map or {}
    out = {}
    for r in rows:
        if r["error"]:
            continue
        kid = r["key_id_raw"]
        if not kid:
            continue
        reset_at = resets.get(kid)
        if reset_at and r["ts"] <= reset_at:
            continue
        slot = out.setdefault(kid, {"tokens": 0, "daily_tokens": 0, "credit": 0.0, "last": None})
        tok = r["total_tokens"]
        slot["tokens"] += tok
        if r["day"] == today:
            slot["daily_tokens"] += tok
        if r["credit"]:
            slot["credit"] += r["credit"]
        if slot["last"] is None or r["ts"] > slot["last"]:
            slot["last"] = r["ts"]
    return out


def _sanitize_key_models(raw_models):
    """Strip WorkBuddy-style realm prefixes (global:/intl:/cn:) from Qoder key model patterns."""
    if raw_models is None:
        return []
    if isinstance(raw_models, str):
        items = re.split(r"[,;\r\n]+", raw_models)
    elif isinstance(raw_models, (list, tuple, set)):
        items = raw_models
    else:
        return []
    out = []
    seen = set()
    for item in items:
        s = str(item or "").strip()
        if not s:
            continue
        low = s.lower()
        for pfx in ("global:", "intl:", "cn:"):
            if low.startswith(pfx):
                s = s[len(pfx):].strip()
                low = s.lower()
                break
        if s and low not in seen:
            seen.add(low)
            out.append(s)
    return out


def _known_key_model_names(px, ui_realm=""):
    """Collect all accepted model IDs / display names / aliases for key whitelist check."""
    wb = _wb()
    qr = wb.to_qoder_realm(ui_realm) if ui_realm else ""
    realms = [qr] if qr else ["cn", "intl"]
    known = set()
    for r in realms:
        try:
            entries = px.fetch_models(realm=r) or []
        except Exception:
            entries = []
        for raw_mid, raw_meta in entries:
            if raw_mid:
                known.add(str(raw_mid).strip().lower())
            if isinstance(raw_meta, dict):
                for fk in ("key", "id", "name", "display_name"):
                    v = raw_meta.get(fk)
                    if v:
                        known.add(str(v).strip().lower())
            try:
                e = px.model_entry(raw_mid, raw_meta, realm=r)
                if isinstance(e, dict):
                    for fk in ("id", "name", "upstream_key"):
                        v = e.get(fk)
                        if v:
                            known.add(str(v).strip().lower())
                    for al in (e.get("aliases") or []):
                        if al:
                            known.add(str(al).strip().lower())
            except Exception:
                pass
    return known


def _mask_key_prefix(raw_key):
    """Mask an API key for list responses without ever exposing the full secret."""
    if not raw_key:
        return ""
    if len(raw_key) >= 16:
        return raw_key[:8] + "..." + raw_key[-4:]
    if len(raw_key) > 6:
        return raw_key[:2] + "..." + raw_key[-2:]
    return "*" * len(raw_key)


def _map_key_entry(entry, usage_map, include_plain=False):
    wb = _wb()
    raw_id = str(entry.get("id") or "")
    raw_key = str(entry.get("key") or "")
    prefix = _mask_key_prefix(raw_key)
    u = usage_map.get(raw_id) or {}
    created = wb._parse_epoch(entry.get("created_at")) or time.time()
    realm_raw = str(entry.get("realm") or "").strip().lower()
    ui_realm = "global" if realm_raw == "intl" else ("cn" if realm_raw == "cn" else "")
    obj = {
        "id": wb.key_int_id(raw_id),
        "raw_id": raw_id,
        "name": str(entry.get("name") or raw_id or "Unnamed"),
        "prefix": prefix,
        "enabled": entry.get("enabled", True) is not False,
        "expires_at": None,
        "max_ips": 0,
        "ip_allowlist": [],
        "models": list(entry.get("models") or []),
        "realm": ui_realm,
        "quota": None,
        "used_tokens": u.get("tokens", 0),
        "quota_credit": 0,
        "used_credit": round(u.get("credit", 0.0), 4),
        "daily_quota": 0,
        "daily_used_tokens": u.get("daily_tokens", 0),
        "upstream_id": None,
        "packet_id": None,
        "created_at": created,
        "last_used_at": u.get("last"),
        "note": str(entry.get("note") or ""),
    }
    if include_plain:
        obj["key"] = raw_key
    return obj


def _find_key_entry(px, id_str):
    wb = _wb()
    entries = px.qoder_settings.api_keys(px.ACCOUNTS_DIR)
    for idx, e in enumerate(entries):
        if str(e.get("id") or "") == id_str or str(wb.key_int_id(e.get("id") or "")) == id_str:
            return entries, idx, e
    return entries, -1, None


# ---------------------------------------------------------------------------
# Changelog Parser & Pricing Info Mapping
# ---------------------------------------------------------------------------

def _parse_changelog(px):
    path = os.path.join(os.path.dirname(os.path.abspath(px.__file__)), "CHANGELOG.md")
    if not os.path.isfile(path):
        return {"available": False, "error": "CHANGELOG.md not found", "versions": [], "current": px.VERSION}
    versions = []
    cur_ver = None
    cur_sec = None
    total_versions = 0
    max_versions = 30
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                s = line.rstrip("\r\n")
                m_ver = re.match(r"^##\s+\[?([^\]\s]+)\]?\s*(?:[-—]\s*(.*))?$", s)
                if m_ver:
                    raw_ver = m_ver.group(1).strip()
                    is_unreleased = raw_ver.lower() in ("unreleased", "未发布")
                    if not is_unreleased and not re.match(r"^[vV]?\d+\.\d+(?:\.\d+)*$", raw_ver):
                        cur_ver = None
                        cur_sec = None
                        continue
                    total_versions += 1
                    if len(versions) >= max_versions:
                        cur_ver = None
                        cur_sec = None
                        continue
                    ver = raw_ver if is_unreleased else raw_ver.lstrip("vV")
                    date = (m_ver.group(2) or "").strip()
                    cur_ver = {
                        "version": ver,
                        "date": date,
                        "unreleased": is_unreleased,
                        "sections": [],
                    }
                    versions.append(cur_ver)
                    cur_sec = None
                    continue
                if not cur_ver:
                    continue
                m_sec = re.match(r"^###\s+(.+)$", s)
                if m_sec:
                    cur_sec = {"title": m_sec.group(1).strip(), "items": []}
                    cur_ver["sections"].append(cur_sec)
                    continue
                m_item = re.match(r"^(\s*)[-*]\s+(.+)$", s)
                if m_item:
                    if cur_sec is None:
                        cur_sec = {"title": "变更", "items": []}
                        cur_ver["sections"].append(cur_sec)
                    level = 1 if len(m_item.group(1)) >= 2 else 0
                    cur_sec["items"].append({"level": level, "text": m_item.group(2).strip()})
    except OSError as exc:
        return {"available": False, "error": str(exc), "versions": [], "current": px.VERSION}
    return {
        "available": True,
        "path": path,
        "total": total_versions,
        "versions": versions,
        "truncated": total_versions > len(versions),
        "current": px.VERSION,
    }


def _build_pricing_info(px):
    table = px.qoder_pricing.table(px.USAGE_DIR)
    overrides = px.qoder_pricing.load_overrides(px.USAGE_DIR)
    raw_override = None
    ov_path = os.path.join(px.USAGE_DIR or "", "pricing-overrides.json")
    if os.path.isfile(ov_path):
        try:
            with open(ov_path, encoding="utf-8") as fh:
                loaded = json.load(fh)
            if isinstance(loaded, dict) and loaded:
                raw_override = loaded
        except Exception:
            raw_override = None
    if raw_override is None and overrides:
        raw_override = {
            k: {"in": v[0], "cached": v[1], "out": v[2]}
            for k, v in overrides.items()
        }

    display_map = {}
    try:
        display_map.update(px.qoder_catalog.display_names("cn") or {})
        display_map.update(px.qoder_catalog.display_names("intl") or {})
    except Exception:
        pass

    models = {}
    for k, rates in table.items():
        src = "builtin"
        if isinstance(rates, dict):
            p_in = rates.get("in", 0)
            p_ca = rates.get("cached", p_in)
            p_out = rates.get("out", 0)
            src = str(rates.get("source") or "builtin")
        elif isinstance(rates, (list, tuple)) and len(rates) == 3:
            p_in, p_ca, p_out = rates
        else:
            continue
        disp = str(display_map.get(k) or "").strip()
        models[k] = {
            "label": disp if (disp and disp.lower() != k.lower()) else "",
            "source": src,
            "cache_miss": {"peak": p_in, "off_peak": p_in},
            "cache_hit": {"peak": p_ca, "off_peak": p_ca},
            "output": {"peak": p_out, "off_peak": p_out},
        }
    return {
        "currency": "USD",
        "money_unit": "USD / 1M tokens",
        "versions": [{
            "effective_from": "builtin" if not overrides else "override",
            "verified_at": None,
            "source": "https://openrouter.ai/models",
            "source_note": "参考 OpenRouter 公布价（qoder_pricing.py），仅作等值估算参考，与 Qoder 官方积分消耗不是同一口径",
            "models": models,
            "peak_windows": [],
            "peak_days": [],
            "holiday_years": [],
            "overridden": bool(overrides),
            "age_days": None,
        }],
        "active": None,
        "is_peak_now": False,
        "override": raw_override,
        "has_override": bool(overrides),
        "missing_holiday_years": [],
        "stale_after_days": 365,
        "aliases": dict(getattr(px.qoder_pricing, "ALIASES", {})),
        "priced_models": sorted(models.keys()),
    }


# ---------------------------------------------------------------------------
# System Self-Update Helpers
# ---------------------------------------------------------------------------

def _update_status_file(px):
    log_dir = getattr(px, "LOG_DIR", "") or os.path.join(getattr(px, "APP_ROOT", ""), "logs")
    return os.path.join(log_dir, "update-status.json")


def _update_detect_mode(px):
    fn = getattr(px.qoder_updater, "detect_install_mode", None)
    if callable(fn):
        return fn(getattr(px, "APP_ROOT", ""))
    return "docker" if px.qoder_updater._in_container() else "source"


def _update_blocked_reasons(px, handler, info=None):
    wb = _wb()
    reasons = []
    mode = _update_detect_mode(px)
    if getattr(px, "UPDATE_DISABLED", False):
        reasons.append("disabled")
    if mode == "docker":
        reasons.append("container")
    allow_remote_fn = getattr(px, "_update_allow_remote", None)
    allow_remote = bool(allow_remote_fn()) if callable(allow_remote_fn) else False
    if not allow_remote and not wb._is_direct_loopback(handler):
        reasons.append("remote")
    if isinstance(info, dict):
        if info.get("error"):
            reasons.append("lookup_failed")
        elif not info.get("has_update"):
            reasons.append("up_to_date")
        elif mode == "windows_installer" and not info.get("installer_ready", True):
            reasons.append("installer_missing")
    return (len(reasons) == 0, reasons, mode)


def _format_update_logs(raw_logs):
    out = []
    for item in (raw_logs or [])[-80:]:
        if isinstance(item, dict):
            msg = str(item.get("text") or item.get("msg") or "").strip()
            if not msg:
                continue
            out.append({
                "ts": item.get("ts") or item.get("at") or int(time.time()),
                "level": str(item.get("level") or "info"),
                "text": msg[:400],
            })
        else:
            msg = str(item or "").strip()
            if msg:
                out.append({"ts": int(time.time()), "level": "info", "text": msg[:400]})
    return out


def _sync_installer_exit(px):
    """Reconcile in-memory _UPDATE_JOB when an async Windows installer exits or times out."""
    status_file = _update_status_file(px)
    with _UPDATE_JOB_LOCK:
        if not (_UPDATE_JOB["touched"] and _UPDATE_JOB["running"]
                and _UPDATE_JOB["mode"] == "windows_installer"
                and _UPDATE_JOB["step"] == "launching_installer"):
            return
        started_at = _UPDATE_JOB.get("started_at")
    read_fn = getattr(px.qoder_updater, "read_persisted_status", None)
    persisted = read_fn(status_file) if callable(read_fn) else None
    if isinstance(persisted, dict) and persisted.get("running") is False:
        with _UPDATE_JOB_LOCK:
            if _UPDATE_JOB["running"] and _UPDATE_JOB["step"] == "launching_installer":
                _UPDATE_JOB["running"] = False
                _UPDATE_JOB["restarting"] = False
                _UPDATE_JOB["ok"] = bool(persisted.get("ok"))
                _UPDATE_JOB["step"] = str(persisted.get("step") or ("done" if persisted.get("ok") else "failed"))
                _UPDATE_JOB["error"] = str(persisted.get("error") or "")[:300]
                _UPDATE_JOB["rolled_back"] = bool(persisted.get("rolled_back"))
                fin = persisted.get("finished_at") or int(time.time())
                _UPDATE_JOB["finished_at"] = fin
                if isinstance(started_at, (int, float)):
                    _UPDATE_JOB["duration"] = max(0, int(fin - started_at))
                if persisted.get("logs"):
                    _UPDATE_JOB["logs"] = _format_update_logs(persisted.get("logs"))
        return
    proc_fn = getattr(px.qoder_updater, "installer_proc", None)
    proc = proc_fn() if callable(proc_fn) else getattr(px.qoder_updater, "_STATE", {}).get("installer_proc")
    rc = None
    if proc is not None and callable(getattr(proc, "poll", None)):
        try:
            rc = proc.poll()
        except Exception:
            rc = None
    timed_out = isinstance(started_at, (int, float)) and (time.time() - float(started_at)) > 300
    if rc is not None or timed_out:
        with _UPDATE_JOB_LOCK:
            if _UPDATE_JOB["running"] and _UPDATE_JOB["step"] == "launching_installer":
                _UPDATE_JOB["running"] = False
                _UPDATE_JOB["restarting"] = False
                fin = int(time.time())
                _UPDATE_JOB["finished_at"] = fin
                if isinstance(started_at, (int, float)):
                    _UPDATE_JOB["duration"] = max(0, int(fin - started_at))
                if rc == 0:
                    _UPDATE_JOB["ok"] = True
                    _UPDATE_JOB["step"] = "done"
                else:
                    _UPDATE_JOB["ok"] = False
                    _UPDATE_JOB["step"] = "failed"
                    _UPDATE_JOB["error"] = (
                        "installer status timed out" if timed_out
                        else ("installer exited with code %s before restarting gateway" % rc)
                    )
                    _UPDATE_JOB["logs"].append({"ts": fin, "level": "error", "text": _UPDATE_JOB["error"]})


def _build_update_status_payload(px):
    _sync_installer_exit(px)
    mode = _update_detect_mode(px)
    in_container = bool(mode == "docker" or px.env_report().get("container"))
    status_file = _update_status_file(px)

    with _UPDATE_JOB_LOCK:
        job = dict(_UPDATE_JOB)
        job["logs"] = list(_UPDATE_JOB["logs"])

    persisted = None
    if not job["touched"]:
        read_fn = getattr(px.qoder_updater, "read_persisted_status", None)
        if callable(read_fn):
            persisted = read_fn(status_file)

    if isinstance(persisted, dict):
        running = bool(persisted.get("running"))
        ok = persisted.get("ok")
        step = str(persisted.get("step") or "")
        err = str(persisted.get("error") or "")
        to_ver = str(persisted.get("to") or persisted.get("version") or "").lstrip("vV")
        from_ver = str(persisted.get("from") or "").lstrip("vV")
        started_at = persisted.get("started_at")
        finished_at = persisted.get("finished_at")
        rolled_back = bool(persisted.get("rolled_back"))
        restarting = bool(persisted.get("restarting"))
        raw_logs = persisted.get("logs") or []

        cur_t = px.qoder_updater._version_tuple(px.VERSION)
        to_t = px.qoder_updater._version_tuple(to_ver) if to_ver else (0,)
        if running and to_ver and cur_t >= to_t:
            running = False
            ok = True
            step = "done"
            restarting = False
            finished_at = finished_at or int(time.time())
        elif running and isinstance(started_at, (int, float)) and (time.time() - float(started_at)) > 300:
            running = False
            ok = False
            step = "failed"
            restarting = False
            err = err or "installer status timed out"

        logs = _format_update_logs(raw_logs)
        duration = None
        if isinstance(started_at, (int, float)) and isinstance(finished_at, (int, float)):
            duration = max(0, int(finished_at - started_at))
        return {
            "available": not in_container and not getattr(px, "UPDATE_DISABLED", False),
            "in_container": in_container,
            "install_mode": str(persisted.get("mode") or mode),
            "can_update_upstream": False,
            "running": running,
            "ok": ok,
            "step": step,
            "logs": logs,
            "log_tail": "\n".join(x["text"] for x in logs[-20:]),
            "version": px.VERSION,
            "from_version": from_ver,
            "to_version": to_ver,
            "updater_found": True,
            "upstream_dir": px.ACCOUNTS_DIR,
            "started_at": started_at,
            "finished_at": finished_at,
            "duration": duration,
            "pid": persisted.get("pid"),
            "restarting": restarting,
            "rolled_back": rolled_back,
            "error": err,
        }

    logs = _format_update_logs(job["logs"])
    return {
        "available": not in_container and not getattr(px, "UPDATE_DISABLED", False),
        "in_container": in_container,
        "install_mode": job["mode"] or mode,
        "can_update_upstream": False,
        "running": bool(job["running"]),
        "ok": job["ok"],
        "step": str(job["step"] or ""),
        "logs": logs,
        "log_tail": "\n".join(x["text"] for x in logs[-20:]),
        "version": px.VERSION,
        "from_version": str(job["from_version"] or ""),
        "to_version": str(job["to_version"] or ""),
        "updater_found": True,
        "upstream_dir": px.ACCOUNTS_DIR,
        "started_at": job["started_at"],
        "finished_at": job["finished_at"],
        "duration": job["duration"],
        "pid": job["pid"],
        "restarting": bool(job["restarting"]),
        "rolled_back": bool(job["rolled_back"]),
        "error": str(job["error"] or ""),
    }


def _append_update_log(step, msg, level="info"):
    with _UPDATE_JOB_LOCK:
        if step:
            _UPDATE_JOB["step"] = step
        if msg:
            _UPDATE_JOB["logs"].append({"ts": int(time.time()), "level": level, "text": str(msg)[:400]})
            if len(_UPDATE_JOB["logs"]) > 100:
                _UPDATE_JOB["logs"] = _UPDATE_JOB["logs"][-100:]


def _run_system_update_job(px, install_mode, target_tag=None):
    status_file = _update_status_file(px)

    def _progress(msg):
        low = str(msg or "").lower()
        step = ""
        if "download" in low:
            step = "downloading"
        elif "sha256" in low or "verify" in low:
            step = "verifying"
        elif "extract" in low or "backup" in low or "replac" in low:
            step = "applying"
        elif "launch" in low:
            step = "launching_installer"
        elif "roll" in low:
            step = "rolling_back"
        elif "check" in low:
            step = "checking"
        _append_update_log(step, msg)

    started = time.time()
    try:
        if install_mode == "windows_installer":
            with px._UPDATE_LOCK:
                res = px.qoder_updater.apply_windows_installer_update(
                    px.APP_ROOT,
                    tag=target_tag,
                    progress=_progress,
                    status_file=status_file,
                    register_uninstall=True,
                )
            proc = res.get("_proc")
            ok = bool(res.get("ok"))
            noop = bool(res.get("noop"))
            restarting = bool(ok and not noop and res.get("restarting"))
            logs_tail = []
            with _UPDATE_JOB_LOCK:
                _UPDATE_JOB["from_version"] = str(res.get("from") or px.VERSION)
                _UPDATE_JOB["to_version"] = str(res.get("to") or "")
                _UPDATE_JOB["pid"] = res.get("pid")
                _UPDATE_JOB["restarting"] = restarting
                if ok and noop:
                    _UPDATE_JOB["running"] = False
                    _UPDATE_JOB["ok"] = True
                    _UPDATE_JOB["step"] = "done"
                    _UPDATE_JOB["finished_at"] = int(time.time())
                    _UPDATE_JOB["duration"] = max(0, int(time.time() - started))
                    _UPDATE_JOB["logs"].append({"ts": int(time.time()), "level": "info", "text": "Already up to date"})
                elif ok:
                    _UPDATE_JOB["running"] = True
                    _UPDATE_JOB["ok"] = None
                    _UPDATE_JOB["step"] = "launching_installer"
                    _UPDATE_JOB["logs"].append({
                        "ts": int(time.time()),
                        "level": "info",
                        "text": "Installer launched; desktop app and gateway are restarting",
                    })
                else:
                    _UPDATE_JOB["running"] = False
                    _UPDATE_JOB["ok"] = False
                    _UPDATE_JOB["step"] = "failed"
                    _UPDATE_JOB["error"] = str(res.get("error") or "update failed")[:300]
                    _UPDATE_JOB["finished_at"] = int(time.time())
                    _UPDATE_JOB["duration"] = max(0, int(time.time() - started))
                    _UPDATE_JOB["logs"].append({"ts": int(time.time()), "level": "error", "text": _UPDATE_JOB["error"]})
                logs_tail = [x.get("text") or x.get("msg") or "" for x in _UPDATE_JOB["logs"][-40:]]
            if not ok:
                px.qoder_updater.write_persisted_status(status_file, {
                    "ok": False, "running": False, "step": "failed", "mode": install_mode,
                    "from": px.VERSION, "to": str(res.get("to") or ""),
                    "started_at": int(started), "finished_at": int(time.time()),
                    "error": str(res.get("error") or "update failed")[:300],
                    "rolled_back": bool(res.get("rolled_back")),
                    "logs": logs_tail,
                })
            elif restarting and proc is not None:
                def _watch_installer():
                    for _ in range(15):
                        time.sleep(0.1)
                        if proc.poll() is not None:
                            _sync_installer_exit(px)
                            return
                    sched_fn = getattr(px, "schedule_shutdown", None)
                    if callable(sched_fn) and getattr(px, "_ACTIVE_SERVER", None) is not None:
                        try:
                            sched_fn(delay=0.2)
                        except Exception:
                            pass
                threading.Thread(target=_watch_installer, name="qd-installer-watch", daemon=True).start()
            return

        with px._UPDATE_LOCK:
            res = px.qoder_updater.apply_update(px.APP_ROOT, tag=target_tag, progress=_progress)
        ok = bool(res.get("ok"))
        noop = bool(res.get("noop"))
        restarted = False
        if ok and not noop:
            _append_update_log("restarting", "Scheduling gateway restart")
            with _UPDATE_JOB_LOCK:
                restart_logs = [x.get("text") or x.get("msg") or "" for x in _UPDATE_JOB["logs"][-40:]]
            px.qoder_updater.write_persisted_status(status_file, {
                "ok": None, "running": True, "step": "restarting", "mode": install_mode,
                "from": str(res.get("from") or px.VERSION),
                "to": str(res.get("to") or ""),
                "version": str(res.get("to") or ""),
                "started_at": int(started), "restarting": True, "error": "",
                "logs": restart_logs,
            })
            _on_exit = getattr(px, "_before_forced_exit", None)
            try:
                restarted = bool(px.qoder_updater.schedule_restart(
                    px._LAUNCH_ARGV, delay=1.5, on_exit=_on_exit))
            except TypeError:
                restarted = bool(px.qoder_updater.schedule_restart(px._LAUNCH_ARGV, delay=1.5))

        logs_tail = []
        with _UPDATE_JOB_LOCK:
            _UPDATE_JOB["from_version"] = str(res.get("from") or px.VERSION)
            _UPDATE_JOB["to_version"] = str(res.get("to") or "")
            _UPDATE_JOB["restarting"] = restarted
            _UPDATE_JOB["rolled_back"] = bool(res.get("rolled_back"))
            if ok and noop:
                _UPDATE_JOB["running"] = False
                _UPDATE_JOB["ok"] = True
                _UPDATE_JOB["step"] = "done"
                _UPDATE_JOB["finished_at"] = int(time.time())
                _UPDATE_JOB["duration"] = max(0, int(time.time() - started))
            elif ok:
                _UPDATE_JOB["running"] = restarted
                _UPDATE_JOB["ok"] = None if restarted else True
                _UPDATE_JOB["step"] = "restarting" if restarted else "done"
                if not restarted:
                    _UPDATE_JOB["finished_at"] = int(time.time())
                    _UPDATE_JOB["duration"] = max(0, int(time.time() - started))
            else:
                _UPDATE_JOB["running"] = False
                _UPDATE_JOB["ok"] = False
                _UPDATE_JOB["step"] = "failed"
                _UPDATE_JOB["error"] = str(res.get("error") or "update failed")[:300]
                _UPDATE_JOB["finished_at"] = int(time.time())
                _UPDATE_JOB["duration"] = max(0, int(time.time() - started))
                _UPDATE_JOB["logs"].append({"ts": int(time.time()), "level": "error", "text": _UPDATE_JOB["error"]})
            logs_tail = [x.get("text") or x.get("msg") or "" for x in _UPDATE_JOB["logs"][-40:]]
        if not ok:
            px.qoder_updater.write_persisted_status(status_file, {
                "ok": False, "running": False, "step": "failed", "mode": install_mode,
                "from": px.VERSION, "to": str(res.get("to") or ""),
                "started_at": int(started), "finished_at": int(time.time()),
                "error": str(res.get("error") or "update failed")[:300],
                "rolled_back": bool(res.get("rolled_back")),
                "logs": logs_tail,
            })
    except Exception as exc:
        err = str(exc)[:300]
        with _UPDATE_JOB_LOCK:
            _UPDATE_JOB["running"] = False
            _UPDATE_JOB["ok"] = False
            _UPDATE_JOB["step"] = "failed"
            _UPDATE_JOB["error"] = err
            _UPDATE_JOB["finished_at"] = int(time.time())
            _UPDATE_JOB["duration"] = max(0, int(time.time() - started))
            _UPDATE_JOB["logs"].append({"ts": int(time.time()), "level": "error", "text": err})
            err_logs = [x.get("text") or x.get("msg") or "" for x in _UPDATE_JOB["logs"][-40:]]
        try:
            px.qoder_updater.write_persisted_status(status_file, {
                "ok": False, "running": False, "step": "failed", "mode": install_mode,
                "from": px.VERSION, "to": "",
                "started_at": int(started), "finished_at": int(time.time()),
                "error": err, "rolled_back": False,
                "logs": err_logs,
            })
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Route Handlers: Public & Authenticated Auth / Session
# ---------------------------------------------------------------------------

def _route_me(wb, px, handler, method, path, query):
    if not handler._panel_ok():
        wb._detail_error(handler, 401, "未登录或会话已过期")
        return True
    handler._json(200, {"username": "admin", "role": "admin"},
                  extra_headers={"Cache-Control": "no-store"})
    return True


def _route_login(wb, px, handler, method, path, query):
    if px.qoder_settings.panel_password_is_default(px.ACCOUNTS_DIR):
        wb._detail_error(
            handler, 403,
            "面板未设置密码：请先在终端运行 python qoder_proxy.py --set-panel-password",
            close_connection=True,
        )
        return True
    try:
        body = wb._read_json_body(handler) or {}
    except wb.BadRequestBody as exc:
        wb._detail_error(handler, exc.status, "JSON 格式错误: %s" % exc, close_connection=exc.close_connection)
        return True
    except Exception as exc:
        wb._detail_error(handler, 400, "JSON 格式错误: %s" % exc)
        return True

    client_ip = handler.client_address[0]
    now = time.time()
    reserve = getattr(px, "_reserve_login_slot", None)
    finish = getattr(px, "_finish_login_slot", None)
    if callable(reserve) and callable(finish):
        allowed, wait_sec = reserve(client_ip, now)
        if not allowed:
            wb._detail_error(handler, 429, "登录尝试过多，请等待 %d 秒" % max(1, wait_sec))
            return True
        binding = ""
        completed = False
        try:
            binding = px.qoder_settings.verified_panel_password_binding(
                px.ACCOUNTS_DIR, body.get("password"))
            completed = True
        finally:
            finish(client_ip, bool(binding), now, record_failure=completed)
        if not binding:
            time.sleep(0.5)
            wb._detail_error(handler, 401, "面板密码不正确")
            return True
    else:
        with px._login_lock:
            px._prune_login_attempts(now)
            attempts = [t for t in px._login_attempts.get(client_ip, []) if now - t < 60]
            px._login_attempts[client_ip] = attempts
            if len(attempts) >= 5:
                wait_sec = max(1, int(60 - (now - attempts[0])))
                wb._detail_error(handler, 429, "登录尝试过多，请等待 %d 秒" % wait_sec)
                return True
        binding = px.qoder_settings.verified_panel_password_binding(
            px.ACCOUNTS_DIR, body.get("password"))
        if not binding:
            with px._login_lock:
                px._login_attempts.setdefault(client_ip, []).append(now)
            time.sleep(0.5)
            wb._detail_error(handler, 401, "面板密码不正确")
            return True
        with px._login_lock:
            px._login_attempts.pop(client_ip, None)

    token = px.PANEL.create(binding)
    sec_cookie = wb._is_cookie_secure(px)
    handler._json(
        200,
        {"ok": True, "username": str(body.get("username") or "admin").strip() or "admin", "role": "admin"},
        extra_headers={
            "Cache-Control": "no-store",
            "Set-Cookie": wb._cookie_header(token, secure=sec_cookie),
        },
    )
    return True


def _route_logout(wb, px, handler, method, path, query):
    tok = handler._panel_token()
    if tok and getattr(px, "PANEL", None) is not None:
        try:
            revoked = px.PANEL.revoke(tok)
        except OSError as exc:
            wb._detail_error(handler, 500, "退出会话落盘失败: %s" % exc)
            return True
        if revoked is False:
            wb._detail_error(handler, 401, "panel password required")
            return True
    sec_cookie = wb._is_cookie_secure(px)
    handler._json(
        200, {"ok": True},
        extra_headers={
            "Cache-Control": "no-store",
            "Set-Cookie": wb._cookie_header("", secure=sec_cookie),
        },
    )
    return True


def _route_sessions_revoke(wb, px, handler, method, path, query):
    if px.PANEL.revoke_all() is False:
        wb._detail_error(handler, 500, "吊销全部会话落盘失败，请稍后重试")
        return True
    sec_cookie = wb._is_cookie_secure(px)
    handler._json(
        200, {"ok": True, "relogin_required": True},
        extra_headers={
            "Cache-Control": "no-store",
            "Set-Cookie": wb._cookie_header("", secure=sec_cookie),
        },
    )
    return True


def _route_panel_password(wb, px, handler, method, path, query):
    try:
        body = wb._read_json_body(handler) or {}
    except Exception as exc:
        wb._detail_error(handler, 400, str(exc))
        return True
    client_ip = (getattr(handler, "client_address", None) or ("127.0.0.1", 0))[0]
    now = time.time()
    reserve = getattr(px, "_reserve_login_slot", None)
    finish = getattr(px, "_finish_login_slot", None)
    if callable(reserve) and callable(finish):
        allowed, wait_sec = reserve(client_ip, now)
        if not allowed:
            wb._detail_error(handler, 429, "密码尝试过多，请等待 %d 秒" % max(1, wait_sec))
            return True
        current = ""
        completed = False
        try:
            current = px.qoder_settings.verified_panel_password_binding(
                px.ACCOUNTS_DIR, body.get("current"))
            completed = True
        finally:
            finish(client_ip, bool(current), now, record_failure=completed)
        if not current:
            time.sleep(0.5)
            wb._detail_error(handler, 403, "当前密码不正确")
            return True
    elif hasattr(px, "_login_lock") and hasattr(px, "_login_attempts"):
        with px._login_lock:
            if hasattr(px, "_prune_login_attempts"):
                px._prune_login_attempts(now)
            attempts = [t for t in px._login_attempts.get(client_ip, []) if now - t < 60]
            px._login_attempts[client_ip] = attempts
            if len(attempts) >= 5:
                wait_sec = max(1, int(60 - (now - attempts[0])))
                wb._detail_error(handler, 429, "密码尝试过多，请等待 %d 秒" % wait_sec)
                return True
        current = px.qoder_settings.verified_panel_password_binding(
            px.ACCOUNTS_DIR, body.get("current"))
        if not current:
            with px._login_lock:
                px._login_attempts.setdefault(client_ip, []).append(now)
            time.sleep(0.5)
            wb._detail_error(handler, 403, "当前密码不正确")
            return True
        with px._login_lock:
            px._login_attempts.pop(client_ip, None)
    else:
        current = px.qoder_settings.verified_panel_password_binding(
            px.ACCOUNTS_DIR, body.get("current"))
        if not current:
            wb._detail_error(handler, 403, "当前密码不正确")
            return True
    try:
        binding = px.qoder_settings.set_panel_password(
            px.ACCOUNTS_DIR, body.get("new"), expected_binding=current)
    except ValueError as exc:
        wb._detail_error(handler, 400, str(exc))
        return True
    except OSError as exc:
        wb._detail_error(handler, 500, str(exc))
        return True
    token = px.PANEL.create(binding)
    sec_cookie = wb._is_cookie_secure(px)
    handler._json(
        200, {"ok": True},
        extra_headers={
            "Cache-Control": "no-store",
            "Set-Cookie": wb._cookie_header(token, secure=sec_cookie),
        },
    )
    return True


# ---------------------------------------------------------------------------
# Route Handlers: Upstreams & Status
# ---------------------------------------------------------------------------

def _route_upstreams_get(wb, px, handler, method, path, query):
    keys = px.configured_keys()
    handler._json(200, {
        "items": [{
            "id": None,
            "name": "qoder2api",
            "base_url": "http://127.0.0.1:%s" % getattr(px, "PORT", 8790),
            "has_key": bool(px.API_KEY or keys),
            "api_key_masked": (px.API_KEY[:4] + "******") if px.API_KEY else "",
            "note": "内置 Qoder 双区反代网关（CN / INTL）",
            "enabled": True,
            "is_default": True,
            "auth_dir": px.ACCOUNTS_DIR,
            "container": "",
            "bound_keys": len(keys),
        }]
    })
    return True


def _route_upstreams_post(wb, px, handler, method, path, query):
    wb._detail_error(handler, 400, "qoder2api 内置统一双区账号池，无需额外添加外部上游分组")
    return True


def _route_upstream_item(wb, px, handler, method, path, query, match):
    if path.endswith("/probe") and method == "POST":
        handler._json(200, {"ok": True, "message": "内置 qoder2api 网关在线"})
        return True
    if method in ("PATCH", "DELETE"):
        wb._detail_error(handler, 400, "默认内置上游分组不支持修改或删除")
        return True
    return False


def _route_upstream_status(wb, px, handler, method, path, query):
    cn_c = wb._pool_counts_for(px, "cn")
    gl_c = wb._pool_counts_for(px, "global")
    all_c = {k: cn_c[k] + gl_c[k] for k in cn_c}
    rows = wb._load_usage_rows(px)
    ustats = wb._account_usage_counts(rows)
    cmap = wb._account_checkin_today_map(px)
    accs = [wb._map_account(px, a, ustats, cmap) for a in wb._pool_accounts(px)]
    tg_mode, _eff_limit = wb._effective_per_account_limit(px)
    sticky = 0
    try:
        if px._PREFIX_SESSION_CACHE is not None and hasattr(px._PREFIX_SESSION_CACHE, "size"):
            sticky = int(px._PREFIX_SESSION_CACHE.size())
        elif px._PREFIX_SESSION_CACHE is not None and hasattr(px._PREFIX_SESSION_CACHE, "_entries"):
            sticky = len(px._PREFIX_SESSION_CACHE._entries)
    except Exception:
        pass
    handler._json(200, {
        "connected": True,
        "accounts": accs,
        "total": all_c["total"],
        "healthy": all_c["healthy"],
        "cooling": all_c["cooling"],
        "disabled": all_c["disabled"],
        "in_flight_full": all_c["in_flight_full"],
        "realm_totals": {"cn": cn_c, "global": gl_c},
        "redis_mode": "guard:%s" % tg_mode,
        "sticky_sessions": sticky,
    })
    return True


def _route_upstream_reload_state(wb, px, handler, method, path, query):
    handler._json(200, {
        "running": False, "pending": False, "last_at": int(px.STARTED_AT),
        "last_ok": True, "last_message": "", "restart_count": 0,
    })
    return True


def _route_upstream_logs(wb, px, handler, method, path, query):
    limit = max(1, min(2000, int((query.get("limit") or ["200"])[0] or 200)))
    data = px.get_logs(limit=limit)
    lines = ["[%s] [%s] [%s] %s" % (x["ts"], x["level"], x["tag"], x["msg"]) for x in data.get("logs") or []]
    handler._json(200, {"available": True, "lines": lines, "total": len(lines)})
    return True


def _route_restart(wb, px, handler, method, path, query):
    handler._json(200, {"ok": True, "message": "qoder2api 配置均已热生效，无需重启"})
    return True


# ---------------------------------------------------------------------------
# Route Handlers: API Keys
# ---------------------------------------------------------------------------

def _route_keys_get(wb, px, handler, method, path, query):
    rows = wb._load_usage_rows(px)
    configured = px.configured_keys()
    umap = _key_usage_map(rows, _key_reset_map(configured))
    keys = [_map_key_entry(e, umap) for e in configured]
    handler._json(200, keys)
    return True


def _route_keys_post(wb, px, handler, method, path, query):
    body = wb._read_json_body(handler) or {}
    custom = str(body.get("custom_token") or body.get("key") or "").strip()
    if custom and len(custom) < 4:
        wb._detail_error(handler, 400, "自定义密钥至少需要 4 个字符")
        return True
    raw_models = body.get("models")
    if raw_models is not None and not isinstance(raw_models, (list, tuple, str)):
        wb._detail_error(handler, 400, "models 必须为字符串列表")
        return True
    new_secret = custom if custom else ("qd-" + secrets.token_urlsafe(24))
    qr = wb.to_qoder_realm(body.get("realm")) or ""
    new_entry = {
        "id": "k_" + secrets.token_hex(4),
        "name": str(body.get("name") or "").strip() or "新建密钥",
        "key": new_secret,
        "realm": qr,
        "enabled": body.get("enabled", True) is not False,
        "created_at": time.strftime("%Y/%m/%d %H:%M"),
        "models": _sanitize_key_models(raw_models),
        "note": str(body.get("note") or "").strip()[:120],
    }

    class _DupKeyError(Exception):
        pass

    def _add_key(entries):
        if custom and any(str(e.get("key") or "") == custom for e in entries):
            raise _DupKeyError("该自定义密钥已存在，请更换其他值")
        out = list(entries)
        out.append(new_entry)
        return out, new_secret

    try:
        if hasattr(px.qoder_settings, "mutate_api_keys"):
            saved, _ = px.qoder_settings.mutate_api_keys(px.ACCOUNTS_DIR, _add_key)
        else:
            entries = px.qoder_settings.api_keys(px.ACCOUNTS_DIR)
            out, _ = _add_key(entries)
            saved = px.qoder_settings.set_api_keys(px.ACCOUNTS_DIR, out)
    except _DupKeyError as exc:
        wb._detail_error(handler, 409, str(exc))
        return True
    except OSError as exc:
        wb._detail_error(handler, 500, "保存密钥失败: %s" % exc)
        return True
    except Exception as exc:
        wb._detail_error(handler, 400, str(exc))
        return True
    created = next((e for e in saved if e["key"] == new_secret), new_entry)
    handler._json(200, _map_key_entry(created, {}, include_plain=True))
    return True


def _route_keys_check_models(wb, px, handler, method, path, query):
    body = wb._read_json_body(handler) or {}
    want = _sanitize_key_models(body.get("models") or [])
    known = _known_key_model_names(px, str(body.get("realm") or "").strip())
    unknown = [m for m in want if ("*" not in m and "?" not in m and m.lower() not in known)]
    handler._json(200, {
        "checked": bool(known),
        "available": True,
        "unknown": unknown,
        "known_count": len(known),
    })
    return True


def _route_keys_import_local_status(wb, px, handler, method, path, query):
    handler._json(200, {"enabled": False, "local_caller": wb._is_direct_loopback(handler), "clients": []})
    return True


def _route_key_item(wb, px, handler, method, path, query, match):
    kid = urllib.parse.unquote(match.group(1))
    action = match.group(2) or ""
    if not action and method == "PATCH":
        body = wb._read_json_body(handler) or {}
        if "models" in body and body["models"] is not None and not isinstance(body["models"], (list, tuple, str)):
            wb._detail_error(handler, 400, "models 必须为字符串列表")
            return True

        def _patch_key(entries):
            target_idx = next(
                (i for i, e in enumerate(entries)
                 if str(e.get("id") or "") == kid or str(wb.key_int_id(e.get("id") or "")) == kid),
                -1,
            )
            if target_idx < 0:
                raise KeyError("密钥不存在")
            out = list(entries)
            cur = dict(out[target_idx])
            if "name" in body:
                cur["name"] = str(body["name"] or "").strip() or cur["name"]
            if "enabled" in body:
                cur["enabled"] = bool(body["enabled"])
            if "realm" in body:
                r = str(body["realm"] or "").strip().lower()
                cur["realm"] = "intl" if r in ("intl", "global") else ("cn" if r == "cn" else "")
            if "models" in body and body["models"] is not None:
                cur["models"] = _sanitize_key_models(body["models"])
            if "note" in body:
                cur["note"] = str(body["note"] or "").strip()[:120]
            out[target_idx] = cur
            return out, cur

        try:
            if hasattr(px.qoder_settings, "mutate_api_keys"):
                _, updated = px.qoder_settings.mutate_api_keys(px.ACCOUNTS_DIR, _patch_key)
            else:
                entries = px.qoder_settings.api_keys(px.ACCOUNTS_DIR)
                out, updated = _patch_key(entries)
                px.qoder_settings.set_api_keys(px.ACCOUNTS_DIR, out)
        except KeyError:
            wb._detail_error(handler, 404, "密钥不存在")
            return True
        except OSError as exc:
            wb._detail_error(handler, 500, "更新密钥失败: %s" % exc)
            return True
        except Exception as exc:
            wb._detail_error(handler, 400, str(exc))
            return True
        handler._json(200, _map_key_entry(
            updated, _key_usage_map(wb._load_usage_rows(px), _key_reset_map([updated]))))
        return True

    if not action and method == "DELETE":
        def _delete_key(entries):
            target_idx = next(
                (i for i, e in enumerate(entries)
                 if str(e.get("id") or "") == kid or str(wb.key_int_id(e.get("id") or "")) == kid),
                -1,
            )
            if target_idx < 0:
                raise KeyError("密钥不存在")
            out = list(entries)
            out.pop(target_idx)
            return out, True

        try:
            if hasattr(px.qoder_settings, "mutate_api_keys"):
                px.qoder_settings.mutate_api_keys(px.ACCOUNTS_DIR, _delete_key)
            else:
                entries = px.qoder_settings.api_keys(px.ACCOUNTS_DIR)
                out, _ = _delete_key(entries)
                px.qoder_settings.set_api_keys(px.ACCOUNTS_DIR, out)
        except KeyError:
            wb._detail_error(handler, 404, "密钥不存在")
            return True
        except OSError as exc:
            wb._detail_error(handler, 500, "删除密钥失败: %s" % exc)
            return True
        handler._json(200, {"ok": True})
        return True

    entries, idx, entry = _find_key_entry(px, kid)
    if idx < 0:
        wb._detail_error(handler, 404, "密钥不存在")
        return True
    if action == "reveal" and method == "POST":
        if px.qoder_settings.panel_password_is_default(px.ACCOUNTS_DIR):
            wb._detail_error(handler, 403, "请先设置面板密码")
            return True
        handler._json(200, {
            "id": wb.key_int_id(entry.get("id")), "name": entry.get("name") or "",
            "key": entry.get("key") or "",
        }, extra_headers={"Cache-Control": "no-store"})
        return True
    if action == "reset-usage" and method == "POST":
        reset_ts = round(time.time(), 6)

        def _reset_key(all_entries):
            target_idx = next(
                (i for i, e in enumerate(all_entries)
                 if str(e.get("id") or "") == kid or str(wb.key_int_id(e.get("id") or "")) == kid),
                -1,
            )
            if target_idx < 0:
                raise KeyError("密钥不存在")
            out = list(all_entries)
            cur = dict(out[target_idx])
            cur["usage_reset_at"] = reset_ts
            out[target_idx] = cur
            return out, cur

        try:
            if hasattr(px.qoder_settings, "mutate_api_keys"):
                _, updated = px.qoder_settings.mutate_api_keys(px.ACCOUNTS_DIR, _reset_key)
            else:
                all_entries = px.qoder_settings.api_keys(px.ACCOUNTS_DIR)
                out, updated = _reset_key(all_entries)
                px.qoder_settings.set_api_keys(px.ACCOUNTS_DIR, out)
        except KeyError:
            wb._detail_error(handler, 404, "密钥不存在")
            return True
        except OSError as exc:
            wb._detail_error(handler, 500, "重置密钥用量失败: %s" % exc)
            return True
        handler._json(200, {
            "ok": True,
            "id": wb.key_int_id(updated.get("id")),
            "raw_id": str(updated.get("id") or ""),
            "usage_reset_at": updated.get("usage_reset_at"),
        })
        return True
    return False


# ---------------------------------------------------------------------------
# Route Handlers: Qoder Settings, Shutdown, Diag, Pricing, Proxy, Webhooks, Routing
# ---------------------------------------------------------------------------

def _enrich_settings_view(wb, px, handler, v):
    v["current_realm"] = px.CURRENT_REALM
    v["auto_realm"] = bool(px.AUTO_REALM_ENABLED)
    v["banned_models"] = px.qoder_settings.banned_models(px.ACCOUNTS_DIR)
    v["tool_echo_mode_setting"] = px.qoder_settings.tool_echo_mode(px.ACCOUNTS_DIR)
    v["anthropic_thinking_setting"] = px.qoder_settings.anthropic_thinking(px.ACCOUNTS_DIR)
    sd = v.get("shutdown")
    if isinstance(sd, dict) and sd.get("can_shutdown"):
        if not wb._is_direct_loopback(handler):
            sd = dict(sd)
            sd["can_shutdown"] = False
            v["shutdown"] = sd
    return v


def _route_qoder_settings_get(wb, px, handler, method, path, query):
    view = _enrich_settings_view(wb, px, handler, px.runtime_settings_view())
    view["health"] = {
        "version": px.VERSION,
        "pid": os.getpid(),
        "started_at": int(px.STARTED_AT),
        "risk": px.risk_snapshot(),
        "queue_observation": px.queue_observation_snapshot(),
        "env": px.env_report(),
    }
    handler._json(200, view)
    return True


def _route_qoder_settings_post(wb, px, handler, method, path, query):
    body = wb._read_json_body(handler) or {}
    # Validate all constrained fields before persisting any mutation so 400 never leaves partial writes.
    try:
        if "team_max_concurrency" in body:
            parser = getattr(px.qoder_settings, "parse_team_max_concurrency", None)
            if callable(parser):
                parser(body["team_max_concurrency"])
    except Exception as exc:
        wb._detail_error(handler, 400, str(exc))
        return True
    try:
        if "omit_default_system_prompt" in body:
            px.qoder_settings.set_omit_default_system_prompt(px.ACCOUNTS_DIR, bool(body["omit_default_system_prompt"]))
        if "identity_guard" in body:
            px.qoder_settings.set_identity_guard(px.ACCOUNTS_DIR, bool(body["identity_guard"]))
        if "anthropic_thinking" in body:
            px.qoder_settings.set_anthropic_thinking(px.ACCOUNTS_DIR, str(body["anthropic_thinking"] or ""))
        if "tool_echo_mode" in body:
            px.qoder_settings.set_tool_echo_mode(px.ACCOUNTS_DIR, str(body["tool_echo_mode"] or ""))
        if "web_tools" in body:
            px.qoder_settings.set_web_tools_enabled(px.ACCOUNTS_DIR, bool(body["web_tools"]))
        if "banned_models" in body:
            px.qoder_settings.set_banned_models(px.ACCOUNTS_DIR, body["banned_models"])
        if "auth_disabled" in body and not px.NETWORK_AUTH_REQUIRED:
            px.qoder_settings.set_auth_disabled(px.ACCOUNTS_DIR, bool(body["auth_disabled"]))
        if "cookie_secure" in body:
            px.qoder_settings.set_cookie_secure(px.ACCOUNTS_DIR, bool(body["cookie_secure"]))
        if "team_max_concurrency" in body:
            px.qoder_settings.set_team_max_concurrency(px.ACCOUNTS_DIR, body["team_max_concurrency"])
        if "realm" in body:
            qr = wb.to_qoder_realm(body["realm"])
            if qr in ("cn", "intl"):
                px.save_persisted_realm(qr)
    except Exception as exc:
        wb._detail_error(handler, 400, str(exc))
        return True
    view = _enrich_settings_view(wb, px, handler, px.runtime_settings_view())
    handler._json(200, view)
    return True


def _route_qoder_shutdown(wb, px, handler, method, path, query):
    body = wb._read_json_body(handler) or {}
    if body.get("confirm") is not True:
        wb._detail_error(handler, 400, "confirm=true required")
        return True
    return handler._handle_admin("/admin/shutdown", {"confirm": True}) or True


def _route_qoder_diag_queue(wb, px, handler, method, path, query):
    body = wb._read_json_body(handler) or {}
    if body.get("realm"):
        body["realm"] = wb.to_qoder_realm(body["realm"]) or px.CURRENT_REALM
    return handler._handle_diag_queue(body) or True


def _route_settings_pricing_get(wb, px, handler, method, path, query):
    handler._json(200, _build_pricing_info(px))
    return True


def _route_settings_pricing_put(wb, px, handler, method, path, query):
    body = wb._read_json_body(handler, allow_empty=True, expect_dict=False)
    ov_path = os.path.join(px.USAGE_DIR, "pricing-overrides.json")
    try:
        if body is None or body == {}:
            ov = None
        elif isinstance(body, dict) and "override" in body:
            ov = body.get("override")
        else:
            ov = body
        if not ov:
            if os.path.isfile(ov_path):
                os.remove(ov_path)
        else:
            if not isinstance(ov, dict):
                raise ValueError('override 必须为 JSON 对象，例如 {"cmodel": {"in": 3.0, "cached": 0.75, "out": 15.0}}')

            def _valid_price(val, label):
                if isinstance(val, bool):
                    raise ValueError('模型 "%s" 价格必须为非负有限数值' % label)
                num = float(val)
                if not math.isfinite(num) or num < 0:
                    raise ValueError('模型 "%s" 价格必须为非负有限数值' % label)
                return num

            normalized = {}
            for k, v in ov.items():
                ks = str(k or "").strip()
                if not ks:
                    continue
                if isinstance(v, dict):
                    pin = _valid_price(v.get("in", 0), ks)
                    pca = _valid_price(v.get("cached", pin), ks)
                    pout = _valid_price(v.get("out", 0), ks)
                    normalized[ks] = {"in": pin, "cached": pca, "out": pout}
                elif isinstance(v, list) and len(v) == 3:
                    normalized[ks] = {
                        "in": _valid_price(v[0], ks),
                        "cached": _valid_price(v[1], ks),
                        "out": _valid_price(v[2], ks),
                    }
                else:
                    raise ValueError('模型 "%s" 价格格式无效，需要 {"in", "cached", "out"} 或 [in, cached, out]' % ks)
            if not normalized:
                raise ValueError("未找到有效的模型价格项")
            os.makedirs(px.USAGE_DIR, exist_ok=True)
            serialized = json.dumps(normalized, ensure_ascii=False, indent=2, allow_nan=False)
            atomic_fn = getattr(px, "_atomic_write_text", None)
            if callable(atomic_fn):
                atomic_fn(ov_path, serialized)
            else:
                fd, tmp_path = tempfile.mkstemp(prefix=".pricing.", suffix=".tmp", dir=px.USAGE_DIR)
                try:
                    with os.fdopen(fd, "w", encoding="utf-8") as fh:
                        fh.write(serialized)
                    os.replace(tmp_path, ov_path)
                except Exception:
                    try:
                        os.unlink(tmp_path)
                    except OSError:
                        pass
                    raise
        with wb._USAGE_CACHE_LOCK:
            wb._USAGE_CACHE["size"] = -1
    except Exception as exc:
        wb._detail_error(handler, 400, str(exc))
        return True
    handler._json(200, _build_pricing_info(px))
    return True


def _build_proxy_settings_view(px):
    stored = px.qoder_settings.outbound_proxy(px.ACCOUNTS_DIR)
    mode = stored.get("mode") or "env"
    raw_url = stored.get("url") or ""
    sanitized_url = px.qoder_accounts.sanitize_proxy_url(raw_url) if raw_url else ""
    has_auth = "***@" in sanitized_url
    env_map = px.qoder_accounts._proxy_map_from_env()
    env_p = env_map.get("https") or env_map.get("http") or ""
    env_sanitized = px.qoder_accounts.sanitize_proxy_url(env_p) if env_p else ""
    sys_map = px.qoder_accounts.read_system_proxy_map(force=True)
    sys_p = sys_map.get("https") or sys_map.get("http") or ""
    sys_sanitized = px.qoder_accounts.sanitize_proxy_url(sys_p) if sys_p else ""
    eff_map = px.qoder_accounts.effective_global_proxy_map(mode=mode, url=raw_url, force_system=True)
    eff_p = eff_map.get("https") or eff_map.get("http") or ""
    eff_sanitized = px.qoder_accounts.sanitize_proxy_url(eff_p) if eff_p else ""
    if mode == "direct":
        source = "direct"
    elif mode == "custom" and eff_sanitized:
        source = "custom"
    elif mode == "system":
        source = "system" if sys_sanitized else ("env" if env_sanitized else "none")
    else:
        source = "env" if env_sanitized else "none"
    probe_target = ("https://api.qoder.sh"
                    if px.CURRENT_REALM == "intl"
                    else "https://gateway.qoder.com.cn")
    return {
        "mode": mode,
        "url": sanitized_url,
        "has_auth": has_auth,
        "effective": eff_sanitized,
        "effective_enabled": bool(eff_sanitized),
        "source": source,
        "system_proxy_detected": sys_sanitized,
        "env_http_proxy": env_sanitized,
        "env_update_proxy": "",
        "http_proxy": sanitized_url or eff_sanitized,
        "update_proxy": "",
        "http_configured": bool(raw_url),
        "update_configured": False,
        "probe_url": probe_target,
        "global_proxy_enabled": bool(eff_sanitized),
    }


def _route_settings_proxy_get(wb, px, handler, method, path, query):
    handler._json(200, _build_proxy_settings_view(px))
    return True


def _route_settings_proxy_set(wb, px, handler, method, path, query):
    body = wb._read_json_body(handler)
    if body is None:
        return True
    try:
        if "mode" in body:
            mode = str(body.get("mode") or "env").strip().lower()
            url_arg = body.get("url") if "url" in body else body.get("http_proxy")
        else:
            enabled = body.get("global_proxy_enabled")
            url_arg = body.get("http_proxy")
            if enabled is False:
                mode = "direct"
            elif url_arg:
                mode = "custom"
            else:
                mode = "env"
        px.qoder_settings.set_outbound_proxy(px.ACCOUNTS_DIR, mode, url_arg)
        px.load_persisted_outbound_proxy()
    except ValueError as exc:
        wb._detail_error(handler, 400, str(exc))
        return True
    except Exception as exc:
        wb._detail_error(handler, 500, str(exc))
        return True
    handler._json(200, _build_proxy_settings_view(px))
    return True


def _route_settings_proxy_probe(wb, px, handler, method, path, query):
    body = wb._read_json_body(handler, allow_empty=True)
    if body is None:
        return True
    stored = px.qoder_settings.outbound_proxy(px.ACCOUNTS_DIR)
    cand_mode = str(body.get("mode") or stored.get("mode") or "env").strip().lower()
    if cand_mode not in px.qoder_settings.OUTBOUND_PROXY_MODES:
        wb._detail_error(handler, 400, "不支持的代理模式: %s" % cand_mode)
        return True
    cand_url_raw = body.get("url") if "url" in body else stored.get("url", "")
    cand_url = str(cand_url_raw or "").strip()
    stored_url = str(stored.get("url") or "").strip()
    if cand_url and stored_url and cand_url == px.qoder_accounts.sanitize_proxy_url(stored_url):
        cand_url = stored_url
    if cand_mode == "custom":
        if not cand_url:
            wb._detail_error(handler, 400, "请先填写代理地址再测试连通性")
            return True
        norm_u, err_u = px.qoder_settings._validate_http_proxy_url(cand_url)
        if err_u:
            wb._detail_error(handler, 400, err_u)
            return True
        cand_url = norm_u
    eff_map = px.qoder_accounts.effective_global_proxy_map(
        mode=cand_mode, url=cand_url, force_system=True)
    eff_raw = eff_map.get("https") or eff_map.get("http") or ""
    eff_sanitized = px.qoder_accounts.sanitize_proxy_url(eff_raw) if eff_raw else ""
    target = ("https://api.qoder.sh/"
              if px.CURRENT_REALM == "intl"
              else "https://gateway.qoder.com.cn/")
    t0 = time.perf_counter()
    ok = False
    status_code = 0
    err_msg = ""
    try:
        req = urllib.request.Request(target, method="HEAD", headers={"User-Agent": "qoder2api/Probe"})
        opener = px.qoder_accounts._opener_for_request(follow_redirects=False, proxy_map=eff_map)
        with opener.open(req, timeout=6) as resp:
            status_code = int(getattr(resp, "status", 200) or 200)
            ok = True
    except urllib.error.HTTPError as exc:
        status_code = int(getattr(exc, "code", 0) or 0)
        if status_code == 407:
            ok = False
            err_msg = "代理需要身份验证（HTTP 407），请检查用户名和密码"
        elif 100 <= status_code < 500:
            ok = True
        else:
            ok = False
            err_msg = "上游返回 HTTP %d" % status_code
    except Exception as exc:
        ok = False
        err_msg = px._friendly_net_error(exc, eff_sanitized or target)
    latency_ms = int(round((time.perf_counter() - t0) * 1000))
    handler._json(200, {
        "ok": ok,
        "ms": latency_ms,
        "latency_ms": latency_ms,
        "status": status_code,
        "target": target.rstrip("/"),
        "mode": cand_mode,
        "effective": eff_sanitized,
        "error": err_msg,
    })
    return True


def _route_settings_webhooks_get(wb, px, handler, method, path, query):
    import qoder_webhooks
    cfg = px.qoder_settings.webhooks_config(px.ACCOUNTS_DIR)
    handler._json(200, qoder_webhooks.public_view(cfg),
                  extra_headers={"Cache-Control": "no-store"})
    return True


def _route_settings_webhooks_set(wb, px, handler, method, path, query):
    import qoder_webhooks
    body = wb._read_json_body(handler)
    if body is None:
        return True
    try:
        saved = px.qoder_settings.set_webhooks_config(px.ACCOUNTS_DIR, body)
    except ValueError as exc:
        wb._detail_error(handler, 400, str(exc))
        return True
    except Exception as exc:
        wb._detail_error(handler, 500, str(exc))
        return True
    handler._json(200, qoder_webhooks.public_view(saved),
                  extra_headers={"Cache-Control": "no-store"})
    return True


def _route_settings_webhooks_test(wb, px, handler, method, path, query):
    import qoder_webhooks
    client_ip = (getattr(handler, "client_address", None) or ["local"])[0]
    now_m = time.monotonic()
    with _WEBHOOK_TEST_RATE_LOCK:
        hits = [t for t in _WEBHOOK_TEST_RATE_HITS.get(client_ip, []) if now_m - t < 60.0]
        if len(hits) >= _WEBHOOK_TEST_MAX_PER_MIN:
            retry_sec = max(1, int(60.0 - (now_m - hits[0]) + 0.9))
            _WEBHOOK_TEST_RATE_HITS[client_ip] = hits
            wb._detail_error(
                handler, 429,
                "Webhook 测试请求过于频繁，请 %d 秒后重试" % retry_sec,
                close_connection=True,
                extra_headers={"Retry-After": str(retry_sec)},
            )
            return True
        hits.append(now_m)
        _WEBHOOK_TEST_RATE_HITS[client_ip] = hits
        if len(_WEBHOOK_TEST_RATE_HITS) > 256:
            for k in [k for k, v in _WEBHOOK_TEST_RATE_HITS.items() if not v or now_m - v[-1] >= 60.0]:
                _WEBHOOK_TEST_RATE_HITS.pop(k, None)
    body = wb._read_json_body(handler, allow_empty=True) or {}
    stored = px.qoder_settings.webhooks_config(px.ACCOUNTS_DIR)
    target = None
    if isinstance(body.get("target"), dict):
        try:
            norm = qoder_webhooks.normalize_webhooks_config(
                {"targets": [body["target"]]},
                prev=stored,
                validate_urls=True,
                resolve_dns=False,
            )
            target = norm["targets"][0]
        except ValueError as exc:
            wb._detail_error(handler, 400, str(exc))
            return True
    else:
        tid = str(body.get("target_id") or "").strip()
        for t_item in (stored.get("targets") or []):
            if t_item.get("id") == tid:
                target = t_item
                break
        if target is None:
            wb._detail_error(handler, 404, "未找到对应的 Webhook 通道")
            return True
    rec = qoder_webhooks.send_one(
        target,
        "test",
        "Webhook 测试通知",
        "这是一条来自 qoder2api 的告警连通性测试消息，说明该通道已配置成功。",
        severity="info",
        details={"version": getattr(px, "VERSION", ""), "realm": getattr(px, "CURRENT_REALM", "cn")},
    )
    handler._json(200, rec, extra_headers={"Cache-Control": "no-store"})
    return True


def _build_routing_view(wb, px):
    cfg = px.qoder_routing.load_config(px.ACCOUNTS_DIR)
    lim_win = int(px.qoder_settings.limit_value(px.ACCOUNTS_DIR, "expiring_window_days") or 0)
    exp_accounts = []
    for a in wb._pool_accounts(px):
        fn = getattr(a, "expiring_credit_summary", None)
        s = fn() if callable(fn) else {}
        if s.get("soonest_days") is not None:
            exp_accounts.append({
                "uid": a.uid,
                "nickname": str(getattr(a, "nickname", "") or a.uid[:8]),
                "realm": wb.to_ui_realm(getattr(a, "realm", "cn")),
                "soonest_days": round(float(s["soonest_days"]), 2),
                "expiring_remain": int(s.get("expiring_remain") or 0),
                "exclusive_remain": int(s.get("exclusive_remain") or 0),
                "matched_exclusive": bool(s.get("matched_exclusive")),
                "packages": s.get("packages") or [],
            })
    exp_accounts.sort(key=lambda x: (x["soonest_days"], -x["exclusive_remain"], -x["expiring_remain"]))
    return {
        "policy": cfg["policy"],
        "rules": cfg["rules"],
        "tiers": cfg["tiers"],
        "configured": bool(cfg.get("configured")),
        "board_enabled": bool(cfg.get("board_enabled")),
        "revision": cfg.get("revision") or "",
        "strategies": list(px.qoder_routing.STRATEGIES),
        "limits_expiring_window_days": lim_win,
        "expiring_accounts": exp_accounts,
    }


def _route_settings_routing_get(wb, px, handler, method, path, query):
    try:
        handler._json(200, _build_routing_view(wb, px), extra_headers={"Cache-Control": "no-store"})
    except ValueError as exc:
        wb._detail_error(handler, 500, str(exc))
    return True


def _route_settings_routing_set(wb, px, handler, method, path, query):
    body = wb._read_json_body(handler)
    if body is None:
        return True
    try:
        old_cfg = px.qoder_routing.load_config(px.ACCOUNTS_DIR)
        pol_in = body.get("policy")
        if pol_in is None and any(k in body for k in (
            "strategy", "session_affinity", "request_retry",
            "max_retry_accounts", "expiring_window_days",
        )):
            pol_in = dict(old_cfg.get("policy") or px.qoder_routing.DEFAULT_POLICY)
            for k in ("strategy", "session_affinity", "request_retry",
                      "max_retry_accounts", "expiring_window_days"):
                if k in body:
                    pol_in[k] = body[k]
        saved = px.qoder_routing.save_config(
            px.ACCOUNTS_DIR,
            rules=body.get("rules"),
            tiers=body.get("tiers"),
            policy=pol_in,
            expected_revision=body.get("revision"),
        )
        if pol_in is not None and "expiring_window_days" in (saved.get("policy") or {}):
            saved_strat = str((saved.get("policy") or {}).get("strategy") or "round-robin")
            win_val = int(saved["policy"]["expiring_window_days"] or 0)
            eff_global_win = win_val if saved_strat == "expiring-first" else 0
            px.qoder_settings.set_limit(px.ACCOUNTS_DIR, "expiring_window_days", "global", eff_global_win)
            if px.POOL is not None:
                if hasattr(px.POOL, "apply_settings") and hasattr(px.qoder_settings, "limits_data"):
                    px.POOL.apply_settings(limits_data=px.qoder_settings.limits_data(px.ACCOUNTS_DIR))
                elif hasattr(px.POOL, "apply_quota_limits"):
                    px.POOL.apply_quota_limits(limits={"expiring_window_days": eff_global_win})
    except ValueError as exc:
        wb._detail_error(handler, 400, str(exc))
        return True
    except Exception as exc:
        wb._detail_error(handler, 500, str(exc))
        return True
    handler._json(200, _build_routing_view(wb, px), extra_headers={"Cache-Control": "no-store"})
    return True


def _route_settings_routing_preview(wb, px, handler, method, path, query):
    body = wb._read_json_body(handler, allow_empty=True) or {}
    model = str(body.get("model") or "auto").strip() or "auto"
    realm_raw = str(body.get("realm") or "").strip()
    req_realm = wb.to_qoder_realm(realm_raw) if realm_raw else ""
    draft_cfg = None
    if isinstance(body.get("draft"), dict):
        try:
            cur = px.qoder_routing.load_config(px.ACCOUNTS_DIR)
            d_in = body["draft"]
            draft_cfg = {
                "rules": px.qoder_routing.normalize_rules(d_in.get("rules", cur["rules"])),
                "tiers": px.qoder_routing.normalize_tiers(d_in.get("tiers", cur["tiers"])),
                "policy": px.qoder_routing.normalize_policy(d_in.get("policy", cur["policy"])),
                "configured": True,
                "board_enabled": bool(d_in.get("tiers") or cur.get("board_enabled")),
            }
        except ValueError as exc:
            wb._detail_error(handler, 400, str(exc))
            return True
    try:
        fallback_r = (
            px.detect_model_realm(model)
            if callable(getattr(px, "detect_model_realm", None))
            else None
        ) or getattr(px, "CURRENT_REALM", "cn")
        res = px.qoder_routing.preview(
            px.ACCOUNTS_DIR,
            wb._pool_accounts(px),
            model,
            realm=req_realm or None,
            config=draft_cfg,
            fallback_realm=fallback_r,
        )
    except ValueError as exc:
        wb._detail_error(handler, 400, str(exc))
        return True
    handler._json(200, res, extra_headers={"Cache-Control": "no-store"})
    return True


def _route_settings_model_map(wb, px, handler, method, path, query):
    handler._json(200, {})
    return True


# ---------------------------------------------------------------------------
# Route Handlers: System / Versions / Changelog / Update
# ---------------------------------------------------------------------------

def _route_system_versions(wb, px, handler, method, path, query):
    handler._json(200, {
        "manager": px.VERSION,
        "upstream_connected": True,
        "upstream_accounts": len(wb._pool_accounts(px)),
        "upstream_dir": px.ACCOUNTS_DIR,
    })
    return True


def _route_system_changelog(wb, px, handler, method, path, query):
    handler._json(200, _parse_changelog(px))
    return True


def _route_system_update_status_get(wb, px, handler, method, path, query):
    handler._json(200, _build_update_status_payload(px),
                  extra_headers={"Cache-Control": "no-store"})
    return True


def _route_system_update_status_delete(wb, px, handler, method, path, query):
    _sync_installer_exit(px)
    with _UPDATE_JOB_LOCK:
        if _UPDATE_JOB["running"]:
            wb._detail_error(handler, 409, "update is currently running")
            return True
        _UPDATE_JOB.update({
            "running": False, "ok": None, "step": "", "mode": "",
            "from_version": "", "to_version": "", "logs": [],
            "started_at": None, "finished_at": None, "duration": None,
            "pid": None, "error": "", "restarting": False,
            "rolled_back": False, "touched": False,
        })
    try:
        clear_proc_fn = getattr(px.qoder_updater, "clear_installer_proc", None)
        if callable(clear_proc_fn):
            clear_proc_fn()
        else:
            px.qoder_updater._STATE["installer_proc"] = None
    except Exception:
        pass
    clear_fn = getattr(px.qoder_updater, "clear_persisted_status", None)
    if callable(clear_fn):
        clear_fn(_update_status_file(px))
    handler._json(200, {"ok": True})
    return True


def _route_system_update_post(wb, px, handler, method, path, query):
    if getattr(px, "UPDATE_DISABLED", False):
        wb._detail_error(handler, 403, "update is disabled (QD_UPDATE_DISABLE=1)", close_connection=True)
        return True
    install_mode = _update_detect_mode(px)
    if install_mode == "docker":
        wb._detail_error(handler, 409,
                         "运行在容器里：镜像重建会覆盖本地改动，请在宿主机执行 "
                         "docker compose pull && docker compose up -d",
                         close_connection=True)
        return True
    allow_remote_fn = getattr(px, "_update_allow_remote", None)
    allow_remote = bool(allow_remote_fn()) if callable(allow_remote_fn) else False
    if not allow_remote and not wb._is_direct_loopback(handler):
        wb._detail_error(handler, 403,
                         "update is loopback-only and rejects forwarded requests "
                         "(set QD_UPDATE_ALLOW_REMOTE=1 to allow)",
                         close_connection=True)
        return True
    body = wb._read_json_body(handler, allow_empty=True)
    target_tag = str((body or {}).get("tag") or "").strip() or None
    if target_tag:
        try:
            target_tag = px.qoder_updater.validate_tag(target_tag)
        except Exception as exc:
            wb._detail_error(handler, 400, str(exc))
            return True
    _sync_installer_exit(px)
    with _UPDATE_JOB_LOCK:
        if _UPDATE_JOB["running"] or px.qoder_updater.state().get("running"):
            wb._detail_error(handler, 409, "another update is already running")
            return True
        _UPDATE_JOB.update({
            "running": True,
            "ok": None,
            "step": "checking",
            "mode": install_mode,
            "from_version": px.VERSION,
            "to_version": (target_tag or "").lstrip("vV"),
            "logs": [{"ts": int(time.time()), "level": "info", "text": "Starting update (" + install_mode + ")"}],
            "started_at": int(time.time()),
            "finished_at": None,
            "duration": None,
            "pid": None,
            "error": "",
            "restarting": False,
            "rolled_back": False,
            "touched": True,
        })
    threading.Thread(
        target=_run_system_update_job,
        args=(px, install_mode, target_tag),
        daemon=True,
        name="qoder-system-update",
    ).start()
    handler._json(200, {"ok": True, "message": "update started", "install_mode": install_mode})
    return True


def _route_system_check_update(wb, px, handler, method, path, query):
    force = str((query.get("force") or ["false"])[0]).lower() in ("1", "true", "yes")
    if force:
        _checker = getattr(px, "_same_origin_request_ok", None)
        if callable(_checker) and not _checker(getattr(handler, "headers", None)):
            wb._detail_error(handler, 403, "跨站请求已被拦截（CSRF 保护）")
            return True
    now = time.time()
    cached_hit = False
    info = None
    if not force:
        with _UPDATE_CACHE_LOCK:
            if _UPDATE_CACHE["data"] is not None and now - _UPDATE_CACHE["at"] < 300:
                info = dict(_UPDATE_CACHE["data"])
                cached_hit = True
    if info is None:
        try:
            rel = px.qoder_updater.latest_release(timeout=6)
            latest_ver = str(rel.get("version") or px.VERSION).lstrip("vV")
            cur_t = px.qoder_updater._version_tuple(px.VERSION)
            lat_t = px.qoder_updater._version_tuple(latest_ver)
            has_installer = bool(str(rel.get("installer_url") or "").strip())
            has_checksum = bool(
                str(rel.get("checksums_url") or "").strip()
                or str(rel.get("installer_sha256_url") or "").strip()
            )
            info = {
                "latest": latest_ver,
                "has_update": lat_t > cur_t,
                "url": str(rel.get("url") or "https://github.com/winter-maple/qoder2api/releases"),
                "error": "",
                "notes": str(rel.get("release_notes") or "")[:2000],
                "installer_ready": has_installer and has_checksum,
                "assets_ready": bool(str(rel.get("tarball") or "").strip()) and has_checksum,
            }
        except Exception as exc:
            is_no_release = getattr(exc, "code", None) == 404
            info = {
                "latest": px.VERSION,
                "has_update": False,
                "url": "https://github.com/winter-maple/qoder2api/releases",
                "error": "" if is_no_release else str(exc)[:200],
                "notes": "",
                "installer_ready": False,
                "assets_ready": False,
            }
        with _UPDATE_CACHE_LOCK:
            _UPDATE_CACHE["at"] = now
            _UPDATE_CACHE["data"] = dict(info)
    latest = str(info.get("latest") or px.VERSION)
    has_upd = bool(info.get("has_update"))
    can_apply, blocked_reasons, install_mode = _update_blocked_reasons(px, handler, info)
    assets_ready = bool(info.get("installer_ready") if install_mode == "windows_installer" else info.get("assets_ready", True))
    handler._json(200, {
        "checked_at": int(now),
        "cached": cached_hit,
        "manager": {
            "current": px.VERSION, "latest": latest, "has_update": has_upd,
            "error": str(info.get("error") or ""),
            "url": str(info.get("url") or "https://github.com/winter-maple/qoder2api/releases"),
            "assets_ready": assets_ready,
            "installer_ready": bool(info.get("installer_ready")),
            "install_mode": install_mode,
            "can_apply": can_apply,
            "blocked_reasons": blocked_reasons,
            "release_notes": str(info.get("notes") or "")[:2000],
            "repo": "winter-maple/qoder2api",
        },
        "upstream": {
            "current": px.VERSION, "latest": px.VERSION, "has_update": False,
            "error": "", "date": "", "subject": "", "repo": "winter-maple/qoder2api",
        },
        "has_any": has_upd,
    })
    return True


PUBLIC_EXACT_ROUTES = {
    ("GET", "/api/me"): _route_me,
    ("POST", "/api/login"): _route_login,
}

EXACT_ROUTES = {
    ("POST", "/api/logout"): _route_logout,
    ("POST", "/api/sessions/revoke"): _route_sessions_revoke,
    ("POST", "/api/panel/password"): _route_panel_password,
    ("GET", "/api/upstreams"): _route_upstreams_get,
    ("POST", "/api/upstreams"): _route_upstreams_post,
    ("GET", "/api/upstream/status"): _route_upstream_status,
    ("GET", "/api/upstream/reload-state"): _route_upstream_reload_state,
    ("GET", "/api/upstream/logs"): _route_upstream_logs,
    ("POST", "/api/restart"): _route_restart,
    ("GET", "/api/keys"): _route_keys_get,
    ("POST", "/api/keys"): _route_keys_post,
    ("POST", "/api/keys/check-models"): _route_keys_check_models,
    ("GET", "/api/keys/import-local/status"): _route_keys_import_local_status,
    ("GET", "/api/qoder/settings"): _route_qoder_settings_get,
    ("POST", "/api/qoder/settings"): _route_qoder_settings_post,
    ("POST", "/api/qoder/shutdown"): _route_qoder_shutdown,
    ("POST", "/api/qoder/diag/queue"): _route_qoder_diag_queue,
    ("GET", "/api/settings/pricing"): _route_settings_pricing_get,
    ("PUT", "/api/settings/pricing"): _route_settings_pricing_put,
    ("GET", "/api/settings/proxy"): _route_settings_proxy_get,
    ("PUT", "/api/settings/proxy"): _route_settings_proxy_set,
    ("POST", "/api/settings/proxy"): _route_settings_proxy_set,
    ("POST", "/api/settings/proxy/probe"): _route_settings_proxy_probe,
    ("GET", "/api/settings/webhooks"): _route_settings_webhooks_get,
    ("PUT", "/api/settings/webhooks"): _route_settings_webhooks_set,
    ("POST", "/api/settings/webhooks"): _route_settings_webhooks_set,
    ("POST", "/api/settings/webhooks/test"): _route_settings_webhooks_test,
    ("GET", "/api/settings/routing"): _route_settings_routing_get,
    ("PUT", "/api/settings/routing"): _route_settings_routing_set,
    ("POST", "/api/settings/routing"): _route_settings_routing_set,
    ("POST", "/api/settings/routing/preview"): _route_settings_routing_preview,
    ("GET", "/api/settings/model-map"): _route_settings_model_map,
    ("POST", "/api/settings/model-map"): _route_settings_model_map,
    ("GET", "/api/system/versions"): _route_system_versions,
    ("GET", "/api/system/changelog"): _route_system_changelog,
    ("GET", "/api/system/update-status"): _route_system_update_status_get,
    ("DELETE", "/api/system/update-status"): _route_system_update_status_delete,
    ("POST", "/api/system/update"): _route_system_update_post,
    ("GET", "/api/system/check-update"): _route_system_check_update,
}

REGEX_ROUTES = (
    (re.compile(r"^/api/upstreams/[^/]+(?:/probe)?$"), _route_upstream_item),
    (re.compile(r"^/api/keys/([^/]+)(?:/([^/]+))?$"), _route_key_item),
)
