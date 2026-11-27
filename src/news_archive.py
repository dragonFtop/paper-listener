"""新闻本地归档（JSONL）：日报推送过的新闻留档，供周报汇总。

新闻不进入论文库，单独存一份，避免污染 papers 表与 Web 仪表盘。
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

from .paper import Paper

MAX_LINES = 8000      # 超过即裁剪
KEEP_LINES = 5000


def append(path: str | Path, papers: list[Paper]) -> int:
    """追加当次新增新闻；返回写入条数。"""
    if not papers:
        return 0
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().isoformat(timespec="seconds")
    with p.open("a", encoding="utf-8") as f:
        for it in papers:
            f.write(json.dumps({
                "hash": it.key,
                "title": it.title,
                "url": it.url,
                "source": it.source,
                "published": it.published,
                "summary": it.abstract,
                "pushed_at": stamp,
            }, ensure_ascii=False) + "\n")

    lines = p.read_text(encoding="utf-8").splitlines()
    if len(lines) > MAX_LINES:
        p.write_text("\n".join(lines[-KEEP_LINES:]) + "\n", encoding="utf-8")
    return len(papers)


def load_since(path: str | Path, since_iso: str) -> list[dict]:
    """读取 pushed_at >= since_iso 的新闻，按发布时间倒序。"""
    p = Path(path)
    if not p.exists():
        return []
    out: list[dict] = []
    for line in p.read_text(encoding="utf-8").splitlines():
        try:
            d = json.loads(line)
        except json.JSONDecodeError:
            continue
        if (d.get("pushed_at") or "") >= since_iso:
            out.append(d)
    out.sort(key=lambda d: d.get("published") or "", reverse=True)
    return out
