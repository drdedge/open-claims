"""The launcher against a stand-in server and a stand-in agent."""
import pathlib, sys, threading
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / 'client'))
import openclaims, run_agents, pytest
from app import store
from app.prompts import PROMPTS

AGENT = """import os, sys
assert 'OPENCLAIMS_TOKEN' not in os.environ
assert '# Job' in sys.stdin.read()
open(sys.argv[1], 'w').write('here you are: {"findings": []}')
"""

def test_token_stays_out_of_the_agent_and_refusals_are_not_retried(tmp_path, monkeypatch):
    agent = tmp_path / 'agent.py'; agent.write_text(AGENT)
    queue = [{'id': n, 'kind': 'audit', 'lease_token': 't', 'instructions': 'read', 'schema': {}, 'inputs': {'passage': 'text'}} for n in (1, 2, 3)]
    calls = []
    def api(path, body=None, **q):
        calls.append(path)
        if path == '/jobs/lease': return [queue.pop(0)] if queue else []
        if path == '/jobs/2/result': raise RuntimeError('422: a quote is not in the paper')
        return {}
    monkeypatch.setattr(openclaims, 'api', api)
    monkeypatch.setenv('OPENCLAIMS_TOKEN', 'secret'); monkeypatch.setenv('OPENCLAIMS_URL', 'http://x')
    a = type('A', (), dict(kinds='audit', model='m', workers=1, max_jobs=10, timeout=30, pause=0,
                           agent_command=f'"{sys.executable}" "{agent}" "{{out}}"'))
    done, refused = run_agents.run(a)
    assert done == {'audit': 2} and len(refused) == 1
    assert '/jobs/2/fail' not in calls and calls.count('/jobs/2/result') == 1

def stand_in(tmp_path, monkeypatch, jobs, result=lambda path: {}, script=AGENT, **over):
    """A mock queue and agent; returns the launcher's options and the calls made."""
    agent = tmp_path / 'agent.py'; agent.write_text(script)
    queue = [{'id': n, 'kind': 'audit', 'lease_token': 't', 'instructions': 'read', 'schema': {}, 'inputs': {'passage': 'text'}} for n in range(1, jobs + 1)]
    calls, lock = [], threading.Lock()
    def api(path, body=None, **q):
        with lock:
            calls.append(path)
            if path == '/jobs/lease': return [queue.pop(0)] if queue else []
        return result(path)
    monkeypatch.setattr(openclaims, 'api', api)
    opts = dict(kinds='audit', model='m', workers=3, max_jobs=100, timeout=30, pause=0, agent_command=f'"{sys.executable}" "{agent}" "{{out}}"')
    return type('A', (), {**opts, **over}), calls

def test_three_workers_share_one_job_cap(tmp_path, monkeypatch):
    a, calls = stand_in(tmp_path, monkeypatch, jobs=20, max_jobs=5)
    done, _ = run_agents.run(a)
    assert done == {'audit': 5} and calls.count('/jobs/lease') == 5

def test_an_empty_queue_ends_the_run(tmp_path, monkeypatch):
    a, calls = stand_in(tmp_path, monkeypatch, jobs=2)
    done, _ = run_agents.run(a)
    assert done == {'audit': 2} and calls.count('/jobs/lease') <= 5

def test_the_same_error_three_times_stops_and_is_reported(tmp_path, monkeypatch, capsys):
    long = '422: ' + 'why ' * 300 + 'THE-END'
    def refuse(path): raise RuntimeError(long)
    a, calls = stand_in(tmp_path, monkeypatch, jobs=20, result=refuse, workers=1)
    done, refused = run_agents.run(a)
    out = capsys.readouterr().out
    assert len(refused) == 3 and calls.count('/jobs/lease') == 3 and not [c for c in calls if c.endswith('/fail')]
    assert 'Refused 3 time(s): ' + long in out      # the server's whole explanation

