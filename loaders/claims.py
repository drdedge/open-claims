"""Gather results that registries say they have proved, and find the listed problems each may bear on.

usage: python -m loaders.claims [--only hexagon,palomar] [--out DIR]     (run loaders.sources first)

A claim never changes a problem's status. It is stored with the problems it might settle: 'cited' where the problem's
own list points at the result, 'alike' where only the words agree. Both wait for a reader."""
import argparse, datetime, json, math, os, pathlib, re, urllib.error
from collections import Counter, defaultdict
from app import db as database
from app.match import terms
from app.reconcile import address
from loaders import sources

PROBLEM_LISTS = ('chemistry', 'oqp', 'physics')

def claim(source, ident, title, summary, url, refs=(), licence='', dated=''):
    return dict(source=source, id=ident, title=' '.join(title.split()), summary=(summary or '').strip(), url=url,
                refs=list(refs), licence=licence or '', dated=(dated or '')[:10])

# --- one reader per registry ---------------------------------------------------------------------------------------

def hexagon(get):
    base = url = 'https://hexagonmath.org/api/v1/works?limit=100'
    while url:
        page = json.loads(get(url))
        for w in page['works']:
            refs = [f"https://arxiv.org/abs/{w['arxivId']}"] if w.get('arxivId') else []
            yield claim('hexagon', w['identifier'], w['title'], w.get('abstract'), f"https://hexagonmath.org/{w['identifier']}",
                        refs, w.get('license'), w.get('publishedAt'))
        more = page['page']
        url = f"{base}&cursor={more['next_cursor']}" if more.get('has_more') else None

def palomar(get, first=datetime.date(2026, 8, 1), last=None):
    """One day at a time: a cursor stops working when the registry changes, so a short walk is one that finishes."""
    base, day = 'https://data.palomar-registry.org/api/v1/results', first
    last = last or datetime.date.today()
    while day <= last:
        for attempt in range(1, 4):
            found, url = [], f'{base}?from={day}&to={day}'
            try:
                while url:
                    page = json.loads(get(url, fresh=attempt > 1))
                    found += page['entries']
                    url = f"{base}?from={day}&to={day}&cursor={page['next']}" if page.get('next') else None
                break
            except urllib.error.HTTPError as e:
                if e.code != 409 or attempt == 3: raise
        for e in found:
            src = e.get('source') or {}
            refs = [f"https://github.com/{src['repository']}"] if src.get('repository') else []
            yield claim('palomar', e['id'], e['title'], e.get('abstract'),
                        f"https://palomar-registry.org/entry?id={e['id']}&version={e.get('version', 1)}", refs, 'CC0',
                        e.get('published_at'))
        day += datetime.timedelta(1)

def formalchem(get):
    """The study table in the README: | [`slug`](studies/slug/) ... | how checked | what it says it proved |"""
    repo = 'https://github.com/FormalChem/FormalChem-Research'
    readme = get('https://raw.githubusercontent.com/FormalChem/FormalChem-Research/main/README.md')
    for slug, said in re.findall(r'^\| \[`([^`]+)`\]\(studies/[^)]*\)[^\n|]*\|[^\n|]*\| ([^\n]*?) \|\s*$', readme, re.M):
        yield claim('formalchem', slug, said, said, f'{repo}/tree/main/studies/{slug}', [], 'Apache-2.0')

def openai_math(get):
    repo = 'https://github.com/openai/math'
    text = get('https://raw.githubusercontent.com/openai/math/main/CONTENTS.md')
    for part in re.split(r'^(?=(?:<a [^>]*></a>)?\*\*\d{3}\. )', text, flags=re.M)[1:]:
        m = re.match(r'(?:<a [^>]*></a>)?\*\*(\d{3})\. (.+?)\.?\*\*\s*(.*?)\n\s*\n', part, re.S)
        if not m: continue
        papers = re.findall(r'\]\((preprints/[^)]+\.pdf)\)', part)
        yield claim('openaimath', m[1], m[2], m[3], f'{repo}/blob/main/{papers[0]}' if papers else f'{repo}#{m[1]}',
                    [f'{repo}/blob/main/{p}' for p in papers], 'Apache-2.0')

READERS = {'hexagon': hexagon, 'palomar': palomar, 'formalchem': formalchem, 'openaimath': openai_math}

# --- which problems a claim may bear on ----------------------------------------------------------------------------

def key(url):
    """One name for a result, however it is linked."""
    a = address(url).split('#')[0]
    if m := re.match(r'hexagonmath\.org/(?:abs/|pdf/|src/)?(\d{4}\.\d+)', a): return 'hexagon:' + m[1]
    if m := re.match(r'github\.com/openai/math/(?:blob|tree)/[^/]+/(preprints/[^/]+)', a): return 'openaimath:' + m[1]
    if m := re.match(r'github\.com/formalchem/formalchem-research/(?:blob|tree)/[^/]+/studies/([^/]+)', a): return 'formalchem:' + m[1]
    if re.match(r'arxiv\.org/|doi\.org/', a): return ''        # one paper poses and answers many things
    if re.fullmatch(r'github\.com/[^/]+', a): return ''
    if a.startswith('palomar-registry.org'): a += '?' + url.partition('?')[2].split('&')[0]
    return a

