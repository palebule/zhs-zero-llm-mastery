# zhs-zero-llm-mastery

智慧树「知识点掌握度」刷题辅助：**零大模型**闭环 —— 用平台解析页公布的**官方参考答案**自建本地题库，下一轮直接命中，逐轮把掌握度拉满。

> **定位**：这是一份「智慧树掌握度 → 官方答案收录 → 本地题库复刷」闭环的**技术实现参考**，以及「CDP 可信点击（`isTrusted=true`）绕过 Element UI 对合成事件无响应」的**可复用示例**；不是通用刷课工具。
>
> **稳定性提示**：脚本强依赖 `ai-smart-course-student-pro.zhihuishu.com` 当前的 DOM 结构，平台改版随时可能失效，不保证长期可用；欢迎 PR 适配。
>
> **使用声明**：仅供个人学习与技术研究。使用前请确认符合所在学校/平台规则，风险自负。

**English**: A reference implementation of a zero-LLM "mastery" loop for Zhihuishu: blind-answer → submit → harvest the platform's official reference answers from the review page → build a local question bank → re-run until mastery is maxed out. It also demonstrates dispatching `isTrusted=true` clicks via Chrome DevTools Protocol (`Input.dispatchMouseEvent`) through a Fetch-interception bridge, to work around Element UI widgets that ignore synthetic DOM events. Page-specific and may break when the site changes.

## 与同类项目的区别

