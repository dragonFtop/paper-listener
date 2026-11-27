"""论文监听器 Web 应用：仪表盘、回溯扫描、在线配置、内置定时抓取。

用法：
    python webapp.py        # 默认 http://127.0.0.1:5000
"""

from __future__ import annotations

import os
import shutil
import sys
import threading
from datetime import datetime, timedelta
from pathlib import Path

import yaml
from flask import Flask, jsonify, redirect, render_template, request

from src import db as db_mod
from src import ideas as ideas_mod
from src import logger, mailer, news_archive
from src import scan as scan_mod
from src import venues as venues_mod
from src import weekly as weekly_mod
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


def save_cfg(cfg: dict) -> None:
    """写回 config.yaml，原文件备份为 .bak。"""
    shutil.copy(CONFIG_PATH, CONFIG_PATH.with_suffix(".yaml.bak"))
    CONFIG_PATH.write_text(
        yaml.safe_dump(cfg, allow_unicode=True, sort_keys=False),
        encoding="utf-8")


WEEKDAYS = [("mon", "周一"), ("tue", "周二"), ("wed", "周三"),
            ("thu", "周四"), ("fri", "周五"), ("sat", "周六"), ("sun", "周日")]


def _int(raw, default: int, lo: int, hi: int) -> int:
    """表单数字转 int，并夹在 [lo, hi]；非法值回落到默认值。"""
    try:
        value = int(raw)
    except (TypeError, ValueError):
        value = default
    return max(lo, min(hi, value))


def _split_list(text: str) -> list[str]:
    """按中英文逗号 / 分号 / 空白切分列表（收件人、arXiv 分类等）。"""
    for sep in ("，", ";", "；", "\n", "\t"):
        text = text.replace(sep, ",")
    items: list[str] = []
    for chunk in text.split(","):
        items.extend(chunk.split())
    return [s for s in items if s]


def _env_ready(name: str) -> bool:
    """当前进程是否已设置该环境变量（不读取、不回显其值）。"""
    return bool(name and os.environ.get(name))


def topic_options(cfg: dict) -> list[str]:
    """主题筛选下拉：配置的主题桶 + 「其他」（重名时不重复追加）。"""
    names = list((cfg.get("topics") or {}).keys())
    return names if "其他" in names else names + ["其他"]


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
    print("[schedule] 定时抓取（按 window.paper 窗口）…")
    try:
        out = pipeline_run(cfg, use_llm=True)
        print(f"[schedule] 完成：{out}")
    except Exception as e:  # noqa: BLE001
        logger.log_error("定时任务失败", e)
        mailer.notify_failure(cfg.get("mail", {}) or {}, "定时抓取失败", str(e))


def _weekly_job() -> None:
    cfg = load_cfg()
    if not (cfg.get("weekly", {}) or {}).get("enabled", True):
        print("[schedule] 周报已停用，跳过")
        return
    print("[schedule] 生成周报（只读本地数据）…")
    try:
        out = weekly_mod.run(cfg)
        print(f"[schedule] 周报完成：{out}")
    except Exception as e:  # noqa: BLE001
        logger.log_error("周报生成失败", e)
        mailer.notify_failure(cfg.get("mail", {}) or {}, "周报生成失败", str(e))


