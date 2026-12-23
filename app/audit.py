"""The light audit: every paper is checked before its facts are extracted.
Free text scanners from science-audit (MIT, app/vendor/science_audit) run here; a model job looks for the rest.
A finding is a lead to check, not a verdict: nobody has confirmed it."""
import html, json, logging, urllib.parse
from . import net
import pathlib, sys, tempfile
sys.path.append(str(pathlib.Path(__file__).parent / 'vendor' / 'science_audit'))     # their scanners import tools.scanners
from .vendor.science_audit import text_checks

def scan(text):
    """[(category, severity, quote or '', explanation)] from the deterministic checks. A scanner that fails must not stop the paper."""
    clean = ''.join(c for c in text if c in '\n\t' or ord(c) >= 32)
    body = ''.join(f'<p>{html.escape(p, quote=False)}</p>' for p in clean.split('\n\n') if p.strip())
    try: hits = text_checks.scan_xml_bytes(f'<article><front><article-meta/></front><body>{body}</body></article>'.encode())
    except Exception as e: logging.warning('scanners failed: %s', e); return []
    out = []
    for h in hits:
        e = h.get('evidence', {})
        found = next((e[k] for k in ('matched_text', 'match', 'snippet', 'sentence') if isinstance(e.get(k), str)), '')
        out.append((h['rule'], 'medium', found, f'{h["rule"].replace("_", " ")} (automatic check): {str(e)[:600]}'))
    return out

def table_checks(xml):
    """science-audit's closure checks on a paper's JATS tables (counts, rates, totals). [] when it cannot run."""
    try:
        from .vendor.science_audit import table_checks as t
        with tempfile.NamedTemporaryFile(suffix='.xml') as f:
            f.write(xml); f.flush()
            return t.scan_xml(f.name)
    except Exception as e: logging.warning('table checks failed: %s', e); return []

NOTICES = ('retraction', 'erratum', 'expression of concern', 'correction')

def family(model):
    """Which company's model. A finding is only disproved or upheld by somebody else's."""
    m = model.lower()
    return next((f for f, names in (('anthropic', ('claude',)), ('google', ('gemini', 'gemma')), ('openai', ('gpt', 'o3', 'o4', 'codex')), ('deepseek', ('deepseek',)), ('qwen', ('qwen',)),
                                    ('moonshot', ('kimi', 'moonshot')), ('zhipu', ('glm',)), ('meta', ('llama',)),
                                    ('mistral', ('mistral', 'mixtral', 'magistral')), ('xai', ('grok',)))
                 if any(n in m for n in names)), m)

def notices(doi, gate=None):
    """Published corrections and retractions, from Europe PMC. None means it could not be checked, [] means none listed."""
    if not doi: return None
    q = urllib.parse.urlencode({'query': f'DOI:"{doi}"', 'resultType': 'core', 'format': 'json'})
    try: hits = json.loads(net.get('https://www.ebi.ac.uk/europepmc/webservices/rest/search?' + q, gate, tries=3))['resultList']['result']
    except Exception as e: logging.warning('no correction check for %s: %s', doi, e); return None
    if not hits: return None
    listed = hits[0].get('commentCorrectionList', {}).get('commentCorrection', [])
    return [f"{c['type']}: {c.get('reference', c.get('id', ''))}" for c in listed
            if any(n in c.get('type', '').lower() for n in NOTICES)]
