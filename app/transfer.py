"""Save what a run produced, without any paper text, and load it into another database.
Only titles, addresses, licences, short quotes, statements and verdicts travel."""
import gzip, json
from psycopg.types.json import Jsonb
from .match import terms, rebuild_df

# table -> (query, conflict target). Order matters: each table only refers to earlier ones.
TABLES = {
 'passage': ("select sha256, '' as text, level from passage where sha256 in (select passage_sha256 from claim "
             "union select payload->>'passage_sha256' from job where kind='extract')", '(sha256)'),
 'paper': ("select id,source,doi,title,date,licence,url,topics,openalex_topic,passage_sha256 from paper "
           "where id in (select payload->>'paper' from job where kind='extract')", '(id)'),
 'claim': ('select * from claim', '(sha256)'),
 'claim_check': ('select * from claim_check', '(id)'),
 'problem': ("select id,kind,title,case when kind='paper' then text else '' end as text,fields,url,solved from problem "
             "where kind='paper' or id in (select problem_id from link)", '(id)'),
 'link': ('select * from link', '(id)'),
 'link_check': ('select * from link_check', '(id)'),
 'job': ("select id,kind,key,payload,priority,status,attempts from job where kind='extract'", '(kind,key)'),
}

def export(db, path):
    data = {t: db.execute(q + ' order by 1').fetchall() for t, (q, _) in TABLES.items()}
    with gzip.open(path, 'wt', encoding='utf-8') as f: json.dump(data, f, default=str)
    return {t: len(r) for t, r in data.items()}

def import_(db, path):
    """Safe to repeat. Meant for a database that has no links of its own yet (ids are kept)."""
    with gzip.open(path, 'rt', encoding='utf-8') as f: data = json.load(f)
    added = {}
    with db.transaction():
        for table, (_, key) in TABLES.items():
            added[table] = 0
            for r in data[table]:
                cols = [c for c in r if c.isidentifier()]
                if table == 'job': cols = [c for c in cols if c != 'id']
                vals = [Jsonb(r[c]) if c == 'payload' else r[c] for c in cols]
                new = db.execute(f'insert into {table}({",".join(cols)}) values({",".join(["%s"] * len(cols))}) '
                                 f'on conflict {key} do nothing', vals).rowcount
                added[table] += new
                if table == 'problem' and new:                  # or matching would never find it
                    for t in terms(r['title'] + ' ' + r['text']):
                        db.execute('insert into problem_term values(%s,%s) on conflict do nothing', (r['id'], t))
        for t in ('claim_check', 'link', 'link_check'):
            db.execute(f"select setval(pg_get_serial_sequence('{t}','id'), greatest((select max(id) from {t}), 1))")
        rebuild_df(db)
    return added
