"""arXiv 数据源：按学科分类 + 提交日期范围抓取，本地再做关键词过滤。

arXiv API 文档：http://export.arxiv.org/api/query
注意 arXiv 官方限速要求：连续请求间隔 >= 3 秒。
"""

from __future__ import annotations

import time
import xml.etree.ElementTree as ET
from datetime import datetime, timezone

import requests

from ..paper import Paper, normalize_doi

API_URL = "https://export.arxiv.org/api/query"
NS = {
    "atom": "http://www.w3.org/2005/Atom",
    "arxiv": "http://arxiv.org/schemas/atom",
}
PAGE_SIZE = 500  # arXiv 单页上限约 2000，取保守值


def _parse_feed(xml_text: str) -> list[Paper]:
    root = ET.fromstring(xml_text)
    papers = []
    for entry in root.findall("atom:entry", NS):
        title_el = entry.find("atom:title", NS)
        summary_el = entry.find("atom:summary", NS)
        id_el = entry.find("atom:id", NS)
        published_el = entry.find("atom:published", NS)
        if title_el is None or id_el is None:
            continue
        title = " ".join((title_el.text or "").split())
        abstract = " ".join((summary_el.text or "").split()) if summary_el is not None else ""
        url = (id_el.text or "").strip()
        arxiv_id = url.rsplit("/abs/", 1)[-1] if "/abs/" in url else url
        authors = [
            (a.find("atom:name", NS).text or "").strip()
            for a in entry.findall("atom:author", NS)
            if a.find("atom:name", NS) is not None
        ]
        doi_el = entry.find("arxiv:doi", NS)
        doi = normalize_doi(doi_el.text or "") if doi_el is not None else ""
        cats = [c.get("term", "") for c in entry.findall("atom:category", NS)]
        primary = cats[0] if cats else ""
        papers.append(Paper(
            title=title,
            authors=authors,
            abstract=abstract,
            url=url,
            published=(published_el.text or "")[:10] if published_el is not None else "",
            source=f"arXiv ({primary})" if primary else "arXiv",
            doi=doi,
            arxiv_id=arxiv_id,
        ))
    return papers


def _utc_stamp(dt: datetime) -> str:
    """arXiv 的 submittedDate 使用 UTC；本地时间先转换再格式化（分钟级）。"""
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc)
    return dt.strftime("%Y%m%d%H%M")


def fetch(categories: list[str], start: datetime, end: datetime,
          max_results: int = 1000) -> list[Paper]:
    cat_query = " OR ".join(f"cat:{c}" for c in categories)
    query = (f"({cat_query}) AND "
             f"submittedDate:[{_utc_stamp(start)} TO {_utc_stamp(end)}]")

    papers: list[Paper] = []
    start_idx = 0
    while len(papers) < max_results:
        page = min(PAGE_SIZE, max_results - len(papers))
        params = {
            "search_query": query,
            "sortBy": "submittedDate",
            "sortOrder": "descending",
            "start": start_idx,
            "max_results": page,
        }
        # arXiv 接口偶发读超时，重试 2 次（退避 10s / 20s）
        resp = None
        last_err: Exception | None = None
        for attempt in range(3):
            try:
                resp = requests.get(API_URL, params=params, timeout=120)
                resp.raise_for_status()
                break
            except requests.RequestException as e:
                last_err = e
                if attempt < 2:
                    time.sleep(10 * (attempt + 1))
        if resp is None:
            raise last_err  # type: ignore[misc]
        entries = _parse_feed(resp.text)
        if not entries:
            break
        papers.extend(entries)
        if len(entries) < page:
            break
        start_idx += len(entries)
        time.sleep(3)  # 遵守 arXiv 限速
    print(f"  [arxiv] 抓取 {len(papers)} 篇（分类 {','.join(categories)}，"
          f"窗口 {start:%m-%d %H:%M}~{end:%m-%d %H:%M}）")
    return papers
