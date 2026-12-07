# TrustGraph (optional, not part of the Open Context stack)

TrustGraph is used here for one thing only: **editing and checking the ontology
file**. Open Context still creates the ontology (`oc ontology draft [--llm]`),
owns the YAML and builds the graph in PostgreSQL. Nothing in the request path
depends on TrustGraph, and this folder is not wired into `docker-compose.yml`.

```
oc ontology export            -> config/ontology.owl
TrustGraph Workbench          edit classes / properties / relations / comments
oc ontology import edited.ttl -> candidate draft (reviewed, then applied by hand)
```

`oc ontology import` needs the optional dependency:
`uv sync --extra trustgraph` (rdflib). Export needs nothing extra.
[Protégé](https://protege.stanford.edu) can open the same `.owl` file offline if
you only want the graphical view.

## Generating the TrustGraph stack

The supported way is TrustGraph's own generator, so the images and services
match the version you run. From this folder:

```bash
npx @trustgraph/config
```

Answer its prompts, generate into `deploy/trustgraph/`, then review the
generated `docker-compose.yaml` before starting it. Expect a message bus
(Pulsar or RabbitMQ), Cassandra, Qdrant and S3-compatible storage (MinIO) in
addition to the API and Workbench processes: several containers, several GB of
images and a few GB of RAM.

Start and stop it separately from Open Context:

```bash
docker compose -f deploy/trustgraph/docker-compose.yaml up -d
docker compose -f deploy/trustgraph/docker-compose.yaml down
```

Pin the generated image tags (replace `latest` if the generator emitted it) so
the stack does not change under you. The generated files are not committed here:
the tool owns them, and the version you generate depends on the version you run.

## Wiring Ollama

Point TrustGraph's LLM provider at the host's Ollama, not at a container:

- URL: `http://host.docker.internal:11434` (Docker Desktop on Windows/macOS).
  On Linux, add `extra_hosts: ["host.docker.internal:host-gateway"]` to the
  service, or use the host gateway address.
- Model: `qwen2.5:7b`, the same model this project uses.
- Ollama must accept connections from outside `127.0.0.1` for a container to
  reach it: set `OLLAMA_HOST=0.0.0.0` before starting `ollama serve`, and keep
  the Docker network local.

If the generated stack exposes its own Ollama service instead, either use that
one or replace its URL with the host URL above; do not run two models
simultaneously on a small machine.

## Import and export

First iteration is manual, through the Workbench UI:

1. `uv run --env-file .env oc ontology export` → `config/ontology.owl`. For a
   candidate draft that is not applied yet, use
   `oc ontology export --from config/ontology.next.yaml`.
2. In Workbench, import that Turtle file as the ontology/schema.
3. Edit labels, comments, domains/ranges and cardinality. Keep the `oc:`
   annotations (`oc:table`, `oc:key`, `oc:labelTemplate`, `oc:alias`,
   `oc:column`, `oc:allowedValues`, `oc:target`): they are how an imported file
   is matched back to the database mappings. Workbench may not display them,
   but they must survive the export.
4. Export Turtle from Workbench and run
   `uv run --env-file .env oc ontology import <file>`.
5. Read the printed notes and diff. A class with no matching table, a property
   with no mapped column, or a relation with no mapping is **ignored**, not
   invented. Apply the draft by hand only after review.

Do not point `graph.ontology` at a file produced by TrustGraph directly: the
draft path is what validates it against the source config and reports what it
could not map.

The full test loop (unit tests, unchanged round trip, a real rename, permission
checks) and a walkthrough for new tables are in
[`docs/ontology-exchange.md`](../../docs/ontology-exchange.md).

## What this does not do

- No TrustGraph ingestion, extraction, GraphRAG or SPARQL over Open Context
  data. That would be a second store, and the access rule (D48: an item is
  visible only if the caller may read **every** source document) would have to
  be re-implemented and re-tested there.
- No automated import over the TrustGraph API/WebSocket in this iteration;
  endpoint names differ between versions, so that waits for a spike.
- No OWL inference inside Open Context. The YAML remains the schema; OWL is an
  interchange format (D53).
