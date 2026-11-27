"""创意工坊 Agent：外部资讯 → 主题聚类 → 多视角发散 → 评分去重 → 归档 / 邮件。

Agent 流程（每步独立、可观测、失败可降级）：
1. 采集 Collect：RSS 新闻归档 / 已入库论文摘要 / 手动粘贴文本；
2. 策展 Curate：LLM 把原料聚类成若干「可碰撞」的主题（带张力描述）；
3. 发散 Diverge：每个主题用四类透镜（反向/跨域/极端约束/组合）生成 idea，温度较高；
4. 收敛 Converge：自评新颖度 / 可行性，按标题与语义去重、排序、截断；
5. 归档 Archive：JSONL 追加 + Markdown 期号 + last_run 元信息，供页面与邮件使用。

与论文打分不同，本模块优先追求「非显然」而不是「相关」：提示词禁止空话，
要求落到具体机制、用户场景与一周内可验证的第一步。
"""

from __future__ import annotations

import difflib
import json
import os
import re
import time
from datetime import datetime, timedelta
from pathlib import Path

import requests

from . import db as db_mod
from . import llm, news_archive

# 四类发散透镜：每期轮换强调，避免所有 idea 长得一样
LENSES = [
    ("反向思考", "假设主流做法失效、被禁止或被反向操作，会诞生什么"),
    ("跨域迁移", "把其他行业或学科里成熟的机制移植到这个主题"),
    ("极端约束", "在成本、隐私、算力、时间等极端约束下重新设计"),
    ("组合创新", "强制组合两个看似无关的原料要素，制造新场景"),
]


def _norm_title(title: str) -> str:
    """标题归一化：保留中英文与数字，用于原料/创意去重。"""
    return re.sub(r"[^0-9a-z\u4e00-\u9fff]+", "", (title or "").lower())


class BudgetExceeded(RuntimeError):
    """当日 token 预算用尽。"""


# ---------------- 采集 ----------------


def _clean(text: str, limit: int) -> str:
    return re.sub(r"\s+", " ", text or "").strip()[:limit]


def collect(cfg: dict, manual_text: str = "", use_news: bool = True,
            use_papers: bool = True, now: datetime | None = None) -> list[dict]:
    """采集原料，返回 [{title, text, source, date}]，已按标题去重并截断。"""
    ideas_cfg = cfg.get("ideas", {}) or {}
    days = max(1, int(ideas_cfg.get("source_days", 7)))
    limit = max(5, int(ideas_cfg.get("max_items", 40)))
    now = now or datetime.now().astimezone()
    items: list[dict] = []
    seen: set[str] = set()

    def add(title: str, text: str, source: str, date: str) -> None:
        title = _clean(title, 120)
        key = _norm_title(title)
        if not title or (key and key in seen):
            return
        if key:
            seen.add(key)
        items.append({"title": title, "text": _clean(text, 700),
                      "source": source, "date": date})

    if manual_text.strip():
        chunks = [c.strip() for c in re.split(r"\n\s*\n", manual_text) if c.strip()]
        for chunk in chunks[:8]:
            first = chunk.splitlines()[0][:80]
            add(first, chunk, "手动输入", now.date().isoformat())

    if use_news:
        since = (now - timedelta(days=days)).isoformat(timespec="seconds")
        path = (cfg.get("state", {}) or {}).get(
            "news_archive_file", "state/news_archive.jsonl")
        for n in news_archive.load_since(path, since)[:limit]:
            add(n.get("title") or "", n.get("summary") or "",
                n.get("source") or "RSS", (n.get("published") or "")[:10])

    if use_papers:
        db_file = (cfg.get("state", {}) or {}).get("db_file", "state/papers.db")
        try:
            conn = db_mod.connect(db_file)
            try:
                rows = db_mod.query_papers(conn, limit=min(30, limit))
            finally:
                conn.close()
            for p in rows:
                add(p.get("title") or "",
                    p.get("abstract_zh") or p.get("abstract") or "",
                    p.get("venue_tag") or p.get("source") or "论文",
                    (p.get("published") or "")[:10])
        except Exception as e:  # noqa: BLE001 - 取论文失败不影响其他原料
            print(f"  [ideas] 读取论文失败：{e}")

    return items[:limit]


