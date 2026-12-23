"""The launcher against a stand-in server and a stand-in agent."""
import pathlib, sys
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / 'client'))
import openclaims, run_agents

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
