"""``oc`` command-line interface.

Commands:
  oc init-db              create/migrate the store schema
  oc ingest [--source ID] ingest all (or one) configured sources
"""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

from open_context.core.config import Settings, load_settings
from open_context.core.connectors import build_connector, source_info
from open_context.core.embeddings import build_embedder
from open_context.core.ingest.pipeline import IngestPipeline
from open_context.core.parsers import ParserRegistry
from open_context.core.store.pg_store import PgStore


def _store(settings: Settings, model_id: str) -> PgStore:
    return PgStore(settings.database.url, model_id, settings.embedding.dim)


def cmd_init_db(settings: Settings) -> int:
    """Create or migrate the schema."""
    model_id = (
        f"fake-hash-{settings.embedding.dim}"
        if settings.embedding.provider == "fake"
        else settings.embedding.model
    )
    _store(settings, model_id).ensure_schema()
    print("schema ready")
    return 0


def cmd_ingest(settings: Settings, only: str | None) -> int:
    """Ingest configured sources and print a report per source."""
    embedder = build_embedder(settings.embedding)
    store = _store(settings, embedder.model_id)
    store.ensure_schema()
    pipeline = IngestPipeline(store, embedder, ParserRegistry.default(), settings.chunking)
    targets = [settings.source(only)] if only else settings.sources
    if not targets:
        print("no sources configured", file=sys.stderr)
        return 1
    rc = 0
    for cfg in targets:
        report = pipeline.run(build_connector(cfg), source_info(settings, cfg))
        print(
            f"{cfg.id}: seen={report.documents_seen} written={report.documents_written} "
            f"chunks={report.chunks_written} removed={report.documents_removed} "
            f"errors={len(report.errors)}"
        )
        for err in report.errors:
            print(f"  ERROR {err}", file=sys.stderr)
        rc = rc or (1 if report.errors else 0)
    return rc


def main(argv: list[str] | None = None) -> int:
    """Entry point for the ``oc`` script."""
    ap = argparse.ArgumentParser(prog="oc", description="Open Context CLI")
    ap.add_argument("--config", type=Path, default=None, help="YAML config (default: OC_CONFIG)")
    ap.add_argument("-v", "--verbose", action="store_true")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("init-db", help="create or migrate the store schema")
    p_ing = sub.add_parser("ingest", help="ingest configured sources")
    p_ing.add_argument("--source", default=None, help="only this source id")
    args = ap.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO if args.verbose else logging.WARNING,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    settings = load_settings(args.config)
    if args.cmd == "init-db":
        return cmd_init_db(settings)
    return cmd_ingest(settings, args.source)


if __name__ == "__main__":
    sys.exit(main())