# ---------------- LLM ----------------


def _extract_json(text: str):
    """从模型输出中截取第一个 JSON 对象或数组。"""
    text = (text or "").strip()
    for op, cl in (("[", "]"), ("{", "}")):
        start = text.find(op)
        end = text.rfind(cl)
        if start != -1 and end > start:
            try:
                return json.loads(text[start:end + 1])
            except json.JSONDecodeError:
                continue
    raise ValueError("模型未返回可解析的 JSON")


def _chat(llm_cfg: dict, system: str, user: str, temperature: float,
          max_tokens: int = 4096, retries: int = 2) -> tuple[str, int]:
    """调用 OpenAI 兼容接口，返回 (内容, tokens)，并累计当日用量。"""
    env = llm_cfg.get("api_key_env", "OPENAI_API_KEY")
    api_key = os.environ.get(env, "")
    if not api_key:
        raise RuntimeError(f"未设置环境变量 {env}，创意 Agent 需要 LLM 才能发散")
    usage_file = llm_cfg.get("token_usage_file", "state/token_usage.json")
    budget = int(llm_cfg.get("token_budget_daily", 0) or 0)
    used = llm.load_usage(usage_file)
    if budget and used >= budget:
        raise BudgetExceeded(f"今日 token 预算已用尽（{used}/{budget}）")

    base_url = llm_cfg.get("base_url", "https://api.openai.com/v1")
    model = llm_cfg.get("model", "gpt-4o-mini")
    last_err: Exception | None = None
    for attempt in range(retries + 1):
        try:
            resp = requests.post(
                base_url.rstrip("/") + "/chat/completions",
                headers={"Authorization": f"Bearer {api_key}"},
                json={
                    "model": model,
                    "temperature": temperature,
                    "max_tokens": max_tokens,
                    "messages": [
                        {"role": "system", "content": system},
                        {"role": "user", "content": user},
                    ],
                },
                timeout=180,
            )
            resp.raise_for_status()
            payload = resp.json()
            content = payload["choices"][0]["message"].get("content") or ""
            tokens = int((payload.get("usage") or {}).get("total_tokens") or 0)
            if not content.strip():
                raise ValueError("返回内容为空（可能 max_tokens 被推理占满）")
            llm.save_usage(usage_file, used + tokens)
            return content, tokens
        except (requests.RequestException, json.JSONDecodeError, KeyError,
                TypeError, ValueError) as e:
            last_err = e
            if attempt < retries:
                time.sleep(2 * (attempt + 1))
    raise RuntimeError(f"LLM 调用失败：{last_err}")


CLUSTER_PROMPT = """你是「创意工坊」的策展人。输入是若干条外部资讯、论文摘要或用户笔记。
请把它们归类成不超过 {n} 个可以互相碰撞的主题。

要求：
- 主题名 4-12 字，必须具体，禁止「其他」「综合」「 miscellaneous」这类空泛词；
- angle 用一句话点出这组材料共同的张力、矛盾或尚未解决的问题；
- 每条原料只归入一个主题；材料少时可以少于 {n} 个主题；
- 只输出 JSON，不要代码块标记或其他文字，格式：
{{"themes": [{{"name": "主题名", "angle": "一句话张力", "item_ids": [0, 3]}}]}}"""