def _ideas_job() -> None:
    """定时生成一期创意，并按配置发送邮件。"""
    cfg = load_cfg()
    ideas_cfg = cfg.get("ideas", {}) or {}
    if not ideas_cfg.get("enabled", True):
        print("[schedule] 创意工坊已停用，跳过")
        return
    print("[schedule] 创意工坊：生成新一期…")
    try:
        meta = ideas_mod.run(
            cfg, use_news=bool(ideas_cfg.get("use_news", True)),
            use_papers=bool(ideas_cfg.get("use_papers", True)))
        sched = ideas_cfg.get("schedule", {}) or {}
        mail_cfg = cfg.get("mail", {}) or {}
        if sched.get("send_email", True) and mail_cfg.get("enabled", False):
            text = Path(meta["report"]).read_text(encoding="utf-8")
            prefix = ideas_cfg.get("email_prefix", "[创意工坊]")
            mailer.send_markdown(
                mail_cfg,
                f"{prefix} {meta['created_at'][:10]} · 创意 {meta['ideas']} 条",
                text)
        print(f"[schedule] 创意工坊完成：{meta.get('ideas')} 条")
    except Exception as e:  # noqa: BLE001
        logger.log_error("创意工坊定时任务失败", e)
        mailer.notify_failure(cfg.get("mail", {}) or {}, "创意生成失败", str(e))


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

    weekly_cfg = sch.get("weekly", {}) or {}
    if weekly_cfg.get("enabled", False):
        scheduler.add_job(
            _weekly_job,
            CronTrigger(day_of_week=weekly_cfg.get("weekday", "mon"),
                        hour=int(weekly_cfg.get("hour", 9)),
                        minute=int(weekly_cfg.get("minute", 45))))

    ideas_sched = (cfg.get("ideas", {}) or {}).get("schedule", {}) or {}
    if ideas_sched.get("enabled", False):
        scheduler.add_job(
            _ideas_job,
            CronTrigger(day_of_week=ideas_sched.get("weekday", "fri"),
                        hour=int(ideas_sched.get("hour", 18)),
                        minute=int(ideas_sched.get("minute", 0))))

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
        recent_runs = db_mod.recent_scans(conn, 14, "daily")
    finally:
        conn.close()

    # 近 7 天新闻（来自本地归档，不重新抓取）
    news_items = news_archive.load_since(
        cfg.get("state", {}).get("news_archive_file",
                                 "state/news_archive.jsonl"),
        (datetime.now() - timedelta(days=7)).isoformat(timespec="seconds"))[:12]

    # token 用量趋势：按时间正序，便于画柱状条
    token_trend = [(r["started_at"][5:10],
                    int(r["stats"].get("token本次") or 0))
                   for r in reversed(recent_runs)]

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
        topics=topic_options(cfg),
        filter_topic=topic, filter_venue=venue,
        venues=[v for v, _ in stats["by_venue"]],
        next_run=setup_scheduler(cfg) if scheduler is None else _next_run_desc(cfg),
        last_daily=last_daily, news_items=news_items, token_trend=token_trend,
        token_budget=int(cfg.get("llm", {}).get("token_budget_daily", 0) or 0))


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
    scan_cfg = cfg.get("scan", {}) or {}
    scan_err = request.args.get("err", "")
    try:
        start, end = scan_mod.resolve_range(cfg)
        scan_range = scan_mod.range_label(start, end)
    except ValueError as e:
        scan_range = "区间配置有误"
        scan_err = scan_err or str(e)
    return render_template(
        "scan.html", stats=stats, last_backfill=last_backfill,
        papers=papers, filtered_count=filtered_count,
        topics=topic_options(cfg),
        venues=[v for v, _ in stats["by_venue"]],
        filter_topic=topic, filter_venue=venue, kind_map=venue_kind_map(cfg),
        scan_start=scan_cfg.get("start", "") or "",
        scan_end=scan_cfg.get("end", "") or "",
        scan_range=scan_range,
        scan_error=scan_err,
        llm_enabled=cfg.get("llm", {}).get("enabled", True))


@app.route("/scan/start", methods=["POST"])
def scan_start():
    cfg = load_cfg()
    start_raw = (request.form.get("start") or "").strip()
    end_raw = (request.form.get("end") or "").strip()
    err = scan_mod.month_range_error(start_raw, end_raw)
    if err:
        from urllib.parse import quote
        return redirect("/scan?err=" + quote(err))
    scan_cfg = cfg.get("scan", {}) or {}
    if scan_cfg.get("start", "") != start_raw or scan_cfg.get("end", "") != end_raw:
        scan_mod.write_range_to(CONFIG_PATH, start_raw, end_raw)  # 只改两行，保留注释
    _start_job("backfill",
               lambda c: scan_mod.backfill_scan(c, progress_cb=_progress))
    return redirect("/scan")


