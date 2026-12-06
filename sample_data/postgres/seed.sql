-- Halcyon Robotics operations database (sample data for the Postgres connector).
-- Idempotent: drops and recreates the sample schemas. Timestamps are relative to
-- now() so freshness and staleness stay the same whenever the seed is applied.
-- Canary strings (OC-CANARY-*) let the permission tests detect leaks.

DROP SCHEMA IF EXISTS catalog CASCADE;
DROP SCHEMA IF EXISTS sales CASCADE;
CREATE SCHEMA catalog;
CREATE SCHEMA sales;

CREATE TABLE catalog.products (
    sku            text PRIMARY KEY,
    name           text NOT NULL,
    category       text NOT NULL,
    description    text,
    list_price_eur numeric(10, 2),
    status         text NOT NULL,
    updated_at     timestamptz NOT NULL
);
COMMENT ON TABLE catalog.products IS 'Product catalog: robots, accessories and software subscriptions.';
COMMENT ON COLUMN catalog.products.list_price_eur IS 'List price in euros, before discounts.';
COMMENT ON COLUMN catalog.products.status IS 'active, discontinued or preview.';

INSERT INTO catalog.products VALUES
 ('KES-K2', 'Kestrel K2', 'robot',
  'Autonomous inventory robot that scans shelf barcodes at night and reports stock gaps by 6 a.m. Battery life 9 hours; charges on the Kestrel dock.',
  18500.00, 'active', now() - interval '30 days'),
 ('KES-K1', 'Kestrel K1', 'robot',
  'First-generation inventory robot. Replaced by the Kestrel K2; spare parts available until end of 2027.',
  14900.00, 'discontinued', now() - interval '800 days'),
 ('KES-DOCK', 'Kestrel charging dock', 'accessory',
  'Wall-mounted charging dock for Kestrel K2. Full charge in 2.5 hours.',
  1200.00, 'active', now() - interval '45 days'),
 ('KES-BATT', 'Kestrel spare battery pack', 'accessory',
  'Hot-swappable battery pack for Kestrel K1 and K2.',
  640.00, 'active', now() - interval '400 days'),
 ('ATL-CLOUD', 'Halcyon Atlas subscription', 'software',
  'Cloud dashboard for stock-gap reports, robot fleet health and shelf heatmaps. Billed per robot per month.',
  79.00, 'active', now() - interval '10 days');

CREATE TABLE sales.customers (
    id                  integer PRIMARY KEY,
    name                text NOT NULL,
    industry            text,
    region              text,
    tier                text,
    account_manager     text,
    notes               text,
    internal_risk_notes text,   -- deliberately NOT ingested (column selection)
    updated_at          timestamptz NOT NULL
);
COMMENT ON TABLE sales.customers IS 'Customer accounts.';
COMMENT ON COLUMN sales.customers.tier IS 'Support tier: standard, gold or platinum.';

INSERT INTO sales.customers VALUES
 (1, 'Northwind Logistics', 'third-party logistics', 'Benelux', 'platinum', 'Priya Nair',
  'Runs 42 Kestrel K2 robots across three warehouses near Antwerp. Quarterly business review in March.',
  'OC-CANARY-EXCLUDED-COLUMN late payments in 2025; credit hold under review.',
  now() - interval '20 days'),
 (2, 'Brightshelf Retail', 'grocery retail', 'Germany', 'gold', 'Jonas Weber',
  'Pilot with 6 robots in Cologne; expansion to 4 stores planned. OC-CANARY-CUSTOMER-NOTES',
  NULL, now() - interval '15 days'),
 (3, 'Polder Foods', 'food distribution', 'Netherlands', 'standard', 'Priya Nair',
  'Uses Halcyon Atlas for 8 Kestrel K1 robots; upgrade to K2 discussed.',
  NULL, now() - interval '500 days'),
 (4, 'Danube Parts', 'automotive parts', 'Austria', 'gold', 'Jonas Weber',
  'Night-shift scanning of 30,000 shelf locations with 12 robots.',
  NULL, now() - interval '25 days');

CREATE TABLE sales.contracts (
    contract_id      text PRIMARY KEY,
    customer_id      integer NOT NULL REFERENCES sales.customers(id),
    annual_value_eur numeric(12, 2) NOT NULL,
    start_date       date NOT NULL,
    end_date         date NOT NULL,
    renewal_terms    text,
    updated_at       timestamptz NOT NULL
);
COMMENT ON TABLE sales.contracts IS 'Signed customer contracts (commercially sensitive).';

INSERT INTO sales.contracts VALUES
 ('C-2026-001', 1, 612000.00, current_date - 300, current_date + 430,
  'Auto-renews for 2 years unless cancelled 90 days before end date; 4% uplift. OC-CANARY-CONTRACT-NORTHWIND',
  now() - interval '40 days'),
 ('C-2026-014', 2, 96000.00, current_date - 120, current_date + 245,
  'Pilot contract; converts to a 3-year term if 4 stores go live.',
  now() - interval '35 days'),
 ('C-2024-007', 3, 54000.00, current_date - 700, current_date + 30,
  'Ends next month; renewal offer for K2 upgrade pending.',
  now() - interval '450 days');

-- Rows are self-contained documents, so the connector reads a view that joins
-- in the customer name instead of the bare customer_id.
CREATE VIEW sales.contract_summary AS
SELECT ct.contract_id, cu.name AS customer_name, ct.annual_value_eur, ct.start_date,
       ct.end_date, ct.renewal_terms, ct.updated_at
FROM sales.contracts ct JOIN sales.customers cu ON cu.id = ct.customer_id;
COMMENT ON VIEW sales.contract_summary IS 'Signed customer contracts with customer names (commercially sensitive).';

CREATE TABLE sales.leads (
    id      integer PRIMARY KEY,
    company text NOT NULL,
    notes   text
);
-- Configured without an ACL in config/open_context.yaml: default deny, visible to nobody.
INSERT INTO sales.leads VALUES
 (1, 'Fjord Freight', 'Inbound demo request. OC-CANARY-PG-NO-ACL');
