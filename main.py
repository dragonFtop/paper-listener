"""论文监听器入口。

用法：
    python main.py                 # 按 config.yaml 的 days 抓取
    python main.py --days 7        # 抓最近 7 天
    python main.py --no-llm        # 跳过 LLM 精筛（纯关键词模式）
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import yaml

from src.pipeline import run

# Windows 控制台默认 GBK，强制 UTF-8 防止中文输出乱码
if sys.stdout.encoding and sys.stdout.encoding.lower() != "utf-8":
    sys.stdout.reconfigure(encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description="AI 多模态安全论文监听器")
    parser.add_argument("--days", type=int, default=None,
                        help="抓取最近 N 天（默认读 config.yaml 的 fetch.days）")
    parser.add_argument("--no-llm", action="store_true", help="禁用 LLM 精筛")
    parser.add_argument("--config", default="config.yaml", help="配置文件路径")
    args = parser.parse_args()

    cfg_path = Path(args.config)
    if not cfg_path.exists():
        print(f"找不到配置文件：{cfg_path}", file=sys.stderr)
        return 1
    cfg = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}

    days = args.days or cfg.get("fetch", {}).get("days", 3)
    print(f"开始抓取最近 {days} 天的论文…")
    out_path = run(cfg, days, use_llm=not args.no_llm)
    print(f"完成，日报已写入：{out_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
