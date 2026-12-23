"""Needs a throwaway Postgres in TEST_DATABASE_URL (its public schema is dropped)."""
import json, os, sqlite3, concurrent.futures as cf
import pytest
from fastapi.testclient import TestClient

os.environ['DATABASE_URL'] = os.environ['TEST_DATABASE_URL']
os.environ['AGENT_TOKENS'] = 'a1:secret'
from app import db as database, store, match
from app.api import app
from loaders import load
from worker.worker import run
import review

H = {'X-Agent-Token': 'secret'}
ABSTRACT = 'We prove that every ell-graph is a suppressor of selection for the Birth-death Moran process.'

@pytest.fixture
def db(tmp_path):
    with database.connect() as c:
        c.execute('drop schema public cascade; create schema public'); database.migrate(c)
        load.add_problem(c, 'p1', 'biology', 'Are all ell-graphs suppressors of selection for the Birth-death Moran process?',
                         'Prove every ell-graph on 2n+2 vertices is a suppressor of selection.', [], 'https://example/p1', False)
        for i in range(30):
            load.add_problem(c, f'x{i}', 'open', f'Unrelated zeta{i} topic', f'lattice{i} gadget{i}', [], 'https://example/x', False)
        match.rebuild_df(c)
        s = sqlite3.connect(tmp_path / 'pool.sqlite')
        s.execute('create table item(source text,id text,doi text,title text,abstract text,date text,licence text,url text,arxiv_cat text,oa_topic text)')
        s.execute('insert into item values(?,?,?,?,?,?,?,?,?,?)', ('arxiv', '2611.1', None, 'Moran suppressors', ABSTRACT, '2026-12-01', None, 'https://arxiv.org/abs/2611.1', 'q-bio.PE math.PR', None))
        s.commit(); s.close()
        assert load.load_pool(c, str(tmp_path / 'pool.sqlite')) == 1
        assert load.load_pool(c, str(tmp_path / 'pool.sqlite')) == 0      # safe to repeat
        full = ABSTRACT + '\n\nTheorem 1. ' + ABSTRACT
        assert load.enqueue_reading(c, check=lambda doi: None, files=lambda u, k: ('not run', []), linked=lambda t, k: [], get=lambda i, s: full) == 1 and load.enqueue_reading(c, check=lambda doi: None, files=lambda u, k: ('not run', []), linked=lambda t, k: [], get=lambda i, s: full) == 0
        run(['audit'], 1, 1, lambda k, i: ({'findings': []}, 'm-audit', 0, None), client_call(TestClient(app)))
        yield c

def fake(models):
    def answer(kind, i):
        out = {'extract': {'claims': [{'quote': 'every ell-graph is a suppressor of selection', 'kind': 'result', 'settles_by': 'proof',
                                       'statement': 'Every ell-graph is a suppressor of selection for the Birth-death Moran process.'},
                                      {'quote': 'words that are not there', 'kind': 'result', 'settles_by': 'proof', 'statement': 'made up'}]},
               'judge': {'relation': 'solves', 'reason': 'same statement'}, 'confirm': {'verdict': 'stated'},
               'verify': {'verdict': 'agree', 'reason': 'ok'}}[kind]
        return out, models[kind], 0.001, None
    return answer

def client_call(client):
    def call(path, body):
        r = client.post(path, json=body, headers=H); r.raise_for_status(); return r.json()
    return call

def test_end_to_end(db, tmp_path):
    c = TestClient(app)
    run(['extract', 'judge', 'confirm', 'verify'], 20, 1, fake({'extract': 'm-small', 'judge': 'm-mid', 'confirm': 'm-mid', 'verify': 'm-big'}), client_call(c))
    links = c.get('/links', headers=H).json()
    assert [(l['problem'], l['relation']) for l in links] == [('p1', 'solves')]
    assert c.get('/links?topic=math.PR', headers=H).json() and not c.get('/links?topic=cs.AI', headers=H).json()
    claim = db.execute('select * from claim').fetchall()
    assert len(claim) == 1                                             # the invented quote was refused
    text = db.execute("select text from passage where level='full'").fetchone()['text'].encode()
    assert text[claim[0]['start_byte']:claim[0]['end_byte']].decode() == claim[0]['quote']
    with open(tmp_path / 's.csv', 'w') as f: assert review.export(db, out=f) == 1
    p = tmp_path / 's.csv'; lines = p.read_text().splitlines(); lines[1] = lines[1].rstrip(',') + ',y,'
    p.write_text('\n'.join(lines))
    assert review.import_(db, p) == {'n': 1, 'ok': 1}

