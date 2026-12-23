"""The data and code a paper points to. Fetched within a size cap, described, never run.
The description (file names, a README, table headers, the top of some code) goes to the audit reader beside the paper."""
import json, os, pathlib, re, tempfile, urllib.error
from . import net, source_data

MAX_LINKS, MAX_TOTAL = 3, 60_000_000
PATTERNS = (('zenodo', r'(?:10\.5281/zenodo\.|zenodo\.org/records?/)(\d{4,9})'),
            ('figshare', r'(?:10\.6084/m9\.figshare\.|figshare\.com/articles/(?:[\w.-]+/){0,3})(\d{5,10})'),
            ('github', r'github\.com/([A-Za-z0-9][\w-]{0,38}/[\w.-]{1,100})'),
            ('osf', r'(?:osf\.io/|10\.17605/OSF\.IO/)([A-Za-z0-9]{5})\b'),
            ('dryad', r'(10\.5061/dryad\.[a-z0-9]+)'))

def links(text):
    """[(host, key)] the paper points to, those nearest a "data or code available" statement first."""
    marks = [m.start() for m in re.finditer(r'(?i)(data|code|software) (and \w+ )?availab|available (at|from|on)\b|supporting data', text)]
    found = {}
    for host, pattern in PATTERNS:
        for m in re.finditer(pattern, text, re.I):
            key = m[1].rstrip('.').removesuffix('.git')
            near = min((abs(m.start() - x) for x in marks), default=len(text))
            found[host, key] = min(near, found.get((host, key), near))
    return sorted(found, key=found.get)

def record(host, key, gate):
    """(address, version, licence, [(name, bytes or None, download address)])"""
    get = lambda u: json.loads(net.get(u, gate, tries=2))
    if host == 'zenodo':
        r = get(f'https://zenodo.org/api/records/{key}')
        files = [(f['key'], f['size'], f['links']['self']) for f in r.get('files', [])]
        return (f'https://zenodo.org/records/{key}', str(r.get('metadata', {}).get('version') or r.get('id')),
                (r.get('metadata', {}).get('license') or {}).get('id', ''), files)
    if host == 'figshare':
        r = get(f'https://api.figshare.com/v2/articles/{key}')
        return (f'https://figshare.com/articles/_/{key}', str(r.get('version', '')), (r.get('license') or {}).get('name', ''),
                [(f['name'], f['size'], f['download_url']) for f in r.get('files', [])])
    if host == 'github':
        r = get(f'https://api.github.com/repos/{key}')
        sha = get(f'https://api.github.com/repos/{key}/commits/HEAD')['sha']
        # GitHub states no zip size, so the repository's size (in KB) stands in for it
        return (f'https://github.com/{key}', sha, (r.get('license') or {}).get('spdx_id', ''),
                [('repository.zip', r.get('size', 0) * 1024, f'https://codeload.github.com/{key}/zip/{sha}')])
    raise LookupError('not fetched from this host yet')

def fetch(text, gate=None, keep=False):
    """One dict per link: url, version, licence, bytes, status, inventory, hits."""
    out, total = [], 0
    for host, key in links(text)[:MAX_LINKS]:
        d = {'url': f'{host}:{key}', 'version': '', 'licence': '', 'bytes': 0, 'status': '', 'inventory': '', 'hits': []}
        out.append(d)
        try: d['url'], d['version'], d['licence'], files = record(host, key, gate)
        except LookupError as e: d['status'] = str(e); continue
        except urllib.error.HTTPError as e: d['status'] = 'link is dead or private' if e.code == 404 else f'could not be read ({e.code})'; continue
        except Exception as e: d['status'] = f'could not be read ({type(e).__name__})'; continue
        d['bytes'] = sum(n or 0 for _, n, _ in files)
        listing = [f'{name} ({n or "?"} bytes)' for name, n, _ in files[:60]]
        with tempfile.TemporaryDirectory() as folder:
            paths = []
            for i, (name, n, address) in enumerate(files[:20]):
                if total + (n or 0) > MAX_TOTAL: continue
                try: raw = net.get(address, gate, tries=2)
                except Exception: continue
                total += len(raw)
                if keep and os.environ.get('FILES_DIR') and re.search(r'(?i)^(cc|mit|apache|bsd|creative)', d['licence'] or ''):
                    k = pathlib.Path(os.environ['FILES_DIR']) / 'linked' / host; k.mkdir(parents=True, exist_ok=True)
                    (k / f'{re.sub(r"[^A-Za-z0-9_-]", "_", key)}_{i}').write_bytes(raw)
                p = pathlib.Path(folder) / f'{i}_{re.sub(r"[^A-Za-z0-9_.-]", "_", pathlib.PurePosixPath(name).name)[-60:]}'
                p.write_bytes(raw)
                if p.suffix.lower() == '.zip':
                    inside = pathlib.Path(folder) / f'z{i}'; inside.mkdir()
                    try: names, got = source_data.unpack(raw, inside, source_data.READABLE)
                    except Exception: listing.append(f'{name}: not a readable zip'); continue
                    listing += [f'  {x}' for x in names[:80]]; paths += got
                else: paths.append(p)
            result = source_data.examine(paths) if paths else {'hits': [], 'previews': []}
        d['hits'] = result['hits']
        d['status'] = 'empty: no files' if not files else 'read' if paths else 'listed only: too large or not downloadable'
        d['inventory'] = '\n'.join(listing + result['previews'])[:8000]
    return out

def describe(rows):
    """What the audit reader is shown about the links."""
    return '\n\n'.join(f'{r["url"]} (version {r["version"] or "unknown"}, licence {r["licence"] or "none stated"}): {r["status"]}\n{r["inventory"]}'
                       for r in rows)[:20000]
