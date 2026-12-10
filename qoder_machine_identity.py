"""Native desktop/CLI machine identity, UMID bridge invocation, and disk identity cache.

Extracted from qoder_accounts.py (#12, #18). All symbols remain re-exported on
qoder_accounts for full backward compatibility and monkeypatch transparency.
"""
import json
import os
import sys
import tempfile
import threading
import time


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


def vm_status(*args, **kwargs):
    return _a().vm_status(*args, **kwargs)


# ---------------------------------------------------------------------------
# 官方桌面端原生风控身份（activity/campaign 列表按它过滤，必须是"真"身份）
# ---------------------------------------------------------------------------
# 官方客户端在调用活动平台前，会 spawn 自己的原生桥取机器身份：
#     <install>/resources/umid/runtime-info[.exe] <0|3> [--account-stdin]
#     stdin: {"account": <uid>}\n（仅 darwin/win32）   stdout: {"machineToken","machineType","machineCode",...}
# 服务端**按这些值过滤设备定向活动**：派生的假身份不会报错，但活动列表里
# 会静默少掉"每日领取 100 Credits"这类条目（实测：换用原生身份后立刻出现
# CLAIMABLE 活动）。因此网关优先调用同一个官方二进制取真值，失败才回退派生值。
# 原生身份缓存：组件的输出由**种子文件** $HOME/.config/.locale_cfg 决定——
# 同一种子下重复调用返回同一个身份（#18 实测：69 分钟 24 次采样不变），
# 换身份只能靠"清种子 + 重调组件"（见 _purge_identity_seed）。旧身份长期被
# 服务端接受（实测复用 25s+ 依然 showCampaign=true），真正的成本是每次调
# 组件要跑约 3.7 秒的官方二进制。因此做长缓存（30 分钟）+ 落盘缓存，并用
# "列表被判为未认可时清种子换新身份重试一次"兜底自愈。
# 注意：身份是**机器级**的（不同账号/不存在的账号 id 都返回同一份），
# 因此按区域缓存即可，同一台机器上的多个账号共用是正确的。
NATIVE_IDENTITY_TTL = 1800
# 首次落盘前的**自适应**多数表决（#18 补充：组件的 VM 判定会抖到另一分支
# KVM/13 ↔ Docker/50——报告者实测 1.56%，本机复现 10.29%；单次采样会把用户
# 永久固定到少数派）。先投 IDENTITY_VOTE_ROUNDS 次：全一致直接采纳；出现
# 分歧再补 IDENTITY_VOTE_EXTEND_ROUNDS 次（上限 5，首次延迟有界）。
# 轮数按**最坏抖动率**选：10% 抖动下 3 轮误判≈2.7%，自适应到 5 轮≈0.85%。
# 表决只在"首次无可用缓存"这一次发生；可用 QD_MACHINE_IDENTITY_VOTE=0 关闭。
IDENTITY_VOTE_ROUNDS = 3
IDENTITY_VOTE_EXTEND_ROUNDS = 2
# machine_identity_source（及 campaigns().identity）的合法取值只有两种：
#   "runtime-info" —— runtime-info.exe 原生桥给出真身份（native_machine_identity）
#   "derived"      —— 无原生桥时的派生回退（desktop_headers）
# 生产端一律使用本常量。历史上消费端（campaigns() 自愈条件）误写为 "native"，
# 与生产端字面量不一致导致该分支永不命中（口径分裂 bug，已修）；"native" 仅
# 作为历史/测试桩别名在消费端兼容，不得作为新的生产端取值。
MACHINE_IDENTITY_NATIVE = "runtime-info"
# desktop_headers() 本次实际是否携带 cosy-machine* 机器头（与"身份来源"
# machine_identity_source 是两个正交维度，勿混用）：
#   "native"  —— 本次发送了原生桥给出的全套六头
#   "omitted" —— 本次未发送任何 cosy-machine* 头（无原生桥时的正确行为；
#                issue #10 修复前会发派生假头，实测会被服务端整条过滤活动）
MACHINE_HEADERS_NATIVE = "native"
MACHINE_HEADERS_OMITTED = "omitted"
_NATIVE_IDENT_LOCK = threading.RLock()
_native_exe_cache = {}
_native_ident_cache = {}


def _localappdata():
    return os.environ.get("LOCALAPPDATA") or os.path.join(
        os.path.expanduser("~"), "AppData", "Local")


def _read_ini(path, key):
    """读 launcher 的 state.ini（UTF-8 或 UTF-16），返回 key=value 的 value。"""
    try:
        with open(path, "rb") as fh:
            raw = fh.read()
    except Exception:
        return ""
    for enc in ("utf-8-sig", "utf-16"):
        try:
            text = raw.decode(enc)
        except Exception:
            continue
        for line in text.splitlines():
            line = line.strip()
            if line.lower().startswith(key.lower() + "="):
                return line.split("=", 1)[1].strip()
    return ""


