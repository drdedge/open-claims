"""load.py pool <pool.sqlite[.gz]> [--limit N] [--source arxiv] | problems [--max N] | claims <claims.jsonl> <passages_dir> | enqueue [--limit N] [--all] | rematch | purge | export <file> | import <file> | add <zenodo record number> | totals <file>"""
import argparse, gzip, hashlib, json, pathlib, re, shutil, sqlite3, tempfile
from app import audit, datasets, db as database, net, source_data, store, transfer
from app.match import add_problem, add_problems, rebuild_df, match_claim, candidates
from app.fulltext import full_text

SITE = 'https://lefttosolve.com'
_gate = net.Gate()

def paper_id(source, ident, doi):
    if source == 'arxiv': return 'arxiv:' + ident
    return 'doi:' + doi.lower() if doi else f'{source}:{ident}'

def add_passage(db, text, level='abstract'):
    sha = hashlib.sha256(text.encode()).hexdigest()
    db.execute('insert into passage values(%s,%s,%s) on conflict(sha256) do update set text=excluded.text', (sha, text, level))
    return sha

def add_paper(db, source, ident, doi, title, abstract, date, licence, url, topics, oa_topic=None):
    """1 if new. The same paper from two places has one id, so it is stored and fetched once."""
    if not title or not abstract or not ident: return 0
    pid = paper_id(source, ident, doi)
    if db.execute('select 1 from paper where id=%s', (pid,)).fetchone(): return 0
    sha = add_passage(db, title + '\n\n' + abstract)
    return db.execute("""insert into paper(id,source,doi,title,date,licence,url,topics,openalex_topic,passage_sha256)
          values(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) on conflict(id) do nothing""",
          (pid, source, doi, title, date, licence, url, topics, oa_topic, sha)).rowcount

def load_pool(db, path, limit=0, source=None):
    with tempfile.TemporaryDirectory() as tmp:
        if path.endswith('.gz'):
            out = pathlib.Path(tmp) / 'pool.sqlite'
            with gzip.open(path) as a, open(out, 'wb') as b: shutil.copyfileobj(a, b)
            path = str(out)
        src = sqlite3.connect(f'file:{path}?mode=ro', uri=True); src.row_factory = sqlite3.Row
        cols = {r[1] for r in src.execute('pragma table_info(item)')}
        q = 'select * from item' + (' where source=?' if source else '') + ' order by date desc' + (f' limit {int(limit)}' if limit else '')
        n = 0
        with db.transaction():
            for r in src.execute(q, (source,) if source else ()):
                topics = (r['arxiv_cat'] or '').replace(';', ' ').split() if 'arxiv_cat' in cols else []
                n += add_paper(db, r['source'], r['id'], r['doi'], r['title'], r['abstract'], r['date'], r['licence'], r['url'],
                               topics, r['oa_topic'] if 'oa_topic' in cols else None)
            if src.execute("select 1 from sqlite_master where name='fulltext'").fetchone():
                from app.fulltext import tidy
                for r in src.execute('select i.source, i.id, i.doi, i.title, f.text from fulltext f join item i using(source,id)'):
                    text = tidy(r['text'] or '')
                    if len(text) < 3000: continue
                    sha = add_passage(db, r['title'] + '\n\n' + text, 'full')
                    db.execute('update paper set fulltext_sha256=%s where id=%s', (sha, paper_id(r['source'], r['id'], r['doi'])))
        return n

def add_zenodo(db, record):
    """One named paper, by Zenodo record number, queued for reading at once."""
    from app.harvest import clean as tidy_html
    r = json.loads(net.get(f'https://zenodo.org/api/records/{int(record)}', net.Gate(db)))
    m, doi = r['metadata'], r.get('doi') or f'10.5281/zenodo.{r["id"]}'
    lic = (m.get('license') or {}).get('id')
    add_paper(db, 'zenodo', str(r['id']), doi, tidy_html(m['title']), tidy_html(m.get('description')), m.get('publication_date'), lic,
              f'https://zenodo.org/records/{r["id"]}', [])
    pid = paper_id('zenodo', str(r['id']), doi)
    p = db.execute('select title, passage_sha256 from paper where id=%s', (pid,)).fetchone()
    text = full_text(pid, 'zenodo', net.Gate(db))
    sha = add_passage(db, p['title'] + '\n\n' + text, 'full') if text else p['passage_sha256']
    store.enqueue(db, 'audit', sha + ':audit-v3', {'paper': pid, 'passage_sha256': sha}, 1000)
    return pid, 'full text' if text else 'abstract only'

def fetch(url):
    return json.loads(net.get(url, _gate))

