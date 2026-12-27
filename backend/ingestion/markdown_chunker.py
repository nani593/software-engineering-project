"""Bounded, line-addressable documentation from a checkout's root README."""

import logging
import os
import re
from io import StringIO
from pathlib import Path

from backend.ingestion.code_chunker import _content_bytes, _split_source, _token_count
from backend.ingestion.file_filter import MAX_FILE_SIZE

MAX_README_CHUNKS = 48
# Leave space in the 16 KiB default prompt for metadata, the question and code.
MAX_README_CONTENT_BYTES = 4096
_HEADING = re.compile(r"^ {0,3}(#{1,6})[ \t]+(.+)")
_FENCE = re.compile(r"^ {0,3}(\x60{3,}|~{3,})")


def readme_ingestion_enabled() -> bool:
    """Read the explicit ingestion toggle; preserve README support by default."""
    value = os.getenv("INDEX_README_ENABLED", "true").strip().lower()
    if value in {"1", "true", "yes", "on"}:
        return True
    if value in {"0", "false", "no", "off"}:
        return False
    raise ValueError("INDEX_README_ENABLED must be true or false.")


def read_root_readme(checkout: str) -> tuple[str, str] | None:
    candidates = sorted(
        (p for p in Path(checkout).iterdir() if p.name.lower() == "readme.md"),
        key=lambda p: (p.name != "README.md", p.name),
    )
    for path in candidates:
        if (
            path.is_symlink()
            or not path.is_file()
            or path.stat().st_size > MAX_FILE_SIZE
        ):
            continue
        text = path.read_text(encoding="utf-8-sig", errors="replace")
        if text.strip() and "\x00" not in text:
            return path.name, text
    return None


def _blocks(lines):
    """Yield contiguous paragraph ranges. Fenced examples stay in their section."""
    headings = {}
    fence = ""
    start = 0
    for i, line in enumerate(lines):
        if fence:
            marker = line.strip()
            if marker.startswith(fence) and not marker.strip(fence[0]):
                fence = ""
            continue
        if match := _FENCE.match(line):
            fence = match[1]
            continue
        heading = _HEADING.match(line)
        if heading or not line.strip():
            if start < i:
                yield tuple(headings.values()), start, i
            start = i + 1
            if heading:
                level = len(heading[1])
                headings = {k: v for k, v in headings.items() if k < level}
                headings[level] = heading[2].strip()[:80]
    if start < len(lines):
        yield tuple(headings.values()), start, len(lines)


def create_readme_chunks(readme, tokenizer, max_sequence_length):
    if not readme:
        return []
    path, text = readme
    # GitHub anchors count newlines, including when prose contains Unicode separators.
    lines = StringIO(text).readlines()
    chunks = []
    pending = previous = None
    target = min(350, max_sequence_length)

    def make(section, start, end):
        return {
            "type": "documentation",
            "file_path": path,
            "name": section[-1] if section else "Introduction",
            "parent_name": " > ".join(section[:-1])[-100:] or None,
            "start_line": start + 1,
            "end_line": end,
            "content": "".join(lines[start:end]),
            "chunk_id": f"{path}:{start + 1}-{end}",
        }

    for section, start, end in _blocks(lines):
        if pending:
            gap = lines[pending["end_line"] : start]
            if section == previous and not any(line.strip() for line in gap):
                merged = make(section, pending["start_line"] - 1, end)
                if (
                    _content_bytes(merged["content"]) <= MAX_README_CONTENT_BYTES
                    and _token_count(merged, tokenizer) <= target
                ):
                    pending = merged
                    continue
            chunks.append(pending)
            pending = None
        if len(chunks) >= MAX_README_CHUNKS:
            logging.getLogger(__name__).warning("README chunk limit reached")
            return chunks[:MAX_README_CHUNKS]
        block = make(section, start, end)
        previous = section
        if (
            _content_bytes(block["content"]) > MAX_README_CONTENT_BYTES
            or _token_count(block, tokenizer) > max_sequence_length
        ):
            chunks.extend(
                _split_source(
                    block,
                    tokenizer,
                    max_sequence_length,
                    max_content_bytes=MAX_README_CONTENT_BYTES,
                    max_parts=MAX_README_CHUNKS + 1 - len(chunks),
                )
            )
        else:
            pending = block
    if pending:
        chunks.append(pending)
    if len(chunks) > MAX_README_CHUNKS:
        logging.getLogger(__name__).warning("README chunk limit reached")
    return chunks[:MAX_README_CHUNKS]
