"""论文监听器 Web 应用：仪表盘、两年回溯扫描、在线配置、内置定时抓取。

用法：
    python webapp.py        # 默认 http://127.0.0.1:5000
"""

from __future__ import annotations

import shutil
import sys
import threading
from pathlib import Path

import yaml
from flask import Flask, jsonify, redirect, render_template, request

from src import db as db_mod
from src import scan as scan_mod
from src import venues as venues_mod
from src.pipeline import run as pipeline_run

if sys.stdout.encoding and sys.stdout.encoding.lower() != "utf-8":
    sys.stdout.reconfigure(encoding="utf-8")

CONFIG_PATH = Path("config.yaml")
app = Flask(__name__)

# 后台任务（抓取/扫描/精修）共享的状态，前端轮询 /api/status 展示进度
JOB = {"running": False, "kind": "", "stage": "", "done": 0,
       "total": 0, "result": None, "error": ""}
LOCK = threading.Lock()


def load_cfg() -> dict:
    return yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8")) or {}


def db_conn(cfg: dict):
    return db_mod.connect(cfg.get("state", {}).get("db_file", "state/papers.db"))


def venue_kind_map(cfg: dict) -> dict[str, str]:
    """刊物简称 → 「期刊」/「会议」，用于论文列表标注。"""
    vlist = venues_mod.load_venues(
        Path(cfg.get("venues", {}).get("file", "重要期刊会议时间表.xlsx")))
    return {v.abbr: v.kind for v in vlist}


def _progress(stage: str, done: int = 0, total: int = 0) -> None:
    with LOCK:
        JOB.update(stage=stage, done=done, total=total)


def _start_job(kind: str, fn) -> bool:
    """后台线程执行 fn(cfg)，已在运行则返回 False。"""
    with LOCK:
        if JOB["running"]:
            return False
        JOB.update(running=True, kind=kind, stage="启动",
                   done=0, total=0, result=None, error="")

    def target() -> None:
        try:
            result = fn(load_cfg())
            with LOCK:
                JOB.update(result=result, stage="完成")
        except Exception as e:  # noqa: BLE001 - 展示给用户
            with LOCK:
                JOB.update(error=str(e), stage="失败")
        finally:
            with LOCK:
                JOB["running"] = False

    threading.Thread(target=target, daemon=True).start()
    return True


# ---------------- 定时任务 ----------------

scheduler = None


def _daily_job() -> None:
    cfg = load_cfg()
    days = cfg.get("fetch", {}).get("days", 3)
    print(f"[schedule] 定时抓取最近 {days} 天…")
    try:
        out = pipeline_run(cfg, days, use_llm=True)
        print(f"[schedule] 完成：{out}")
    except Exception as e:  # noqa: BLE001
        print(f"[schedule] 定时任务失败：{e}")


def setup_scheduler(cfg: dict):
    """按配置（重）建每日定时任务；返回下次运行时间描述。"""
    global scheduler
    from apscheduler.schedulers.background import BackgroundScheduler
    from apscheduler.triggers.cron import CronTrigger

    if scheduler is None:
        scheduler = BackgroundScheduler(daemon=True)
        scheduler.start()
    scheduler.remove_all_jobs()
    sch = cfg.get("schedule", {})
    if not sch.get("enabled", True):
        return "已停用"
    hour, minute = int(sch.get("hour", 9)), int(sch.get("minute", 30))
    job = scheduler.add_job(_daily_job, CronTrigger(hour=hour, minute=minute))
    nxt = job.next_run_time
    return nxt.strftime("%Y-%m-%d %H:%M") if nxt else "未知"


# ---------------- 页面 ----------------

@app.route("/")
def index():
    cfg = load_cfg()
    conn = db_conn(cfg)
    try:
        stats = db_mod.stats_all(conn)
        topic = request.args.get("topic", "")
        venue = request.args.get("venue", "")
        papers = db_mod.query_papers(conn, topic=topic, venue=venue, limit=400)
        # 分两个区域：命中刊物表的论文 vs arXiv 预印本及其他
        venue_papers = [p for p in papers if p["venue_tag"]]
        arxiv_papers = [p for p in papers if not p["venue_tag"]]
        last_daily = db_mod.last_scan(conn, "daily")
    finally:
        conn.close()

    deadlines = []
    venue_cfg = cfg.get("venues", {})
    if venue_cfg.get("enabled", True):
        vlist = venues_mod.load_venues(
            Path(venue_cfg.get("file", "重要期刊会议时间表.xlsx")))
        deadlines = venues_mod.upcoming_deadlines(
            vlist, venue_cfg.get("ddl_remind_days", 60))

    return render_template(
        "index.html", stats=stats, papers=arxiv_papers, venue_papers=venue_papers,
        deadlines=deadlines, kind_map=venue_kind_map(cfg),
        topics=list(cfg.get("topics", {}).keys()) + ["其他"],
        filter_topic=topic, filter_venue=venue,
        venues=[v for v, _ in stats["by_venue"]],
        next_run=setup_scheduler(cfg) if scheduler is None else _next_run_desc(cfg),
        last_daily=last_daily)


