#!/usr/bin/env bash
# Add openly licensed crystallography and density functional theory papers to the audit queue.
#   bash deploy/queue_fields.sh
set -euo pipefail
PROJECT=${PROJECT:-open-claims-2612} REGION=${REGION:-europe-west2} SINCE=${SINCE:-2026-09-01}
job() { gcloud run jobs execute claims-load --project="$PROJECT" --region="$REGION" --wait --task-timeout=1h "$@"; }
# ^@^ makes @ the separator, so that the search words may hold spaces and commas
job "--args=^@^-m@app.harvest@europepmc@--since@$SINCE@--max@200@--set@TITLE_ABS:\"density functional theory\" OR TITLE_ABS:\"crystal structure\" OR TITLE_ABS:crystallography"
job "--args=^@^-m@loaders.load@enqueue@--open-only@--limit@${LIMIT:-40}@--match@density functional|crystallograph|crystal structure|x-ray diffraction"
