# 论文监听器（Paper Listener）

自动收集 **AI 多模态安全** 方向的最新论文：从 arXiv 和 OpenAlex 抓取，
按「多模态 × 安全」关键词粗筛，可选 LLM 精筛打分，输出 Markdown 日报。
同时抓取 AI 相关新闻 RSS（只取标题与摘要），日报附带「新闻与资讯」小节。
自带 Web 应用：仪表盘、定时抓取、回溯扫描（自选年月区间，数量统计 + 主题分类）、在线配置。

## 界面预览

<table>
  <tr>
    <td width="58%"><img src="docs/screenshots/dashboard.png" alt="仪表盘：论文索引、主题分布、会议截稿与 LLM 用量"></td>
    <td width="42%"><img src="docs/screenshots/ideas.png" alt="创意工坊：Agent 发散生成的创意档案"></td>
  </tr>
  <tr>
    <td><img src="docs/screenshots/scan.png" alt="回溯扫描：扫描区间、论文清单与统计"></td>
    <td><img src="docs/screenshots/settings.png" alt="系统设置：定时、LLM、邮件、数据源"></td>
  </tr>
</table>

![监控配置](docs/screenshots/config.png)

<p>
  <img src="docs/screenshots/mobile.png" alt="移动端布局" width="280">
</p>

> 截图取自本地运行实例，界面使用「纸本索引」视觉风格；移动端自动切换为底部标签栏。

## 安装

```bash
pip install -r requirements.txt
```

要求 Python 3.10+。

## 使用

### Web 应用（推荐）

```bash
python webapp.py            # 打开 http://127.0.0.1:5000
```

- **仪表盘**：库内论文浏览（按主题/刊物筛选）、主题分布、近 7 天资讯、每日 token 用量、
  会议截稿提醒；页眉可直接「抓取论文 / 抓取新闻」
- **回溯扫描**：自选起止年月（如 2023-03 ~ 2025-12，留空默认最近 24 个月），
  扫描监控刊物范围内的论文，规则自动主题分类，
  展示按主题/刊物/月份的数量统计；可再点「LLM 精修分类」提高归类准确度
- **监控配置**：在线修改监控刊物类别、抓取刊物、关键词组、主题分类与回溯区间
- **系统设置**：定时任务、LLM 接口、邮件推送、数据源、摘要翻译、创意工坊与服务端口
- **创意工坊**：把资讯与论文摘要交给 Agent 发散成创意，可归档并发送到邮箱
- 应用运行期间按 `schedule`（默认每天 09:30）自动抓取，结果入库 `state/papers.db`

### 命令行

```bash
python main.py                # 按 config.yaml 的 window.paper 抓取（默认前一天 8:00 → 今天 8:00）
python main.py --days 7       # 覆盖窗口，抓最近 7 天
python main.py --weekly       # 生成周报（只读本地数据，不抓取）并按配置发送
python main.py --no-llm       # 跳过 LLM 精筛，纯关键词模式
```

> Windows 下如果 `python` 命令异常，改用 `py main.py`。

运行后日报写入 `output/YYYY-MM-DD.md`，同时论文入库 `state/papers.db`。
已报告过的论文记录在 `state/seen.json`，重复运行不会重复推送；想重置历史删掉该文件即可。
上次成功运行时间记录在 `state/last_run.json`，停机后下次运行会自动回补窗口缺口。

## 启用 LLM 精筛（推荐）

粗筛结果通常有几十上百篇、噪声较多，LLM 精筛会对每篇摘要做相关性评分（0-10），
只保留达到阈值的论文并按分数排序。

1. 在 `config.yaml` 的 `llm` 段配置 `base_url` 和 `model`（任意 OpenAI 兼容接口均可）
2. 把 API key 写入环境变量（默认读取 `OPENAI_API_KEY`）：

```powershell
# PowerShell
setx OPENAI_API_KEY "sk-..."
```

未配置 key 时自动降级为纯关键词模式，程序照常运行。

打分按批进行（`llm.batch_size`，默认 25 篇/请求），摘要截断到 `summary_chars`（默认 240 字符），
同样内容的论文结果会缓存 30 天（`llm.cache_days`），重跑不再消耗 token；
每日用量上限由 `llm.token_budget_daily` 控制（默认 30000），超限后剩余论文保留不打分。
当日用量记录在 `state/token_usage.json`，仪表盘可直接看趋势。

## 摘要中译

日报里最终入选论文的摘要会自动翻译成中文（`translate` 段）：