def test_abstract_only_is_never_accepted(db):
    c = TestClient(app)
    db.execute("update passage set level='abstract'")
    run(['extract', 'judge', 'confirm', 'verify'], 20, 1, fake({'extract': 'm-small', 'judge': 'm-mid', 'confirm': 'm-mid', 'verify': 'm-big'}), client_call(c))
    assert c.get('/links', headers=H).json() == []
    assert [l['read'] for l in c.get('/links?status=abstract_only', headers=H).json()] == ['abstract']

def test_purge_keeps_only_open_licences(db):
    c = TestClient(app)
    assert load.purge(db) == 0                                         # work still queued
    run(['extract', 'judge', 'confirm', 'verify'], 20, 1, fake({'extract': 'm-small', 'judge': 'm-mid', 'confirm': 'm-mid', 'verify': 'm-big'}), client_call(c))
    db.execute("update paper set licence='http://creativecommons.org/licenses/by/4.0/'")
    assert load.purge(db) == 0
    db.execute("update paper set licence='http://arxiv.org/licenses/nonexclusive-distrib/1.0/'")
    assert load.purge(db) == 1 and c.get('/links', headers=H).json()

def test_export_holds_no_text_and_loads_elsewhere(db, tmp_path):
    from app import transfer
    c = TestClient(app)
    run(['extract', 'judge', 'confirm', 'verify'], 20, 1, fake({'extract': 'm-small', 'judge': 'm-mid', 'confirm': 'm-mid', 'verify': 'm-big'}), client_call(c))
    path = tmp_path / 'r.json.gz'
    transfer.export(db, path)
    import gzip
    assert 'Theorem 1.' not in gzip.open(path, 'rt').read()
    db.execute('drop schema public cascade; create schema public'); database.migrate(db)
    db.execute('alter sequence link_id_seq restart with 50')       # as if another saved run had got there first
    transfer.import_(db, path)
    again = transfer.import_(db, path)
    assert again['claim'] == again['link'] == again['link_check'] == again['claim_check'] == 0
    assert [(l['problem'], l['status']) for l in c.get('/links', headers=H).json()] == [('p1', 'accepted')]

def test_same_model_cannot_confirm_and_shapes_are_checked(db):
    c = TestClient(app)
    for bad in ({'claims': ['x']}, {'claims': [{'quote': 5, 'kind': 'result', 'settles_by': 'proof', 'statement': 's'}]}, {'claims': [], 'extra': 1}):
        j = c.post('/jobs/lease', json={'kinds': ['extract']}, headers=H).json()[0]
        r = c.post(f'/jobs/{j["id"]}/result', json={'lease_token': j['lease_token'], 'model': 'm', 'result': bad}, headers=H)
        assert r.status_code == 422, bad
        db.execute('update job set attempts=0')
    run(['extract', 'judge'], 10, 1, fake({'extract': 'm-small', 'judge': 'm-mid'}), client_call(c))
    j = c.post('/jobs/lease', json={'kinds': ['confirm']}, headers=H).json()[0]
    r = c.post(f'/jobs/{j["id"]}/result', json={'lease_token': j['lease_token'], 'model': 'm-small', 'result': {'verdict': 'stated'}}, headers=H)
    assert r.status_code == 422

def test_same_model_cannot_verify(db):
    c = TestClient(app)
    run(['extract', 'judge'], 10, 1, fake({'extract': 'm-small', 'judge': 'm-mid'}), client_call(c))
    j = c.post('/jobs/lease', json={'kinds': ['verify']}, headers=H).json()[0]
    r = c.post(f'/jobs/{j["id"]}/result', json={'lease_token': j['lease_token'], 'model': 'm-mid', 'result': {'verdict': 'agree'}}, headers=H)
    assert r.status_code == 422 and c.get('/links', headers=H).json() == []

def test_leases(db):
    def one(i):
        with database.connect() as c: return [j['id'] for j in store.lease(c, f'w{i}', ['extract'])]
    with cf.ThreadPoolExecutor(8) as ex: got = [x for r in ex.map(one, range(8)) for x in r]
    assert len(got) == 1                                               # one job, one holder
    job = db.execute('select * from job where id=%s', (got[0],)).fetchone()
    db.execute("update job set expires_at=now()-interval '1 second'")
    new = store.lease(db, 'late', ['extract'])[0]
    with pytest.raises(store.Refused): store.complete(db, job['id'], job['lease_token'], {'claims': []}, 'm')
    store.complete(db, new['id'], new['lease_token'], {'claims': []}, 'm')
    assert store.complete(db, new['id'], new['lease_token'], {'claims': []}, 'm') == {'already_saved': True}   # saved only once

