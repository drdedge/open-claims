#!/usr/bin/env bash
# Run once, in Cloud Shell, so that pushes to main release themselves. Safe to run again.
# Creates an account that can only release: push images to one repository, update and run Cloud Run, and act as
# the account the app already runs as. It has no role on billing, secrets, the database or permissions.
# Know what that means: code pushed to main runs as the app, so it can reach what the app reaches.
set -euo pipefail
PROJECT=${PROJECT:-open-claims-2612} REGION=${REGION:-europe-west2}
REPO=drdedge/open-claims REPO_ID=1507845248
g() { gcloud --project="$PROJECT" --quiet "$@"; }
NUM=$(g projects describe "$PROJECT" --format='value(projectNumber)')
grep -q "projects/$NUM/" "$(dirname "$0")/../.github/workflows/deploy.yml" || { echo "deploy.yml names another project number than $NUM"; exit 1; }

g services enable iam.googleapis.com iamcredentials.googleapis.com sts.googleapis.com
SA="claims-deploy@$PROJECT.iam.gserviceaccount.com"
g iam service-accounts describe "$SA" >/dev/null 2>&1 || { g iam service-accounts create claims-deploy; sleep 15; }
g artifacts repositories add-iam-policy-binding claims --location="$REGION" --member="serviceAccount:$SA" --role=roles/artifactregistry.writer >/dev/null
g projects add-iam-policy-binding "$PROJECT" --member="serviceAccount:$SA" --role=roles/run.developer --condition=None >/dev/null
g iam service-accounts add-iam-policy-binding "claims-run@$PROJECT.iam.gserviceaccount.com" --member="serviceAccount:$SA" --role=roles/iam.serviceAccountUser >/dev/null

# Google accepts a GitHub sign-in only from deploy.yml on main of this repository
g iam workload-identity-pools describe github --location=global >/dev/null 2>&1 || g iam workload-identity-pools create github --location=global
ONLY="assertion.repository_id=='$REPO_ID' && assertion.ref=='refs/heads/main' && assertion.workflow_ref=='$REPO/.github/workflows/deploy.yml@refs/heads/main'"
if g iam workload-identity-pools providers describe open-claims --location=global --workload-identity-pool=github >/dev/null 2>&1; then verb=update-oidc; else verb=create-oidc; fi
g iam workload-identity-pools providers $verb open-claims --location=global --workload-identity-pool=github \
  --issuer-uri=https://token.actions.githubusercontent.com \
  --attribute-mapping=google.subject=assertion.sub,attribute.repository_id=assertion.repository_id \
  --attribute-condition="$ONLY"
g iam service-accounts add-iam-policy-binding "$SA" --role=roles/iam.workloadIdentityUser \
  --member="principalSet://iam.googleapis.com/projects/$NUM/locations/global/workloadIdentityPools/github/attribute.repository_id/$REPO_ID" >/dev/null
echo "done: pushes to main of $REPO now release themselves"
