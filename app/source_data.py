"""The scanners that need a paper's own files, so far only its spreadsheets (science-audit, MIT).
usage as a child process: python -m app.source_data file.xlsx ...   prints the hits as JSON."""
import io, json, os, pathlib, re, subprocess, sys, tempfile, zipfile
from . import net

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

def check(url, gate=None, keep=False):
    """(outcome, hits) for the paper at this address. Only Europe PMC papers have supplementary files we can fetch so far."""
    m = re.search(r'PMC\d+', url or '')
    if not m: return 'not run: supplementary files are only fetched from Europe PMC so far', []
    try: raw = net.get(f'https://www.ebi.ac.uk/europepmc/webservices/rest/{m[0]}/supplementaryFiles', gate, tries=1, timeout=300)
    except Exception as e: return f'not run: no supplementary files could be had ({type(e).__name__})', []
    if keep and os.environ.get('FILES_DIR'):                     # only where the licence allows
        d = pathlib.Path(os.environ['FILES_DIR']) / 'source'; d.mkdir(parents=True, exist_ok=True)
        (d / f'{m[0]}.zip').write_bytes(raw)
    with tempfile.TemporaryDirectory() as folder:
        try: _, books = unpack(raw, folder)
        except (zipfile.BadZipFile, OSError) as e: return f'failed: {type(e).__name__}', []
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
