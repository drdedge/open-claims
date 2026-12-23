#!/usr/bin/env python3
"""Ask a second company's model how serious some stored findings are, without changing anything.

  python -m eval.severity PROJECT MODEL ID [ID ...]        # in the claims-load job, which has the database and Vertex
"""
import json, sys
from app import db as database
from worker.worker import gemini

if __name__ == '__main__':
    project, model, ids = sys.argv[1], sys.argv[2], [int(x) for x in sys.argv[3:]]
    spent = 0.0
    with database.connect() as db:
        rows = db.execute("""select f.id, f.quote, f.category, f.explanation, s.text from finding f
              join passage s on s.sha256=f.passage_sha256 where f.id=any(%s) order by f.id""", (ids,)).fetchall()
    for r in rows:
        inputs = {'passage': r['text'], 'quote': r['quote'], 'finding': f'{r["category"]}: {r["explanation"]}'}
        try: out, _, cost, why = gemini(model, project, 'disprove', inputs)
        except Exception as e: out, cost, why = None, 0.0, str(e)[:200]
        spent += cost
        print('SEV', json.dumps({'id': r['id'], 'v': out and out.get('verdict'), 'l': out and out.get('level'), 'e': why}), flush=True)
    print('SEV spent_usd', round(spent, 3), flush=True)