def cluster(items: list[dict], llm_cfg: dict, max_themes: int = 4,
            progress_cb=None) -> list[dict]:
    """LLM 主题聚类；材料过少或解析失败时降级为单主题。"""
    if len(items) <= 1:
        return [{"name": "综合灵感", "angle": "少量原料之间的直接碰撞",
                 "item_ids": list(range(len(items)))}]

    lines = [f"[{i}] {it['title']}｜{it['source']}｜{it['text'][:200]}"
             for i, it in enumerate(items)]
    user = "\n".join(lines) + f"\n\n请输出不超过 {max_themes} 个主题的 JSON。"
    try:
        content, _ = _chat(llm_cfg, CLUSTER_PROMPT.format(n=max_themes), user,
                           temperature=0.4, max_tokens=2000)
        data = _extract_json(content)
        raw = data.get("themes") if isinstance(data, dict) else data
        themes: list[dict] = []
        used: set[int] = set()
        for t in raw or []:
            ids = [int(i) for i in (t.get("item_ids") or [])
                   if isinstance(i, (int, float)) or str(i).isdigit()]
            ids = [i for i in ids if 0 <= i < len(items) and i not in used]
            if not ids:
                continue
            used.update(ids)
            themes.append({"name": _clean(str(t.get("name") or ""), 20),
                           "angle": _clean(str(t.get("angle") or ""), 80),
                           "item_ids": ids})
            if len(themes) >= max_themes:
                break
        leftover = [i for i in range(len(items)) if i not in used]
        if themes and leftover:
            themes[-1]["item_ids"].extend(leftover)
        if themes:
            if progress_cb:
                progress_cb(f"聚类完成：{len(themes)} 个主题", 1, 1)
            return themes
    except BudgetExceeded:
        raise
    except Exception as e:  # noqa: BLE001 - 聚类失败降级，不影响发散
        print(f"  [ideas] 聚类失败，降级为单主题：{e}")
    return [{"name": "综合灵感", "angle": "跨来源材料的自由碰撞",
             "item_ids": list(range(len(items)))}]


DIVERGE_PROMPT = """你是发散型创意研究员。任务不是总结原料，而是从原料中长出新的产品、研究或叙事构想。

必须交替使用以下四类透镜，并在 idea 中标注所用透镜：
- 反向思考：假设主流做法失效、被禁止或被反向操作，会诞生什么；
- 跨域迁移：把其他行业/学科里成熟的机制移植过来；
- 极端约束：在成本、隐私、算力、时间等极端约束下重新设计；
- 组合创新：强制组合两个看似无关的原料要素，制造新场景。

硬性要求：
- 禁止「用 AI 提升效率」「加强监管」这类空话，必须写清具体机制、使用者与场景；
- 每条 idea 至少引用 1 条原料编号（signals），不要编造不存在的事实；
- 可以大胆，但要诚实地自评可行性（1-10）；
- 标题不超过 16 字，一句话说清「谁在什么场景得到什么新能力」；
- 只输出 JSON 数组，不要代码块标记或其他文字，格式：
[{"title":"...","one_liner":"...","description":"80-150字","first_step":"一周内可验证的最小动作","lens":"反向思考","novelty":8,"feasibility":5,"tags":["..."],"signals":[0,2]}]"""


def diverge(theme: dict, items: list[dict], llm_cfg: dict, per_theme: int,
            temperature: float = 0.9, progress_cb=None) -> list[dict]:
    """对一个主题做多透镜发散，返回规范化后的 idea 列表。"""
    picked = [items[i] for i in theme["item_ids"] if 0 <= i < len(items)]
    src = "\n".join(
        f"[{i}] {it['title']}｜{it['source']}｜{it['date']}｜{it['text'][:300]}"
        for i, it in zip(theme["item_ids"], picked))
    lens_text = "\n".join(f"- {name}：{desc}" for name, desc in LENSES)
    user = (f"主题：{theme['name']}\n张力：{theme['angle']}\n\n"
            f"可用透镜：\n{lens_text}\n\n原料：\n{src}\n\n"
            f"请生成 {per_theme} 条互不重复的 idea，透镜尽量分散。")
    try:
        content, _ = _chat(llm_cfg, DIVERGE_PROMPT, user,
                           temperature=temperature, max_tokens=4096)
        raw = _extract_json(content)
        if isinstance(raw, dict):
            raw = raw.get("ideas") or []
        out: list[dict] = []
        for obj in raw if isinstance(raw, list) else []:
            title = _clean(str(obj.get("title") or ""), 40)
            if not title:
                continue
            try:
                novelty = max(1, min(10, int(float(obj.get("novelty", 6)))))
                feasibility = max(1, min(10, int(float(obj.get("feasibility", 5)))))
            except (TypeError, ValueError):
                novelty, feasibility = 6, 5
            signals = [int(i) for i in (obj.get("signals") or [])
                       if isinstance(i, (int, float)) or str(i).isdigit()]
            out.append({
                "title": title,
                "one_liner": _clean(str(obj.get("one_liner") or ""), 90),
                "description": _clean(str(obj.get("description") or ""), 600),
                "first_step": _clean(str(obj.get("first_step") or ""), 200),
                "lens": _clean(str(obj.get("lens") or ""), 12),
                "novelty": novelty,
                "feasibility": feasibility,
                "tags": [_clean(str(t), 12) for t in (obj.get("tags") or [])][:4],
                "signals": signals,
                "theme": theme["name"],
            })
        if progress_cb:
            progress_cb(f"主题「{theme['name']}」产出 {len(out)} 条", 1, 1)
        return out
    except BudgetExceeded:
        raise
    except Exception as e:  # noqa: BLE001 - 单主题失败不影响其他主题
        print(f"  [ideas] 主题「{theme['name']}」发散失败：{e}")
        return []


