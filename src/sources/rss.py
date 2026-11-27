"""通用 RSS/Atom 新闻抓取：只解析标题、链接、摘要与时间，不抓正文页面。

支持 RSS 2.0（item/pubDate/description）与 Atom（entry/published/summary），
摘要中的 HTML 会被清洗为纯文本。
"""

from __future__ import annotations

import html
import re
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import urlparse

import requests

from ..paper import Paper
from ..window import Window

_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")
_SCRIPT_RE = re.compile(r"(?is)<(script|style).*?</\1>")

_USER_AGENT = "Mozilla/5.0 (compatible; PaperListener/1.0; +https://localhost)"


def _clean(text: str) -> str:
    """去掉 HTML 标签与多余空白，保留可读文本。"""
    if not text:
        return ""
    text = _SCRIPT_RE.sub(" ", text)
    text = _TAG_RE.sub(" ", text)
    return _WS_RE.sub(" ", html.unescape(text)).strip()


def _local(tag: str) -> str:
    """取标签名并转小写：{ns}entry → entry。"""
    return (tag or "").rsplit("}", 1)[-1].lower()


def _parse_time(text: str) -> datetime | None:
    """兼容 RFC 822（RSS pubDate）与 ISO 8601（Atom）。"""
    s = (text or "").strip()
    if not s:
        return None
    try:
        dt = parsedate_to_datetime(s)
        if dt is not None:
            return dt
    except (TypeError, ValueError):
        pass
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None


def _host(url: str) -> str:
    return urlparse(url or "").netloc or "RSS"


def parse_feed(xml_text: str, source_name: str) -> list[Paper]:
    """解析一个 feed 的内容，返回统一 Paper（作者/DOI 为空）。"""
    root = ET.fromstring(xml_text)
    out: list[Paper] = []
    for el in root.iter():
        if _local(el.tag) not in ("item", "entry"):
            continue
        fields: dict[str, str] = {}
        links: list[str] = []
        for child in el:
            name = _local(child.tag)
            if name == "link":
                href = (child.get("href") or child.text or "").strip()
                if href and (child.get("rel") or "alternate") == "alternate":
                    links.append(href)
            elif name in ("title", "summary", "description", "content",
                          "encoded", "published", "updated", "pubdate",
                          "guid", "id"):
                if not fields.get(name):
                    fields[name] = ("".join(child.itertext()) or "").strip()
        title = _clean(fields.get("title", ""))
        if not title:
            continue
        summary = _clean(fields.get("summary") or fields.get("description")
                         or fields.get("content") or fields.get("encoded") or "")
        dt = _parse_time(fields.get("pubdate") or fields.get("published")
                         or fields.get("updated") or "")
        out.append(Paper(
            title=title,
            abstract=summary,
            url=links[0] if links else "",
            published=(dt.astimezone(timezone.utc).isoformat() if dt else ""),
            source=source_name,
        ))
    return out


def fetch(feeds: list, window: Window, max_per_feed: int = 50,
          timeout: int = 20) -> tuple[list[Paper], list[str]]:
    """抓取全部 feed，按窗口过滤；单源失败只记录，不影响其他源。"""
    papers: list[Paper] = []
    errors: list[str] = []
    for feed in feeds or []:
        url = feed.get("url", "") if isinstance(feed, dict) else str(feed)
        if not url:
            continue
        name = (feed.get("name") if isinstance(feed, dict) else "") or _host(url)
        try:
            resp = requests.get(url, timeout=timeout,
                                headers={"User-Agent": _USER_AGENT})
            resp.raise_for_status()
            got = parse_feed(resp.text, name)
        except (requests.RequestException, ET.ParseError) as e:
            print(f"  [news] {name} 抓取失败：{e}")
            errors.append(f"{name}：{e}")
            continue
        in_window = [p for p in got if window.contains(p.published)]
        papers += in_window[:max_per_feed]
        print(f"  [news] {name}：{len(in_window)} 条（窗口内）")
    return papers, errors
