#!/usr/bin/env bash
# Repair Orion daily ntfy portfolio reporter on project-orion-admins.
# Run from Cloud Shell with gcloud auth:
#   cd <repo-root>
#   bash microservices/orion-portfolio-reporter/repair.sh

set -euo pipefail

PROJECT="${PROJECT:-project-orion-admins}"
REGION="${REGION:-asia-northeast1}"
SERVICE="orion-portfolio-reporter"
SCHEDULER_CANDIDATES=(
  "orion-scheduler-report-daily"
  "orion-scheduler-portfolio-report"
  "daily-portfolio-scheduler"
)

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
SRC_DIR="${ROOT_DIR}/microservices/orion-portfolio-reporter"

echo "==> project=${PROJECT} region=${REGION}"
gcloud config set project "${PROJECT}"

echo "==> deploy ${SERVICE} from ${SRC_DIR}"
gcloud run deploy "${SERVICE}" \
  --source="${SRC_DIR}" \
  --region="${REGION}" \
  --project="${PROJECT}" \
  --memory=1Gi \
  --timeout=300 \
  --allow-unauthenticated \
  --set-env-vars="GCP_PROJECT=${PROJECT},FIRESTORE_PROJECT_ID=${PROJECT},GOOGLE_CLOUD_PROJECT=${PROJECT}"

SERVICE_URL="$(gcloud run services describe "${SERVICE}" --region="${REGION}" --project="${PROJECT}" --format='value(status.url)')"
echo "service url: ${SERVICE_URL}"

echo "==> locate scheduler job"
FOUND_JOB=""
for job in "${SCHEDULER_CANDIDATES[@]}"; do
  if gcloud scheduler jobs describe "${job}" --location="${REGION}" --project="${PROJECT}" >/dev/null 2>&1; then
    FOUND_JOB="${job}"
    break
  fi
done

if [[ -z "${FOUND_JOB}" ]]; then
  echo "==> no known scheduler found; creating orion-scheduler-report-daily (08:05 JST)"
  FOUND_JOB="orion-scheduler-report-daily"
  gcloud scheduler jobs create http "${FOUND_JOB}" \
    --location="${REGION}" \
    --project="${PROJECT}" \
    --schedule="5 8 * * *" \
    --time-zone="Asia/Tokyo" \
    --uri="${SERVICE_URL}/" \
    --http-method=POST \
    --attempt-deadline=320s
else
  echo "==> found scheduler: ${FOUND_JOB}"
  STATE="$(gcloud scheduler jobs describe "${FOUND_JOB}" --location="${REGION}" --project="${PROJECT}" --format='value(state)' || true)"
  echo "state=${STATE}"
  if [[ "${STATE}" == "PAUSED" ]]; then
    echo "==> resuming ${FOUND_JOB}"
    gcloud scheduler jobs resume "${FOUND_JOB}" --location="${REGION}" --project="${PROJECT}"
  fi
  echo "==> pointing scheduler at current service URL"
  gcloud scheduler jobs update http "${FOUND_JOB}" \
    --location="${REGION}" \
    --project="${PROJECT}" \
    --uri="${SERVICE_URL}/" \
    --http-method=POST || true
fi

echo "==> manual run once"
gcloud scheduler jobs run "${FOUND_JOB}" --location="${REGION}" --project="${PROJECT}"

echo "==> recent Cloud Run logs"
gcloud logging read \
  "resource.type=\"cloud_run_revision\" AND resource.labels.service_name=\"${SERVICE}\"" \
  --project="${PROJECT}" --limit=20 --freshness=1h \
  --format='value(timestamp,severity,textPayload)' || true

echo "Done. Check ntfy for Orion Daily / FAILED message."
