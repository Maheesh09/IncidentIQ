# Changing timestamps to real dates

Migration `e52a9c17d6b4` turns 19 text columns into `TIMESTAMPTZ`. It runs in one transaction: it
either converts everything or changes nothing. The tables it touches are locked while it runs, which
takes seconds for a database of this size.

The old version of the app cannot write to the new columns, and the new version cannot write to the
old ones. Run the migration and deploy right after each other, at a quiet moment.

---

## 1. Look for values that are not dates

Read-only. An empty result means the migration can convert every row.

```sql
SELECT 'incidents' AS table_name, id::text, v.name, v.value
FROM incidents, LATERAL (VALUES ('reported_at', reported_at), ('started_at', started_at),
  ('completed_at', completed_at), ('created_at', created_at)) AS v(name, value)
WHERE v.value !~ '^\d{4}-\d{2}-\d{2}'
UNION ALL
SELECT 'agent_runs', id::text, v.name, v.value
FROM agent_runs, LATERAL (VALUES ('started_at', started_at), ('completed_at', completed_at)) AS v(name, value)
WHERE v.value !~ '^\d{4}-\d{2}-\d{2}'
UNION ALL
SELECT 'api_keys', id::text, v.name, v.value
FROM api_keys, LATERAL (VALUES ('created_at', created_at), ('last_used_at', last_used_at)) AS v(name, value)
WHERE v.value !~ '^\d{4}-\d{2}-\d{2}'
UNION ALL
SELECT 'log_source_configs', id::text, v.name, v.value
FROM log_source_configs, LATERAL (VALUES ('created_at', created_at), ('updated_at', updated_at)) AS v(name, value)
WHERE v.value !~ '^\d{4}-\d{2}-\d{2}'
UNION ALL
SELECT 'webhook_configs', id::text, v.name, v.value
FROM webhook_configs, LATERAL (VALUES ('created_at', created_at), ('updated_at', updated_at),
  ('last_delivered_at', last_delivered_at)) AS v(name, value)
WHERE v.value !~ '^\d{4}-\d{2}-\d{2}'
UNION ALL
SELECT 'notification_configs', id::text, v.name, v.value
FROM notification_configs, LATERAL (VALUES ('created_at', created_at), ('updated_at', updated_at),
  ('last_notified_at', last_notified_at)) AS v(name, value)
WHERE v.value !~ '^\d{4}-\d{2}-\d{2}'
UNION ALL
SELECT 'organisations', id::text, 'created_at', created_at FROM organisations
WHERE created_at !~ '^\d{4}-\d{2}-\d{2}'
UNION ALL
SELECT 'rca_reports', id::text, 'generated_at', generated_at FROM rca_reports
WHERE generated_at !~ '^\d{4}-\d{2}-\d{2}'
UNION ALL
SELECT 'feedback', id::text, 'submitted_at', submitted_at FROM feedback
WHERE submitted_at !~ '^\d{4}-\d{2}-\d{2}';
```

Correct each row it lists before you continue.

---

## 2. Rehearse on a copy

Make a copy of the production database: a **branch** if it is on Neon, or
`gcloud sql instances clone` if it is on Cloud SQL. Then, with the copy's address:

```bash
DATABASE_URL=<copy> alembic upgrade head
```

Compare a few rows and the row counts with production:

```sql
SELECT count(*), min(created_at), max(created_at) FROM incidents;
```

Delete the copy afterwards. It contains customer data.

---

## 3. Run it for real

Take a backup, run `alembic upgrade head` against production, and deploy the new version at once.

To go back, run `alembic downgrade d41b7e60c8f3` and deploy the previous version. Times are written
back as UTC text, so nothing is lost except the original time zone offset.