# ---------------- 收敛与归档 ----------------


def dedupe(ideas: list[dict], threshold: float = 0.82) -> list[dict]:
    """按标题精确去重 + 相似度去重，保留评分更高的一条。"""
    ideas = sorted(ideas, key=lambda x: -(x["novelty"] * 0.6 + x["feasibility"] * 0.4))
    kept: list[dict] = []
    seen: list[str] = []
    for idea in ideas:
        key = _norm_title(idea["title"])
        if not key:
            continue
        if key in seen:
            continue
        if any(difflib.SequenceMatcher(None, key, prev).ratio() >= threshold
               for prev in seen):
            continue
        seen.append(key)
        kept.append(idea)
    return kept


def _archive_titles(path: str | Path, limit: int = 500) -> set[str]:
    p = Path(path)
    if not p.exists():
        return set()
    out: set[str] = set()
    for line in p.read_text(encoding="utf-8").splitlines()[-limit:]:
        try:
            out.add(_norm_title(json.loads(line).get("title") or ""))
        except (json.JSONDecodeError, TypeError):
            continue
    return out


def load_recent(path: str | Path, limit: int = 60) -> list[dict]:
    """读取最近归档的创意（新 → 旧），供页面展示。"""
    p = Path(path)
    if not p.exists():
        return []
    out: list[dict] = []
    for line in reversed(p.read_text(encoding="utf-8").splitlines()):
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue
        if len(out) >= limit:
            break
    return out


def load_last_run(path: str | Path) -> dict:
    p = Path(path)
    if not p.exists():
        return {}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def render_markdown(meta: dict, ideas: list[dict]) -> str:
    lines = [
        f"# 创意工坊 · {meta['created_at'][:10]}",
        "",
        f"原料 {meta['items']} 条 ｜ 主题 {meta['themes']} 个 ｜ 新创意 {len(ideas)} 条"
        f" ｜ token {meta.get('tokens', 0)}",
        "",
        "---",
        "",
    ]
    for i, idea in enumerate(ideas, 1):
        score = idea["novelty"] * 0.6 + idea["feasibility"] * 0.4
        lines += [
            f"## {i}. {idea['title']}",
            "",
            f"- **一句话**：{idea['one_liner']}",
            f"- **主题 / 透镜**：{idea['theme']} ｜ {idea['lens']}",
            f"- **展开**：{idea['description']}",
            f"- **第一步**：{idea['first_step']}",
            f"- **自评**：新颖 {idea['novelty']}/10 · 可行 {idea['feasibility']}/10"
            f"（综合 {score:.1f}）",
        ]
        if idea["tags"]:
            lines.append("- **标签**：" + "、".join(idea["tags"]))
        if idea["signals"]:
            lines.append("- **灵感来源编号**：" + "、".join(str(s) for s in idea["signals"]))
        lines.append("")
    return "\n".join(lines)


