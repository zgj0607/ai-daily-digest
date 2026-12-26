"""扫描日报剪藏：补 YAML Properties、译英文标题/未译正文。"""
from __future__ import annotations

import re
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date
from pathlib import Path
from urllib.parse import urlparse

from digest.config import Settings
from digest.content import _frontmatter_value, _quote, sanitize_filename, title_from_source
from digest.translate import (
    Translator,
    _Block,
    _is_chinese,
    _parse_blocks,
    _should_translate,
    _strip_for_lang,
    configure_llm_concurrency,
)

DEFAULT_DIR = Path("/Users/zhou/Documents/PycharmProject/my-kb/raw/clippings")
_H1 = re.compile(r"^#\s+(.+)$")
_QUOTE_SOURCE = re.compile(r"^>\s*来源:\s*\[([^\]]*)\]\(([^)]+)\)\s*$", re.M)
_QUOTE_ORIGINAL = re.compile(r"^>\s*原文:\s*\[([^\]]*)\]\(([^)]+)\)\s*$", re.M)
_QUOTE_PUBLISHED = re.compile(r"^>\s*发布:\s*(\d{4}-\d{2}-\d{2})\s*$", re.M)


def run_clippings(
    settings: Settings,
    root: Path | None = None,
    *,
    since: str | None = None,
    skip_meta: bool = False,
) -> int:
    target = root or DEFAULT_DIR
    meta_changed = meta_scanned = 0
    if not skip_meta:
        meta_changed, meta_scanned = backfill_clipping_meta(target)
        print(f"[clippings] Properties 回填：改写 {meta_changed}/{meta_scanned}")

    notes = _pending(target, since=since)
    if not notes:
        print("[clippings] 没有需要翻译的英文标题或正文")
        return 0 if meta_changed else 1

    work, renames = [], []
    for note in notes:
        if note["indexes"] or not _is_chinese(note["title"], 0.35):
            work.append(note)
        else:
            renames.append(note)
    since_note = f"，日期>={since}" if since else ""
    print(
        f"[clippings] 待处理 {len(notes)} 篇{since_note}："
        f"翻译 {len(work)}，只改文件名 {len(renames)}"
    )
    lock = threading.Lock()
    for note in renames:
        _write_note(note, note["title"], {}, lock)

    if not work:
        print(f"[clippings] 完成 {len(renames)} 篇")
        return 0

    configure_llm_concurrency(settings.llm_concurrency)
    translator = Translator.from_env()

    def one(note: dict) -> int:
        try:
            title_zh = note["title"]
            translated: dict[int, str] = {}
            indexes = note["indexes"]
            if indexes:
                carry = "" if _is_chinese(note["title"], 0.35) else note["title"]
                jobs = [(index, note["blocks"][index].content) for index in indexes]
                got, texts = translator.translate_parts(jobs, carry)
                if got and _is_chinese(got, 0.2):
                    title_zh = got
                for index, text in zip(indexes, texts):
                    cleaned = (text or "").strip()
                    if cleaned and _is_chinese(cleaned, 0.2):
                        translated[index] = cleaned
            if not _is_chinese(title_zh, 0.35):
                title_zh = translator.translate_title(note["title"])
            filename_title = translator.summarize_title_for_filename(title_zh)
            _write_note(note, title_zh, translated, lock, filename_title=filename_title)
            return 1
        except Exception as exc:
            print(f"[clippings] 失败 {note['path'].name}: {exc}", flush=True)
            return 0

    done = 0
    workers = max(1, min(translator.slots, len(work)))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for future in as_completed(pool.submit(one, note) for note in work):
            done += future.result()
            print(f"[clippings] 进度 {done}/{len(work)}", flush=True)
    print(f"[clippings] 完成 {done + len(renames)} 篇")
    return 0 if done or renames or meta_changed else 1


def backfill_clipping_meta(root: Path) -> tuple[int, int]:
    """把旧剪藏头信息收成 YAML Properties。"""
    if not root.is_dir():
        return 0, 0
    changed = scanned = 0
    for path in sorted(root.glob("*.md")):
        if not path.is_file() or "RSS简报" in path.name:
            continue
        scanned += 1
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        rebuilt = render_clipping_markdown(path, text)
        if rebuilt != text:
            path.write_text(rebuilt, encoding="utf-8")
            changed += 1
    return changed, scanned


def render_clipping_markdown(
    path: Path,
    text: str,
    *,
    title_zh: str | None = None,
    body_override: str | None = None,
) -> str:
    parsed = parse_clipping(text, path)
    title = title_zh or parsed["title_zh"] or parsed["title"] or parsed["file_title"] or "untitled"
    title_original = parsed["title_original"]
    if not title_original:
        if parsed["title"] and not _is_chinese(parsed["title"], 0.35):
            title_original = parsed["title"]
        else:
            title_original = title_from_source(parsed["source"]) or title
    body = body_override if body_override is not None else parsed["body"]
    lines = [
        "---",
        f"title: {_quote(title)}",
        f"title_original: {_quote(title_original)}",
    ]
    if parsed["source_name"]:
        lines.append(f"source_name: {_quote(parsed['source_name'])}")
    if parsed["source"]:
        lines.append(f"source: {_quote(parsed['source'])}")
    if parsed["published"]:
        lines.append(f"published: {parsed['published']}")
    lines.append(f"created: {parsed['created'] or date.today().isoformat()}")
    lines.extend(["tags:", "  - clipping", "---", "", body.strip(), ""])
    return "\n".join(lines)


