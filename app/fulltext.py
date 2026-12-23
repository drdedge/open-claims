"""Full text of a paper from arXiv or Zenodo. Addresses are built from the record id, never taken from outside data."""
import io, json, re, urllib.parse
from .harvest import TAG
from . import net

MAX_BYTES, MAX_CHARS, MIN_CHARS = 20_000_000, 300_000, 3_000    # longer papers are cut; shorter "full text" is a failed parse

def tidy(s):
    s = s.encode('utf-8', 'ignore').decode().replace('\x00', '')
    s = re.sub(r'[ \t\xa0]+', ' ', s)
    return re.sub(r'\s*\n\s*(\n\s*)+', '\n\n', s).strip()[:MAX_CHARS]

def from_html(raw):
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(raw, 'html.parser')
    body = soup.find('article')
    if not body: return ''
    for m in body.find_all('math'): m.replace_with(f'${m.get("alttext", "")}$')   # keep the LaTeX, not the glyphs
    for t in body.find_all(['script', 'style', 'nav']): t.decompose()
    for t in body.find_all(['p', 'h1', 'h2', 'h3', 'h4', 'li', 'figcaption', 'table']): t.append('\n\n')
    return tidy(body.get_text())

def from_pdf(raw):
    from pypdf import PdfReader
    return tidy('\n\n'.join(p.extract_text() or '' for p in PdfReader(io.BytesIO(raw)).pages[:150]))

def from_jats(raw):
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(raw, 'html.parser')
    body = soup.find('body')
    if not body: return ''
    for t in body.find_all(['p', 'title', 'sec', 'caption', 'table-wrap']): t.append('\n\n')
    return tidy(body.get_text())

def from_elife(raw):
    """The body of an eLife API article: sections, paragraphs, tables and figure captions."""
    out = []
    def walk(x):
        if isinstance(x, list):
            for y in x: walk(y)
        elif isinstance(x, dict):
            for k in ('title', 'text', 'label'):
                if isinstance(x.get(k), str): out.append(x[k])
            for k in ('content', 'caption', 'assets', 'items', 'tables', 'footnotes'):
                if k in x: walk(x[k])
        elif isinstance(x, str): out.append(x)
    walk(json.loads(raw).get('body') or [])
    return tidy(re.sub(TAG, '', '\n\n'.join(out)))

def plos_article(paper_id):
    """The article's DOI if it is a PLOS one, else None."""
    m = re.search(r'10\.1371/(journal\.[a-z]+\.\d+)$', paper_id)
    return m and m[0]

# the journal site serves each journal under its own path
PLOS_JOURNALS = {'pone': 'plosone', 'pbio': 'plosbiology', 'pmed': 'plosmedicine', 'pgen': 'plosgenetics', 'pcbi': 'ploscompbiol',
                 'ppat': 'plospathogens', 'pntd': 'plosntds', 'pgph': 'globalpublichealth', 'pdig': 'digitalhealth', 'pclm': 'climate',
                 'pwat': 'water', 'pstr': 'sustainabilitytransformation', 'pmen': 'mentalhealth', 'pcsy': 'complexsystems'}

def plos_file(doi, kind):
    journal = PLOS_JOURNALS.get(doi.split('.')[2], 'plosone')
    return f'https://journals.plos.org/{journal}/article/file?id={doi}&type={kind}'

def urls(paper_id, source, gate=None):
    """(url, parser) pairs to try, best first."""
    if source == 'arxiv':
        a = paper_id.removeprefix('arxiv:')
        if not re.fullmatch(r'[a-z\-]+(\.[A-Z]{2})?/\d{7}|\d{4}\.\d{4,5}(v\d+)?', a): return
        yield f'https://arxiv.org/html/{a}', from_html
        yield f'https://arxiv.org/pdf/{a}', from_pdf
    elif source == 'zenodo' and (m := re.search(r'zenodo\.(\d+)$', paper_id)):
        rec = json.loads(net.get(f'https://zenodo.org/api/records/{m[1]}', gate))
        for f in rec.get('files', []):
            link = f.get('links', {}).get('self', '')     # a DOI for all versions redirects, so take the file's own address
            if f['key'].lower().endswith('.pdf') and f['size'] <= MAX_BYTES and link.startswith('https://zenodo.org/api/records/'):
                yield urllib.parse.quote(link, safe=':/%'), from_pdf
                return
    elif source == 'plos' and (doi := plos_article(paper_id)):
        yield plos_file(doi, 'manuscript'), from_jats
    elif source == 'elife' and (m := re.search(r'10\.7554/elife\.(\d+)', paper_id, re.I)):
        yield f'https://api.elifesciences.org/articles/{m[1]}', from_elife
    elif source == 'europepmc' and (m := re.search(r'PMC\d+', paper_id)):
        yield f'https://www.ebi.ac.uk/europepmc/webservices/rest/{m[0]}/fullTextXML', from_jats

def full_text(paper_id, source, gate=None, xml=None):
    """The text, or None if it cannot be had. A broken file must not stop the run."""
    try:
        for url, parse in urls(paper_id, source, gate):
            try:
                raw = net.get(url, gate, tries=3); text = parse(raw)
                if xml is not None and parse is from_jats: xml.append(raw)      # for the table checks, so nothing is fetched twice
            except Exception as e: print('no text from', url, e); continue
            if len(text) >= MIN_CHARS: return text
    except Exception as e: print('no text for', paper_id, e)
    return None