def _save(cfg: dict, ideas: list[dict], collected: list[dict],
          themes: list[dict], tokens: int, started: datetime) -> dict:
    ideas_cfg = cfg.get("ideas", {}) or {}
    state_cfg = cfg.get("state", {}) or {}
    archive = ideas_cfg.get("archive_file", "state/ideas.jsonl")
    report_dir = Path(ideas_cfg.get("report_dir", "output/ideas"))
    report_dir.mkdir(parents=True, exist_ok=True)

    run_id = started.strftime("%Y%m%d-%H%M%S")
    created_at = started.isoformat(timespec="seconds")
    meta = {
        "run_id": run_id,
        "created_at": created_at,
        "items": len(collected),
        "themes": len(themes),
        "ideas": len(ideas),
        "tokens": tokens,
        "sources": sorted({it["source"] for it in collected})[:12],
    }
    path = report_dir / f"{run_id}.md"
    path.write_text(render_markdown(meta, ideas), encoding="utf-8")
    meta["report"] = str(path)

    p = Path(archive)
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("a", encoding="utf-8") as f:
        for idea in ideas:
            f.write(json.dumps({**idea, "run_id": run_id,
                                "created_at": created_at},
                               ensure_ascii=False) + "\n")

    last_file = ideas_cfg.get("last_run_file", "state/last_ideas.json")
    lf = Path(last_file)
    lf.parent.mkdir(parents=True, exist_ok=True)
    lf.write_text(json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8")
    return meta


# ---------------- 编排 ----------------


def run(cfg: dict, manual_text: str = "", use_news: bool = True,
        use_papers: bool = True, progress_cb=None,
        now: datetime | None = None) -> dict:
    """执行完整 Agent 流程，返回本期元信息（含 Markdown 报告路径）。"""
    ideas_cfg = cfg.get("ideas", {}) or {}

    def report(stage: str, done: int = 0, total: int = 0) -> None:
        if progress_cb:
            progress_cb(stage, done, total)

    if not ideas_cfg.get("enabled", True):
        raise RuntimeError("创意工坊已停用：请在系统设置中开启")

    llm_cfg = dict(cfg.get("llm", {}))
    state_cfg = cfg.get("state", {}) or {}
    llm_cfg.setdefault("token_usage_file",
                       state_cfg.get("token_usage_file", "state/token_usage.json"))
    usage_before = llm.load_usage(llm_cfg["token_usage_file"])

    started = now or datetime.now().astimezone()
    report("采集原料")
    items = collect(cfg, manual_text, use_news, use_papers, now=started)
    if not items:
        raise RuntimeError("没有可用原料：请粘贴文本，或先抓取新闻 / 论文")

    max_themes = max(1, min(6, int(ideas_cfg.get("themes", 4))))
    per_theme = max(1, min(6, int(ideas_cfg.get("per_theme", 3))))
    max_ideas = max(1, min(30, int(ideas_cfg.get("max_ideas", 10))))
    temperature = float(ideas_cfg.get("temperature", 0.9))

    report(f"主题聚类（{len(items)} 条原料）")
    themes = cluster(items, llm_cfg, max_themes)
    report(f"聚类为 {len(themes)} 个主题")

    ideas: list[dict] = []
    for idx, theme in enumerate(themes, 1):
        report(f"主题发散 {idx}/{len(themes)}：{theme['name']}", idx - 1, len(themes))
        try:
            ideas += diverge(theme, items, llm_cfg, per_theme, temperature)
        except BudgetExceeded as e:
            print(f"  [ideas] {e}，使用已生成的创意")
            break

    report("去重与排序")
    ideas = dedupe(ideas)
    archive = ideas_cfg.get("archive_file", "state/ideas.jsonl")
    history = _archive_titles(archive)
    ideas = [i for i in ideas if _norm_title(i["title"]) not in history]
    if not ideas:
        raise RuntimeError("本期没有产生新创意（与历史创意重复或模型未返回有效结果）")
    ideas = ideas[:max_ideas]

    tokens = max(0, llm.load_usage(llm_cfg["token_usage_file"]) - usage_before)
    return _save(cfg, ideas, items, themes, tokens, started)
