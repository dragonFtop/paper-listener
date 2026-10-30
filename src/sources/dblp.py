"""DBLP 数据源：按刊物 TOC 精确抓标题列表（无限流、覆盖 CS 会议/期刊全）。

DBLP 只有标题/作者/出处/年份，没有摘要；摘要在 crossref.py 里按 DOI 补。
API 文档：https://dblp.org/faq/13501473.html
"""

from __future__ import annotations

import re
import time
from datetime import date
from typing import Callable

import requests

from ..paper import Paper, normalize_doi
from ..topics import compile_terms
from . import crossref, semanticscholar

API_URL = "https://dblp.org/search/publ/api"
PAGE_SIZE = 100  # DBLP stream 查询单页固定上限 100（h 参数更大也无效）

ProgressCb = Callable[[str, int, int], None]


def venue_key(url: str) -> str:
    """从 DBLP 刊物主页 URL 提取 stream 路径，如 streams/journals/tdsc；失败返回空串。"""
    m = re.search(r"dblp(?:\.uni-trier)?\.(?:org|de)/db/([^?#]+?)/(?:index\.html)?/?$",
                  (url or "").strip())
    return f"streams/{m.group(1)}" if m else ""


def _parse_hit(info: dict) -> dict | None:
    title = info.get("title") or ""
    if not isinstance(title, str) or not title.strip():
        return None
    raw_authors = (info.get("authors") or {}).get("author") or []
    if isinstance(raw_authors, dict):
        raw_authors = [raw_authors]
    authors = [a.get("text", "") if isinstance(a, dict) else str(a)
               for a in raw_authors]
    year = str(info.get("year") or "")
    return {
        "title": title.strip().rstrip("."),
        "authors": [a for a in authors if a],
        "year": year,
        "doi": normalize_doi(info.get("doi") or ""),
        "url": info.get("ee") or info.get("url") or "",
    }


def fetch_venue_toc(key: str, since_year: int,
                    max_entries: int = 4000) -> list[dict]:
    """分页抓取一个刊物的 TOC，返回 year >= since_year 的条目（新到旧）。"""
    out: list[dict] = []
    first = 0
    while len(out) < max_entries:
        params = {
            "q": f"stream:{key}:",
            "h": min(PAGE_SIZE, max_entries - len(out)),
            "f": first,
            "format": "json",
        }
        resp = None
        for attempt in range(3):  # DBLP 偶发 500，退避重试
            try:
                resp = requests.get(API_URL, params=params, timeout=60)
                resp.raise_for_status()
                break
            except requests.RequestException:
                if attempt < 2:
                    time.sleep(3 * (attempt + 1))
        if resp is None:
            raise requests.RequestException(f"连续 3 次请求失败：{params['q']} f={first}")
        hits = (((resp.json().get("result") or {}).get("hits") or {}).get("hit")) or []
        if not hits:
            break
        oldest_year = 9999
        for h in hits:
            item = _parse_hit(h.get("info") or {})
            if not item or not item["year"].isdigit():
                continue
            y = int(item["year"])
            oldest_year = min(oldest_year, y)
            if y >= since_year:
                out.append(item)
        first += len(hits)
        if oldest_year < since_year:
            break  # 本页已出现早于截止年份的条目（按时间倒序，无需再翻）
        time.sleep(1)  # 礼貌限速
    return out


def fetch(venues: list, start: date, kw: dict, mailto: str = "",
          enrich_max: int = 400, crossref_fallback: int = 30,
          per_venue_max: int = 4000, prefilter: bool = True,
          progress_cb: ProgressCb | None = None) -> list[Paper]:
    """按刊物抓取 → （可选标题预筛）→ 批量补摘要 → 终筛，返回符合主题的论文。

    prefilter=True（日常）：标题先命中模态/安全组一词才补摘要，省请求。
    prefilter=False（回溯扫描）：全部条目去重后批量补摘要，召回最高。
    终筛规则：有摘要的按「标题+摘要 同时命中模态组与安全组」；
    补不到摘要的退化为「标题同时命中两组」。
    """
    def report(stage: str, done: int = 0, total: int = 0) -> None:
        if progress_cb:
            progress_cb(stage, done, total)

    mod_re = compile_terms(kw.get("modality", []))
    safe_re = compile_terms(kw.get("safety", []))

    items: list[dict] = []
    for i, v in enumerate(venues, 1):
        key = venue_key(v.url)
        if not key:
            print(f"  [dblp] {v.abbr} 的 DBLP 链接无法解析（{v.url}），跳过")
            continue
        report(f"DBLP 抓取 {v.abbr}", i, len(venues))
        try:
            got = fetch_venue_toc(key, start.year, per_venue_max)
        except requests.RequestException as e:
            print(f"  [dblp] {v.abbr} 抓取失败：{e}，跳过")
            continue
        for it in got:
            it["venue_full"] = v.full_name
            it["venue_abbr"] = v.abbr
        items += got
        print(f"  [dblp] {v.abbr}：{len(got)} 条（{start.year} 年起）")

    # 去重（CRYPTO/EUROCRYPT 等共用 stream 会重复抓取；同一论文可能跨刊出现）
    seen_keys: set[str] = set()
    uniq: list[dict] = []
    for it in items:
        k = it["doi"] or re.sub(r"\s+", " ", it["title"].lower())
        if k and k not in seen_keys:
            seen_keys.add(k)
            uniq.append(it)

    if prefilter:
        # 标题预筛：模态/安全至少命中一组，才值得补摘要
        pre = [it for it in uniq
               if mod_re.search(it["title"].lower()) or safe_re.search(it["title"].lower())]
        print(f"  [dblp] 共 {len(items)} 条，去重 {len(uniq)}，标题预筛后 {len(pre)} 条")
    else:
        pre = uniq
        print(f"  [dblp] 共 {len(items)} 条，去重后 {len(pre)} 条（全量补摘要模式）")

    # 补摘要：先 Semantic Scholar 批量（快、IEEE 覆盖好），再 CrossRef 少量兜底
    pre_papers = [Paper(title=it["title"], doi=it["doi"]) for it in pre]
    report("Semantic Scholar 批量补摘要", 0, len(pre))
    semanticscholar.enrich(pre_papers, max_n=enrich_max,
                           progress_cb=lambda d, t: report("Semantic Scholar 补摘要", d, t))
    missing = sum(1 for p in pre_papers if p.doi and not p.abstract)
    if missing:
        report("CrossRef 兜底补摘要", 0, min(missing, crossref_fallback))
        crossref.enrich(pre_papers, mailto, max_n=crossref_fallback,
                        progress_cb=lambda d, t: report("CrossRef 补摘要", d, t))
    for it, p in zip(pre, pre_papers):  # enrich 原地填充，按序回写
        it["abstract"] = p.abstract
        it["published"] = p.published or it["year"]

    papers: list[Paper] = []
    for it in pre:
        title_l = it["title"].lower()
        abs_l = (it.get("abstract") or "").lower()
        if abs_l:
            ok = (mod_re.search(f"{title_l}\n{abs_l}")
                  and safe_re.search(f"{title_l}\n{abs_l}"))
        else:
            ok = mod_re.search(title_l) and safe_re.search(title_l)
        if not ok:
            continue
        papers.append(Paper(
            title=it["title"], authors=it["authors"],
            abstract=it.get("abstract") or "", url=it["url"],
            published=it.get("published") or it["year"],
            source=it["venue_full"], doi=it["doi"]))
    print(f"  [dblp] 终筛后 {len(papers)} 篇")
    return papers
