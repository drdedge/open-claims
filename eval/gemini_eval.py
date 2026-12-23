#!/usr/bin/env python3
"""Can a Gemini model do the pipeline's steps, and at what cost? No database needed.

  python3 eval/gemini_eval.py --project my-project                 # Vertex AI, signed in with gcloud (Cloud Shell)
  GEMINI_API_KEY=... python3 eval/gemini_eval.py                   # or an AI Studio key

audit:   30 chemistry and 8 biology papers, fetched in full. Scored on cost and on how many quotes are literally in the paper.
extract: the same papers, the same way.
planted: one number in the abstract of up to 15 of those papers is changed. Does the audit catch it?
disprove: told about that real error it should say "stands"; told about an error that is not there, "disproved".
judge:   biology claim and problem pairs that Claude readers already judged. Scored on agreement with the links that
         survived a second and third Claude reader. That is a reference, not ground truth.
"""
import argparse, concurrent.futures as cf, gzip, json, logging, os, pathlib, random, re, subprocess, sys, time, urllib.error, urllib.request
logging.getLogger('pypdf').setLevel(logging.CRITICAL)      # hundreds of harmless font warnings
ROOT = pathlib.Path(__file__).resolve().parents[1]; sys.path.insert(0, str(ROOT))
from app import net
from app.fulltext import full_text
from app.prompts import PROMPTS
from worker.worker import render

# US dollars per million tokens (input, output including thinking). Check current prices before relying on them.
PRICES = {'gemini-helium': (1.50, 7.50), 'gemini-4-hydrogen': (1.50, 7.50), 'gemini-3.1-flash-lite': (0.25, 1.50),
          # open models sold as managed APIs on Vertex AI, named publisher/model
          'deepseek-ai/deepseek-v4.1-flash-maas': (0.30, 1.20), 'moonshotai/kimi-k2-thinking-maas': (0.60, 2.50)}
# cheapest first, so a spend limit still leaves one model fully measured
DEFAULT = 'gemini-3.1-flash-lite,gemini-helium'
spent = 0.0

def endpoint(model, project):
    key = os.environ.get('GEMINI_API_KEY')
    if key: return f'https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent', {'x-goog-api-key': key}
    token = subprocess.check_output(['gcloud', 'auth', 'print-access-token'], text=True).strip()
    return (f'https://aiplatform.googleapis.com/v1/projects/{project}/locations/global/publishers/google/models/{model}:generateContent',
            {'Authorization': 'Bearer ' + token})

def parsed(text):
    """The JSON object in an answer that may come with reasoning or a code fence around it."""
    text = re.sub(r'<think>.*?</think>', '', text or '', flags=re.S)
    return json.loads(text[text.index('{'):text.rindex('}') + 1])

def request(model, project, system, schema, user):
    """(url, headers, body, read) for a Gemini model, or for an open model when the name is publisher/model."""
    if '/' not in model:
        url, head = endpoint(model, project)
        body = {'systemInstruction': {'parts': [{'text': system}]}, 'contents': [{'role': 'user', 'parts': [{'text': user}]}],
                'generationConfig': {'responseMimeType': 'application/json', 'responseJsonSchema': schema, 'maxOutputTokens': 32000,
                                     'thinkingConfig': {'thinkingLevel': 'low'}}}
        def read(r):
            u = r.get('usageMetadata', {})
            return (u.get('promptTokenCount', 0), u.get('candidatesTokenCount', 0) + u.get('thoughtsTokenCount', 0),
                    lambda: ''.join(p.get('text', '') for p in r['candidates'][0]['content']['parts'] if not p.get('thought')))
        return url, head, body, read
    token = subprocess.check_output(['gcloud', 'auth', 'print-access-token'], text=True).strip()
    url = f'https://aiplatform.googleapis.com/v1/projects/{project}/locations/global/endpoints/openapi/chat/completions'
    body = {'model': model, 'max_tokens': 32000, 'messages': [
        {'role': 'system', 'content': system + '\nAnswer with one JSON object matching this schema, and nothing else:\n' + json.dumps(schema)},
        {'role': 'user', 'content': user}]}
    def read(r):
        u = r.get('usage', {})
        return u.get('prompt_tokens', 0), u.get('total_tokens', 0) - u.get('prompt_tokens', 0), lambda: r['choices'][0]['message']['content']
    return url, {'Authorization': 'Bearer ' + token}, body, read