def desktop_install_dir(realm):
    """桌面端安装目录（Windows / macOS / Linux 全平台；找不到返回空串）。"""
    _localappdata = _ax("_localappdata", globals()["_localappdata"])
    # CN 与 INTL 严格隔离，避免 CN 账号误落到国际版 Programs\Qoder 调用跨区原生桥。
    names = ("Qoder CN", "QoderCN") if realm == "cn" else ("Qoder",)
    if os.name == "nt":
        base = _localappdata()
        for name in names:
            for launcher in ("%s Launcher" % name, "Launcher"):
                ini = os.path.join(base, name, launcher, "state.ini")
                if os.path.isfile(ini):
                    d = _read_ini(ini, "installDir")
                    if d and os.path.isdir(d):
                        return d
        for name in names:
            for root in (os.path.join(base, "Programs"),
                         os.environ.get("ProgramFiles") or ""):
                if not root:
                    continue
                d = os.path.join(root, name)
                if os.path.isdir(d):
                    return d
    elif sys.platform == "darwin":
        home_apps = os.path.join(os.path.expanduser("~"), "Applications")
        for app_root in ("/Applications", home_apps):
            for name in names:
                d = os.path.join(app_root, "%s.app" % name, "Contents")
                if os.path.isdir(d):
                    return d
    else:
        for name in names:
            for cand in ("/opt/%s" % name, "/usr/share/%s" % name.lower()):
                if os.path.isdir(cand):
                    return cand
    return ""


def _cli_umid_candidates(realm, home_dir=None):
    """扫描官方 Qoder CLI 自动释放的 UMID 二进制目录（~/.qoder/.bin/umid-*）。

    按修改时间倒序返回匹配目录列表，确保纯 CLI 机器（未装桌面端）同样能定位
    官方 runtime-info[.exe]。
    """
    home = home_dir or os.path.expanduser("~")
    sub_homes = (".qoder-cn", ".qoder") if realm == "cn" else (".qoder",)
    dirs = []
    for sh in sub_homes:
        bin_dir = os.path.join(home, sh, ".bin")
        if not os.path.isdir(bin_dir):
            continue
        try:
            entries = os.listdir(bin_dir)
        except OSError:
            continue
        for name in entries:
            if not name.startswith("umid-"):
                continue
            full = os.path.join(bin_dir, name)
            if os.path.isdir(full):
                try:
                    mt = os.path.getmtime(full)
                except OSError:
                    mt = 0.0
                dirs.append((mt, full))
    dirs.sort(key=lambda item: item[0], reverse=True)
    return [d for _, d in dirs]


def read_cli_umid_cache(realm="intl", home_dir=None):
    """纯文件只读：读取官方 Qoder CLI 本机缓存的 umid-cache.json 与 installation_id。

    不启动任何子进程；字段不全或文件缺失返回 {}。
    返回字段：machineToken / machineType / machineCode / machineId / environment / source。
    """
    home = home_dir or os.path.expanduser("~")
    sub = ".qoder-cn" if realm == "cn" else ".qoder"
    base = os.path.join(home, sub)
    cache_path = os.path.join(base, "umid-cache.json")
    try:
        with open(cache_path, encoding="utf-8") as fh:
            doc = json.load(fh)
    except Exception:
        return {}
    if not isinstance(doc, dict):
        return {}
    info = doc.get("info")
    if not isinstance(info, dict):
        return {}
    token = str(info.get("machineToken") or "").strip()
    mtype = str(info.get("machineType") or "").strip()
    code = str(info.get("machineCode") or "").strip()
    if not (token and mtype and code):
        return {}
    machine_id = ""
    inst_path = os.path.join(base, "installation_id")
    try:
        with open(inst_path, encoding="utf-8") as fh:
            cand_id = fh.read(128).strip()
        if len(cand_id) == 36 and cand_id.count("-") == 4:
            machine_id = cand_id
    except Exception:
        pass
    vm_info = info.get("vmInfo") if isinstance(info.get("vmInfo"), dict) else {}
    return {
        "machineToken": token,
        "machineType": mtype,
        "machineCode": code,
        "machineId": machine_id,
        "vm": bool(vm_info.get("isVm")),
        "vm_info": vm_info,
        "environment": str(doc.get("environment") if doc.get("environment") is not None else ""),
        "source": "cli-umid-cache",
    }


