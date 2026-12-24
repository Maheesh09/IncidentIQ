# GitHub App

IncidentIQ reads a customer's commits through a GitHub App. The customer chooses which repositories
it can see and can remove it at any time. This page registers the App and gives the backend its
credentials.

```bash
export PROD_PROJECT=incidentiq-prod
export REGION=us-central1
export SERVICE=incidentiq
export RUNTIME_SA="incidentiq-runtime@${PROD_PROJECT}.iam.gserviceaccount.com"
export API_URL=https://incidentiq-384221529062.us-central1.run.app
```

---

## 1. Register the App

Open <https://github.com/settings/apps/new> and fill in:

| Field | Value |
|---|---|
| GitHub App name | `IncidentIQ` (names are global, so pick another if it is taken) |
| Homepage URL | The address of the frontend |
| Callback URL | `<API_URL>/github/callback` |
| Expire user authorization tokens | On |
| Request user authorization (OAuth) during installation | On |
| Webhook > Active | Off |
| Repository permissions > Contents | Read-only |
| Repository permissions > Metadata | Read-only |
| Where can this GitHub App be installed? | Any account |

Leave every other permission at "No access".

**Request user authorization** is what proves that the person who connects an installation has access
to it. GitHub disables the Setup URL when it is on. "Redirect on update" belongs to the Setup URL, so
it has no effect here.

After you create the App, note these values from its settings page:

| Value | Variable |
|---|---|
| App ID | `GITHUB_APP_ID` |
| Last part of the public link, `github.com/apps/<slug>` | `GITHUB_APP_SLUG` |
| Client ID | `GITHUB_APP_CLIENT_ID` |

Then generate a **client secret** and a **private key**. GitHub shows the client secret once and
downloads the key as a `.pem` file.

---

## 2. Store the secrets

```bash
gcloud secrets create github-app-private-key --project "$PROD_PROJECT" \
  --replication-policy automatic --data-file ./<downloaded-key>.pem

# Paste the client secret, press Enter. It is not shown and not saved in the shell history.
read -rs CLIENT_SECRET
printf '%s' "$CLIENT_SECRET" | gcloud secrets create github-app-client-secret \
  --project "$PROD_PROJECT" --replication-policy automatic --data-file=-
unset CLIENT_SECRET

# Signs the "state" value that links an installation to the person who started it
openssl rand -hex 32 | tr -d '\n' | gcloud secrets create github-state-secret \
  --project "$PROD_PROJECT" --replication-policy automatic --data-file=-
```

Let the backend read these three secrets:

```bash
for SECRET in github-app-private-key github-app-client-secret github-state-secret; do
  gcloud secrets add-iam-policy-binding "$SECRET" --project "$PROD_PROJECT" \
    --member "serviceAccount:${RUNTIME_SA}" --role roles/secretmanager.secretAccessor
done
```

Check that the key was stored, then delete the local copy:

```bash
gcloud secrets versions access latest --secret github-app-private-key \
  --project "$PROD_PROJECT" | head -n 1     # -----BEGIN RSA PRIVATE KEY-----

rm ./<downloaded-key>.pem
```

---

## 3. Configure Cloud Run

```bash
gcloud run services update "$SERVICE" --region "$REGION" --project "$PROD_PROJECT" \
  --update-env-vars "GITHUB_APP_ID=<id>,GITHUB_APP_SLUG=<slug>,GITHUB_APP_CLIENT_ID=<client-id>,FRONTEND_BASE_URL=<https://frontend>" \
  --update-secrets "GITHUB_APP_PRIVATE_KEY=github-app-private-key:latest,GITHUB_APP_CLIENT_SECRET=github-app-client-secret:latest,GITHUB_STATE_SECRET=github-state-secret:latest"
```

Later deploys keep these settings.

Check that they are on the live revision:

```bash
gcloud run services describe "$SERVICE" --region "$REGION" --project "$PROD_PROJECT" \
  --format='yaml(spec.template.spec.containers[0].env)'
```

The three secrets must appear as `secretKeyRef`, never as a plain value.

---

## 4. A second App for local development

Repeat step 1 with the name `IncidentIQ Dev`, the callback URL
`http://localhost:8080/github/callback`, and **Only on this account**. Put its values in your `.env`.
A private key needs double quotes there, because it has several lines:

```bash
GITHUB_APP_PRIVATE_KEY="-----BEGIN RSA PRIVATE KEY-----
...
-----END RSA PRIVATE KEY-----"
```

Never use the production App's key on your own machine.

---

## 5. Replace a leaked key

1. Generate a new private key in the App's settings. Both keys work for now.
2. `gcloud secrets versions add github-app-private-key --project "$PROD_PROJECT" --data-file ./<new-key>.pem`
3. Run the command from step 3 again with only the `--update-secrets` part, so a new revision reads it.
4. Delete the old key in the App's settings.

Do the same for the client secret. After you change `github-state-secret`, only people who are
connecting GitHub at that moment have to start again.

---

## 6. Remove the old shared token

Before the App existed, one personal access token read every customer's repository. Once a version
that uses the App is live and one analysis has shown deployments:

```bash
gcloud run services update "$SERVICE" --region "$REGION" --project "$PROD_PROJECT" \
  --remove-env-vars GITHUB_PAT
```

If `GITHUB_PAT` comes from Secret Manager, use `--remove-secrets GITHUB_PAT` instead. Then revoke the
token at <https://github.com/settings/tokens>. Removing the variable alone does not make it invalid.
