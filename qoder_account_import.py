"""Local desktop credential scanner and bulk account import/export normalizer.

Extracted from qoder_accounts.py. All symbols remain re-exported on
qoder_accounts for full backward compatibility and monkeypatch transparency.
"""
import base64
import json
import os
from pathlib import Path
import re
import sys
import time
import uuid


def _a():
    mod = sys.modules.get("qoder_accounts")
    if mod is None:
        import qoder_accounts as mod
    return mod


def _ax(name, fallback):
    mod = sys.modules.get("qoder_accounts")
    if mod is not None and hasattr(mod, name):
        return getattr(mod, name)
    return fallback


def _human_delta(*args, **kwargs):
    return _a()._human_delta(*args, **kwargs)

def _parse_rfc3339_epoch(*args, **kwargs):
    return _a()._parse_rfc3339_epoch(*args, **kwargs)

def add_to_pool(*args, **kwargs):
    return _a().add_to_pool(*args, **kwargs)

def cli_auth_dirs(*args, **kwargs):
    return _a().cli_auth_dirs(*args, **kwargs)

def detect_realm_from_domain(*args, **kwargs):
    return _a().detect_realm_from_domain(*args, **kwargs)

def get_realm_config(*args, **kwargs):
    return _a().get_realm_config(*args, **kwargs)

def is_reserved_account_uid(*args, **kwargs):
    return _a().is_reserved_account_uid(*args, **kwargs)

def normalize_epoch(*args, **kwargs):
    return _a().normalize_epoch(*args, **kwargs)

def normalize_vpc_override(*args, **kwargs):
    return _a().normalize_vpc_override(*args, **kwargs)

def realm_config_for(*args, **kwargs):
    return _a().realm_config_for(*args, **kwargs)


# ---------------------------------------------------------------------------
# 本机已登录凭证的只读探测与导入（与 wb 网关的桌面扫描同构，双区都支持）
#
# 两类官方存储：
#   1. 桌面 App（Electron）： %APPDATA%\com.qoder[.cn].app.stable\auth.v1.dat
#      布局 "v10" + AES-256-GCM；密钥在同目录 Local State 的
#      os_crypt.encrypted_key（DPAPI 保护）-> 剥 "DPAPI" 前缀 -> DPAPI 解出。
#      明文 schema: {schemaVersion, token(dt-), refreshToken(drt-), expiresAt,
#                    user:{id,name,email,...}}
#   2. CLI/官方客户端： ~/.qoder[.cn]/.auth/user[.{profile}]
#      AES-128-CBC key=iv=machine_id 前 16 字符，标准 Base64（strict padding）；
#      明文 UserInfo JSON（或明文以 "{" 开头的兼容形态）。
# 扫描全程只读；看板两步确认后才写入网关账号池。
# ---------------------------------------------------------------------------
def _read_chromium_os_crypt_key(app_dir):
    """Local State.os_crypt.encrypted_key -> DPAPI 解出的 32 字节 AES key。"""
    import base64 as _b64
    from qoder_sign import dpapi_unprotect
    p = os.path.join(app_dir, "Local State")
    with open(p, encoding="utf-8") as fh:
        state = json.load(fh)
    ek = (state.get("os_crypt") or {}).get("encrypted_key")
    if not ek:
        raise RuntimeError("Local State has no os_crypt.encrypted_key")
    blob = _b64.b64decode(ek)
    if blob[:5] != b"DPAPI":
        raise RuntimeError("unexpected encrypted_key header %r" % blob[:5])
    return dpapi_unprotect(blob[5:])


def _roaming_app_dir(cfg):
    base = os.environ.get("APPDATA") or os.path.join(
        os.path.expanduser("~"), "AppData", "Roaming")
    return os.path.join(base, cfg["app_dir"])


def _load_app_auth(realm, path=None):
    """解出桌面 App auth.v1.dat；终端导入用所选文件同目录的 Local State。"""
    from qoder_sign import chromium_decrypt_v10
    cfg = get_realm_config(realm)
    app_dir = os.path.dirname(path) if path else _roaming_app_dir(cfg)
    key = _read_chromium_os_crypt_key(app_dir)
    with open(path or os.path.join(app_dir, "auth.v1.dat"), "rb") as fh:
        blob = fh.read()
    plain = chromium_decrypt_v10(blob, key)
    data = json.loads(plain.decode("utf-8"))
    if not isinstance(data, dict) or not data.get("token"):
        raise RuntimeError("auth.v1.dat has unexpected schema")
    return data