def runtime_info_exe(realm):
    """定位 runtime-info 原生风控身份桥；找不到返回空串。

    查找顺序（先桌面客户端，再官方 CLI 释放目录，最后提取目录）：
      1. <桌面客户端安装目录>/{resources,Resources}/umid/runtime-info[.exe]；
      2. 官方 CLI 释放目录 ~/.qoder/.bin/umid-*（CN 优先 ~/.qoder-cn/.bin/umid-*）；
      3. 提取目录 $QD_UMID_DIR、<repo>/umid：
         - Windows：runtime-info.exe（需同目录存在 sgsdk.dll）；
         - POSIX：runtime-info（由 _install_umid.py 提取）。

    可用 QD_NATIVE_IDENTITY=0 关闭（测试/受限环境不希望拉起客户端二进制时）。
    """
    if (os.environ.get("QD_NATIVE_IDENTITY") or "1").strip() in ("0", "false", "no"):
        return ""
    with _NATIVE_IDENT_LOCK:
        if realm in _native_exe_cache:
            return _native_exe_cache[realm]
    found = ""
    inst_dir = desktop_install_dir(realm)
    if inst_dir:
        exe_names = ("runtime-info.exe",) if os.name == "nt" else ("runtime-info",)
        for res_sub in ("resources", "Resources"):
            root = os.path.join(inst_dir, res_sub, "umid")
            for exe_name in exe_names:
                cand = os.path.join(root, exe_name)
                if os.path.isfile(cand):
                    found = cand
                    break
            if found:
                break
    if not found:
        extracted = list(_cli_umid_candidates(realm))
        umid_dir = (os.environ.get("QD_UMID_DIR") or "").strip()
        if umid_dir:
            extracted.append(umid_dir)
        extracted.append(os.path.join(
            os.path.dirname(os.path.abspath(__file__)), "umid"))
        if os.name == "nt":
            for root in extracted:
                cand = os.path.join(root, "runtime-info.exe")
                dll = os.path.join(root, "sgsdk.dll")
                if os.path.isfile(cand) and os.path.isfile(dll):
                    found = cand
                    break
        else:
            for root in extracted:
                cand = os.path.join(root, "runtime-info")
                if os.path.isfile(cand):
                    found = cand
                    break
    with _NATIVE_IDENT_LOCK:
        _native_exe_cache[realm] = found
    return found


# ---------------------------------------------------------------------------
# 原生桥执行失败的一次性提示（issue #12）
# ---------------------------------------------------------------------------
# 「组件不存在」（runtime_info_exe 返回空串）是正常降级、保持静默；「组件在但
# 执行失败」在子进程 exec 阶段才暴露（典型：alpine 缺 glibc loader / libstdc++，
# 报 FileNotFoundError: /lib64/ld-linux-x86-64.so.2），过去被静默吞掉后只剩
# 「身份退化为 derived」，最容易被误诊成路径没配好。同类失败同进程只提示一次，
# 避免批量签到/巡检时刷屏。
_runtime_info_warned = set()


def _runtime_info_warn(category, message):
    """把原生桥失败按类别提示到 stderr（同一类别进程内只打一次）。"""
    if category in _runtime_info_warned:
        return
    _runtime_info_warned.add(category)
    try:
        print("[runtime-info] %s" % message, file=sys.stderr)
    except Exception:
        pass


def _runtime_info_env(realm):
    """返回传给 runtime-info 的环境码：国内版 ONLINE="0"，国际版 US_ONLINE="3"。

    对齐官方桌面端 0.4.8 主进程（`region === "global" ? 3 : 0`）：这份身份只用于
    桌面端同款的活动请求头，所以跟桌面端走；官方 CLI 国际版传的是 SINGAPORE=4。
    可用 QD_RUNTIME_INFO_ENV 覆盖。"""
    default = "3" if realm == "intl" else "0"
    return (os.environ.get("QD_RUNTIME_INFO_ENV") or default).strip() or default


