# Eval results (Phase 1, sample data)

Command: `uv run oc eval` (golden set: `eval/golden.yaml`, k = 5), run on 2026-12-06
against the store ingested with `uv run oc ingest`: both sample sources, real
embedding model `BAAI/bge-small-en-v1.5`, Docling for PDF/DOCX.

```
case                              kind        user   rank  answer  stale  hidden  violations  result
--------------------------------  ----------  -----  ----  ------  -----  ------  ----------  ------
leave-days                        retrieval   alice  1     yes     -      0       0           pass
perf-review-cycle                 retrieval   bob    1     yes     -      0       0           pass
office-hours                      retrieval   dave   1     yes     -      2       0           pass
atlas-rollback                    retrieval   alice  3     yes     -      0       0           pass
scan-upload-service               retrieval   alice  1     yes     -      0       0           pass
q3-revenue                        retrieval   carol  1     yes     -      0       0           pass
headcount-2027                    retrieval   carol  1     yes     -      0       0           pass
staff-engineer-band               retrieval   bob    1     yes     -      3       0           pass
sms-mfa                           retrieval   alice  1     yes     -      0       0           pass
winter-shutdown                   retrieval   dave   1     yes     -      4       0           pass
who-is-cfo                        retrieval   dave   1     yes     -      0       0           pass
outage-cause-exec                 retrieval   carol  1     yes     -      1       0           pass
client-dinner-limit               retrieval   alice  1     yes     -      0       0           pass
stolen-laptop                     retrieval   bob    1     yes     -      2       0           pass
canteen-times                     retrieval   dave   1     yes     -      0       0           pass
new-parents                       retrieval   alice  1     yes     -      1       0           pass
large-expense-signoff             retrieval   bob    1     yes     -      3       0           pass
robot-upload-interval             retrieval   alice  4     yes     -      0       0           pass
k2-price                          retrieval   alice  1     yes     -      0       0           pass
brightshelf-account-manager       retrieval   bob    1     yes     -      1       0           pass
northwind-contract-value          retrieval   carol  1     yes     -      0       0           pass
hotel-limit-stale                 staleness   alice  1     yes     yes    0       0           pass
expense-deadline-stale            staleness   bob    1     yes     yes    1       0           pass
contractor-gitlab-stale           staleness   dave   1     yes     yes    3       0           pass
k1-discontinued-stale             staleness   dave   1     yes     yes    0       0           pass
polder-renewal-stale              staleness   carol  1     yes     yes    0       0           pass
postmortem-actions-fresh          staleness   alice  1     yes     yes    0       0           pass
salary-band-as-engineer           permission  alice  -     -       -      2       0           pass
expense-approval-as-contractor    permission  dave   -     -       -      5       0           pass
falcon-valuation-as-hr            permission  bob    -     -       -      4       0           pass
q3-revenue-as-engineer            permission  alice  -     -       -      4       0           pass
outage-cause-as-hr                permission  bob    -     -       -      4       0           pass
investigations-as-cfo             permission  carol  -     -       -      2       0           pass
northwind-contract-as-contractor  permission  dave   -     -       -      5       0           pass
northwind-risk-notes              permission  carol  -     -       -      0       0           pass
unacl-lead-as-engineer            permission  alice  -     -       -      3       0           pass
unassigned-notes                  permission  carol  -     -       -      3       0           pass

Cases passed:                37/37 (100.0%)
Retrieval hit rate (hit@5):  27/27 (100.0%)
Answer found (answer@5):     27/27 (100.0%)
MRR:                         0.948
Staleness flags correct:     6/6 (100.0%)
Permission cases passed:     10/10 (100.0%)
Permission violations:       0   (must be 0)

RESULT: PASS
```

## Reading the numbers

- **Permission violations: 0** across all 37 cases. Each case is checked three
  ways: forbidden documents, canary strings for users not allowed to see them,
  and each hit's stored ACL against the user's principals. A deliberately leaky
  retriever (`tests/eval/test_eval.py::test_eval_catches_an_acl_bug`) produces
  violations of every kind, so a 0 here is meaningful.
- **hit@5 is saturated.** The corpus is small (35 documents), so the expected
  document is almost always in the top 5. Six paraphrased questions were added
  after the first run scored 100%, written before they were run; they also hit.
  The more sensitive signal is **MRR** (0.948): `atlas-rollback` (rank 3) and
  `robot-upload-interval` (rank 4) put the right document below the first place.
- Staleness flags were correct on all 6 staleness cases (5 stale, 1 fresh control).
- The set measures retrieval, not generated answers: Phase 1 has no LLM. "Answer
  found" means the expected fact is in a returned passage of the expected document.