def test_quote_across_a_line_break(db):
    p = db.execute('select id from paper').fetchone()['id']
    text = 'The yield\nreached   ninety percent.'
    sha = load.add_passage(db, text)
    c = {'quote': 'The yield reached ninety percent.', 'statement': 's', 'kind': 'result', 'settles_by': 'experiment'}
    got = store.add_claim(db, p, sha, text, c, 'm', 'x')
    r = db.execute('select * from claim where sha256=%s', (got,)).fetchone()
    assert r['quote'] == text and text.encode()[r['start_byte']:r['end_byte']].decode() == r['quote']

def test_monthly_spend_stop(db, monkeypatch):
    monkeypatch.setenv('MAX_MODEL_USD', '1')
    c = TestClient(app)
    j = c.post('/jobs/lease', json={'kinds': ['extract']}, headers=H).json()[0]
    c.post(f'/jobs/{j["id"]}/result', json={'lease_token': j['lease_token'], 'model': 'm', 'cost_usd': 1.5,
                                            'result': {'claims': []}}, headers=H)
    db.execute("update job set status='queued'")
    assert c.post('/jobs/lease', json={'kinds': ['extract']}, headers=H).json() == []

def test_auth_and_bad_result(db):
    c = TestClient(app)
    assert c.post('/jobs/lease', json={'kinds': ['extract']}).status_code == 401
    j = c.post('/jobs/lease', json={'kinds': ['extract']}, headers=H).json()[0]
    r = c.post(f'/jobs/{j["id"]}/result', json={'lease_token': j['lease_token'], 'model': 'm', 'result': {'claims': 'no'}}, headers=H)
    assert r.status_code == 422
    assert db.execute('select status from job where id=%s', (j['id'],)).fetchone()['status'] == 'queued'

def test_audit_comes_first_and_its_findings_reach_claims(db):
    c = TestClient(app)
    db.execute("delete from job; delete from finding")
    load.enqueue_reading(db, check=lambda doi: None, files=lambda u, k: ('not run', []), linked=lambda t, k: [], get=lambda i, s: ABSTRACT + '\n\nAs an AI language model, I cannot verify this. ' + ABSTRACT)
    assert [r['kind'] for r in db.execute('select kind from job')] == ['audit']
    found = {'findings': [{'quote': 'every ell-graph is a suppressor of selection', 'category': 'overclaim', 'severity': 'high', 'explanation': 'too wide', 'script': ''},
                          {'quote': 'words that are not in the paper at all', 'category': 'other', 'severity': 'low', 'explanation': 'x', 'script': ''}]}
    run(['audit'], 1, 1, lambda k, i: (found, 'm-audit', 0, None), client_call(c))
    run(['extract'], 1, 1, fake({'extract': 'm-small'}), client_call(c))
    assert db.execute("select count(*) n from job where kind='disprove'").fetchone()['n'] == 2    # the model's and the scanner's
    assert c.post('/jobs/lease', json={'kinds': ['disprove']}, headers=H).json() == []
    j = c.post('/jobs/lease', json={'kinds': ['disprove'], 'model': 'gemini-helium'}, headers=H).json()[0]
    assert j['inputs']['finding'] == 'too wide' or 'automatic check' in j['inputs']['finding']
    db.execute("update finding set detector='claude-x' where detector='m-audit'")
    mine = db.execute("select key::bigint id from job where kind='disprove' and payload->>'finding_id'=(select id::text from finding where detector='claude-x')").fetchone()
    with pytest.raises(store.Refused): store.on_disprove(db, {'finding_id': mine['id'], 'independent': True}, {'verdict': 'stands', 'level': 'minor', 'reason': ''}, 'claude-y')
    store.on_disprove(db, {'finding_id': mine['id']}, {'verdict': 'stands', 'level': 'changes_outcome', 'reason': 'checked'}, 'gemini-helium')
    audit = c.get('/claims', headers=H).json()[0]['audit']
    assert ('overclaim', 'confirmed') in [(a['category'], a['status']) for a in audit]
    assert ('overclaim', True) in [(a['category'], a['near']) for a in audit]
    assert any(a['by'] == 'science-audit' for a in audit) and not any(a['category'] == 'other' for a in audit)

