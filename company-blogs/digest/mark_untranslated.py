#!/usr/bin/env python3
"""把通过 git 拉进来、还没翻译的公司博客标成"未翻译"。

只改 sqlite 里的 translated 标记，不动 Markdown 原文。
标记之后，下一次 `python3 -m digest run` 会把这些文章放进翻译队列重译。

    为什么需要这个：流水线启动时只从数据库里挑 status='saved' 且
    translated=0 的行送进翻译。git 拉进来的笔记在库里没有对应行，
    永远不会被重译，所以要先补行或把 translated 改回 0。

路径不写死：输出目录和数据库路径都从同目录的 sources.yaml 读取。
数据库是 sqlite（一种把数据存成单个文件的数据库）；translated 列 1 表示已译，0 表示未译。

用法（在 company-blogs 目录下执行）：
    python3 -m digest.mark_untranslated                        # 处理下面写死的 6 篇，直接写入
    python3 -m digest.mark_untranslated --dry-run              # 只预演，不写库
    python3 -m digest.mark_untranslated --since 2026-12-13     # 按创建日期自动找，不用改代码
    python3 -m digest.mark_untranslated --force                # 正文已有中文也照样标记
"""

from __future__ import annotations

import argparse
import re
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

# ---------- 路径：全部按本文件位置推导，不写死 ----------
PACKAGE_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = PACKAGE_DIR.parent
SOURCES = PROJECT_ROOT / "sources.yaml"
DEFAULT_OUTPUT_DIR = PROJECT_ROOT / "output"
DEFAULT_STATE_DB = PROJECT_ROOT / "state" / "crawl.sqlite"

# ---------- 2026-12-13 通过 git 拉进来、还没翻译的 6 篇（相对输出目录的路径） ----------
FILES = [
    "Clay/20261211-How Maven AGI Runs Pipeline Tuesday - The GTM with Clay Blog.md",
    "Hugging Face/20261206-Knowledge Is Data, Not Weights ColdWeight Gives a 3B-Active Model 2.8x the Correct Answers on One Desktop Machine.md",
    "Hugging Face/20261206-MaxSim, Explained Why One Line of Text Can Hijack ColPali.md",
    "Hugging Face/20261212-The Brain Teaching Challenge How Would You Teach 1,024 Digital Neurons.md",
    "LangChain/20261211-Evaluation of Agentic Products Powered by LangSmith at Expedia Group.md",
    "LangChain/20261212-What It Actually Takes to Build on the Second Frontier of Intelligence.md",
]

CN_RE = re.compile(r"[\u4e00-\u9fff]")
LETTER_RE = re.compile(r"[A-Za-z]")
# 正文中文占比低于这个值，就当作"没翻译过"
UNTRANSLATED_RATIO = 0.05


def utc_now() -> str:
    """和流水线一致的时间格式：带时区的 ISO 字符串。"""
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def parse_note(path: Path) -> tuple[dict[str, str], str]:
    """一次读完文件，返回 (Properties 里的字段, 正文)。不依赖 PyYAML。"""
    text = path.read_text(encoding="utf-8")
    if not text.startswith("---"):
        return {}, text
    end = text.find("\n---\n", 3)
    if end == -1:
        return {}, text
    meta: dict[str, str] = {}
    for line in text[3:end].splitlines():
        match = re.match(r"^([A-Za-z_]+):\s*(.*)$", line)
        if not match:
            continue
        key, value = match.group(1), match.group(2).strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        meta[key] = value
    return meta, text[end + 5:]


def chinese_ratio(text: str) -> float:
    """中文占（中文+英文字母）的比例，和流水线判断"是否已译"的算法一致。"""
    plain = re.sub(r"```.*?```", "", text, flags=re.S)
    chinese = len(CN_RE.findall(plain))
    if not chinese:
        return 0.0
    letters = chinese + len(LETTER_RE.findall(plain))
    return chinese / letters if letters else 0.0


def _resolve(value: object, default: Path) -> Path:
    """sources.yaml 里的相对路径按项目根目录展开。"""
    path = Path(str(value or default))
    return path if path.is_absolute() else (PROJECT_ROOT / path)


def load_config(path: Path = SOURCES) -> tuple[Path, Path, str]:
    """从 sources.yaml 读出 (输出目录, 数据库, 配置文件原文)。读不到就用默认值。"""
    if not path.is_file():
        print(f"[警告] 找不到 {path}，输出目录和数据库用默认值", file=sys.stderr)
        return DEFAULT_OUTPUT_DIR, DEFAULT_STATE_DB, ""
    text = path.read_text(encoding="utf-8")
    output_dir: object = ""
    state_db: object = ""
    try:
        import yaml  # 装了 PyYAML 就正规解析
        data = yaml.safe_load(text) or {}
        output_dir = data.get("output_dir") or ""
        state_db = data.get("state_db") or ""
    except Exception:
        # 没装 PyYAML 时只抓顶层两行
        found = re.search(r"^output_dir:\s*(.+)$", text, re.M)
        output_dir = found.group(1).strip().strip("'\"") if found else ""
        found = re.search(r"^state_db:\s*(.+)$", text, re.M)
        state_db = found.group(1).strip().strip("'\"") if found else ""
    return _resolve(output_dir, DEFAULT_OUTPUT_DIR), _resolve(state_db, DEFAULT_STATE_DB), text


