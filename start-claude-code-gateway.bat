@echo off
setlocal EnableExtensions
rem =====================================================================
rem  Qoder2API-Hub launcher tuned for Single Account + Claude Code
rem  Usage: double-click, or  start-claude-code-gateway.bat [port]
rem  Stop : stop-qoder-proxy.bat
rem
rem  Proxy: automatically inherits HTTP_PROXY / HTTPS_PROXY / ALL_PROXY
rem  from your environment (or uncomment below to pin a local proxy).
rem  rem if not defined HTTP_PROXY  set "HTTP_PROXY=http://127.0.0.1:7890"
rem  rem if not defined HTTPS_PROXY set "HTTPS_PROXY=http://127.0.0.1:7890"
rem =====================================================================

rem 1) Neutralize third-party agent brand sentences (e.g. "You are Claude Code,")
rem    to prevent upstream 10605/p1 hard rejection while keeping "You are Qoder," untouched.
if not defined QD_IDENTITY_GUARD set "QD_IDENTITY_GUARD=1"

rem 2) Single-account traffic guard + adaptive throttle:
rem    concurrency=1, min gap 400ms so parallel Claude Code subagents will not
rem    hammer a single account into 429/queue.
if not defined QD_TRAFFIC_GUARD set "QD_TRAFFIC_GUARD=on"
if not defined QD_ADAPTIVE_THROTTLE set "QD_ADAPTIVE_THROTTLE=on"

rem 3) Enable native structured tool history on INTL as well as CN
rem    (critical for long Claude Code sessions with heavy tool calls).
if not defined QD_STRUCTURED_TOOL_HISTORY_REALMS set "QD_STRUCTURED_TOOL_HISTORY_REALMS=cn,intl"

rem 4) Auto-align cosy-version with locally installed Qoder CLI if present
rem    (falls back to built-in default when Qoder CLI is not installed).
if not defined QD_COSY_VERSION set "QD_COSY_VERSION=auto"

rem 5) Align wire protocol with official qodercli 1.1.104 (Bun/1.3.9 UA,
rem    no legacy 169.254.198.161 clientip on infer, empty-body GET /model/list,
rem    and X-Qoder-Region on INTL endpoints).
if not defined QD_COSY_CLI_PROFILE set "QD_COSY_CLI_PROFILE=modern"

rem 6) Single-account self-use: reuse local native UMID identity (Cosy-MachineToken/
rem    MachineType/MachineCode + installation_id + hostname) to match official CLI.
rem    Auto-disables if >1 enabled account exists in the same realm.
if not defined QD_COSY_NATIVE_UMID set "QD_COSY_NATIVE_UMID=auto"

rem 7) Prefer fastest INTL inference host elected by local qodercli (api1.qoder.sh)
rem    and pass through temperature / top_p / top_k / stop into upstream parameters.
if not defined QD_INTL_GATEWAY set "QD_INTL_GATEWAY=https://api1.qoder.sh"
if not defined QD_PASSTHROUGH_PARAMS set "QD_PASSTHROUGH_PARAMS=1"

rem 8) Enable in-memory prefix session cache for stable upstream session_id
rem    affinity and default realm to intl for single international account.
if not defined QD_SESSION_CACHE set "QD_SESSION_CACHE=memory"
if not defined QD_PROXY_DEFAULT_REALM set "QD_PROXY_DEFAULT_REALM=intl"

call "%~dp0start-qoder-proxy.bat" %*
exit /b %ERRORLEVEL%
