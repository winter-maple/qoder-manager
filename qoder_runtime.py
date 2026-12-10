"""Runtime context facade and realm/settings view helpers for qoder2api.

Provides :class:`GatewayRuntime` (accessed via :func:`get_runtime`) as a single
explicit boundary between extracted domain modules and the live ``qoder_proxy``
state namespace.  Callers and unit tests may pass a custom ``GatewayRuntime``
with explicit overrides without mutating process globals, while existing
``mock.patch.object(qoder_proxy, ...)`` test hooks remain 100% transparent.

Zero external dependencies (Python standard library only).
"""

import json
import os
import sys
import time
from pathlib import Path

import qoder_accounts
import qoder_identity_guard
import qoder_settings


_CREDITS_SUMMARY_NOTE = (
    "registered values only; freshness depends on "
    "check-in and consumption write-back"
)


class GatewayRuntime(object):
    """Explicit runtime facade over the live ``qoder_proxy`` namespace.

    When *overrides* is supplied (typically in isolated unit tests), reads and
    writes check *overrides* first and fall back to ``qoder_proxy`` for
    unchanged attributes.
    """

    def __init__(self, module=None, overrides=None):
        object.__setattr__(self, "_module", module)
        object.__setattr__(self, "_overrides", dict(overrides) if overrides is not None else None)

    def _target(self):
        mod = object.__getattribute__(self, "_module")
        if mod is not None:
            return mod
        mod = sys.modules.get("qoder_proxy")
        if mod is None:
            import qoder_proxy as mod
        return mod

    def __getattr__(self, name):
        overrides = object.__getattribute__(self, "_overrides")
        if overrides is not None and name in overrides:
            return overrides[name]
        return getattr(self._target(), name)

    def __setattr__(self, name, value):
        overrides = object.__getattribute__(self, "_overrides")
        if overrides is not None:
            overrides[name] = value
            return
        setattr(self._target(), name, value)

    def __delattr__(self, name):
        overrides = object.__getattribute__(self, "_overrides")
        if overrides is not None and name in overrides:
            del overrides[name]
            return
        delattr(self._target(), name)

    def module(self):
        """Return the underlying ``qoder_proxy`` module object."""
        return self._target()


_DEFAULT_RUNTIME = GatewayRuntime()


def get_runtime(rt=None):
    """Return *rt* when provided, otherwise the default live :class:`GatewayRuntime`."""
    return rt if rt is not None else _DEFAULT_RUNTIME


def resolve_attr(name, fallback=None, rt=None):
    """Resolve *name* via GatewayRuntime without forcing import of ``qoder_proxy``."""
    r = get_runtime(rt)
    overrides = object.__getattribute__(r, "_overrides")
    if overrides is not None and name in overrides:
        return overrides[name]
    mod = object.__getattribute__(r, "_module") or sys.modules.get("qoder_proxy")
    if mod is not None and hasattr(mod, name):
        return getattr(mod, name)
    return fallback


def set_if_loaded(name, value, rt=None):
    """Write *name* to the active runtime target if loaded (or to *rt* overrides)."""
    r = get_runtime(rt)
    overrides = object.__getattribute__(r, "_overrides")
    if overrides is not None:
        overrides[name] = value
        return
    mod = object.__getattribute__(r, "_module") or sys.modules.get("qoder_proxy")
    if mod is not None:
        setattr(mod, name, value)


# ---------------------------------------------------------------------------
# API Key & Auth Resolution Helpers
# ---------------------------------------------------------------------------

def configured_keys(rt=None):
    """Panel-managed API keys, always read fresh so panel edits apply at once."""
    r = get_runtime(rt)
    try:
        return qoder_settings.api_keys(r.ACCOUNTS_DIR)
    except Exception as exc:
        r.log("could not read api keys: %s" % exc)
        return []


def auth_required(rt=None):
    """Whether /v1 calls must present a key at all."""
    r = get_runtime(rt)
    if r.NETWORK_AUTH_REQUIRED:
        return True
    if qoder_settings.auth_disabled(r.ACCOUNTS_DIR):
        return False
    if qoder_settings.api_keys_configured(r.ACCOUNTS_DIR):
        return True
    if any(entry.get("enabled") for entry in r.configured_keys()):
        return True
    return bool(r.API_KEY)


def identify_key(supplied, rt=None):
    """Return the key entry a caller used, or None when nothing matches.

    Once panel API-key authentication has been provisioned (including after
    disabling or deleting all managed keys), a legacy launcher API_KEY must
    never silently resurrect access.
    """
    r = get_runtime(rt)
    extra = () if qoder_settings.api_keys_configured(r.ACCOUNTS_DIR) else (r.API_KEY,)
    return qoder_settings.match_api_key(r.ACCOUNTS_DIR, supplied, extra_keys=extra)


