# 任务管理工作台（Task Workbench）

[![CI](https://github.com/seymour-hub/task-workbench/actions/workflows/ci.yml/badge.svg)](https://github.com/seymour-hub/task-workbench/actions/workflows/ci.yml)

一个本地单用户的任务管理工作台。它从本机 Hermes Agent 的会话库中只读同步你与 Agent 的飞书对话，自动沉淀出**任务、过程记录、问题、里程碑和交付物**，并在飞书里以尽量少的打扰完成建单与归档。

> 所有数据都在本机。工作台只读源数据库，不修改 Hermes，不上传任何文件内容。

## 功能

- **飞书同步**：Hermes 输出的 `[[WB_START/DONE/ADD]]` 标记会自动建单或归档，只回一条汇总消息；所有任务统一 T 编号，不再逐条反问。
- **只读接入**：以 `mode=ro` 打开 Hermes 的 `state.db`，增量同步会话与消息，绝不写入源库。
- **AI 抽取**：对会话片段抽取任务候选、问题、决策、下一步、里程碑和交付物；所有候选先进入收件箱。
- **大任务模型**：一个任务是一个完整工作流，过程细节、问题、输出物都收敛在任务详情里。
- **交付物版本目录**：按逻辑输出分组，按时间排序，每个格式只标记一个最终版；脚本、缓存、样片等过程文件自动排除。
- **任务目录**：每个任务自动创建 `T编号-任务名` 文件夹；即使暂时没有交付物也保留空目录，不会遗漏。
- **任务周期与里程碑**：记录开始/结束时间和关键节点。
- **文件只读索引**：只索引元数据，点击交付物可在工作台内直接预览。
- **AI 助手**：在工作台里直接给 Hermes 派活。每个任务一个专属会话，任务编号和交付物目录自动带给 Hermes；任务在网关后台执行，关掉页面也不会中断。
- **主要模块**：工作台、AI 助手、我的任务、任务看板、项目管理、统计报表、文件资料、设置、候选收件箱；日程日历、团队协作、消息通知收在「更多」里。
- **桌面快捷方式**：双击图标即可打开（自动隐藏启动服务）。
- **桌面侧边栏（可选）**：Tauri 窄栏，贴边、智能置顶、失焦收起、全局热键。

## 飞书是怎么打通的

工作台不申请飞书聊天记录权限，也不接管飞书机器人，而是复用本机 Hermes 已经建立的飞书通道：

```text
飞书私聊  ⇄  Hermes Gateway  ⇄  ~/.hermes/state.db
                                     │  只读、增量
                                     ▼
                            工作台 SQLite + AI 抽取
                                     │
                                     │ hermes send --to feishu:oc_xxx
                                     ▼
                                 飞书私聊
```

1. **入站（飞书 → 工作台）**
   - 只读打开 `HERMES_DB`（默认 `~/.hermes/state.db`），设置 `PRAGMA query_only=ON`。
   - 按消息自增 id 增量读取 `sessions` / `messages`，缓存到工作台自己的 SQLite。
   - 不调用飞书 Open API 读取消息，因此不需要申请任何聊天记录权限。

2. **出站（工作台 → 飞书）**
   - 首选：子进程执行 `hermes send --to feishu:<chat_id> --file -`，复用 Hermes 现有凭据。
   - 备选：直接调用飞书 `tenant_access_token` + `im/v1/messages` 接口；应用凭据从环境变量或 Hermes 的 `.env` 中读取，**不会写入工作台数据库**。
   - 目标会话可在「设置」里指定 `notify.target`，否则自动读取 Hermes 的 `channel_directory.json`。

3. **自动同步**
   - Hermes 在回复末尾输出 `[[WB_START: 标题]]` / `[[WB_ADD: 标题]]` / `[[WB_DONE: 标题]]` 标记；工作台自动建单或归档，并回一条汇总（含 T 编号）。
   - 同一条回复里的多个标记会批量建单，只发一条汇总，不再逐条询问。
   - 同名任务只保留一个：重复的开始标记会合并到已有任务，不再生成重复任务。
   - 一条指令只建一个任务：识别到新任务时先等约 1 分钟，Hermes 自己输出了开始标记就直接建单、不再提问；提问已经发出、用户回了「加入」之后标记才到，则并入该任务，并采用标记给出的简短标题。
   - 用户直接在飞书里说「开始任务」时仍会走一次确认；Hermes 标记则直接建单。
   - 明确说「完成了」会自动归档；旧的确认编号不会再触发「编号不存在/过期」的飞书提示。
   - 标记在回复末尾，Hermes 拿到编号时文件往往已经生成并落在待归类目录。任务建立、完成时以及每小时，工作台会把这段时间落在 `_待归档`、`T0000-其他/其他资料` 的产出移入对应任务目录，并把成稿登记为交付物。

> 因此：工作台能自动捕捉的是**你与 Hermes 的对话**。其他人的飞书私聊、群聊、云文档不在 v1 范围内。

## AI 助手：在工作台里直接调度 Hermes

助手不自己实现智能体，而是作为本机 Hermes 的另一个入口：对话发给 Hermes 网关的本地接口，由同一个智能体执行，工具、技能和记忆与飞书完全共用。

```text
工作台 AI 助手 ──HTTP──▶ Hermes 网关接口（127.0.0.1:8642）──▶ 同一个 Hermes 智能体
      │                                                        │
      └──任务编号、交付物目录（每次执行时带给 Hermes）            └──产物写进任务目录
```

- **一任务一会话**：在任务详情点「AI 对话」，工作台创建并以 `任务编号 任务名` 命名该任务的会话；每次执行都把编号、目录和约定作为本轮说明交给 Hermes，不需要再靠标记和标题相似度去猜归属。
- **后台执行**：任务在网关里以后台方式运行，关闭页面、关闭工作台都不影响；重新打开后读回历史并接上实时进度。
- **飞书长会话只读**：飞书里的主会话在工作台里可以完整查看，但 Hermes 规定一个会话同一时间只有一个写入方，所以不能在这里发言。
- **截图与审批**：可以直接粘贴截图；Hermes 请求执行敏感命令时弹出审批卡片。
- **状态由工作台决定**：通过助手开始执行时，待开始的任务自动变为进行中；每次执行结束写入一条过程记录。任务是否完成仍由你在工作台里标记。

前提：Hermes 网关开启 API 服务（`hermes status` 的 Platforms 里应有 `api_server`），密钥是 Hermes `.env` 里的 `API_SERVER_KEY`，工作台运行时读取，不落库。

助手接口只接受本机页面（浏览器标签或桌面侧边栏）的调用。

## 技术栈

- 后端：Python 3.12+、FastAPI、SQLAlchemy 2、SQLite（WAL）、APScheduler
- 前端：React 18、TypeScript、Vite、Tailwind CSS、TanStack Query、Recharts
- AI：任意 OpenAI 兼容接口，默认 DeepSeek（`deepseek-v4-flash`）
- 运行形态：单进程，FastAPI 同时托管构建后的前端；仅监听 `127.0.0.1`

## 环境要求

- Windows 10/11（启动脚本为 PowerShell；服务本身跨平台）
- Python 3.12+
- Node.js 20+ 与 pnpm
- 可选：本机 Hermes Agent（用于飞书接入与 AI 密钥）
- 可选：DeepSeek API Key（用于 AI 抽取）

## 快速开始

```powershell
git clone https://github.com/seymour-hub/task-workbench.git
cd task-workbench

python -m venv .venv
.\.venv\Scripts\pip.exe install -e "backend[dev]"

cd web
pnpm install
pnpm build
cd ..

.\.venv\Scripts\python.exe -m app.cli init
.\.venv\Scripts\python.exe -m uvicorn app.main:app --app-dir backend --host 127.0.0.1 --port 8787
```

打开 <http://127.0.0.1:8787>。

也可以直接用脚本：

```powershell
powershell -ExecutionPolicy Bypass -File scripts\start-server.ps1
```

生成桌面快捷方式（双击自动启动并打开浏览器）：

```powershell
powershell -ExecutionPolicy Bypass -File scripts\make-icon.ps1
powershell -ExecutionPolicy Bypass -File scripts\create-shortcut.ps1
```

> 首次使用请先完成上面的前端构建，再创建快捷方式；否则服务能启动，但页面会是 404。

## 桌面侧边栏（Tauri，可选）

浏览器版本完全保留；另外提供一个 420px 宽的桌面侧边窗口。

行为：

- 右侧贴边，底部与 Windows 任务栏对齐
- 智能置顶：窗口激活时置顶；切换到文件/PPT/浏览器时自动让出，不会被压住
- 收起后在屏幕右侧中部显示一个小标签（气泡），不是最小化
- 鼠标悬停标签约 0.3 秒自动弹出；移开自动收起
- 托盘菜单；全局快捷键默认不注册（可用 `WORKBENCH_HOTKEY` 自行开启）
- 托盘可切换「永久置顶」
- 启动时检查本地服务，未运行则尝试通过 `scripts/start-server.ps1` 启动

构建（需要 Rust + VS 2022 Build Tools 的 C++ 工作负载 + WebView2）：

```powershell
powershell -ExecutionPolicy Bypass -File scripts\setup-tauri.ps1
cd desktop\src-tauri
cargo build --release
cd ..\..
powershell -ExecutionPolicy Bypass -File scripts\create-dock-shortcut.ps1
```

环境变量：

| 变量 | 默认值 | 说明 |
|---|---|---|
| `WORKBENCH_WIDTH` | `420` | 窄栏宽度（逻辑像素） |
| `WORKBENCH_HOTKEY` | — | 可选：注册一个显示/收起快捷键 |
| `WORKBENCH_NO_BLUR` | — | 设为 `1` 关闭失焦收起（调试用） |
| `WORKBENCH_AUTOSTART` | — | 设为 `1` 让侧边栏随登录启动 |

## 常见问题

### 直接双击 `web/index.html` 打不开？

`web/index.html` 只是 Vite 的入口模板，引用了 `/src/main.tsx`，不能通过 `file://` 直接打开。构建后的 `dist/index.html` 使用绝对资源路径和 `/api` 接口，也必须由服务托管。

正确方式：

- 生产：`cd web && pnpm install && pnpm build`，然后启动 FastAPI，打开 <http://127.0.0.1:8787>
- 开发：先启动后端，再 `cd web && pnpm dev`，打开 <http://127.0.0.1:5173>（已代理 `/api` 到 8787）
- 或者直接运行 `scripts\start-server.ps1`（缺少 `web/dist` 时会自动构建）

### 同事没有 Node.js 能运行吗？

需要先构建一次前端。可以由你构建后把 `web/dist` 一起提供；构建产物本身不依赖 Node，但仍需启动后端服务。

## 配置

所有配置都可以通过环境变量覆盖；界面里的「设置」会保存到本地数据库。

| 变量 | 默认值 | 说明 |
|---|---|---|
| `WORKBENCH_DB` | `data/workbench.db` | 工作台数据库 |
| `HERMES_HOME` | `~/.hermes` | Hermes 主目录 |
| `HERMES_DB` | `$HERMES_HOME/state.db` | 只读源数据库 |
| `HERMES_BIN` | `$HERMES_HOME/bin/hermes.exe` | Hermes 可执行文件 |
| `HERMES_ENV` | `$HERMES_HOME/.env` | 读取 `DEEPSEEK_API_KEY`、`FEISHU_APP_ID`、`FEISHU_APP_SECRET` |
| `HERMES_CHANNEL_DIR` | `$HERMES_HOME/channel_directory.json` | 自动发现飞书会话 |
| `HERMES_OUTPUTS` | `$HERMES_HOME/outputs`（存在时） | 首次启动的交付物扫描根 |
| `HERMES_API_URL` | `http://127.0.0.1:8642` | AI 助手使用的 Hermes 网关接口地址 |
| `HERMES_API_KEY` | Hermes `.env` 里的 `API_SERVER_KEY` | AI 助手访问网关接口的密钥（运行时读取，不落库） |

AI 与飞书密钥的读取顺序：**环境变量 → Hermes 的 `.env`**。工作台不会把密钥写入数据库。

### 本地配置（`data/local.json`）

个人或团队的分类、工作类型、默认扫描目录可以放在 `data/local.json`，该文件已被 `.gitignore` 排除，不会进入公开仓库：

```json
{
  "taxonomy": {
    "categories": [
      {
        "name": "产品研发",
        "color": "#5B7CFA",
        "description": "需求、开发、测试与发布",
        "subcategories": ["需求与设计", "开发实现"]
      }
    ],
    "work_types": ["技术研发", "测试验证"]
  },
  "deliverable_roots": [
    {
      "label": "Hermes 输出",
      "path": "D:\hermes\outputs",
      "enabled": true,
      "depth": 4
    }
  ]
}
```

- 分类在页面加载时通过 `/api/meta/taxonomy` 读取；没有配置则使用内置通用分类。
- `deliverable_roots` 只在首次初始化数据库时生效；之后可在「文件资料 → 路径管理」增删。
- 该文件适合放不适合公开的业务分类和本机路径；密钥仍放在环境变量或 Hermes `.env`。

## 私有扩展（可选）

公开仓库只包含通用能力。不想开源的功能可以放在两个已被 gitignore 的目录：

- 后端：`backend/app/private/__init__.py`，实现 `register_private(app)`，在里面注册私有路由/服务
- 前端：`web/src/private/index.tsx`，导出 `routes` 和 `nav`

```tsx
export const nav = [{ to: "/private/demo", label: "私有功能" }];
export const routes = [{ path: "private/demo", element: <DemoPage /> }];
```

启动时公共代码会自动发现并加载；没有这些文件时完全无感。私有代码建议放在独立的私有仓库中做版本管理，它们不会随公开仓库提交。

## 使用流程

1. 正常在飞书和 Hermes 工作；Hermes 按规则在回复末尾输出 `[[WB_START]]` 或 `[[WB_ADD]]` 标记。
2. 工作台自动建单，并回一条汇总：`新增 T0037《...》`，不需要再回复确认。
3. 工作过程中，任务自动累积问题、决策、里程碑与交付物。
4. 完成时 Hermes 输出 `[[WB_DONE]]`，工作台自动归档并标记最终版，回一条完成汇总。
5. 所有任务都有统一的 T 编号，活动任务保持连续（T0001 到 T000N）。删除或合并任务会释放它的编号，新任务顺延；中间留下空档时用 `python -m app.cli compact-codes` 紧凑（默认只列出会改哪些编号，加 `--apply` 执行，任务文件夹会跟着改名）。
6. 收件箱只保留真正的候选；3 天未处理且没有归属任务的条目自动归档，已归属任务的自动写入任务进展。
7. 在工作台里做的任务：打开任务详情点「AI 对话」，直接说明要做什么。编号、目录、会话都是现成的，不需要任何标记。

工作台右上角的「检查新任务」可以立即触发同步和最近 24 小时回扫。

飞书 / Hermes 的持久规则模板见 [docs/feishu-agent-rules.md](docs/feishu-agent-rules.md)。

## 目录结构

```text
task-workbench/
├─ backend/
│  ├─ app/
│  │  ├─ api/          # REST 接口
│  │  ├─ ingest/       # 只读同步 Hermes
│  │  ├─ ai/           # 抽取、校验、去重
│  │  ├─ services/     # 任务、交付物、通知、工作流
│  │  └─ main.py       # FastAPI 入口（同时托管 web/dist）
│  └─ tests/
├─ web/                # React + Vite 前端
├─ scripts/            # 启动、备份、图标、快捷方式
├─ assets/             # 应用图标
├─ data/               # 运行时数据（已 gitignore）
└─ README.md
```

## 测试

```powershell
cd backend
..\.venv\Scripts\python.exe -m pytest -q
```

前端类型检查与构建：

```powershell
cd web
pnpm build
```

## 隐私与安全

- 源数据库只读：`mode=ro` + `PRAGMA query_only=ON`，从不写回 Hermes。
- 服务只监听 `127.0.0.1`，默认无鉴权，请勿暴露到公网。
- 文件扫描只读取元数据（路径、大小、时间），不读取、不复制、不上传文件内容。
- 打开/预览文件只允许已配置的扫描根目录。
- 飞书与 AI 密钥运行时读取，不落库、不写日志。
- `data/` 已加入 `.gitignore`；分享源码时不要提交本地数据库和日志。

## 已知限制

- 只同步你与 Hermes 的对话；其他人的私聊、群聊、云文档不在范围内。
- AI 抽取会调用外部模型接口；可在设置中关闭。
- 单用户、无登录；适合本机使用。
- Windows 启动脚本依赖 PowerShell；后端与前端本身跨平台。

## License

[MIT](LICENSE)
