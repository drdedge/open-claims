"""Run the scripts that came with findings, in the sandbox. usage: python -m app.scripts [--again]"""
import sys
from . import db as database, sandbox

def run_pending(db, again=False):
    """{outcome: how many}. 'ran' means the script finished; the checker still reads what it printed."""
    if not sandbox.available(): raise SystemExit('no sandbox here, so no script was run')
    done = {}
    rows = db.execute("""select id, script from finding where script is not null and (%s or script_outcome is null) order by id""", (again,)).fetchall()
    for r in rows:
        outcome, output = sandbox.run(r['script'])
        db.execute('update finding set script_outcome=%s, script_output=%s where id=%s', (outcome, output.replace('\x00', ''), r['id']))
        done[outcome] = done.get(outcome, 0) + 1
        print('SCRIPT', r['id'], outcome, ' '.join(output.split())[:200], flush=True)
    return done

if __name__ == '__main__':
    with database.connect() as db:
        database.migrate(db)
        print('scripts', run_pending(db, '--again' in sys.argv))
