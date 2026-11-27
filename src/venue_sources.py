"""刊物表 → OpenAlex source id 解析：按监控类别过滤 xlsx 刊物，解析结果带本地缓存。

注意：OpenAlex 把很多会议按年份拆成多个 source（如 "2022 ... CVPR"），
所以一个刊物解析到的是一组 source id（系列源 + 历届实例源），抓取时全部 OR 进 filter。
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import requests

from .venues import Venue, load_venues

SOURCES_API = "https://api.openalex.org/sources"

_PREFIX_RE = re.compile(
    r"^(?:(?:international|annual|ieee|acm|usenix|the)\s+)*"
    r"(?:conference|symposium|meeting|workshop)\s+(?:on|for)\s+",
    re.IGNORECASE)


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", (s or "").lower())


def _strip_prefix(full_name: str) -> str:
    """去掉 'International Conference on' 之类的通用前缀。"""
    return _PREFIX_RE.sub("", full_name).strip()


def pick_source_ids(results: list[dict], full_name: str, abbr: str = "") -> list[str]:
    """从 /sources 搜索结果中挑出属于该刊物的 source id 列表。

    匹配规则：名称规范化后与全称/去前缀全称/简称互相包含。
    会同时命中系列源和各年份实例源；都不匹配时退化为第一个结果。
    """
    targets = {_norm(full_name), _norm(_strip_prefix(full_name)), _norm(abbr)}
    targets.discard("")
    ids: list[str] = []
    for r in results:
        name = _norm(r.get("display_name") or "")
        if not name:
            continue
        for t in targets:
            if t == name or t in name or (name in t and len(name) > 8):
                sid = (r.get("id") or "").rsplit("/", 1)[-1]
                if sid and sid not in ids:
                    ids.append(sid)
                break
    if not ids and results:
        sid = (results[0].get("id") or "").rsplit("/", 1)[-1]
        if sid:
            ids.append(sid)
    return ids


def resolve_source_ids(full_name: str, abbr: str = "", mailto: str = "") -> list[str]:
    """查询 OpenAlex /sources，返回该刊物对应的所有 source id。

    依次尝试：全称 → 去前缀全称 → 简称，任一查询有结果即止。
    """
    queries = [q for q in dict.fromkeys(
        [full_name, _strip_prefix(full_name), abbr]) if q]
    for q in queries:
        params: dict = {"search": q, "per-page": 50}
        if mailto:
            params["mailto"] = mailto
        try:
            resp = requests.get(SOURCES_API, params=params, timeout=30)
            resp.raise_for_status()
        except requests.RequestException as e:
            print(f"  [venues] 查询 {q!r} 失败：{e}")
            continue
        results = resp.json().get("results", [])
        if results:
            return pick_source_ids(results, full_name, abbr)
    return []


def monitored_venues(cfg: dict) -> list[Venue]:
    """监控刊物：venues.selected（简称，可多选）优先，否则按 venues.categories 过滤。

    两者都为空时返回刊物表全部条目。
    """
    venue_cfg = cfg.get("venues", {})
    venues = load_venues(Path(venue_cfg.get("file", "重要期刊会议时间表.xlsx")))
    selected = venue_cfg.get("selected") or []
    if selected:
        return [v for v in venues if v.abbr in selected]
    cats = venue_cfg.get("categories") or []
    if cats:
        venues = [v for v in venues if v.category in cats]
    return venues


def load_monitored_sources(cfg: dict) -> list[dict]:
    """返回 [{abbr, full_name, source_ids: [...]}]，解析结果缓存到 venue_sources_cache。

    缓存按刊物全称索引；已缓存的不再请求 OpenAlex。
    """
    state_cfg = cfg.get("state", {})
    cache_path = Path(state_cfg.get("venue_sources_cache", "state/venue_sources.json"))
    mailto = (cfg.get("sources", {}).get("openalex", {}) or {}).get("mailto", "") or ""

    cache: dict[str, list[str]] = {}
    if cache_path.exists():
        try:
            raw = json.loads(cache_path.read_text(encoding="utf-8"))
            # 兼容旧的单 id 缓存格式
            cache = {k: ([v] if isinstance(v, str) else v) for k, v in raw.items()}
        except (json.JSONDecodeError, OSError):
            cache = {}

    out: list[dict] = []
    changed = False
    for v in monitored_venues(cfg):
        key = _norm(v.full_name)
        if not key:
            continue
        sids = cache.get(key)
        if not sids:
            sids = resolve_source_ids(v.full_name, v.abbr, mailto)
            if sids:
                cache[key] = sids  # 只缓存成功的解析，失败留待下次重试
                changed = True
        if sids:
            out.append({"abbr": v.abbr, "full_name": v.full_name, "source_ids": sids})
        else:
            print(f"  [venues] OpenAlex 未匹配到刊物：{v.abbr}（{v.full_name}），跳过")
    if changed:
        try:
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            cache_path.write_text(json.dumps(cache, ensure_ascii=False, indent=1),
                                  encoding="utf-8")
        except OSError as e:
            print(f"  [venues] 刊物缓存写入失败：{e}")
    return out
