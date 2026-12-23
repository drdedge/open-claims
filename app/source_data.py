"""The scanners that need a paper's own files, so far only its spreadsheets (science-audit, MIT).
usage as a child process: python -m app.source_data file.xlsx ...   prints the hits as JSON."""
import io, json, os, pathlib, re, subprocess, sys, tempfile, zipfile
from . import net
from .fulltext import plos_file

BOOKS, MAX_FILES, MAX_UNPACKED = ('.xlsx', '.xlsm', '.csv', '.tsv'), 30, 150_000_000

READABLE = BOOKS + ('.py', '.r', '.m', '.jl', '.ipynb', '.md', '.txt', '.c', '.cpp', '.rs', '.f90', '.sh', '.yml', '.toml')

def unpack(raw, folder, kinds=BOOKS):
    """(names inside, files written). An archive from outside: our own file names, a count limit and a size limit."""
    names, out, size = [], [], 0
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        for n, i in enumerate(z.infolist()):
            if i.is_dir(): continue
            names.append(f'{i.filename[:150]} ({i.file_size} bytes)')
            path = pathlib.PurePosixPath(i.filename)
            suffix = path.suffix.lower()
            if suffix not in kinds or len(out) >= MAX_FILES or size + i.file_size > MAX_UNPACKED: continue
            size += i.file_size
            p = pathlib.Path(folder) / f'{n}_{re.sub(r"[^A-Za-z0-9_-]", "_", path.stem)[-60:]}{suffix}'
            p.write_bytes(z.read(i)); out.append(p)
    return names, out

def examine(paths):
    """{'hits': spreadsheet scanner hits, 'previews': the top of each file}. In a child process, so that a hostile
    or huge file cannot take the loader down with it. Nothing from the files is ever run."""
    keep = {k: v for k, v in os.environ.items() if k == 'PATH' or k.startswith('PYTHON')}       # no secrets for the parser
    try:
        r = subprocess.run([sys.executable, '-m', 'app.source_data', *map(str, paths)], capture_output=True, timeout=300,
                           cwd=pathlib.Path(__file__).resolve().parents[1], env=keep)
        if r.returncode == 0: return json.loads(r.stdout)
    except (subprocess.TimeoutExpired, ValueError, OSError): pass
    return {'hits': [], 'previews': [], 'failed': True}

MAX_DATA_FILES, MAX_DATA_BYTES = 6, 60_000_000

def elife_files(number, gate):
    """[(name, address)] of the source-data spreadsheets and archives in an eLife article."""
    article = json.loads(net.get(f'https://api.elifesciences.org/articles/{number}', gate, tries=2))
    found = {}
    def walk(x):
        if isinstance(x, list):
            for y in x: walk(y)
        elif isinstance(x, dict):
            for f in [*x.get('sourceData', []), *x.get('additionalFiles', [])]:
                name, address = str(f.get('filename', '')), str(f.get('uri', ''))
                if name.lower().endswith(BOOKS + ('.zip',)) and address.startswith('https://cdn.elifesciences.org/'): found[name] = address
            for v in x.values(): walk(v)
    walk(article)
    return list(found.items())

def plos_files(doi, gate):
    """[(name, address)] of the supplementary spreadsheets and archives, as the article's XML lists them."""
    xml = net.get(plos_file(doi, 'manuscript'), gate, tries=2).decode('utf-8', 'replace')
    kinds = {'spreadsheetml.sheet': '.xlsx', 'ms-excel.sheet.macroenabled': '.xlsm', 'text/csv': '.csv', 'tab-separated': '.tsv', '/zip': '.zip'}
    out = []
    for tag in re.findall(r'<supplementary-material\b[^>]*>', xml):
        ident, mime = re.search(r'\sid="([a-z]+\.\d+\.s\d+)"', tag), re.search(r'mimetype="([^"]+)"', tag)
        suffix = mime and next((s for k, s in kinds.items() if k in mime[1].lower()), None)
        if ident and suffix: out.append((ident[1] + suffix, plos_file('10.1371/journal.' + ident[1], 'supplementary')))
    return out

