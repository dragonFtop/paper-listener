"""检索窗口解析：按 anchor_hour 对齐，支持长窗口与停机补偿。

窗口语义为左闭右开 [start, end)，默认「前一天 08:00 → 今天 08:00」。
论文与新闻各自独立配置（config.yaml 的 window.paper / window.news）。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path

DEFAULT_ANCHOR_HOUR = 8
DEFAULT_LOOKBACK_HOURS = 24
DEFAULT_MAX_BACKFILL_DAYS = 30


@dataclass(frozen=True)
class Window:
    start: datetime
    end: datetime

    @property
    def hours(self) -> float:
        return (self.end - self.start).total_seconds() / 3600

    def label(self) -> str:
        return f"{self.start:%m-%d %H:%M} → {self.end:%m-%d %H:%M}"

    def with_lookback_hours(self, hours: int) -> "Window":
        """保留窗口终点，替换回溯长度（CLI --days 覆盖用）。"""
        return Window(self.end - timedelta(hours=hours), self.end)

    def contains(self, published: str) -> bool:
        """判断条目时间是否落在窗口内。

        时间粒度不足或无法解析时返回 True（保留条目），
        避免因源只给「年份」而整批丢稿，重复由 seen/DB 兜底。
        """
        s = (published or "").strip()
        if not s:
            return True
        if len(s) == 4 and s.isdigit():
            return True  # 仅年份
        if len(s) == 10:  # 仅日期：按日粒度比较，含窗口首尾两天
            try:
                d = date.fromisoformat(s)
            except ValueError:
                return True
            return self.start.date() <= d <= self.end.date()
        try:
            dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        except ValueError:
            return True
        if dt.tzinfo is None and self.start.tzinfo is not None:
            dt = dt.replace(tzinfo=self.start.tzinfo)
        elif dt.tzinfo is not None and self.start.tzinfo is None:
            dt = dt.astimezone().replace(tzinfo=None)
        return self.start <= dt < self.end


def anchor_boundary(now: datetime, anchor_hour: int) -> datetime:
    """返回不晚于 now 的最近一次 anchor_hour 整点（保留时区信息）。"""
    cand = now.replace(hour=anchor_hour, minute=0, second=0, microsecond=0)
    if cand > now:
        cand -= timedelta(days=1)
    return cand


def resolve(cfg: dict, kind: str = "paper", now: datetime | None = None,
            last_success: datetime | None = None) -> Window:
    """按配置解析本次检索窗口。

    - 终点：不晚于 now 的最近一个 anchor_hour 整点；
    - 起点：终点 - lookback_hours；
    - 停机补偿：若上次成功运行更早，起点前移至上次运行前 1 小时，最多回补
      max_backfill_days 天。
    """
    w = (cfg.get("window") or {}).get(kind) or {}
    anchor = int(w.get("anchor_hour", DEFAULT_ANCHOR_HOUR))
    lookback = int(w.get("lookback_hours", DEFAULT_LOOKBACK_HOURS))
    max_backfill_days = int(w.get("max_backfill_days", DEFAULT_MAX_BACKFILL_DAYS))

    now = now or datetime.now().astimezone()
    end = anchor_boundary(now, anchor)
    start = end - timedelta(hours=lookback)
    if last_success:
        if last_success.tzinfo is None:
            last_success = last_success.replace(tzinfo=start.tzinfo)
        earliest = end - timedelta(days=max_backfill_days)
        start = max(min(start, last_success - timedelta(hours=1)), earliest)
    return Window(start, end)


def load_last_success(path: str | Path) -> datetime | None:
    p = Path(path)
    if not p.exists():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return datetime.fromisoformat(data["last_success"])
    except (OSError, ValueError, KeyError, TypeError):
        return None


def save_last_success(path: str | Path, when: datetime | None = None) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    when = when or datetime.now().astimezone()
    p.write_text(
        json.dumps({"last_success": when.isoformat(timespec="seconds")},
                   ensure_ascii=False),
        encoding="utf-8")