def run_runtime_info(realm, account_id=""):
    """调用 runtime-info 原生桥，返回其 JSON（失败返回 {}）。

    调用契约对齐官方桌面端 0.4.8 / CLI 1.1.75：argv 为按区域的数字环境码（见
    _runtime_info_env）；
    仅 darwin / win32 且有 account_id 时附带 --account-stdin，stdin 为
    `{"account": <uid>}\\n`，其余情况 stdin 直接 EOF。

    account 为空串同样可用：机器身份是机器级的，活动平台之外（如虚拟化体检）
    不需要账号上下文。

    失败可见性（issue #12）：「组件不存在」（runtime_info_exe 返回空串）保持
    静默；「组件在但执行失败」（缺 glibc loader / libstdc++、执行位丢失、输出
    异常等）会把底层异常打一次到 stderr——两种情况都照旧返回 {} 供上层回退。
    """
    runtime_info_exe = _ax("runtime_info_exe", globals()["runtime_info_exe"])
    exe = runtime_info_exe(realm)
    if not exe:
        return {}
    cmd = [exe, _runtime_info_env(realm)]
    stdin_bytes = b""
    if sys.platform in ("darwin", "win32") and account_id:
        cmd.append("--account-stdin")
        stdin_bytes = (json.dumps({"account": account_id}, separators=(",", ":"))
                       + "\n").encode("utf-8")
    try:
        import subprocess
        proc = subprocess.run(
            cmd, input=stdin_bytes,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=25,
            cwd=os.path.dirname(exe))
        out = proc.stdout.decode("utf-8", "replace").strip()
        if out:
            return json.loads(out.split("\n", 1)[0])
        _runtime_info_warn(
            "empty-output",
            "%s 运行结束但没有输出（exit=%s），身份将退化为 derived"
            % (exe, proc.returncode))
    except OSError as exc:
        # 文件存在但 exec 失败：FileNotFoundError 缺的通常不是组件本身，而是它
        # 的动态 loader（glibc 的 /lib64/ld-linux-x86-64.so.2，alpine/musl 没有）；
        # 底层异常必须透出来，否则会被误读成「路径没配好」。
        _runtime_info_warn(
            "exec:" + type(exc).__name__,
            "无法执行 %s：%s: %s（组件存在但跑不起来；Docker/alpine 需要 "
            "gcompat libstdc++ libgcc 兼容层，见 docs/troubleshooting.md 已知限制）"
            % (exe, type(exc).__name__, exc))
    except Exception as exc:
        # 其它失败（超时 / 输出不是 JSON / 非 OSError 异常）
        _runtime_info_warn(
            "run:" + type(exc).__name__,
            "%s 调用失败：%s: %s" % (exe, type(exc).__name__, exc))
    return {}


_VM_CACHE_LOCK = threading.Lock()
_vm_cache = {}


def local_vm_status(realm=None, force=False):
    """本机虚拟化状态（**中文输出**）：看板与 _diag_campaign.py 共用。

    优先用官方风控桥的 vmInfo（官方客户端就是这么判的），桥不可用时退化为
    本机交叉校验（CPU 型号 / 系统制造商 / 虚拟化驱动文件）。结果缓存 300s。
    """
    run_runtime_info = _ax("run_runtime_info", globals()["run_runtime_info"])
    runtime_info_exe = _ax("runtime_info_exe", globals()["runtime_info_exe"])
    r = realm if realm in ("cn", "intl") else "cn"
    now = time.time()
    with _VM_CACHE_LOCK:
        hit = _vm_cache.get(r)
        if hit and not force and now - hit[0] < 300:
            return dict(hit[1])
    data = run_runtime_info(r)
    vm_info = data.get("vmInfo") if isinstance(data.get("vmInfo"), dict) else {}
    st = vm_status(bridge_vm_info=vm_info, bridge_available=bool(runtime_info_exe(r)))
    st["realm"] = r
    st["bridge_available"] = bool(runtime_info_exe(r))
    with _VM_CACHE_LOCK:
        _vm_cache[r] = (now, dict(st))
    return dict(st)


# ---------------------------------------------------------------------------
# 机器身份落盘缓存（issue #18：Docker 重建/升级容器后设备身份不变）
# ---------------------------------------------------------------------------
# 组件每次调用都会给出**新**身份——所以"调用后顺便更新缓存"等于没缓存。
# 本实现的纪律（设计 .team/00-IDENTITY-CACHE-DESIGN.md §9）：
#   · **缓存优先**：落盘命中就不调组件（「重建不换」的唯一来源）；
#   · 落盘只在两处写入：① 落盘没有该 realm 的可用记录（不存在 / 已按 TTL
#     失效 / 损坏）时取到的新身份；② 自愈路径（campaigns() 被判未认可后的
#     force 刷新）覆盖。其它路径一律不写，否则身份又会被自己刷掉。
#   · 失败回退：组件不可用时用落盘缓存（哪怕过期）——比 derived 假身份好。
_IDENTITY_CACHE_LOCK = threading.Lock()
_identity_cache_reuse_logged = set()     # 「复用缓存」INFO：每个 realm 一次
_identity_cache_corrupt_warned = False   # 「损坏/字段不全」WARN：进程内一次
_identity_cache_diff_warned = False      # 「与组件输出不一致」INFO：进程内一次
_identity_reset_done = False             # QD_MACHINE_IDENTITY_RESET 只消费一次


def machine_identity_cache_path():
    """机器身份落盘缓存路径：$ACCOUNTS_DIR/machine_identity.json（未设时用
    <repo>/accounts/machine_identity.json，与网关的账号目录一致）。"""
    base = (os.environ.get("ACCOUNTS_DIR") or "").strip()
    if not base:
        base = os.path.join(os.path.dirname(os.path.abspath(__file__)), "accounts")
    return os.path.join(base, "machine_identity.json")


