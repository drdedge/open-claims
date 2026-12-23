#!/usr/bin/env bash
# Create the test deployment. Safe to run again.
#   PROJECT=open-claims-xxxx BILLING=000000-000000-000000 bash deploy/gcp.sh
# Fixed small sizes: database db-f1-micro with 10 GB that never grows, one API instance at most of a quarter
# CPU and 256 MB answering one request at a time, model spend stopped by the API at MAX_MODEL_USD a month.
#
# Worst month, estimated from list prices in US dollars with the API busy every second (check current prices):
#   API instance about 25, database about 14, models at most 15: about 54, under a 50 GBP limit.
# Not covered by that: Google also charges per request (0.40 a million) and for data sent out, which no instance
# size limits. Someone deliberately flooding the public address could add tens of dollars. Only closing it stops that:
#   gcloud run services remove-iam-policy-binding claims-api --region=$REGION --member=allUsers --role=roles/run.invoker
# and view the dashboard through:  gcloud run services proxy claims-api --region=$REGION
# The budget below only sends alerts. It does not stop spending.
set -euo pipefail
: "${PROJECT:?}" "${BILLING:?}"
REGION=${REGION:-europe-west2} DB=claims-db SVC=claims-api BUCKET="$PROJECT-files" BUDGET=${BUDGET:-50GBP} MAX_MODEL_USD=${MAX_MODEL_USD:-15}
cd "$(dirname "$0")/.."

gcloud projects describe "$PROJECT" >/dev/null 2>&1 || gcloud projects create "$PROJECT" --name=open-claims
gcloud billing projects link "$PROJECT" --billing-account="$BILLING" >/dev/null
g() { gcloud --project="$PROJECT" --quiet "$@"; }
g services enable run.googleapis.com sqladmin.googleapis.com secretmanager.googleapis.com cloudbuild.googleapis.com \
  artifactregistry.googleapis.com storage.googleapis.com billingbudgets.googleapis.com aiplatform.googleapis.com
gcloud billing budgets list --billing-project="$PROJECT" --billing-account="$BILLING" --filter='displayName=open-claims' --format='value(name)' | grep -q . ||
  gcloud billing budgets create --billing-project="$PROJECT" --billing-account="$BILLING" --display-name=open-claims --budget-amount="$BUDGET" \
    --filter-projects="projects/$PROJECT" --threshold-rule=percent=0.5 --threshold-rule=percent=0.9 --threshold-rule=percent=1.0

g sql instances describe $DB >/dev/null 2>&1 || g sql instances create $DB --database-version=POSTGRES_16 --edition=ENTERPRISE \
  --tier=db-f1-micro --region=$REGION --storage-size=10 --storage-type=SSD --no-storage-auto-increase --availability-type=zonal --backup-start-time=03:00
g sql databases describe claims --instance=$DB >/dev/null 2>&1 || g sql databases create claims --instance=$DB
CONN="$PROJECT:$REGION:$DB"

secret() { g secrets describe "$1" >/dev/null 2>&1; }
put() { g secrets create "$1" --data-file=- >/dev/null; }      # value arrives on stdin and is never printed
if ! secret database-url; then
  PW=$(openssl rand -hex 24)
  g sql users create claims --instance=$DB --password="$PW" >/dev/null 2>&1 || g sql users set-password claims --instance=$DB --password="$PW"
  printf 'postgresql://claims:%s@/claims?host=/cloudsql/%s' "$PW" "$CONN" | put database-url; unset PW
fi
if ! secret agent-token; then
  T=$(openssl rand -hex 24); printf '%s' "$T" | put agent-token; printf 'worker:%s' "$T" | put agent-tokens; unset T
fi

SA="claims-run@$PROJECT.iam.gserviceaccount.com"
g iam service-accounts describe "$SA" >/dev/null 2>&1 || g iam service-accounts create claims-run
for role in roles/cloudsql.client roles/aiplatform.user; do
  g projects add-iam-policy-binding "$PROJECT" --member="serviceAccount:$SA" --role=$role --condition=None >/dev/null
done
if ! secret read-token; then
  T=$(openssl rand -hex 24); printf '%s' "$T" | put read-token; printf 'viewer:%s' "$T" | put read-tokens; unset T
fi
secret contrib-tokens || printf 'none:' | put contrib-tokens      # outsiders are added by deploy/contributor.sh
for s in database-url agent-token agent-tokens read-token read-tokens contrib-tokens; do
  g secrets add-iam-policy-binding $s --member="serviceAccount:$SA" --role=roles/secretmanager.secretAccessor >/dev/null
done
g storage buckets describe "gs://$BUCKET" >/dev/null 2>&1 ||
  g storage buckets create "gs://$BUCKET" --location=$REGION --uniform-bucket-level-access --public-access-prevention

g storage buckets add-iam-policy-binding "gs://$BUCKET" --member="serviceAccount:$SA" --role=roles/storage.objectUser >/dev/null

g artifacts repositories describe claims --location=$REGION >/dev/null 2>&1 ||
  g artifacts repositories create claims --repository-format=docker --location=$REGION
# New projects build as the default compute account, which starts without the right to build.
NUM=$(gcloud projects describe "$PROJECT" --format='value(projectNumber)')
g projects add-iam-policy-binding "$PROJECT" --member="serviceAccount:$NUM-compute@developer.gserviceaccount.com" --role=roles/cloudbuild.builds.builder --condition=None >/dev/null
IMAGE="$REGION-docker.pkg.dev/$PROJECT/claims/app:$(git rev-parse --short HEAD)"
g builds submit --tag "$IMAGE" .

g run deploy $SVC --image="$IMAGE" --region=$REGION --service-account="$SA" --allow-unauthenticated \
  --min-instances=0 --max-instances=1 --cpu=0.25 --memory=256Mi --concurrency=1 --execution-environment=gen1 --cpu-throttling --timeout=60 \
  --add-cloudsql-instances="$CONN" --set-secrets=DATABASE_URL=database-url:latest,AGENT_TOKENS=agent-tokens:latest,READ_TOKENS=read-tokens:latest,CONTRIB_TOKENS=contrib-tokens:latest \
  --update-env-vars=MAX_MODEL_USD=$MAX_MODEL_USD

# The loader. Run with:  gcloud run jobs execute claims-load --args=-m,loaders.load,problems
g run jobs deploy claims-load --image="$IMAGE" --region=$REGION --service-account="$SA" --tasks=1 --max-retries=0 --task-timeout=3600 \
  --cpu=1 --memory=1Gi --set-cloudsql-instances="$CONN" --set-secrets=DATABASE_URL=database-url:latest \
  --add-volume=name=files,type=cloud-storage,bucket="$BUCKET" --add-volume-mount=volume=files,mount-path=/files --set-env-vars=FILES_DIR=/files \
  --command=python --args=-m,loaders.load,problems
URL=$(g run services describe $SVC --region=$REGION --format='value(status.url)')

# The worker. Run with:  gcloud run jobs execute claims-work      (stops at 200 jobs or $5, whichever comes first)
g run jobs deploy claims-work --image="$IMAGE" --region=$REGION --service-account="$SA" --tasks=1 --max-retries=0 --task-timeout=3600 \
  --cpu=1 --memory=512Mi --set-secrets=AGENT_TOKEN=agent-token:latest \
  --set-env-vars=PIPELINE_URL="$URL",VERTEX_PROJECT="$PROJECT",VERTEX_REGION=global \
  --command=python --args=-m,worker.worker,--max-jobs,200,--max-usd,5
echo "done: $URL"
echo "dashboard token: gcloud secrets versions access latest --secret=read-token --project=$PROJECT"
