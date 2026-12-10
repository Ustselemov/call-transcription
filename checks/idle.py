"""Read-only idle guard and consistent SQLite backups before replacing workers."""
import sqlite3
import sys
from pathlib import Path
from contextlib import closing

base = Path('/data/meetings')
for file, query in [
    ('jobs.sqlite3', "select count(*) from jobs where status in ('running','queued','retrying')"),
    ('chat.sqlite', "select count(*) from calls where finished=0"),
]:
    path = base / file
    if not path.exists():
        continue
    with closing(sqlite3.connect(path.as_uri()+'?mode=ro', uri=True)) as db:
        busy = db.execute(query).fetchone()[0]
        if file == 'chat.sqlite' and db.execute("select 1 from sqlite_master where name='outbox'").fetchone():
            busy += db.execute("select count(*) from outbox where notified=0").fetchone()[0]
        if busy:
            raise SystemExit('Обновление отменено. Есть активные встречи или незавершённые отправки.')
        if len(sys.argv)>1:
            target = base/'snapshots'/sys.argv[1]/file
            target.parent.mkdir(parents=True,exist_ok=True)
            with closing(sqlite3.connect(target)) as copy:
                db.backup(copy)
                assert copy.execute('pragma quick_check').fetchone()[0]=='ok'
            print('SNAPSHOT',target)
