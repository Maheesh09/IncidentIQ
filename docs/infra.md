# Infrastructure setup

Every command needed to rebuild the Google Cloud setup behind IncidentIQ. Run them in
Cloud Shell, or anywhere `gcloud` is logged in as a project owner. Steps are in order:
later steps rely on accounts and roles created by earlier ones.

---

## Variables

Set these once per shell. Every command below reads them.

```bash
export PROD_PROJECT=incidentiq-prod
export TENANTS_PROJECT=incidentiq-tenants
export REGION=us-central1
export SERVICE=incidentiq
export RUNTIME_SA="incidentiq-runtime@${PROD_PROJECT}.iam.gserviceaccount.com"

# The email stored in the WIF_SERVICE_ACCOUNT GitHub secret (used by deploy.yml).
export DEPLOYER_SA="<deployer>@${PROD_PROJECT}.iam.gserviceaccount.com"
```

Project IDs are global. If `incidentiq-tenants` is taken, pick another ID and use it
everywhere, including `TENANT_SA_PROJECT_ID` on Cloud Run.

---

## 1. Dedicated runtime service account

Cloud Run runs as the default compute account unless told otherwise. That account usually
has the Editor role on the whole project, far more than the app needs.

### 1.1 Check the current identity

```bash
gcloud run services describe "$SERVICE" --region "$REGION" --project "$PROD_PROJECT" \
  --format='value(spec.template.spec.serviceAccountName)'
```

An empty result or `<project-number>-compute@developer.gserviceaccount.com` means the
default compute account is in use. Continue with 1.2.

Before switching, check what the running service depends on:

```bash
# Cloud SQL instances attached to the service (empty = none, skip the Cloud SQL role)
gcloud run services describe "$SERVICE" --region "$REGION" --project "$PROD_PROJECT" \
  --format='value(spec.template.metadata.annotations."run.googleapis.com/cloudsql-instances")'

# Environment variables, including any read from Secret Manager (secretKeyRef)
gcloud run services describe "$SERVICE" --region "$REGION" --project "$PROD_PROJECT" \
  --format='yaml(spec.template.spec.containers[0].env)'
```

### 1.2 Create the account

```bash
gcloud iam service-accounts create incidentiq-runtime \
  --project "$PROD_PROJECT" \
  --display-name "IncidentIQ Cloud Run runtime"
```

### 1.3 Grant only what the app uses

| Need | Where in the code | Role |
|---|---|---|
| Write logs | Cloud Run request and stdout logs | `roles/logging.logWriter` |
| Store and read customer credentials | `utils/secret_manager.py` (`create_secret`, `add_secret_version`, `access_secret_version`) | custom `incidentiqSecretStore` |
| Connect to Cloud SQL | only if 1.1 listed an instance | `roles/cloudsql.client` |

`roles/secretmanager.secretAccessor` alone is not enough: `POST /management/log-source`
creates secrets and adds versions. The predefined role that can create secrets is
`roles/secretmanager.admin`, which can also delete them and change their IAM policy, so a
custom role with the three permissions the code calls is used instead.

```bash
gcloud projects add-iam-policy-binding "$PROD_PROJECT" \
  --member "serviceAccount:${RUNTIME_SA}" \
  --role roles/logging.logWriter \
  --condition None

gcloud iam roles create incidentiqSecretStore \
  --project "$PROD_PROJECT" \
  --title "IncidentIQ secret store" \
  --description "Create secrets, add versions and read them. No delete, no IAM changes." \
  --permissions secretmanager.secrets.create,secretmanager.versions.add,secretmanager.versions.access \
  --stage GA

gcloud projects add-iam-policy-binding "$PROD_PROJECT" \
  --member "serviceAccount:${RUNTIME_SA}" \
  --role "projects/${PROD_PROJECT}/roles/incidentiqSecretStore" \
  --condition None

# Only if 1.1 listed a Cloud SQL instance
gcloud projects add-iam-policy-binding "$PROD_PROJECT" \
  --member "serviceAccount:${RUNTIME_SA}" \
  --role roles/cloudsql.client \
  --condition None
```

### 1.4 Let the deployer run revisions as the runtime account

Cloud Run checks on every deploy that the caller may act as the runtime account. Without
this binding the next push to `main` fails in the deploy step.

```bash
gcloud iam service-accounts add-iam-policy-binding "$RUNTIME_SA" \
  --project "$PROD_PROJECT" \
  --member "serviceAccount:${DEPLOYER_SA}" \
  --role roles/iam.serviceAccountUser
```

### 1.5 Switch the service

```bash
gcloud run services update "$SERVICE" --region "$REGION" --project "$PROD_PROJECT" \
  --service-account "$RUNTIME_SA"
```

`deploy.yml` also passes `--service-account`, so later deploys keep this identity.

Check that the app still works: `GET /health`, then create a log source and an incident.
A `403` from Secret Manager in the logs means a role from 1.3 is missing.

Rollback, if needed:

```bash
PROJECT_NUMBER=$(gcloud projects describe "$PROD_PROJECT" --format='value(projectNumber)')
gcloud run services update "$SERVICE" --region "$REGION" --project "$PROD_PROJECT" \
  --service-account "${PROJECT_NUMBER}-compute@developer.gserviceaccount.com"
```

---

## 2. Tenants project

Each customer organisation gets its own service account, and the runtime grants itself
Token Creator on it. Granting that needs `setIamPolicy` on service accounts. In
`incidentiq-prod` this power would reach every account there, including the deployer and the
runtime itself. A project that holds only tenant accounts limits it to tenant accounts, and
gives tenants their own quota of service accounts.

