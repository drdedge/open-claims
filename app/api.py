"""HTTP API. Agents send X-Agent-Token and never see the database."""
import hmac, os
from contextlib import asynccontextmanager
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from . import db as database, store, match

@asynccontextmanager
async def lifespan(_):
    with database.connect() as db: database.migrate(db)
    yield

app = FastAPI(title='open-claims', lifespan=lifespan)

def agent(token: str):
    for pair in os.environ.get('AGENT_TOKENS', '').split(','):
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
        return [{**j, 'not_model': j['payload'].get('not_model'), 'inputs': store.inputs(db, j)} for j in jobs]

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
    agent(x_agent_token)
    with database.connect() as db:
        return db.execute('select * from event where seq>%s order by seq limit %s', (since, max(1, min(limit, 1000)))).fetchall()

@app.get('/links')
def links(status: str = 'accepted', topic: str = '', x_agent_token: str = Header('')):
    agent(x_agent_token)
    with database.connect() as db:
        return db.execute("""select l.id, l.status, l.relation, l.reason, c.statement, c.quote, s.level read, p.id paper, p.url paper_url, p.topics,
              pr.id problem, pr.url problem_url from link_status l join claim c on c.sha256=l.claim_sha256
              join passage s on s.sha256=c.passage_sha256
              join paper p on p.id=c.paper_id join problem pr on pr.id=l.problem_id
              where l.status=%s and (%s='' or %s=any(p.topics)) order by l.match_score desc limit 500""", (status, topic, topic)).fetchall()

@app.get('/stats')
def stats(x_agent_token: str = Header('')):
    agent(x_agent_token)
    with database.connect() as db:
        return {'model_usd_this_month': store.month_spend(db), 'jobs': db.execute('select kind,status,count(*) from job group by 1,2 order by 1,2').fetchall(),
                **{t: db.execute(f'select count(*) c from {t}').fetchone()['c'] for t in ('paper', 'claim', 'problem', 'link')}}

@app.get('/healthz')
def health():
    with database.connect() as db: db.execute('select 1')
    return {'ok': True}
