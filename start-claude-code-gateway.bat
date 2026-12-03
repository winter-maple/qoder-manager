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

call "%~dp0start-qoder-proxy.bat" %*
exit /b %ERRORLEVEL%