def load_sources(text: str) -> list[tuple[str, str, str]]:
    """从 sources.yaml 原文里取 [(id, name, include 正则), ...]。"""
    if not text:
        return []
    try:
        import yaml
        data = yaml.safe_load(text) or {}
        return [
            (str(item["id"]), str(item["name"]), str(item.get("include") or ""))
            for item in data.get("sources") or []
        ]
    except Exception:
        pass
    # 没装 PyYAML 时的简化解析：只认 sources 列表里的 id / name / include
    entries: list[dict[str, str]] = []
    current: dict[str, str] | None = None
    for line in text.splitlines():
        start = re.match(r"^\s*-\s+id:\s*(.+?)\s*$", line)
        if start:
            current = {"id": start.group(1).strip("'\"")}
            entries.append(current)
            continue
        if current is None:
            continue
        field = re.match(r"^\s+(name|include):\s*(.+?)\s*$", line)
        if field:
            current[field.group(1)] = field.group(2).strip().strip("'\"")
    return [(e.get("id", ""), e.get("name", ""), e.get("include", "")) for e in entries]


def resolve_source(company: str, url: str, sources: list[tuple[str, str, str]]) -> str:
    """用公司名找到对应来源，再用 include 正则确认 URL 属于它。"""
    same_name = [s for s in sources if s[1] == company] or [
        s for s in sources if s[1].lower() == company.lower()
    ]
    for source_id, _name, include in same_name:
        if include:
            try:
                if re.search(include, url):
                    return source_id
            except re.error:
                pass
    if same_name:
        return same_name[0][0]
    # 公司名对不上时退回目录名转小写，例如 "Hugging Face" -> "hugging-face"
    return company.lower().replace(" ", "-")


def normalize_published(value: str) -> str:
    """Properties 只写日期时补成带时区的 ISO 时间，和库里其他行一致。"""
    value = (value or "").strip()
    if not value:
        return ""
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        return f"{value}T00:00:00+00:00"
    return value


def discover(output_dir: Path, since: str) -> list[str]:
    """扫描输出目录，找出创建日期 >= since 且正文没有中文的笔记。"""
    found: list[str] = []
    for path in output_dir.rglob("*.md"):
        if not path.is_file():
            continue
        meta, body = parse_note(path)
        created = meta.get("created", "")
        if created and created >= since and chinese_ratio(body) < UNTRANSLATED_RATIO:
            found.append(str(path.relative_to(output_dir)))
    return sorted(found)