def ask(model, project, kind, inputs):
    """(answer or None, dollars, seconds, problem)"""
    global spent
    _, system, schema = PROMPTS[kind]
    url, head, body, read = request(model, project, system, schema, render(kind, inputs))
    for attempt in range(5):
        start = time.time()
        try:
            req = urllib.request.Request(url, data=json.dumps(body).encode(), headers={**head, 'Content-Type': 'application/json'})
            r = json.load(urllib.request.urlopen(req, timeout=300))
        except urllib.error.HTTPError as e:
            if e.code in (429, 500, 503): time.sleep(5 * 2 ** attempt); continue
            return None, 0, 0, f'{e.code} {e.read().decode()[:200]}'
        except OSError as e:
            time.sleep(5); continue
        tin, tout, answer = read(r)
        pin, pout = PRICES.get(model, (1.50, 7.50))
        cost = (tin * pin + tout * pout) / 1e6
        spent += cost
        try: return parsed(answer()), cost, time.time() - start, None
        except (KeyError, IndexError, ValueError, TypeError): return None, cost, time.time() - start, 'unreadable answer'
    return None, 0, 0, 'gave up after retries'

def literal(quote, text):
    words = str(quote).split()
    return len(words) >= 5 and bool(re.search(r'\s+'.join(map(re.escape, words)), text))

def plant(text):
    """(altered text, new value, old value, sentence with the new value) or None. The number must appear again later."""
    for m in re.finditer(r'(?<![\d.\[])(\d{1,3}\.\d{1,2})(?![\d.\]])', text[:2000]):
        old = m[1]
        if old not in text[2000:]: continue
        new = f'{float(old) * 1.7:.{len(old.split(".")[1])}f}'
        altered = text[:m.start()] + new + text[m.end():]
        start = max(altered.rfind('. ', 0, m.start()) + 2, altered.rfind('\n', 0, m.start()) + 1, 0)
        end = altered.find('. ', m.start() + len(new))
        return altered, new, old, altered[start:end + 1 if end > 0 else m.start() + 200]

def material(cache, judge_n):
    """Papers and pairs. Full texts are fetched once, politely, and kept on this machine."""
    cache.mkdir(parents=True, exist_ok=True)
    chem = json.load(gzip.open(ROOT / 'results/chem.json.gz', 'rt'))
    bio = json.load(gzip.open(ROOT / 'results/biology.json.gz', 'rt'))
    papers = {p['id']: p for p in chem['paper'] + bio['paper']}
    gate = net.Gate()
    def text(pid):
        f = cache / (re.sub(r'\W', '_', pid) + '.txt')
        if not f.exists():
            t = full_text(pid, papers[pid]['source'], gate)
            if not t: return None
            f.write_text(papers[pid]['title'] + '\n\n' + t, encoding='utf-8')
        return f.read_text(encoding='utf-8')
    problems = {p['id']: p for p in json.loads(net.get('https://lefttosolve.com/api/biology', gate))['problems']}
    claims = {c['sha256']: c for c in bio['claim']}
    checks = {}
    for k in bio['link_check']: checks[k['link_id']] = k['verdict']
    pairs = []
    for l in bio['link']:
        c, pr = claims[l['claim_sha256']], problems.get(l['problem_id'])
        if not pr or (l['relation'] in ('solves', 'disproves', 'weaker') and l['id'] not in checks): continue
        ref = 'other' if l['relation'] in ('mentions', 'unrelated') or checks.get(l['id']) == 'reject' else l['relation']
        pairs.append(dict(paper=c['paper_id'], claim=c['statement'], title=pr['title'], problem=pr.get('statement') or pr['title'], ref=ref))
    random.seed(1)
    strong = [p for p in pairs if p['ref'] != 'other']; weak = [p for p in pairs if p['ref'] == 'other']
    pairs = strong + random.sample(weak, min(len(weak), max(0, judge_n - len(strong))))
    pairs = [dict(p, text=t) for p in pairs[:judge_n] if (t := text(p['paper']))]
    ids = json.loads((ROOT / 'eval/papers.json').read_text()) + sorted({p['id'] for p in bio['paper']})[:8]
    return [(i, t) for i in ids if (t := text(i))], pairs

