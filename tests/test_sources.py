"""Readers of public problem lists, and telling when two lists hold one problem. No network."""
import json, os, pytest
from app import db as database, reconcile
from loaders import sources

def rec(source, ident, title, statement='', url='', refs=(), keys=(), status='open'):
    return sources.record(source, ident, title, statement or title, url or f'https://example.org/{ident}', status, [], refs, keys)

def test_merges_only_on_something_that_names_one_problem():
    recs = [rec('lts', 'a', 'Ryser conjecture for three parts'),
            rec('cs', 'b', 'Polygon counting', refs=['https://topp.openproblem.net/p16']),
            rec('topp', 'topp-16', 'Simple polygonalizations', url='https://topp.openproblem.net/p16', keys=['topp-16']),
            rec('tcs500', 'tcs-0001', 'P versus NP', refs=['https://arxiv.org/abs/1234.5678'], keys=['TCS-0001']),
            rec('isitsolved', 'iis-o-1', 'The P versus NP problem', refs=['https://arxiv.org/abs/1234.5678']),
            rec('tcs500', 'tcs-0002', 'Another question', refs=['https://arxiv.org/abs/1234.5678'])]
    same, _ = reconcile.match(recs)
    assert same[('topp', 'topp-16')] == ('cs', 'b')                       # cited by its own address
    assert same[('isitsolved', 'iis-o-1')] == ('tcs500', 'tcs-0001')      # same title
    assert same[('tcs500', 'tcs-0002')] == ('tcs500', 'tcs-0002')         # one paper poses two questions

def test_a_list_keeps_its_own_two_entries_apart():
    both = ['https://topp.openproblem.net/p1', 'https://topp.openproblem.net/p2']
    recs = [rec('cs', 'x', 'Two questions at once', refs=both),
            rec('topp', 'topp-1', 'First thing', url=both[0]), rec('topp', 'topp-2', 'Second thing', url=both[1])]
    same, _ = reconcile.match(recs)
    assert same[('topp', 'topp-1')] != same[('topp', 'topp-2')]

def test_alike_is_reported_not_merged():
    words = 'Can comparator circuit value be evaluated by polylogarithmic depth circuits uniformly'
    recs = [rec('tcs500', 'tcs-0009', 'Comparator circuits', words), rec('aixiv', 'ccv', 'CCV in NC', words + ' always'),
            rec('topp', 'topp-3', 'Unrelated geometry', 'points lines planes')]
    same, possible = reconcile.match(recs)
    assert same[('aixiv', 'ccv')] == ('aixiv', 'ccv')
    assert [sorted(p[:2]) for p in possible][0] == [['aixiv', 'ccv'], ['tcs500', 'tcs-0009']]

def test_readers(tmp_path):
    pages = {'holdouts_515': '1RB1RF_1LC1LB_1RD1LD_1RE0RA_---0LB_0LF0RC\n', 'holdouts_37': '# note\n', 'holdout_6': ''}
    get = sources.Fetch(tmp_path, get=lambda url, gate: next(v for k, v in pages.items() if k in url).encode())
    found = list(sources.holdouts(get))
    assert [r['id'] for r in found] == ['1RB1RF_1LC1LB_1RD1LD_1RE0RA_---0LB_0LF0RC']
    topp = lambda url: ('<title>TOPP: Problem 1: Paths</title><dl><dt>Statement</dt><dd><p>Is <span>n</span> &lt; 3?</p></dd>'
                        '<dt>Status/Conjectures</dt><dd><p>Open.</p></dd></dl>') if url.endswith('/p1') else '<p></p>'
    one = list(sources.topp(topp))
    assert [(r['title'], r['statement'], r['status']) for r in one] == [('Paths', 'Is n < 3?', 'open')]

