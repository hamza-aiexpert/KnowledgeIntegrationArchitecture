"""``oc`` command-line interface.

Commands:
  oc init-db              create/migrate the store schema
  oc ingest [--source ID] ingest all (or one) configured sources, then rebuild the graph
  oc graph build          rebuild the knowledge graph from the index
  oc ontology draft       propose an ontology from the configured Postgres tables
  oc ontology propose     propose new types/relations from new chunks (local Ollama)
  oc ontology export      write an ontology as OWL/Turtle (--from FILE for a draft)
  oc ontology import F    merge an OWL/Turtle file into a candidate draft
  oc watch [--interval S] [--once]  re-ingest sources when they change
  oc search --as USER Q   permission-filtered hybrid search (for manual checks)
  oc eval [--golden F] [-k N] [--json F]  run the golden eval and print a table
  oc api [--host H --port P]  run the FastAPI service
  oc mcp [--transport stdio|streamable-http] [--api-url URL]  run the MCP server
  oc ui [--api-url URL] [--host H --port P]  run the Gradio UI
"""

from __future__ import annotations

import argparse
import contextlib
import logging
import os
import sys
from pathlib import Path

from open_context.core.config import Settings, load_settings
from open_context.core.embeddings import build_embedder
from open_context.core.identity import IdentityDirectory
from open_context.core.ingest.runner import IngestRunner, SourceResult
from open_context.core.models import GraphBuildReport
from open_context.core.policy import PrincipalOverlapPolicy
from open_context.core.retrieval.hybrid import HybridRetriever
from open_context.core.store.db import Database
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


def _print_ingest(results: list[SourceResult]) -> int:
    rc = 0
    for r in results:
        if r.report is None:
            print(f"{r.source_id}: ABORTED {r.aborted}", file=sys.stderr)
            rc = 1
            continue
        rep = r.report
        print(
            f"{r.source_id}: seen={rep.documents_seen} written={rep.documents_written} "
            f"unchanged={rep.documents_unchanged} "
            f"chunks={rep.chunks_written} removed={rep.documents_removed} "
            f"errors={len(rep.errors)}"
        )
        for err in rep.errors:
            print(f"  ERROR {err}", file=sys.stderr)
        rc = rc or (1 if rep.errors else 0)
    return rc


def _print_graph(report: GraphBuildReport) -> None:
    print(
        f"graph: entities={report.entities} relations={report.relations} "
        f"mentions={report.mentions} issues={len(report.issues)}"
    )
    for issue in report.issues:
        print(f"  ISSUE {issue}", file=sys.stderr)


def cmd_ingest(settings: Settings, only: str | None) -> int:
    """Ingest configured sources and print a report per source."""
    targets = [settings.source(only)] if only else settings.sources
    if not targets:
        print("no sources configured", file=sys.stderr)
        return 1
    runner = IngestRunner(settings)
    with runner.lock():
        rc = _print_ingest(runner.ingest(targets))
        if settings.graph.ontology is not None:
            rc = _graph(runner) or rc
        runner.finished()
    return rc


def _graph(runner: IngestRunner) -> int:
    from open_context.core.ontology import OntologyError

    try:
        report = runner.build_graph()
    except OntologyError as e:
        print(f"graph: {e}", file=sys.stderr)
        return 1
    _print_graph(report)
    return 0


def cmd_graph_build(settings: Settings) -> int:
    """Rebuild the knowledge graph from what is in the index."""
    if settings.graph.ontology is None:
        print("graph: no ontology configured (graph.ontology)", file=sys.stderr)
        return 1
    runner = IngestRunner(settings)
    with runner.lock():
        return _graph(runner)


