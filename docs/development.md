# 开发与测试

- [模块结构](#模块结构)
- [测试](#测试)
- [维护脚本](#维护脚本)
- [发版](#发版)

## 模块结构

| 文件 | 职责 |
|---|---|
| `qoder_proxy.py` | 主程序：HTTP 路由、上游请求、用量统计、看板鉴权（工具恢复与 Responses 协议已拆至独立模块并保留门面导出） |
| `qoder_tool_recovery.py` | DeepSeek DSML / 泄漏工具调用回读 / 伪 XML 恢复与 SSE 流式工具守卫 |
| `qoder_responses.py` | OpenAI Responses API (`/v1/responses`) 与 Chat Completions 双向翻译及 SSE 事件流 |
| `qoder_anthropic.py` | Anthropic Messages 与 Chat 请求之间的双向转换 |
| `qoder_sign.py` | COSY 签名、自定义 Base64；AES / GCM / RSA / DPAPI / QMC 的纯 Python 实现 |
| `qoder_accounts.py` | 双区账号池、OAuth 设备授权、PAT、Token 生命周期、本机凭证扫描、机器身份 |
| `qoder_catalog.py` | 加载官方模型快照，维护别名表和区域独占表 |
| `qoder_catalog_cn.json` / `qoder_catalog_intl.json` | 两个区域的官方模型快照 |
| `qoder_tasks.py` | 签到、活动领取、Pro 福利包、批量执行、Token 保活 |
| `qoder_scheduler.py` | 整点调度器 |
| `qoder_settings.py` | 面板密码、API Key、模型闸门、限额护栏、面板会话 |
| `qoder_fingerprint.py` | 按 UID 派生设备指纹（`derive_id`） |
| `qoder_routing.py` | 路由策略、分层池、临期积分优先（`expiring-first`）与草稿预览 |
| `qoder_webhooks.py` | 多通道告警推送（飞书 / 企微 / 钉钉 / Telegram / Discord / Bark / 通用 JSON）、SSRF/DNS 固定与冷却滞回 |
| `qoder_updater.py` | Release 检测、SHA-256 校验、桌面安装包与源码/便携包事务热更新 |
| `qoder_net_policy.py` | 统一网络/SSRF/代理与非规范 IP/本地主机校验策略 |
| `qoder_traffic_guard.py` | 单账号并发闸门、滑动窗口自适应节流与租约心跳 |
| `qoder_http_pool.py` | 上游推理 HTTP/1.1 Keep-Alive 连接池（支持直连与代理隧道） |
| `baseprompt.json` | 官方推理请求体模板 |
| `qoder_wb_compat.py` | WebUI `/api/*` 薄门面、公共 HTTP/静态托管与声明式路由分发（领域实现拆分为 `qoder_wb_accounts.py`、`qoder_wb_telemetry.py`、`qoder_wb_admin.py`） |
| `web/` | Next.js 15 现代化 Web 控制台源码（Node.js 22.6+，`npm run build:export` 输出到 `web/out/`） |

## 测试

测试全部使用标准库，前端单元测试（`node --experimental-strip-types --test lib/*.test.mjs`）需要 **Node.js 22.6+**（没有 Node.js 时 Python 侧会自动跳过）。

```bash
python tests/run_all.py                          # 全部套件，并发执行
python tests/run_all.py guards                   # 只跑名字中含 guards 的套件
python tests/run_all.py --jobs 4 --logs suite-logs   # 与 CI 相同的命令
python scripts/check_clean_checkout.py           # 确认测试没有在仓库里留下文件
```

- `python _test_qoder.py` 是旧的单文件测试入口，仍然可以使用；`tests/_test_legacy.py` 也会把它纳入 `run_all.py` 一起执行
- `python _test_leak_guard.py` 把真实出现过的泄漏样本送进完整的流式管线，在发布镜像里也能直接运行
- 有 3 条密码学 KAT 依赖官方 fixture；缺少 fixture 时会显式打印 `[SKIP]`，不算失败。用 `QD_TEST_FIXTURE_DIR` 指定 fixture 目录后可以完整执行

CI（`.github/workflows/tests.yml`）在 Ubuntu Python 3.9、Ubuntu Python 3.12、Windows Python 3.12 上运行全部套件，并检查测试结束后仓库是否干净。

测试的写法约定（桩的保真度、迁移纪律、基线数字等）见 [tests/README.md](../tests/README.md)。

## 维护脚本

| 命令 | 用途 |
|---|---|
| `python _refresh_catalog.py` | 官方客户端更新后，从本机客户端的模型目录缓存重新导出两个区域的快照，并打印价格、上下文、思考档位的变化。加 `--dry-run` 只看差异，不写文件 |
| `python _verify_models.py --base http://127.0.0.1:8790` | 网关运行时，逐个对比模型清单和官方数据 |
| `python _install_umid.py` | 从官方 npm 包 `@qoder-ai/qodercli` 中提取当前平台的 UMID 组件，写到 `umid/runtime-info`（Windows 为 `runtime-info.exe` + `sgsdk.dll`）。可用 `--platform` / `--arch` / `--dest` 指定 |
| `python _diag_gateway.py` / `python _diag_campaign.py` | 诊断脚本，见[故障排查](troubleshooting.md#诊断脚本) |
| `python scripts/bump_version.py <version>` | 统一升级全部 8 个发版文件（11 处版本声明，含 Python、C# 桌面端与安装器、XML Manifest、`web/package*.json` 与 `docs/deployment.md`）；加 `--check --require-changelog` 仅校验一致性 |

## 发版

1. 运行 `python scripts/bump_version.py <VERSION>` 同步更新全部 8 处版本文件，并在 [CHANGELOG.md](../CHANGELOG.md) 顶部添加 `## v<VERSION>` 变更说明
2. 运行 `python scripts/bump_version.py --check --require-changelog` 验证全仓版本与更新日志对齐
3. 打 `v<VERSION>` tag 并推送；`release.yml` 与 `docker-publish.yml` 均内置版本/tag 强校验与全量回归门禁（含 `tsc` / `eslint` / 前端单测 / 全套 Python 回归），全部绿灯后才发布 Windows 一键安装包、便携包、自更新包与多架构 Docker 镜像（`latest`、`<major>.<minor>`、`<version>`、`sha-<短提交>`）

新增 `qoder_*.py` 模块时，记得把它加进 `Dockerfile` 的 `COPY` 清单。`_test_dockerfile_modules.py` 与镜像冒烟测试会通过 AST 扫描全部顶层与延迟 `import` / `from qoder_*` 自动检测缺失模块。
