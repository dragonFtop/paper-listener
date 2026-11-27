"""摘要中译：LLM 优先，MyMemory 免费接口兜底；失败保留英文原文。"""

from __future__ import annotations

import html
import json
import os
import re
import time

import requests

from . import llm as llm_mod
from .paper import Paper

_MYMEMORY_URL = "https://api.mymemory.translated.net/get"

_TRANS_SYSTEM = (
    "你是学术翻译。把给出的英文论文摘要逐条翻译成准确、简洁的中文，"
    "保留 VLM、MLLM、LLM、RAG 等专有术语的英文原词。"
    "只输出 JSON 数组，元素为与输入等长的中文字符串，不要任何其他文字。")


def _llm_ready(llm_cfg: dict) -> bool:
    env = llm_cfg.get("api_key_env", "OPENAI_API_KEY")
    return bool(os.environ.get(env))


def _translate_llm(texts: list[str], cfg: dict,
                   llm_cfg: dict) -> tuple[list[str | None], int]:
    """用 LLM 批量翻译，返回 (译文列表, 消耗 tokens)；整体失败返回全 None。"""
    base_url = llm_cfg.get("base_url", "https://api.openai.com/v1")
    model = llm_cfg.get("model", "gpt-4o-mini")
    api_key = os.environ.get(llm_cfg.get("api_key_env", "OPENAI_API_KEY"), "")
    batch = max(1, int(cfg.get("batch_size", 8)))
    budget = int(llm_cfg.get("token_budget_daily", 0) or 0)
    usage_file = llm_cfg.get("token_usage_file", "state/token_usage.json")
    used = llm_mod.load_usage(usage_file)
    start_used = used

    out: list[str | None] = []
    for i in range(0, len(texts), batch):
        chunk = texts[i:i + batch]
        if budget and used >= budget:
            out += [None] * (len(texts) - len(out))
            break
        try:
            resp = requests.post(
                base_url.rstrip("/") + "/chat/completions",
                headers={"Authorization": f"Bearer {api_key}"},
                json={
                    "model": model,
                    "temperature": 0,
                    # 预留推理 token，避免译文 JSON 被截断
                    "max_tokens": min(8192, 400 * len(chunk) + 1200),
                    "messages": [
                        {"role": "system", "content": _TRANS_SYSTEM},
                        {"role": "user",
                         "content": json.dumps(chunk, ensure_ascii=False)},
                    ],
                },
                timeout=120,
            )
            resp.raise_for_status()
            payload = resp.json()
            used += int((payload.get("usage") or {}).get("total_tokens") or 0)
            llm_mod.save_usage(usage_file, used)
            content = payload["choices"][0]["message"].get("content") or ""
            if not content.strip():
                raise ValueError("返回内容为空（可能 max_tokens 被推理占满）")
            m = re.search(r"\[.*\]", content, re.S)
            arr = json.loads(m.group(0) if m else content)
            if not isinstance(arr, list) or len(arr) != len(chunk):
                raise ValueError("译文数量与输入不一致")
            out += [str(x).strip() or None for x in arr]
        except Exception as e:  # noqa: BLE001 - 翻译失败回退其他通道
            print(f"  [translate] LLM 翻译失败：{e}")
            out += [None] * (len(texts) - len(out))
            break
    return out, used - start_used


def _translate_mymemory(texts: list[str], cfg: dict) -> list[str | None]:
    """逐条调用 MyMemory 免费接口；额度用尽或出错时返回 None。"""
    out: list[str | None] = []
    email = cfg.get("email") or ""
    langpair = "en|" + (cfg.get("target") or "zh-CN")
    timeout = int(cfg.get("timeout", 15))
    delay = float(cfg.get("delay", 0.2))
    for text in texts:
        params = {"q": text, "langpair": langpair}
        if email:
            params["de"] = email
        try:
            r = requests.get(_MYMEMORY_URL, params=params, timeout=timeout)
            r.raise_for_status()
            data = r.json()
            if data.get("quotaFinished"):
                print("  [translate] MyMemory 今日额度已用完，保留英文")
                break
            zh = (data.get("responseData") or {}).get("translatedText") or ""
            zh = html.unescape(zh).strip()
            out.append(zh or None)
        except Exception:  # noqa: BLE001 - 单条失败不影响其余
            out.append(None)
        time.sleep(delay)
    out += [None] * (len(texts) - len(out))
    return out


def translate_texts(texts: list[str], cfg: dict,
                    llm_cfg: dict | None = None) -> list[str]:
    """翻译一批文本；失败的条目保留原文。"""
    if not texts:
        return []
    provider = (cfg.get("provider") or "auto").lower()
    if provider in ("none", "off"):
        return list(texts)
    llm_cfg = llm_cfg or {}

    result: list[str | None] = [None] * len(texts)
    if provider in ("auto", "llm") and _llm_ready(llm_cfg):
        got, _ = _translate_llm(texts, cfg, llm_cfg)
        for i, zh in enumerate(got):
            if zh:
                result[i] = zh

    if provider in ("auto", "mymemory"):
        missing = [i for i, v in enumerate(result) if not v]
        if missing:
            got = _translate_mymemory([texts[i] for i in missing], cfg)
            for i, zh in zip(missing, got):
                if zh:
                    result[i] = zh

    return [zh or src for zh, src in zip(result, texts)]


def attach_translations(papers: list[Paper], cfg: dict,
                        llm_cfg: dict | None = None) -> int:
    """给论文补 abstract_zh 字段，返回成功翻译篇数。"""
    if not papers or not cfg.get("enabled", True):
        return 0
    limit = int(cfg.get("max_chars", 400))
    targets = [(p, (p.abstract or "").strip()[:limit]) for p in papers
               if (p.abstract or "").strip()]
    if not targets:
        return 0

    texts = [t for _, t in targets]
    translated = translate_texts(texts, cfg, llm_cfg)
    n = 0
    for (p, src), zh in zip(targets, translated):
        if zh and zh != src:
            p.abstract_zh = zh
            n += 1
    if n:
        print(f"  [translate] {n}/{len(papers)} 篇摘要已中译")
    return n