#!/usr/bin/env bash
# Bring the cloud copy up to date: new code, the problem list, then the saved runs. Safe to run again.
#   cd ~/open-claims && git pull && bash deploy/update.sh
set -euo pipefail
cd "$(dirname "$0")/.."
export PROJECT=${PROJECT:-open-claims-2612} REGION=${REGION:-europe-west2}
if [ -z "${BILLING:-}" ]; then
  BILLING=$(gcloud billing accounts list --filter=open=true --format='value(name)')
  [ "$(printf '%s\n' "$BILLING" | wc -l)" = 1 ] && [ -n "$BILLING" ] || { echo "set BILLING=<account id>"; exit 1; }
  BILLING=${BILLING##*/}
fi
export BILLING
bash deploy/gcp.sh
job() { gcloud run jobs execute claims-load --project="$PROJECT" --region="$REGION" --wait "$@"; }
job                                                              # the problem list
job --args=-m,loaders.load,import,results/chem.json.gz,results/biology.json.gz
[ -f results/source_totals.json ] && job --args=-m,loaders.load,totals,results/source_totals.json
URL=$(gcloud run services describe claims-api --project="$PROJECT" --region="$REGION" --format='value(status.url)')
echo "what the cloud copy now holds:"
# the token goes to curl on standard input, so it is never printed and never in the process list
printf 'X-Agent-Token: %s\n' "$(gcloud secrets versions access latest --secret=read-token --project="$PROJECT")" |
  curl -fsS -H @- "$URL/stats"; echo
echo "dashboard: $URL"
