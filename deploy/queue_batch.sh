#!/usr/bin/env bash
# Queue a batch of openly licensed papers for audit on the cloud copy. Europe PMC papers already collected go first
# (they include retracted ones, as a test nobody is told about), then recent PLOS and eLife papers with source data.
#   bash deploy/queue_batch.sh
set -euo pipefail
PROJECT=${PROJECT:-open-claims-2612} REGION=${REGION:-europe-west2} SINCE=${SINCE:-2026-10-01}
job() { gcloud run jobs execute claims-load --project="$PROJECT" --region="$REGION" --wait --task-timeout=3h "$@"; }
enqueue() { job "--args=-m,loaders.load,enqueue,--open-only,--source,$1,--limit,$2"; }
enqueue europepmc "${EUROPEPMC:-20}"
job "--args=-m,app.harvest,plos,--since,$SINCE,--max,300"
job "--args=-m,app.harvest,elife,--since,$SINCE,--max,200"
enqueue plos "${PLOS:-100}"
enqueue elife "${ELIFE:-80}"
