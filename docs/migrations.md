# Database migrations in production

Every deploy first runs `alembic upgrade head` as a Cloud Run job, with the new image. If a migration
fails, the deploy stops and the old version keeps running on the unchanged database.

---

## The rule: expand, deploy, contract

During a deploy the **old** version runs for a short time on the **new** schema. A migration must
therefore never break the version that is live.

| Change | How |
|---|---|
| Add a column or table | One deploy. Give a required column a default. |
| Rename a column | Add the new one and write to both. Copy the data. In a later deploy, drop the old one. |
| Remove a column | First deploy code that does not use it. Drop it in the next deploy. |
| Change a type | Like a rename, or plan a short interruption. |

`e52a9c17d6b4` (timestamps) breaks this rule. Read `docs/timestamp-migration.md` before you deploy it.

---

## Create the job once

```bash
export PROD_PROJECT=incidentiq-prod
export REGION=us-central1
export RUNTIME_SA="incidentiq-runtime@${PROD_PROJECT}.iam.gserviceaccount.com"
export DEPLOYER_SA="<deployer>@${PROD_PROJECT}.iam.gserviceaccount.com"
export IMAGE=$(gcloud run services describe incidentiq --region "$REGION" --project "$PROD_PROJECT" \
  --format='value(spec.template.spec.containers[0].image)')
```

The job needs the database address. Keep it in Secret Manager. If the service already reads
`DATABASE_URL` from a secret, use that secret's name below and skip this command:

```bash
read -rs DATABASE_URL
printf '%s' "$DATABASE_URL" | gcloud secrets create database-url --project "$PROD_PROJECT" \
  --replication-policy automatic --data-file=-
unset DATABASE_URL
```

```bash
gcloud run jobs create incidentiq-migrate --region "$REGION" --project "$PROD_PROJECT" \
  --image "$IMAGE" --command alembic --args upgrade,head \
  --service-account "$RUNTIME_SA" --max-retries 0 --task-timeout 10m \
  --set-secrets DATABASE_URL=database-url:latest \
  --set-env-vars GEMINI_API_KEY=unused,API_KEY_PEPPER=unused
```

A migration calls neither Gemini nor hashes keys, so the job does not get those secrets. The app only
checks that they are set. For Cloud SQL, add the same `--set-cloudsql-instances` the service has.

Let the deployer update and start jobs. It may already act as the runtime account
(`docs/infra.md`, step 1.4):

```bash
gcloud projects add-iam-policy-binding "$PROD_PROJECT" \
  --member "serviceAccount:${DEPLOYER_SA}" --role roles/run.developer --condition None
```

Check that the job works. With nothing to migrate it only connects and ends:

```bash
gcloud run jobs execute incidentiq-migrate --region "$REGION" --project "$PROD_PROJECT" --wait
```

Now turn it on: in the GitHub repository, open Settings > Secrets and variables > Actions > Variables,
and add `MIGRATE_ON_DEPLOY` with the value `true`.

---

## If a migration fails

The workflow shows the failed step. Read the reason with:

```bash
gcloud logging read 'resource.type="cloud_run_job" resource.labels.job_name="incidentiq-migrate"' \
  --project "$PROD_PROJECT" --freshness 1h --limit 50 --format='value(textPayload)'
```

Each migration runs in a transaction, so a failed one leaves nothing behind. Fix it and merge again.
