import asyncio, json, os, subprocess, sys, time, urllib.error
import pytest
from fastapi.testclient import TestClient
from test_pipeline import db, H, fake, client_call, ABSTRACT          # noqa: F401  (db is a fixture)
from app import fulltext, harvest, net, store
from app.api import app
from worker.worker import run

def oai(ids, token):
    recs = ''.join(f'<record><metadata><arXiv xmlns="http://arxiv.org/OAI/arXiv/"><id>{i}</id><created>2026-12-10</created>'
                   f'<title>Title {i}</title><abstract>Abstract &amp; {i}</abstract><categories>physics.chem-ph</categories></arXiv></metadata></record>' for i in ids)
    return (f'<OAI-PMH xmlns="http://www.openarchives.org/OAI/2.0/"><ListRecords>{recs}<resumptionToken>{token}</resumptionToken>'
            '</ListRecords></OAI-PMH>').encode()

def test_harvest_resumes_and_never_duplicates(db):
    asked = []
    pages = {None: oai(['2612.1', '2612.2'], 'next'), 'next': oai(['2612.2', '2612.3'], '')}
    def get(url):
        asked.append(url)
        return pages['next' if 'resumptionToken=next' in url else None]
    assert harvest.run(db, 'arxiv', '2026-12-01', limit=1, get=get) == 2            # stops after the first page
    assert harvest.run(db, 'arxiv', '2026-12-01', limit=10, get=get) == 1           # carries on from the stored token
    assert 'resumptionToken=next' in asked[-1]
    assert harvest.run(db, 'arxiv', '2026-12-01', get=get) == 0 and len(asked) == 2 # finished: no request at all
    assert db.execute("select count(*) c from paper where id like 'arxiv:2612.%%'").fetchone()['c'] == 3

def test_revised_old_arxiv_papers_are_not_new(db):
    assert harvest.run(db, 'arxiv', '2026-12-01', get=lambda url: oai(['2612.1', '0803.0058', 'math/0601001'], '')) == 1

def test_gate_is_shared_between_workers(db, monkeypatch):
    monkeypatch.setitem(net.INTERVAL, 'arxiv', 0.2)
    start = time.monotonic()
    for gate in (net.Gate(db), net.Gate(db), net.Gate(db)): gate.wait('arxiv')
    assert time.monotonic() - start >= 0.39

def test_only_provider_hosts():
    for url in ('http://arxiv.org/x', 'https://evil.example/x', 'file:///etc/passwd', 'https://arxiv.org.evil.example/'):
        with pytest.raises(ValueError): net.get(url)

def test_questions_become_problems_and_are_not_matched_to_their_own_paper(db):
    c = TestClient(app)
    def answer(kind, i):
        return {'claims': [{'quote': 'every ell-graph is a suppressor of selection', 'kind': 'open_question', 'settles_by': 'proof',
                            'statement': 'Is every ell-graph a suppressor of selection for the Birth-death Moran process?'}]}, 'm', 0, None
    run(['extract'], 5, 1, answer, client_call(c))
    q = c.get('/problems?kind=paper', headers=H).json()
    assert len(q) == 1 and q[0]['id'].startswith('q:')

def test_read_token_cannot_write(db, monkeypatch):
    monkeypatch.setenv('READ_TOKENS', 'viewer:look')
    c, look = TestClient(app), {'X-Agent-Token': 'look'}
    assert c.get('/stats', headers=look).status_code == 200 and c.get('/papers', headers=look).status_code == 200
    assert c.post('/jobs/lease', json={'kinds': ['extract']}, headers=look).status_code == 401
    assert c.get('/stats').status_code == 401
    assert c.get('/').status_code == 200 and 'open-claims' in c.get('/agents.txt').text

def test_search_text_is_not_a_pattern(db):
    c = TestClient(app)
    assert c.get('/papers?q=%25', headers=H).json() == [] and len(c.get('/papers?q=Moran', headers=H).json()) == 1