def candidates(problems, claims, alike=0.35, most=3):
    """problems: (problem_id, title, statement, links). Returns {(source, id, problem_id): (why, score)}."""
    named = defaultdict(list)
    for c in claims:
        for u in (c['url'], *c['refs']):
            if k := key(u): named[k].append((c['source'], c['id']))
    found = {}
    for pid, _, _, links in problems:
        for u in links:
            for who in named.get(key(u), ()): found[(*who, pid)] = ('cited', 1.0)
    docs = [terms(c['title'] + ' ' + c['summary']) for c in claims]
    asked = [terms(title + ' ' + text) for _, title, text, _ in problems]
    df = Counter(t for d in docs + asked for t in d)
    n = max(len(docs) + len(asked), 2)
    weigh = lambda d: {t: math.log(n / df[t]) for t in d}
    norm = lambda w: math.sqrt(sum(v * v for v in w.values())) or 1
    weights = [weigh(d) for d in docs]
    norms = [norm(w) for w in weights]
    index = defaultdict(list)
    for i, d in enumerate(docs):
        for t in d:
            if df[t] <= max(50, n // 100): index[t].append(i)
    for (pid, *_), d in zip(problems, asked):
        mine = weigh(d); size = norm(mine)
        shared = Counter(i for t in d for i in index.get(t, ()))
        best = []
        for i, many in shared.items():
            if many < 3: continue
            score = sum(v * weights[i].get(t, 0) for t, v in mine.items()) / (size * norms[i])
            if score >= alike: best.append((round(score, 3), i))
        for score, i in sorted(best, reverse=True)[:most]:
            found.setdefault((claims[i]['source'], claims[i]['id'], pid), ('alike', score))
    return found

def gather(get, only=None):
    found = {}
    for name, read in READERS.items():
        if only and name not in only: continue
        try: found[name] = list({c['id']: c for c in read(get)}.values())
        except Exception as e: print('REGISTRY', name, 'FAILED', type(e).__name__, e, flush=True); continue
        print('REGISTRY', name, len(found[name]), flush=True)
    return found

def load(db, claims, problems):
    """Keeps the claims, then works the candidates out again from everything held."""
    with db.transaction(), db.cursor() as cur:
        cur.executemany("""insert into claimed_result(source,source_id,title,summary,url,refs,licence,dated)
              values(%(source)s,%(id)s,%(title)s,%(summary)s,%(url)s,%(refs)s,%(licence)s,%(dated)s)
              on conflict(source,source_id) do update set title=excluded.title,summary=excluded.summary,url=excluded.url,
              refs=excluded.refs,licence=excluded.licence,dated=excluded.dated,seen_at=now()""", claims)
    held = [dict(r, id=r['source_id']) for r in db.execute('select source,source_id,title,summary,url,refs from claimed_result').fetchall()]
    found = candidates(problems, held)
    with db.transaction(), db.cursor() as cur:
        cur.execute('delete from claim_candidate')
        cur.executemany('insert into claim_candidate values(%s,%s,%s,%s,%s)', [(*k, *v) for k, v in found.items()])
    return found

def problems_from(db, records):
    """The listed problems as loaded, each with the links its own list gives for it."""
    held = {(r['source'], r['source_id']): r['problem_id'] for r in db.execute('select source,source_id,problem_id from problem_source').fetchall()}
    out = {}
    for r in records:
        pid = held.get((r['source'], r['id']))
        if not pid: continue
        was = out.get(pid, (pid, r['title'], r['statement'], []))
        out[pid] = (*was[:3], was[3] + r['refs'] + r.get('claims', []))
    return list(out.values())

def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument('--out', default=os.environ.get('FILES_DIR', '.') + '/problem-sources'); ap.add_argument('--only')
    a = ap.parse_args(argv)
    out = pathlib.Path(a.out); out.mkdir(parents=True, exist_ok=True)
    with database.connect() as db:
        database.migrate(db)
        get = sources.Fetch(out / 'cache', db)
        lists = sources.gather(get, PROBLEM_LISTS)
        problems = problems_from(db, [r for name in lists for r in lists[name]])
        claims = [c for found in gather(get, a.only.split(',') if a.only else None).values() for c in found]
        found = load(db, claims, problems)
    (out / 'claim_candidates.json').write_text(json.dumps([[*k, *v] for k, v in found.items()], indent=1), 'utf-8')
    why = Counter(w for w, _ in found.values())
    print('STORED', len(claims), 'claims;', len(problems), 'problems compared;', why['cited'], 'cited and', why['alike'], 'alike candidates')

if __name__ == '__main__':
    main()
