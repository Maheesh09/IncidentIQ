# Sandbox customer project

A small Google Cloud project that plays the customer. The test plans for keyless GCP access and
alert ingest use it. It contains one Cloud Run service, `sandbox-checkout`, that fails on demand.
Its code is in [`sandbox/`](../sandbox).

| | |
|---|---|
| Project ID | `incidentiq-sandbox` (update this line if the ID was taken) |
| Region | `us-central1` |
| Service | `sandbox-checkout` |

---

## Create it

Run in Cloud Shell, from the root of this repository.

```bash
export SANDBOX_PROJECT=incidentiq-sandbox
export REGION=us-central1

# Lists your billing accounts. Copy the ID of the one to use.
gcloud billing accounts list
export BILLING_ACCOUNT=<BILLING_ACCOUNT_ID>

gcloud projects create "$SANDBOX_PROJECT" --name "IncidentIQ sandbox"
gcloud billing projects link "$SANDBOX_PROJECT" --billing-account "$BILLING_ACCOUNT"

gcloud services enable run.googleapis.com cloudbuild.googleapis.com \
  artifactregistry.googleapis.com logging.googleapis.com monitoring.googleapis.com \
  billingbudgets.googleapis.com --project "$SANDBOX_PROJECT"
```

Add a budget alert. It sends an email at 50%, 90% and 100%. It does not stop spending.

```bash
gcloud billing budgets create \
  --billing-account "$BILLING_ACCOUNT" \
  --display-name "IncidentIQ sandbox" \
  --budget-amount 5 \
  --filter-projects "projects/$SANDBOX_PROJECT" \
  --threshold-rule percent=0.5 \
  --threshold-rule percent=0.9 \
  --threshold-rule percent=1.0 \
  --billing-project "$SANDBOX_PROJECT"
```

The amount uses the currency of your billing account.

Deploy the service. It is private and runs at most one instance.

```bash
gcloud run deploy sandbox-checkout \
  --source sandbox \
  --project "$SANDBOX_PROJECT" \
  --region "$REGION" \
  --max-instances 1 \
  --no-allow-unauthenticated
```

---

## Produce errors

```bash
URL=$(gcloud run services describe sandbox-checkout --project "$SANDBOX_PROJECT" \
  --region "$REGION" --format='value(status.url)')

curl -i -H "Authorization: Bearer $(gcloud auth print-identity-token)" "$URL/error"
```

Expected: `HTTP 500` and `checkout failed`. Within a few seconds the stack trace is in the logs:

```bash
gcloud logging read \
  'resource.labels.service_name="sandbox-checkout" severity>=ERROR' \
  --project "$SANDBOX_PROJECT" --limit 5 --freshness 10m
```

---

## Clean up

Remove only the service:

```bash
gcloud run services delete sandbox-checkout --project "$SANDBOX_PROJECT" --region "$REGION"
```

Remove everything. Google keeps a deleted project for 30 days, and its ID can never be used again.

```bash
gcloud projects delete "$SANDBOX_PROJECT"
```