def cmd_graph_extract(settings: Settings, limit: int | None) -> int:
    """Find entities in due documents with the local LLM, then rebuild the graph."""
    from open_context.core.ontology import OntologyError
    from open_context.core.ontology_propose import OntologyProposalError

    if not settings.graph.extraction.enabled:
        print("graph extract: set graph.extraction.enabled: true first", file=sys.stderr)
        return 1
    runner = IngestRunner(settings)
    with runner.lock():
        try:
            rep = runner.extract(limit)
        except (OntologyError, OntologyProposalError, ValueError) as e:
            runner.finished()
            print(f"graph extract: {e}", file=sys.stderr)
            return 1
        types = ", ".join(rep.types) or "none (every ontology type has a table)"
        print(
            f"extract: types {types}; {rep.documents} document(s) read, "
            f"{rep.entities} entities, {rep.pending} still due"
        )
        for err in rep.errors:
            print(f"  ERROR {err}", file=sys.stderr)
        rc = _graph(runner)
        runner.finished()
    return rc or (1 if rep.errors else 0)


def cmd_ontology_draft(
    settings: Settings,
    out: Path | None,
    *,
    force: bool,
    profile: bool,
    ignore_existing: bool,
    to_stdout: bool,
    use_llm: bool = False,
) -> int:
    """Write a validated candidate ontology; never apply it automatically."""
    from open_context.core.llm import build_llm
    from open_context.core.ontology_draft import (
        OntologyDraftError,
        diff_with_existing,
        draft_from_settings,
        write_draft,
    )

    llm = build_llm(settings.llm) if use_llm else None
    if use_llm and llm is None:
        print(
            "ontology draft: --llm needs llm.provider set to ollama (local) in the config",
            file=sys.stderr,
        )
        return 1
    try:
        try:
            result = draft_from_settings(
                settings,
                profile=profile,
                use_existing=not ignore_existing,
                llm=llm,
            )
        except (OntologyDraftError, ValueError) as e:
            print(f"ontology draft: {e}", file=sys.stderr)
            return 1
    finally:
        close = getattr(llm, "close", None)
        if close is not None:
            close()

    if to_stdout:
        print(result.yaml_text, end="")
    else:
        path = out or _default_draft_path(settings)
        try:
            written = write_draft(result, path, force=force)
        except OntologyDraftError as e:
            print(f"ontology draft: {e}", file=sys.stderr)
            return 1
        types = len(result.data.get("types", {}))
        relations = len(result.data.get("relations", {}))
        mappings = len(result.data.get("mappings", []))
        print(
            f"ontology draft: {types} types, {relations} relations, {mappings} mappings "
            f"from {result.tables} table(s) in {', '.join(result.sources)}"
        )
        if result.llm_model is not None:
            print(f"LLM review: {result.llm_model}")
        print(f"wrote {written} (validated; not applied)")
        if result.existing is not None:
            diff = diff_with_existing(result.existing, result.data)
            if diff:
                print("changes from the configured ontology:")
                for line in diff:
                    print(line)
            else:
                print("draft matches the configured ontology; no changes proposed")
        print("review it, then merge into ontology.yaml or set graph.ontology to it")

    for note in result.notes:
        print(f"  note: {note}", file=sys.stderr)
    return 0


def cmd_ontology_propose(
    settings: Settings,
    out: Path | None,
    *,
    force: bool,
    max_chunks: int | None,
    max_chars: int | None,
    include_all: bool,
) -> int:
    """Ask the local Ollama model for new types/relations from new chunks.

    Writes a validated candidate YAML and never applies it.
    """
    from open_context.core.ontology_propose import (
        OntologyProposalError,
        build_proposal_llm,
        diff_with_existing,
        propose_from_settings,
    )

    try:
        llm = build_proposal_llm(settings)
    except OntologyProposalError as e:
        print(f"ontology propose: {e}", file=sys.stderr)
        return 1
    if llm is None:
        print("ontology propose: llm.provider is off", file=sys.stderr)
        return 1
    try:
        result = propose_from_settings(
            settings,
            llm,
            out=out,
            force=force,
            max_chunks=max_chunks,
            max_chars=max_chars,
            include_all=include_all,
        )
    except (OntologyProposalError, ValueError) as e:
        print(f"ontology propose: {e}", file=sys.stderr)
        return 1
    finally:
        close = getattr(llm, "close", None)
        if close is not None:
            close()

    print(
        f"ontology propose: {len(result.types_added)} type(s), "
        f"{len(result.relations_added)} relation(s) from {result.chunks_sent} chunk(s) "
        f"({result.llm_model})"
    )
    if result.written is not None:
        print(f"wrote {result.written} (validated; not applied)")
        diff = diff_with_existing(result.existing, result.data)
        if diff:
            print("changes from the configured ontology:")
            for line in diff:
                print(line)
        print("review it, then merge into ontology.yaml or set graph.ontology to it")
    else:
        print("no additions proposed; nothing written")
    for note in result.notes:
        print(f"  note: {note}", file=sys.stderr)
    return 0


