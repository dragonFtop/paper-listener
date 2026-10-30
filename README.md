# 论文监听器（Paper Listener）

自动收集 **AI 多模态安全** 方向的最新论文：从 arXiv 和 OpenAlex 抓取，
按「多模态 × 安全」关键词粗筛，可选 LLM 精筛打分，输出 Markdown 日报。
自带 Web 应用：仪表盘、定时抓取、两年回溯扫描（数量统计 + 主题分类）、在线配置。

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

- **仪表盘**：库内论文浏览（按主题/刊物筛选）、主题分布、会议截稿提醒、「立即抓取一次」
- **两年扫描**：一键扫描近两年监控刊物范围内的论文，规则自动主题分类，
  展示按主题/刊物/月份的数量统计；可再点「LLM 精修分类」提高归类准确度
- **配置**：在线修改监控刊物类别、关键词、定时时间、扫描年限等
- 应用运行期间按 `schedule`（默认每天 09:30）自动抓取，结果入库 `state/papers.db`

### 命令行

```bash
python main.py                # 按 config.yaml 的 fetch.days（默认 3 天）抓取
python main.py --days 7       # 抓最近 7 天
python main.py --no-llm       # 跳过 LLM 精筛，纯关键词模式
```

> Windows 下如果 `python` 命令异常，改用 `py main.py`。

运行后日报写入 `output/YYYY-MM-DD.md`，同时论文入库 `state/papers.db`。
已报告过的论文记录在 `state/seen.json`，重复运行不会重复推送；想重置历史删掉该文件即可。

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

## 自定义监控方向

所有规则都在 `config.yaml`（大多也可在 Web「配置」页修改）：

- `keywords.modality` / `keywords.safety`：粗筛关键词，标题+摘要需两组各命中至少一词
- `topics`：主题分类桶（主题名 → 关键词），规则分类用；「其他」为兜底桶
- `sources.arxiv.categories`：监听的 arXiv 分类
- `sources.dblp`：按刊物 TOC 精确抓取（默认启用，无配额限制，覆盖表内全部 16 个刊物），
  标题预筛后经 CrossRef 按 DOI 补摘要（`enrich_max` 控制单次补摘要上限），
  补不到摘要的用标题规则兜底
- `sources.openalex.searches`：OpenAlex 检索式（补充摘要更全，但有每日配额）
- `sources.openalex.mailto`：建议填邮箱，进入 OpenAlex 礼貌池
- `llm.threshold`：LLM 精筛分数线；`llm.workers`：并发评分数
- `venues`：重点期刊/会议表（默认读项目根目录的 `重要期刊会议时间表.xlsx`），
  命中表内刊物的论文会标注简称，并列出 `ddl_remind_days` 天内的会议截稿提醒；
  `venues.categories` 决定监控表中哪些「类型」的刊物（默认人工智能、网络与信息安全）；
  `venues.restrict_daily`（默认 true）让日常抓取的 OpenAlex 检索也限定在这些刊物内
  （arXiv 预印本不受限，仍全量监听）
- `schedule`：Web 应用内置定时任务时间；`scan`：回溯扫描年限与上限

## 项目结构

```
├── config.yaml           # 全部配置（关键词、主题桶、数据源、LLM、刊物表、定时）
├── main.py               # CLI 入口
├── webapp.py             # Web 应用入口（Flask + APScheduler）
├── templates/            # Web 页面模板
├── src/
│   ├── paper.py          # Paper 数据结构、DOI/arXiv ID 归一化
│   ├── sources/          # arXiv / OpenAlex 抓取（含大范围分页回溯）
│   ├── pipeline.py       # 去重 → 粗筛 → 精筛 → 刊物标注 → 主题分类 → 入库 → 日报
│   ├── scan.py           # 两年回溯扫描 + LLM 精修分类
│   ├── topics.py         # 规则主题分类
│   ├── db.py             # SQLite 持久化（papers / scans 表）
│   ├── venue_sources.py  # 刊物表 → OpenAlex source id 解析（带缓存）
│   ├── llm.py            # LLM 相关性评分与主题分类（并发 + 重试）
│   ├── venues.py         # 重点期刊/会议表解析、匹配与截稿提醒
│   └── digest.py         # Markdown 日报生成
├── state/                # seen.json / papers.db / venue_sources.json（自动生成）
└── output/               # 日报输出目录
```

## 测试

```bash
python -m pytest tests/ -q
```
