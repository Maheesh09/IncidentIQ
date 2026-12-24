# Running the alert endpoint

`POST /ingest/gcp/alert` receives Cloud Monitoring alerts from customers. This page is for whoever
operates IncidentIQ. It covers the Cloud Run settings, keeping tokens out of logs, and the alarm on
the global limit.

```bash
export PROD_PROJECT=incidentiq-prod
export REGION=us-central1
export SERVICE=incidentiq
```

---

## 1. Settings

`deploy.yml` sets both on every deploy.

| Variable | Purpose |
|---|---|
| `PUBLIC_BASE_URL` | Address customers put in their notification channel. Change it if you add a custom domain. |
| `GLOBAL_MAX_ANALYSES_PER_HOUR` | Analyses all organisations together may start per hour. |

```bash
gcloud run services describe "$SERVICE" --region "$REGION" --project "$PROD_PROJECT" \
  --format='yaml(spec.template.spec.containers[0].env)'
```

---

## 2. Public access

Cloud Monitoring cannot send a Google identity token, so Cloud Run has to let the request through.
The application then checks the ingest token itself.

```bash
curl -si -X POST "https://<service-url>/ingest/gcp/alert" | head -n 1
```

`401` is correct: the request reached the application. `403` means that Cloud Run blocked it. Then run:

```bash
gcloud run services add-iam-policy-binding "$SERVICE" --region "$REGION" \
  --project "$PROD_PROJECT" --member allUsers --role roles/run.invoker
```

---

## 3. Tokens and logs

With Basic auth the token travels in a header, which Cloud Run does not log. The fallback
`?auth_token=` puts it in the URL, and **Cloud Run logs the full URL**. The application hides the
token in its own log, but it cannot change Cloud Run's.

After the first real alert, check that nothing was recorded:

```bash
gcloud logging read \
  'resource.type="cloud_run_revision" httpRequest.requestUrl:"auth_token"' \
  --project "$PROD_PROJECT" --freshness 7d --limit 5
```

An empty result is correct for customers who use Basic auth.

### Keep these request logs out of storage

This drops any request log whose URL contains a token. Other logs are not affected.

```bash
gcloud logging sinks update _Default --project "$PROD_PROJECT" \
  --add-exclusion='name=ingest-query-tokens,filter=httpRequest.requestUrl:"auth_token"'
```

### Limit who can read logs

```bash
gcloud projects get-iam-policy "$PROD_PROJECT" --flatten='bindings[].members' \
  --filter='bindings.role:(roles/owner roles/editor roles/viewer roles/logging.viewer roles/logging.admin)' \
  --format='table(bindings.role, bindings.members)'
```

Everyone listed can read request logs. Remove those who do not need it.

---

## 4. Alarm on the global limit

The application writes one ERROR line with `GLOBAL_ANALYSIS_LIMIT` for each analysis it skips.

Create a channel for the email, and copy the `name` it prints:

```bash
gcloud beta monitoring channels create --project "$PROD_PROJECT" \
  --display-name "IncidentIQ on-call" --type email \
  --channel-labels email_address=<you@example.com>

export CHANNEL=projects/incidentiq-prod/notificationChannels/<ID>
```

Create the alert policy:

```bash
cat > /tmp/breaker-policy.json <<JSON
{
  "displayName": "IncidentIQ global analysis limit",
  "combiner": "OR",
  "conditions": [{
    "displayName": "Analysis skipped by the global limit",
    "conditionMatchedLog": {
      "filter": "resource.type=\"cloud_run_revision\" AND resource.labels.service_name=\"${SERVICE}\" AND \"GLOBAL_ANALYSIS_LIMIT\""
    }
  }],
  "alertStrategy": {
    "notificationRateLimit": {"period": "3600s"},
    "autoClose": "86400s"
  },
  "notificationChannels": ["${CHANNEL}"]
}
JSON

gcloud alpha monitoring policies create --project "$PROD_PROJECT" \
  --policy-from-file /tmp/breaker-policy.json
```

If the alarm fires, look for one organisation with far more incidents than the others before you
raise the limit.