GitHub 上已有 [Cooanyh/zhihuishu-zhangwodu](https://github.com/Cooanyh/zhihuishu-zhangwodu)、[17hwliao/zhihuishu](https://github.com/17hwliao/zhihuishu)、[jkll72/zhihuishu-review-memory](https://github.com/jkll72/zhihuishu-review-memory) 等掌握度类脚本，多以 AI 答题为主。本项目的差异：

| | 常见做法 | 本项目 |
|---|---|---|
| 答案来源 | 调用大模型作答 | 解析页**官方参考答案**自建题库，零 LLM 费用 |
| 点击方式 | 页面内合成事件 | CDP `Input.dispatchMouseEvent` 可信点击 |
| 数据沉淀 | 浏览器本地缓存 | 本地 SQLite 题库 + 定稿 JSON，可跨会话复用 |
| 形态 | 单个油猴脚本 | 脚本 + 后端 + 动作桥（部署门槛更高） |

## 原理

```mermaid
flowchart TD
    A[油猴脚本 zhs_mastery_v2<br/>挑掌握度最低的知识点 → 去提升] --> B[OCS 向本地服务 /query 取答案]
    B -->|命中官方题库| C[返回官方答案]
    B -->|未命中| D[返回空 → 主脚本盲选占位]
    C --> E[主脚本逐题核对并纠偏<br/>可信点击 /ocs-script-actions]
    D --> E
    E --> F[自动交卷]
    F --> G[解析页：官方参考答案]
    G -->|收录脚本/主脚本 POST /bank| H[(本地题库 cache.db)]
    G -->|对错回写 /mark| H
    H --> B
    F --> I[上报 /course_status]
    I -->|全部达标| J[coursebank.py 定稿题库 JSON + 桌面通知]
```

要点：
- **不调用任何 LLM**：未命中就盲选交卷，靠解析页的官方答案收录；多轮复刷后命中率趋近 100%。
- **CDP 动作桥**：Element UI 多选/判断对合成事件不响应。`ocs_bridge_daemon.py` 拦截 `*ocs-script-actions*` 请求，用 `Input.dispatchMouseEvent` 派发 `isTrusted=true` 的点击，并在页内完成输入。
- 服务端仍保留**可选** LLM 兜底（`ANSWER_ENGINE=deepseek|qwen`），默认关闭。

## 目录结构

```
userscripts/   zhs_mastery_v2 (主刷课) / zhs_official_bank_collector (官方题库收录) 及 .meta.js
server/        server_simple.py (题库后端) · ocs_bridge_daemon.py (CDP 动作桥) · coursebank.py (题库打包) · requirements.txt
scripts/       start.sh / stop.sh (一键启停) · deploy.py (安装脚本到 ScriptCat) · ocs_control.py (OCS 模式/重置/跳转)
config.example.env   配置模板
```

## 环境依赖

- Python **3.10+**（依赖：`flask`、`websocket-client`）
- Chrome / Chromium，带远程调试端口（CDP，默认 9222）
- [ScriptCat](https://docs.scriptcat.org/)（或 Tampermonkey）+ OCS 网课助手脚本（负责向 `/query` 取答案）
- macOS 或 Linux；`curl`、`bash`

## 一键安装脚本

已装好 ScriptCat / Tampermonkey 的话，点击下面链接会直接弹出安装页（后端仍需按下文启动）：

- [安装 主刷课脚本 zhs_mastery_v2](https://github.com/palebule/zhs-zero-llm-mastery/raw/main/userscripts/zhs_mastery_v2.user.js)
- [安装 官方题库收录脚本 zhs_official_bank_collector](https://github.com/palebule/zhs-zero-llm-mastery/raw/main/userscripts/zhs_official_bank_collector.user.js)

## 快速开始

```bash
# 1. 安装依赖
git clone <this-repo> && cd zhs-zero-llm-mastery
python3 -m venv .venv && . .venv/bin/activate
pip install -r server/requirements.txt

# 2. 配置（可选，默认值即可跑）
cp config.example.env config.env

# 3. 启动 后端 + 动作桥 + Chrome(CDP)
scripts/start.sh                          # 或指定课程页：scripts/start.sh --url=https://ai-smart-course-student-pro.zhihuishu.com/singleCourse/knowledgeStudy/<课程ID>/<班级ID>

# 4. 安装油猴脚本（二选一）
python3 scripts/deploy.py                 # 经 CDP 自动在 ScriptCat 点「安装」
#   或手动：在 ScriptCat 中新建脚本，粘贴 userscripts/*.user.js

# 5. 在该 Chrome 里登录智慧树，打开课程的 knowledgeStudy 页，脚本自动开始
```

停止：`scripts/stop.sh`。

OCS 侧：在 OCS 的题库配置里添加一个自定义题库，地址指向 `http://127.0.0.1:5100/query`（与 `ZHS_PORT` 一致）。`--mode=local` 会在设置了 `ZHS_OCS_UUID` 时自动禁用 LLM 答题器。

首次运行题库为空 → 全部盲选 → 交卷后自动收录官方答案；再跑一轮即命中。

## 配置项（环境变量 / `config.env`）

| 变量 | 默认 | 说明 |
|---|---|---|
| `ZHS_HOST` / `ZHS_PORT` | `127.0.0.1` / `5100` | 后端监听。改端口需同步修改两个用户脚本顶部的 `ASK_BASE` |
| `ZHS_DATA_DIR` | `<repo>/data` | `cache.db`、日志、`course_status.json` 等运行数据 |
| `ZHS_BANK_DIR` | `<data>/banks` | 定稿题库 JSON 输出目录 |
| `ZHS_CDP_PORT` | `9222` | Chrome 调试端口（后端、动作桥、deploy 共用） |
| `ZHS_CHROME_BIN` / `ZHS_CHROME_PROFILE` | 自动探测 / `<data>/chrome-profile` | Chrome 路径与独立 profile |
| `ZHS_SCRIPTCAT_EXT_DIR` | 空 | 解压版 ScriptCat 目录（仅 Chromium / Chrome for Testing） |
| `ZHS_BRIDGE_MATCH` | `zhihuishu.com` | 动作桥只附着这些域名 |
| `ZHS_OCS_UUID` | 空 | ScriptCat 中 OCS 脚本 UUID，用于自动切换答题器 |
| `ZHS_PYTHON` | `.venv` → `python3` | 解释器 |
| `ANSWER_ENGINE` | `local` | `local` 纯题库；`deepseek`/`qwen` 为可选 LLM 兜底（需 `DEEPSEEK_API_KEY` 等） |

后端接口：`/health`、`/query`、`/bank`、`/mark`、`/recent`、`/bank_stats`、`/course_status`。

题库打包：`python3 server/coursebank.py build_official [--final] [--course=课程名]`（也会在收录/达标时由后端自动触发）。

## 常见问题

- **`缺少依赖`**：先 `pip install -r server/requirements.txt`，并确认 `start.sh` 用的是同一个解释器（`ZHS_PYTHON`）。
- **`Chrome CDP 未就绪`**：已有 Chrome 在跑但没开调试端口。关闭后用 `start.sh` 启动，或设 `ZHS_CHROME_PROFILE` 使用独立 profile。
- **选项点了但没选中**：确认动作桥在运行（`data/bridge.out.log` 应有 `attached`）；页面刷新后桥会自动重连。
- **题库一直不命中**：看 `curl 127.0.0.1:5100/bank_stats`；确认收录脚本已安装且在解析页运行；课程名需一致。
- **正式版 Chrome 不能命令行加载扩展**：从商店手动装 ScriptCat，或使用 Chrome for Testing / Chromium。
- **端口占用**：改 `ZHS_PORT` 并同步 `userscripts/*.user.js` 的 `ASK_BASE`。
- 隐私：`data/`、`*.db`、日志、已抓取题库、`config.env` 均已 `.gitignore`，请勿提交。

## 致谢 / 使用的第三方项目

本项目是围绕以下项目的**配套胶水层**，不包含它们的源码，使用时请各自遵守其许可：

- [OCS（ocsjs/ocsjs）](https://github.com/ocsjs/ocsjs) —— 网课助手脚本，负责读题并向本服务 `/query` 请求答案，并发出 `/ocs-script-actions` 动作请求（作者：OCS 团队）
- [ScriptCat 脚本猫（scriptscat/scriptcat）](https://github.com/scriptscat/scriptcat) —— 用户脚本管理器，承载本仓库的 `.user.js`
- [Flask](https://github.com/pallets/flask)、[websocket-client](https://github.com/websocket-client/websocket-client) —— 后端与 CDP 通信依赖
- [Chrome DevTools Protocol](https://chromedevtools.github.io/devtools-protocol/) —— 动作桥使用的 `Fetch` / `Input` 域
- 可选兜底：DeepSeek / 通义千问 API（默认不启用）

本项目与智慧树及上述项目均无隶属关系。

## 许可

MIT，见 [LICENSE](LICENSE)。