- `provider: auto`（默认）：配了 LLM key 就用 LLM 批量翻译（质量最好，计入每日 token 预算），
  否则走 MyMemory 免费接口；也可强制 `llm` / `mymemory` / `none`
- `max_chars`：只翻译摘要前 N 个字符（默认 400）
- 翻译失败或额度用尽的条目自动保留英文原文，不影响日报生成
- MyMemory 匿名额度有限，可在 `translate.email` 填邮箱提升每日额度

## 邮件推送（可选）

1. 在 `config.yaml` 的 `mail` 段填写 `host`、`port`、`user`、`to`；
   465 端口用 `ssl: true`，587 端口用 `ssl: false` + `starttls: true`；
2. 邮箱授权码写入环境变量（变量名由 `password_env` 指定，默认 `SMTP_PASSWORD`）：

```powershell
# PowerShell
setx SMTP_PASSWORD "授权码"
```

3. 将 `mail.enabled` 改为 `true`。

邮件为 multipart/alternative：纯文本部分放日报 Markdown 原文，HTML 部分由同一份 Markdown 渲染，
两者内容一致。发送失败按 2s/4s 退避重试 3 次，失败只记录日志，不影响本地日报与入库。
当天无新内容时默认不发送，可用 `mail.send_when_empty` 改为始终发送。
抓取或周报异常时会另发一封「运行失败」告警（`mail.alert_on_failure`，默认开启）。

## 创意工坊（Agent）

Web 导航「05 创意工坊」（`/ideas`）把抓到的外部资讯变成可执行的创意，而不是再做一次摘要。
Agent 分五步，每步都可单独观察：

1. **采集 Collect**：RSS 新闻归档、已入库论文摘要、页面手动粘贴的笔记（可混用）；
2. **策展 Curate**：LLM 把原料聚类成若干「有张力」的主题（每条原料只归一个主题）；
3. **发散 Diverge**：每个主题强制交替使用四类透镜——反向思考 / 跨域迁移 / 极端约束 / 组合创新，
   温度默认 0.9；提示词禁止「用 AI 提升效率」这类空话，要求写清机制、使用者、场景与第一步；
4. **收敛 Converge**：模型自评新颖度（novelty）与可行性（feasibility），按
   `0.6×新颖 + 0.4×可行` 排序，并用标题归一化 + 相似度（≥0.82）去重，同时跳过与历史归档重复的创意；
5. **归档 Archive**：追加 `state/ideas.jsonl`、生成 `output/ideas/<run_id>.md`、
   元信息写入 `state/last_ideas.json`。

邮件：页面「发送本期到邮箱」按钮手动发送；也可在系统设置开启「创意定时生成」，
每周固定时间自动生成并在 `send_email` 为真时发送。两者都复用现有 SMTP 配置，
发送时不会覆盖日报文件。

配置在 `config.yaml` 的 `ideas` 段（`themes` / `per_theme` / `max_ideas` / `temperature` /
`source_days` / `use_news` / `use_papers` / `schedule` 等），也可在「系统设置」页调整。
创意 Agent 必须有 LLM：未配置 API Key 时会直接报错而不是降级，避免产出无意义的模板化点子。

## 日志

所有运行输出（含各数据源的失败原因）同时写入 `logs/app.log`，每条带时间戳，
含「失败/错误/异常」的行标为 `[ERROR]`；文件超过 5MB 时下次启动自动轮转为 `app.log.1`。
日志路径可用 `config.yaml` 的 `logging.file` 修改。

## 自定义监控方向

所有规则都在 `config.yaml`（大多也可在 Web「配置」页修改）：

- `research`：**研究主题画像**（`name` / `description` / `relevant` / `irrelevant` / `topic_hint`），
  决定 LLM 打分时如何判断相关性。换研究方向只改这一块，无需改代码
- `keywords`：粗筛关键词。**组名和内容完全自定义**（如「模态 / 安全」「输入 / 风险」），
  组间 AND、组内 OR；只写一个组即单条件筛选，也可直接写成单个列表。
  Web「配置」页支持增删关键词组
- `topics`：主题分类桶（主题名 → 关键词），规则分类用；「其他」为兜底桶
- `sources.arxiv.categories`：监听的 arXiv 分类
- `sources.dblp`：按刊物 TOC 精确抓取（默认启用，无配额限制，覆盖表内全部 16 个刊物），
  标题预筛后经 CrossRef 按 DOI 补摘要（`enrich_max` 控制单次补摘要上限），
  补不到摘要的用标题规则兜底
