# Deploying to Cloud Run

Run these yourself; they use your GCP account and billing. Replace `PROJECT_ID`.
The region `us-west1` is an example.

## 0. One-time setup

```bash
gcloud auth login
gcloud config set project PROJECT_ID
gcloud config set run/region us-west1
gcloud services enable run.googleapis.com cloudbuild.googleapis.com \
    artifactregistry.googleapis.com secretmanager.googleapis.com compute.googleapis.com
```

Enabling `compute.googleapis.com` creates the default compute service account, which Cloud Run
uses to run the service and Cloud Build uses to build it from source. Newer organizations no
longer give that account permissions automatically, so grant the build role explicitly:

```bash
SA="$(gcloud projects describe PROJECT_ID --format='value(projectNumber)')-compute@developer.gserviceaccount.com"
gcloud projects add-iam-policy-binding PROJECT_ID --member="serviceAccount:$SA" --role=roles/run.builder
```

Set a **budget alert** (Billing → Budgets & alerts, e.g. $10/month) and a **monthly
spend limit in the Anthropic console** before deploying. The service calls Claude,
and each report costs real money.

## 1. Secrets

The API key goes into Secret Manager, never into the image or the repo.

```bash
# read -s keeps the key off the screen and out of your shell history
read -rs -p "Anthropic API key: " KEY; echo
printf '%s' "$KEY" | gcloud secrets create anthropic-api-key --data-file=-; unset KEY
printf '%s' "Your Name you@example.com" | gcloud secrets create sec-user-agent --data-file=-

# allow the Cloud Run runtime service account to read them ($SA from step 0)
for s in anthropic-api-key sec-user-agent; do
  gcloud secrets add-iam-policy-binding "$s" --member="serviceAccount:$SA" --role=roles/secretmanager.secretAccessor
done
```

## 2. Deploy

```bash
gcloud run deploy research-agent \
  --source . \
  --no-allow-unauthenticated \
  --set-secrets ANTHROPIC_API_KEY=anthropic-api-key:latest,SEC_USER_AGENT=sec-user-agent:latest \
  --set-env-vars DEFAULT_LLM_BACKEND=claude \
  --memory 2Gi --cpu 1 \
  --no-cpu-throttling \
  --min-instances 0 --max-instances 1 \
  --timeout 300
```

Why these flags:

| Flag | Reason |
|---|---|
| `--no-allow-unauthenticated` | Only callers with IAM permission can use it; a public URL would let anyone spend your Claude budget. |
| `--no-cpu-throttling` | Reports are written in a background task after `POST` returns. With the default, Cloud Run throttles CPU outside requests and the job would stall. |
| `--max-instances 1` | Jobs are kept in memory. With two instances, a `GET` could land on the instance that does not have the job. Lift this once jobs are in a shared store. |
| `--min-instances 0` | Scales to zero when idle, so it costs nothing between uses. An instance that scales down loses its in-memory jobs. |
| `--memory 2Gi` | The agent's dependencies (torch, transformers) are large. |

The first build takes several minutes because of the agent's dependencies.

## 3. Call it

```bash
URL="$(gcloud run services describe research-agent --format='value(status.url)')"
TOKEN="$(gcloud auth print-identity-token)"

curl -s -X POST "$URL/reports" -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"query": "Compare Apple FY2024 and FY2023 revenue, net income and diluted EPS"}'
# -> {"id": "...", "status": "queued", ...}

curl -s "$URL/reports/JOB_ID" -H "Authorization: Bearer $TOKEN"
curl -s "$URL/reports/JOB_ID/evidence" -H "Authorization: Bearer $TOKEN"
```

## 4. Logs and teardown

```bash
gcloud run services logs read research-agent --limit 100
gcloud run services delete research-agent      # stop everything
```
