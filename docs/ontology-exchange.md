# Ontology exchange: testing it, and using it on new data

`oc ontology export` and `oc ontology import` exchange the ontology as
OWL/Turtle with TrustGraph or Protégé (D53). `oc ontology propose` (D54) goes
the other way on new data: a local model reads newly ingested text and writes a
candidate of its own. The YAML file stays authoritative in both loops: every
command writes a **candidate**, and nothing changes until a person copies it
over `config/ontology.yaml` (or points `graph.ontology` at it) and rebuilds the
graph.

This page is about proving that loop works — first on the sample data, then on
data of your own. It assumes the setup from the README: `.env` filled in,
sample data ingested, `uv` available.

```bash
uv sync --extra trustgraph      # rdflib, needed only for `ontology import`
```

## 1. Test it

### 1.1 The fast check (no database, no network)

```bash
uv run pytest tests/unit/test_ontology_owl.py -q
```

13 tests cover the parts that are easy to get wrong: Turtle string escaping,
datatypes, `required` → `owl:minCardinality`, enums, relation cardinality, the
full round trip, renames via table/column annotations, colliding renames,
unknown domains, classes/relations without a mapping, exporting a draft with
`--from`, and the message when `rdflib` is missing. They use hand-written
ontologies only, so they run anywhere.

### 1.2 Round trip on the current data (no editing)

```bash
uv run --env-file .env oc ontology export
uv run --env-file .env oc ontology import config/ontology.owl --force
```

Expected:

```
ontology export: 4 types, 2 relations -> .../config/ontology.owl
...
ontology import: 4 types, 2 relations, 3 mappings from 3 table(s) in ops-db
wrote .../config/ontology.draft.yaml (validated; not applied)
import matches the configured ontology; no changes proposed
```

and these notes on stderr, which are the normal state of the sample data, not
failures:

```
note: sales.contract_summary: configured key ['contract_id'] is not a unique constraint ...
note: sales.leads: no ACL (visible to nobody); not drafted
note: catalog.products: long-text columns not mapped: ['description']
note: sales.customers: long-text columns not mapped: ['notes']
```

An empty diff means the export carried every fact the draft can infer. Both
generated files are in `.gitignore`; delete them at the end if you like.

### 1.3 A real edit (rename a type and a property)

```bash
sed -e 's/oc:Product/oc:Device/g' \
    -e 's/rdfs:label "Product"/rdfs:label "Device"/' \
    -e 's/oc:list_price_eur/oc:price_eur/g' \
    -e 's/rdfs:label "list_price_eur"/rdfs:label "price_eur"/' \
    config/ontology.owl > config/ontology.renamed.ttl
uv run --env-file .env oc ontology import config/ontology.renamed.ttl --force
```

Expected, in the notes and the diff:

```
note: OWL renamed type Product to Device
note: OWL renamed property Device.list_price_eur to price_eur
...
changes from the configured ontology:
  type Device added
  type Product removed
  mapping ops-db/catalog.products: property price_eur added
  mapping ops-db/catalog.products: property list_price_eur removed
```

The mapping and mentions move with the rename; inspect the draft if you want to
see it (`grep -n Device config/ontology.draft.yaml`). `config/ontology.yaml` is
still untouched. On Windows, use Git Bash/WSL for `sed`, or do the same edit in
Protégé. Save Turtle as UTF-8 **without BOM**.

What the merge can and cannot rename:

| OWL element | Matched by | Can be renamed? |
|---|---|---|
| Class with `oc:table` | the table annotation | yes |
| Class without a table (a relation target only, e.g. `Person`) | exact class name | no — a new name has no table to match, so it is reported and ignored |
| Datatype property | `oc:column`, then name | yes |
| Object property | `oc:table` + `oc:target`, then name | yes |
| Description, datatype, required, enum, cardinality | the matched element | yes (applied) |