def _load_cli_user(realm, path, machine_key):
    """解 CLI 端 ~/.qoder*/.auth/user（AES-128-CBC）或明文兼容形态。"""
    from qoder_sign import aes_cbc_decrypt
    with open(path, encoding="utf-8") as fh:
        raw = fh.read().strip()
    if raw.startswith("{"):
        return json.loads(raw)
    key = (machine_key or "")[:16].encode("utf-8")
    if len(key) != 16:
        raise RuntimeError("machine_id shorter than 16 bytes")
    pt = aes_cbc_decrypt(base64.b64decode(raw), key, key)
    return json.loads(pt.decode("utf-8"))


def _scan_cli_auth_dirs(realm):
    """Only public and explicitly configured instance paths, never all home dirs."""
    directories = list(cli_auth_dirs(realm))
    pool = getattr(_a(), "_ACTIVE_POOL", None)
    if realm == "cn" and pool is not None:
        with pool._lock:
            instances = {a.vpc_endpoint for a in pool.accounts
                         if a.realm == "cn" and a.vpc_endpoint}
        for instance in sorted(instances):
            for directory in cli_auth_dirs(realm, instance):
                if directory not in directories:
                    directories.append(directory)
    return directories


def _cli_path_vpc(realm, directory):
    root = os.path.join(os.path.expanduser("~"), get_realm_config(realm)["home_dir"])
    relative = Path(os.path.relpath(directory, root)).parts
    if realm == "cn" and len(relative) == 3 and relative[0] == ".vpc" and relative[2] == ".auth":
        return normalize_vpc_override(relative[1])
    return None


def scan_desktop_credentials():
    """只读探测本机双区已登录凭证。返回候选列表（不含任何明文令牌）。"""
    _load_app_auth = _ax("_load_app_auth", globals()["_load_app_auth"])
    found = []
    for realm in ("intl", "cn"):
        cfg = get_realm_config(realm)
        # 1) 桌面 App (auth.v1.dat)
        item = {
            "kind": "app",
            "path": os.path.join(_roaming_app_dir(cfg), "auth.v1.dat"),
            "file": "auth.v1.dat",
            "realm": realm,
            "realmName": cfg["name"],
            "domain": cfg["domain"],
            "readable": False,
            "valid": False,
            "uid": "",
            "nickname": "",
            "expiresAt": 0,
            "error": "",
        }
        try:
            data = _load_app_auth(realm)
            user = data.get("user") or {}
            item["readable"] = True
            exp = normalize_epoch(data.get("expiresAt")) or 0
            if not exp and data.get("token"):
                # expiresAt 是 RFC3339 -> normalize_epoch 处理不了，单独按 UTC 解析
                exp = _parse_rfc3339_epoch(data.get("expiresAt"))
            token_prefix = str(data.get("token") or "")[:3]
            item.update({
                "valid": token_prefix == "dt-" or bool(data.get("refreshToken")),
                "uid": str(user.get("id") or ""),
                "nickname": str(user.get("name") or ""),
                "expiresAt": exp,
                "expiresIn": _human_delta(exp - time.time()) if exp else None,
            })
        except FileNotFoundError:
            item["error"] = "not found (未登录或未安装该版本客户端)"
        except Exception as exc:
            item["error"] = str(exc)
        found.append(item)

        # 2) CLI 端 user / user.{profile}（含 VPC 实例专属目录）
        for auth_dir in _scan_cli_auth_dirs(realm):
            if not os.path.isdir(auth_dir):
                continue
            path_vpc = _cli_path_vpc(realm, auth_dir)
            cli_cfg = realm_config_for(realm, path_vpc)
            machine_key = ""
            try:
                with open(os.path.join(auth_dir, "machine_id"),
                          encoding="utf-8") as fh:
                    machine_key = fh.read().strip()
            except Exception:
                pass
            try:
                names = [n for n in os.listdir(auth_dir)
                         if n == "user" or n.startswith("user.")]
            except Exception:
                names = []
            for n in names:
                p = os.path.join(auth_dir, n)
                cli_item = {
                    "kind": "cli",
                    "path": p,
                    "file": n,
                    "realm": realm,
                    "realmName": cfg["name"],
                    "domain": cli_cfg["domain"],
                    "vpcEndpoint": path_vpc,
                    "readable": False,
                    "valid": False,
                    "uid": "",
                    "nickname": "",
                    "expiresAt": 0,
                    "error": "",
                }
                try:
                    data = _load_cli_user(realm, p, machine_key)
                    token = str(data.get("access_token") or "")
                    cli_item["readable"] = True
                    exp = normalize_epoch(data.get("expire_time"))
                    cli_item.update({
                        "valid": token.startswith(("dt-", "jt-")),
                        "uid": str(data.get("uid") or ""),
                        "nickname": str(data.get("name") or ""),
                        "expiresAt": exp,
                        "expiresIn": _human_delta(exp - time.time()) if exp else None,
                    })
                except Exception as exc:
                    cli_item["error"] = str(exc)
                found.append(cli_item)
    return found