def parse_clipping(text: str, path: Path | None = None) -> dict:
    file_title = re.sub(r"^\d{8}-", "", path.stem) if path else ""
    meta = {
        "title": "",
        "title_zh": "",
        "title_original": "",
        "source": "",
        "source_name": "",
        "published": "",
        "created": "",
        "body": text,
        "file_title": file_title,
    }
    if text.startswith("---\n"):
        end = text.find("\n---\n", 3)
        if end != -1:
            head = text[:end]
            body = text[end + 5 :]
            for key in ("title", "title_original", "source", "source_name", "published", "created"):
                value = _frontmatter_value(head, key)
                if value:
                    meta[key] = value
            meta["title_zh"] = meta["title"] if _is_chinese(meta["title"], 0.35) else ""
            meta["body"] = body
            return meta

    match = _H1.match(text.split("\n", 1)[0].strip())
    title = match.group(1).strip() if match else ""
    sep = text.find("\n---\n")
    head = text[: sep + 5] if sep != -1 else text[:800]
    body = text[sep + 5 :] if sep != -1 else (text.split("\n", 1)[1] if title else text)
    source_m = _QUOTE_SOURCE.search(head)
    original_m = _QUOTE_ORIGINAL.search(head)
    published_m = _QUOTE_PUBLISHED.search(head)
    if source_m:
        meta["source_name"] = source_m.group(1).strip()
        meta["source"] = source_m.group(2).strip()
    if original_m:
        meta["title_original"] = original_m.group(1).strip()
        meta["source"] = original_m.group(2).strip() or meta["source"]
    if published_m:
        meta["published"] = published_m.group(1).strip()
    if not meta["source_name"] and meta["source"]:
        meta["source_name"] = urlparse(meta["source"]).hostname or ""
    meta["title"] = title
    meta["title_zh"] = title if _is_chinese(title, 0.35) else (file_title if _is_chinese(file_title, 0.35) else "")
    meta["body"] = body
    if not meta["created"]:
        stamp = re.match(r"^(\d{4})(\d{2})(\d{2})-", path.name) if path else None
        if stamp:
            meta["created"] = f"{stamp.group(1)}-{stamp.group(2)}-{stamp.group(3)}"
    return meta


def _pending(root: Path, since: str | None = None) -> list[dict]:
    if not root.is_dir():
        return []
    since_stamp = (since or "").strip()
    notes: list[dict] = []
    for path in sorted(root.glob("*.md")):
        if not path.is_file() or "RSS简报" in path.name:
            continue
        stamp_m = re.match(r"^(\d{8})-", path.name)
        if since_stamp and (not stamp_m or stamp_m.group(1) < since_stamp):
            continue
        text = path.read_text(encoding="utf-8")
        parsed = parse_clipping(text, path)
        blocks = _parse_blocks(parsed["body"])
        indexes = _unpaired(blocks)
        title = parsed["title_zh"] or parsed["title"] or parsed["file_title"]
        english = not _is_chinese(title, 0.35) or not _is_chinese(parsed["file_title"], 0.35)
        # 只补「未成对」的英文段落；标题已是中文且没有未译段落则跳过。
        if not indexes and not english:
            continue
        if not indexes and english and _is_chinese(title, 0.35):
            # 文件名偶发英文，标题已中文：不必仅为改名进队。
            continue
        notes.append(
            {
                "path": path,
                "title": title,
                "title_original": parsed["title_original"],
                "blocks": blocks,
                "indexes": indexes,
                "text": text,
            }
        )
    return notes


def _unpaired(blocks: list[_Block]) -> list[int]:
    indexes = []
    for index, block in enumerate(blocks):
        nxt = blocks[index + 1] if index + 1 < len(blocks) else None
        translated = nxt and nxt.type == "text" and _is_chinese(nxt.content, 0.2)
        if (
            block.type == "text"
            and not translated
            and _should_translate(block.content)
            and len(_strip_for_lang(block.content)) >= 8
        ):
            indexes.append(index)
    return indexes


def _write_note(
    note: dict,
    title_zh: str,
    translated: dict[int, str],
    lock: threading.Lock,
    *,
    filename_title: str = "",
) -> None:
    path: Path = note["path"]
    blocks: list[_Block] = note["blocks"]
    parts: list[str] = []
    for index, block in enumerate(blocks):
        parts.append(block.content)
        zh = translated.get(index)
        if zh:
            parts.append(zh)
    body = "\n\n".join(parts).strip() if translated else None
    text = render_clipping_markdown(
        path,
        note["text"],
        title_zh=title_zh if _is_chinese(title_zh, 0.2) else None,
        body_override=body,
    )
    path.write_text(text, encoding="utf-8")
    if _is_chinese(title_zh, 0.2):
        _rename(path, filename_title or title_zh, lock)


def _rename(path: Path, title_zh: str, lock: threading.Lock) -> None:
    stamp = re.match(r"^(\d{8})-", path.name)
    prefix = f"{stamp.group(1)}-" if stamp else ""
    stem = sanitize_filename(title_zh)
    with lock:
        target = path.with_name(f"{prefix}{stem}.md")
        for number in range(2, 20):
            if not target.exists() or target.resolve() == path.resolve():
                break
            target = path.with_name(f"{prefix}{stem}-{number}.md")
        else:
            return
        if path.exists() and target.resolve() != path.resolve():
            path.rename(target)
