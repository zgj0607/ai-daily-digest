from __future__ import annotations

import argparse
from dataclasses import replace
from pathlib import Path

from digest.clippings import DEFAULT_DIR, backfill_clipping_meta, run_clippings
from digest.config import load_settings
from digest.content import backfill_title_original
from digest.crawl import run, show_status
from digest.titles import run_titles


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="抓取 AI 公司博客，写入 Obsidian Markdown")
    parser.add_argument("--config", type=Path, help="配置文件路径，默认 sources.yaml")
    sub = parser.add_subparsers(dest="command", required=True)

    run_p = sub.add_parser("run", help="按进度爬取；爬取落盘与翻译流水线并行")
    run_p.add_argument("--source", help="只爬一个来源，例如 anthropic")
    run_p.add_argument("--limit", type=int, help="每个来源本次最多新抓多少篇")
    run_p.add_argument("--output-dir", type=Path, help="覆盖 Markdown 输出目录")
    run_p.add_argument("--state", type=Path, help="覆盖进度数据库路径")
    run_p.add_argument("--article-concurrency", type=int, help="爬取并发（默认见 sources.yaml，当前 8）")
    run_p.add_argument("--source-concurrency", type=int, help="发现并发（默认见 sources.yaml，当前 6）")
    run_p.add_argument("--llm-concurrency", type=int, help="本地翻译模型并发（默认见 sources.yaml，当前 8）")

    status_p = sub.add_parser("status", help="查看每个来源的爬取进度")
    status_p.add_argument("--state", type=Path, help="覆盖进度数据库路径")

    titles_p = sub.add_parser("titles", help="扫描已保存笔记，把英文标题译成中文并改文件名")
    titles_p.add_argument("--output-dir", type=Path, help="覆盖 Markdown 输出目录")
    titles_p.add_argument("--state", type=Path, help="覆盖进度数据库路径")
    titles_p.add_argument("--llm-concurrency", type=int, help="本地翻译模型并发（默认见 sources.yaml）")

    clip_p = sub.add_parser("clippings", help="扫描日报剪藏，补 Properties，并翻译未完成的英文标题/正文")
    clip_p.add_argument("--output-dir", type=Path, help=f"剪藏目录，默认 {DEFAULT_DIR}")
    clip_p.add_argument("--llm-concurrency", type=int, help="本地翻译模型并发（默认见 sources.yaml）")
    clip_p.add_argument(
        "--since",
        help="只处理文件名日期前缀 >= 该值的笔记，例如 20261122",
    )
    clip_p.add_argument(
        "--skip-meta",
        action="store_true",
        help="跳过 Properties 回填，只做翻译",
    )
    clip_p.add_argument(
        "--meta-only",
        action="store_true",
        help="只回填 YAML Properties，不调用翻译模型",
    )

    backfill_p = sub.add_parser(
        "backfill-meta",
        help="给公司博客补 title_original；可选同时回填剪藏 Properties",
    )
    backfill_p.add_argument("--output-dir", type=Path, help="公司博客目录，默认 sources.yaml 的 output_dir")
    backfill_p.add_argument(
        "--clippings-dir",
        type=Path,
        help=f"同时回填剪藏 Properties，默认 {DEFAULT_DIR}",
    )
    backfill_p.add_argument("--skip-clippings", action="store_true", help="不处理剪藏目录")

    args = parser.parse_args(argv)
    settings = load_settings(args.config)
    if getattr(args, "state", None):
        settings = replace(settings, state_db=args.state)
    if getattr(args, "output_dir", None) and args.command != "backfill-meta":
        settings = replace(settings, output_dir=args.output_dir)
    overrides = {
        key: max(1, getattr(args, key))
        for key in ("article_concurrency", "source_concurrency", "llm_concurrency")
        if getattr(args, key, None)
    }
    if overrides:
        settings = replace(settings, **overrides)

    if args.command == "status":
        return show_status(settings)
    if args.command == "titles":
        return run_titles(settings)
    if args.command == "clippings":
        if args.meta_only:
            changed, scanned = backfill_clipping_meta(args.output_dir or DEFAULT_DIR)
            print(f"[clippings] Properties 回填：改写 {changed}/{scanned}")
            return 0 if changed or scanned else 1
        return run_clippings(
            settings,
            args.output_dir,
            since=getattr(args, "since", None),
            skip_meta=bool(getattr(args, "skip_meta", False)),
        )
    if args.command == "backfill-meta":
        company_dir = args.output_dir or settings.output_dir
        changed, scanned = backfill_title_original(company_dir)
        print(f"[backfill] 公司博客 title_original：改写 {changed}/{scanned} -> {company_dir}")
        if not args.skip_clippings:
            clip_dir = args.clippings_dir or DEFAULT_DIR
            c_changed, c_scanned = backfill_clipping_meta(clip_dir)
            print(f"[backfill] 剪藏 Properties：改写 {c_changed}/{c_scanned} -> {clip_dir}")
        return 0
    return run(settings, only=args.source, limit=args.limit)
