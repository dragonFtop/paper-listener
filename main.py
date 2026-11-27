"""论文监听器入口。

用法：
    python main.py                 # 按 config.yaml 的 window.paper 抓取
    python main.py --days 7        # 覆盖窗口配置，抓最近 7 天
    python main.py --no-llm        # 跳过 LLM 精筛（纯关键词模式）
"""

from __future__ import annotations

import argparse
import sys
import traceback
from pathlib import Path

import yaml

from src import logger, mailer
from src.pipeline import run
from src.weekly import run as weekly_run

# Windows 控制台默认 GBK，强制 UTF-8 防止中文输出乱码
if sys.stdout.encoding and sys.stdout.encoding.lower() != "utf-8":
    sys.stdout.reconfigure(encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description="AI 多模态安全论文监听器")
    parser.add_argument("--days", type=int, default=None,
                        help="覆盖窗口配置，抓取最近 N 天")
    parser.add_argument("--weekly", action="store_true",
                        help="生成周报（只读本地数据，不抓取）并按配置发送")
    parser.add_argument("--no-llm", action="store_true", help="禁用 LLM 精筛")
    parser.add_argument("--config", default="config.yaml", help="配置文件路径")
    args = parser.parse_args()

    cfg_path = Path(args.config)
    if not cfg_path.exists():
        print(f"找不到配置文件：{cfg_path}", file=sys.stderr)
        return 1
    cfg = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}

    logger.setup((cfg.get("logging", {}) or {}).get("file", "logs/app.log"))

    try:
        if args.weekly:
            path = weekly_run(cfg)
            print(f"完成，周报已写入：{path}")
            return 0

        print("开始抓取论文…")
        out_path = run(cfg, args.days, use_llm=not args.no_llm)
        print(f"完成，日报已写入：{out_path}")
        return 0
    except Exception as e:  # noqa: BLE001 - 失败要落日志并尝试告警
        logger.log_error("运行失败", e)
        mailer.notify_failure(cfg.get("mail", {}) or {}, "运行失败",
                              traceback.format_exc())
        return 1


if __name__ == "__main__":
    sys.exit(main())
