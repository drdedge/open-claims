"""Job queue and the rules for accepting results. Every write goes through here."""
import hashlib, json, os, re, secrets
from psycopg.types.json import Jsonb
from .match import add_problem
from .prompts import PROMPTS
from .audit import scan, family
from .datasets import describe

MAX_ATTEMPTS = 3

class Refused(Exception):
    """The result is not accepted. status is the HTTP status."""
    def __init__(self, msg, status=422): super().__init__(msg); self.status = status

def event(db, kind, ref, **data):
    db.execute('insert into event(kind,ref,data) values(%s,%s,%s)', (kind, str(ref), Jsonb(data)))

def enqueue(db, kind, key, payload, priority=0):
    r = db.execute('insert into job(kind,key,payload,priority) values(%s,%s,%s,%s) on conflict(kind,key) do nothing returning id',
                   (kind, key, Jsonb(payload), priority)).fetchone()
    return r and r['id']

OPEN_LICENCE = '(creativecommons|^cc[- 0])'

def lease(db, agent, kinds, n=1, seconds=600, open_only=False, model='', second_only=False):
    """A first check of a finding may go to any model, preferably not the one that made it. A second, independent
    check is offered only to a model from another company. A caller that does not say what it is gets neither.
    second_only takes only the independent checks, for the paid fallback model."""
    kinds = [k for k in kinds if k != 'disprove' or model]
    own = [r['detector'] for r in db.execute('select distinct detector from finding').fetchall() if model and family(r['detector']) == family(model)]
    token = secrets.token_hex(16)
    if month_spend(db) >= float(os.environ.get('MAX_MODEL_USD', '30')): return []   # the monthly stop
    with db.transaction():
        dead = db.execute("""update job set status='failed', error='lease expired too often' where status='leased' and expires_at<now()
              and attempts>=%s returning kind, payload->>'paper' paper""", (MAX_ATTEMPTS,)).fetchall()
        for d in dead:
            if d['kind'] in ('audit', 'extract'): set_state(db, d['paper'], 'failed', f"{d['kind']}: lease expired too often")
        check_turn = db.execute("select count(*) n from event where kind='leased' and data->>'agent'=%s", (agent,)).fetchone()['n'] % 2 == 1
        got = db.execute("""update job set status='leased', lease_token=%s, leased_by=%s, attempts=attempts+1,
              expires_at=now()+make_interval(secs=>%s)
            where id in (select id from job where kind=any(%s) and (status='queued' or (status='leased' and expires_at<now()))
                         and (not %s or payload->>'paper' in (select id from paper where lower(coalesce(licence,'')) ~ %s))
                         and (kind<>'disprove' or (payload->>'finding_id' in (select id::text from finding where status='unconfirmed'
                                  and (case when payload->>'independent' is null then detector<>%s else detector<>all(%s) end))
                              and (not %s or payload->>'independent' is not null)))
                         order by (kind='disprove') = %s desc, priority desc, id for update skip locked limit %s)
            returning id, kind, payload, lease_token, expires_at""", (token, agent, seconds, kinds, open_only, OPEN_LICENCE, model, own, second_only, check_turn, n)).fetchall()
        for j in got: event(db, 'leased', j['id'], agent=agent, model=model)
        return got

def month_spend(db):
    r = db.execute("select usd from spend where month=to_char(now(),'YYYY-MM')").fetchone()
    return r['usd'] if r else 0.0

def add_spend(db, usd):
    """Counted whether or not the answer is accepted: it was paid for either way."""
    need(0 <= usd <= 20, 'cost out of range')
    db.execute("insert into spend values(to_char(now(),'YYYY-MM'),%s) on conflict(month) do update set usd=spend.usd+excluded.usd", (usd,))

