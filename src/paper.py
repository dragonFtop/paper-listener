"""论文数据结构与标识符归一化。"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field


def normalize_title(title: str) -> str:
    """标题归一化：小写、去除一切非字母数字字符，用于跨源去重。"""
    return re.sub(r"[^a-z0-9]+", "", (title or "").lower())


def normalize_doi(doi: str) -> str:
    """DOI 归一化：小写并去掉 URL/前缀部分。"""
    doi = (doi or "").strip().lower()
    for prefix in ("https://doi.org/", "http://doi.org/", "doi:"):
        if doi.startswith(prefix):
            doi = doi[len(prefix):]
    return doi


def arxiv_id_from_doi(doi: str) -> str:
    """从 DataCite 风格的 DOI（10.48550/arxiv.xxxx）中提取 arXiv ID。"""
    m = re.search(r"10\.48550/arxiv\.(.+)", doi or "", re.IGNORECASE)
    return m.group(1) if m else ""


def title_hash(title: str) -> str:
    return hashlib.md5(normalize_title(title).encode("utf-8")).hexdigest()


@dataclass
class Paper:
    title: str
    authors: list[str] = field(default_factory=list)
    abstract: str = ""
    url: str = ""
    published: str = ""          # ISO 日期字符串，如 2026-08-21
    source: str = ""             # 来源，如 "arXiv (cs.CR)" 或期刊/会议名
    doi: str = ""
    arxiv_id: str = ""
    score: float | None = None   # LLM 相关性评分（0-10），未评分为 None
    reason: str = ""             # LLM 给出的一句话理由
    venue_tag: str = ""          # 命中的重点期刊/会议简称，如 "CVPR"；未命中为空
    topic: str = ""              # 主题分类（规则或 LLM 归类），未分类为空
    abstract_zh: str = ""        # 摘要中文译文（翻译失败时为空，回退英文）

    @property
    def key(self) -> str:
        """用于「已见」持久化的稳定主键。"""
        if self.doi:
            return "doi:" + normalize_doi(self.doi)
        if self.arxiv_id:
            return "arxiv:" + re.sub(r"v\d+$", "", self.arxiv_id)
        return "title:" + title_hash(self.title)
