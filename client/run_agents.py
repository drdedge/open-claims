#!/usr/bin/env python3
"""Work through the queue with up to three agents. This script holds the contributor token and talks to the server;
each agent only reads one job and writes one answer, so the token never reaches a model or a file.

  python client/run_agents.py --url https://SERVER --model MODEL_ID          # asks for the token, hidden
  python client/run_agents.py ... --workers 1 --max-jobs 5                   # a small first try

Works on Windows, macOS and Linux with the Codex CLI signed in. --agent-command runs another agent instead: it gets
the job on standard input and must write its answer to the file named by {out}.
"""
import argparse, collections, concurrent.futures as cf, getpass, json, os, pathlib, shlex, shutil, subprocess, sys, tempfile, threading, time
sys.path.insert(0, str(pathlib.Path(__file__).parent))
import openclaims

AGENT = 'codex exec --skip-git-repo-check --ephemeral -m {model} -o {out} -'     # its default sandbox is read-only
ASK = ('\n\nDo this job yourself from the text above. Run nothing and open nothing. Reply with the JSON only. '
       'Every item has every field the schema names, even when there is nothing to put in it: write "" then.\n')

def command(template, model, out):
    parts = [p.format(model=model, out=out) for p in shlex.split(template)]
    parts[0] = shutil.which(parts[0]) or parts[0]          # on Windows codex is codex.cmd
    return parts

FIX = """

Your last answer could not be sent because of this: {problem}
Your last answer was:
{last}

Reply with the same answer as JSON that matches the schema. Correct the format only: do not add findings or claims, and do not reword any quote or explanation.
"""

def problem(value, schema, where='result'):
    """What is wrong with the shape of an answer, or None. The server still checks every answer itself."""
    kind = schema.get('type')
    if kind == 'object':
        if not isinstance(value, dict): return where + ' must be an object'
        missing, extra = sorted(set(schema['required']) - set(value)), sorted(set(value) - set(schema['required']))
        if missing or extra: return f'{where}: missing {missing}, not allowed {extra}'
        return next(filter(None, (problem(value[k], s, f'{where}.{k}') for k, s in schema['properties'].items())), None)
    if kind == 'array':
        if not isinstance(value, list): return where + ' must be a list'
        return next(filter(None, (problem(v, schema['items'], f'{where}[{n}]') for n, v in enumerate(value))), None)
    if kind == 'string':
        if not isinstance(value, str): return where + ' must be text'
        if 'enum' in schema and value not in schema['enum']: return f'{where} must be one of {schema["enum"]}'

def ask(job, a, text, heartbeat_every):
    """What the agent wrote for this text. The lease is renewed while it works."""
    env = {k: v for k, v in os.environ.items() if k not in ('OPENCLAIMS_TOKEN', 'ID_TOKEN')}
    with tempfile.TemporaryDirectory() as d:                # an empty folder: nothing of yours to read by accident
        brief, out = pathlib.Path(d, 'job.md'), pathlib.Path(d, 'answer.json')
        brief.write_text(text, encoding='utf-8')
        with brief.open('rb') as stdin, pathlib.Path(d, 'log').open('wb') as log:
            p = subprocess.Popen(command(a.agent_command, a.model, str(out).replace('\\', '/')), stdin=stdin, stdout=log, stderr=log, cwd=d, env=env)
            start = renewed = time.time()
            try:
                while p.poll() is None:
                    time.sleep(0.2)
                    if time.time() - start > a.timeout: raise RuntimeError('the agent took too long')
                    if time.time() - renewed > heartbeat_every:
                        renewed = time.time()
                        try: openclaims.heartbeat(job)        # one missed renewal must not lose the work
                        except (RuntimeError, OSError) as e: print('Could not renew job', job['id'], e, flush=True)
            finally:
                if p.poll() is None: p.kill(); p.wait()      # never leave an agent running behind
        if p.returncode or not out.exists():
            raise RuntimeError(f'the agent failed: {pathlib.Path(d, "log").read_text(errors="replace")[-300:]}')
        return out.read_text(encoding='utf-8', errors='replace')

def answer(job, a, heartbeat_every=300):
    """The agent's JSON for one job. An answer in the wrong shape goes back to the agent once."""
    brief = text = openclaims.brief(job) + ASK
    for last_try in (False, True):
        said = ask(job, a, text, heartbeat_every)
        try:
            # agents sometimes leave a raw tab or line break inside a string: accept it (a NUL can't be stored)
            result = json.loads(said[said.index('{'):said.rindex('}') + 1].replace('\0', ''), strict=False)
            wrong = problem(result, job['schema'])
        except ValueError as e:
            if last_try: raise
            wrong = f'it is not JSON ({e})'
        if not wrong or last_try: return result
        print('Asking for job', job['id'], 'again, once:', wrong, flush=True)
        text = brief + FIX.format(problem=wrong, last=said)