def heartbeat(db, job_id, token, seconds=600):
    r = db.execute("update job set expires_at=now()+make_interval(secs=>%s) where id=%s and lease_token=%s and status='leased' and expires_at>now() returning expires_at",
                   (seconds, job_id, token)).fetchone()
    if not r: raise Refused('lease is gone', 409)
    return r['expires_at']

def check(value, schema, where='result'):
    """The answer must have the shape that was asked for. Nothing else reaches the handlers."""
    kind = schema['type']
    if kind == 'object':
        need(isinstance(value, dict), where + ' must be an object')
        need(set(value) == set(schema['required']), f'{where} must have exactly: {", ".join(schema["required"])}')
        for k, v in value.items(): check(v, schema['properties'][k], k)
    elif kind == 'array':
        need(isinstance(value, list), where + ' must be a list')
        for v in value: check(v, schema['items'], where)
    else:
        need(isinstance(value, str) and '\x00' not in value and len(value) <= 4000, where + ' must be text of at most 4000 characters')
        need('enum' not in schema or value in schema['enum'], f'{where} must be one of {schema.get("enum")}')

def complete(db, job_id, token, result, model):
    """Accept one result, once, from the current lease holder."""
    with db.transaction():
        job = db.execute("select * from job where id=%s for update", (job_id,)).fetchone()
        if job and job['status'] == 'done' and job['lease_token'] == token: return {'already_saved': True}   # the reply was lost
        if not job or job['status'] != 'leased' or job['lease_token'] != token: raise Refused('not your lease', 409)
        if not model: raise Refused('model is required')
        check(result, PROMPTS[job['kind']][2])
        out = HANDLERS[job['kind']](db, job['payload'], result, model)
        db.execute("update job set status='done', result=%s, done_at=now() where id=%s", (Jsonb(result), job_id))
        event(db, job['kind'] + '_done', job_id, model=model, agent=job['leased_by'])
        return out

def fail(db, job_id, token, error):
    r = db.execute("""update job set status=case when attempts>=%s then 'failed' else 'queued' end, error=%s, lease_token=null
          where id=%s and lease_token=%s and status='leased' returning status, kind, payload->>'paper' paper""",
          (MAX_ATTEMPTS, error[:500], job_id, token)).fetchone()
    if not r: raise Refused('not your lease', 409)
    agent = db.execute('select leased_by from job where id=%s', (job_id,)).fetchone()['leased_by']
    event(db, 'failed', job_id, agent=agent, error=error[:300])
    if r['status'] == 'failed' and r['kind'] in ('audit', 'extract'): set_state(db, r['paper'], 'failed', f"{r['kind']}: {error}")
    return r['status']

STATES = ('collected', 'chosen', 'files_fetched', 'audited', 'extracted', 'linked')

def set_state(db, paper_id, state, reason=''):
    """Forward only, except that "failed" can follow anything and a later success clears it."""
    db.execute("""update paper set state=%s, state_reason=%s, state_at=now() where id=%s and state<>%s
          and (%s='failed' or state='failed' or coalesce(array_position(%s, state),0) < array_position(%s, %s))""",
          (state, reason[:300], paper_id, state, state, list(STATES), list(STATES), state))

def catch_up_states(db):
    """For papers that arrived already read, such as an imported run."""
    for state, where in (('extracted', 'select paper_id from claim'),
            ('linked', "select c.paper_id from claim c join link l on l.claim_sha256=c.sha256 where l.relation in ('solves','disproves','weaker')")):
        db.execute(f"""update paper set state=%s, state_at=now() where id in ({where})
              and coalesce(array_position(%s, state),0) < array_position(%s, %s)""", (state, list(STATES), list(STATES), state))

def need(cond, msg):
    if not cond: raise Refused(msg)

def locate(quote, text):
    """(quote as it stands in the text, start, end) in UTF-8 bytes, or None. PDF text breaks lines anywhere,
    so any run of spaces or newlines may stand for another."""
    if quote not in text:
        m = re.search(r'\s+'.join(map(re.escape, quote.split())), text) if quote.split() else None
        if m: quote = m.group(0)
    raw, q = text.encode(), quote.encode()
    start = raw.find(q)
    return None if start < 0 or not q else (quote, start, start + len(q))

