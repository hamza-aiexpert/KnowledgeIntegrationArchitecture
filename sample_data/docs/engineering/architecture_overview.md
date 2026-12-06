# Architecture Overview

## Robot fleet
Each Kestrel K2 robot runs the on-device service **perch**, which uploads scan
batches every 10 minutes over MQTT.

## Cloud
Scan batches land in the ingestion service **roost**, which writes to a
TimescaleDB cluster. Halcyon Atlas reads from read replicas.

## Ownership
The Fleet team owns perch. The Platform team owns roost and the database.