def import_desktop_credential(path=None, realm=None):
    """Only import valid candidates returned by the server-side scanner."""
    _import_scanned_desktop_credential = _ax("_import_scanned_desktop_credential", globals()["_import_scanned_desktop_credential"])
    scan_desktop_credentials = _ax("scan_desktop_credentials", globals()["scan_desktop_credentials"])
    if path is not None and (not isinstance(path, str) or not path or "\x00" in path):
        raise ValueError("select a credential found by the server scanner")
    candidates = [item for item in scan_desktop_credentials() if item.get("valid")]
    if path is None:
        imported, errors = [], []
        for item in candidates:
            try:
                imported.append(_import_scanned_desktop_credential(item))
            except Exception as exc:
                errors.append("%s/%s: %s" % (item["realm"], item["file"], exc))
        if errors:
            raise RuntimeError("; ".join(errors[:3]))
        return imported

    # Compare by path, but open the server-discovered path, never the input.
    def path_key(value):
        return os.path.normcase(os.path.abspath(value))

    wanted = path_key(path)
    for item in candidates:
        if path_key(item["path"]) == wanted:
            if realm is not None and realm != item["realm"]:
                break
            return _import_scanned_desktop_credential(item)
    raise ValueError("select a credential found by the server scanner")


def import_local_credential_file(path, realm, kind="cli"):
    """Terminal-only custom file import, intentionally never called by HTTP."""
    if realm not in _a().REALM_CONFIGS or kind not in ("app", "cli"):
        raise ValueError("choose a valid credential format and realm")
    if not path or path.startswith(("//", "\\")) or "://" in path:
        raise ValueError("choose a regular file on the gateway filesystem")
    path = Path(path).expanduser().resolve(strict=True)
    if os.name == "nt":
        import ctypes
        if not re.fullmatch(r"[A-Za-z]:\\", path.anchor) or ctypes.windll.kernel32.GetDriveTypeW(path.anchor) == 4:
            raise ValueError("network drives and UNC paths are not supported")
    if not path.is_file():
        raise ValueError("credential path must name a regular file")
    # VPC identity comes from the configured scanner or explicit account
    # settings, not from the name of an arbitrary local directory.
    return _import_desktop_file(str(path), realm, kind, None, custom=True)


def _import_scanned_desktop_credential(item):
    return _import_desktop_file(item["path"], item["realm"], item["kind"], item.get("vpcEndpoint"))


