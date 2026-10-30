"""OpenAlex 数据源：补充期刊/会议正式版论文（IEEE S&P、CCS、TPAMI 等）。

OpenAlex 免费无需 key；填 mailto 可进入礼貌池，限流更宽松。
文档：https://docs.openalex.org/
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Callable

import requests

from ..paper import Paper, arxiv_id_from_doi, normalize_doi

API_URL = "https://api.openalex.org/works"
PER_PAGE = 100  # OpenAlex 单页上限 200


def _abstract_from_inverted_index(index: dict | None) -> str:
    """OpenAlex 的摘要是倒排索引格式，需要还原成文本。"""
    if not index:
        return ""
    positions: dict[int, str] = {}
    for word, poss in index.items():
        for p in poss:
            positions[p] = word
    return " ".join(positions[i] for i in sorted(positions))


def _parse_work(w: dict) -> Paper | None:
    title = w.get("title") or ""
    if not title:
        return None
    doi = normalize_doi(w.get("doi") or "")
    authors = [
        a["author"]["display_name"]
        for a in w.get("authorships", [])
        if a.get("author") and a["author"].get("display_name")
    ]
    loc = w.get("primary_location") or {}
    venue = ((loc.get("source") or {}).get("display_name")) or "OpenAlex"
    url = loc.get("landing_page_url") or w.get("id") or ""
    return Paper(
        title=title,
        authors=authors,
        abstract=_abstract_from_inverted_index(w.get("abstract_inverted_index")),
        url=url,
        published=w.get("publication_date") or "",
        source=venue,
        doi=doi,
        arxiv_id=arxiv_id_from_doi(doi),
    )


def fetch(searches: list[str], days: int, mailto: str = "",
          max_results: int = 1000,
          source_ids: list[str] | None = None) -> list[Paper]:
    end = date.today()
    start = end - timedelta(days=days)
    per_search = max(1, max_results // max(1, len(searches)))
    flt = f"from_publication_date:{start},to_publication_date:{end}"
    if source_ids:
        flt += ",primary_location.source.id:" + "|".join(source_ids)

    papers: list[Paper] = []
    failures = 0
    for q in searches:
        params: dict = {
            "filter": flt,
            "search": q,
            "per-page": min(PER_PAGE, per_search),
            "sort": "publication_date:desc",
        }
        if mailto:
            params["mailto"] = mailto
        try:
            resp = requests.get(API_URL, params=params, timeout=60)
            resp.raise_for_status()
        except requests.RequestException as e:
            print(f"  [openalex] 查询 {q!r} 失败：{e}，跳过")
            failures += 1
            continue
        for w in resp.json().get("results", []):
            p = _parse_work(w)
            if p:
                papers.append(p)
    if searches and failures == len(searches):
        raise RuntimeError(f"全部 {failures} 个检索式请求失败"
                           "（429 表示当日配额已用完，北京时间早 8 点重置）")
    print(f"  [openalex] 抓取 {len(papers)} 篇（近 {days} 天，{len(searches)} 个检索式）")
    return papers


def fetch_range(searches: list[str], start: date, end: date,
                source_ids: list[str] | None = None, mailto: str = "",
                max_results: int = 20000,
                progress_cb: Callable[[int, str], None] | None = None) -> list[Paper]:
    """大范围回溯抓取：cursor 分页遍历日期窗口内全部结果，可按刊物 source id 过滤。

    progress_cb(已抓取篇数, 当前检索式)：每页回调一次，用于 Web 进度展示。
    """
    flt = f"from_publication_date:{start},to_publication_date:{end}"
    if source_ids:
        flt += ",primary_location.source.id:" + "|".join(source_ids)

    per_search = max(200, max_results // max(1, len(searches)))
    papers: list[Paper] = []
    for q in searches:
        cursor = "*"
        fetched = 0
        while fetched < per_search:
            params: dict = {
                "filter": flt,
                "search": q,
                "per-page": 200,
                "cursor": cursor,
                "sort": "publication_date:desc",
            }
            if mailto:
                params["mailto"] = mailto
            try:
                resp = requests.get(API_URL, params=params, timeout=60)
                if resp.status_code == 429:
                    raise RuntimeError(
                        "OpenAlex 每日免费配额已用完（UTC 零点 / 北京时间 8:00 重置），"
                        "请明天再试，或在 config.yaml 的 sources.openalex.mailto 填邮箱")
                resp.raise_for_status()
            except requests.RequestException as e:
                print(f"  [openalex] 回溯查询 {q!r} 失败：{e}，跳到下一个检索式")
                break
            data = resp.json()
            results = data.get("results", [])
            if not results:
                break
            for w in results:
                p = _parse_work(w)
                if p:
                    papers.append(p)
            fetched += len(results)
            if progress_cb:
                progress_cb(len(papers), q)
            cursor = (data.get("meta") or {}).get("next_cursor") or ""
            if not cursor or len(results) < 200:
                break
        print(f"  [openalex] 检索式 {q!r} 抓取 {fetched} 条")
    return papers