def _identity_cache_enabled():
    """QD_MACHINE_IDENTITY_CACHE：auto/on（默认启用）/ off（关闭＝仅内存＝旧行为）。"""
    value = (os.environ.get("QD_MACHINE_IDENTITY_CACHE") or "auto").strip().lower()
    return value not in ("off", "0", "false", "no", "disable", "disabled")


def _identity_vote_enabled():
    """QD_MACHINE_IDENTITY_VOTE：默认开启；0/off 跳过首次表决（只调一次组件）。

    给"不在乎这 1~2% 抖动、想要最快首启"的用户——首启表决约需 3×组件耗时。
    """
    value = (os.environ.get("QD_MACHINE_IDENTITY_VOTE") or "1").strip().lower()
    return value not in ("off", "0", "false", "no", "disable", "disabled")


def _identity_cache_ttl():
    """QD_MACHINE_IDENTITY_CACHE_TTL：秒；0（默认）＝不过期。

    正数=到期后清组件种子并重取（**真的换出新身份**，见 _purge_identity_seed）
    ——这是设计 §3.3 的"定期轮换"开关；到期只是重新调组件、不换种子的话，
    同种子下会拿回同一个身份，开关等于没生效。
    """
    try:
        ttl = float(os.environ.get("QD_MACHINE_IDENTITY_CACHE_TTL") or 0)
    except (TypeError, ValueError):
        ttl = 0.0
    return max(0.0, ttl)


def _identity_cache_log(level, message):
    """缓存事件输出到 stderr；去重由各调用点的标记控制。"""
    try:
        print("[machine-identity] %s: %s" % (level, message), file=sys.stderr)
    except Exception:
        pass


def _identity_entry_to_ident(entry):
    """缓存条目 -> ident dict；字段不全/类型不对时返回 None（视为无缓存）。"""
    if not isinstance(entry, dict):
        return None
    token = str(entry.get("machineToken") or "").strip()
    mtype = str(entry.get("machineType") or "").strip()
    code = str(entry.get("machineCode") or "").strip()
    if not (token and mtype and code):
        return None
    vm_info = entry.get("vm_info") if isinstance(entry.get("vm_info"), dict) else {}
    return {"machineToken": token, "machineType": mtype, "machineCode": code,
            "vm": bool(entry.get("vm")),
            "vm_info": vm_info,
            "environment": str(entry.get("environment") or "").strip(),
            "source": str(entry.get("source") or MACHINE_IDENTITY_NATIVE)}


def _identity_entry_expired(entry, ttl, now):
    """按 TTL 判断条目是否过期（TTL=0 永不过期；cached_at 缺失视为过期）。"""
    if ttl <= 0:
        return False
    try:
        cached_at = float(entry.get("cached_at") or 0)
    except (TypeError, ValueError):
        return True
    return (now - cached_at) >= ttl


def _identity_cache_warn_corrupt(reason):
    """损坏/字段不全：WARN 一次（进程内），随后按"无缓存"重建。"""
    global _identity_cache_corrupt_warned
    if _identity_cache_corrupt_warned:
        return
    _identity_cache_corrupt_warned = True
    _identity_cache_log(
        "WARN", "machine identity cache unreadable (%s); regenerating" % reason)


def _read_identity_cache_doc():
    """读缓存文档；文件缺失返回空壳；损坏/结构异常返回空壳（并首次 WARN）。

    绝不抛异常——缓存损坏只降级为"无缓存"，不影响业务流程。
    """
    path = machine_identity_cache_path()
    try:
        with open(path, encoding="utf-8") as fh:
            doc = json.load(fh)
    except FileNotFoundError:
        return {"version": 1, "realm": {}}
    except Exception as exc:
        _identity_cache_warn_corrupt("%s: %s" % (type(exc).__name__, exc))
        return {"version": 1, "realm": {}}
    if not (isinstance(doc, dict) and isinstance(doc.get("realm"), dict)):
        _identity_cache_warn_corrupt("unexpected structure")
        return {"version": 1, "realm": {}}
    return doc


def _load_identity_cache(realm, now, allow_expired=False):
    """读落盘缓存；返回 ident dict 或 None（无 / 损坏 / 字段不全 / 环境不符 / 过期）。"""
    entry = (_read_identity_cache_doc().get("realm") or {}).get(realm)
    if entry is None:
        return None
    ident = _identity_entry_to_ident(entry)
    if ident is None:
        _identity_cache_warn_corrupt("missing fields")
        return None
    if not allow_expired:
        if ident.get("environment") != _runtime_info_env(realm):
            return None
        if _identity_entry_expired(entry, _identity_cache_ttl(), now):
            return None
    return ident


