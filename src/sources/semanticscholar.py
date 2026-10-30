"""Semantic Scholar 批量摘要补充：一次 POST 最多带 200 个 DOI，比逐个查 CrossRef 快两个量级。

免费无需 key（限速约 1 次/秒）。文档：https://api.semanticscholar.org/graph/v1/paper/batch
"""

from __future__ import annotations

import time

import requests

from ..paper import Paper

API_URL = "https://api.semanticscholar.org/graph/v1/paper/batch"
BATCH = 200


def _post_batch(dois: list[str]) -> list[dict | None]:
    body = {"ids": [f"DOI:{d}" for d in dois]}
    params = {"fields": "abstract,publicationDate,externalIds"}
    for attempt in range(3):
        try:
            resp = requests.post(API_URL, params=params, json=body, timeout=60)
            if resp.status_code == 429 and attempt < 2:
                time.sleep(5 * (attempt + 1))
                continue
            resp.raise_for_status()
            return resp.json()
        except requests.RequestException as e:
            print(f"  [s2] 批量查询失败：{e}")
            if attempt < 2:
                time.sleep(5 * (attempt + 1))
    return [None] * len(dois)


def enrich(papers: list[Paper], max_n: int = 400, progress_cb=None) -> list[Paper]:
    """原地为「有 DOI 且无摘要」的论文批量补摘要/发表日期，返回原列表。"""
    targets = [p for p in papers if p.doi and not p.abstract][:max_n]
    if not targets:
        return papers
    got_abs = 0
    for i in range(0, len(targets), BATCH):
        chunk = targets[i:i + BATCH]
        results = _post_batch([p.doi for p in chunk])
        for p, r in zip(chunk, results):
            if not r:
                continue
            if r.get("abstract"):
                p.abstract = r["abstract"]
                got_abs += 1
            if r.get("publicationDate"):
                p.published = r["publicationDate"]
        if progress_cb:
            progress_cb(min(i + BATCH, len(targets)), len(targets))
        time.sleep(1)  # 无限速 key，礼貌限速
    print(f"  [s2] 批量补摘要 {got_abs}/{len(targets)} 篇")
    return papers
