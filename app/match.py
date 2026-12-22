"""Cheap candidate search: shared rare words between a claim and the problem index. No model calls."""
import math, re
from .store import enqueue

STOP = set('a an the of to in on for and or is are be was were we our that this these those it its with by as at from which '
  'can may not no yes if then than all any each some such has have had show shows shown prove proves proved study paper result '
  'results new also using use used based more less one two three conjecture conjectures problem problems open question whether '
  'every there exists exist number numbers first known holds hold let given'.split())

def terms(text):
    words = re.findall(r'[a-z0-9]+(?:-[a-z0-9]+)*', text.lower())
    words = [w[:-1] if len(w) > 4 and w.endswith('s') and not w.endswith('ss') else w for w in words]
    return {w for w in words if len(w) > 2 and not w.isdigit() and w not in STOP}

def rebuild_df(db):
    db.execute('truncate term_df')
    db.execute('insert into term_df select term, count(*) from problem_term group by term')

def candidates(db, text, k=3, min_score=12.0, min_shared=3):
    n = db.execute('select count(*) c from problem where not solved').fetchone()['c']
    if not n: return []
    return db.execute("""select t.problem_id, sum(ln(%s::float/d.df))::float as score, count(*) as shared
        from problem_term t join term_df d using(term) join problem p on p.id=t.problem_id
        where t.term=any(%s) and not p.solved and d.df <= greatest(%s/20, 20)
        group by t.problem_id having count(*)>=%s and sum(ln(%s::float/d.df))>=%s
        order by score desc, t.problem_id limit %s""",
        (max(n, 2), list(terms(text)), n, min_shared, max(n, 2), min(min_score, 2.5 * math.log(max(n, 2))), k)).fetchall()

def match_claim(db, sha, k=2):
    c = db.execute('select c.statement, c.kind, p.title from claim c join paper p on p.id=c.paper_id where c.sha256=%s', (sha,)).fetchone()
    if c['kind'] != 'result': return 0
    found = candidates(db, c['title'] + ' ' + c['statement'], k)
    for f in found:
        enqueue(db, 'judge', f'{sha}:{f["problem_id"]}', {'claim_sha256': sha, 'problem_id': f['problem_id'], 'score': f['score']}, f['score'])
    return len(found)
