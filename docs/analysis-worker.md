# Analysis worker

An analysis takes minutes, longer than a web request should. The API puts it in a queue (Cloud
Tasks), and a second Cloud Run service, the worker, runs it. If the worker fails, the queue tries
again.

```
API ── task {incident_id} ──> Cloud Tasks ── signed request ──> worker ──> database
 └── uploaded logs ──> storage bucket ──────────────────────────> reads
```

Both services use the same image. `APP_ROLE=worker` turns the image into the worker.

Until step 5 is done, the API keeps running analyses itself, as before. You can do the steps in peace
and switch over at the end.

```bash
export PROD_PROJECT=incidentiq-prod
export REGION=us-central1
export SERVICE=incidentiq
export WORKER=incidentiq-worker
export RUNTIME_SA="incidentiq-runtime@${PROD_PROJECT}.iam.gserviceaccount.com"
export INVOKER_SA="incidentiq-tasks-invoker@${PROD_PROJECT}.iam.gserviceaccount.com"
export UPLOADS_BUCKET="${PROD_PROJECT}-log-uploads"
export QUEUE="projects/${PROD_PROJECT}/locations/${REGION}/queues/incidentiq-analysis"
```

---

## 1. Queue

```bash
gcloud services enable cloudtasks.googleapis.com cloudscheduler.googleapis.com \
  --project "$PROD_PROJECT"

gcloud tasks queues create incidentiq-analysis --location "$REGION" --project "$PROD_PROJECT" \
  --max-concurrent-dispatches=5 --max-attempts=3 --min-backoff=60s
```

At most five analyses run at once. If you change `--max-attempts`, set `TASKS_MAX_ATTEMPTS` on the
worker to the same number.

---

## 2. Bucket for uploaded logs

A task can carry 1 MB, an uploaded log file can have 10 MB, so files go to a bucket. Google deletes
them after 30 days.

```bash
gcloud storage buckets create "gs://${UPLOADS_BUCKET}" --project "$PROD_PROJECT" \
  --location "$REGION" --uniform-bucket-level-access --public-access-prevention

echo '{"rule": [{"action": {"type": "Delete"}, "condition": {"age": 30}}]}' > /tmp/lifecycle.json
gcloud storage buckets update "gs://${UPLOADS_BUCKET}" --lifecycle-file /tmp/lifecycle.json

gcloud storage buckets add-iam-policy-binding "gs://${UPLOADS_BUCKET}" \
  --member "serviceAccount:${RUNTIME_SA}" --role roles/storage.objectAdmin
```

---

## 3. Accounts

The invoker is the identity Cloud Tasks uses to call the worker. It can do nothing else.

```bash
gcloud iam service-accounts create incidentiq-tasks-invoker --project "$PROD_PROJECT" \
  --display-name "IncidentIQ Cloud Tasks invoker"

# The API may add tasks to this one queue
gcloud tasks queues add-iam-policy-binding incidentiq-analysis --location "$REGION" \
  --project "$PROD_PROJECT" \
  --member "serviceAccount:${RUNTIME_SA}" --role roles/cloudtasks.enqueuer

# The API may create tasks that call as the invoker
gcloud iam service-accounts add-iam-policy-binding "$INVOKER_SA" --project "$PROD_PROJECT" \
  --member "serviceAccount:${RUNTIME_SA}" --role roles/iam.serviceAccountUser
```

---

## 4. Worker service

The worker needs the same variables and secrets as the API. Copy them once from the running service:

```bash
gcloud run services describe "$SERVICE" --region "$REGION" --project "$PROD_PROJECT" \
  --format export > /tmp/worker.yaml
```

In `/tmp/worker.yaml`:

- change `metadata.name` to `incidentiq-worker`
- delete `spec.template.metadata.name` if it is there, and the whole `spec.traffic` block

```bash
gcloud run services replace /tmp/worker.yaml --region "$REGION" --project "$PROD_PROJECT"
rm /tmp/worker.yaml    # it can contain plain-text variables

gcloud run services update "$WORKER" --region "$REGION" --project "$PROD_PROJECT" \
  --update-env-vars "APP_ROLE=worker,UPLOADS_BUCKET=${UPLOADS_BUCKET}" \
  --service-account "$RUNTIME_SA" \
  --ingress internal --timeout 1800 --concurrency 2 --memory 1Gi
```

Only the invoker may call it:

```bash
gcloud run services add-iam-policy-binding "$WORKER" --region "$REGION" --project "$PROD_PROJECT" \
  --member "serviceAccount:${INVOKER_SA}" --role roles/run.invoker

gcloud run services get-iam-policy "$WORKER" --region "$REGION" --project "$PROD_PROJECT"
```

The second command must **not** show `allUsers`. This check is the worker's only lock. The application
does not check the caller again, because Cloud Run removes the token's signature before it passes the
request on.

From now on `deploy.yml` should update the worker too. In the GitHub repository, open Settings >
Secrets and variables > Actions > Variables, and add `DEPLOY_WORKER` with the value `true`.

### Check it

```bash
export WORKER_URL=$(gcloud run services describe "$WORKER" --region "$REGION" \
  --project "$PROD_PROJECT" --format='value(status.url)')

gcloud tasks create-http-task --queue incidentiq-analysis --location "$REGION" \
  --project "$PROD_PROJECT" --url "${WORKER_URL}/health" --method GET \
  --oidc-service-account-email "$INVOKER_SA" --oidc-token-audience "$WORKER_URL"

# The same request without a token. Expected: 403 or 404
curl -s -o /dev/null -w '%{http_code}\n' "${WORKER_URL}/health"
```

The worker's log shows a `200` for the task.

---

## 5. Switch over

```bash
gcloud run services update "$SERVICE" --region "$REGION" --project "$PROD_PROJECT" \
  --update-env-vars "TASKS_QUEUE=${QUEUE},WORKER_URL=${WORKER_URL},TASKS_INVOKER_SA=${INVOKER_SA},UPLOADS_BUCKET=${UPLOADS_BUCKET}"
```

The API needs all four and refuses to start with only some of them. To go back, remove `TASKS_QUEUE`
with `--remove-env-vars`.

Create an incident and watch it go from `queued` to `processing` to `completed`. When that works for a
day, remove `--no-cpu-throttling` from the "Deploy to Cloud Run" step of `deploy.yml`. The API no
longer works after it has answered, so it does not need the CPU then.

---

## 6. Clean up stuck analyses

If a worker crashes in the middle, its incident stays in `processing`. The application marks such
incidents as failed after 45 minutes. It does this at every start, and on a schedule:

```bash
gcloud scheduler jobs create http incidentiq-fail-stuck --location "$REGION" \
  --project "$PROD_PROJECT" --schedule "*/15 * * * *" --http-method POST \
  --uri "${WORKER_URL}/internal/tasks/fail-stuck" \
  --oidc-service-account-email "$INVOKER_SA" --oidc-token-audience "$WORKER_URL"
```
