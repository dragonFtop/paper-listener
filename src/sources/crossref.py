"""CrossRef 摘要补充：按 DOI 查询正式出版元数据，填摘要与精确发表日期。

CrossRef 免费无需 key；mailto 进礼貌池。文档：https://api.crossref.org/
注意：很多条目（尤其 CS 会议）没有摘要，补不到属正常。
"""

from __future__ import annotations

import re
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests

from ..paper import Paper

API_URL = "https://api.crossref.org/works/"
_TAG_RE = re.compile(r"<[^>]+>")


def _clean_abstract(raw: str) -> str:
    """CrossRef 摘要带 JATS XML 标签，去标签并折叠空白。"""
    return " ".join(_TAG_RE.sub(" ", raw or "").split())


def _date_parts(msg: dict) -> str:
    for field in ("published-online", "published-print", "issued"):
        parts = ((msg.get(field) or {}).get("date-parts") or [[None]])[0]
        if parts and parts[0]:
            y, m, d = (parts + [1, 1])[:3]
            return f"{y:04d}-{m:02d}-{d:02d}"
    return ""


def _fetch_one(doi: str, mailto: str) -> tuple[str, str]:
    """返回 (摘要, 发表日期)，查不到返回 ('', '')。"""
    params = {"mailto": mailto} if mailto else {}
    try:
        resp = requests.get(API_URL + doi, params=params, timeout=30)
        if resp.status_code != 200:
            return "", ""
        msg = resp.json().get("message") or {}
        return _clean_abstract(msg.get("abstract") or ""), _date_parts(msg)
    except (requests.RequestException, ValueError):
        return "", ""


def enrich(papers: list[Paper], mailto: str = "", max_n: int = 200,
           workers: int = 4, progress_cb=None) -> list[Paper]:
    """原地为前 max_n 篇「有 DOI 且无摘要」的论文补摘要/日期，返回原列表。"""
    targets = [p for p in papers if p.doi and not p.abstract][:max_n]
    if not targets:
        return papers
    done = 0
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(_fetch_one, p.doi, mailto): p for p in targets}
        for fut in as_completed(futures):
            p = futures[fut]
            try:
                abstract, published = fut.result()
            except Exception:
                abstract, published = "", ""
            if abstract:
                p.abstract = abstract
            if published:
                p.published = published
            done += 1
            if progress_cb and (done % 5 == 0 or done == len(targets)):
                progress_cb(done, len(targets))
            elif done % 20 == 0 or done == len(targets):
                print(f"  [crossref] 已补 {done}/{len(targets)}")
    got = sum(1 for p in targets if p.abstract)
    print(f"  [crossref] 摘要补到 {got}/{len(targets)} 篇")
    return papers
