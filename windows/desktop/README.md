# Qoder Manager Windows 桌面客户端（原生窗口 + 系统托盘）

基于 Windows 原生 `.NET WinForms` + **Microsoft Edge WebView2** 构建的轻量级桌面程序，使用 Windows 内置 `csc.exe` 编译（主程序约 160 KB + `desktop-runtime/` WebView2 托管库，零外部 SDK 依赖），将新版 `qoder-manager` 控制台与本地 `qoder_proxy.py` 网关整合为标准桌面应用体验。

## 核心特性

- **原生独立桌面窗口**：双击桌面「Qoder Manager」图标（原创双环 Q 图标）直接以原生深色标题栏窗口展示控制台，支持高分屏（Per-Monitor V2 DPI）、持久登录态（`logs/desktop-webview2`）、窗口尺寸位置记忆，以及主框架本机源限制与 OAuth 授权链接 / `http(s)` 外部链接自动跳转系统默认浏览器。
- **关闭缩进托盘 & 单实例守护**：点击窗口关闭按钮自动隐藏到系统托盘，后台网关持续运行不中断；双击托盘图标或再次双击桌面图标会直接唤醒已有窗口。
- **零黑窗后台网关托管**：自动接管已在 `127.0.0.1:8790` 运行的网关，或静默后台启动 `qoder_proxy.py`（日志输出到 `logs/gateway.log` 与 `logs/gateway.err.log`）。
- **直连 / 代理一键切换**：默认直连模式（清空 `HTTP_PROXY` / `HTTPS_PROXY` / `ALL_PROXY`），托盘菜单可随时切换「直连模式 / 跟随系统代理」并自动重启网关生效。
- **开机自启（静默托盘）**：托盘菜单一键开关开机自动启动，登录 Windows 后自动以 `--tray` 模式静默驻留托盘并拉起网关。
- **免重打包更新**：直接驱动当前仓库的 `qoder_proxy.py` 与 `web/out`，后续拉取更新无需重新编译桌面端。

## 构建命令

```powershell
# 仅构建 QoderManager.exe（输出到仓库根目录）
powershell -ExecutionPolicy Bypass -File windows\desktop\build.ps1

# 构建并创建桌面快捷方式「Qoder Manager.lnk」
powershell -ExecutionPolicy Bypass -File windows\desktop\build.ps1 -CreateDesktopShortcut

# 构建内置 Python 3.12 运行时的单文件一键安装包 dist\QoderManagerSetup.exe
powershell -ExecutionPolicy Bypass -File windows\installer\build-setup.ps1 -VerifySilentInstall
```

## 命令行参数

| 参数 | 说明 |
| :--- | :--- |
| `--tray` / `--silent` | 启动后直接隐藏到系统托盘（开机自启默认使用） |
| `--port <端口>` | 指定网关监听端口（默认 `8790`） |
| `--self-test` | 无头自检模式（输出至 `logs/desktop-selftest.txt`） |
| `--devtools` / `--debug` | 按需开启 WebView2 开发者工具与右键菜单（默认关闭；也可设 `QD_DESKTOP_DEVTOOLS=1`） |
