"""Cheap candidate search: shared rare words between a claim and the problem index. No model calls."""
import math, re

STOP = set('a an the of to in on for and or is are be was were we our that this these those it its with by as at from which '
  'can may not no yes if then than all any each some such has have had show shows shown prove proves proved study paper result '
  'results new also using use used based more less one two three conjecture conjectures problem problems open question whether '
  'every there exists exist number numbers first known holds hold let given'.split())

def terms(text):
    words = re.findall(r'[a-z0-9]+(?:-[a-z0-9]+)*', text.lower())
    words = [w[:-1] if len(w) > 4 and w.endswith('s') and not w.endswith('ss') else w for w in words]
    return {w for w in words if len(w) > 2 and not w.isdigit() and w not in STOP}

def clean(s):
    """List excerpts can be cut through a character, leaving half of it. Postgres refuses that."""
    return s.encode('utf-8', 'ignore').decode().replace('\x00', '')

def add_problem(db, pid, kind, title, text, fields, url, solved):
    title, text = clean(title), clean(text)
    with db.transaction():
        db.execute("""insert into problem(id,kind,title,text,fields,url,solved) values(%s,%s,%s,%s,%s,%s,%s)
              on conflict(id) do update set title=excluded.title,text=excluded.text,solved=excluded.solved,loaded_at=now()""",
              (pid, kind, title, text, fields, url, solved))
        db.execute('delete from problem_term where problem_id=%s', (pid,))
        with db.cursor() as cur:
            cur.executemany('insert into problem_term values(%s,%s)', [(pid, t) for t in terms(title + ' ' + text)])

def add_problems(db, rows):
    """add_problem for many at once: (id, kind, title, text, fields, url, solved). Copies, so minutes become seconds."""
    rows = list({r[0]: (r[0], r[1], clean(r[2]), clean(r[3]), *r[4:]) for r in rows}.values())
    with db.transaction(), db.cursor() as cur:
        cur.execute('create temp table incoming (like problem including defaults) on commit drop')
        with cur.copy('copy incoming(id,kind,title,text,fields,url,solved) from stdin') as out:
            for r in rows: out.write_row(r)
        cur.execute("""insert into problem(id,kind,title,text,fields,url,solved) select id,kind,title,text,fields,url,solved from incoming
              on conflict(id) do update set title=excluded.title,text=excluded.text,solved=excluded.solved,loaded_at=now()""")
        cur.execute('delete from problem_term where problem_id in (select id from incoming)')
        with cur.copy('copy problem_term from stdin') as out:
            for r in rows:
                for t in terms(r[2] + ' ' + r[3]): out.write_row((r[0], t))

def rebuild_df(db):
    db.execute('truncate term_df')
    db.execute('insert into term_df select term, count(*) from problem_term group by term')

def candidates(db, text, k=3, min_score=12.0, min_shared=3, not_from='', kinds=None):
    n = db.execute('select count(*) c from problem where not solved').fetchone()['c']
    if not n: return []
    return db.execute("""select t.problem_id, sum(ln(%s::float/d.df))::float as score, count(*) as shared
        from problem_term t join term_df d using(term) join problem p on p.id=t.problem_id
        where t.term=any(%s) and not p.solved and (%s::text[] is null or p.kind=any(%s))
          and p.id not in (select 'q:'||left(c.sha256,16) from claim c where c.paper_id=%s) and d.df <= greatest(%s/20, 20)
        group by t.problem_id having count(*)>=%s and sum(ln(%s::float/d.df))>=%s
        order by score desc, t.problem_id limit %s""",
        (max(n, 2), list(terms(text)), kinds, kinds, not_from, n, min_shared, max(n, 2), min(min_score, 2.5 * math.log(max(n, 2))), k)).fetchall()

NAMED = re.compile(r'lefttosolve\.com/(?:biology/|cs/)?p/([A-Za-z0-9._-]+[A-Za-z0-9])|\b(oeis[- ]a\d{6}|A\d{6}|mo-\d+)\b', re.I)

def named(db, text, limit=5):
    """Problems the paper itself names, by their address or their OEIS or MathOverflow number. Claimed and solved
    ones count too: the point is to test whether the paper really answers what it names."""
    ids = []
    for url_id, short in NAMED.findall(text):
        pid = (url_id or short).replace(' ', '-')
        if re.fullmatch(r'[Aa]\d{6}', pid): pid = 'oeis-' + pid
        ids += [pid, pid.lower()]
    if not ids: return []
    return [r['id'] for r in db.execute('select id from problem where id=any(%s) limit %s', (list(dict.fromkeys(ids)), limit)).fetchall()]

def match_claim(db, sha, k=2):
    # a claim imported without its paper text cannot be judged here
    text = db.execute("select s.text from claim c join passage s on s.sha256=c.passage_sha256 where c.sha256=%s and s.text<>''", (sha,)).fetchone()
    if not text: return 0
    c = db.execute('select c.statement, c.kind, c.paper_id, p.title, p.topics from claim c join paper p on p.id=c.paper_id where c.sha256=%s', (sha,)).fetchone()
    if c['kind'] != 'result': return 0
    mathsy = any(t.split('.')[0] in ('math', 'cs', 'math-ph') for t in c['topics'])
    mathsy = mathsy or not c['topics']                      # Zenodo gives no topics, and much of it is mathematics
    found = candidates(db, c['title'] + ' ' + c['statement'], k, not_from=c['paper_id'], kinds=None if mathsy else ['paper', 'biology'])
    found = [{'problem_id': p, 'score': 1000.0} for p in named(db, text['text'])] + \
            [f for f in found if f['problem_id'] not in named(db, text['text'])]
    from .store import enqueue
    for f in found:
        enqueue(db, 'judge', f'{sha}:{f["problem_id"]}', {'claim_sha256': sha, 'problem_id': f['problem_id'], 'score': f['score']}, f['score'])
    return len(found)