def test_contributor_can_only_contribute_to_open_papers(db, monkeypatch):
    monkeypatch.setenv('CONTRIB_TOKENS', 'codex:outsider')
    c, me = TestClient(app), {'X-Agent-Token': 'outsider'}
    lease = lambda kinds: c.post('/jobs/lease', json={'kinds': kinds}, headers=me)
    assert lease(['verify']).status_code == 403
    assert lease(['extract']).json() == []                             # the paper states no open licence
    db.execute("update paper set licence='http://creativecommons.org/licenses/by/4.0/'")
    j = lease(['extract']).json()[0]
    r = c.post(f'/jobs/{j["id"]}/result', json={'lease_token': j['lease_token'], 'model': 'x', 'result': {'claims': []}, 'cost_usd': 20}, headers=me)
    assert r.status_code == 200 and c.get('/stats', headers=me).json()['model_usd_this_month'] < 1

def test_pipeline_view_counts_states_by_source(db):
    c = TestClient(app)
    import app.api as api; api._pipeline['at'] = 0
    load.add_problems(db, [('bulk:1', 'open', 'a bulk loaded problem about suppressors', 'text', ['x'], 'u', False)] * 2)
    assert db.execute("select count(*) n from problem_term where problem_id='bulk:1'").fetchone()['n'] > 0
    db.execute("insert into source_total values('arxiv', 2800000, '2026-12-23', 't') on conflict do nothing")
    d = c.get('/pipeline', headers=H).json()
    s = next(x for x in d['sources'] if x['source'] == 'arxiv')
    assert s['source_total'] == 2800000 and s['records'] == sum(s['states'].values()) and d['flow']

def test_nobody_is_offered_their_own_companys_finding_and_activity_shows_who_did_what(db, monkeypatch):
    c = TestClient(app)
    db.execute('delete from job; delete from finding')
    load.enqueue_reading(db, check=lambda doi: None, files=lambda u, k: ('not run', []), linked=lambda t, k: [], get=lambda i, s: ABSTRACT + ' ' + ABSTRACT)
    found = {'findings': [{'quote': 'every ell-graph is a suppressor of selection', 'category': 'overclaim', 'severity': 'high', 'explanation': 'w', 'script': ''}]}
    run(['audit'], 1, 1, lambda k, i: (found, 'gpt-6-astra', 0, None), client_call(c))
    lease = lambda model: c.post('/jobs/lease', json={'kinds': ['disprove'], 'model': model}, headers=H).json()
    assert lease('') == []
    j = lease('gpt-6.3-astra')[0]                              # a first check by the same company is allowed
    done = c.post(f'/jobs/{j["id"]}/result', json={'lease_token': j['lease_token'], 'model': 'gpt-6.3-astra', 'result': {'verdict': 'stands', 'level': 'undermines_key_figure', 'reason': 'r'}}, headers=H)
    assert done.status_code == 200
    f = db.execute('select * from finding').fetchone()
    assert f['status'] == 'unconfirmed' and f['same_family_verdict'] == 'stands' and f['checker'] is None
    assert lease('gpt-6') == []                                # the second check is for another company only
    j = lease('gemini-helium')[0]
    r = c.post(f'/jobs/{j["id"]}/result', json={'lease_token': j['lease_token'], 'model': 'gpt-x', 'result': {'verdict': 'stands', 'level': 'undermines_key_figure', 'reason': 'r'}}, headers=H)
    assert r.status_code == 422
    d = c.get('/activity', headers=H).json()
    assert d['contributors'][0]['refused'] == 1 and any(x['last_refusal'] for x in d['jobs']) and j['lease_token'] not in json.dumps(d)
    job = db.execute('select status, error, attempts from job where id=%s', (j['id'],)).fetchone()
    assert job['status'] == 'queued' and job['error'].startswith('refused:') and job['attempts'] == 1     # released, reason kept
    j = lease('gemini-helium')[0]
    send = lambda: c.post(f'/jobs/{j["id"]}/result', json={'lease_token': j['lease_token'], 'model': 'gemini-helium', 'result': {'verdict': 'stands', 'level': 'undermines_key_figure', 'reason': 'r'}}, headers=H).json()
    send()
    assert send() == {'already_saved': True}

