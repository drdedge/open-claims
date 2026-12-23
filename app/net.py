"""All requests to paper providers go through here: one rate limit per provider, shared by every process
that uses the same database, and a shared back-off when a provider says slow down."""
import time, urllib.error, urllib.parse, urllib.request

UA = {'User-Agent': 'open-claims/0.1 (+https://github.com/drdedge/open-claims)'}
# Seconds between requests. arXiv: 1 per 3 s, one connection. Zenodo guests: 60 a minute and 2000 an hour.
INTERVAL = {'arxiv': 3.0, 'zenodo': 2.0, 'europepmc': 1.0, 'biorxiv': 1.0, 'lefttosolve': 1.0, 'figshare': 2.0, 'github': 3.0,
            'plos-search': 6.0, 'plos': 30.0, 'elife': 1.0}   # PLOS: search API 10 a minute; journal site robots.txt asks 30 s
HOSTS = {'export.arxiv.org': 'arxiv', 'arxiv.org': 'arxiv', 'oaipmh.arxiv.org': 'arxiv', 'zenodo.org': 'zenodo',
         'www.ebi.ac.uk': 'europepmc', 'api.biorxiv.org': 'biorxiv', 'lefttosolve.com': 'lefttosolve',
         'api.plos.org': 'plos-search', 'journals.plos.org': 'plos', 'plos-corpus-prod.storage.googleapis.com': 'plos',          # article XML redirects here
         'corpus-prod.f505aadad1e46610c8f8563037eb3c4b.r2.cloudflarestorage.com': 'plos',          # and supplementary files here
         'api.elifesciences.org': 'elife', 'cdn.elifesciences.org': 'elife',
         'api.figshare.com': 'figshare', 'ndownloader.figshare.com': 'figshare', 's3-eu-west-1.amazonaws.com': 'figshare',
         'api.github.com': 'github', 'codeload.github.com': 'github'}
MAX_BYTES, MAX_WAIT = 40_000_000, 900

def allowed(url):
    u = urllib.parse.urlsplit(url)
    return u.scheme == 'https' and u.hostname in HOSTS

class Gate:
    """Hands out request slots. With a database, all workers share them; without, this process only."""
    def __init__(self, db=None): self.db, self.local = db, {}

    def wait(self, provider):
        gap = INTERVAL[provider]
        if self.db is None:
            now = time.monotonic(); slot = max(now, self.local.get(provider, now)); self.local[provider] = slot + gap
        else:
            with self.db.transaction():
                self.db.execute('insert into provider_gate values(%s, clock_timestamp()) on conflict do nothing', (provider,))
                r = self.db.execute('select extract(epoch from greatest(next_at - clock_timestamp(), interval \'0\'))::float w '
                                    'from provider_gate where provider=%s for update', (provider,)).fetchone()
                self.db.execute('update provider_gate set next_at=greatest(next_at, clock_timestamp()) + make_interval(secs=>%s) where provider=%s', (gap, provider))
            now = time.monotonic(); slot = now + r['w']
        if slot > now: time.sleep(slot - now)

    def back_off(self, provider, seconds):
        if self.db is None: self.local[provider] = time.monotonic() + seconds
        else: self.db.execute('update provider_gate set next_at=greatest(next_at, clock_timestamp() + make_interval(secs=>%s)) where provider=%s', (seconds, provider))

class Redirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not allowed(newurl): raise ValueError('redirected away from the provider: ' + newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)

_open = urllib.request.build_opener(Redirects).open
_default = Gate()

def get(url, gate=None, tries=5, timeout=120):
    """GET a provider address. Only the listed hosts over HTTPS, so data from outside cannot point us elsewhere."""
    gate = gate or _default
    u = urllib.parse.urlsplit(url)
    if not allowed(url): raise ValueError('not a provider address: ' + url)
    provider = HOSTS[u.hostname]
    for attempt in range(1, tries + 1):
        gate.wait(provider)
        try:
            raw = _open(urllib.request.Request(url, headers=UA), timeout=timeout).read(MAX_BYTES + 1)
            if len(raw) > MAX_BYTES: raise ValueError('response too large')
            return raw
        except urllib.error.HTTPError as e:
            if e.code not in (429, 500, 502, 503, 504) or attempt == tries: raise
            after = e.headers.get('Retry-After', '')
            gate.back_off(provider, min(int(after) if after.isdigit() else 15 * 2 ** (attempt - 1), MAX_WAIT))
        except urllib.error.URLError:
            if attempt == tries: raise
            gate.back_off(provider, 10 * attempt)