def add_finding(db, paper_id, passage_sha, at, category, severity, explanation, detector):
    quote, start, end = at or ('', None, None)
    db.execute("""insert into finding(paper_id,passage_sha256,start_byte,end_byte,quote,category,severity,explanation,detector)
                  values(%s,%s,%s,%s,%s,%s,%s,%s,%s) on conflict do nothing""",
               (paper_id, passage_sha, start, end, quote, category, severity, explanation, detector))

NEEDS_SCRIPT = ('numbers_disagree', 'arithmetic_or_statistics')
SERIOUS = ('changes_outcome', 'undermines_key_figure')      # the only levels anyone is shown

def on_audit(db, p, result, model):
    found = result['findings']
    need(len(found) <= 8, 'at most 8 findings')
    text = db.execute('select text from passage where sha256=%s', (p['passage_sha256'],)).fetchone()['text']
    rejected = 0
    ran = lambda name, outcome: db.execute("""insert into audit_run(paper_id,check_name,outcome) values(%s,%s,%s)
              on conflict(paper_id,check_name) do update set outcome=excluded.outcome, created_at=now()""", (p['paper'], name, outcome))
    for x in found:
        at = locate(x['quote'], text) if len(x['quote'].split()) >= 5 else None
        if not at: rejected += 1; event(db, 'quote_rejected', p['paper'], quote=x['quote'][:200], model=model); continue
        if x['category'] in NEEDS_SCRIPT and not x['script'].strip():
            rejected += 1; event(db, 'no_script', p['paper'], quote=x['quote'][:200], model=model); continue
        add_finding(db, p['paper'], p['passage_sha256'], at, x['category'], x['severity'], x['explanation'], model)
        db.execute('update finding set script=%s where paper_id=%s and detector=%s and category=%s and explanation=%s',
                   (x['script'] or None, p['paper'], model, x['category'], x['explanation']))
    for category, severity, quote, explanation in scan(text):
        add_finding(db, p['paper'], p['passage_sha256'], locate(quote, text) if quote else None, category, severity, explanation, 'science-audit')
    level = db.execute('select level from passage where sha256=%s', (p['passage_sha256'],)).fetchone()['level']
    ran('text_scanners', 'ran'); ran('model_reading', f'ran on {level} ({model})')
    for name in ('source_data_files', 'figures', 'code_and_data'):      # keep what the loader found about the files
        db.execute("insert into audit_run(paper_id,check_name,outcome) values(%s,%s,'not run') on conflict do nothing", (p['paper'], name))
    for f in db.execute("select id from finding where paper_id=%s and status='unconfirmed' and detector<>'science-audit-files'", (p['paper'],)).fetchall():
        enqueue(db, 'disprove', str(f['id']), {**p, 'finding_id': f['id']}, 0)
    job = db.execute("select priority from job where kind='audit' and payload->>'paper'=%s", (p['paper'],)).fetchone()
    set_state(db, p['paper'], 'audited')
    enqueue(db, 'extract', p['passage_sha256'] + ':' + PROMPTS['extract'][0], p, job['priority'] if job else 0)      # facts come after the audit
    return {'findings': len(found) - rejected, 'rejected': rejected}