def _identity_cache_expired_entry_exists(realm, now):
    """落盘存在该 realm 的**有效条目**、但已按 TTL 过期（TTL 轮换路径专用）。

    用于区分"首次无缓存/损坏"与"TTL 到期"：只有后者才在重取前清组件种子
    （让"定期轮换"真的换出新身份，见 _purge_identity_seed）。
    """
    entry = (_read_identity_cache_doc().get("realm") or {}).get(realm)
    ident = _identity_entry_to_ident(entry) if entry is not None else None
    if ident is None or ident.get("environment") != _runtime_info_env(realm):
        return False
    return _identity_entry_expired(entry, _identity_cache_ttl(), now)


def _write_identity_cache_doc(doc):
    """原子写缓存文档（mkstemp 0600 临时文件 + os.replace）；失败静默返回 False。"""
    path = machine_identity_cache_path()
    parent = os.path.dirname(path) or "."
    tmp = None
    try:
        os.makedirs(parent, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".ident.", suffix=".tmp", dir=parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(doc, fh, ensure_ascii=False, indent=2)
        except Exception:
            try:
                os.close(fd)
            except OSError:
                pass
            raise
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, path)
        return True
    except OSError:
        if tmp:
            try:
                os.remove(tmp)
            except OSError:
                pass
        return False


def _save_identity_cache(realm, ident, force=False):
    """把身份写入落盘缓存（读-改-写 + 锁 + 原子替换）。

    返回 None = 采纳新值（已写盘）；返回 dict = 以磁盘既有值为准（并发防御：
    另一个实例刚写入未过期的缓存，见设计 §4②"keeping cached"）。
    """
    global _identity_cache_diff_warned
    expected_env = _runtime_info_env(realm)
    with _IDENTITY_CACHE_LOCK:
        doc = _read_identity_cache_doc()
        realms = doc.setdefault("realm", {})
        old_entry = realms.get(realm)
        old_ident = _identity_entry_to_ident(old_entry) if old_entry else None
        if (not force and old_ident is not None
                and old_ident.get("environment") == expected_env
                and not _identity_entry_expired(old_entry, _identity_cache_ttl(),
                                                time.time())
                and old_ident != ident):
            if not _identity_cache_diff_warned:
                _identity_cache_diff_warned = True
                _identity_cache_log(
                    "INFO",
                    "identity cache differs from fresh component output; keeping cached")
            return old_ident
        entry = dict(ident)
        entry["environment"] = expected_env
        entry["cached_at"] = time.time()
        realms[realm] = entry
        doc["version"] = 1
        _write_identity_cache_doc(doc)
        if force and old_ident is not None:
            _identity_cache_log(
                "WARN",
                "machine identity refreshed after upstream rejection (cache updated) — %s"
                % realm)
        return None


def _purge_identity_seed():
    """删除组件的身份种子 $HOME/.config/.locale_cfg；缺失即忽略、异常不外抛。

    组件输出由该随机种子决定（#18 实测：同种子下重复调用返回同一身份，
    删种子后必换新身份并写回新种子）。只有三条**显式换身份**路径才清它：
    ① force 自愈（否则拿到还是被拒的同一个身份，自愈空转）；②
    QD_MACHINE_IDENTITY_RESET（用户主动换）；③ TTL 到期后的那次调用
    （定期轮换——不换种子这个开关就是空的）。其它路径（缓存命中、组件
    失败回退、首次无缓存获取）绝不动，否则「重建不换」的缓存会失去意义。
    返回是否真的删除了文件；任何失败都静默（身份拿不到才是大事故）。
    """
    try:
        path = os.path.join(os.path.expanduser("~"), ".config", ".locale_cfg")
        if os.path.exists(path):
            os.remove(path)
            return True
    except Exception:
        pass
    return False


def _consume_identity_reset():
    """QD_MACHINE_IDENTITY_RESET=1：清空落盘缓存（进程内只消费一次）。

    直接删 accounts/machine_identity.json 同样有效（最直观，不必记变量名）。
    """
    global _identity_reset_done
    if _identity_reset_done:
        return
    if (os.environ.get("QD_MACHINE_IDENTITY_RESET") or "").strip().lower() \
            not in ("1", "true", "yes", "on"):
        return
    _identity_reset_done = True
    with _IDENTITY_CACHE_LOCK:
        try:
            os.remove(machine_identity_cache_path())
            _identity_cache_log(
                "INFO", "machine identity cache cleared (QD_MACHINE_IDENTITY_RESET=1)")
        except FileNotFoundError:
            pass
        except OSError as exc:
            _identity_cache_log(
                "WARN", "could not clear machine identity cache: %s" % exc)
    # 主动换身份必须连种子一起换：只清缓存会复刻出一个**完全相同**的身份
    # （#18：身份由种子决定），等于没换。
    _purge_identity_seed()


