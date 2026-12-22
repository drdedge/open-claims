"""HTTP API. Agents send X-Agent-Token and never see the database."""
import hmac, os, pathlib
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
    raise HTTPException(401, 'unknown agent token')

@app.exception_handler(store.Refused)
def refused(_: Request, e: store.Refused): return JSONResponse({'error': str(e)}, status_code=e.status)

class Lease(BaseModel):
    kinds: list[str]
    n: int = Field(1, ge=1, le=50)
    seconds: int = Field(600, ge=30, le=3600)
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
    name = agent(x_agent_token)
    with database.connect() as db:
        jobs = store.lease(db, name, body.kinds, body.n, body.seconds)
        return [{**j, 'not_model': j['payload'].get('not_model'), 'inputs': store.inputs(db, j),
                 'instructions': PROMPTS[j['kind']][1], 'schema': PROMPTS[j['kind']][2]} for j in jobs]

@app.post('/jobs/{job_id}/heartbeat')
def heartbeat(job_id: int, body: Beat, x_agent_token: str = Header('')):
    agent(x_agent_token)
    with database.connect() as db: return {'expires_at': store.heartbeat(db, job_id, body.lease_token)}

@app.post('/jobs/{job_id}/result')
def result(job_id: int, body: Result, x_agent_token: str = Header('')):
    agent(x_agent_token)
    with database.connect() as db:
        store.add_spend(db, body.cost_usd)
        return store.complete(db, job_id, body.lease_token, body.result, body.model)

@app.post('/jobs/{job_id}/fail')
def failed(job_id: int, body: Failure, x_agent_token: str = Header('')):
    agent(x_agent_token)
    with database.connect() as db:
        store.add_spend(db, body.cost_usd)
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
      (select v.reason from link_check v where v.link_id=l.id order by v.id desc limit 1) check_reason
    from link_status l join claim c on c.sha256=l.claim_sha256 join passage s on s.sha256=c.passage_sha256
      join paper p on p.id=c.paper_id join problem pr on pr.id=l.problem_id"""

@app.get('/links')
def links(status: str = 'accepted', topic: str = '', limit: int = 500, offset: int = 0, x_agent_token: str = Header('')):
    return rows(x_agent_token, LINKS + """ where (%s='all' or l.status=%s) and (%s='' or %s=any(p.topics))
              order by l.match_score desc, l.id limit %s offset %s""", (status, status, topic, topic, *page(limit, offset)))

@app.get('/claims')
def claims(q: str = '', kind: str = '', paper: str = '', limit: int = 100, offset: int = 0, x_agent_token: str = Header('')):
    return rows(x_agent_token, """select c.sha256, c.kind, c.statement, c.quote, c.settles_by, c.reader_model, p.id paper, p.title paper_title,
          p.url paper_url, s.level read, (select k.verdict from claim_check k where k.claim_sha256=c.sha256 order by k.id desc limit 1) second_reader
        from claim c join paper p on p.id=c.paper_id join passage s on s.sha256=c.passage_sha256
        where (%s='' or c.statement ilike %s) and (%s='' or c.kind=%s) and (%s='' or p.id=%s)
        order by c.created_at desc, c.sha256 limit %s offset %s""", (q, like(q), kind, kind, paper, paper, *page(limit, offset)))

@app.get('/papers')
def papers(q: str = '', read: bool = False, limit: int = 100, offset: int = 0, x_agent_token: str = Header('')):
    """read=true lists only papers that have been queued for reading."""
    return rows(x_agent_token, """select p.id, p.source, p.title, p.date, p.licence, p.url, p.topics,
          (select count(*) from claim c where c.paper_id=p.id) claims,
          (select s.level from job j join passage s on s.sha256=j.payload->>'passage_sha256' where j.kind='extract' and j.payload->>'paper'=p.id limit 1) read,
          (select j.status from job j where j.kind='extract' and j.payload->>'paper'=p.id limit 1) extract_job
        from paper p where (%s='' or p.title ilike %s)
          and (not %s or p.id in (select payload->>'paper' from job where kind='extract'))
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
                **{t: q(f'select count(*) c from {t}')[0]['c'] for t in ('paper', 'claim', 'problem', 'link')},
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
