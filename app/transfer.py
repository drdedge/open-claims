"""Save what a run produced, without any paper text, and load it into another database.
Only titles, addresses, licences, short quotes, statements and verdicts travel.
Audit findings never travel: unconfirmed ones must not end up in a public file."""
import gzip, json
from psycopg.types.json import Jsonb
from .match import terms, rebuild_df
from .store import catch_up_states

# a check has no natural key, so an identical one is not added twice
SAME = {'claim_check': ('claim_sha256', 'reader_model', 'reader_prompt', 'verdict'), 'link_check': ('link_id', 'model', 'verdict', 'reason')}

# table -> (query, conflict target). Order matters: each table only refers to earlier ones.
TABLES = {
 'passage': ("select sha256, '' as text, level from passage where sha256 in (select passage_sha256 from claim "
             "union select payload->>'passage_sha256' from job where kind in ('audit','extract'))", '(sha256)'),
 'paper': ("select id,source,doi,title,date,licence,url,topics,openalex_topic,passage_sha256 from paper "
           "where id in (select payload->>'paper' from job where kind in ('audit','extract'))", '(id)'),
 'claim': ('select * from claim', '(sha256)'),
 'claim_check': ('select * from claim_check', '(id)'),
 'problem': ("select id,kind,title,case when kind='paper' then text else '' end as text,fields,url,solved from problem "
             "where kind='paper' or id in (select problem_id from link)", '(id)'),
 'link': ('select * from link', '(claim_sha256,problem_id)'),
 'link_check': ('select * from link_check', '(id)'),
 'job': ("select id,kind,key,payload,priority,status,attempts from job where kind in ('audit','extract')", '(kind,key)'),
}

def export(db, path):
    data = {t: db.execute(q + ' order by 1').fetchall() for t, (q, _) in TABLES.items()}
    with gzip.open(path, 'wt', encoding='utf-8') as f: json.dump(data, f, default=str)
    return {t: len(r) for t, r in data.items()}

def import_(db, path):
    """Safe to repeat, and several saved runs can go into one database: row numbers are given afresh."""
    with gzip.open(path, 'rt', encoding='utf-8') as f: data = json.load(f)
    added, link_ids = {}, {}                                   # number in the file -> number here
    with db.transaction():
        for table, (_, key) in TABLES.items():
            added[table] = 0
            for r in data[table]:
                cols = [c for c in r if c.isidentifier() and not (c == 'id' and table in ('claim_check', 'link', 'link_check', 'job'))]
                if table == 'link_check': r = {**r, 'link_id': link_ids[r['link_id']]}
                vals = [Jsonb(r[c]) if c == 'payload' else r[c] for c in cols]
                sql = f'insert into {table}({",".join(cols)}) values({",".join(["%s"] * len(cols))})'
                same = SAME.get(table)
                if same and db.execute(f'select 1 from {table} where ' + ' and '.join(f'{c}=%s' for c in same),
                                       [r[c] for c in same]).fetchone(): continue
                new = db.execute(sql if same else f'{sql} on conflict {key} do nothing', vals).rowcount
                added[table] += new
                if table == 'link':
                    link_ids[r['id']] = db.execute('select id from link where claim_sha256=%s and problem_id=%s',
                                                   (r['claim_sha256'], r['problem_id'])).fetchone()['id']
                if table == 'problem' and new:                  # or matching would never find it
                    for t in terms(r['title'] + ' ' + r['text']):
                        db.execute('insert into problem_term values(%s,%s) on conflict do nothing', (r['id'], t))
        rebuild_df(db)
        catch_up_states(db)
    return added