def add_claim(db, paper_id, passage_sha, text, c, model, prompt):
    """Store a claim only if its quote is literally in the passage. Offsets are computed here, in UTF-8 bytes."""
    need(c.get('quote') and c.get('statement'), 'empty quote or statement')
    if len(c['quote'].split()) < 5: event(db, 'quote_rejected', paper_id, quote=c['quote'][:200], model=model); return None
    at = locate(c['quote'], text)
    if not at: event(db, 'quote_rejected', paper_id, quote=c['quote'][:200], model=model); return None
    quote, start, end = at
    need(c.get('kind') in ('result', 'open_question'), 'bad kind')
    need(c.get('settles_by') in ('proof', 'computation', 'experiment'), 'bad settles_by')
    rec = {'paper': paper_id, 'passage_sha256': passage_sha, 'start': start, 'end': end, 'kind': c['kind']}
    sha = hashlib.sha256(json.dumps(rec, sort_keys=True).encode()).hexdigest()
    r = db.execute("""insert into claim(sha256,paper_id,passage_sha256,start_byte,end_byte,quote,kind,statement,settles_by,reader_model,reader_prompt)
          values(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) on conflict do nothing returning sha256""",
          (sha, paper_id, passage_sha, start, end, quote, c['kind'], c['statement'], c['settles_by'], model, prompt)).fetchone()
    if r and c['kind'] == 'open_question':       # a question a paper leaves open is something later papers can answer
        p = db.execute('select url, topics from paper where id=%s', (paper_id,)).fetchone()
        add_problem(db, 'q:' + sha[:16], 'paper', c['statement'][:300], c['statement'] + '\n\nQuoted: ' + quote, p['topics'], p['url'] or '', False)
    return r and sha

def on_extract(db, p, result, model):
    claims = result.get('claims')
    need(isinstance(claims, list) and len(claims) <= 5, 'claims must be a list of at most 5')
    text = db.execute('select text from passage where sha256=%s', (p['passage_sha256'],)).fetchone()['text']
    shas = [add_claim(db, p['paper'], p['passage_sha256'], text, c, model, PROMPTS['extract'][0]) for c in claims]
    from .match import match_claim
    for sha in filter(None, shas): match_claim(db, sha)
    set_state(db, p['paper'], 'extracted')
    return {'claims': [s for s in shas if s], 'rejected': sum(s is None for s in shas)}

def on_judge(db, p, result, model):
    rel = result.get('relation')
    need(rel in ('solves', 'disproves', 'weaker', 'mentions', 'unrelated'), 'bad relation')
    r = db.execute("""insert into link(claim_sha256,problem_id,relation,reason,judge_model,match_score) values(%s,%s,%s,%s,%s,%s)
          on conflict(claim_sha256,problem_id) do nothing returning id""",
          (p['claim_sha256'], p['problem_id'], rel, str(result.get('reason', ''))[:2000], model, p['score'])).fetchone()
    if r and rel in ('solves', 'disproves', 'weaker'):
        set_state(db, db.execute('select paper_id from claim where sha256=%s', (p['claim_sha256'],)).fetchone()['paper_id'], 'linked')
        reader = db.execute('select reader_model from claim where sha256=%s', (p['claim_sha256'],)).fetchone()['reader_model']
        enqueue(db, 'confirm', p['claim_sha256'], {'claim_sha256': p['claim_sha256'], 'not_model': reader}, p['score'])
        enqueue(db, 'verify', str(r['id']), {'link_id': r['id'], 'not_model': model}, p['score'])
    return {'link': r and r['id']}

def on_confirm(db, p, result, model):
    need(result.get('verdict') in ('stated', 'not_stated', 'stated_differently'), 'bad verdict')
    need(model != p['not_model'], 'the second reader must be a different model from the first')
    db.execute('insert into claim_check(claim_sha256,verdict,reader_model,reader_prompt) values(%s,%s,%s,%s)',
               (p['claim_sha256'], result['verdict'], model, 'confirm-v1'))
    return {}

def on_verify(db, p, result, model):
    need(result.get('verdict') in ('agree', 'reject'), 'bad verdict')
    need(model != p['not_model'], 'verifier must be a different model from the judge')
    db.execute('insert into link_check(link_id,verdict,reason,model) values(%s,%s,%s,%s)',
               (p['link_id'], result['verdict'], str(result.get('reason', ''))[:2000], model))
    return {}

