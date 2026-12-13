# TrustGraph (optional, not part of the Open Context stack)

TrustGraph is used here for two things, both optional:

1. **Editing and checking the ontology file** (D53, below). Open Context still
   creates the ontology (`oc ontology draft [--llm]`), owns the YAML and builds
   the graph in PostgreSQL.
2. **Finding entities in documents** (D63, prototype, last section): a local
   TrustGraph with Cassandra does the extraction step instead of our own prompt.

Nothing in the request path depends on TrustGraph, and this folder is not wired
into `docker-compose.yml`.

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
[`docs/guides/ontology-exchange.md`](../../docs/guides/ontology-exchange.md).

## What this does not do

- No TrustGraph GraphRAG or SPARQL over Open Context data, and no caller ever
  queries TrustGraph. The extraction engine (D63) only returns triples, which go
  through Open Context's checks into `graph_extractions`; the access rule (D48:
  an item is visible only if the caller may read **every** source document) stays
  in Open Context.
- No automated import over the TrustGraph API/WebSocket in this iteration;
  endpoint names differ between versions, so that waits for a spike.
- No OWL inference inside Open Context. The YAML remains the schema; OWL is an
  interchange format (D53).

## Extraction engine (D63, prototype)

Open Context can let a local [TrustGraph](https://trustgraph.ai) find entities in
documents instead of its own prompt (`graph.extraction.engine: trustgraph`).
TrustGraph uses its ontology flow with our ontology; what it finds comes back into
`graph_extractions` and goes through the same checks and ACLs as D61. Nobody queries
TrustGraph directly.

This folder holds what is needed to run it:

| File | What it is |
|---|---|
| `config.json` | Components for TrustGraph's configurator: Pulsar, Cassandra (graph store), Qdrant (vectors), Garage (object store), recursive chunker, FastEmbed, OpenAI |
| `prepare.py` | Turns the generated bundle into the slim, local-only setup in `run/` |
| `run.ps1` | Start, stop or purge it; prints the gateway token |
| `run/` | The generated deployment (gitignored: it holds random secrets) |

### What `prepare.py` changes in TrustGraph's generated bundle

- Drops the Docling PDF decoder (1.35 GB) and the DuckDuckGo MCP server. Open Context
  sends plain text, and nothing should search the web.
- Publishes only the API gateway (8088) and Workbench UI (8888), on 127.0.0.1 only.
- Removes the UI's proxies to trustgraph.ai demo services.
- Replaces the template's fixed Garage keys with random ones, and writes a random
  `IAM_BOOTSTRAP_TOKEN` to `run/.env`. The OpenAI key is never written; `run.ps1`
  passes it from `OPENAI_API_KEY`.

Images (TrustGraph 2.11.9, latest stable in December 2026), about 1.15 GB to download
and 4.4 GB on disk: `trustgraph/trustgraph-flow:2.11.9`, `trustgraph/trustgraph-ui:2.4.0`,
`apachepulsar/pulsar:4.2.1`, `cassandra:5.0.8`, `qdrant/qdrant:v1.18.0`,
`dxflrs/garage:v2.3.0`, `alpine:3.23.2`.

### Generate `run/` (once)

TrustGraph's configurator (`trustgraph-templates` on GitHub) needs `gojsonnet`, which
has no Windows wheel. On Windows, install `jsonnet` (same API) and a one-line shim,
and convert the templates to LF line endings (git checks them out as CRLF, which
breaks jsonnet text blocks):

```powershell
git clone --depth 1 https://github.com/trustgraph-ai/trustgraph-templates.git
uv venv tgvenv
uv pip install -p tgvenv\Scripts\python.exe jsonnet==0.22.0 packaging pyyaml tabulate
uv pip install -p tgvenv\Scripts\python.exe --no-deps .\trustgraph-templates
Set-Content tgvenv\Lib\site-packages\_gojsonnet.py "from _jsonnet import *"
# convert tgvenv\Lib\site-packages\trustgraph_configurator\** to LF, then:
tgvenv\Scripts\tg-build-deployment.exe --template 2.11 --latest-stable --input deploy\trustgraph\config.json --platform docker-compose -o deploy.zip
Expand-Archive deploy.zip generated
uv run python deploy\trustgraph\prepare.py generated deploy\trustgraph\run
```

### Use it

```powershell
powershell -File deploy\trustgraph\run.ps1 up
```

Then set the token for Open Context (it is TrustGraph's admin API key, so treat it
like a password) and switch the engine in `config/open_context.yaml`:

```powershell
$env:OC_TRUSTGRAPH_TOKEN = powershell -File deploy\trustgraph\run.ps1 token
```

```yaml
graph:
  extraction:
    enabled: true
    engine: trustgraph      # llm: our own prompt (D61)
```

`oc graph extract` (or the watcher) now sends due documents to TrustGraph, one
collection per distinct ACL (`oc-acl-<hash>`), waits for the result, and rebuilds the
graph. The Workbench at http://127.0.0.1:8888 shows what TrustGraph stored.

### Limits of the prototype

- **A second copy.** TrustGraph keeps the text and triples of every document it was
  sent, in Cassandra, Qdrant and Garage. A deleted or changed document is not removed
  there; `run.ps1 purge` deletes everything. Treat that store like the database.
- **Its own access control is coarse.** Collections keep ACL groups apart, but the
  token above can read every collection. That is why only Open Context talks to it.
- **Text goes to OpenAI** (TrustGraph's LLM), like D61 with OpenAI.
- **Slower.** Each document goes through TrustGraph's pipeline (chunking, embedding,
  ontology selection, extraction); expect tens of seconds per document.