def load_problems(db, maximum=0):
    """Public read API only. Biology has full statements; maths list entries carry an excerpt.
    The list is over 50,000 long, so it goes in as one bulk copy, not a problem at a time."""
    rows = [(p['id'], 'biology', p['title'], p.get('statement') or '', [], f'{SITE}/biology/p/{p["id"]}', bool(p.get('solved')))
            for p in fetch(SITE + '/api/biology')['problems']]
    for kind in ('open', 'unformalized'):
        offset = 0
        while not maximum or len(rows) < maximum:
            d = fetch(f'{SITE}/api/problems?kind={kind}&limit=500&offset={offset}')
            rows += [(p['id'], kind, p['title'], p.get('excerpt') or '', p.get('fields') or [], f'{SITE}/p/{p["id"]}',
                      bool(p.get('solved') or p.get('pending'))) for p in d['items']]
            offset += len(d['items'])
            if not d['items'] or offset >= d['total']: break
    add_problems(db, rows)
    rebuild_df(db)
    return len(rows)

def rematch(db):
    """Match every result claim again. Needed after new problems, including questions found in papers."""
    rebuild_df(db)
    return sum(match_claim(db, r['sha256']) for r in db.execute("select sha256 from claim where kind='result'").fetchall())

def load_claims(db, path, passages):
    ok = bad = 0
    for line in open(path, encoding='utf-8'):
        c = json.loads(line)
        paper = db.execute('select id from paper where id=%s', (c['paper'],)).fetchone()
        sha = c['passage_sha256']
        if not paper or len(sha) != 64 or set(sha) - set('0123456789abcdef'): bad += 1; continue
        text = (pathlib.Path(passages) / f'{sha}.txt').read_text(encoding='utf-8')
        if add_passage(db, text) != sha or text.encode()[c['start']:c['end']] != c['quote'].encode(): bad += 1; continue
        got = store.add_claim(db, c['paper'], sha, text, c, c['reader']['model'], c['reader']['prompt'])
        if got: match_claim(db, got); ok += 1
    return ok, bad

def unmarked(text):
    """A retracted paper's own title says so. The reader is not told: whether it finds the trouble is the test."""
    return re.sub(r'^\W*(retracted( article)?|retraction)\s*[:\]\-]\s*', '', text, flags=re.I)

def depth(db):
    """One line per finished audit or extraction: how long it was held, how long the paper is, and how far into the
    paper (0 to 1) each quoted finding or claim begins. Then what the models said about papers with a published notice."""
    for r in db.execute("""select j.id, j.kind, j.payload->>'paper' paper, octet_length(s.text) bytes,
              round(extract(epoch from j.done_at-(select max(at) from event e where e.kind='leased' and e.ref=j.id::text))) secs,
              (select data->>'model' from event e where e.kind=j.kind||'_done' and e.ref=j.id::text limit 1) model
            from job j join passage s on s.sha256=j.payload->>'passage_sha256'
            where j.kind in ('audit','extract') and j.status='done' and j.leased_by like 'contrib:%' order by j.id""").fetchall():
        sql = ('select start_byte from finding where paper_id=%s and detector=%s and start_byte is not null' if r['kind'] == 'audit' else
               'select start_byte from claim where paper_id=%s and reader_model=%s')
        at = sorted(round(x['start_byte'] / max(1, r['bytes']), 2) for x in db.execute(sql, (r['paper'], r['model'])).fetchall())
        print('depth', r['id'], r['kind'], r['model'], f"{r['secs']}s", f"{r['bytes']}b", at, flush=True)
    for r in db.execute("""select p.id, left(n.explanation, 60) notice, f.detector, f.category, f.status, left(f.explanation, 140) said
            from finding n join paper p on p.id=n.paper_id
            left join finding f on f.paper_id=p.id and f.detector<>'europepmc'
            where n.category='notice' and exists(select 1 from audit_run a where a.paper_id=p.id and a.check_name='model_reading')
            order by p.id""").fetchall():
        print('notice', r['id'], '|', r['notice'], '|', r['detector'], r['category'], r['status'], '|', r['said'], flush=True)

def sample(db, limit=24):
    """For a person checking the audits: counts, then a fixed random sample of model findings, one JSON line each."""
    print('totals', json.dumps(db.execute("""select detector, status, severity, count(*) n, count(distinct paper_id) papers
        from finding group by 1,2,3 order by 1,2,3""").fetchall()), flush=True)
    for r in db.execute("""select f.id, p.url, f.detector, f.status, f.severity, f.category, left(f.quote, 300) quote,
              left(f.explanation, 450) why, left(f.check_reason, 250) checker,
              exists(select 1 from finding n where n.paper_id=p.id and n.category='notice') noticed
            from finding f join paper p on p.id=f.paper_id where f.category<>'notice'
            order by md5(f.id::text) limit %s""", (limit,)).fetchall():
        print('sample', json.dumps(r, ensure_ascii=False), flush=True)

