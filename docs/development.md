# 开发与测试

- [模块结构](#模块结构)
- [测试](#测试)
- [维护脚本](#维护脚本)
- [发版](#发版)

## 模块结构

| 文件 | 职责 |
|---|---|
| `qoder_proxy.py` | 网关主门面：运行期全局状态、Handler Mixin 组合与向后兼容重导出（核心子域已拆至独立 `qoder_*.py` 模块） |
| `qoder_runtime.py` | 统一运行时外观层（`GatewayRuntime` / `get_runtime()`），解耦各领域模块对 `qoder_proxy` 全局状态的隐式回指并支持隔离覆盖 |
| `qoder_http_security.py` | 模型闸门、DNS 超时与 SSRF 校验、自动区域选择、CORS/CSRF、登录限速与前缀会话亲和缓存 |
| `qoder_usage_store.py` | 用量提取、JSONL 日志轮转、修订号防抖 `usage-summary.json` 原子持久化与错误统计记录 |
| `qoder_http_base.py` | `HttpBaseMixin`：HTTP/1.1 Keep-Alive 生命周期、SSE 分块写出、请求体解析、鉴权与面板辅助 |
| `qoder_chat_routes.py` | `ChatRoutesMixin`：`/v1/models`、`/v1/models/refresh` 与 `/v1/chat/completions`（流式信封重试与非流式聚合） |
| `qoder_panel_routes.py` | `PanelRoutesMixin`：遗留面板直连 GET/POST 路由（`/health`、`/usage/*`、`/accounts/*`、`/settings/*` 等） |
| `qoder_cli.py` | CLI 入口 `main()`、信号与独占端口服务生命周期、PID 锁、内存日志环、版本检查与本地账号备份 |
| `qoder_tool_recovery.py` | DeepSeek DSML / 泄漏工具调用回读 / 伪 XML 恢复与 SSE 流式工具守卫 |
| `qoder_responses.py` | OpenAI Responses API (`/v1/responses`) 与 Chat Completions 双向翻译及 SSE 事件流 |
| `qoder_usage_stats.py` | 用量日志时间窗口切片、按账号/密钥/日度汇总与数据看板聚合缓存 |
| `qoder_models.py` | 动态 COSY `model/list` 目录拉取、离线缓存、模型解析与错峰价格标注 |
| `qoder_request_norm.py` | 请求/响应归一化、出站客户端指纹脱敏与推理思考档位映射 |
| `qoder_body_builder.py` | Qoder COSY 出站请求体构造、消息压平、工具结果裁剪与结构化工具历史策略 |
| `qoder_upstream_policy.py` | 上游错误分类、排队/风控/主机健康观测、信封冷却重试、输出上限学习与上下文档位覆盖 |
| `qoder_upstream_client.py` | 团队/企业并发租约闸门、自适应流量节流与 `open_upstream` 多号容错传输 |
| `qoder_stream.py` | 上游 SSE 解包、心跳泵、内层错误可观测性与非流式响应聚合 |
| `qoder_web_tools.py` | 本地托管 `web_search` / `web_fetch` 多轮执行循环与路由 Mixin |
| `qoder_inference_routes.py` | Anthropic `/v1/messages` 与 OpenAI `/v1/responses` HTTP 推理路由 Mixin |
| `qoder_admin_routes.py` | 面板鉴权、设置保存、管理运维、排队/签到诊断与账号管理路由 Mixin |
| `qoder_anthropic.py` | Anthropic Messages 与 Chat 请求之间的双向转换 |
| `qoder_sign.py` | COSY 签名、自定义 Base64；AES / GCM / RSA / DPAPI / QMC 的纯 Python 实现 |
| `qoder_accounts.py` | `Account` 核心实体、共享常量/锁状态与向后兼容门面导出（网络、认证辅助、账号池、机器身份、签到额度与导入导出已拆至独立模块） |
| `qoder_account_net.py` | 企业 VPC 端点解析与作用域跟踪、SSRF 校验、全局/单账号出站代理策略、重定向限制与重试 `http_json` |
| `qoder_account_helpers.py` | 跨区额度探测缓存与归一化、签到周期与退避数学、当日 `usage.jsonl` 折叠、Token/PKCE 与 `AccountAuthMixin` |
| `qoder_account_pool.py` | `SessionAffinity` 会话亲和与 `AccountPool`（加载持久化、护栏应用、临期加权与降权轮转选号、VPC 切换、OAuth/PAT 导入） |
| `qoder_machine_identity.py` | 官方桌面/CLI 原生机器身份、UMID 桥接调用与机器身份落盘缓存（`#12` / `#18`） |
| `qoder_account_quota.py` | 账号签到、官方活动领取、额度/积分查询探测 Mixin（`AccountQuotaMixin`）与后台余额刷新器 |
| `qoder_account_import.py` | 本机已登录桌面凭证扫描与批量账号导入/导出标准化 |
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