def test_a_long_job_is_renewed_and_a_failed_renewal_does_not_lose_it(tmp_path, monkeypatch):
    def renew(path):
        if path.endswith('/heartbeat'): raise RuntimeError('503: busy')
        return {}
    a, calls = stand_in(tmp_path, monkeypatch, jobs=1, result=renew, workers=1, script='import time; time.sleep(1.5)\n' + AGENT)
    monkeypatch.setattr(run_agents.answer, '__defaults__', (0.3,))
    done, _ = run_agents.run(a)
    assert done == {'audit': 1} and calls.count('/jobs/1/heartbeat') >= 2

def test_a_format_slip_goes_back_to_the_agent_once(tmp_path, monkeypatch, capsys):
    slip = """import sys
ok = 'could not be sent' in sys.stdin.read()
open(sys.argv[1], 'w').write('{"findings": []}' if ok else '{"finding": []}')
"""
    a, calls = stand_in(tmp_path, monkeypatch, jobs=1, script=slip, workers=1)
    monkeypatch.setattr(openclaims, 'api', (lambda api: lambda path, body=None, **q: [
        {**j, 'schema': PROMPTS['audit'][2]} for j in api(path, body)] if path == '/jobs/lease' else api(path, body))(openclaims.api))
    sent = []
    monkeypatch.setattr(openclaims, 'submit', lambda job, result, model: sent.append(result))
    done, _ = run_agents.run(a)
    assert done == {'audit': 1} and sent == [{'findings': []}] and 'again, once' in capsys.readouterr().out

def test_the_local_check_says_what_the_server_would_refuse():
    schema = PROMPTS['audit'][2]
    good = dict(quote='q', category='other', severity='low', explanation='e', script='')
    assert run_agents.problem({'findings': [good]}, schema) is None
    for bad in ({k: v for k, v in good.items() if k != 'script'}, {**good, 'note': 'x'}, {**good, 'severity': 'huge'}, {**good, 'quote': 3}):
        assert run_agents.problem({'findings': [bad]}, schema)
        with pytest.raises(store.Refused): store.check({'findings': [bad]}, schema)

def test_less_than_signs_survive_cleaning():
    from app.harvest import clean
    assert clean('<h4>Results</h4> time to union (p <0.001); CRP >20 mg/L <i>and</i> n&lt;5') == 'Results time to union (p <0.001); CRP >20 mg/L and n<5'

def test_the_launcher_says_which_version_it_is_and_when_it_is_behind(monkeypatch):
    def git_says(**answers):
        monkeypatch.setattr(run_agents, 'git', lambda *a: answers.get(a[0].replace('-', '_')))
        return '\n'.join(run_agents.version_lines())
    old, new = 'a' * 40, 'b' * 40
    assert 'not a git checkout' in git_says()
    assert git_says(rev_parse=old, ls_remote=old + '\trefs/heads/main') == 'Launcher version aaaaaaa'
    assert 'BEHIND' in git_says(rev_parse=old, ls_remote=new + '\trefs/heads/main')
    assert 'BEHIND' not in git_says(rev_parse=old, ls_remote=new + '\trefs/heads/main', merge_base='')    # ahead of it
    assert 'Could not ask' in git_says(rev_parse=old)

def test_a_raw_line_break_inside_a_string_does_not_cost_a_second_call(tmp_path, monkeypatch, capsys):
    raw = """import sys
open(sys.argv[1], 'w').write('{"note": "one\\nline\\ttab\\x00"}')
"""
    a, _ = stand_in(tmp_path, monkeypatch, jobs=1, script=raw, workers=1)
    sent = []
    monkeypatch.setattr(openclaims, 'submit', lambda job, result, model: sent.append(result))
    done, _ = run_agents.run(a)
    assert done == {'audit': 1} and sent == [{'note': 'one\nline\ttab'}] and 'again, once' not in capsys.readouterr().out