def _sample_identity(realm, account_id):
    """单次调用组件并构造 ident dict；组件无输出或字段不全时返回 {}。"""
    run_runtime_info = _ax("run_runtime_info", globals()["run_runtime_info"])
    data = run_runtime_info(realm, account_id)
    if not data:
        return {}
    token = str(data.get("machineToken") or "").strip()
    mtype = str(data.get("machineType") or "").strip()
    code = str(data.get("machineCode") or "").strip()
    vm_info = data.get("vmInfo") if isinstance(data.get("vmInfo"), dict) else {}
    if not (token and mtype and code):
        return {}
    return {"machineToken": token, "machineType": mtype, "machineCode": code,
            "vm": bool(vm_info.get("isVm")),
            "vm_info": vm_info,
            "environment": _runtime_info_env(realm),
            "source": MACHINE_IDENTITY_NATIVE}


def _identity_vote_key(ident):
    """表决键：token + 三元组判别字段（type/code/isVm/brand/vmTypeCode）。

    刻意排除 vmInfo.percentage 这类连续噪声字段——它们波动不应破坏多数表决；
    写盘采用选中样本的**完整** vmInfo（三元组天然自洽、不逐字段杂交）。
    """
    vm = ident.get("vm_info") if isinstance(ident.get("vm_info"), dict) else {}
    try:
        vm_type_code = int(vm.get("vmTypeCode") or 0)
    except (TypeError, ValueError):
        vm_type_code = -1
    return (ident.get("machineToken"), ident.get("machineType"),
            ident.get("machineCode"), bool(vm.get("isVm")),
            str(vm.get("brand") or ""), vm_type_code)


def _identity_branch_label(ident):
    """提取样本的（品牌, vmTypeCode），用于投票日志。"""
    vm = ident.get("vm_info") if isinstance(ident.get("vm_info"), dict) else {}
    return str(vm.get("brand") or "unknown"), vm.get("vmTypeCode")


def _first_identity_with_vote(realm, account_id, rounds=IDENTITY_VOTE_ROUNDS,
                              extend_rounds=IDENTITY_VOTE_EXTEND_ROUNDS):
    """首次落盘前的**自适应**多数表决：先采样 rounds 次；全一致直接采纳，
    出现分歧则再补 extend_rounds 次（上限有界），取出现次数最多的**完整样本**。

    - 取完整样本 = machineType / machineCode / vmInfo 天然自洽（不逐字段拼）；
    - 唯一多数 → 采纳；平票 / 全分歧 → 取**首次出现的**样本（确定性），
      日志明确写出不一致与补投过程；
    - 全部采样都无输出（组件不可用）时返回 {}，交给既有失败回退路径；
    - 本函数绝不清种子（那是 force / RESET / TTL 轮换的换身份路径）。
    """
    def take(count):
        got = []
        for _ in range(max(0, int(count))):
            sample = _sample_identity(realm, account_id)
            if sample:
                got.append(sample)
        return got

    samples = take(max(1, int(rounds)))
    if not samples:
        return {}
    tally = {}
    for sample in samples:
        tally.setdefault(_identity_vote_key(sample), []).append(sample)
    if len(tally) == 1:
        # 首轮全一致：直接采纳（证据见常量区注释——最常见情形，成本不增加）
        picked = samples[0]
        brand, vm_type_code = _identity_branch_label(picked)
        _identity_cache_log(
            "INFO", "identity vote: %d/%d %s (vmTypeCode=%s)"
            % (len(samples), len(samples), brand, vm_type_code))
        return picked
    # 出现分歧：补投（上限 rounds+extend_rounds，保证首次延迟有界）
    samples.extend(take(extend_rounds))
    tally = {}
    for sample in samples:
        tally.setdefault(_identity_vote_key(sample), []).append(sample)
    top_key = max(tally, key=lambda key: len(tally[key]))
    top_count = len(tally[top_key])
    total = len(samples)
    unique_top = sum(1 for key in tally if len(tally[key]) == top_count) == 1
    first_brand, first_vtc = _identity_branch_label(samples[0])
    if unique_top:
        picked = tally[top_key][0]
        brand, vm_type_code = _identity_branch_label(picked)
        minority_names = "/".join(
            _identity_branch_label(tally[key][0])[0]
            for key in tally if key != top_key)
        summary = ("%d rounds disagreed; extended to %d -> %d/%d %s "
                   "(%d minority %s; vmTypeCode=%s)"
                   % (int(rounds), total, top_count, total, brand,
                      total - top_count, minority_names, vm_type_code))
    else:
        picked = samples[0]
        distribution = " / ".join(
            "%s %d" % (_identity_branch_label(tally[key][0])[0], len(tally[key]))
            for key in tally)
        summary = ("%d rounds disagreed; extended to %d -> no majority (%s); "
                   "using first sample (%s, vmTypeCode=%s)"
                   % (int(rounds), total, distribution, first_brand, first_vtc))
    _identity_cache_log("INFO", "identity vote: " + summary)
    return picked