def on_disprove(db, p, result, model):
    verdict = result.get('verdict')
    need(verdict in ('stands', 'disproved', 'cannot_tell'), 'bad verdict')
    level = result.get('level')
    need(level in SERIOUS + ('minor',), 'bad level')
    f = db.execute('select detector, severity from finding where id=%s', (p['finding_id'],)).fetchone()
    if family(model) == family(f['detector']):
        need(not p.get('independent'), 'this check needs a model from a different company than the one that made the finding')
        reason = str(result.get('reason', ''))[:2000]
        db.execute('update finding set same_family_verdict=%s, same_family_checker=%s, same_family_reason=%s, same_family_level=%s, status=%s where id=%s',
                   (verdict, model, reason, level, 'unconfirmed', p['finding_id']))       # recorded only, until this check is measured
        if verdict == 'stands' and level in SERIOUS:      # only serious survivors are worth a second company's model
            enqueue(db, 'disprove', f"{p['finding_id']}:independent", {**p, 'independent': True}, 0)
        return {}
    status = {'stands': 'confirmed', 'disproved': 'dismissed'}.get(verdict, 'unconfirmed')
    db.execute('update finding set status=%s, checker=%s, check_reason=%s, level=%s where id=%s',
               (status, model, str(result.get('reason', ''))[:2000], level, p['finding_id']))
    return {}

HANDLERS = {'audit': on_audit, 'disprove': on_disprove, 'extract': on_extract, 'judge': on_judge, 'confirm': on_confirm, 'verify': on_verify}

def inputs(db, job):
    """What the agent is shown. A confirm reader never sees the first reader's reasoning."""
    k, p = job['kind'], job['payload']
    one = lambda q, *a: db.execute(q, a).fetchone()
    def linked():
        found = db.execute('select * from dataset where paper_id=%s order by url', (p['paper'],)).fetchall()
        return {'files': describe(found)} if found else {}
    if k in ('audit', 'extract'):
        return {'passage': one('select text from passage where sha256=%s', p['passage_sha256'])['text'], **(linked() if k == 'audit' else {})}
    if k == 'disprove':
        f = one('select f.quote, f.explanation, f.script, f.script_outcome, f.script_output, s.text from finding f join passage s on s.sha256=f.passage_sha256 where f.id=%s', p['finding_id'])
        finding = f['explanation']
        if f['script_outcome']:     # the checker sees what was run, so that a script which only prints its claim is noticed
            finding += (f"\n\nThe reader's script, run with no network ({f['script_outcome']}):\n{f['script']}\n"
                        f"It printed:\n{f['script_output']}\nCheck that the numbers in it are the paper's and that it computes them rather than assert the answer.")
        return {'passage': f['text'], 'quote': f['quote'], 'finding': finding, **linked()}
    if k == 'confirm':
        r = one('select c.statement, s.text from claim c join passage s on s.sha256=c.passage_sha256 where c.sha256=%s', p['claim_sha256'])
        return {'passage': r['text'], 'claim': r['statement']}
    if k == 'judge':
        c = one('select c.statement, c.quote, s.text from claim c join passage s on s.sha256=c.passage_sha256 where c.sha256=%s', p['claim_sha256'])
        pr = one('select title, text from problem where id=%s', p['problem_id'])
    else:
        l = one('select l.*, c.statement, c.quote, s.text, pr.title, pr.text as ptext from link l join claim c on c.sha256=l.claim_sha256 '
                'join passage s on s.sha256=c.passage_sha256 join problem pr on pr.id=l.problem_id where l.id=%s', p['link_id'])
        c, pr = l, {'title': l['title'], 'text': l['ptext']}
    out = {'passage': c['text'], 'claim': c['statement'], 'quote': c['quote'], 'problem_title': pr['title'], 'problem': pr['text']}
    if k == 'verify': out['relation'] = c['relation']
    return out