def test_mcp_tools_listed():
    sys.path.insert(0, 'mcp_server')
    from mcp import Client
    import server
    async def names():
        async with Client(server.mcp) as client: return {t.name for t in (await client.list_tools()).tools}
    assert asyncio.run(names()) == {'stats', 'search_links', 'search_claims', 'search_problems', 'lease_job', 'submit_result', 'fail_job'}

def test_spreadsheets_are_unpacked_safely_and_scanned(tmp_path):
    import io, zipfile, openpyxl
    from app import source_data
    wb = openpyxl.Workbook()
    for i in range(40): wb.active.append([i * 1.2345 + 0.5, i * 1.2345 + 0.5])
    b, z = io.BytesIO(), io.BytesIO(); wb.save(b)
    with zipfile.ZipFile(z, 'w') as f: f.writestr('../../evil name.xlsx', b.getvalue()); f.writestr('a.exe', b'x')
    names, out = source_data.unpack(z.getvalue(), tmp_path)
    assert len(names) == 2
    seen = source_data.examine(out)
    assert not seen.get('failed') and seen['previews']
    assert [p.parent for p in out] == [tmp_path] and out[0].suffix == '.xlsx'
    assert source_data.check('https://arxiv.org/abs/1')[0].startswith('not run')

def test_data_and_code_links_are_found_nearest_the_availability_statement_first():
    from app import datasets
    text = 'We used github.com/some/tool.git. ' + 'x ' * 500 + 'Data availability: https://zenodo.org/records/1234567 and 10.6084/m9.figshare.7654321.v2.'
    assert datasets.links(text) == [('zenodo', '1234567'), ('figshare', '7654321'), ('github', 'some/tool')]

def test_plos_and_elife_pages_become_papers(db):
    plos = json.dumps({'response': {'numFound': 1, 'docs': [{'id': '10.1371/journal.pone.0000001', 'title': 'P title',
                       'abstract': ['P abstract'], 'publication_date': '2026-12-02T00:00:00Z'}]}}).encode()
    listing = json.dumps({'total': 90, 'items': [{'id': '12345', 'type': 'research-article', 'published': '2026-12-03T00:00:00Z'},
                          {'id': '999', 'type': 'correction', 'published': '2026-12-03T00:00:00Z'},
                          {'id': '111', 'type': 'research-article', 'published': '2024-05-30T00:00:00Z', 'versionDate': '2024-05-30T00:00:00Z'}]}).encode()
    article = json.dumps({'id': '12345', 'doi': '10.7554/eLife.12345', 'title': 'E title', 'published': '2026-12-03T00:00:00Z',
                          'copyright': {'license': 'CC-BY-4.0'}, 'abstract': {'content': [{'type': 'paragraph', 'text': 'E abstract'}]}}).encode()
    asked = []
    def get(url):
        asked.append(url)
        return plos if 'plos' in url else article if url.endswith('/12345') else listing
    assert harvest.run(db, 'plos', '2026-12-01', get=get) == 1
    assert harvest.run(db, 'elife', '2026-12-01', get=get) == 1
    assert len(asked) == 3                                   # neither the correction nor the old paper is asked for
    ids = {r['id'] for r in db.execute("select id from paper where source in ('plos','elife')")}
    assert ids == {'doi:10.1371/journal.pone.0000001', 'doi:10.7554/elife.12345'}

def test_plos_and_elife_full_text_and_storage_host():
    assert 'journals.plos.org/plosbiology/' in next(fulltext.urls('doi:10.1371/journal.pbio.3000001', 'plos'))[0]
    assert next(fulltext.urls('doi:10.7554/elife.12345', 'elife'))[0].endswith('/articles/12345')
    body = {'body': [{'type': 'section', 'title': 'Results', 'content': [{'type': 'paragraph', 'text': 'Cells <i>grew</i>.'}]}]}
    assert fulltext.from_elife(json.dumps(body)) == 'Results\n\nCells grew.'
    assert net.allowed('https://plos-corpus-prod.storage.googleapis.com/10.1371/x.xml?sig=1')   # where the XML redirects to
    for url in ('https://storage.googleapis.com/someone-else/x', 'https://someone-else.storage.googleapis.com/x'):
        assert not net.allowed(url)