def download(files, folder, gate, keep_as, missed):
    """Write up to the limits into folder; spreadsheets inside archives are unpacked. Returns the spreadsheet paths."""
    books, total = [], 0
    for n, (name, address) in enumerate(files[:MAX_DATA_FILES]):
        try: raw = net.get(address, gate, tries=2, timeout=300)
        except Exception as e: print('no file from', address, type(e).__name__); missed.append(name); continue
        total += len(raw)
        if total > MAX_DATA_BYTES: break
        safe = f'{n}_' + re.sub(r'[^A-Za-z0-9_.-]', '_', name)[-80:]
        if keep_as:
            d = pathlib.Path(os.environ['FILES_DIR']) / 'source' / keep_as; d.mkdir(parents=True, exist_ok=True); (d / safe).write_bytes(raw)
        if safe.lower().endswith('.zip'):
            inside = pathlib.Path(folder) / f'z{n}'; inside.mkdir()
            try: books += unpack(raw, inside)[1]
            except (zipfile.BadZipFile, OSError): continue
        else:
            p = pathlib.Path(folder) / safe; p.write_bytes(raw); books.append(p)
    return books

def check(url, gate=None, keep=False):
    """(outcome, hits) for the paper at this address. Supplementary files are fetched from Europe PMC, PLOS and eLife."""
    url = url or ''
    pmc, plos = re.search(r'PMC\d+', url), re.search(r'10\.1371/journal\.[a-z]+\.\d+', url)
    elife = re.match(r'https://elifesciences\.org/articles/(\d{1,8})$', url)
    if not (pmc or plos or elife): return 'not run: supplementary files are only fetched from Europe PMC, PLOS and eLife so far', []
    keep = bool(keep and os.environ.get('FILES_DIR'))             # only where the licence allows
    with tempfile.TemporaryDirectory() as folder:
        try:
            if pmc:
                raw = net.get(f'https://www.ebi.ac.uk/europepmc/webservices/rest/{pmc[0]}/supplementaryFiles', gate, tries=1, timeout=300)
                if keep:
                    d = pathlib.Path(os.environ['FILES_DIR']) / 'source'; d.mkdir(parents=True, exist_ok=True)
                    (d / f'{pmc[0]}.zip').write_bytes(raw)
                try: books = unpack(raw, folder)[1]
                except (zipfile.BadZipFile, OSError) as e: return f'failed: {type(e).__name__}', []
            else:
                files = plos_files(plos[0], gate) if plos else elife_files(elife[1], gate)
                missed = []
                books = download(files, folder, gate, keep and (plos[0].replace('/', '_') if plos else f'elife_{elife[1]}'), missed)
                if missed and not books: return f'failed: {len(missed)} data files could not be downloaded', []
        except Exception as e: return f'not run: no supplementary files could be had ({type(e).__name__})', []
        if not books: return 'not run: the supplementary files hold no spreadsheets', []
        result = examine(books)
        if result.get('failed'): return 'failed: the scanner stopped with an error', []
        return f'ran on {len(books)} spreadsheets', result['hits']

def preview(path):
    """The top of one file, as text."""
    try:
        if path.suffix.lower() in ('.xlsx', '.xlsm'):
            from openpyxl import load_workbook
            wb = load_workbook(path, read_only=True, data_only=True)
            return '\n'.join(f'[{ws.title}] ' + ' / '.join(', '.join(str(c)[:30] for c in row[:12]) for row in ws.iter_rows(max_row=4, values_only=True))
                             for ws in wb.worksheets[:6])[:800]
        readme = 'readme' in path.name.lower()
        with open(path, encoding='utf-8') as f: return ''.join(f.readlines(6000)[:60 if readme else 12])[:2500 if readme else 600]
    except Exception: return ''

if __name__ == '__main__':
    from .vendor.science_audit import source_data_forensics as sdf
    paths = [pathlib.Path(p) for p in sys.argv[1:]]
    books = [p for p in paths if p.suffix.lower() in BOOKS]
    ordered = sorted(paths, key=lambda p: ('readme' not in p.name.lower(), p.suffix.lower() not in BOOKS, p.name))
    previews = [f'--- {p.name}\n{t}' for p in ordered[:12] if (t := preview(p))]
    print(json.dumps({'hits': sdf.scan_paper(books)[:20] if books else [], 'previews': previews}, default=str))