def enqueue_reading(db, limit=100, topic_prefixes=None, get=None, open_only=False, check=None, files=None, linked=None, source=None, match=None, priority=0):
    """Queue papers for full reading: audit first, facts after. Topic, licence and the budget (limit) choose them,
    newest first. Resemblance to a listed problem only raises a paper's priority; it never keeps one out."""
    gate = net.Gate(db)
    xml = []
    get = get or (lambda i, s: full_text(i, s, gate, xml))
    check = check or (lambda doi: audit.notices(doi, gate))
    files = files or (lambda url, keep: source_data.check(url, gate, keep))
    linked = linked or (lambda text, keep: datasets.fetch(text, gate, keep))
    rows = db.execute("""select p.id, p.doi, p.licence, p.source, p.url, p.title, p.passage_sha256, p.fulltext_sha256, s.text from paper p join passage s on s.sha256=p.passage_sha256
          where (%s or exists(select 1 from unnest(p.topics) t where split_part(t,'.',1)=any(%s)))
          and (not %s or lower(coalesce(p.licence,'')) ~ %s) and (%s::text is null or p.source=%s) and (%s::text is null or s.text ~* %s)
          and not exists(select 1 from job j where j.kind in ('audit','extract') and j.payload->>'paper'=p.id)
          order by p.date desc nulls last limit %s""",
          (not topic_prefixes, list(topic_prefixes or []), open_only, store.OPEN_LICENCE, source, source, match, match, limit)).fetchall()
    full = 0
    for n, r in enumerate(rows, 1):
        print(f'{n} of {len(rows)}: {r["id"]}', flush=True)
        found = candidates(db, r['text'], k=1)
        store.set_state(db, r['id'], 'chosen')
        held = r['fulltext_sha256']   # r['text'] is the title and abstract: the body alone would lose the abstract
        xml.clear()
        # a Europe PMC paper is known by its DOI, and its full text by the PMC number in its address
        text = None if held else get(r['url'] if r['source'] == 'europepmc' else r['id'], r['source'])
        sha = held or (add_passage(db, unmarked(r['text']) + '\n\n' + unmarked(text), 'full') if text else r['passage_sha256'])
        store.enqueue(db, 'audit', sha + ':audit-v3', {'paper': r['id'], 'passage_sha256': sha}, priority + (found[0]['score'] if found else 0))
        full += bool(held or text)
        store.set_state(db, r['id'], 'files_fetched')
        listed = check(r['doi'])          # a published correction or retraction is a fact, so it needs no second opinion
        db.execute("""insert into audit_run(paper_id,check_name,outcome) values(%s,'corrections',%s) on conflict do nothing""",
                   (r['id'], 'not checked' if listed is None else f'{len(listed)} listed by Europe PMC'))
        may_keep = bool(re.search(store.OPEN_LICENCE, (r['licence'] or '').lower()))
        outcome, hits = files(r['url'] if r['source'] in ('europepmc', 'plos', 'elife') else '', may_keep)
        found_links = linked(db.execute('select text from passage where sha256=%s', (sha,)).fetchone()['text'], may_keep)
        for d in found_links:
            db.execute('insert into dataset(paper_id,url,version,licence,bytes,status,inventory) values(%s,%s,%s,%s,%s,%s,%s) on conflict do nothing',
                       (r['id'], d['url'], d['version'], d['licence'], d['bytes'], d['status'], d['inventory'].replace('\x00', '')))
            hits = hits + d['hits']
        db.execute("""insert into audit_run(paper_id,check_name,outcome) values(%s,'code_and_data',%s) on conflict do nothing""",
                   (r['id'], 'no data or code link found in the text' if not found_links else
                             f"{sum(d['status'] == 'read' for d in found_links)} of {len(found_links)} links read, none run"))
        db.execute("""insert into audit_run(paper_id,check_name,outcome) values(%s,'source_data_files',%s)
              on conflict(paper_id,check_name) do update set outcome=excluded.outcome""", (r['id'], outcome))
        for h in hits:
            detail = json.dumps({k: v for k, v in h.items() if k not in ('rule', 'module')}, default=str)[:700]
            store.add_finding(db, r['id'], sha, None, f"{h['rule']}: {h.get('asset', '')}"[:120], 'medium',
                              f"Automatic spreadsheet check, not yet reproduced. {detail}", 'science-audit-files')
        for h in audit.table_checks(xml[0]) if xml else []:
            store.add_finding(db, r['id'], sha, None, f"{h['rule']}: {h['evidence'].get('caption', '')}"[:120], 'medium',
                              f"Automatic table check, not yet reproduced. {json.dumps(h['evidence'], default=str)[:700]}", 'science-audit-tables')
        for n in listed or []:
            db.execute("""insert into finding(paper_id,passage_sha256,category,severity,explanation,detector,status)
                  values(%s,%s,'notice',%s,%s,'europepmc','confirmed') on conflict do nothing""",
                  (r['id'], sha, 'high' if 'retraction' in n.lower() else 'medium', 'Published notice. ' + n))
    print(f'{len(rows)} papers queued for audit, {full} with full text')
    return len(rows)