@app.route("/scan/refine", methods=["POST"])
def scan_refine():
    _start_job("refine",
               lambda cfg: scan_mod.llm_refine(cfg, progress_cb=_progress))
    return redirect("/scan")


@app.route("/run-now", methods=["POST"])
def run_now():
    scope = request.form.get("scope", "all")
    if scope not in ("all", "paper", "news"):
        scope = "all"
    labels = {"paper": "抓取论文（按配置窗口）", "news": "抓取新闻（RSS）",
              "all": "抓取论文与新闻"}

    def job(cfg: dict):
        _progress(labels[scope])
        out = pipeline_run(cfg, use_llm=True, progress_cb=_progress, scope=scope)
        return {"日报": str(out)} if out else {"结果": "新闻已更新"}

    _start_job(scope, job)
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


def _all_venues(cfg: dict) -> list:
    """刊物表全部条目，供「论文抓取刊物」多选使用。"""
    return venues_mod.load_venues(
        Path(cfg.get("venues", {}).get("file", "重要期刊会议时间表.xlsx")))


@app.route("/config", methods=["GET", "POST"])
def config_page():
    cfg = load_cfg()
    saved = False
    error = ""

    if request.method == "POST":
        f = request.form
        start_raw = (f.get("scan_start") or "").strip()
        end_raw = (f.get("scan_end") or "").strip()
        error = scan_mod.month_range_error(start_raw, end_raw) or ""

        if not error:
            # 关键词组完全自定义：表单按顺序提交组名与关键词，组间 AND、组内 OR
            groups: dict[str, list[str]] = {}
            for name, text in zip(f.getlist("group_name"),
                                  f.getlist("group_keywords")):
                name = (name or "").strip()
                terms = [s.strip() for s in (text or "").splitlines() if s.strip()]
                if name and terms:
                    groups[name] = terms

            # 主题桶同样可自定义：名称 + 每行一个关键词
            topic_cfg: dict[str, list[str]] = {}
            for name, text in zip(f.getlist("topic_name"),
                                  f.getlist("topic_terms")):
                name = (name or "").strip()
                terms = [s.strip() for s in (text or "").splitlines() if s.strip()]
                if not name and not terms:
                    continue
                if not name:
                    error = "主题名称不能为空。"
                elif not terms:
                    error = f"主题「{name}」的关键词不能为空。"
                elif name in topic_cfg:
                    error = f"主题名称重复：{name}"
                if error:
                    break
                topic_cfg[name] = terms
            if not error and not topic_cfg:
                error = "至少保留一个主题。"

            if not error:
                cfg["keywords"] = groups
                cfg["topics"] = topic_cfg
                venue_cfg = cfg.setdefault("venues", {})
                venue_cfg["categories"] = f.getlist("categories")
                venue_cfg["selected"] = f.getlist("selected_venues")
                scan_cfg = cfg.setdefault("scan", {})
                scan_cfg["start"], scan_cfg["end"] = start_raw, end_raw

                save_cfg(cfg)
                setup_scheduler(cfg)  # 定时参数可能改了，重建任务
                saved = True

    return render_template(
        "config.html", cfg=cfg, saved=saved, error=error,
        all_categories=_all_categories(cfg),
        all_venues=_all_venues(cfg),
        topics=list(cfg.get("topics", {}).keys()),
        topic_groups=list((cfg.get("topics") or {}).items())
        if isinstance(cfg.get("topics"), dict) else [],
        keyword_groups=list((cfg.get("keywords") or {}).items())
        if isinstance(cfg.get("keywords"), dict) else [])


