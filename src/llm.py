"""LLM 精筛：批量打分省 token（OpenAI 兼容接口）。

省 token 设计：
- 按批打分（默认 25 篇/请求），摘要截断到 240 字符；
- 打分结果按「主题提示 + 标题 + 摘要」指纹缓存到 SQLite，默认 30 天；
- 每日 token 预算熔断，超限后剩余论文保留不打分；
- 未配置 API key 或 enabled=false 时自动降级：不打分、不过滤，全部保留。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from datetime import datetime
from pathlib import Path

import requests

from . import db as db_mod
from .paper import Paper

DEFAULT_RESEARCH = {
    "name": "AI 多模态安全",
    "description": "多模态 AI 系统（视觉语言模型 VLM/MLLM、文生图/文生视频模型、"
                   "音视频模型等）的安全、对齐与防护。",
    "relevant": "针对多模态模型的越狱/对抗攻击与防御、多模态安全对齐、护栏与内容审核、"
                "有害内容生成、红队测试、多模态场景特有的隐私/后门/鲁棒性问题、"
                "AI 生成内容检测（如 deepfake）。",
    "irrelevant": "纯文本或纯图像的单模态安全；只有多模态能力而没有安全视角的论文。",
}


def build_system_prompt(research: dict | None = None,
                        topic_hint: str = "") -> str:
    """按 config 的 research 块生成打分提示；缺省沿用多模态安全主题。"""
    r = {**DEFAULT_RESEARCH, **(research or {})}
    prompt = (f"你是论文筛选助手。用户的研究方向是「{r['name']}」。\n"
              f"{r['description']}\n\n"
              f"相关：{r['relevant']}\n\n"
              f"不相关：{r['irrelevant']}")
    if topic_hint:
        prompt += f"\n\n本期额外关注：{topic_hint}"
    prompt += ("\n\n对给定的每篇论文按标题和摘要打分：score 为 0-10 的整数（越高越相关），"
               "reason 为不超过 30 字的中文理由。\n"
               '只输出 JSON 数组，不要代码块标记或其他文字，格式：\n'
               '[{"i": 0, "score": 8, "reason": "..."}]')
    return prompt


def _item_hash(p: Paper, system_prompt: str, summary_chars: int) -> str:
    raw = (f"{system_prompt}\x00{p.title}\x00"
           f"{(p.abstract or '')[:summary_chars]}")
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()


def load_usage(path: str) -> int:
    """读取今日已用 token；跨日或文件损坏返回 0。"""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, ValueError):
        return 0
    if data.get("date") != datetime.now().date().isoformat():
        return 0
    return int(data.get("tokens") or 0)


def save_usage(path: str, used: int) -> None:
    try:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(
            {"date": datetime.now().date().isoformat(), "tokens": used}),
            encoding="utf-8")
    except OSError:
        pass


def _judge_batch(items: list[Paper], system_prompt: str, base_url: str,
                 api_key: str, model: str, summary_chars: int,
                 retries: int = 2) -> tuple[dict[int, tuple[float, str]], int]:
    """一次请求给整批论文打分，返回 ({批内下标: (score, reason)}, 消耗 tokens)。"""
    blocks = []
    for i, p in enumerate(items):
        abstract = (p.abstract or "")[:summary_chars].replace("\n", " ")
        blocks.append(f"[{i}] Title: {p.title}\nAbstract: {abstract}")
    user_content = "\n\n".join(blocks)

    last_err: Exception | None = None
    for attempt in range(retries + 1):
        try:
            resp = requests.post(
                base_url.rstrip("/") + "/chat/completions",
                headers={"Authorization": f"Bearer {api_key}"},
                json={
                    "model": model,
                    "temperature": 0,
                    # 推理型模型（如 DeepSeek）会先消耗 reasoning token，
                    # 上限按批大小预留，避免 JSON 被截断
                    "max_tokens": min(8192, 120 * len(items) + 1500),
                    "messages": [
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": user_content},
                    ],
                },
                timeout=120,
            )
            resp.raise_for_status()
            payload = resp.json()
            content = payload["choices"][0]["message"].get("content") or ""
            tokens = int((payload.get("usage") or {}).get("total_tokens") or 0)
            if not content.strip():
                raise ValueError("返回内容为空（可能 max_tokens 被推理占满）")
            m = re.search(r"\[.*\]", content, re.S)
            arr = json.loads(m.group(0) if m else content)
            out: dict[int, tuple[float, str]] = {}
            for obj in arr:
                try:
                    idx = int(obj.get("i"))
                    score = float(obj.get("score", 0))
                except (TypeError, ValueError, AttributeError):
                    continue
                if 0 <= idx < len(items):
                    out[idx] = (score, str(obj.get("reason", ""))[:80])
            return out, tokens
        except (requests.RequestException, json.JSONDecodeError, KeyError,
                TypeError, ValueError) as e:
            last_err = e
            if attempt < retries:
                time.sleep(2 * (attempt + 1))  # 网络/限流类错误退避重试
    raise last_err  # type: ignore[misc]


def score_and_filter(papers: list[Paper], cfg: dict,
                     progress_cb=None, stats: dict | None = None) -> list[Paper]:
    """批量打分并按阈值过滤；未启用或未配 key 时原样返回。

    cfg 额外支持：research（主题）、cache_db（缓存库路径）、
    token_usage_file、summary_chars、batch_size、token_budget_daily、cache_days。
    stats 传入时回填本次调用统计（缓存命中、打分篇数、token 用量）。
    """
    if not papers:
        return papers
    if not cfg.get("enabled", True):
        print("  [llm] 已禁用，跳过精筛")
        return papers
    env = cfg.get("api_key_env", "OPENAI_API_KEY")
    api_key = os.environ.get(env, "")
    if not api_key:
        print(f"  [llm] 未设置环境变量 {env}，降级为纯关键词模式")
        return papers

    base_url = cfg.get("base_url", "https://api.openai.com/v1")
    model = cfg.get("model", "gpt-4o-mini")
    threshold = cfg.get("threshold", 6)
    summary_chars = int(cfg.get("summary_chars", 240))
    batch_size = max(1, int(cfg.get("batch_size", 25)))
    budget = int(cfg.get("token_budget_daily", 0) or 0)
    usage_file = cfg.get("token_usage_file", "state/token_usage.json")
    cache_db = cfg.get("cache_db") or ""

    system_prompt = build_system_prompt(cfg.get("research"),
                                        cfg.get("topic_hint", ""))
    hashes = [_item_hash(p, system_prompt, summary_chars) for p in papers]

    # 1) 缓存命中直接复用，零 token
    conn = None
    cached: dict[str, tuple[float, str]] = {}
    if cache_db:
        try:
            conn = db_mod.connect(cache_db)
            cached = db_mod.cache_get(conn, hashes)
            if cfg.get("cache_days"):
                db_mod.cache_purge(conn, int(cfg["cache_days"]))
        except Exception as e:  # noqa: BLE001 - 缓存故障不影响打分
            print(f"  [llm] 缓存不可用：{e}")
            conn = None
            cached = {}

    pending: list[tuple[str, Paper]] = []
    for p, h in zip(papers, hashes):
        hit = cached.get(h)
        if hit:
            p.score, p.reason = hit
        else:
            pending.append((h, p))
    if cached:
        print(f"  [llm] 缓存命中 {len(cached)}/{len(papers)} 篇，"
              f"本次需打分 {len(pending)} 篇")

    # 2) 预算守卫
    used = load_usage(usage_file)
    budget_hit = bool(budget) and used >= budget
    if budget_hit:
        print(f"  [llm] 今日 token 已用 {used}/{budget}，跳过打分（未评分论文保留）")

    # 3) 分批打分（串行批次，批内 25 篇）
    fresh: list[tuple[str, float, str]] = []
    failed = 0
    run_tokens = 0
    total = len(pending)
    done = 0
    for i in range(0, total, batch_size):
        if budget_hit:
            break
        batch = pending[i:i + batch_size]
        try:
            results, tokens = _judge_batch(
                [p for _, p in batch], system_prompt, base_url, api_key,
                model, summary_chars)
        except Exception as e:  # noqa: BLE001 - 失败批次保留不动
            failed += len(batch)
            print(f"  [llm] 批量打分失败（{len(batch)} 篇，已保留）：{e}")
            done += len(batch)
            if progress_cb:
                progress_cb("LLM 精筛", done, total)
            continue

        used += tokens
        run_tokens += tokens
        save_usage(usage_file, used)
        for idx, (score, reason) in results.items():
            h, p = batch[idx]
            p.score, p.reason = score, reason
            fresh.append((h, score, reason))
        done += len(batch)
        if progress_cb:
            progress_cb("LLM 精筛", done, total)
        else:
            print(f"  [llm] 已打分 {done}/{total}（累计 token {used}）")
        if budget and used >= budget:
            budget_hit = True

    if budget_hit and done < total:
        print(f"  [llm] token 预算 {budget} 已用尽，剩余 {total - done} 篇保留不打分")

    # 4) 回写缓存
    if conn:
        try:
            db_mod.cache_put(conn, fresh)
        except Exception as e:  # noqa: BLE001
            print(f"  [llm] 缓存写入失败：{e}")
        finally:
            conn.close()

    scored = [p for p in papers if p.score is not None]
    kept_keys = {id(p) for p in scored if p.score >= threshold}
    kept_keys |= {id(p) for p in papers if p.score is None}  # 未评分保留
    if failed:
        print(f"  [llm] {failed} 篇打分失败，已保留")
    if stats is not None:
        stats["LLM缓存命中"] = len(cached)
        stats["LLM打分"] = len(fresh)
        stats["token本次"] = run_tokens
        stats["token今日"] = used
    return [p for p in papers if id(p) in kept_keys]


TOPIC_PROMPT = """你是论文主题分类助手。用户的研究方向是「AI 多模态安全」。
把论文归入以下主题之一（只选一个最贴切的，拿不准就选「其他」）：
{topics}

