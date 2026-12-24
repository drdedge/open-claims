#!/usr/bin/env bash
# Start the problem-list imports in the cloud: Left to Solve's list, then the other lists, then the claimed results.
# Returns at once; the work carries on in the claims-load job (under an hour).
set -euo pipefail
PROJECT=${PROJECT:-open-claims-2612} REGION=${REGION:-europe-west2}
CODE="d=__import__('app.db',fromlist=['x']);c=d.connect();d.migrate(c);L=__import__('loaders.load',fromlist=['x']);print('PROBLEMS',L.load_problems(c,0));c.close();__import__('loaders.sources',fromlist=['x']).main([]);__import__('loaders.claims',fromlist=['x']).main([])"
gcloud run jobs execute claims-load --project="$PROJECT" --region="$REGION" --args="^|^-c|$CODE" --async
