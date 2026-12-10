# Demo: new data updates the ontology and the graph

`designers/` is a folder of new data that is **not** ingested: it lives outside
`sample_data/docs/`, so the watcher does not see it. During a recording you copy
it into `sample_data/docs/` and show what Open Context does with it on its own:

1. the files become searchable within about a minute, with their access rules;
2. the local model proposes new types (for example `Designer`, `Project`) and
   the watcher adds them to `config/ontology.yaml` (D60);
3. the local model finds the designers and projects in the files and they
   appear in the **Knowledge graph** tab (D61), each visible only to people
   who may read the file it came from.

| File | Who may read it |
|---|---|
| `design_team.md` | all staff (Alice, Bob, Carol) |
| `design_projects_2027.md` | all staff |
| `design_budget_2027.md` | finance and executives only (Carol) |

Dave (contractor) can read none of them.

## Before recording

1. Put the ontology back to the committed version, so the new types are clearly
   new (the watcher's earlier additions are kept in `config/ontology_backups/`):

   ```powershell
   git checkout -- config/ontology.yaml
   ```

2. Already done on this machine: `graph.extraction.enabled: true` in
   `config/open_context.yaml`, and the **Settings** tab set to OpenAI
   `gpt-4.1-mini` with document text allowed (`config/runtime_settings.yaml`).
   With local Ollama instead, everything below takes about 10 times longer.
3. Restart the launcher (or `oc watch`, the API and the UI) so the new code
   and settings are used. The watcher then reads every existing document once
   (a few seconds each with OpenAI); wait until `logs\watch.log` shows
   `entities from documents: … 0 still due`, so it is idle when you start.
4. Wait until `logs\watch.log` is quiet and the UI's debug banner says *Up to
   date*. Make sure `sample_data/docs/designers/` does **not** exist.
5. Open the UI (http://127.0.0.1:7860) and, in the **Knowledge graph** tab,
   click **Show ontology graph** once as Carol: Product, Customer, Person,
   Contract and no Designer.

## During recording

1. Copy the folder in (Explorer, or):

   ```powershell
   Copy-Item -Recurse sample_data\demo\designers sample_data\docs\designers
   ```

2. Watch the debug banner: *Updating the knowledge base*, then
   *Finding entities in documents* and *Asking the model for ontology
   additions*, and back to *Up to date*.
3. **Search** as Alice: `who leads the fleet app redesign` finds
   `design_projects_2027.md`. As Alice, `design team budget training` finds
   nothing from the budget; as Carol it finds `design_budget_2027.md`.
4. Show `config/ontology.yaml` (or `logs\watch.log`: `ontology updated: …`):
   the new types and relations were added.
5. **Knowledge graph** tab, as Alice: **Show ontology graph** now has the new
   types; **Find** `Ayesha` shows Ayesha Khan with her level and specialty, the
   file she came from, and her projects. As Dave, `Ayesha` finds nothing.

## What to expect (dry runs, 2026-12-10)

With OpenAI `gpt-4.1-mini` (the current setting): the watcher notices the copy
within its 30 s check and needs two more checks.

| After copying | What happened |
|---|---|
| ~30–60 s | the three files are searchable (budget only for Carol); `ontology updated`: types `Designer`, `DesignProject`; relations `leads_project`, `works_on_project`, `pilot_customer_for` |
| ~1–1.5 min | Knowledge graph: Ayesha Khan, Bilal Ahmed, Sara Malik, Daniel Osei and their projects; a project linked to the existing customer *Brightshelf Retail*. Alice and Carol see them, Dave sees nothing |

With local Ollama `qwen2.5:7b` the same took about 4 minutes (ontology) and
7 minutes (graph).

The model chooses different names on different runs: one run proposed
`DesignProject` and `Casing` and put the designers under the existing `Person`
type. So say "for example" when you name the new types, and record the part
from copying the folder to the graph in one take or cut the waiting. A
description can also show up as a project name, and a project may appear twice
(by its name and by a description).
Some links can be missing (not every designer gets a project), which is the
honest state of a prototype.

## After recording

Delete `sample_data/docs/designers/` (the watcher removes its documents and
entities), and, if you want the old ontology back, copy the newest file from
`config/ontology_backups/` or run `git checkout -- config/ontology.yaml`.