@app.route("/ideas")
def ideas_page():
    cfg = load_cfg()
    ideas_cfg = cfg.get("ideas", {}) or {}
    recent = ideas_mod.load_recent(
        ideas_cfg.get("archive_file", "state/ideas.jsonl"), limit=60)
    last = ideas_mod.load_last_run(
        ideas_cfg.get("last_run_file", "state/last_ideas.json"))

    days = max(1, int(ideas_cfg.get("source_days", 7)))
    since = (datetime.now() - timedelta(days=days)).isoformat(timespec="seconds")
    news_count = len(news_archive.load_since(
        (cfg.get("state", {}) or {}).get(
            "news_archive_file", "state/news_archive.jsonl"), since))
    paper_count = 0
    try:
        conn = db_conn(cfg)
        try:
            paper_count = db_mod.count_papers(conn)
        finally:
            conn.close()
    except Exception:  # noqa: BLE001 - 统计失败不影响页面
        pass

    mail_cfg = cfg.get("mail", {}) or {}
    llm_cfg = cfg.get("llm", {}) or {}
    return render_template(
        "ideas.html", ideas=recent, last_run=last, ideas_cfg=ideas_cfg,
        news_count=news_count, paper_count=paper_count, source_days=days,
        mail_ready=bool(mail_cfg.get("enabled")),
        mail_key_set=_env_ready(mail_cfg.get("password_env", "")),
        llm_ready=_env_ready(llm_cfg.get("api_key_env", "")))


@app.route("/ideas/generate", methods=["POST"])
def ideas_generate():
    cfg = load_cfg()
    ideas_cfg = cfg.get("ideas", {}) or {}
    if not ideas_cfg.get("enabled", True):
        return jsonify({"ok": False,
                        "error": "创意工坊已停用，请到「系统设置」开启。"}), 400
    manual = (request.form.get("manual_text") or "").strip()[:8000]
    use_news = bool(request.form.get("use_news"))
    use_papers = bool(request.form.get("use_papers"))
    if not manual and not use_news and not use_papers:
        return jsonify({"ok": False,
                        "error": "至少选择一种原料来源，或粘贴一段文本。"}), 400

    def job(c: dict):
        return ideas_mod.run(c, manual_text=manual, use_news=use_news,
                             use_papers=use_papers, progress_cb=_progress)

    if not _start_job("ideas", job):
        return jsonify({"ok": False, "error": "已有任务在运行，请稍后再试。"}), 409
    return jsonify({"ok": True})


@app.route("/ideas/email", methods=["POST"])
def ideas_email():
    cfg = load_cfg()
    mail_cfg = cfg.get("mail", {}) or {}
    if not mail_cfg.get("enabled", False):
        return jsonify({"ok": False,
                        "error": "邮件未启用：请到「系统设置」填写 SMTP 并开启邮件推送。"}), 400
    ideas_cfg = cfg.get("ideas", {}) or {}
    meta = ideas_mod.load_last_run(
        ideas_cfg.get("last_run_file", "state/last_ideas.json"))
    report = meta.get("report", "")
    if not report or not Path(report).exists():
        return jsonify({"ok": False,
                        "error": "还没有可发送的创意报告，请先生成一次。"}), 400
    text = Path(report).read_text(encoding="utf-8")
    prefix = ideas_cfg.get("email_prefix", "[创意工坊]")
    subject = f"{prefix} {meta.get('created_at', '')[:10]} · 创意 {meta.get('ideas', 0)} 条"
    try:
        mailer.send_markdown(mail_cfg, subject, text)
    except Exception as e:  # noqa: BLE001 - 展示给用户
        return jsonify({"ok": False, "error": f"发送失败：{e}"}), 500
    return jsonify({"ok": True, "message": "已发送到邮箱"})


