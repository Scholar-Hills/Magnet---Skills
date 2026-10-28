# 红笔改稿 · 独立网页应用

把一篇通知、邮件、推文或说明稿交进来，先确认「给谁看 / 要达到什么 / 最怕什么」，
再逐句拿到批注：哪一句有问题、为什么、往哪个方向改。改不改由你自己决定。

这个目录是 `red-pen` Skill 的网页外壳。**校验器没有被重写、没有被放宽**：
批注能不能上页面，由仓库里的 `red-pen/scripts/redpen.py review` 说了算。

## 来源与许可

- **复用（原样，未改一个字）**：`red-pen/scripts/redpen.py`、`anchor.py`、`banned_words.py`
  经 `scripts/sync_engine.py` 逐字节复制到 `engine/`，`engine/MANIFEST.json` 记着来源提交与
  每个文件的 SHA-256。批注锚定、六道闸门、红笔页渲染、版本对比、`check` 复核全部来自这里。
- **复用（只读调用）**：`workspace.py` 只通过 CLI 调 `init` / `brief set` / `context` / `review`
  / `stats` / `check`，不复制任何判定逻辑。
- **新写**：`server.py`（HTTP、会话隔离、限流、任务调度）、`llm.py`（模型通道与提示词）、
  `engine_bridge.py`（把引擎的定位区间换算成页面坐标）、`static/`（前端）、`tests/`（验收脚本）、
  `scripts/sync_engine.py`（同步与哈希）、`scripts/doctor.py`（上线前自检）。
- **许可**：整个仓库为 MIT，Copyright (c) 2026 学霸山丘技术团队，见根目录 `LICENSE`。
  本目录新增代码同样适用该许可；引擎副本保留原版权与许可，未做任何修改。

## 跑起来

```bash
cd apps/red-pen
python3 scripts/sync_engine.py          # 把 red-pen 引擎同步进 engine/（首次必做）
python3 scripts/doctor.py               # 自检：运行时 / 引擎哈希 / 存储 / 模型试调
PORT=8787 python3 server.py             # 打开 http://127.0.0.1:8787
```

只需要 Python 3.8+ 标准库，没有任何第三方依赖。

`doctor.py` 是给「配模型配不对」这件事写的：它把四步按顺序查一遍，最后只留一句结论和一个下一步。
模型那一步会真的发一次最小请求（不想联网加 `--offline`），端点怎么回就怎么说——
401 说 key 不对，欠费说去充值、配置不用动，连不上说查网络。

## 模型：三种状态，如实区分

模型调用在**服务端**完成，浏览器里没有任何密钥。按下面的顺序取配置：

| 优先级 | 来源 | 说明 |
|---|---|---|
| 1 | 环境变量 `REDPEN_LLM_BASE_URL` / `REDPEN_LLM_API_KEY` / `REDPEN_LLM_MODEL` | 任意 OpenAI 兼容的 `/chat/completions` 端点 |
| 2 | `apps/red-pen/config.local.json`（已在 `.gitignore`） | 字段同上：`base_url` / `api_key` / `model`，可加 `json_mode`、`allow_mock` |
| 3 | 都没有 | 页面显示「还没有配置模型」，点生成会 503 并说明缺哪一项 |

**模拟通道**：`REDPEN_ALLOW_MOCK=1` 时启用。批注由本地模板生成，每条批语带「【模拟】」前缀，
页面顶部有「模拟批注」标记，结果页有整幅说明。它只用来跑通「收稿 → 校验 → 定位 → 下载」，
**不是模型读稿子写出来的意见，不能当作验收结果**。

```bash
# 真实模型
REDPEN_LLM_BASE_URL=https://api.deepseek.com/v1 \
REDPEN_LLM_API_KEY=sk-... \
REDPEN_LLM_MODEL=deepseek-chat \
PORT=8787 python3 server.py
```

## 和引擎的关系

```
server.py         HTTP 路由、会话隔离、频率限制、任务调度
workspace.py      只通过 CLI 调引擎：init / brief set / context / review / stats / check
llm.py            模型通道 + 提示词 + 解析；返回的批注一律「未校验」
engine_bridge.py  只读：把引擎的定位结果换算成纯文本坐标，供页面渲染
engine/           red-pen 引擎的逐字节副本（scripts/sync_engine.py 同步，MANIFEST.json 记哈希）
static/           前端三件套 + 合成示例
tests/            e2e.py（接口层）、browser.mjs（1440 / 390 两档 + 键盘）
```

几条硬边界：

- **不复制闸门。** 锚定率、引文长度、改法预算、重复引文、形状校验全部由引擎判定。
  应用层只负责把 `[ERROR]` 原话交回页面。
- **不手改产物。** `marks.json` 与 `review.html` 是引擎写的。页面自己排版（用 `draft_text`
  与定位区间重新渲染），下载的文件仍是引擎原样渲染的那一份，可被 `redpen.py check` 复核。
- **不改稿子。** `draft.*` 从 `init` 落地就是只读。用户改稿走同一个 slug 再 `init`，
  引擎把上一版整个归档进 `history/v<N>/`；原样提交不会升版。