def _next_run_desc(cfg: dict) -> str:
    sch = cfg.get("schedule", {})
    if not sch.get("enabled", True):
        return "已停用"
    if scheduler is not None:
        jobs = scheduler.get_jobs()
        if jobs and jobs[0].next_run_time:
            return jobs[0].next_run_time.strftime("%Y-%m-%d %H:%M")
    return "未知"


@app.route("/scan")
def scan_page():
    cfg = load_cfg()
    topic = request.args.get("topic", "")
    venue = request.args.get("venue", "")
    conn = db_conn(cfg)
    try:
        stats = db_mod.stats_all(conn)
        last_backfill = db_mod.last_scan(conn, "backfill")
        filtered_count = db_mod.count_papers(conn, topic=topic, venue=venue)
        papers = db_mod.query_papers(conn, topic=topic, venue=venue, limit=5000)
    finally:
        conn.close()
    return render_template(
        "scan.html", stats=stats, last_backfill=last_backfill,
        papers=papers, filtered_count=filtered_count,
        topics=list(cfg.get("topics", {}).keys()) + ["其他"],
        venues=[v for v, _ in stats["by_venue"]],
        filter_topic=topic, filter_venue=venue, kind_map=venue_kind_map(cfg),
        years=cfg.get("scan", {}).get("years", 2),
        llm_enabled=cfg.get("llm", {}).get("enabled", True))


@app.route("/scan/start", methods=["POST"])
def scan_start():
    _start_job("backfill",
               lambda cfg: scan_mod.backfill_scan(cfg, progress_cb=_progress))
    return redirect("/scan")


@app.route("/scan/refine", methods=["POST"])
def scan_refine():
    _start_job("refine",
               lambda cfg: scan_mod.llm_refine(cfg, progress_cb=_progress))
    return redirect("/scan")


@app.route("/run-now", methods=["POST"])
def run_now():
    def job(cfg: dict):
        days = cfg.get("fetch", {}).get("days", 3)
        _progress(f"抓取最近 {days} 天")
        out = pipeline_run(cfg, days, use_llm=True, progress_cb=_progress)
        return {"日报": str(out)}

    _start_job("daily", job)
    return redirect("/")


@app.route("/api/status")
def api_status():
    with LOCK:
        return jsonify(dict(JOB))


# ---------------- 配置页 ----------------

def _all_categories(cfg: dict) -> list[str]:
    vlist = venues_mod.load_venues(
        Path(cfg.get("venues", {}).get("file", "重要期刊会议时间表.xlsx")))
    seen, cats = set(), []
    for v in vlist:
        if v.category and v.category not in seen:
            seen.add(v.category)
            cats.append(v.category)
    return cats


@app.route("/config", methods=["GET", "POST"])
def config_page():
    cfg = load_cfg()
    saved = False
    if request.method == "POST":
        f = request.form
        cfg.setdefault("keywords", {})["modality"] = [
            s.strip() for s in f.get("modality", "").splitlines() if s.strip()]
        cfg.setdefault("keywords", {})["safety"] = [
            s.strip() for s in f.get("safety", "").splitlines() if s.strip()]
        cfg.setdefault("venues", {})["categories"] = f.getlist("categories")
        sch = cfg.setdefault("schedule", {})
        sch["enabled"] = bool(f.get("schedule_enabled"))
        sch["hour"] = max(0, min(23, int(f.get("hour", 9) or 9)))
        sch["minute"] = max(0, min(59, int(f.get("minute", 30) or 30)))
        cfg.setdefault("scan", {})["years"] = max(1, int(f.get("years", 2) or 2))
        llm = cfg.setdefault("llm", {})
        llm["enabled"] = bool(f.get("llm_enabled"))
        llm["threshold"] = max(0, min(10, int(f.get("threshold", 6) or 6)))
        cfg.setdefault("fetch", {})["days"] = max(1, int(f.get("days", 3) or 3))

        shutil.copy(CONFIG_PATH, CONFIG_PATH.with_suffix(".yaml.bak"))
        CONFIG_PATH.write_text(
            yaml.safe_dump(cfg, allow_unicode=True, sort_keys=False),
            encoding="utf-8")
        setup_scheduler(cfg)  # 定时参数可能改了，重建任务
        saved = True

    return render_template(
        "config.html", cfg=cfg, saved=saved,
        all_categories=_all_categories(cfg),
        topics=list(cfg.get("topics", {}).keys()))


def main() -> int:
    cfg = load_cfg()
    try:
        import flask, apscheduler  # noqa: F401
    except ImportError:
        print("缺少依赖，请先执行：pip install flask apscheduler")
        return 1
    db_conn(cfg).close()  # 提前初始化数据库
    print(f"定时任务：{setup_scheduler(cfg)}")
    web = cfg.get("web", {})
    app.run(host=web.get("host", "127.0.0.1"),
            port=int(web.get("port", 5000)), debug=False)
    return 0


if __name__ == "__main__":
    sys.exit(main())