- `sources.openalex.searches`：OpenAlex 检索式（补充摘要更全，但有每日配额）
- `sources.openalex.mailto`：建议填邮箱，进入 OpenAlex 礼貌池
- `sources.news`：新闻 RSS 源（默认启用）。`feeds` 为源列表，只解析 feed 的标题/摘要/时间，
  不抓正文；`max_per_feed` 控制单源条数；`keywords` 非空时按标题/摘要过滤。
  新闻使用独立的 `window.news` 窗口，只写入日报与 `seen.json`，不进入论文库
- `llm`：LLM 精筛。`threshold` 分数线；`batch_size` 每请求打分篇数（默认 25）；
  `summary_chars` 摘要截断长度（默认 240）；`token_budget_daily` 每日 token 上限
  （默认 30000，超限后剩余论文保留不打分）；`cache_days` 打分缓存保留天数（默认 30）；
  `abstract_max_chars` / `workers` 仅用于扫描回溯时的主题精修
- `venues`：重点期刊/会议表（默认读项目根目录的 `重要期刊会议时间表.xlsx`），
  命中表内刊物的论文会标注简称，并列出 `ddl_remind_days` 天内的会议截稿提醒；
  `venues.categories` 决定监控表中哪些「类型」的刊物（默认人工智能、网络与信息安全）；
  `venues.restrict_daily`（默认 true）让日常抓取的 OpenAlex 检索也限定在这些刊物内
  （arXiv 预印本不受限，仍全量监听）
- `window.paper` / `window.news`：检索窗口。`anchor_hour` 为每日边界（默认 8 点），
  `lookback_hours` 为回溯长度（默认 24，即前一天 08:00 → 今天 08:00，可设 72/168 等长窗口），
  `max_backfill_days` 控制停机后最多补抓多少天；论文与新闻窗口相互独立
- `weekly`：周报配置。`days` 汇总最近天数，`top_per_topic` / `news_top` 控制每主题与动态条数，
  `dir` 为输出目录；周报只读本地论文库与新闻归档（`state/news_archive.jsonl`），
  **不重新抓取、不调用 LLM**
- `schedule.weekly`：Web 内置周报定时（默认周一 09:45）；生产环境建议用 systemd timer
- `schedule`：Web 应用内置定时任务时间；`scan.start` / `scan.end`：
  回溯扫描的起止年月（`YYYY-MM`，含当月，留空 = 最近 24 个月），`scan.max_results` 为抓取上限

## 项目结构

```
├── config.yaml           # 全部配置（关键词、主题桶、数据源、LLM、刊物表、定时）
├── main.py               # CLI 入口
├── webapp.py             # Web 应用入口（Flask + APScheduler）
├── templates/            # Web 页面模板
├── src/
│   ├── paper.py          # Paper 数据结构、DOI/arXiv ID 归一化
│   ├── sources/          # arXiv / OpenAlex 抓取（含大范围分页回溯）
│   ├── sources/rss.py    # 通用 RSS/Atom 新闻抓取（只读标题与摘要）
│   ├── pipeline.py       # 去重 → 粗筛 → 精筛 → 刊物标注 → 主题分类 → 入库 → 日报
│   ├── window.py         # 检索窗口解析（锚点对齐、长窗口、停机补偿）
│   ├── weekly.py         # 周报生成（本地汇总，不抓取、不调 LLM）
│   ├── news_archive.py   # 新闻 JSONL 归档，供周报使用
│   ├── scan.py           # 回溯扫描（自选年月区间）+ LLM 精修分类
│   ├── topics.py         # 规则主题分类
│   ├── db.py             # SQLite 持久化（papers / scans / llm_cache 表）
│   ├── logger.py         # 控制台 + 文件双写日志（按级别标注、自动轮转）
│   ├── venue_sources.py  # 刊物表 → OpenAlex source id 解析（带缓存）
│   ├── llm.py            # LLM 相关性评分与主题分类（并发 + 重试）
│   ├── venues.py         # 重点期刊/会议表解析、匹配与截稿提醒
│   ├── translate.py      # 摘要中译：LLM 优先，MyMemory 兜底
│   ├── ideas.py          # 创意工坊 Agent：采集 → 聚类 → 四透镜发散 → 评分去重 → 归档
│   ├── mailer.py         # 日报邮件：Markdown→HTML 渲染 + SMTP 发送（重试）
│   └── digest.py         # Markdown 日报生成
├── state/                # seen.json / papers.db / news_archive.jsonl / ideas.jsonl 等（自动生成）
├── logs/                 # app.log 运行日志（自动生成、自动轮转）
└── output/               # 日报（output/）、周报（output/weekly/）、创意报告（output/ideas/）
```

## 测试

```bash
python -m pytest tests/ -q
```
