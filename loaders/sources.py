"""Gather open problems from public lists, find the same problem across them, and load them.

usage: python -m loaders.sources [--out DIR] [--only tcs500,topp]

Each list has one reader that returns records; nothing here copies a list into the repository. Every address fetched
is kept in the cache folder for a day, so a stopped run carries on without asking again and a later run sees what changed."""
import argparse, csv, hashlib, html, io, json, os, pathlib, re, time, urllib.parse
from app import db as database, net, reconcile
from app.match import add_problems, rebuild_df

LTS = 'https://lefttosolve.com'
AIXIV_CS = ('cs.',)
ISIT_CS = {'cryptography', 'complexity', 'algorithms', 'coding-information', 'logic', 'learning-theory', 'computability',
           'automata', 'discrete-geometry', 'quantum', 'optimization-games'}

MAX_AGE = 86400

class Fetch:
    def __init__(self, cache, db=None, get=None):
        self.cache = pathlib.Path(cache); self.cache.mkdir(parents=True, exist_ok=True)
        self.gate, self.get = net.Gate(db), get or net.get

    def __call__(self, url, fresh=False):
        f = self.cache / hashlib.sha256(url.encode()).hexdigest()
        if not fresh and f.exists() and time.time() - f.stat().st_mtime < MAX_AGE: return f.read_text('utf-8')
        raw = self.get(url, self.gate).decode('utf-8', 'replace')
        tmp = f.with_suffix('.part'); tmp.write_text(raw, 'utf-8'); tmp.replace(f)
        return raw

def record(source, ident, title, statement, url, status='open', fields=(), refs=(), keys=(), **extra):
    """status: 'open', 'claimed' (someone says they settled it) or 'solved', as the list itself says."""
    return dict(source=source, id=ident, title=' '.join(title.split()), statement=statement.strip(), url=url,
                status=status, fields=[f for f in fields if f], refs=list(refs), keys=list(keys), **extra)

def text_of(fragment):
    fragment = re.sub(r'<(script|style)\b.*?</\1>', ' ', fragment, flags=re.S)
    return ' '.join(html.unescape(re.sub(r'</?[A-Za-z][^<>]*>', ' ', fragment)).split())

# --- one reader per list -------------------------------------------------------------------------------------------

def lts_cs(get):
    listed = json.loads(get('https://raw.githubusercontent.com/lefttosolve2/open-math-agents/main/content/cs/problems.json'))
    state = {p['id']: p.get('status') for p in json.loads(get(LTS + '/api/cs'))['problems']}
    for p in listed['problems']:
        said = ' '.join(str(p.get(k) or '') for k in ('listed', 'known', 'known_by', 'statement'))
        yield record('cs', p['id'], p['title'], p['statement'], f"{LTS}/cs/p/{p['id']}",
                     'open' if state.get(p['id'], 'open') == 'open' else 'solved', [p.get('field')], p.get('sources') or [],
                     re.findall(r'TCS-\d{4}', said))

def tcs500(get):
    base = 'https://vaclavrozhon.github.io/TCS500/'
    for r in csv.DictReader(io.StringIO(get(base + 'catalog.csv').lstrip('\ufeff'))):
        yield record('tcs500', r['id'].lower(), r['title'], r['formal'] or r['summary'], f"{base}#{r['id']}",
                     'claimed' if r['public_solution_likely'] == 'True' else 'open', [r['area']],
                     re.findall(r'https?://[^\s|]+', r['references']), [r['id']],
                     lean=r['lean_url'], checked=r['reviewed_on'], summary=r['summary'])

def isitsolved(get):
    base, url, listed = 'https://isitsolved.com', '/api/open?limit=600', []
    while url:
        page = json.loads(get(urllib.parse.urljoin(base, url)))
        listed += page['problems']; url = page.get('next')
    for p in listed:
        if p['status'] != 'open' or not set(p.get('subjects') or []) & ISIT_CS: continue
        d = json.loads(get(f"{base}/api/open/{p['id']}"))
        yield record('isitsolved', p['id'].lower(), p['name'], (d.get('pa') or {}).get('statement') or d.get('statement') or '',
                     f"{base}/open/{p['id']}", 'open', p.get('subjects') or [],
                     [s['url'] for s in d.get('sources') or [] if s.get('url')], checked=d.get('checked'))