def load_briefs(db, gate=None):
    """Mathematics problems are listed with an excerpt only. Before a match is judged, fetch the full brief of each
    problem that is waiting to be judged."""
    gate = gate or net.Gate(db)
    rows = db.execute("""select distinct p.id, p.title from job j join problem p on p.id=j.payload->>'problem_id'
          where j.kind='judge' and j.status='queued' and p.kind in ('open','unformalized') and length(p.text)<1500""").fetchall()
    for r in rows:
        try: brief = net.get(f'{SITE}/p/{r["id"]}/agent.txt', gate, tries=3).decode('utf-8', 'replace')
        except Exception as e: print('no brief for', r['id'], e); continue
        part = re.search(r'\nTHE PROBLEM\n(.*?)(?=\n[A-Z][A-Z ]{6,}\n|\Z)', brief, re.S)
        db.execute('update problem set text=%s where id=%s', ((part.group(1) if part else brief)[:8000].replace('\x00', ''), r['id']))
    return len(rows)

def load_totals(db, path):
    """[{"source","total","as_of","note"}]: how much each source holds, read elsewhere on a stated date."""
    rows = json.loads(pathlib.Path(path).read_text(encoding='utf-8'))
    for r in rows:
        db.execute("""insert into source_total values(%s,%s,%s,%s) on conflict(source)
              do update set total=excluded.total, as_of=excluded.as_of, note=excluded.note""",
              (r['source'], r['total'], r['as_of'], r.get('note', '')))
    return len(rows)

def purge(db):
    """Once a paper's jobs are finished, drop full text whose licence is not an open one. Quotes and offsets stay."""
    return db.execute("""update passage s set text='' where s.level='full' and s.text<>''
          and not exists(select 1 from job j where j.status in ('queued','leased') and (j.payload->>'passage_sha256'=s.sha256
              or j.payload->>'claim_sha256' in (select sha256 from claim where passage_sha256=s.sha256)
              or (j.payload->>'link_id')::bigint in (select l.id from link l join claim c on c.sha256=l.claim_sha256 where c.passage_sha256=s.sha256)))
          and not exists(select 1 from job j join paper p on p.id=j.payload->>'paper'
              where j.payload->>'passage_sha256'=s.sha256 and lower(coalesce(p.licence,'')) ~ '(creativecommons|^cc[- 0])')""").rowcount

if __name__ == '__main__':
    ap = argparse.ArgumentParser(); ap.add_argument('what', choices=['pool', 'problems', 'claims', 'enqueue', 'rematch', 'purge', 'export', 'import', 'add', 'totals', 'depth', 'sample', 'briefs']); ap.add_argument('paths', nargs='*')
    ap.add_argument('--limit', type=int, default=0); ap.add_argument('--max', type=int, default=0); ap.add_argument('--source'); ap.add_argument('--priority', type=int, default=0, help='put these ahead of the queue')
    ap.add_argument('--topics', help='arXiv groups, comma separated'); ap.add_argument('--match', help='only papers whose title or abstract matches this pattern'); ap.add_argument('--open-only', action='store_true', help='openly licensed papers only'); a = ap.parse_args()
    with database.connect() as db:
        database.migrate(db)
        if a.what == 'pool': print('papers added', load_pool(db, a.paths[0], a.limit, a.source))
        elif a.what == 'totals': print('source totals', load_totals(db, a.paths[0]))
        elif a.what == 'problems': print('problems loaded', load_problems(db, a.max))
        elif a.what == 'claims': print('claims added, refused', load_claims(db, *a.paths))
        elif a.what == 'purge': print('texts dropped', purge(db))
        elif a.what == 'add': print([add_zenodo(db, x) for x in a.paths])
        elif a.what == 'export': print(transfer.export(db, a.paths[0]))
        elif a.what == 'import':
            for path in a.paths: print(path, transfer.import_(db, path))
        elif a.what == 'rematch': print('judge jobs considered', rematch(db))
        elif a.what == 'depth': depth(db)
        elif a.what == 'sample': sample(db, a.limit or 24)
        elif a.what == 'briefs': print('briefs fetched', load_briefs(db))
        else: enqueue_reading(db, a.limit or 100, a.topics.split(',') if a.topics else None, open_only=a.open_only, source=a.source, match=a.match, priority=a.priority)