# ---------------------------------------------------------------------------
# Active Realm Persistence & Runtime Views
# ---------------------------------------------------------------------------

def _realm_state_path(rt=None):
    r = get_runtime(rt)
    state_dir = Path(r.ACCOUNTS_DIR).resolve()
    state_file = state_dir / os.path.basename(r.REALM_STATE_FILE)
    if not state_file.is_relative_to(state_dir):
        raise ValueError("realm state path escapes base directory")
    return state_file


def load_persisted_realm(rt=None):
    r = get_runtime(rt)
    try:
        state_file = _realm_state_path(r)
    except Exception:
        state_file = Path(r.REALM_STATE_FILE)
    if state_file.is_file():
        try:
            with open(state_file, "r", encoding="utf-8") as fh:
                d = json.load(fh)
                realm = d.get("realm")
                if realm in ("intl", "cn"):
                    r.CURRENT_REALM = realm
                    return r.CURRENT_REALM
        except Exception as e:
            r.log("could not load active realm: %s" % e)
    return r.CURRENT_REALM


def save_persisted_realm(realm, rt=None):
    r = get_runtime(rt)
    if realm in ("intl", "cn"):
        r.CURRENT_REALM = realm
        try:
            state_dir = Path(r.ACCOUNTS_DIR).resolve()
            state_dir.mkdir(parents=True, exist_ok=True)
            state_file = _realm_state_path(r)
            r._atomic_write_text(
                state_file,
                json.dumps(
                    {
                        "realm": realm,
                        "updated_at": time.time(),
                        "updated_iso": time.strftime("%Y-%m-%d %H:%M:%S"),
                    },
                    indent=2,
                ),
            )
            r.log("persisted active realm '%s' to disk" % realm)
        except Exception as exc:
            r.log("failed to persist active realm: %s" % exc)
    return r.CURRENT_REALM


def _refreshable_accounts(accounts):
    """Select enabled accounts with credentials for upstream refresh (#25).

    Returns ``(targets, skipped)`` where ``skipped`` lists
    ``{"uid", "reason"}`` so callers surface why accounts were omitted.
    """
    targets, skipped = [], []
    for a in accounts or []:
        if a is None:
            continue
        if not a.enabled:
            skipped.append({"uid": a.uid, "reason": "disabled"})
            continue
        if not a.access_token:
            skipped.append({"uid": a.uid, "reason": "no_credential"})
            continue
        targets.append(a)
    return targets, skipped


def account_views(realm=None, rt=None):
    """List view of every account, including a live readiness flag."""
    r = get_runtime(rt)
    if not r.POOL:
        return []
    return r.POOL.list_public(realm=realm)


def credits_summary(rt=None):
    """Read-only registered credits summary (issue #21; zero network calls)."""
    r = get_runtime(rt)
    by_realm = {}
    rows = []
    total_remain = 0
    seen_orgs = set()        # org-level dedup for shared pools (issue #67)
    unlimited_orgs = set()   # org shared pools with cap=-1
    accounts = list(r.POOL.accounts) if r.POOL else []
    for a in accounts:
        cred = getattr(a, "credits", None)
        if not isinstance(cred, dict):
            cred = {}
        realm = getattr(a, "realm", "") or ""
        remain = cred.get("remain")
        shared = cred.get("shared") if isinstance(cred.get("shared"), dict) else None
        org = str(getattr(a, "organization_id", "") or "")
        org_key = ("org", org) if org else ("uid", getattr(a, "uid", "") or "")
        unlimited = bool(shared and shared.get("unlimited"))
        plan_remain = (
            remain if isinstance(remain, (int, float)) and not isinstance(remain, bool) else 0
        )
        shared_counted = 0
        if unlimited:
            unlimited_orgs.add(org_key)
        elif shared and shared.get("available", True):
            if org_key not in seen_orgs:
                seen_orgs.add(org_key)
                shared_counted = int(shared.get("remain") or 0)
        eff = qoder_accounts.effective_remain(cred)
        rows.append({
            "uid": getattr(a, "uid", "") or "",
            "nickname": getattr(a, "nickname", "") or "",
            "realm": realm,
            "credits_remain": remain,
            "credits_remain_effective": eff,
            "credits_counted": int(plan_remain) + shared_counted,
            "credits_org": org,
            "credits_shared_unlimited": unlimited,
            "credits_shared_remain": (shared or {}).get("remain"),
            "credits_used": cred.get("used"),
            "credits_size": cred.get("size"),
            "registered_at": cred.get("updated_at"),
            "composition": cred.get("composition") or [],
            "composition_sums": {
                k: sum(
                    int(b.get("remain") or 0)
                    for b in (cred.get("composition") or [])
                    if b.get("kind") == k
                )
                for k in ("plan", "pack", "sota", "shared")
            },
            "source": cred.get("source") or "",
            "expires_at": cred.get("expires_at"),
        })
        total = int(plan_remain) + shared_counted
        by_realm[realm] = by_realm.get(realm, 0) + total
        total_remain += total
    return {
        "by_realm": by_realm,
        "totals": {
            "remain": total_remain,
            "accounts": len(rows),
            "unlimited_orgs": len(unlimited_orgs),
            "shared_deduped": True,
        },
        "accounts": rows,
        "note": _CREDITS_SUMMARY_NOTE,
    }