OWL datatype properties are global. If two entity types use the same property
name (for example both have `name`), they are exported as one property with two
domains and will be renamed together; keep names distinct if that matters.

### 1.4 Open the file in a viewer

- **Protégé** (offline): `File → Open…` and pick `config/ontology.owl`. Check the
  Classes, Object properties, Data properties and Annotations tabs. This needs
  no TrustGraph installation.
- **TrustGraph Workbench**: see `deploy/trustgraph/README.md`. Import the Turtle
  file, edit, export Turtle. Keep the `oc:` annotations; they are how the file is
  matched back to tables and columns.

### 1.5 Prove the graph and its permissions did not change

This exchange adds a text format; it must not alter the access rule (D48). The
acceptance test is the existing leak suite:

```bash
uv run --env-file .env pytest tests/unit/test_ontology_owl.py tests/permissions tests/api -q
```

and, for the whole project:

```bash
uv run --env-file .env pytest -q
```

Expected: everything passes; only the two Docling tests skip unless
`OC_RUN_ML=1`. Nothing in the request path imports `ontology_owl`, so a failure
here would mean an unrelated change, not the exchange.

## 2. Test it on new data

The graph is built only from **PostgreSQL tables listed in `sources:`**. Adding
folder documents changes search and citations, but not the ontology. To
exercise the exchange on new data, add tables (in an existing database or a new
one).

### 2.1 Add the table to a source

A new database needs a SELECT-only role; put its URL in an environment variable
named by `dsn_env`. Then add the table under the source in
`config/open_context.yaml`:

```yaml
sources:
  - id: crm-db
    kind: postgres
    description: CRM (read-only role)
    dsn_env: OC_CRM_PG_URL        # export this before running oc
    stale_after_days: 180
    tables:
      - name: crm.accounts
        key: [account_id]        # must identify one row
        columns: [account_id, name, industry, region, updated_at]
        title: "Account {name}"
        modified_column: updated_at
        acl: [group:all-staff]   # omit = visible to nobody
```

Rules that matter for the ontology:

- `key` should be a real unique key. A view or an unenforced key still works but
  is reported in the notes.
- Only listed columns are read, and only they can become properties.
- A table with no `acl` is ingested for nobody and **skipped by the draft** —
  the fail-closed rule is preserved.
- Long-text columns (for example `description`) are not mapped by the draft; add
  them by hand if you want them as properties.
- Views work, but they have no foreign keys, so relations come from column names
  or from the current ontology reused as a prior.

### 2.2 Ingest, then draft

```bash
uv run --env-file .env oc ingest --source crm-db
uv run --env-file .env oc ontology draft --out config/ontology.next.yaml
```

Without `--ignore-existing`, names, labels, aliases and relations from the
current ontology are reused and the new tables are added — the usual choice
when extending existing data. Use `--ignore-existing` to see what the schema
alone produces. Add `--llm` for the optional local-Ollama naming/description
review; it still cannot add or remap anything.

The command validates the draft against the source config before writing it, so
a bad key or a column that is not ingested fails here, not at API start-up.

### 2.3 Export the candidate before applying it

`--from` exports any validated ontology YAML, not just the configured one:

```bash
uv run --env-file .env oc ontology export \
  --from config/ontology.next.yaml \
  --out config/ontology.next.owl
```

This is the file to open in Protégé or TrustGraph. The source config must still
contain the tables the candidate maps to, because export checks the candidate
with the same loader as the API.

### 2.4 Edit, import, read the notes

```bash
uv run --env-file .env oc ontology import config/edited.ttl \
  --out config/ontology.reviewed.yaml --force
```

Read every note. The expected ones are the source-shape notes from §1.2. The
ones that matter are about the vocabulary:

- `class X has no table mapping; ignored` — either `X` is a target-only type
  (fine) or you edited a class that has no `oc:table`; add a mapping in YAML if
  it should build entities.
- `property X.y is not mapped to a column; ignored` — the column is not selected
  in the source config, or the property has no `oc:column`.