def cmd_ontology_export(
    settings: Settings, out: Path | None, *, to_stdout: bool, source: Path | None = None
) -> int:
    """Write one ontology as OWL/Turtle (a generated file, not applied).

    ``source`` lets a candidate/draft be exported before it is applied; the
    default is the configured ``graph.ontology``.
    """
    from open_context.core.ontology import OntologyError, load_ontology
    from open_context.core.ontology_owl import to_turtle

    path = source or settings.graph.ontology
    if path is None:
        print("ontology export: no ontology configured (graph.ontology)", file=sys.stderr)
        return 1
    try:
        ontology = load_ontology(path, settings)
    except OntologyError as e:
        print(f"ontology export: {e}", file=sys.stderr)
        return 1
    text = to_turtle(ontology)
    if to_stdout:
        print(text, end="")
        return 0
    target = out or path.with_suffix(".owl")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8", newline="\n")
    print(
        f"ontology export: {len(ontology.types)} types, {len(ontology.relations)} relations "
        f"-> {target}"
    )
    print("import it into TrustGraph Workbench (OWL/Turtle); mappings stay in the YAML")
    return 0


def cmd_ontology_import(
    settings: Settings,
    file: Path,
    out: Path | None,
    *,
    force: bool,
    profile: bool,
    ignore_existing: bool,
    to_stdout: bool,
) -> int:
    """Merge an OWL/Turtle vocabulary into a draft; never apply it."""
    from open_context.core.ontology import Ontology
    from open_context.core.ontology_draft import (
        OntologyDraftError,
        diff_with_existing,
        draft_from_settings,
        render_draft,
        write_draft,
    )
    from open_context.core.ontology_owl import OwlError, from_turtle, merge_into_draft

    try:
        text = file.read_text(encoding="utf-8")
    except OSError as e:
        print(f"ontology import: cannot read {file} ({type(e).__name__})", file=sys.stderr)
        return 1
    try:
        owl = from_turtle(text)
    except OwlError as e:
        print(f"ontology import: {e}", file=sys.stderr)
        return 1
    try:
        result = draft_from_settings(settings, profile=profile, use_existing=not ignore_existing)
        data, notes = merge_into_draft(result.data, owl)
        Ontology.model_validate(data).check_sources(settings)
    except (OntologyDraftError, OwlError, ValueError) as e:
        print(f"ontology import: {e}", file=sys.stderr)
        return 1

    result.data = data
    result.notes.extend(notes)
    result.yaml_text = render_draft(data, origin="oc ontology import (OWL/Turtle)")

    if to_stdout:
        print(result.yaml_text, end="")
    else:
        path = out or _default_draft_path(settings)
        try:
            written = write_draft(result, path, force=force)
        except OntologyDraftError as e:
            print(f"ontology import: {e}", file=sys.stderr)
            return 1
        types = len(result.data.get("types", {}))
        relations = len(result.data.get("relations", {}))
        mappings = len(result.data.get("mappings", []))
        print(
            f"ontology import: {types} types, {relations} relations, {mappings} mappings "
            f"from {result.tables} table(s) in {', '.join(result.sources)}"
        )
        print(f"wrote {written} (validated; not applied)")
        if result.existing is not None:
            diff = diff_with_existing(result.existing, result.data)
            if diff:
                print("changes from the configured ontology:")
                for line in diff:
                    print(line)
            else:
                print("import matches the configured ontology; no changes proposed")
        print("review it, then merge into ontology.yaml or set graph.ontology to it")

    for note in result.notes:
        print(f"  note: {note}", file=sys.stderr)
    return 0


