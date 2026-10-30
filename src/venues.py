"""重点期刊/会议表（xlsx）解析：刊物匹配标注 + 会议截稿提醒。

xlsx 结构（Sheet1）：
  - 「期刊」段表头：类型 | 期刊简称 | 期刊全称 | 网址
  - 「会议」段表头：类型 | 会议简称 | 会议全称 | 网址 | DDL（文字描述，如 "每年 9 月 20 日前后"）
DDL 为人工填写的模糊描述，只做启发式解析（提取月份/日期/单双年），
解析失败的条目不出现在截稿提醒中，不影响其他功能。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date
from pathlib import Path


@dataclass
class Venue:
    kind: str          # "期刊" 或 "会议"
    category: str      # 类型，如 "人工智能"
    abbr: str          # 简称，如 "CVPR"
    full_name: str     # 全称
    url: str = ""      # DBLP 链接
    ddl_text: str = "" # 会议 DDL 原始描述


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", (s or "").lower())


def load_venues(path: Path) -> list[Venue]:
    """读取 xlsx，返回全部期刊/会议条目；文件缺失或解析失败返回空列表。"""
    try:
        import openpyxl
    except ImportError:
        print("  [venues] 未安装 openpyxl，跳过重点刊物匹配（pip install openpyxl）")
        return []
    if not Path(path).exists():
        print(f"  [venues] 找不到刊物表：{path}，跳过")
        return []

    wb = openpyxl.load_workbook(path, read_only=True)
    ws = wb.worksheets[0]
    venues: list[Venue] = []
    kind = ""
    for row in ws.iter_rows(values_only=True):
        cells = [str(c).strip() if c is not None else "" for c in row]
        first = cells[0] if cells else ""
        if first in ("期刊", "会议") and all(not c for c in cells[1:]):
            kind = first  # 段标题行
            continue
        if not kind or first == "类型" or not cells[1]:
            continue  # 表头行或空行
        venues.append(Venue(
            kind=kind,
            category=first,
            abbr=cells[1],
            full_name=cells[2] if len(cells) > 2 else "",
            url=(cells[3] if len(cells) > 3 else "").strip(),
            ddl_text=(cells[4] if len(cells) > 4 else "").strip(),
        ))
    wb.close()
    return venues


def match_venue(source_name: str, venues: list[Venue]) -> Venue | None:
    """把数据源给出的刊物名（如 OpenAlex 的 source display_name）匹配到表内条目。"""
    target = _norm(source_name)
    if not target:
        return None
    for v in venues:
        full = _norm(v.full_name)
        # 全称相等或互相包含（容忍 "IEEE Transactions on ..." 前后的修饰差异）
        if full and (full == target or full in target or target in full):
            return v
    return None


def _parse_ddl(ddl_text: str) -> tuple[int, int, str]:
    """从 DDL 描述中解析 (月, 日, 年份限制)。解析失败返回 (0, 0, "")。

    支持的写法：每年 9 月 20 日前后 / 每年 11 月 前后 / 每年 2月 前后 /
    单数年 3月初 / 每年 10 月 中旬 / 每年 5 月下旬。
    """
    text = ddl_text or ""
    m = re.search(r"(\d{1,2})\s*月(?:\s*(\d{1,2})\s*日)?", text)
    if not m:
        return 0, 0, ""
    month = int(m.group(1))
    if not 1 <= month <= 12:
        return 0, 0, ""
    if m.group(2):
        day = int(m.group(2))
    elif "初" in text:
        day = 1
    elif "中旬" in text:
        day = 15
    elif "下旬" in text or "底" in text:
        day = 25
    else:
        day = 1
    day = min(day, 28)  # 避免 2 月 30 日之类的非法日期
    year_parity = ""
    if "单数年" in text or "奇数年" in text:
        year_parity = "odd"
    elif "双数年" in text or "偶数年" in text:
        year_parity = "even"
    return month, day, year_parity


def _next_ddl(month: int, day: int, parity: str, today: date) -> date | None:
    """计算今天之后的下一次截稿日期。"""
    for year in (today.year, today.year + 1, today.year + 2):
        if parity == "odd" and year % 2 == 0:
            continue
        if parity == "even" and year % 2 == 1:
            continue
        d = date(year, month, day)
        if d >= today:
            return d
    return None


def upcoming_deadlines(venues: list[Venue], within_days: int,
                       today: date | None = None) -> list[tuple[Venue, date]]:
    """返回 within_days 天内截稿的会议列表，按截稿日期升序。"""
    today = today or date.today()
    out: list[tuple[Venue, date]] = []
    for v in venues:
        if v.kind != "会议" or not v.ddl_text:
            continue
        month, day, parity = _parse_ddl(v.ddl_text)
        if not month:
            continue
        d = _next_ddl(month, day, parity, today)
        if d and (d - today).days <= within_days:
            out.append((v, d))
    out.sort(key=lambda t: t[1])
    return out