def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--models', default=DEFAULT)
    ap.add_argument('--project', default=os.environ.get('GOOGLE_CLOUD_PROJECT'))
    ap.add_argument('--max-usd', type=float, default=10.0); ap.add_argument('--judge-n', type=int, default=60)
    ap.add_argument('--audit-only', action='store_true'); ap.add_argument('--papers', type=int, default=38); ap.add_argument('--out', default=str(pathlib.Path.home() / 'gemini-eval'))
    a = ap.parse_args()
    out = pathlib.Path(a.out); papers, pairs = material(out / 'text', a.judge_n); papers = papers[:a.papers]
    print(f'{len(papers)} papers, {len(pairs)} pairs')
    rows = []
    for model in a.models.split(','):
        probe = ask(model, a.project, 'confirm', {'passage': 'Water boils at 100 C at one atmosphere.', 'claim': 'Water boils at 100 C.'})
        if probe[0] is None: print(f'{model}: not usable here: {probe[3]}'); continue
        run = lambda kind, inputs: ask(model, a.project, kind, inputs) if spent < a.max_usd else (None, 0, 0, 'spend limit')
        with cf.ThreadPoolExecutor(4) as pool:
            ex = [(None, 0, 0, None)] * len(papers) if a.audit_only else list(pool.map(lambda x: run('extract', {'passage': x[1]}), papers))
            ju = [] if a.audit_only else list(pool.map(lambda p: run('judge', {'passage': p['text'], 'claim': p['claim'], 'problem_title': p['title'], 'problem': p['problem']}), pairs))
            au = list(pool.map(lambda x: run('audit', {'passage': x[1]}), papers))
            planted = [p for p in (plant(t) for _, t in papers) if p][:15]
            caught = list(pool.map(lambda p: run('audit', {'passage': p[0]}), planted))
            say = lambda new, old: f'The value {new} here does not match {old}, which the paper reports for the same quantity later on.'
            true = list(pool.map(lambda p: run('disprove', {'passage': p[0], 'quote': p[3], 'finding': say(p[1], p[2])}), planted))
            false = list(pool.map(lambda p: run('disprove', {'passage': p[0].replace(p[1], p[2], 1), 'quote': p[3].replace(p[1], p[2]),
                                                            'finding': say(p[2], p[1])}), planted))
        found = [literal(f.get('quote'), t) for (_, t), r in zip(papers, au) if r[0] for f in r[0].get('findings', [])]
        hit = sum(bool(r[0]) and any(p[1] in f.get('quote', '') + f.get('explanation', '') for f in r[0].get('findings', [])) for p, r in zip(planted, caught))
        claims = [(literal(c.get('quote'), t), c.get('kind')) for (_, t), r in zip(papers, ex) if r[0] for c in r[0].get('claims', [])]
        ok_ex, ok_ju = [r for r in ex if r[0]], [(r[0].get('relation'), p['ref']) for r, p in zip(ju, pairs) if r[0]]
        got = lambda x: x if x in ('solves', 'disproves', 'weaker') else 'other'
        top = ('solves', 'disproves')
        per = lambda rs: sum(r[1] for r in rs) / max(1, sum(1 for r in rs if r[0]))
        said = lambda rs, v: f'{sum(bool(r[0]) and r[0].get("verdict") == v for r in rs)}/{len(rs)}'
        rows.append({'model': model, 'audits answered': f'{sum(bool(r[0]) for r in au)}/{len(papers)}', 'findings': len(found),
            'finding quotes literal': f'{100 * sum(found) / max(1, len(found)):.0f}%', 'planted errors caught': f'{hit}/{len(planted)}',
            'real error upheld': said(true, 'stands'), 'false error thrown out': said(false, 'disproved'),
            '$ per 1000 audits': round(1000 * per(au), 1), '$ per 1000 papers, audit + extract': round(1000 * (per(au) + per(ex)), 1),
            '$ per 1000 disproofs': round(1000 * per(true + false), 1), 'papers answered': f'{len(ok_ex)}/{len(papers)}', 'claims': len(claims),
            'quotes literal': f'{100 * sum(q for q, _ in claims) / max(1, len(claims)):.0f}%', 'open questions': sum(k == 'open_question' for _, k in claims),
            'judge agrees': f'{sum(got(g) == r for g, r in ok_ju)}/{len(ok_ju)}',
            'false solves': sum(g in top and r not in top for g, r in ok_ju), 'missed solves': sum(r in top and g not in top for g, r in ok_ju),
            '$ per 1000 extracts': round(1000 * per(ex), 1), '$ per 1000 judgements': round(1000 * per(ju), 1),
            'seconds per extract': round(sum(r[2] for r in ok_ex) / max(1, len(ok_ex)))})
        errors = sorted({r[3][:120] for r in ex + ju + au + caught + true + false if r[3]})
        if errors: print(model, 'problems:', errors[:3])
        (out / f"{model.split('/')[-1]}.json").write_text(json.dumps({'extract': {i: r[0] for (i, _), r in zip(papers, ex)},
                                                       'audit': {i: r[0] for (i, _), r in zip(papers, au)},
                                                       'judge': [dict(p, text=None, got=r[0]) for p, r in zip(pairs, ju)]}, indent=1))
        (out / 'summary.json').write_text(json.dumps(rows, indent=1))
    print()
    for k in (rows[0] if rows else {}): print(f'{k:36}' + ''.join(f'{str(r[k]):>24}' for r in rows))
    print(f'\nspent about ${spent:.2f}; answers in {out}')

if __name__ == '__main__': main()
