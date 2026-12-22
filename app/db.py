import os, pathlib
import psycopg
from psycopg.rows import dict_row

def connect():
    return psycopg.connect(os.environ['DATABASE_URL'], row_factory=dict_row, autocommit=True)

def migrate(db):
    for f in sorted((pathlib.Path(__file__).parent.parent / 'db').glob('*.sql')):
        db.execute(f.read_text())

if __name__ == '__main__':
    with connect() as c: migrate(c)
    print('migrated')