def _import_desktop_file(path, target_realm, kind, imported_vpc, *, custom=False):
    _load_app_auth = _ax("_load_app_auth", globals()["_load_app_auth"])
    cfg = realm_config_for(target_realm, imported_vpc)
    if custom:
        companion_name = "Local State" if kind == "app" else "machine_id"
        companion = Path(path).with_name(companion_name)
        if companion.is_symlink() or (companion.exists() and not companion.is_file()):
            raise ValueError("credential companion must be a regular file in the same directory")

    token = refresh = ""
    uid = nickname = ""
    user_type = _a().DEFAULT_USER_TYPE
    org_id = org_name = ""
    exp = 0
    if kind == "app":
        data = _load_app_auth(target_realm, path=path) if custom else _load_app_auth(target_realm)
        token = str(data.get("token") or "")
        refresh = str(data.get("refreshToken") or "")
        user = data.get("user") or {}
        uid = str(user.get("id") or "")
        nickname = str(user.get("name") or "")
        user_type = (str(user.get("user_type") or user.get("userType") or "")
                     or _a().DEFAULT_USER_TYPE)
        org_id = str(user.get("organization_id")
                     or user.get("organizationId") or "")
        org_name = str(user.get("organization_name")
                       or user.get("organizationName") or "")
        exp = normalize_epoch(data.get("expiresAt")) or _parse_rfc3339_epoch(data.get("expiresAt"))
    else:
        auth_dir = os.path.dirname(path)
        machine_key = ""
        try:
            with open(os.path.join(auth_dir, "machine_id"),
                      encoding="utf-8") as fh:
                machine_key = fh.read().strip()
        except Exception:
            pass
        data = _load_cli_user(target_realm, path, machine_key)
        token = str(data.get("access_token") or "")
        refresh = str(data.get("refresh_token") or "")
        uid = str(data.get("uid") or "")
        nickname = str(data.get("name") or "")
        user_type = (str(data.get("user_type") or data.get("userType") or "")
                     or _a().DEFAULT_USER_TYPE)
        org_id = str(data.get("organization_id")
                     or data.get("organizationId") or "")
        org_name = str(data.get("organization_name")
                       or data.get("organizationName") or "")
        exp = normalize_epoch(data.get("expire_time"))

    if not token:
        raise RuntimeError("credential has no access token")
    if not uid:
        uid = "d-" + uuid.uuid4().hex[:24]
    account = _a().Account({
        "uid": uid,
        "nickname": nickname or uid[:8],
        "domain": cfg["domain"],
        "realm": target_realm,
        "vpcEndpoint": imported_vpc,
        "platform": "CLI",
        "accessToken": token,
        "refreshToken": refresh,
        "expiresAt": exp or (int(time.time()) + 30 * 86400),
        "source": "desktop-app",
        "enabled": True,
        "userType": user_type,
        "organizationId": org_id,
        "organizationName": org_name,
    })
    return add_to_pool(account)


# ---------------------------------------------------------------------------
# 导入 / 导出（与 WorkBuddy 网关同构的文档格式）
# ---------------------------------------------------------------------------
EXPORT_FORMAT = "qoder-accounts"
EXPORT_VERSION = 1


def account_to_export(account):
    data = account.to_dict()
    data.pop("path", None)
    return data


# Metadata exports use an allowlist: arbitrary notes and upstream response
# objects must not become part of a credential-free inventory.
_EXPORT_METADATA_FIELDS = ("uid", "nickname", "group", "domain", "realm",
                           "vpcEndpoint", "platform", "expiresAt", "addedAt", "source", "enabled")


def build_export_document(accounts, realm=None, include_secrets=False, uids=None):
    wanted = None
    if uids is not None:
        wanted = {str(u) for u in uids}
    rows = []
    for account in accounts:
        if realm and account.realm != realm:
            continue
        if wanted is not None and account.uid not in wanted:
            continue
        row = account_to_export(account)
        rows.append(row if include_secrets else
                    {key: row[key] for key in _EXPORT_METADATA_FIELDS if key in row})
    return {
        "format": EXPORT_FORMAT,
        "version": EXPORT_VERSION,
        "exportedAt": time.strftime("%Y-%m-%d %H:%M:%S"),
        "count": len(rows),
        "accounts": rows,
    }


def _coerce_account_rows(blob):
    """把任意受支持的容器规整成账号 dict 列表。返回 (rows, error)。"""
    if isinstance(blob, list):
        rows = blob
    elif isinstance(blob, dict) and isinstance(blob.get("accounts"), list):
        rows = blob["accounts"]
    elif isinstance(blob, dict):
        looks_like_account = (
            blob.get("accessToken")
            or isinstance(blob.get("auth"), dict)
            or isinstance(blob.get("account"), dict)
        )
        if not looks_like_account:
            keys = ", ".join(sorted(blob.keys())[:6]) or "none"
            return [], ("not an account document (expected an accounts array, "
                        "a list, or an account object; got keys: %s)" % keys)
        rows = [blob]
    else:
        return [], "expected an object or a list of accounts"

    out = []
    for index, row in enumerate(rows):
        if not isinstance(row, dict):
            return [], "account #%d is not an object" % (index + 1)
        out.append(row)
    if not out:
        return [], "no accounts found in the document"
    return out, ""


