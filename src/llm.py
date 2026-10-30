"""LLM 精筛：对粗筛后的论文做相关性评分（OpenAI 兼容接口）。

未配置 API key 或 enabled=false 时自动降级：不打分、不过滤，全部保留。
"""

from __future__ import annotations

import json
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests

from .paper import Paper

SYSTEM_PROMPT = """你是论文筛选助手。用户的研究方向是「AI 多模态安全」：多模态 AI 系统
（视觉语言模型 VLM/MLLM、文生图/文生视频模型、音视频模型等）的安全、对齐与防护。

相关主题：针对多模态模型的越狱/对抗攻击与防御、多模态安全对齐、护栏与内容审核、
有害内容生成、红队测试、多模态场景特有的隐私/后门/鲁棒性问题、AI 生成内容检测（如 deepfake）。

不相关：纯文本或纯图像的单模态安全；只有多模态能力而没有安全视角的论文。

根据论文标题和摘要，只输出 JSON：{"score": 0-10 的整数, "reason": "一句话中文理由，不超过40字"}
score 越高表示与多模态安全越相关。"""


def _score_one(p: Paper, base_url: str, api_key: str, model: str,
               abstract_max_chars: int, retries: int = 2) -> None:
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
                        {"role": "system", "content": SYSTEM_PROMPT},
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
            p.score = float(data.get("score", 0))
            p.reason = str(data.get("reason", ""))
            return
        except requests.RequestException as e:
            last_err = e
            if attempt < retries:
                time.sleep(2 * (attempt + 1))  # 网络/限流类错误退避重试
    raise last_err  # type: ignore[misc]


def score_and_filter(papers: list[Paper], cfg: dict) -> list[Paper]:
    """打分并按阈值过滤；未启用时原样返回。"""
    if not cfg.get("enabled", True):
        print("  [llm] 已禁用，跳过精筛")
        return papers
    api_key = os.environ.get(cfg.get("api_key_env", "OPENAI_API_KEY"), "")
    if not api_key:
        env = cfg.get("api_key_env", "OPENAI_API_KEY")
        print(f"  [llm] 未设置环境变量 {env}，降级为纯关键词模式")
        return papers

    base_url = cfg.get("base_url", "https://api.openai.com/v1")
    model = cfg.get("model", "gpt-4o-mini")
    threshold = cfg.get("threshold", 6)
    max_chars = cfg.get("abstract_max_chars", 2000)
    workers = max(1, int(cfg.get("workers", 4)))

    done = 0
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(_score_one, p, base_url, api_key, model, max_chars): p
                   for p in papers}
        for fut in as_completed(futures):
            p = futures[fut]
            done += 1
            try:
                fut.result()
            except Exception as e:
                print(f"  [llm] 评分失败 {p.title[:50]}…：{e}")
                p.score = None
            if done % 10 == 0 or done == len(papers):
                print(f"  [llm] 已评分 {done}/{len(papers)}")

    scored = [p for p in papers if p.score is not None]
    failed = len(papers) - len(scored)
    kept = [p for p in scored if p.score >= threshold]
    # 评分失败的论文保留下来，避免因接口故障漏掉论文
    kept += [p for p in papers if p.score is None]
    if failed:
        print(f"  [llm] {failed} 篇评分失败，已保留")
    return kept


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
