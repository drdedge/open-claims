"""Metadata and abstracts from providers that publish a way to harvest them.
Each page is stored together with the place to carry on from, so a stopped run resumes and nothing is fetched twice.
usage: python -m app.harvest <arxiv|zenodo|europepmc|biorxiv|medrxiv|plos|elife> [--since 2026-12-01] [--max 1000] [--set physics:physics:chem-ph]"""
import argparse, datetime, html, json, re, urllib.parse, xml.etree.ElementTree as ET
from . import db as database, net

NS = {'o': 'http://www.openarchives.org/OAI/2.0/', 'a': 'http://arxiv.org/OAI/arXiv/', 'dc': 'http://purl.org/dc/elements/1.1/'}

TAG = r'</?[A-Za-z][\w:.-]*(?:\s[^<>]*)?/?>|<!--.*?-->'    # a tag starts with a name, so "p <0.001 ... CRP >20" is kept

def clean(s):
    s = ' '.join(html.unescape(re.sub(TAG, ' ', s or '')).split())
    return s.encode('utf-8', 'ignore').decode().replace('\x00', '')

def oai(base, prefix, state, since, setspec):
    q = {'verb': 'ListRecords', 'resumptionToken': state} if state else {'verb': 'ListRecords', 'metadataPrefix': prefix, 'from': since, **({'set': setspec} if setspec else {})}
    raw = yield base + '?' + urllib.parse.urlencode(q)
    if b'<!DOCTYPE' in raw[:2000]: raise ValueError('unexpected document type in XML')
    root = ET.fromstring(raw)
    err = root.find('o:error', NS)
    if err is not None and err.get('code') != 'noRecordsMatch': raise ValueError(f'OAI error {err.get("code")}')
    return root, root.findtext('.//o:resumptionToken', '', NS) or None

def arxiv(state, since, setspec):
    root, token = yield from oai('https://oaipmh.arxiv.org/oai', 'arXiv', state, since, setspec)
    rows = []
    for r in root.findall('.//o:record', NS):
        m = r.find('.//a:arXiv', NS)
        if m is None: continue
        f = lambda k: m.findtext('a:' + k, '', NS)
        # an old paper that was only revised: 'created' can carry the new date, so the id's year and month decide too
        if f('created') < since or '/' in f('id') or f('id')[:4] < since[2:4] + since[5:7]: continue
        rows.append(dict(source='arxiv', ident=f('id'), doi=f('doi') or None, title=f('title'), abstract=f('abstract'), date=f('created'),
                         licence=f('license') or None, url='https://arxiv.org/abs/' + f('id'), topics=f('categories').split()))
    return rows, token

def zenodo(state, since, setspec):
    root, token = yield from oai('https://zenodo.org/oai2d', 'oai_dc', state, since, setspec)
    rows = []
    for r in root.findall('.//o:record', NS):
        f = lambda k: [e.text or '' for e in r.findall('.//dc:' + k, NS)]
        oid = r.findtext('.//o:identifier', '', NS).rsplit(':', 1)[-1]
        date = max([d for d in f('date') if re.match(r'\d{4}-', d)] or [''])
        if not f('title') or date < since: continue
        doi = next((x for x in f('identifier') if '10.5281/' in x), None)
        rows.append(dict(source='zenodo', ident=oid, doi=doi and doi.replace('https://doi.org/', ''), title=f('title')[0], abstract=' '.join(f('description')),
                         date=date, licence=next((x for x in f('rights') if 'creativecommons' in x), None), url=f'https://zenodo.org/records/{oid}', topics=[]))
    return rows, token

def zenodo_search(state, since, setspec):
    """Zenodo records that match a search, newest first. For finding papers that say which problem they answer.
    --set is the search; Zenodo pages of 25 are what it serves without a key."""
    page = int(state or 1)
    q = {'q': setspec, 'sort': 'mostrecent', 'size': 25, 'page': page}
    d = json.loads((yield 'https://zenodo.org/api/records?' + urllib.parse.urlencode(q)))
    hits = d['hits']['hits']
    rows = []
    for h in hits:
        m = h['metadata']
        if (m.get('publication_date') or '') < since: continue
        licence = (m.get('license') or {}).get('id')
        rows.append(dict(source='zenodo', ident=str(h['id']), doi=h.get('doi'), title=m.get('title'), abstract=m.get('description'),
                         date=m.get('publication_date'), licence=licence, url=f'https://zenodo.org/records/{h["id"]}', topics=[]))
    return rows, str(page + 1) if hits and page * 25 < d['hits']['total'] else None

def europepmc(state, since, setspec):
    today = datetime.date.today().isoformat()
    q = {'query': f'OPEN_ACCESS:y AND HAS_ABSTRACT:y AND FIRST_PDATE:[{since} TO {today}]' + (f' AND ({setspec})' if setspec else ''),
         'format': 'json', 'resultType': 'core', 'pageSize': 100, 'cursorMark': state or '*'}
    d = json.loads((yield 'https://www.ebi.ac.uk/europepmc/webservices/rest/search?' + urllib.parse.urlencode(q)))
    items = d['resultList']['result']
    rows = [dict(source='europepmc', ident=r.get('pmcid') or r['id'], doi=r.get('doi'), title=r.get('title'), abstract=r.get('abstractText'),
                 date=r.get('firstPublicationDate'), licence=r.get('license'), url=f'https://europepmc.org/article/PMC/{r["pmcid"]}' if r.get('pmcid') else f'https://europepmc.org/article/{r["source"]}/{r["id"]}',
                 topics=[]) for r in items]
    nxt = d.get('nextCursorMark')
    return rows, nxt if items and nxt != state else None

