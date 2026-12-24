# Connect a Google Cloud project

IncidentIQ reads your logs to find the cause of an incident. You give one Google service account
permission to read them. You do not create, download or send us a key.

**You need:** the Owner role in IncidentIQ, and permission to change IAM in your Google Cloud
project (for example `roles/resourcemanager.projectIamAdmin`).

---

## How it works

Every IncidentIQ organisation has its own service account. When an incident is analysed, we ask
Google for a token for that account. The token can only read logs and expires within an hour.
You decide what the account may read, and you can stop it at any time.

---

## 1. Copy your service account

In IncidentIQ, open the Google Cloud connection page. It shows an address like:

```
t-0123456789abcdef0123456789ab@incidentiq-tenants.iam.gserviceaccount.com
```

Your address is different. In the steps below, replace `SERVICE_ACCOUNT` with it and `PROJECT_ID`
with your project ID. Use the ID, not the project's name or number. You find it on the dashboard of
the [Google Cloud console](https://console.cloud.google.com/).

If the account was created just now, wait about a minute before the next step.

---

## 2. Grant read access

Choose **one** of these.

### Google Cloud console

1. Open [IAM & Admin > IAM](https://console.cloud.google.com/iam-admin/iam) and select your project.
2. Click **Grant access**.
3. Paste your service account under **New principals**.
4. Under **Role**, choose **Logging > Logs Viewer**.
5. Click **Save**.

### gcloud

```bash
gcloud projects add-iam-policy-binding PROJECT_ID \
  --member="serviceAccount:SERVICE_ACCOUNT" \
  --role="roles/logging.viewer"
```

### Terraform

```hcl
resource "google_project_iam_member" "incidentiq_log_viewer" {
  project = "PROJECT_ID"
  role    = "roles/logging.viewer"
  member  = "serviceAccount:SERVICE_ACCOUNT"
}
```

---

## 3. Test and save

Enter your project ID in IncidentIQ and click **Test**. A new grant can take a few minutes to work.

| Result | What to do |
|---|---|
| Success | Click **Save**. Zero entries is fine: it means no log matched in the last 24 hours. |
| `permission_denied` | Do step 2, or wait a few minutes if you just did. Check the project ID. |
| `project_not_found` | Use the project ID, not its name or number. |
| `api_disabled` | Run `gcloud services enable logging.googleapis.com --project PROJECT_ID`. |
| `invalid_filter` | Try the filter in the [Logs Explorer](https://console.cloud.google.com/logs/query) first. |
| `sa_not_ready` | Wait a minute and test again. |
| `timeout` | Test again, or use a narrower filter. |

Without a filter, IncidentIQ reads entries with severity `ERROR` or higher. A filter lets you choose
which logs are read, for example:

```
resource.type="cloud_run_revision" severity>=WARNING
```

The time range is always set by the incident, so do not add one.

---

## What we can read

`roles/logging.viewer` allows reading logs, and nothing else in your project. It cannot change or
delete anything, and it does not include Data Access audit logs. Those need
`roles/logging.privateLogViewer`, which we do not ask for.

To limit access further, use a log filter in IncidentIQ, or grant the role in a project that only
receives the logs you want to share.

---

## See when we read your logs

Reading logs is recorded in your project's Data Access audit logs. Google turns these off by default.
To turn them on, open [IAM & Admin > Audit Logs](https://console.cloud.google.com/iam-admin/audit),
select **Cloud Logging API** and tick **Data Read**. These logs can add to your Logging cost.

Then search in the Logs Explorer:

```
protoPayload.methodName="google.logging.v2.LoggingServiceV2.ListLogEntries"
protoPayload.authenticationInfo.principalEmail="SERVICE_ACCOUNT"
```

---

## Remove our access

```bash
gcloud projects remove-iam-policy-binding PROJECT_ID \
  --member="serviceAccount:SERVICE_ACCOUNT" \
  --role="roles/logging.viewer"
```

In the console, open IAM, find the service account and remove its role. New analyses can no longer
read your logs once Google has applied the change, usually within a few minutes. They fail with a
message that names the missing role.
