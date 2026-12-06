"""Structure-aware, character-based chunker.

Chunks never span two sections, so every chunk keeps a precise location for its
citation. Long sections are packed paragraph by paragraph (sentence by sentence
for over-long paragraphs) with a small overlap between consecutive chunks.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from open_context.core.models import Location, Section

_SENTENCE_END = re.compile(r"(?<=[.!?])\s+")


@dataclass(frozen=True)
class ChunkDraft:
    """Chunk text plus where it came from, before ids and embeddings exist."""

    text: str
    location: Location


def _units(text: str, max_chars: int) -> list[str]:
    """Split text into paragraph/sentence/hard-cut units each <= max_chars."""
    out: list[str] = []
    for para in (p.strip() for p in re.split(r"\n\s*\n", text)):
        if not para:
            continue
        if len(para) <= max_chars:
            out.append(para)
            continue
        for sent in _SENTENCE_END.split(para):
            sent = sent.strip()
            while len(sent) > max_chars:
                cut = sent.rfind(" ", 0, max_chars)
                cut = cut if cut > max_chars // 2 else max_chars
                out.append(sent[:cut].strip())
                sent = sent[cut:].strip()
            if sent:
                out.append(sent)
    return out


def _tail(text: str, n: int) -> str:
    """Last ~n chars of text, starting at a word boundary."""
    if n <= 0 or len(text) <= n:
        return "" if n <= 0 else text
    cut = text.find(" ", len(text) - n)
    return text[cut + 1 :] if cut != -1 else ""


def chunk_sections(sections: list[Section], max_chars: int, overlap_chars: int) -> list[ChunkDraft]:
    """Chunk ``sections`` into drafts of at most ~``max_chars`` characters."""
    drafts: list[ChunkDraft] = []
    for section in sections:
        units = _units(section.text, max_chars)
        current = ""
        for unit in units:
            candidate = f"{current}\n\n{unit}" if current else unit
            if len(candidate) <= max_chars:
                current = candidate
                continue
            drafts.append(ChunkDraft(current, section.location))
            overlap = _tail(current, overlap_chars)
            current = f"{overlap}\n\n{unit}" if overlap else unit
            if len(current) > max_chars:  # overlap would overflow: drop it
                current = unit
        if current.strip():
            drafts.append(ChunkDraft(current, section.location))
    return drafts