def _default_draft_path(settings: Settings) -> Path:
    if settings.graph.ontology is not None:
        return settings.graph.ontology.with_name("ontology.draft.yaml")
    return Path("config/ontology.draft.yaml")


def cmd_watch(config: Path | None, interval: float, once: bool) -> int:
    """Re-ingest sources (and rebuild the graph) whenever they change."""
    from open_context.core.ingest.watch import SourceWatcher, log_poll

    watcher = SourceWatcher(lambda: load_settings(config), settle=not once)
    if once:
        result = watcher.poll()
        log_poll(result)
        rc = _print_ingest(result.ingested)
        if result.graph is not None:
            _print_graph(result.graph)
        if result.graph_error:
            print(f"graph: {result.graph_error}", file=sys.stderr)
            rc = 1
        if result.proposal is not None:
            p = result.proposal
            if p.written is not None:
                print(
                    f"ontology proposal: {len(p.types_added)} type(s), "
                    f"{len(p.relations_added)} relation(s) from {p.chunks_sent} chunk(s) "
                    f"-> {p.written} (not applied)"
                )
            else:
                print(f"ontology proposal: no additions from {p.chunks_sent} chunk(s)")
        if result.proposal_error:
            print(f"ontology proposal: {result.proposal_error}", file=sys.stderr)
            rc = 1
        if not result.ingested and result.graph is None and not result.graph_error:
            print("no changes")
        return rc
    print(f"watching sources every {interval:g}s (Ctrl+C to stop)", flush=True)
    with contextlib.suppress(KeyboardInterrupt):
        watcher.run(interval)
    return 0


def cmd_search(settings: Settings, user: str, query: str, k: int) -> int:
    """Run a search as a demo user and print hits with citation and freshness."""
    identity = IdentityDirectory.from_yaml(settings.identity.directory).resolve(user)
    with Database(settings.database.url, max_size=2) as db:
        retriever = HybridRetriever(db, build_embedder(settings.embedding), settings.retrieval)
        results = retriever.search(query, PrincipalOverlapPolicy().principals_for(identity), k)
    hidden = (
        f", {results.hidden_count} hidden by access rules"
        if results.hidden_count is not None
        else ""
    )
    print(f"{identity.display_name}: {len(results.hits)} hit(s) for {query!r}{hidden}")
    for i, h in enumerate(results.hits, 1):
        f = h.freshness
        stale = "  [STALE]" if f.is_stale else ""
        snippet = " ".join(h.text.split())[:110]
        print(
            f"{i:>2}. {h.citation.label}  (score {h.score:.4f}, "
            f"vec#{h.vector_rank} kw#{h.keyword_rank})"
        )
        print(f"    modified {f.source_modified_at:%Y-%m-%d} ({f.age_days}d){stale}")
        print(f"    {snippet}")
    return 0


def cmd_eval(
    settings: Settings,
    golden_path: Path,
    k: int | None,
    json_out: Path | None,
    min_hit_rate: float | None,
) -> int:
    """Run the golden set through the core service and print the report table.

    Exit 1 on any permission violation, any errored case, or a hit rate below
    ``min_hit_rate``.
    """
    import json

    from open_context.core.service import ContextService
    from open_context.eval.golden import GoldenSet
    from open_context.eval.report import format_report
    from open_context.eval.runner import Evaluator, pg_acl_lookup

    golden = GoldenSet.load(golden_path)
    if k is not None:
        golden.defaults.k = k
    directory = IdentityDirectory.from_yaml(settings.identity.directory)
    policy = PrincipalOverlapPolicy()
    service = ContextService.from_settings(settings)
    try:
        with Database(settings.database.url, max_size=2) as db:
            evaluator = Evaluator(
                service,
                lambda user: policy.principals_for(directory.resolve(user)),
                pg_acl_lookup(db),
            )
            report = evaluator.run(golden)
    finally:
        service.close()
    print(format_report(report, golden.defaults.k))
    if json_out is not None:
        json_out.write_text(json.dumps(report.as_dict(), indent=2), encoding="utf-8")
        print(f"\nJSON report written to {json_out}")
    hit, n = report.hits
    rc = 0
    if report.violations or report.errors:
        rc = 1
    if min_hit_rate is not None and n and hit / n < min_hit_rate:
        print(f"hit rate {hit / n:.3f} is below --min-hit-rate {min_hit_rate}", file=sys.stderr)
        rc = 1
    print("\nRESULT:", "PASS" if rc == 0 else "FAIL")
    return rc


