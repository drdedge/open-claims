"""Leases jobs over HTTP and answers them with Claude. Stops at --max-usd.
usage: worker.py --kinds extract,judge --max-jobs 50 --max-usd 2"""
import argparse, json, os, sys, urllib.request, urllib.error

# kind: (model, $ per million input tokens, $ per million output tokens)
MODELS = {'audit': ('claude-sonnet-5-6', 2.0, 10.0), 'disprove': ('claude-opus-5-6', 4.0, 20.0), 'extract': ('claude-haiku-5-5', 0.10, 0.50), 'confirm': ('claude-sonnet-5-6', 2.0, 10.0),
          'judge': ('claude-sonnet-5-6', 2.0, 10.0), 'verify': ('claude-opus-5-6', 4.0, 20.0)}

def render(kind, i):
    i = {k: v.replace('</paper', '< /paper').replace('</problem', '< /problem').replace('</files', '< /files') for k, v in i.items()}
    parts = [f'<paper>\n{i["passage"]}\n</paper>']
    if 'claim' in i: parts.append(f'Claim: {i["claim"]}')
    if 'quote' in i: parts.append(f'Quote: {i["quote"]}')
    if 'files' in i: parts.append(f'<files>\n{i["files"]}\n</files>')
    if 'finding' in i: parts.append(f'Finding: {i["finding"]}')
    if 'problem' in i: parts.append(f'<problem>\n{i["problem_title"]}\n\n{i["problem"]}\n</problem>')
    if 'relation' in i: parts.append(f'Relation given: {i["relation"]}')
    return '\n\n'.join(parts)

def claude(client, kind, inputs):
    from app.prompts import PROMPTS
    model, pin, pout = MODELS[kind]
    _, system, schema = PROMPTS[kind]
    kw = dict(model=model, max_tokens=8000, system=system, messages=[{'role': 'user', 'content': render(kind, inputs)}],
              output_config={'format': {'type': 'json_schema', 'schema': schema}})
    r = client.messages.create(**kw)
    if model.startswith('claude-haiku') and r.usage.input_tokens > 100_000: pin, pout = 0.50, 2.50
    cost = (r.usage.input_tokens * pin + r.usage.output_tokens * pout) / 1e6
    if r.stop_reason != 'end_turn': return None, r.model, cost, r.stop_reason
    try: return json.loads(next(b.text for b in reversed(r.content) if b.type == 'text')), r.model, cost, None
    except (StopIteration, ValueError): return None, r.model, cost, 'unreadable answer'

def http(path, body):
    req = urllib.request.Request(os.environ['PIPELINE_URL'].rstrip('/') + path, data=json.dumps(body).encode(),
          headers={'Content-Type': 'application/json', 'X-Agent-Token': os.environ['AGENT_TOKEN']})
    if os.environ.get('ID_TOKEN'): req.add_header('Authorization', 'Bearer ' + os.environ['ID_TOKEN'])
    return json.load(urllib.request.urlopen(req, timeout=60))

def cloud_run_token(audience):
    """On Cloud Run the private API also wants Google's identity token, which the machine hands out."""
    req = urllib.request.Request('http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/identity?audience='
          + audience, headers={'Metadata-Flavor': 'Google'})
    return urllib.request.urlopen(req, timeout=10).read().decode()

def gemini(model, project, kind, inputs):
    """A Gemini model on Vertex AI, signed in as the machine's service account. Used where Claude may not be:
    to try to disprove findings that GPT or Claude made."""
    from app.prompts import PROMPTS
    req = urllib.request.Request('http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token',
                                 headers={'Metadata-Flavor': 'Google'})
    token = json.load(urllib.request.urlopen(req, timeout=10))['access_token']
    _, system, schema = PROMPTS[kind]
    body = {'systemInstruction': {'parts': [{'text': system}]}, 'contents': [{'role': 'user', 'parts': [{'text': render(kind, inputs)}]}],
            'generationConfig': {'responseMimeType': 'application/json', 'responseJsonSchema': schema, 'maxOutputTokens': 32000, 'thinkingConfig': {'thinkingLevel': 'low'}}}
    url = f'https://aiplatform.googleapis.com/v1/projects/{project}/locations/global/publishers/google/models/{model}:generateContent'
    r = json.load(urllib.request.urlopen(urllib.request.Request(url, data=json.dumps(body).encode(),
          headers={'Authorization': 'Bearer ' + token, 'Content-Type': 'application/json'}), timeout=300))
    u = r.get('usageMetadata', {})
    cost = (u.get('promptTokenCount', 0) * 1.5 + (u.get('candidatesTokenCount', 0) + u.get('thoughtsTokenCount', 0)) * 7.5) / 1e6
    try: return json.loads(''.join(p.get('text', '') for p in r['candidates'][0]['content']['parts'] if not p.get('thought'))), model, cost, None
    except (KeyError, IndexError, ValueError): return None, model, cost, 'unreadable answer'

def run(kinds, max_jobs, max_usd, answer, call=http, model='', second_only=False):
    done = spent = errors = 0
    while done < max_jobs and spent < max_usd and errors < 3:       # three in a row means something is broken, so stop
        jobs = call('/jobs/lease', {'kinds': kinds, 'n': 1, **({'model': model} if model else {}), **({'second_only': True} if second_only else {})})
        if not jobs: break
        j = jobs[0]; done += 1
        try:
            result, model, cost, stop = answer(j['kind'], j['inputs'])
            errors = 0
            spent += cost
            if result is None: call(f'/jobs/{j["id"]}/fail', {'lease_token': j['lease_token'], 'error': f'no answer: {stop}', 'cost_usd': cost})
            else: call(f'/jobs/{j["id"]}/result', {'lease_token': j['lease_token'], 'model': model, 'result': result, 'cost_usd': cost})
        except Exception as e:
            errors += 1
            print('job', j['id'], 'failed:', e, file=sys.stderr)
            try: call(f'/jobs/{j["id"]}/fail', {'lease_token': j['lease_token'], 'error': str(e)})
            except urllib.error.HTTPError: pass
    return done, spent

if __name__ == '__main__':
    ap = argparse.ArgumentParser(); ap.add_argument('--kinds', default='audit,extract,judge,confirm,verify')
    ap.add_argument('--gemini', help='answer with this Gemini model instead of Claude')
    ap.add_argument('--second-only', action='store_true', help='disprove only serious findings that survived a same-company check'); ap.add_argument('--max-jobs', type=int, default=20); ap.add_argument('--max-usd', type=float, default=1.0); a = ap.parse_args()
    import anthropic
    if os.environ.get('CLOUD_RUN_JOB'): os.environ['ID_TOKEN'] = cloud_run_token(os.environ['PIPELINE_URL'])
    # On Google Cloud, set VERTEX_PROJECT to bill model calls there. Otherwise the usual Anthropic credentials are used.
    vp = os.environ.get('VERTEX_PROJECT')
    if a.gemini: answer = lambda k, i: gemini(a.gemini, vp, k, i)
    else:
        client = anthropic.AnthropicVertex(project_id=vp, region=os.environ.get('VERTEX_REGION', 'global')) if vp else anthropic.Anthropic()
        answer = lambda k, i: claude(client, k, i)
    n, usd = run(a.kinds.split(','), a.max_jobs, a.max_usd, answer, model=a.gemini or '', second_only=a.second_only)
    print(f'{n} jobs, ${usd:.2f}')
