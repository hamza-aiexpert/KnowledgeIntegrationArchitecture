"""Download every model Open Context needs, by using them once (Docker build step).

Loads the configured embedding model and parses one sample PDF and DOCX with the
same Docling settings ingest uses, so exactly the needed models land in the
Hugging Face cache. The image then runs with ``HF_HUB_OFFLINE=1``: no network
access at runtime.

Usage:  python scripts/warm_models.py
"""

from __future__ import annotations

import sys
from pathlib import Path

from open_context.core.config import load_settings
from open_context.core.embeddings import build_embedder
from open_context.core.parsers import ParserRegistry, media_type_for

ROOT = Path(__file__).resolve().parent.parent
SAMPLES = [
    ROOT / "sample_data" / "docs" / "policies" / "travel_policy.pdf",
    ROOT / "sample_data" / "docs" / "policies" / "leave_policy.docx",
]


def main() -> int:
    """Warm the embedding model and Docling."""
    settings = load_settings(ROOT / "config" / "open_context.yaml")
    embedder = build_embedder(settings.embedding)
    print(f"embedding model ready: {embedder.model_id} ({len(embedder.embed_query('ok'))}-d)")
    parsers = ParserRegistry.default()
    for path in SAMPLES:
        media_type = media_type_for(path)
        assert media_type is not None
        parsed = parsers.for_media_type(media_type).parse(path.read_bytes(), media_type, path.stem)
        print(f"docling ready: {path.name} -> {len(parsed.sections)} sections")
    return 0


if __name__ == "__main__":
    sys.exit(main())