def native_machine_identity(realm, account_id, force=False):
    """调用官方原生桥取真实机器身份；任何失败返回 {}（调用方回退派生值）。

    身份是**机器级**的（实测不同 account id 返回同一份），按区域短缓存
    NATIVE_IDENTITY_TTL 秒；force=True 跳过缓存重新取值（服务端明确拒绝时的
    自愈路径才用它——见设计 §9.1）。

    落盘缓存（issue #18）：组件输出由本机种子文件（$HOME/.config/.locale_cfg）
    决定——同一种子下重复调用返回**同一个**身份，删种子才换新（见
    _purge_identity_seed）。只有**缓存优先**（落盘命中就不调组件）才能让
    Docker 重建/升级容器后身份不变；组件不可用时回退落盘缓存（哪怕过期），
    不再被迫退化到 derived 假身份。

    另：**首次落盘**前对组件做自适应多数表决（先 IDENTITY_VOTE_ROUNDS 次，
    分歧时补至 IDENTITY_VOTE_ROUNDS + IDENTITY_VOTE_EXTEND_ROUNDS 次，取出现
    次数最多的完整样本）——组件的 VM 判定会抖到另一分支（实测 1.56%~10.29%），
    单次采样会把用户永久固定到少数派（QD_MACHINE_IDENTITY_VOTE=0 可关闭表决）。
    """
    with _NATIVE_IDENT_LOCK:
        now = time.time()
        cache_on = _identity_cache_enabled()
        ttl_rotation = False
        _consume_identity_reset()
        if not force:
            # ① 内存缓存（1800s，现状不变）
            hit = _native_ident_cache.get(realm)
            if hit and now - hit[0] < NATIVE_IDENTITY_TTL:
                return hit[1]
            # ② 落盘缓存：命中就**不调组件**（本设计的核心）
            if cache_on:
                stored = _load_identity_cache(realm, now)
                if stored is not None:
                    _native_ident_cache[realm] = (now, stored)
                    if realm not in _identity_cache_reuse_logged:
                        _identity_cache_reuse_logged.add(realm)
                        _identity_cache_log(
                            "INFO",
                            "machine identity cache: reusing cached identity for %s "
                            "(rebuilds keep the same device)" % realm)
                    return stored
                # TTL 到期（有记录但已过期）＝"定期轮换"路径；与"首次无缓存"
                # 区分开：只有它才在重取前清种子，让轮换真的换出**新身份**。
                ttl_rotation = _identity_cache_expired_entry_exists(realm, now)
        # 清种子的三条路径（后来人最容易漏第三条）：
        #   ① force=True：服务端已不认当前身份 → 自愈必须换一个**新的**
        #      （同种子下组件只会返回同一个被拒身份，不换种子等于自愈空转）；
        #   ② QD_MACHINE_IDENTITY_RESET=1：用户主动换
        #      （在 _consume_identity_reset 里处理：缓存与种子一起清）；
        #   ③ TTL 到期后的这次调用：让"定期轮换"开关真的生效——不换种子它
        #      只是重新调一次组件、拿回同一个身份，等于空开关。
        # 不清种子的路径：缓存命中（根本不调组件）、组件失败回退缓存、首次无
        # 缓存的正常获取（那时用户并没有要求换身份）。
        if force or ttl_rotation:
            _purge_identity_seed()
        # ③ 调组件（首次落盘时做多数表决：组件的 VM 判定有 1~2% 概率抖到另一
        #    分支，单次采样会把用户永久固定到少数派。表决只在"首次无可用缓存"
        #    发生；force 自愈 / TTL 轮换 / 缓存关闭 保持单次调用不变。）
        if cache_on and not force and not ttl_rotation and _identity_vote_enabled():
            ident = _first_identity_with_vote(realm, account_id)
        else:
            ident = _sample_identity(realm, account_id)
        if ident:
            if cache_on:
                kept = _save_identity_cache(realm, ident, force=force)
                if kept is not None:
                    ident = kept
            _native_ident_cache[realm] = (now, ident)
            return ident
        # ④ 组件失败：回退落盘缓存（哪怕已过期）——alpine 缺兼容层/组件被删时
        #    仍能用真身份，比 derived 好（设计 §3.2 第 3 行）。
        if cache_on:
            stored = _load_identity_cache(realm, now, allow_expired=True)
            if stored is not None:
                _native_ident_cache[realm] = (now, stored)
                return stored
        _native_ident_cache[realm] = (now, {})
        return {}

