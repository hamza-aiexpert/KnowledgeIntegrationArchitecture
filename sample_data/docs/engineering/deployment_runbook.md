# Deployment Runbook: Halcyon Atlas

## Release train
Atlas is deployed to production every Tuesday and Thursday at 10:00 CET.
No deploys on Fridays or during the winter shutdown.

## Steps
1. Merge to the `release` branch; CI builds the container image.
2. Deploy to staging with `atlasctl deploy --env staging`.
3. Run the smoke suite: `atlasctl smoke --env staging`.
4. Promote with `atlasctl promote --to production`.

## Rollback
Run `atlasctl rollback --to previous`. Rollback must complete within 15 minutes;
page the on-call engineer through PagerDuty if it does not.
