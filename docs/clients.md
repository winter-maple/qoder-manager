# 客户端接入

- [通用参数](#通用参数)
- [OpenAI 兼容客户端](#openai-兼容客户端)
- [Codex CLI（Responses API）](#codex-cliresponses-api)
- [Claude Code（Anthropic Messages）](#claude-codeanthropic-messages)

## 通用参数

| 参数 | 值 |
|---|---|
| Base URL | `http://127.0.0.1:8790/v1`；局域网访问时把地址换成 `http://<网关 IP>:8790/v1` |
| API Key | 在看板「设置」中生成。本机运行且没有配置任何 Key 时，可以留空或随便填 |
| 模型 | 填 `/v1/models` 返回的 `id`，即官方模型名，例如 `Qwen3.8-Max`。其他写法见[模型命名](models.md#模型命名) |

需要固定走某个区域时，可以给 Key 绑定出口，也可以在请求里带 `X-Realm: cn|intl` 请求头，或者 `?realm=` 查询参数。

## OpenAI 兼容客户端

Cherry Studio、Chatbox、NextChat、Kelivo 等客户端，按上面的通用参数填写即可。

接口是 `POST /v1/chat/completions`，支持：

- 流式与非流式
- 工具调用
- 图像输入
- 思考档位：`reasoning_effort`，也兼容 `reasoning.effort` 和 `thinking.effort` 两种写法
- 思考内容：非流式返回 `choices[0].message.reasoning_content`，流式返回 `delta.reasoning_content`；用量见 `usage.completion_tokens_details.reasoning_tokens`（DeepSeek-Flash `high` 档实测有值）

旧版的 `/v1/completions`（使用 `prompt` 字段）不支持，会返回 404。

## Codex CLI（Responses API）

网关实现了 `POST /v1/responses`。Codex 使用的 custom freeform 工具（如 `apply_patch`）会自动转换，工具调用能正常进行。

上游只接受 `function` 类型的工具。

**`namespace` 容器会展开，不再丢弃**（issue #127）：Codex / MCP 把工具装在 `type:"namespace"` 里发出，
网关递归展开 `tools` / `children` / `functions`（深度上限 4）成交互的 `function` 条目 —— 容器本身不出站，
所以不会触发 #63 的 `unknown variant namespace`；回程在 `response.output_item.added` 那一帧就把 
`namespace` 字段补回（客户端按 `(name, namespace, kind)` 三元组匹配执行器）。

- 重名工具（两个 MCP server 同名）**只保留第一个**并打 WARN —— 展平后无法区分；
- 容器内不带 `type` 的子项按 `function` 处理；容器内的 `custom`（freeform，如 Codex 的 `exec`）照常降级，
  `custom_tool_names()` 也会递归进容器，否则回程判型错、调用不执行；
- Codex Desktop 0.162+ 会把整份工具清单放进 `input` 的 `additional_tools` 条目，网关现在会与顶层 `tools` 合并。

开启网关 Web 工具后，Responses 可代跑 `web_search` / `web_fetch`。Codex remote compaction（`compaction_trigger`）仍记一条 WARNING 后按普通请求继续，长会话可能撞上下文窗口。

在 `~/.codex/config.toml` 里加一个 provider：

```toml
model_provider = "qoder-proxy"
model = "Qwen3.8-Max"

[model_providers.qoder-proxy]
name = "Qoder Gateway"
base_url = "http://127.0.0.1:8790/v1"
wire_api = "responses"
env_key = "OPENAI_API_KEY"
```

API Key 放在环境变量 `OPENAI_API_KEY` 里，或写入 `~/.codex/auth.json`。

## Claude Code（Anthropic Messages）

网关实现了 `POST /v1/messages` 和 `POST /v1/messages/count_tokens`。Claude Code 会自己在地址后面拼上 `/v1`，所以 Base URL **不要带 `/v1`**：

```bash
export ANTHROPIC_BASE_URL="http://127.0.0.1:8790"
export ANTHROPIC_AUTH_TOKEN="<API Key>"
export ANTHROPIC_MODEL="Qwen3.8-Max"
```

和原生 Anthropic API 相比，有以下差异：

| 差异 | 说明 |
|---|---|
| thinking block 无官方签名 | 网关只能提供空签名兼容块，不能用于签名校验。未设覆盖项时，显式请求思考才输出；未指定或显式关闭则不输出。按 Key / 面板 / 环境变量的覆盖见 `configuration.md` |
| 历史中的 thinking block 会被丢弃 | 网关无法校验它的签名，所以不会转发给上游 |
| 流式请求出错不会重试 | `message_start` 已经发出后不能重新开始，网关会发送 `event: error` 结束这次请求。非流式请求仍然正常重试 |
| `count_tokens` 是本地估算 | 不会请求上游 |

开启网关 Web 工具后，`/v1/messages` 支持服务端声明 `web_search_20250305` 和 `web_fetch_20250910`。搜索和抓取分别使用面板「联网工具」里的后端设置。Claude Code 自带的 `WebFetch` 仍由客户端执行。如果同批调用还有客户端工具，网关会等客户端带回工具结果后再执行搜索或抓取。待执行的调用保留在当前网关进程，客户端需要在 10 分钟内续传。

同一轮对话里的多次推理共用 `max_tokens`。上游未提供可用的输出用量时，网关按可见文本与工具内容的 UTF-8 字节数预留后续预算（不是实际 token 计费）；上游报告超过本轮剩余额度时，网关返回错误，不再执行该轮的联网调用。挂起的搜索或抓取也算一轮联网工具调用，续传时会按当前路由重新检查原账号能否继续使用。

搜索结果可随会话历史回传。重启网关后继续使用原历史，需保留网关设置和同一个 API Key、区域。

每次模型推理中，思考兼容块先于正文或工具块；托管 Web 工具会拼接多次推理，因此后续思考块可能排在之前的正文和工具结果之后。普通 SSE 在关闭思考块前发空 `signature_delta`；正文或工具块开始后，迟到的思考片段不再输出，不影响上游用量。用量见网关扩展 `usage.output_tokens_details.thinking_tokens`，旧字段 `reasoning_tokens` 仍可用。

`messages` 里的 system 消息默认会原位改成 user 消息，让顶层 system 每一轮都保持不变，从而保证前缀缓存的命中率（`QD_ANTHROPIC_MSG_SYSTEM`）。

### DSH：工具后没有继续工作的排查

请先区分三个层次：

- **协议错误**：工具缺名、截断参数、空工具轮会以错误终态返回；这与“正文已经生成、模型主动返回 stop”不同。
- **工具运行器**：DSH 的 `run_code` 输入是 TypeScript 的 async 函数体。Python/PowerShell 要通过对应工具或解释器执行，不要直接把 Python 当 TypeScript 提交。
- **模型任务行为**：正常正文说“接下来继续”但没有工具调用仍是正常 `stop`。网关不应猜测执行正文，也不应自动重放收费请求。

正确的 PTC 程序会等待并回显子调用结果：

```typescript
const result = await tools.win_bash({ command: "python SCRIPT.py", timeoutMs: 60000 });
console.log({ stdout: result.stdout, stderr: result.stderr, exitCode: result.exitCode });
if (result.exitCode !== 0) throw new Error("command failed: " + result.exitCode);
```

若包了一层 `async function main()`，结尾使用 `await main()` 或 `return await main()`；仅 `main().catch(...)` 可能让外层先结束，子调用被取消且没有回显。看到 `(run_code completed with no output)` 不代表子工具成功，需核对子调用事件、exitCode 与实际文件。请不要用 `.catch()` 静默吞错。

上下文很长、换模型后反复计划而不执行时，可在新会话中提供简明任务状态与待交付清单，明确每次等待工具结果；此建议不构成网关能够保证模型任务完成。


## 接入 new-api / one-api 等聚合网关

聚合网关把我们当成一个 OpenAI 兼容渠道，最常见的三类失败都在**地址填写**上：

| 现象（聚合网关侧） | 原因 | 正确写法 |
|---|---|---|
| `do_request_failed` / 连接超时 | 地址不可达（容器内 `127.0.0.1` 指向容器自己） | 用宿主 IP 或 `host.docker.internal`，端口默认 8790 |
| 404 `not found: /v1/v1/chat/completions` | base URL 已带 `/v1`，客户端又拼一次 | 只填 `http://<host>:8790`（不带 `/v1`） |
| 401 `api key required` | 渠道 Key 与本网关的 Key 不一致 | 面板「设置 → API Key」复制，或用 `QD_API_KEY` |

自检顺序（在**聚合网关所在容器**里执行）：

```bash
curl -s http://<host>:8790/ping            # 期望 pong
curl -s http://<host>:8790/v1/models        # 期望 JSON 列表（无 Key 时 401 也算通）
curl -s -X POST http://<host>:8790/v1/chat/completions      -H 'Authorization: Bearer <KEY>' -H 'Content-Type: application/json'      -d '{"model":"DeepSeek-Flash","messages":[{"role":"user","content":"hi"}]}'
```

如果第一条就失败，是本机网络/端口问题（不是网关逻辑）；三条都通但聚合网关仍报错，请把网关访问日志里的对应行发出来。

本网关对**重复 `/v1` 前缀**会返回带提示的 404，并在日志里记一条 WARN，便于自证。