def test_a_job_that_keeps_expiring_fails_its_paper(db):
    db.execute("update job set status='leased', attempts=99, expires_at=now()-interval '1 minute' where kind='audit' or kind='extract'")
    p = db.execute("select payload->>'paper' p from job where kind in ('audit','extract') limit 1").fetchone()['p']
    db.execute("update paper set state='chosen' where id=%s", (p,))
    store.lease(db, 'w', ['judge'])
    assert db.execute('select state from paper where id=%s', (p,)).fetchone()['state'] == 'failed'

def test_parallel_leases_cannot_pass_the_contributor_cap(db, monkeypatch):
    monkeypatch.setenv('CONTRIB_TOKENS', 'codex:outsider')
    db.execute("delete from job; update paper set licence='cc-by-4.0'")
    pid = db.execute('select id, passage_sha256 p from paper limit 1').fetchone()
    for i in range(20): store.enqueue(db, 'audit', f'k{i}', {'paper': pid['id'], 'passage_sha256': pid['p']})
    c = TestClient(app)
    with cf.ThreadPoolExecutor(16) as pool:
        got = list(pool.map(lambda _: c.post('/jobs/lease', json={'kinds': ['audit']}, headers={'X-Agent-Token': 'outsider'}), range(16)))
    assert sum(len(r.json()) for r in got if r.status_code == 200) == 3

def test_a_problem_the_paper_names_is_matched_even_without_topics(db):
    load.add_problem(db, 'oeis-a121065', 'open', 'A recurrence', 'Conjectured recurrence.', [], 'https://example/o', True)
    assert match.named(db, 'We prove the conjecture on OEIS A121065.') == ['oeis-a121065']
    assert match.named(db, 'See https://lefttosolve.com/p/oeis-a121065.') == ['oeis-a121065']
    assert match.named(db, 'Nothing is named here, 1234567 included.') == []

def test_daily_limit_is_raised_only_for_the_named_contributor(monkeypatch):
    from app import api
    monkeypatch.setenv('CONTRIB_DAILY_LIMITS', 'x:600')
    assert api.daily_limit('contrib:x') == 600 and api.daily_limit('contrib:y') == 200

def test_a_numerical_finding_without_a_script_is_refused(db):
    db.execute("delete from job; delete from finding")
    load.enqueue_reading(db, check=lambda doi: None, files=lambda u, k: ('not run', []), linked=lambda t, k: [], get=lambda i, s: ABSTRACT + ' ' + ABSTRACT)
    j = db.execute("select payload from job where kind='audit' limit 1").fetchone()['payload']
    x = {'quote': 'every ell-graph is a suppressor of selection', 'category': 'numbers_disagree', 'severity': 'high', 'explanation': 'n', 'script': ''}
    assert store.on_audit(db, j, {'findings': [x]}, 'm')['rejected'] == 1
    assert store.on_audit(db, j, {'findings': [dict(x, script='print(1)')]}, 'm')['findings'] == 1
    assert db.execute("select script from finding where detector='m'").fetchone()['script'] == 'print(1)'

def test_scripts_run_where_they_can_reach_nothing(db):
    from app import sandbox, scripts
    if not sandbox.available(): pytest.skip('set SANDBOX_PYTHON to a WebAssembly Python to run this')
    assert sandbox.run('print(137/178008*1000)') == ('ran', '0.7696283313109522')
    for reach in ("import socket; socket.create_connection(('example.com', 80))", "open('/etc/passwd').read()",
                  "import os; os.system('id')", "open('/lib/new', 'w')"):
        assert sandbox.run(reach)[0] == 'error', reach
    assert sandbox.run('while True: pass', seconds=2)[0] == 'too long'
    db.execute("delete from job; delete from finding")
    load.enqueue_reading(db, check=lambda doi: None, files=lambda u, k: ('not run', []), linked=lambda t, k: [], get=lambda i, s: ABSTRACT + ' ' + ABSTRACT)
    j = db.execute("select payload from job where kind='audit' limit 1").fetchone()['payload']
    x = {'quote': 'every ell-graph is a suppressor of selection', 'category': 'numbers_disagree', 'severity': 'high', 'explanation': 'n', 'script': 'print(6*7)'}
    store.on_audit(db, j, {'findings': [x]}, 'm')
    assert scripts.run_pending(db) == {'ran': 1}
    f = db.execute("select id, script_output from finding where detector='m'").fetchone()
    assert f['script_output'] == '42'
    assert 'It printed:\n42' in store.inputs(db, {'kind': 'disprove', 'payload': {'finding_id': f['id'], 'paper': 'x'}})['finding']