### 2.1 Create the project and enable the APIs

```bash
gcloud projects create "$TENANTS_PROJECT" --name "IncidentIQ tenants"

gcloud services enable iam.googleapis.com iamcredentials.googleapis.com \
  logging.googleapis.com --project "$TENANTS_PROJECT"

gcloud services enable iam.googleapis.com iamcredentials.googleapis.com \
  --project "$PROD_PROJECT"
```

The Logging API is needed here because Google counts an API call against the project that owns
the calling service account. Without it, every read of a customer's logs fails.

The project holds no billable resources. If enabling the APIs asks for a billing account,
link the same one as `incidentiq-prod`:

```bash
gcloud billing projects link "$TENANTS_PROJECT" \
  --billing-account "$(gcloud billing projects describe "$PROD_PROJECT" --format='value(billingAccountName.basename())')"
```

### 2.2 Provisioner role

Exactly the permissions the backend needs to manage tenant accounts. No key permissions:
tenant accounts never get keys.

```bash
gcloud iam roles create tenantServiceAccountProvisioner \
  --project "$TENANTS_PROJECT" \
  --title "Tenant service account provisioner" \
  --description "Lets the IncidentIQ runtime create, manage and impersonate tenant service accounts." \
  --permissions iam.serviceAccounts.create,iam.serviceAccounts.get,iam.serviceAccounts.list,iam.serviceAccounts.delete,iam.serviceAccounts.disable,iam.serviceAccounts.getIamPolicy,iam.serviceAccounts.setIamPolicy \
  --stage GA

gcloud projects add-iam-policy-binding "$TENANTS_PROJECT" \
  --member "serviceAccount:${RUNTIME_SA}" \
  --role "projects/${TENANTS_PROJECT}/roles/tenantServiceAccountProvisioner" \
  --condition None
```

The runtime does not get Token Creator on the project. It grants itself Token Creator on each
tenant account when it creates it, so it can only impersonate accounts it made.

### 2.3 Tell the app where tenant accounts live

```bash
gcloud run services update "$SERVICE" --region "$REGION" --project "$PROD_PROJECT" \
  --update-env-vars "TENANT_SA_PROJECT_ID=${TENANTS_PROJECT}"
```

---

## 3. Verify

Run as yourself in Cloud Shell, acting as the runtime account.

### 3.1 Allow yourself to act as the runtime (temporary)

```bash
export ME=$(gcloud config get-value account)
gcloud iam service-accounts add-iam-policy-binding "$RUNTIME_SA" \
  --project "$PROD_PROJECT" \
  --member "user:${ME}" \
  --role roles/iam.serviceAccountTokenCreator
```

IAM changes can take a minute or two to apply. If a command below returns
`PERMISSION_DENIED` right after a grant, wait and retry once before debugging.

### 3.2 Create a test tenant account as the runtime

```bash
export TEST_SA="t-smoketest@${TENANTS_PROJECT}.iam.gserviceaccount.com"

gcloud iam service-accounts create t-smoketest \
  --project "$TENANTS_PROJECT" \
  --display-name "IncidentIQ smoke test" \
  --impersonate-service-account "$RUNTIME_SA"
```

### 3.3 Grant the runtime Token Creator on it, as the runtime

```bash
gcloud iam service-accounts add-iam-policy-binding "$TEST_SA" \
  --project "$TENANTS_PROJECT" \
  --member "serviceAccount:${RUNTIME_SA}" \
  --role roles/iam.serviceAccountTokenCreator \
  --impersonate-service-account "$RUNTIME_SA"
```

### 3.4 Mint a token for the test account, as the runtime

This is the same API call the backend makes before reading a customer's logs.

```bash
RUNTIME_TOKEN=$(gcloud auth print-access-token --impersonate-service-account "$RUNTIME_SA")

curl -sS -X POST \
  -H "Authorization: Bearer ${RUNTIME_TOKEN}" \
  -H "Content-Type: application/json" \
  -d '{"scope": ["https://www.googleapis.com/auth/logging.read"], "lifetime": "600s"}' \
  "https://iamcredentials.googleapis.com/v1/projects/-/serviceAccounts/${TEST_SA}:generateAccessToken"
```

Expected: JSON with `accessToken` and `expireTime`.

### 3.5 Delete the test account, as the runtime

```bash
gcloud iam service-accounts delete "$TEST_SA" \
  --project "$TENANTS_PROJECT" \
  --impersonate-service-account "$RUNTIME_SA" \
  --quiet
```

### 3.6 Confirm the runtime cannot create accounts in prod

```bash
gcloud iam service-accounts create t-should-fail \
  --project "$PROD_PROJECT" \
  --impersonate-service-account "$RUNTIME_SA"
```

Expected: `PERMISSION_DENIED`. If it succeeds, the runtime has a broad role in prod
(for example Editor): delete `t-should-fail` and remove that role.

### 3.7 Remove your temporary access

```bash
gcloud iam service-accounts remove-iam-policy-binding "$RUNTIME_SA" \
  --project "$PROD_PROJECT" \
  --member "user:${ME}" \
  --role roles/iam.serviceAccountTokenCreator
```

---

## 4. Service account quota

A project allows 100 service accounts by default, so the tenants project fits about 100
organisations. Count the current accounts:

```bash
gcloud iam service-accounts list --project "$TENANTS_PROJECT" --format='value(email)' | wc -l
```

At about 70 accounts, request an increase in the Cloud Console under
IAM & Admin > Quotas for `incidentiq-tenants`. Approval can take days, which is why the
request goes in well before the limit.