def normalize_import_account(row, realm=None, group=None):
    """Compatibility spelling for import callers."""
    return normalise_import_row(row, realm=realm, group=group)


def normalise_import_row(row, realm=None, group=None):
    """把一行导入数据规整成 Account kwargs；无可用凭证时 raise ValueError。

    运行期字段（cooldownUntil/lastError/credits/lastCheckin/plan）不随导入采信：
    返回值只构造凭证与身份字段，运行期状态一律重置或缺失（白名单构造）。
    """
    auth = row.get("auth") if isinstance(row.get("auth"), dict) else None
    profile = row.get("account") if isinstance(row.get("account"), dict) else None

    def pick(key, default=None):
        for layer in (row, auth, profile):
            if isinstance(layer, dict) and layer.get(key) not in (None, ""):
                return layer.get(key)
        return default

    token = str(pick("accessToken") or "").strip()
    if not token:
        raise ValueError("no accessToken")
    refresh_tok = str(pick("refreshToken") or "")
    personal_tok = str(pick("personalToken") or "")
    from qoder_sign import DPAPI_SECRET_PREFIX
    for _fname, _fval in (("accessToken", token), ("refreshToken", refresh_tok),
                          ("personalToken", personal_tok)):
        if _fval.startswith(DPAPI_SECRET_PREFIX):
            raise ValueError("%s cannot use local DPAPI encrypted format on import" % _fname)
    detected = str(realm or pick("realm") or "").strip().lower()
    if detected not in ("cn", "intl"):
        detected = detect_realm_from_domain(pick("domain"))
    endpoint = None
    for layer in (row, auth, profile):
        if isinstance(layer, dict) and "vpcEndpoint" in layer:
            endpoint = normalize_vpc_override(layer["vpcEndpoint"])
            break
    else:
        domain = str(pick("domain") or "")
        if detected == "cn" and domain.lower().endswith("." + _a().VPC_DOMAIN_SUFFIX):
            endpoint = normalize_vpc_override(domain)
    cfg = realm_config_for(detected, endpoint)
    raw_uid = str(pick("uid") or "").strip()
    uid = re.sub(r"[^A-Za-z0-9_-]", "_", raw_uid).strip("_ ")
    if not uid:
        uid = "p-" + uuid.uuid4().hex[:24]
    elif is_reserved_account_uid(uid):
        # issue #131-4：第三方账号文档可能带这种记录；明确拒绝，
        # 而不是静默改名（改名会让用户以为导入成功却多出一个假号）。
        raise ValueError("uid %r is reserved by system files; rename the "
                         "record before importing" % uid)
    exp = normalize_epoch(pick("expiresAt"))
    if not exp:
        exp = int(time.time()) + 3600
    return {
        "uid": uid,
        "nickname": str(pick("nickname") or ""),
        "group": str(group if group is not None else pick("group") or "").strip(),
        "domain": cfg["domain"],
        "realm": detected,
        "vpcEndpoint": endpoint,
        "platform": str(pick("platform") or "CLI"),
        "accessToken": token,
        "refreshToken": refresh_tok,
        "personalToken": personal_tok,
        "expiresAt": exp,
        "source": "import",
        "enabled": True,
        "userType": str(pick("userType") or "") or _a().DEFAULT_USER_TYPE,
        "organizationId": str(pick("organizationId") or ""),
        "organizationName": str(pick("organizationName") or ""),
        "lastError": "",
        "cooldownUntil": 0.0,
        "proxyUrl": str(pick("proxyUrl") or "").strip(),
    }


def encrypt_accounts_in_dir(directory):
    """用 Windows DPAPI 原地加密 accounts/ 下所有账号文件的凭证字段，返回处理数。"""
    if os.name != "nt":
        raise OSError("Windows DPAPI credential encryption is only available on Windows")
    pool = _a().AccountPool(directory)
    pool.load()
    count = 0
    for acc in pool.accounts:
        acc.save(directory, encrypt=True)
        count += 1
    return count


def decrypt_accounts_in_dir(directory):
    """将 accounts/ 下 DPAPI 加密的账号文件还原为明文（便于跨机迁移），返回处理数。"""
    pool = _a().AccountPool(directory)
    pool.load()
    count = 0
    for acc in pool.accounts:
        acc.save(directory, encrypt=False)
        count += 1
    return count
