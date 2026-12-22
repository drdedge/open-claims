"""Step 1 test. review.py export [n] > sample.csv ; fill the 'correct' column with y/n ; review.py import sample.csv"""
import csv, sys
from app import db as database

def export(db, n=100, out=sys.stdout):
    rows = db.execute("""select l.id, l.relation, l.status, pr.url problem_url, p.url paper_url, c.quote, l.reason
          from link_status l join claim c on c.sha256=l.claim_sha256 join paper p on p.id=c.paper_id join problem pr on pr.id=l.problem_id
          where l.status='accepted' and l.relation='solves' and not exists(select 1 from human_label h where h.link_id=l.id)
          order by md5(l.id::text) limit %s""", (n,)).fetchall()
    w = csv.writer(out); w.writerow(['link_id', 'relation', 'status', 'problem_url', 'paper_url', 'quote', 'reason', 'correct', 'note'])
    # a leading = + - @ would run as a formula in a spreadsheet
    safe = lambda v: "'" + v if isinstance(v, str) and v[:1] in '=+-@' else v
    for r in rows: w.writerow([*map(safe, r.values()), '', ''])
    return len(rows)

def import_(db, path):
    for r in csv.DictReader(open(path)):
        v = r['correct'].strip().lower()
        if v in ('y', 'n'):
            db.execute('insert into human_label values(%s,%s,%s) on conflict(link_id) do update set correct=excluded.correct, note=excluded.note',
                       (int(r['link_id']), v == 'y', r['note']))
    return db.execute('select count(*) n, count(*) filter (where correct) ok from human_label').fetchone()

if __name__ == '__main__':
    with database.connect() as db:
        if sys.argv[1] == 'export': export(db, int(sys.argv[2]) if len(sys.argv) > 2 else 100)
        else: print(import_(db, sys.argv[2]))