def ensure_schema(conn: sqlite3.Connection) -> None:
    """表不存在就建，老库缺 translated 列就补，和流水线的初始化一致。"""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS articles (
            source_id TEXT NOT NULL,
            url TEXT NOT NULL,
            title TEXT NOT NULL DEFAULT '',
            published TEXT NOT NULL DEFAULT '',
            hint_kind TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL,
            attempts INTEGER NOT NULL DEFAULT 0,
            filepath TEXT NOT NULL DEFAULT '',
            error TEXT NOT NULL DEFAULT '',
            updated_at TEXT NOT NULL,
            PRIMARY KEY (source_id, url)
        )
        """
    )
    columns = {row[1] for row in conn.execute("PRAGMA table_info(articles)")}
    if "translated" not in columns:
        conn.execute("ALTER TABLE articles ADD COLUMN translated INTEGER NOT NULL DEFAULT 1")


def find_row(conn: sqlite3.Connection, source_id: str, url: str, filepath: str):
    """先按 (来源, 链接) 找，再按链接找，最后按文件路径找。"""
    row = conn.execute(
        "SELECT source_id, url, translated, status FROM articles WHERE source_id = ? AND url = ?",
        (source_id, url),
    ).fetchone()
    if row:
        return row
    row = conn.execute(
        "SELECT source_id, url, translated, status FROM articles WHERE url = ?", (url,)
    ).fetchone()
    if row:
        return row
    return conn.execute(
        "SELECT source_id, url, translated, status FROM articles WHERE filepath = ?", (filepath,)
    ).fetchone()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python3 -m digest.mark_untranslated",
        description="把没翻译的公司博客标成未翻译，下次 run 会重译",
    )
    parser.add_argument("--dry-run", action="store_true", help="只打印要做什么，不写数据库")
    parser.add_argument("--force", action="store_true", help="正文里已经有中文也照样标记")
    parser.add_argument("--since", metavar="YYYY-MM-DD", help="按创建日期自动找笔记，例如 2026-12-13")
    parser.add_argument("--db", type=Path, help="覆盖进度数据库路径")
    parser.add_argument("--output-dir", type=Path, help="覆盖 Markdown 输出目录")
    parser.add_argument("files", nargs="*", help="只处理这些文件（相对输出目录的路径）")
    args = parser.parse_args(argv)

    output_dir, state_db, sources_text = load_config()
    output_dir = args.output_dir or output_dir
    db = args.db or state_db
    sources = load_sources(sources_text)

    if not db.is_file():
        print(f"[错误] 数据库不存在：{db}", file=sys.stderr)
        return 2
    if not output_dir.is_dir():
        print(f"[错误] 输出目录不存在：{output_dir}", file=sys.stderr)
        return 2

    print(f"输出目录：{output_dir}")
    print(f"数据库：{db}")

    if args.files:
        targets = args.files
    elif args.since:
        print(f"扫描 created >= {args.since} 的笔记……")
        targets = discover(output_dir, args.since)
        print(f"找到 {len(targets)} 篇正文没有中文的笔记")
    else:
        targets = FILES

    if not targets:
        print("没有需要处理的文章。")
        return 0

    conn = sqlite3.connect(db, timeout=15)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        ensure_schema(conn)

        changed = skipped = missing = already = 0
        for rel in targets:
            path = (output_dir / rel).resolve()
            print(f"\n--- {rel}")
            if not path.is_file():
                print("    [跳过] 文件不存在")
                missing += 1
                continue

            meta, body = parse_note(path)
            url = meta.get("source", "").strip()
            company = meta.get("company", "").strip() or path.parent.name
            title = meta.get("title", "").strip()
            published = normalize_published(meta.get("published", ""))
            if not url:
                print("    [跳过] Properties 里没有 source 链接，无法对应数据库记录")
                skipped += 1
                continue

            ratio = chinese_ratio(body)
            if ratio >= UNTRANSLATED_RATIO and not args.force:
                print(f"    [跳过] 正文已有中文（中文占比 {ratio:.0%}），加 --force 才会重标")
                skipped += 1
                continue

            source_id = resolve_source(company, url, sources)
            row = find_row(conn, source_id, url, str(path))
            now = utc_now()

            if row is None:
                print(f"    [新增] source_id={source_id}")
                print(f"           url={url}")
                print("           translated: 无记录 -> 0")
                if not args.dry_run:
                    conn.execute(
                        """
                        INSERT INTO articles (
                            source_id, url, title, published, hint_kind, status,
                            attempts, filepath, error, updated_at, translated
                        ) VALUES (?, ?, ?, ?, 'page', 'saved', 1, ?, '', ?, 0)
                        """,
                        (source_id, url, title, published, str(path), now),
                    )
                changed += 1
            else:
                old_source, old_url = row[0], row[1]
                # 本来就未译的行照样刷新 filepath（文件可能被改名过），但不算"这次改动"
                was_untranslated = row[2] == 0 and row[3] == "saved"
                if was_untranslated:
                    print(f"    [保持] source_id={old_source}  已经是未翻译状态，只刷新路径")
                    already += 1
                else:
                    print(f"    [更新] source_id={old_source}  translated: {row[2]} -> 0  status={row[3]}")
                    changed += 1
                if not args.dry_run:
                    conn.execute(
                        """
                        UPDATE articles
                        SET status = 'saved',
                            translated = 0,
                            error = '',
                            attempts = MAX(attempts, 1),
                            title = CASE WHEN ? != '' THEN ? ELSE title END,
                            published = CASE WHEN ? != '' THEN ? ELSE published END,
                            filepath = ?,
                            updated_at = ?
                        WHERE source_id = ? AND url = ?
                        """,
                        (title, title, published, published, str(path), now, old_source, old_url),
                    )

        if not args.dry_run:
            conn.commit()

        pending = conn.execute(
            "SELECT COUNT(*) FROM articles WHERE status = 'saved' AND translated = 0 AND filepath != ''"
        ).fetchone()[0]
    finally:
        conn.close()

    print("\n" + "=" * 60)
    print(
        f"处理 {len(targets)} 篇：改动 {changed}，本来就未译 {already}，"
        f"跳过 {skipped}，文件缺失 {missing}"
    )
    if args.dry_run:
        print("这是预演，数据库没变。确认无误后去掉 --dry-run 再跑一次。")
    else:
        print(f"数据库里现在待翻译：{pending} 篇")
        print("下一步执行：")
        print(f"  cd {PROJECT_ROOT}")
        print("  python3 -m digest run")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