def free_model_names(realm=None, rt=None):
    """Collect free model names/keys/aliases from the local catalog snapshot."""
    r = get_runtime(rt)
    names = set()
    try:
        for mid, meta in r.fetch_models(realm=realm or r.CURRENT_REALM, allow_network=False):
            meta = meta if isinstance(meta, dict) else {}
            if not meta.get("is_free"):
                continue
            vals = [mid, meta.get("key"), meta.get("alias"), meta.get("display_name")]
            extra = meta.get("aliases")
            if isinstance(extra, (list, tuple, set)):
                vals.extend(extra)
            for cand in vals:
                if isinstance(cand, str) and cand.strip():
                    names.add(cand.strip())
    except Exception as exc:
        r.log("free model list probe failed: %s" % exc, level="WARN")
    return names


def runtime_settings_view(rt=None):
    """Current panel-visible settings (never returns the password or raw key)."""
    r = get_runtime(rt)
    key = r.API_KEY or ""
    if len(key) > 8:
        masked = key[:4] + "*" * 6 + key[-4:]
    else:
        masked = "*" * len(key)
    keys = []
    for entry in r.configured_keys():
        raw = entry.get("key") or ""
        keys.append({
            "id": entry.get("id") or "",
            "name": entry.get("name") or "",
            "realm": entry.get("realm") or "",
            "enabled": entry.get("enabled", True) is not False,
            "masked": (raw[:4] + "*" * 6 + raw[-4:]) if len(raw) > 8 else "*" * len(raw),
            "source": entry.get("source") or "panel",
            "created_at": entry.get("created_at") or "",
            "models": list(entry.get("models") or []),
            "note": entry.get("note") or "",
            "account_ids": list(entry.get("account_ids") or []),
            "account_groups": list(entry.get("account_groups") or []),
        })
    return {
        "panel_password_is_default": qoder_settings.panel_password_is_default(r.ACCOUNTS_DIR),
        "api_key_set": bool(key),
        "api_key_set_by_panel": r.API_KEY_FILE_SET,
        "api_key_masked": masked,
        "auth_required": r.auth_required(),
        "cookie_secure": qoder_settings.cookie_secure(r.ACCOUNTS_DIR),
        "api_keys": keys,
        "network_auth_required": r.NETWORK_AUTH_REQUIRED,
        "omit_default_system_prompt": qoder_settings.omit_default_system_prompt(r.ACCOUNTS_DIR),
        "identity_guard": qoder_identity_guard.guard_enabled(r.ACCOUNTS_DIR),
        "identity_guard_env": qoder_identity_guard.env_override(),
        "limits": qoder_settings.limits_data(r.ACCOUNTS_DIR),
        "web_tools": r.web_tools_enabled(),
        **r.web_tools_settings_view(),
        "tool_echo_mode": r.tool_echo_mode(),
        "tool_echo_mode_env": (os.environ.get("QD_TOOL_ECHO_MODE") or "").strip().lower(),
        "anthropic_thinking": r.anthropic_thinking_mode(),
        "anthropic_thinking_env": (os.environ.get("QD_ANTHROPIC_THINKING") or "").strip().lower(),
        "team_max_concurrency": r._team_max_concurrency(),
        "team_max_concurrency_setting": qoder_settings.team_max_concurrency(r.ACCOUNTS_DIR),
        "team_max_concurrency_env": qoder_settings.team_max_concurrency_env()[1],
        "model_context": r._model_context_snapshot(),
        "web_tools_rounds": r.WEB_TOOLS_MAX_ROUNDS,
        "accounts_dir": r.ACCOUNTS_DIR,
        "usage_dir": r.USAGE_DIR,
        "log_dir": r.LOG_DIR,
        "settings_file": qoder_settings.settings_path(r.ACCOUNTS_DIR),
        "version": r.VERSION,
        "shutdown": r.shutdown_plan_info(),
    }


def current_account(rt=None):
    """Account used for display purposes (health / usage summaries)."""
    r = get_runtime(rt)
    return r.POOL.representative() if r.POOL else None