- `relation R has no mapping ...; ignored` — OWL cannot invent the table and
  target template that build a relation; add the mapping by hand.
- `domain/range ... is unknown; kept` — a referenced class was not exported or
  was renamed oddly; the old value is kept.

Then compare with the current ontology in the printed diff. Import never writes
`config/ontology.yaml`.

### 2.5 Apply and rebuild

Review `config/ontology.reviewed.yaml` by hand, keep a backup, then apply:

```bash
cp config/ontology.yaml config/ontology.prev.yaml
cp config/ontology.reviewed.yaml config/ontology.yaml
uv run --env-file .env oc graph build
```

`oc graph build` rebuilds `graph_entities`, `graph_relations` and
`graph_mentions` from the index without re-parsing documents. It prints counts
and any rows it skipped (a value outside an enum, a missing required property, a
label match with zero or several targets). Aim for `issues=0`; a non-zero count
is a mapping problem to fix, not a reason to keep a broken ontology.

If you prefer not to overwrite the file, set `graph.ontology` to the reviewed
file and restart the API (settings are read at start-up). With `oc watch`
running, a change to the ontology file also triggers a graph rebuild (D50).

### 2.6 Verify as different users

This is the part that proves the new data did not leak:

```bash
curl -s http://127.0.0.1:8000/v1/graph/schema -H "X-OC-User: carol"
curl -s http://127.0.0.1:8000/v1/graph/schema -H "X-OC-User: dave"
```

For a type built only from a finance-only table, it must appear for Carol and
**not** for Dave. Search for an entity of the new type (`POST
/v1/entities/search`), open it (`GET /v1/entities/{id}`), and check that:

- every entity lists the documents it came from;
- a relation appears only when both entities are visible;
- a mention appears only with the passage that contains it;
- a user who can read none of the source rows gets the same "not found" as for a
  missing id.

The UI's **Knowledge graph** tab reads the same per-caller schema. If you added
golden cases for the new data, `oc eval` runs them with the same violation
checks.

### 2.7 Roll back

The graph is derived data, so rollback is safe:

```bash
cp config/ontology.prev.yaml config/ontology.yaml
uv run --env-file .env oc graph build
```

Rolling the ontology back does not touch documents, chunks, ACLs or embeddings.
Remove `config/ontology.next.owl`, `config/ontology.reviewed.yaml` and the
renamed test file when you are done; they are not meant to be committed.

### 2.8 Propose additions from new documents

TrustGraph consumes an ontology; it does not invent one from text. To draft
candidate types and relations from newly ingested documents, run a local
model yourself:

```bash
uv run --env-file .env oc ontology propose
```

You can also press **Propose ontology from new data** in the Gradio UI's
**Knowledge graph** tab (D55). It runs the same pass in the `oc ui` process and
shows the counts, new names, candidate path and notes. The tab also draws the
ontology you may see, which is a quick way to check the candidate after you
merge it.

The command reads only chunks that are new since the last proposal, using a
`content_hash` state table (`ontology_proposal_state`), and sends that text to
the configured local Ollama model (loopback host only; it refuses `openai`
and remote endpoints). It returns strict JSON, which is merged into the
current ontology and validated before anything is written. The result lands
in `config/ontology.proposed.yaml` (git-ignored) with a diff of new types and
relations.

Important boundaries:

- Nothing is applied. The proposal is a candidate; review it and merge by
  hand into `config/ontology.yaml`, then `oc graph build`.
- New types have no `mappings`, so they add vocabulary only and create no
  entities until you add mapping rules. Existing mappings and `mentions` are
  never edited.
- Re-running is cheap: chunks already proposed are skipped. Pass
  `oc ontology propose --all` to reconsider the whole corpus.
- Limits are fixed in code (at most 8 types, 4 properties, 8 relations per
  pass; description trimmed to 240 characters) and any relation whose
  `domain` or `range` does not resolve to a known type is dropped.