@pytest.mark.skipif(not os.environ.get('TEST_DATABASE_URL'), reason='needs a test database')
def test_loading_twice_adds_each_problem_once():
    import psycopg
    from psycopg.rows import dict_row
    with psycopg.connect(os.environ['TEST_DATABASE_URL'], row_factory=dict_row, autocommit=True) as db:
        db.execute('drop schema public cascade'); db.execute('create schema public'); database.migrate(db)
        db.execute("insert into problem(id,kind,title,text,url) values('p1','open','Ryser conjecture for tripartite hypergraphs','x','u')")
        db.execute("insert into problem(id,kind,title,text,url) values('b2-tcs-0771','open','Planar treewidth','x','u')")
        recs = [rec('tcs500', 'tcs-0771', 'Treewidth of planar graphs', keys=['TCS-0771']), rec('topp', 'topp-9', 'Ryser conjecture for tripartite hypergraphs'), rec('cs', 'mine', 'Sorting eight numbers')]
        for _ in range(2): sources.load(db, recs)
        assert [r['id'] for r in db.execute('select id from problem order by id')] == ['b2-tcs-0771', 'mine', 'p1']
        assert {r['source_id']: r['problem_id'] for r in db.execute('select * from problem_source')} == {'topp-9': 'p1', 'mine': 'mine', 'tcs-0771': 'b2-tcs-0771'}

def test_chemistry_and_claim_readers(tmp_path):
    from loaders import claims
    oqp = ('# Area\n\n## M1 · Ionization conjecture\n\nURL: https://openquantumproblems.com/p/M1\nArea: A. Status: Claimed solved. Horizon: Sharp.\n\n'
           '### Statement\n\nBound the electrons.\n\n### Claimed solution\n\n[paper](https://hexagonmath.org/abs/2612.00001v2)\n\n'
           '## A research note\n\ntext\n')
    one = list(sources.oqp(lambda url: oqp))
    assert [(r['id'], r['status'], r['statement'], r['claims']) for r in one] == [
        ('m1', 'claimed', 'Bound the electrons.', ['https://hexagonmath.org/abs/2612.00001v2'])]
    table = '| Study | How | Result |\n|---|---|---|\n| [`lj8`](studies/lj8/) · [PDF](studies/lj8/m.pdf) | Lean | Eight particles, $|x|$ |\n'
    assert [(c['id'], c['title']) for c in claims.formalchem(lambda url: table)] == [('lj8', 'Eight particles, $|x|$')]
    contents = '<td>\n\n<a name="family-002"></a>**002. The formula.** Proves it\nfor every curve.\n\n</td>\n\n[A](preprints/a/a.pdf)\n'
    assert [(c['id'], c['title'], c['refs']) for c in claims.openai_math(lambda url: contents)] == [
        ('002', 'The formula', ['https://github.com/openai/math/blob/main/preprints/a/a.pdf'])]

def test_a_claim_is_paired_with_a_problem_but_nothing_else_changes():
    from loaders import claims
    cs = [claims.claim('hexagon', '2612.00001', 'Excess charge', 'uniform bound', 'https://hexagonmath.org/2612.00001'),
          claims.claim('openaimath', '001', 'Helium dianion does not bind', 'a helium nucleus binds at most three electrons',
                       'https://github.com/openai/math/blob/main/preprints/h/h.pdf'),
          claims.claim('palomar', 'P-1', 'Unrelated', 'tournament matrices', 'https://palomar-registry.org/entry?id=P-1&version=1')]
    problems = [('oqp:m1', 'Ionization', 'how many electrons bind', ['https://hexagonmath.org/abs/2612.00001v2', 'https://arxiv.org/abs/1009.2367']),
                ('chemistry:he', 'Helium dianion', 'can a helium nucleus bind four electrons, a dianion', [])]
    found = claims.candidates(problems, cs, alike=0.2)
    assert found[('hexagon', '2612.00001', 'oqp:m1')] == ('cited', 1.0)
    assert found[('openaimath', '001', 'chemistry:he')][0] == 'alike'
    assert not [k for k in found if k[1] == 'P-1']
    assert claims.key('https://arxiv.org/abs/1009.2367') == '' and claims.key('https://github.com/a/b') == 'github.com/a/b'