def holdouts(get):
    base = 'https://wiki.bbchallenge.org/w/images/'
    for size, path in (('6 states, 2 symbols', '0/07/BB6_holdouts_515.txt'), ('2 states, 5 symbols', 'c/cc/BB2x5_Rocq_holdouts_37.txt'),
                       ('3 states, 3 symbols', '7/71/3x3_holdout_6.txt')):
        for line in get(base + path).splitlines():
            m = re.match(r'\s*([0-9A-Z-]{3,}(?:_[0-9A-Z-]+)+)', line)
            if not m: continue
            tm = m[1]
            yield record('bbchallenge', tm, f'Does the Turing machine {tm} halt?',
                         f'Does the Turing machine {tm} ({size}, standard text format), started on the all-zero tape, ever halt?',
                         f'https://wiki.bbchallenge.org/wiki/{tm}', 'open', ['Computability & small machines'], [base + path], [tm])

def aixiv(get):
    base, seen, offset = 'https://aixiv.online/api/v1/problems', {}, 0
    while True:
        page = json.loads(get(f'{base}?format=json&limit=500&offset={offset}'))['problems']
        before = len(seen); seen.update({p['slug']: p for p in page})
        if len(seen) == before: break
        offset += 500
    for slug, p in sorted(seen.items()):
        if not str(p.get('area')).startswith(AIXIV_CS): continue
        claimed = bool(p.get('settling_results'))
        d = {} if claimed else json.loads(get(f'{base}/{slug}?format=json'))
        yield record('aixiv', slug, p['name'], d.get('statement') or p['name'], p['url'], 'claimed' if claimed else 'open', [p['area']],
                     [f'https://arxiv.org/abs/{x}' for x in re.findall(r'arXiv:(\d{4}\.\d{4,5})', d.get('status_text') or '')],
                     [f"erdos-{p['erdos_problem']}"] if p.get('erdos_problem') else [], note=d.get('status_text', ''))

def topp(get):
    for n in range(1, 79):
        url = f'https://topp.openproblem.net/p{n}'
        page = get(url)
        title = re.search(r'<title>\s*TOPP:\s*Problem \d+:\s*(.*?)</title>', page, re.S)
        parts = {text_of(k): v for k, v in re.findall(r'<dt>(.*?)</dt>\s*<dd>(.*?)</dd>', page, re.S)}
        if not title or 'Statement' not in parts: print('TOPP could not read', url); continue
        said = text_of(parts.get('Status/Conjectures', ''))
        solved = re.match(r'(solved|settled|closed|answered|resolved|proved|disproved)\b', said, re.I)
        yield record('topp', f'topp-{n}', text_of(title[1]), text_of(parts['Statement']), url,
                     'solved' if solved else 'open' if re.match(r'open\b', said, re.I) else 'claimed', ['Computational geometry'],
                     re.findall(r'href=[\'"](https?://(?:arxiv\.org|doi\.org)/[^\'"]+)', page), [f'topp-{n}'], note=said[:300])

def lts_chemistry(get):
    listed = json.loads(get('https://raw.githubusercontent.com/lefttosolve2/open-math-agents/main/content/chemistry/problems.json'))
    state = {p['id']: p.get('status') for p in json.loads(get(LTS + '/api/chemistry'))['problems']}
    for p in listed['problems']:
        yield record('chemistry', p['id'], p['title'], p['statement'], f"{LTS}/chemistry/p/{p['id']}",
                     'open' if state.get(p['id'], 'open') == 'open' else 'solved', [p.get('field')], p.get('sources') or [])

def markdown_links(text):
    return [u.rstrip('.,;') for u in re.findall(r'https?://[^\s)\]"<>]+', text)]

def oqp(get):
    """openquantumproblems.com, from the one-file version it publishes for agents (CC BY 4.0)."""
    for part in re.split(r'^## (?=[A-Z]+\d+ · )', get('https://openquantumproblems.com/llms-full.txt'), flags=re.M)[1:]:
        head, _, body = part.partition('\n')
        ident, title = head.split(' · ', 1)
        section = {m[1]: m[2].strip() for m in re.finditer(r'^### ([^\n]+)\n(.*?)(?=^##|^# |\Z)', body, re.M | re.S)}
        said = re.search(r'Status: ([A-Za-z ]+)\.', body)
        said = said[1].lower() if said else ''
        claimed = markdown_links(section.get('Claimed solution', ''))
        yield record('oqp', ident.lower(), title, section.get('Statement') or title, f'https://openquantumproblems.com/p/{ident}',
                     {'open': 'open', 'improved': 'open', 'solved': 'solved'}.get(said, 'claimed'), ['Quantum'], [],
                     claims=claimed)