根据论文标题和摘要，只输出 JSON：{{"topic": "主题名"}}
topic 必须逐字取自上面的主题列表。"""


def _classify_one(p: Paper, topics: list[str], base_url: str, api_key: str,
                  model: str, abstract_max_chars: int,
                  retries: int = 2) -> str | None:
    prompt = TOPIC_PROMPT.format(topics="、".join(topics))
    last_err: Exception | None = None
    for attempt in range(retries + 1):
        try:
            resp = requests.post(
                base_url.rstrip("/") + "/chat/completions",
                headers={"Authorization": f"Bearer {api_key}"},
                json={
                    "model": model,
                    "temperature": 0,
                    "messages": [
                        {"role": "system", "content": prompt},
                        {"role": "user", "content":
                            f"Title: {p.title}\n\nAbstract: {p.abstract[:abstract_max_chars]}"},
                    ],
                },
                timeout=90,
            )
            resp.raise_for_status()
            content = resp.json()["choices"][0]["message"]["content"]
            m = re.search(r"\{.*\}", content, re.S)
            data = json.loads(m.group(0) if m else content)
            topic = str(data.get("topic", "")).strip()
            if topic in topics:
                return topic
            return None  # 模型输出了表外主题，视为失败、保留原分类
        except (requests.RequestException, json.JSONDecodeError, KeyError) as e:
            last_err = e
            if attempt < retries:
                time.sleep(2 * (attempt + 1))
    print(f"  [llm] 分类失败 {p.title[:50]}…：{last_err}")
    return None


def classify_topics(papers: list[Paper], cfg: dict, topics_cfg: dict,
                    progress_cb=None) -> dict[str, str]:
    """LLM 主题精修：返回 {paper.key: 主题}；未启用/失败的不出现在结果中。"""
    if not cfg.get("enabled", True) or not topics_cfg:
        return {}
    api_key = os.environ.get(cfg.get("api_key_env", "OPENAI_API_KEY"), "")
    if not api_key:
        print(f"  [llm] 未设置环境变量 {cfg.get('api_key_env', 'OPENAI_API_KEY')}，跳过精修")
        return {}
    topics = [t for t in topics_cfg.keys()] + ["其他"]
    base_url = cfg.get("base_url", "https://api.openai.com/v1")
    model = cfg.get("model", "gpt-4o-mini")
    max_chars = cfg.get("abstract_max_chars", 2000)
    workers = max(1, int(cfg.get("workers", 4)))

    updates: dict[str, str] = {}
    done = 0
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(_classify_one, p, topics, base_url, api_key,
                               model, max_chars): p for p in papers}
        for fut in as_completed(futures):
            p = futures[fut]
            done += 1
            topic = fut.result()
            if topic:
                updates[p.key] = topic
            if progress_cb:
                progress_cb("LLM 精修分类", done, len(papers))
            elif done % 10 == 0 or done == len(papers):
                print(f"  [llm] 已分类 {done}/{len(papers)}")
    return updates