To feed the candidate into TrustGraph or protégé, export it directly:

```bash
uv run --env-file .env oc ontology export --from config/ontology.proposed.yaml
```

With `graph.proposal.enabled: true`, `oc watch` also writes a proposal after
any successful re-ingest, under the same never-apply rule. The candidate is
plain YAML, so the normal review, import and rollback steps above still
apply.

## 3. What a passing run looks like

| Check | Pass condition |
|---|---|
| Unit tests | `tests/unit/test_ontology_owl.py` all pass |
| Round trip | import prints "matches the configured ontology; no changes proposed" |
| Edit | only the intended names/descriptions change; mappings and mentions follow renames |
| Loader | import and export exit 0; no `OntologyError` |
| Propose | `oc ontology propose` writes `ontology.proposed.yaml`; the diff lists the new types/relations; `ontology.yaml` is unchanged |
| Graph build | counts look right; `issues=0` or every issue explained |
| Permissions | graph leak suite passes; a restricted type is absent from the other user's schema |
| Application | `ontology.yaml` changes only after review; a backup exists |

## 4. Troubleshooting

| Symptom | Cause and fix |
|---|---|
| `reading OWL/Turtle needs rdflib` | Install the extra: `uv sync --extra trustgraph` |
| `ontology propose reads document text; set llm.provider: ollama ...` | Proposals only run on a local model; `llm.provider` is `off` or `openai` |
| `ontology propose needs Ollama on this machine ...` | `llm.ollama_url` is not loopback; point it at `http://127.0.0.1:11434` |
| `LLM reply was not JSON; no draft written` | The model ignored the JSON instruction; re-run, or switch to a model that follows it (`qwen2.5:7b` works) |
| Proposal takes minutes, or `the LLM server ... did not answer within 180 s` | Proposal calls use at least a 600 s timeout; the first run loads the model and CPU inference is slow. Check `ollama ps`, start Ollama, or lower `graph.proposal.max_chars`. In the UI, start it with `uv run --env-file .env oc ui`; a missing database URL or LLM error is now shown instead of failing silently |
| `cannot parse the OWL/Turtle file (BadSyntax)` | Wrong encoding. Save UTF-8 without BOM. In Windows PowerShell 5.1, `Set-Content -Encoding utf8` writes a BOM; use Protégé's Save, or `[System.IO.File]::WriteAllText($path, $text, (New-Object System.Text.UTF8Encoding($false)))` |
| `class X has no table mapping; ignored` | `X` is target-only (expected) or was renamed without a table; add the mapping in YAML |
| `property X.y is not mapped to a column; ignored` | Add the column to the source config and re-ingest, or map the property in YAML |
| `relation R has no mapping ...; ignored` | Relations are built by table mappings, not by OWL; add one in YAML |
| Import succeeded but the graph is unchanged | Import never applies. Copy the candidate to `ontology.yaml` (or point `graph.ontology` at it) and run `oc graph build` |
| `no ontology configured (graph.ontology)` | Set `graph.ontology` or pass `--from FILE` to export |
| `--from` says `cannot read ontology ...: ScannerError` | `--from` expects the ontology **YAML**, not the exported `.owl` file; export takes YAML, import takes Turtle |
| Two types share a property name | OWL merges them into one property; rename one in YAML before exporting if they must differ |

## 5. What this does not test

- TrustGraph's own ingestion, extraction, GraphRAG or SPARQL. They are not part
  of this stack and are not wired to Open Context (`deploy/trustgraph/`).
- The semantic quality of names and descriptions; a person still reviews them.
- Scale. The sample is small; `oc graph build` is a full rebuild, and the draft
  samples low-cardinality columns.
- OWL inference or SHACL validation. The YAML loader is the only validator.
- Live quality of `oc ontology propose`. Unit tests cover parsing, merging and
  the local-only guard with a fake model; whether a given Ollama model names
  things well is judged by the reviewer.