def physics_commons(get):
    """OpenRSI Physics Commons (text CC BY 4.0). Its list carries a short summary; the full statement is on its site."""
    listed = json.loads(get('https://raw.githubusercontent.com/OpenRSI-Foundation/physics-commons/main/problems/index.json'))
    for p in listed['problems']:
        said = p['status']
        yield record('physics', p['id'].lower(), p['title'], p.get('summary') or p['title'], p['page'],
                     'solved' if said == 'solved' else 'claimed' if said in ('solved by AI', 'disputed') else 'open',
                     [p.get('field'), p.get('subfield')], p.get('sources') or [], note=said)

READERS = {'cs': lts_cs, 'tcs500': tcs500, 'isitsolved': isitsolved, 'bbchallenge': holdouts, 'aixiv': aixiv, 'topp': topp,
           'chemistry': lts_chemistry, 'oqp': oqp, 'physics': physics_commons}

def gather(get, only=None):
    """{source: records}. A list that fails is named and left out; the others still load."""
    found = {}
    for name, read in READERS.items():
        if only and name not in only: continue
        try: found[name] = list(read(get))
        except Exception as e: print('SOURCE', name, 'FAILED', type(e).__name__, e, flush=True); continue
        print('SOURCE', name, len(found[name]), flush=True)
    return found

# --- into the database ----------------------------------------------------------------------------------------------

def load(db, records):
    """Every record is kept with the problem it was found to be. Only one row per problem goes in the problem index,
    and an entry Left to Solve already has is never added a second time."""
    # Left to Solve's ids for entries taken from TCS500 carry its number: b2-tcs-0771, tcs500-0022-...
    have = [dict(source='lts', id=r['id'], title=r['title'], statement=r['text'], url=r['url'], refs=[],
                 keys=[f'TCS-{n}' for n in re.findall(r'tcs(?:500)?-(\d{4})', r['id'])])
            for r in db.execute("select id,title,text,url from problem where kind in ('open','unformalized','biology')").fetchall()]
    same, possible = reconcile.match(have + records)
    new = []
    with db.transaction():
        for r in records:
            top = same[(r['source'], r['id'])]
            pid = top[1] if top[0] in ('lts', 'cs') else f'{top[0]}:{top[1]}'
            db.execute("""insert into problem_source(source,source_id,problem_id,title,url,status) values(%s,%s,%s,%s,%s,%s)
                  on conflict(source,source_id) do update set problem_id=excluded.problem_id,title=excluded.title,
                  url=excluded.url,status=excluded.status,seen_at=now()""",
                  (r['source'], r['id'], pid, r['title'], r['url'], r['status']))
            if top == (r['source'], r['id']):
                new.append((pid if r['source'] != 'cs' else r['id'], r['source'], r['title'], r['statement'], r['fields'], r['url'],
                            r['status'] != 'open'))
    add_problems(db, new)
    rebuild_df(db)
    return same, possible, len(new)

def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument('--out', default=os.environ.get('FILES_DIR', '.') + '/problem-sources'); ap.add_argument('--only')
    a = ap.parse_args(argv)
    out = pathlib.Path(a.out); out.mkdir(parents=True, exist_ok=True)
    with database.connect() as db:
        database.migrate(db)
        found = gather(Fetch(out / 'cache', db), a.only.split(',') if a.only else None)
        records = [r for name in found for r in found[name]]
        same, possible, added = load(db, records)
    for name, data in (('records.json', records), ('same.json', [[list(k), list(v)] for k, v in same.items() if k != v]),
                       ('possible.json', possible)):
        (out / name).write_text(json.dumps(data, ensure_ascii=False, indent=1), 'utf-8')
    print('LOADED', added, 'problems from', len(records), 'records;', len(possible), 'possible duplicates to check')

if __name__ == '__main__':
    main()
