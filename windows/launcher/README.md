# Qoder2API Hub Windows 桌面托盘控制端

轻量级原生 `.NET WinForms` 控制端（编译产物约 40–60 KB，直接用 Windows 自带 `csc.exe` 构建，零外部运行时依赖），用于替代手动点击 `.bat` 脚本管理本机 `qoder_proxy.py`。

## 功能特性

- **零黑窗静默托管**：通过 Win32 `CreateProcessW` 脱离控制台后台启动 `qoder_proxy.py`，日志直写 `logs\gateway.log` 与 `logs\gateway.err.log`，即便退出控制端也不会中断后台网关。
- **自动接入运行中实例**：如果网关已经在运行，打开控制端会自动识别并接入对应 PID 与端口，不会冲突或重复拉起。
- **自动注入全套优化默认项**：与根目录 `start-qoder-proxy.bat` 保持一致（自动注入 11 项 `QD_*` 默认配置，并自动去重/继承 `HTTP_PROXY` / `HTTPS_PROXY` 环境变量）。
- **实时健康监控**：直连本机 `/health`（自动绕过系统代理），展示 PID、监听端口、账号就绪数、协议伪装版本、Keep-Alive 连接池复用与风控计数。
- **系统托盘 & 单实例守护**：支持动态运行态角标图标、双击托盘唤醒、重复双击快捷方式自动拉起已有窗口、关闭窗口行为记忆、以及「开机自动启动（静默驻留托盘）」。
- **同步上游免重打包**：直接驱动当前仓库的 `qoder_proxy.py`，拉取代码更新后无需重新打包。

## 构建命令

```powershell
# 仅构建 Qoder2APIHub.exe（输出到仓库根目录）
powershell -ExecutionPolicy Bypass -File windows\launcher\build.ps1

# 构建并同时创建桌面快捷方式 "Qoder2API Hub.lnk"
powershell -ExecutionPolicy Bypass -File windows\launcher\build.ps1 -CreateDesktopShortcut
```

## 支持的命令行参数

| 参数 | 说明 |
|---|---|
| `--silent` / `--tray` | 启动后直接隐藏到系统托盘（开机自启默认使用） |
| `--autostart` | 启动时若服务未运行则自动拉起 |
| `--no-autostart` | 仅打开控制窗，不自动启动服务 |
| `--self-test` | 无头自检模式（验证仓库路径、Python 探测、环境构建与 `/health` 解析） |