- **不替用户重写。** 提示词要求 `fix` 只针对被引那一句，引擎另有长度预算兜底。

## 数据与隐私

- 每个访客一个会话目录：`$REDPEN_DATA_DIR/sessions/<sid>/`，`sid` 是 32 位十六进制随机串，
  存在 HttpOnly Cookie 里。别人的稿件与下载件互相看不到（e2e 里有这条用例）。
- 稿件只用于当次批注。**提交前**在「确认目的」页写明：稿件正文与三条标准会发送给所配置的
  模型服务；校验与报告生成都在服务端本地完成，不上传。
- 服务端日志只记方法、路径、状态码，不记请求体。
- 输入上限 20000 字；交稿 30 次/小时、生成 10 次/小时（按会话），全局同时最多 4 个任务。
- 同一个 `request_id` 重复提交会复用同一个任务，不会重复建。

## 已实测（2026-10-28 本机真实跑过）

```bash
python3 tests/e2e.py        # 58 项：58 通过
node tests/browser.mjs      # 40 项：40 通过（需 playwright-core 与本机 Chromium）
```

覆盖：提示词拼装（含 JSON 例子不被当成占位符）→ 收稿 → 生成 → 过闸 → 定位 → 下载；改一句生成
第 2 版且第 1 版仍可查看；原样提交不升版；错引文被单列成「未能定位」；形状不合格被引擎拒收且
应用如实转述；模型失败后输入保留、换正常服务可重试成功；未配置模型时 503 并说清缺什么；会话
隔离；超长稿件 413；同一 request_id 复用任务；端点报错归类（欠费 / 鉴权 / 限流 / 其他）；
`doctor.py` 缺配置时不假装通过、配齐后能过且不回显完整密钥；1440 / 390 两档主流程；
键盘 Enter 定位批注；下载件可打开。

**真实模型这一段没有验成**，如实记录：

- 提示词拼装曾经是坏的（`SYSTEM_PROMPT.format()` 把 `{"marks": …}` 的大括号当占位符，
  抛 `KeyError '"marks"'`），只有模拟通道能跑。已修，并补了 5 项不联网的回归用例。
- 修好之后接真实端点，试了本机能拿到的几个 key，**没有一个能跑出批注**：
  一个返回 401；一个通过鉴权但聊天接口返回 `HTTP 402 Insufficient Balance`；
  DashScope 的两个 key 能列模型、聊天接口却返回 `400 type=Arrearage`（账户欠费）。
  所以「模型批注写得好不好」这一项仍是空白，不能按「已验证」讲。
- 应用对这几类失败都如实显示（401 说「端点拒绝了这次调用」，402 / 400 Arrearage 说「欠费或余额
  不足，充值后直接重试，配置不用改」），输入保留、可重试。归类逻辑有 6 项本地假端点用例兜着。

**其他没测到的**：跨模型对比（`AGENTS.md` 第 2 条要求 3 篇稿子 × 每篇 ≥5 条批注、至少 1 篇到 v2，
没有可用模型就没法做）；真人试用；上线后的未登录访问（部署后单独验证）。

## 部署

单端口 HTTP 服务，监听 `$PORT`、绑定 `0.0.0.0`，静态资源由同一个进程提供。

```bash
# 平台侧只需把 PORT 注入进来
python3 server.py
```

部署前先删掉本机的 `.data/`：那是访客数据，会随目录一起上传到沙箱。

**模型凭据怎么进沙箱（这一条必须由人来定）**：发布工具只注入 `PORT`，不注入任何模型凭据，
沙箱里也没有平台代付的模型通道。所以线上实例要用模型，只有两条路：

1. `config.local.json`（已在 `.gitignore`，不会被提交）：字段 `base_url` / `api_key` / `model`。
   它随目录上传到沙箱，但没有任何路由能读到它——静态目录只开放 `static/`，`/config.local.json`
   会 404。密钥只留在服务端进程里。
2. 平台的云服务通道（无密钥，浏览器直连模型）。这次点过开通，确认框被关掉了
   （`cancelled: true`，工具回的是「继续用本地实现」），所以当前版本按本地实现走：
   模型调用在服务端，凭据由部署方提供。通道开通后可以把模型调用挪到浏览器侧、
   服务端只保留过闸，这一条还没实现。

上线前后都用 `python3 scripts/doctor.py` 验一遍：它会说清当前实例到底连不连得上模型，
不用等访客点「生成」才发现。

`.data/` 里的访客稿件不会进仓，也不会随发布上传（发布前删除）。

## 已知边界

- 只收粘贴文本与 TXT；`.md` / `.docx` / `.html` 引擎支持，但这一版界面没开。
- 一次只处理一篇稿子（一个会话一个 `draft-01` 工作区）。
- 会话数据落在本地磁盘，沙箱重启即失效；没有账号体系，也没有跨设备续看。
- 模拟通道的批语是模板，不针对内容；它只证明链路通，不证明模型好。