def rxiv(server):
    def page(state, since, setspec):
        cursor = int(state or 0)
        d = json.loads((yield f'https://api.biorxiv.org/details/{server}/{since}/{datetime.date.today().isoformat()}/{cursor}'))
        items = d.get('collection', [])
        rows = [dict(source=server, ident=r['doi'], doi=r['doi'], title=r['title'], abstract=r['abstract'], date=r['date'], licence=r.get('license'),
                     url=f'https://www.{server}.org/content/{r["doi"]}', topics=[]) for r in items]
        cursor += len(items)
        return rows, str(cursor) if items and cursor < int(d['messages'][0].get('total', 0)) else None
    return page

def plos(state, since, setspec):
    """PLOS search API. Every PLOS article is openly licensed (CC BY, or CC0 for some government authors)."""
    start = int(state or 0)
    q = {'q': setspec or '*:*', 'fq': ['doc_type:full', f'publication_date:[{since}T00:00:00Z TO *]'], 'wt': 'json', 'rows': 100,
         'start': start, 'sort': 'publication_date asc,id asc', 'fl': 'id,title,abstract,publication_date'}
    d = json.loads((yield 'https://api.plos.org/search?' + urllib.parse.urlencode(q, doseq=True)))['response']
    rows = [dict(source='plos', ident=r['id'], doi=r['id'], title=r.get('title'), abstract=' '.join(r.get('abstract') or []),
                 date=r.get('publication_date', '')[:10], licence='cc-by', url=f'https://journals.plos.org/plosone/article?id={r["id"]}', topics=[])
            for r in d['docs']]
    start += len(d['docs'])
    return rows, str(start) if d['docs'] and start < d['numFound'] else None

ELIFE_TYPES = ('research-article', 'research-advance', 'short-report', 'tools-resources')

def elife(state, since, setspec):
    """eLife public API, newest version first (it ignores date filters), stopping at versions older than `since`.
    The list has no abstracts, so each new research article on the page is asked for once."""
    page = int(state or 1)
    q = {'page': page, 'per-page': 20, 'order': 'desc'}
    d = json.loads((yield 'https://api.elifesciences.org/articles?' + urllib.parse.urlencode(q)))
    rows = []
    for item in d['items']:
        if (item.get('published') or '') < since: continue     # an old paper with a new version
        if item.get('type') not in ELIFE_TYPES or not re.fullmatch(r'\d{1,8}', str(item.get('id'))): continue
        a = json.loads((yield f'https://api.elifesciences.org/articles/{item["id"]}'))
        abstract = ' '.join(b.get('text', '') for b in (a.get('abstract') or {}).get('content', []))
        rows.append(dict(source='elife', ident=str(a['id']), doi=a.get('doi'), title=a.get('title'), abstract=abstract,
                         date=(a.get('published') or '')[:10], licence=(a.get('copyright') or {}).get('license'),
                         url=f'https://elifesciences.org/articles/{a["id"]}', topics=[]))
    newer = d['items'] and (d['items'][-1].get('versionDate') or '') >= since
    return rows, str(page + 1) if newer and page * 20 < d['total'] else None

SOURCES = {'zenodo-search': zenodo_search, 'plos': plos, 'elife': elife, 'arxiv': arxiv, 'zenodo': zenodo, 'europepmc': europepmc, 'biorxiv': rxiv('biorxiv'), 'medrxiv': rxiv('medrxiv')}

def run(db, source, since, setspec='', limit=1000, get=None):
    """Harvest until the source is exhausted or about `limit` records have been read. Returns papers added."""
    from loaders.load import add_paper
    get = get or (lambda url: net.get(url, net.Gate(db)))
    key = f'{source}|{since}|{setspec}'
    row = db.execute('select token, done from harvest_state where key=%s', (key,)).fetchone()
    if row and row['done']: return 0
    state, added, seen = row and row['token'], 0, 0
    while seen < limit:
        step = SOURCES[source](state, since, setspec)
        url = next(step)
        while True:                                          # a page may need more than one request
            try: url = step.send(get(url))
            except StopIteration as end: rows, state = end.value; break
        with db.transaction():                              # the rows and the place to resume from, together
            for r in rows:
                seen += 1
                added += add_paper(db, r['source'], r['ident'], r['doi'], clean(r['title']), clean(r['abstract']), r['date'], r['licence'], r['url'], r['topics'])
            db.execute('insert into harvest_state values(%s,%s,%s) on conflict(key) do update set token=excluded.token, done=excluded.done',
                       (key, state, state is None))
        print(f'{source}: {seen} read, {added} new', flush=True)
        if not state: break
    return added

if __name__ == '__main__':
    ap = argparse.ArgumentParser(); ap.add_argument('source', choices=SOURCES)
    ap.add_argument('--since', default=(datetime.date.today() - datetime.timedelta(days=2)).isoformat())
    ap.add_argument('--set', default='', dest='setspec'); ap.add_argument('--max', type=int, default=1000); a = ap.parse_args()
    with database.connect() as db:
        database.migrate(db)
        print('papers added', run(db, a.source, a.since, a.setspec, a.max))
