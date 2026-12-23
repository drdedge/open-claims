#!/usr/bin/env bash
# Let somebody outside contribute, or stop them. Run in Cloud Shell:
#   bash deploy/contributor.sh add NAME | revoke NAME | list
# A contributor token can take audit, disprove and extract jobs on openly licensed papers, 3 at a time,
# 200 a day. It cannot judge, confirm or verify, sees no audit findings, and nothing it reports counts as spend.
set -euo pipefail
PROJECT=${PROJECT:-open-claims-2612} REGION=${REGION:-europe-west2}
cmd=${1:-}; name=${2:-}
now() { gcloud secrets versions access latest --secret=contrib-tokens --project="$PROJECT" | tr ',' '\n' | grep -v -e '^$' -e '^none:' || true; }
if [ "$cmd" = list ]; then now | cut -d: -f1; exit; fi
[[ "$name" =~ ^[a-z0-9-]+$ ]] && { [ "$cmd" = add ] || [ "$cmd" = revoke ]; } || { echo "usage: $0 add NAME | revoke NAME | list"; exit 1; }
keep=$(now | grep -v "^$name:" || true)
if [ "$cmd" = add ]; then token=$(openssl rand -hex 24); keep=$(printf '%s\n%s:%s\n' "$keep" "$name" "$token"); fi
value=$(printf '%s\n' "$keep" | grep -v '^$' | paste -sd, - || true)
printf '%s' "${value:-none:}" | gcloud secrets versions add contrib-tokens --data-file=- --project="$PROJECT" >/dev/null
gcloud run services update claims-api --project="$PROJECT" --region="$REGION" --quiet \
  --update-secrets=CONTRIB_TOKENS=contrib-tokens:latest >/dev/null
if [ "$cmd" = add ]; then echo "token for $name (shown once): $token"; else echo "$name can no longer use the service"; fi
