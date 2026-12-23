"""HTTP API. Agents send X-Agent-Token and never see the database."""
import hmac, os, pathlib, time
from contextlib import asynccontextmanager
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field
from . import db as database, store
from .prompts import PROMPTS

@asynccontextmanager
async def lifespan(_):
    with database.connect() as db: database.migrate(db)
    yield

app = FastAPI(title='open-claims', lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

def agent(token: str, read=False):
    """AGENT_TOKENS may write. READ_TOKENS may only look. Both are "name:secret,name:secret"."""
    for pair in os.environ.get('AGENT_TOKENS', '').split(',') + (os.environ.get('READ_TOKENS', '').split(',') if read else []):
        name, _, secret = pair.partition(':')
        if secret and hmac.compare_digest(secret.encode(), token.encode()): return name
    if read and contributor(token): return contributor(token)
    raise HTTPException(401, 'unknown agent token')

CONTRIB_KINDS, CONTRIB_OPEN, CONTRIB_DAILY = {'audit', 'disprove', 'extract'}, 3, 200

def contributor(token):
    """CONTRIB_TOKENS are for outsiders: audit and extract jobs on openly licensed papers only, a few at a time,
    a daily cap, and nothing they say about money counts. Returns "contrib:name" or None."""
    for pair in os.environ.get('CONTRIB_TOKENS', '').split(','):
        name, _, secret = pair.partition(':')
        if secret and hmac.compare_digest(secret.encode(), token.encode()): return 'contrib:' + name

def daily_limit(name):
    """CONTRIB_DAILY_LIMITS="name:600" raises the cap for a contributor the operator trusts. Everyone else keeps the default."""
    for pair in os.environ.get('CONTRIB_DAILY_LIMITS', '').split(','):
        who, _, n = pair.partition(':')
        if n.isdigit() and 'contrib:' + who == name: return int(n)
    return CONTRIB_DAILY

def worker_or_contributor(token):
    return contributor(token) or agent(token)

@app.exception_handler(store.Refused)
def refused(_: Request, e: store.Refused): return JSONResponse({'error': str(e)}, status_code=e.status)

class Lease(BaseModel):
    kinds: list[str]
    n: int = Field(1, ge=1, le=50)
    seconds: int = Field(600, ge=30, le=3600)
    model: str = Field('', max_length=80)
    second_only: bool = False
class Beat(BaseModel):
    lease_token: str
class Result(BaseModel):
    lease_token: str
    model: str
    result: dict
    cost_usd: float = Field(0, ge=0, le=20)
class Failure(BaseModel):
    lease_token: str
    error: str
    cost_usd: float = Field(0, ge=0, le=20)

@app.post('/jobs/lease')
def lease(body: Lease, x_agent_token: str = Header('')):
    name = worker_or_contributor(x_agent_token)
    outsider = name.startswith('contrib:')
    if outsider and not set(body.kinds) <= CONTRIB_KINDS: raise HTTPException(403, 'a contributor token takes audit, disprove and extract jobs only')
    with database.connect() as db, db.transaction():
        if outsider:      # one at a time per contributor, or parallel requests all pass the count
            db.execute('select pg_advisory_xact_lock(hashtext(%s))', (name,))
            held = db.execute("""select count(*) filter (where status='leased' and expires_at>now()) holding,
                  count(*) filter (where status='done' and done_at>now()-interval '1 day') today from job where leased_by=%s""", (name,)).fetchone()
            if held['holding'] >= CONTRIB_OPEN or held['today'] >= daily_limit(name):
                raise HTTPException(429, f'contributor limit: {CONTRIB_OPEN} jobs held at once, {daily_limit(name)} finished a day')
        jobs = store.lease(db, name, body.kinds, 1 if outsider else body.n, body.seconds, open_only=outsider, model=body.model, second_only=body.second_only)
        return [{**j, 'not_model': j['payload'].get('not_model'), 'inputs': store.inputs(db, j),
                 'instructions': PROMPTS[j['kind']][1], 'schema': PROMPTS[j['kind']][2]} for j in jobs]

@app.post('/jobs/{job_id}/heartbeat')
def heartbeat(job_id: int, body: Beat, x_agent_token: str = Header('')):
    worker_or_contributor(x_agent_token)
    with database.connect() as db: return {'expires_at': store.heartbeat(db, job_id, body.lease_token)}

@app.post('/jobs/{job_id}/result')
def result(job_id: int, body: Result, x_agent_token: str = Header('')):
    name = worker_or_contributor(x_agent_token)
    with database.connect() as db:
        if not name.startswith('contrib:'): store.add_spend(db, body.cost_usd)
        try: return store.complete(db, job_id, body.lease_token, body.result, body.model)
        except store.Refused as e:        # noted outside the transaction that was just rolled back
            store.event(db, 'refused', job_id, agent=name, model=body.model, error=str(e)[:300])
            if e.status == 422:      # give the job back with the reason on it; the attempt still counts
                try: store.fail(db, job_id, body.lease_token, 'refused: ' + str(e))
                except store.Refused: pass
            raise

@app.post('/jobs/{job_id}/fail')
def failed(job_id: int, body: Failure, x_agent_token: str = Header('')):
    name = worker_or_contributor(x_agent_token)
    with database.connect() as db:
        if not name.startswith('contrib:'): store.add_spend(db, body.cost_usd)
        return {'status': store.fail(db, job_id, body.lease_token, body.error)}

@app.get('/changes')
def changes(since: int = 0, limit: int = 500, x_agent_token: str = Header('')):
    agent(x_agent_token, read=True)
    with database.connect() as db:
        return db.execute('select * from event where seq>%s order by seq limit %s', (since, max(1, min(limit, 1000)))).fetchall()

def rows(token, sql, args=()):
    agent(token, read=True)
    with database.connect() as db: return db.execute(sql, args).fetchall()

def page(limit, offset): return (max(1, min(limit, 500)), max(0, offset))
def like(q): return '%' + q.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_') + '%'

# Full paper text is never served: quotes, statements and links only.
LINKS = """select l.id, l.status, l.relation, l.reason, l.judge_model, c.statement, c.quote, s.level read, p.id paper, p.title paper_title,
      p.url paper_url, p.topics, pr.id problem, pr.kind problem_kind, pr.title problem_title, pr.url problem_url,
      (select count(*) from finding f where f.paper_id=p.id and f.level in ('changes_outcome','undermines_key_figure') and f.status='confirmed'
        and (f.category not in ('numbers_disagree','arithmetic_or_statistics') or f.detector like 'science-audit%%' or f.script_outcome='ran')) audit_findings,
      (select v.reason from link_check v where v.link_id=l.id order by v.id desc limit 1) check_reason
    from link_status l join claim c on c.sha256=l.claim_sha256 join passage s on s.sha256=c.passage_sha256
      join paper p on p.id=c.paper_id join problem pr on pr.id=l.problem_id"""

@app.get('/links')
def links(status: str = 'accepted', topic: str = '', limit: int = 500, offset: int = 0, x_agent_token: str = Header('')):
    return rows(x_agent_token, LINKS + """ where (%s='all' or l.status=%s) and (%s='' or %s=any(p.topics))
              order by l.match_score desc, l.id limit %s offset %s""", (status, status, topic, topic, *page(limit, offset)))

@app.get('/claims')
def claims(q: str = '', kind: str = '', paper: str = '', limit: int = 100, offset: int = 0, x_agent_token: str = Header('')):
    """audit: findings on the claim's paper that were not disproved; "near" means within 3000 bytes of the claim.
    Outside contributors see none of them."""
    return rows(x_agent_token, """select c.sha256, c.kind, c.statement, c.quote, c.settles_by, c.reader_model, p.id paper, p.title paper_title,
          p.url paper_url, s.level read,
          (select coalesce(json_agg(json_build_object('severity', f.severity, 'category', f.category, 'explanation', f.explanation,
              'by', f.detector, 'status', f.status, 'same_family_check', f.same_family_verdict, 'near', f.passage_sha256=c.passage_sha256 and f.start_byte is not null
                  and f.start_byte < c.end_byte+3000 and f.end_byte > c.start_byte-3000) order by f.id), '[]') from finding f where f.paper_id=p.id and f.status<>'dismissed' and not %s) audit,
          (select k.verdict from claim_check k where k.claim_sha256=c.sha256 order by k.id desc limit 1) second_reader
        from claim c join paper p on p.id=c.paper_id join passage s on s.sha256=c.passage_sha256
        where (%s='' or c.statement ilike %s) and (%s='' or c.kind=%s) and (%s='' or p.id=%s)
        order by c.created_at desc, c.sha256 limit %s offset %s""", (bool(contributor(x_agent_token)), q, like(q), kind, kind, paper, paper, *page(limit, offset)))

@app.get('/activity')
def activity(x_agent_token: str = Header('')):
    """Who has been doing what: per contributor jobs held, done, failed and refused, when last seen and with which
    models; and the last 100 jobs touched, with how many findings or claims each gave. Never any token."""
    agent(x_agent_token, read=True)
    if contributor(x_agent_token): raise HTTPException(403, 'not for contributor tokens')
    with database.connect() as db:
        q = lambda sql: db.execute(sql).fetchall()
        return {'contributors': q("""select e.agent, max(e.at)::text last_seen,
                    count(*) filter (where e.kind='leased') leased, count(*) filter (where e.kind='failed') failed,
                    count(*) filter (where e.kind='refused') refused,
                    (select count(*) from job j where j.leased_by=e.agent and j.status='done') done,
                    (select count(*) from job j where j.leased_by=e.agent and j.status='leased' and j.expires_at>now()) holding,
                    array_remove(array_agg(distinct nullif(e.model,'')), null) models
                  from (select at, case when kind like '%%\\_done' then 'done' else kind end kind,
                          data->>'agent' agent, coalesce(data->>'model','') model from event) e
                  where e.agent is not null group by e.agent order by 2 desc"""),
                'queue': q('select kind, status, count(*) n from job group by 1,2 order by 1,2'),
                'jobs': q("""select id, kind, status, attempts, leased_by agent, error,
                    (select data->>'model' from event e where e.kind=j.kind||'_done' and e.ref=j.id::text limit 1) model,
                    coalesce(jsonb_array_length(result->'findings'), jsonb_array_length(result->'claims')) items,
                    result->>'verdict' verdict,
                    (select data->>'error' from event e where e.kind='refused' and e.ref=j.id::text order by seq desc limit 1) last_refusal
                  from job j where leased_by is not null order by coalesce(done_at, expires_at) desc nulls last limit 100""")}

_pipeline = {'at': 0.0, 'body': None}

@app.get('/pipeline')
def pipeline(x_agent_token: str = Header('')):
    """The stream from each source: its own total, our papers by current state, how many are audited, findings by
    severity (confirmed and unconfirmed apart), and how many papers reached each state on each day. Cached 60 s."""
    agent(x_agent_token, read=True)
    if time.time() - _pipeline['at'] < 60: return _pipeline['body']
    with database.connect() as db:
        q = lambda sql: db.execute(sql).fetchall()
        sources = {}
        def of(name):
            return sources.setdefault(name, {'source': name, 'source_total': None, 'total_as_of': None, 'total_note': '', 'records': 0,
                'states': dict.fromkeys(store.STATES + ('failed',), 0), 'failed_reasons': {}, 'audited': 0, 'audited_pct': 0.0,
                'findings': {s: dict.fromkeys(('high', 'medium', 'low'), 0) for s in ('confirmed', 'unconfirmed', 'dismissed')},
                'claims': 0, 'links_accepted': 0})
        for r in q('select source, state, count(*) n from paper group by 1,2'): of(r['source'])['states'][r['state']] = r['n']; of(r['source'])['records'] += r['n']
        for r in q("select source, split_part(state_reason,':',1) why, count(*) n from paper where state='failed' group by 1,2"): of(r['source'])['failed_reasons'][r['why']] = r['n']
        for r in q('select * from source_total'): of(r['source']).update(source_total=r['total'], total_as_of=str(r['as_of']), total_note=r['note'])
        for r in q("""select p.source, count(distinct p.id) n from paper p join audit_run a on a.paper_id=p.id and a.check_name='model_reading'
                       group by 1"""): of(r['source'])['audited'] = r['n']
        for r in q('select p.source, f.status, f.severity, count(*) n from finding f join paper p on p.id=f.paper_id group by 1,2,3'):
            of(r['source'])['findings'][r['status']][r['severity']] = r['n']
        for r in q('select p.source, count(*) n from claim c join paper p on p.id=c.paper_id group by 1'): of(r['source'])['claims'] = r['n']
        for r in q("""select p.source, count(*) n from link_status s join claim c on c.sha256=s.claim_sha256 join paper p on p.id=c.paper_id
                       where s.status='accepted' group by 1"""): of(r['source'])['links_accepted'] = r['n']
        for s in sources.values(): s['audited_pct'] = round(100 * s['audited'] / s['records'], 1) if s['records'] else 0.0
        flow = q("""select s.at::date::text as day, p.source, s.state, count(*) n from paper_state s join paper p on p.id=s.paper_id
                    where s.at > now() - interval '30 days' group by 1,2,3 order by 1,2,3""")
        as_of = q('select now()::text t')[0]['t']
    _pipeline.update(at=time.time(), body={'as_of': as_of, 'states': list(store.STATES) + ['failed'],
                                            'sources': sorted(sources.values(), key=lambda s: -s['records']), 'flow': flow})
    return _pipeline['body']

@app.get('/papers')
def papers(q: str = '', read: bool = False, limit: int = 100, offset: int = 0, x_agent_token: str = Header('')):
    """read=true lists only papers that have been queued for reading."""
    return rows(x_agent_token, """select p.id, p.source, p.title, p.date, p.licence, p.url, p.topics,
          (select count(*) from claim c where c.paper_id=p.id) claims,
          (select s.level from job j join passage s on s.sha256=j.payload->>'passage_sha256' where j.kind in ('audit','extract') and j.payload->>'paper'=p.id limit 1) read,
          (select j.status from job j where j.kind='audit' and j.payload->>'paper'=p.id limit 1) audit_job,
          (select count(*) from finding f where f.paper_id=p.id and f.status='confirmed') confirmed_findings,
          (select json_object_agg(r.check_name, r.outcome) from audit_run r where r.paper_id=p.id) checks,
          (select j.status from job j where j.kind='extract' and j.payload->>'paper'=p.id limit 1) extract_job
        from paper p where (%s='' or p.title ilike %s)
          and (not %s or p.id in (select payload->>'paper' from job where kind in ('audit','extract')))
        order by claims desc, p.date desc nulls last, p.id limit %s offset %s""", (q, like(q), read, *page(limit, offset)))

@app.get('/problems')
def problems(q: str = '', kind: str = '', linked: bool = False, limit: int = 100, offset: int = 0, x_agent_token: str = Header('')):
    return rows(x_agent_token, """select p.id, p.kind, p.title, p.url, p.solved, (select count(*) from link l where l.problem_id=p.id) links
        from problem p where (%s='' or p.title ilike %s) and (%s='' or p.kind=%s)
          and (not %s or exists(select 1 from link l where l.problem_id=p.id))
        order by links desc, p.id limit %s offset %s""", (q, like(q), kind, kind, linked, *page(limit, offset)))

@app.get('/stats')
def stats(x_agent_token: str = Header('')):
    agent(x_agent_token, read=True)
    with database.connect() as db:
        q = lambda sql: db.execute(sql).fetchall()
        return {'model_usd_this_month': store.month_spend(db), 'jobs': q('select kind,status,count(*) from job group by 1,2 order by 1,2'),
                **{t: q(f'select count(*) c from {t}')[0]['c'] for t in ('paper', 'claim', 'problem', 'link', 'finding')},
                'papers_by_source': q('select source, count(*) from paper group by 1 order by 2 desc'),
                'read_by_level': q("""select s.level, count(*) from job j join passage s on s.sha256=j.payload->>'passage_sha256'
                      where j.kind='extract' and j.status='done' group by 1 order by 1"""),
                'claims_by_kind': q('select kind, count(*) from claim group by 1 order by 1'),
                'second_reader': q('select verdict, count(*) from claim_check group by 1 order by 1'),
                'links_by_status': q('select status, count(*) from link_status group by 1 order by 1'),
                'quotes_refused': q("select count(*) c from event where kind='quote_rejected'")[0]['c']}

ROOT = pathlib.Path(__file__).resolve().parent.parent

@app.get('/')
def dashboard():
    return FileResponse(ROOT / 'web' / 'index.html', headers={'Content-Security-Policy':
        "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; connect-src 'self'; base-uri 'none'; form-action 'none'"})

@app.get('/agents.txt')
def agents(): return FileResponse(ROOT / 'AGENTS.md', media_type='text/plain; charset=utf-8')

@app.get('/healthz')
def health():
    with database.connect() as db: db.execute('select 1')
    return {'ok': True}
