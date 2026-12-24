#!/usr/bin/env bash
# Put this commit live: build the image, bring the database up to date, point the three Cloud Run pieces at it.
# Only the image changes; sizes, secrets and addresses stay as deploy/gcp.sh set them. Run gcp.sh when those change.
set -euo pipefail
PROJECT=${PROJECT:-open-claims-2612} REGION=${REGION:-europe-west2}
cd "$(dirname "$0")/.."
g() { gcloud --project="$PROJECT" --quiet "$@"; }
IMAGE="$REGION-docker.pkg.dev/$PROJECT/claims/app:$(git rev-parse --short HEAD)"
gcloud auth configure-docker "$REGION-docker.pkg.dev" --quiet
docker build -t "$IMAGE" .
docker push "$IMAGE"
g run jobs update claims-load --region="$REGION" --image="$IMAGE"
g run jobs execute claims-load --region="$REGION" --args=-m,app.db --wait      # database changes, before the new code serves
g run services update claims-api --region="$REGION" --image="$IMAGE"
g run jobs update claims-work --region="$REGION" --image="$IMAGE"
echo "live: $IMAGE"