def git(*args):
    """One git command in the launcher's own checkout; None if it fails. It never stops to ask for a password."""
    try:
        r = subprocess.run(['git', '-C', str(pathlib.Path(__file__).resolve().parent), *args], capture_output=True, text=True,
                           timeout=15, env={**os.environ, 'GIT_TERMINAL_PROMPT': '0'})
    except (OSError, subprocess.SubprocessError): return None
    return r.stdout.strip() if r.returncode == 0 else None

def version_lines():
    """Which commit this launcher is, and how to update when the repository has moved on."""
    here = git('rev-parse', 'HEAD')
    if not here: return ['Launcher version unknown: this is not a git checkout.']
    lines, latest = [f'Launcher version {here[:7]}'], (git('ls-remote', 'origin', 'refs/heads/main') or '').split()
    if not latest: lines.append('Could not ask the repository whether this is the latest version.')
    elif latest[0] != here and git('merge-base', '--is-ancestor', latest[0], here) is None:
        lines.append(f'BEHIND the repository (latest {latest[0][:7]}). To update: git fetch origin, then git checkout origin/main')
    return lines

def run(a):
    done, refused, errors, lock, stop, taken = collections.Counter(), [], collections.Counter(), threading.Lock(), threading.Event(), [0]
    def note(problem):
        with lock:
            errors[problem[:80]] += 1
            if errors[problem[:80]] >= 3 and not stop.is_set(): stop.set(); print('Stopping: the same error three times:', problem)
    def worker():
        while not stop.is_set():
            with lock:
                if taken[0] >= a.max_jobs: return
                taken[0] += 1
            try: jobs = openclaims.api('/jobs/lease', {'kinds': a.kinds.split(','), 'n': 1, 'seconds': 1800, 'model': a.model})
            except (RuntimeError, OSError) as e: note(str(e)); time.sleep(a.pause); continue
            if not jobs: return
            job = jobs[0]; print('Started', job['kind'], job['id'], flush=True)
            try: result = answer(job, a)
            except (RuntimeError, OSError, ValueError) as e:
                print('No answer for job', job['id'], e, flush=True); note(str(e))
                try: openclaims.api(f'/jobs/{job["id"]}/fail', {'lease_token': job['lease_token'], 'error': str(e)[:500]})
                except (RuntimeError, OSError): pass       # the lease runs out by itself
                continue
            try: openclaims.submit(job, result, a.model)
            except (RuntimeError, OSError) as e:            # a refused answer has already released the job
                print('Refused job', job['id'], e, flush=True); refused.append(str(e)); note(str(e)); continue
            with lock: done[job['kind']] += 1
            print('Submitted', job['kind'], job['id'], flush=True)
    start = time.time()
    with cf.ThreadPoolExecutor(a.workers) as pool:
        for f in [pool.submit(worker) for _ in range(a.workers)]: f.result()
    print(f'Completed {dict(done)} | refused {len(refused)} | {a.model} | {time.time() - start:.0f} s')
    for reason, n in collections.Counter(refused).most_common(): print(f'Refused {n} time(s): {reason}')
    return done, refused

def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--url', default=os.environ.get('OPENCLAIMS_URL'), help='the server, or set OPENCLAIMS_URL')
    ap.add_argument('--model', required=True, help='the model the agents use; the server uses it to choose who checks what')
    ap.add_argument('--workers', type=int, choices=(1, 2, 3), default=3); ap.add_argument('--max-jobs', type=int, default=100)
    ap.add_argument('--kinds', default='audit,extract,disprove'); ap.add_argument('--agent-command', default=AGENT)
    ap.add_argument('--timeout', type=int, default=1500, help='seconds for one job'); ap.add_argument('--pause', type=int, default=10)
    a = ap.parse_args(argv)
    print(*version_lines(), sep='\n', flush=True)
    if not a.url: ap.error('give --url or set OPENCLAIMS_URL')
    os.environ['OPENCLAIMS_URL'] = a.url
    if not os.environ.get('OPENCLAIMS_TOKEN'): os.environ['OPENCLAIMS_TOKEN'] = getpass.getpass('Contributor token (hidden): ').strip()
    run(a)

if __name__ == '__main__': main()
