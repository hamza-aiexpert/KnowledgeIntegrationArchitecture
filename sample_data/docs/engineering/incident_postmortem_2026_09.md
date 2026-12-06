# Postmortem: Atlas outage on 14 September 2026

## Summary
Halcyon Atlas was unavailable for 47 minutes because a database migration locked
the scans table. Customer-visible impact: stock reports were delayed.

## Root cause
A migration added an index without CONCURRENTLY. Internal tracking code:
OC-CANARY-POSTMORTEM-ENG.

## Actions
- Require CONCURRENTLY for all index migrations (owner: Platform team).
- Add a migration linter to CI.