@app.route("/settings", methods=["GET", "POST"])
def settings_page():
    """系统设置：定时、LLM、邮件、数据源、翻译、服务端口。密钥只存环境变量。"""
    cfg = load_cfg()
    saved = False
    error = ""

    if request.method == "POST":
        f = request.form

        sch = cfg.setdefault("schedule", {})
        sch["enabled"] = bool(f.get("schedule_enabled"))
        sch["hour"] = _int(f.get("hour"), 9, 0, 23)
        sch["minute"] = _int(f.get("minute"), 30, 0, 59)
        weekly = sch.setdefault("weekly", {})
        weekly["enabled"] = bool(f.get("weekly_enabled"))
        weekday = f.get("weekly_weekday", "mon")
        weekly["weekday"] = weekday if weekday in dict(WEEKDAYS) else "mon"
        weekly["hour"] = _int(f.get("weekly_hour"), 9, 0, 23)
        weekly["minute"] = _int(f.get("weekly_minute"), 45, 0, 59)

        win = cfg.setdefault("window", {})
        for key in ("paper", "news"):
            w = win.setdefault(key, {})
            w["anchor_hour"] = _int(f.get(f"{key}_anchor_hour"), 8, 0, 23)
            w["lookback_hours"] = _int(f.get(f"{key}_lookback_hours"), 24, 1, 720)

        llm = cfg.setdefault("llm", {})
        llm["enabled"] = bool(f.get("llm_enabled"))
        llm["base_url"] = (f.get("llm_base_url") or "").strip()
        llm["model"] = (f.get("llm_model") or "").strip()
        llm["api_key_env"] = (f.get("llm_api_key_env") or "").strip()
        llm["threshold"] = _int(f.get("threshold"), 6, 0, 10)
        llm["summary_chars"] = _int(f.get("summary_chars"), 240, 50, 2000)
        llm["batch_size"] = _int(f.get("batch_size"), 25, 1, 100)
        llm["token_budget_daily"] = _int(
            f.get("token_budget_daily"), 30000, 0, 10_000_000)
        llm["cache_days"] = _int(f.get("cache_days"), 30, 0, 3650)
        llm["workers"] = _int(f.get("workers"), 4, 1, 32)

        mail = cfg.setdefault("mail", {})
        mail["enabled"] = bool(f.get("mail_enabled"))
        mail["host"] = (f.get("mail_host") or "").strip()
        mail["port"] = _int(f.get("mail_port"), 465, 1, 65535)
        mail["ssl"] = bool(f.get("mail_ssl"))
        mail["starttls"] = bool(f.get("mail_starttls"))
        mail["user"] = (f.get("mail_user") or "").strip()
        mail["password_env"] = (f.get("mail_password_env") or "").strip()
        mail["from_name"] = (f.get("mail_from_name") or "论文监听器").strip()
        mail["to"] = _split_list(f.get("mail_to") or "")
        mail["cc"] = _split_list(f.get("mail_cc") or "")
        mail["subject_prefix"] = (
            f.get("mail_subject_prefix") or "[论文日报]").strip()
        mail["weekly_subject_prefix"] = (
            f.get("mail_weekly_subject_prefix") or "[论文周报]").strip()
        mail["alert_on_failure"] = bool(f.get("mail_alert_on_failure"))
        mail["send_when_empty"] = bool(f.get("mail_send_when_empty"))

        sources = cfg.setdefault("sources", {})
        arxiv = sources.setdefault("arxiv", {})
        arxiv["enabled"] = bool(f.get("arxiv_enabled"))
        arxiv["categories"] = _split_list(f.get("arxiv_categories") or "")
        sources.setdefault("dblp", {})["enabled"] = bool(f.get("dblp_enabled"))
        sources.setdefault("openalex", {})["enabled"] = bool(
            f.get("openalex_enabled"))
        sources.setdefault("news", {})["enabled"] = bool(f.get("news_enabled"))

        tr = cfg.setdefault("translate", {})
        tr["enabled"] = bool(f.get("translate_enabled"))
        provider = f.get("translate_provider", "auto")
        tr["provider"] = (provider if provider in
                          ("auto", "llm", "mymemory", "none") else "auto")
        tr["target"] = (f.get("translate_target") or "zh-CN").strip()
        tr["max_chars"] = _int(f.get("translate_max_chars"), 400, 50, 2000)

        web = cfg.setdefault("web", {})
        web["host"] = (f.get("web_host") or "127.0.0.1").strip()
        web["port"] = _int(f.get("web_port"), 5000, 1, 65535)

        idea = cfg.setdefault("ideas", {})
        idea["enabled"] = bool(f.get("ideas_enabled"))
        idea["use_news"] = bool(f.get("ideas_use_news"))
        idea["use_papers"] = bool(f.get("ideas_use_papers"))
        idea["source_days"] = _int(f.get("ideas_source_days"), 7, 1, 90)
        idea["max_items"] = _int(f.get("ideas_max_items"), 40, 5, 200)
        idea["themes"] = _int(f.get("ideas_themes"), 4, 1, 6)
        idea["per_theme"] = _int(f.get("ideas_per_theme"), 3, 1, 6)
        idea["max_ideas"] = _int(f.get("ideas_max_ideas"), 10, 1, 30)
        try:
            idea["temperature"] = max(
                0.0, min(1.5, float(f.get("ideas_temperature", 0.9))))
        except (TypeError, ValueError):
            idea["temperature"] = 0.9
        idea["email_prefix"] = (
            f.get("ideas_email_prefix") or "[创意工坊]").strip()
        isch = idea.setdefault("schedule", {})
        isch["enabled"] = bool(f.get("ideas_sched_enabled"))
        iwd = f.get("ideas_sched_weekday", "fri")
        isch["weekday"] = iwd if iwd in dict(WEEKDAYS) else "fri"
        isch["hour"] = _int(f.get("ideas_sched_hour"), 18, 0, 23)
        isch["minute"] = _int(f.get("ideas_sched_minute"), 0, 0, 59)
        isch["send_email"] = bool(f.get("ideas_sched_email"))

        addresses = mail["to"] + mail["cc"]
        if llm["enabled"] and not (llm["base_url"] and llm["model"]):
            error = "启用 LLM 需要填写接口地址与模型名。"
        elif mail["enabled"] and not (mail["host"] and mail["user"] and mail["to"]):
            error = "启用邮件需要填写 SMTP 服务器、发件邮箱和至少一个收件人。"
        elif any("@" not in a or a.startswith("@") or a.endswith("@")
                 for a in addresses):
            error = "收件人 / 抄送中存在格式不正确的邮箱地址。"
        elif mail["enabled"] and not mail["password_env"]:
            error = "启用邮件需要指定授权码环境变量名。"

        if not error:
            save_cfg(cfg)
            setup_scheduler(cfg)  # 定时 / 周报时间可能改了，重建任务
            saved = True

    mail = cfg.get("mail", {}) or {}
    llm = cfg.get("llm", {}) or {}
    arxiv_cfg = (cfg.get("sources", {}) or {}).get("arxiv", {}) or {}
    return render_template(
        "settings.html", cfg=cfg, saved=saved, error=error, weekdays=WEEKDAYS,
        llm_key_set=_env_ready(llm.get("api_key_env", "")),
        mail_key_set=_env_ready(mail.get("password_env", "")),
        mail_to=", ".join(mail.get("to") or []),
        mail_cc=", ".join(mail.get("cc") or []),
        arxiv_categories=", ".join(arxiv_cfg.get("categories") or []))


def main() -> int:
    cfg = load_cfg()
    try:
        import flask, apscheduler  # noqa: F401
    except ImportError:
        print("缺少依赖，请先执行：pip install flask apscheduler")
        return 1
    logger.setup((cfg.get("logging", {}) or {}).get("file", "logs/app.log"))
    db_conn(cfg).close()  # 提前初始化数据库
    print(f"定时任务：{setup_scheduler(cfg)}")
    web = cfg.get("web", {})
    app.run(host=web.get("host", "127.0.0.1"),
            port=int(web.get("port", 5000)), debug=False)
    return 0


if __name__ == "__main__":
    sys.exit(main())
