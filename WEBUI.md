# Qoder Manager (`qoder2api-hub` + Next.js WebUI)

基于纯 Python 零依赖双区网关 **[qoder2api-hub](https://github.com/shuishuipingan/qoder2api-hub)** 与 **[WorkBuddy Manager](https://github.com/ithtelab/workbuddy-manager)** 前端界面体系深度适配改造的控制台与反代网关一体化仓库。

## 特性亮点

- **零额外 Python 运行时依赖**：新增 [qoder_wb_compat.py](qoder_wb_compat.py) 纯标准库兼容与实时遥测层，直接由 `qoder_proxy.py` 托管 `web/out/` 静态导出包，保留原版 `dashboard.html` 在 `/legacy`。
- **双区账号池与精确积分构成**：支持国内版（`qoder.com.cn`）与国际版（`qoder.com`）自动探测切换，支持 OAuth 授权 / PAT 导入 / 本机桌面端凭据扫描；主余额仅统计通用可用积分（套餐内 + 资源包 + 可用共享池），SOTA / QBot 等限时活动专属积分包以 `+N 专属` 徽章与临期倒计时独立展示。
- **完整用量、日志与测试台**：
  - 实时并发 / RPM / 3 分钟滑动序列监控；
  - `usage.jsonl` 请求流水（记录客户端 IP、User-Agent、渠道分类、首字耗时、输出速率 `t/s` 与 OpenRouter USD 等值参考价）；
  - 底部 Dock 一键直达在线流式对话测试台（`/playground`）；
  - 签到 / 调度任务、API Key 管理、模型目录、全局封禁与 OpenRouter 参考价目覆盖（`usage/pricing-overrides.json`）。

## 快速开始

### 1. 构建新版 WebUI 静态资源（首次或修改前端后执行）

需要 Node.js 20+：

```bash
cd web
npm ci
npm run build:export
```

构建产物会生成到 `web/out/`（已被 `.gitignore` 忽略）。

### 2. 启动网关

需要 Python 3.10+（无需 `pip install` 任何依赖）：

```bash
# 首次使用若未设置面板密码，先在终端初始化：
python qoder_proxy.py --set-panel-password

# 启动服务（默认监听 127.0.0.1:8790）
python qoder_proxy.py --host 127.0.0.1 --port 8790
```

浏览器访问 `http://127.0.0.1:8790` 即可进入新版控制台；如需访问原版看板，可在 **「设置 → 关于」** 点击打开 `/legacy`。

### 3. 本地前端开发热重载（可选）

```bash
# 终端 1：启动后端网关
python qoder_proxy.py --host 127.0.0.1 --port 8790

# 终端 2：启动 Next.js 开发服务器（自动代理 /api/* 到 127.0.0.1:8790）
cd web
npm run dev
```

## 安全说明

`.gitignore` 已默认排除以下本地敏感与运行时文件，请勿强制提交：

- `accounts/*`（账号明文 token、面板配置与 API Key）
- `usage/`、`logs/`、`qoder-proxy.pid`、`.env`
- `web/node_modules/`、`web/.next/`、`web/out/`

## 致谢与协议

- 后端核心：[shuishuipingan/qoder2api-hub](https://github.com/shuishuipingan/qoder2api-hub)（MIT License）
- 前端 UI 设计与组件体系改编自：[ithtelab/workbuddy-manager](https://github.com/ithtelab/workbuddy-manager)