def cmd_api(host: str, port: int) -> int:
    """Run the API with uvicorn (config from OC_CONFIG / --config)."""
    import uvicorn

    from open_context.api.app import create_app

    uvicorn.run(create_app(_SETTINGS), host=host, port=port, log_level="info")
    return 0


_SETTINGS: Settings | None = None


def cmd_mcp(transport: str, api_url: str, host: str, port: int) -> int:
    """Run the MCP server (a thin client of the API at ``api_url``)."""
    from open_context.mcp_server.server import run

    run(api_url, "stdio" if transport == "stdio" else "streamable-http", host, port)
    return 0


def main(argv: list[str] | None = None) -> int:
    """Entry point for the ``oc`` script."""
    ap = argparse.ArgumentParser(prog="oc", description="Open Context CLI")
    ap.add_argument("--config", type=Path, default=None, help="YAML config (default: OC_CONFIG)")
    ap.add_argument("-v", "--verbose", action="store_true")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("init-db", help="create or migrate the store schema")
    p_ing = sub.add_parser("ingest", help="ingest configured sources")
    p_ing.add_argument("--source", default=None, help="only this source id")
    p_g = sub.add_parser("graph", help="knowledge graph commands")
    p_g.add_argument(
        "graph_cmd",
        choices=["build", "extract"],
        help="build: rebuild from the index; extract: find entities in documents "
        "with the local LLM, then rebuild",
    )
    p_g.add_argument(
        "--limit", type=int, default=None, help="extract: documents to read (default: config)"
    )
    p_o = sub.add_parser("ontology", help="ontology commands")
    p_o.add_argument(
        "ontology_cmd",
        choices=["draft", "propose", "export", "import"],
        help="draft: propose from the source schema; propose: new types from new "
        "documents with local Ollama; export: write OWL/Turtle; import: merge an "
        "OWL/Turtle file into a draft",
    )
    p_o.add_argument(
        "file",
        nargs="?",
        type=Path,
        default=None,
        help="OWL/Turtle file to import",
    )
    p_o.add_argument(
        "--format",
        choices=["owl"],
        default=None,
        help="export format (owl: OWL/Turtle)",
    )
    p_o.add_argument(
        "--from",
        dest="from_",
        type=Path,
        metavar="FILE",
        default=None,
        help="export this ontology YAML instead of graph.ontology (e.g. a draft)",
    )
    p_o.add_argument(
        "--out",
        type=Path,
        default=None,
        help="write here (export default: *.owl; draft/import default: "
        "ontology.draft.yaml next to graph.ontology)",
    )
    p_o.add_argument("--force", action="store_true", help="overwrite an existing draft")
    p_o.add_argument(
        "--no-profile",
        action="store_true",
        help="skip value sampling (no enum inference from data; faster on large tables)",
    )
    p_o.add_argument(
        "--ignore-existing",
        action="store_true",
        help="do not reuse names, labels and relations from graph.ontology",
    )
    p_o.add_argument(
        "--stdout", action="store_true", help="print the result instead of writing a file"
    )
    p_o.add_argument(
        "--llm",
        action="store_true",
        help="let the configured LLM (local Ollama by default) rename and describe "
        "existing entries; it cannot add tables, columns, types or relations",
    )
    p_o.add_argument(
        "--max-chunks",
        type=int,
        default=None,
        help="propose: at most this many new chunks per run (config default 40)",
    )
    p_o.add_argument(
        "--max-chars",
        type=int,
        default=None,
        help="propose: at most this many characters of new text per run (default 20000)",
    )
    p_o.add_argument(
        "--all",
        action="store_true",
        help="propose: read all chunks, ignoring what was already proposed",
    )
    p_w = sub.add_parser("watch", help="re-ingest sources when they change")
    p_w.add_argument("--interval", type=float, default=30.0, help="seconds between checks")
    p_w.add_argument("--once", action="store_true", help="check once, ingest changes, exit")
    p_s = sub.add_parser("search", help="search as a demo user")
    p_s.add_argument("--as", dest="user", required=True, help="demo user id")
    p_s.add_argument("-k", type=int, default=5)
    p_s.add_argument("query")
    p_ev = sub.add_parser("eval", help="run the golden evaluation and print a table")
    p_ev.add_argument("--golden", type=Path, default=Path("eval/golden.yaml"))
    p_ev.add_argument("-k", type=int, default=None, help="results per question (default: file)")
    p_ev.add_argument("--json", dest="json_out", type=Path, default=None, help="also write JSON")
    p_ev.add_argument("--min-hit-rate", type=float, default=None, help="fail below this hit@k")
    p_api = sub.add_parser("api", help="run the FastAPI service")
    p_api.add_argument("--host", default="127.0.0.1")
    p_api.add_argument("--port", type=int, default=8000)
    p_mcp = sub.add_parser("mcp", help="run the MCP server")
    p_mcp.add_argument("--transport", choices=["stdio", "streamable-http"], default="stdio")
    p_mcp.add_argument("--api-url", default=os.environ.get("OC_API_URL", "http://127.0.0.1:8000"))
    p_mcp.add_argument("--host", default="127.0.0.1")
    p_mcp.add_argument("--port", type=int, default=8001)
    p_ui = sub.add_parser("ui", help="run the Gradio UI")
    p_ui.add_argument("--api-url", default=os.environ.get("OC_API_URL", "http://127.0.0.1:8000"))
    p_ui.add_argument("--host", default="127.0.0.1")
    p_ui.add_argument("--port", type=int, default=7860)
    args = ap.parse_args(argv)
    if args.cmd == "mcp":  # needs no database settings: it only talks to the API
        logging.basicConfig(level=logging.WARNING, stream=sys.stderr)
        return cmd_mcp(args.transport, args.api_url, args.host, args.port)
    if args.cmd == "ui":  # reads everything through the API; needs no settings
        from open_context.ui.app import run as run_ui

        run_ui(args.api_url, args.host, args.port)
        return 0

    logging.basicConfig(
        level=logging.INFO if args.verbose else logging.WARNING,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    settings = load_settings(args.config)
    global _SETTINGS
    _SETTINGS = settings
    if args.cmd == "init-db":
        return cmd_init_db(settings)
    if args.cmd == "search":
        return cmd_search(settings, args.user, args.query, args.k)
    if args.cmd == "api":
        return cmd_api(args.host, args.port)
    if args.cmd == "graph":
        if args.graph_cmd == "extract":
            return cmd_graph_extract(settings, args.limit)
        return cmd_graph_build(settings)
    if args.cmd == "ontology":
        if args.ontology_cmd == "export":
            return cmd_ontology_export(settings, args.out, to_stdout=args.stdout, source=args.from_)
        if args.ontology_cmd == "propose":
            return cmd_ontology_propose(
                settings,
                args.out,
                force=args.force,
                max_chunks=args.max_chunks,
                max_chars=args.max_chars,
                include_all=args.all,
            )
        if args.ontology_cmd == "import":
            if args.file is None:
                print("ontology import: pass an OWL/Turtle file", file=sys.stderr)
                return 1
            return cmd_ontology_import(
                settings,
                args.file,
                args.out,
                force=args.force,
                profile=not args.no_profile,
                ignore_existing=args.ignore_existing,
                to_stdout=args.stdout,
            )
        return cmd_ontology_draft(
            settings,
            args.out,
            force=args.force,
            profile=not args.no_profile,
            ignore_existing=args.ignore_existing,
            to_stdout=args.stdout,
            use_llm=args.llm,
        )
    if args.cmd == "watch":
        logging.getLogger("open_context.core.ingest.watch").setLevel(logging.INFO)
        return cmd_watch(args.config, args.interval, args.once)
    if args.cmd == "eval":
        return cmd_eval(settings, args.golden, args.k, args.json_out, args.min_hit_rate)
    return cmd_ingest(settings, args.source)


if __name__ == "__main__":
    sys.exit(main())
