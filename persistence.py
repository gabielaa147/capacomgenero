"""Neon is the authoritative genre cache; SQLite is a per-run local mirror."""
import json
import time
from gerar_generos import Cache

SCHEMA = (
    '''CREATE TABLE IF NOT EXISTS iptv_genre_matches_v2 (
        k text PRIMARY KEY, data jsonb NOT NULL, ts double precision NOT NULL)''',
    '''CREATE TABLE IF NOT EXISTS iptv_genre_maps (
        kind text PRIMARY KEY, data jsonb NOT NULL)''',
)

def setup(conn):
    for stmt in SCHEMA:
        conn.execute(stmt)


def upsert_match(conn, key, data, ts):
    conn.execute('''INSERT INTO iptv_genre_matches_v2(k,data,ts) VALUES (%s,%s::jsonb,%s)
        ON CONFLICT(k) DO UPDATE SET data=excluded.data, ts=excluded.ts
        WHERE iptv_genre_matches_v2.ts <= excluded.ts''', (key, json.dumps(data, ensure_ascii=False), ts))

class NeonCache(Cache):
    def __init__(self, path, dsn, ttl=0):
        import psycopg
        self.dsn = dsn
        self.remote = psycopg.connect(dsn, connect_timeout=15, autocommit=True)
        try:
            setup(self.remote)
            super().__init__(path, ttl)
            self.restore()
        except BaseException:
            if hasattr(self, 'db'):
                self.db.close()
            self.remote.close()
            raise

    def restore(self):
        # A bounded cursor, never materialize all rows in Python.
        with self.db:
            self.db.execute('DELETE FROM genre_matches_v2')
            self.db.execute('DELETE FROM genre_maps')
            with self.remote.transaction():
                with self.remote.cursor(name='restore_genre_matches') as cur:
                    cur.execute('SELECT k,data,ts FROM iptv_genre_matches_v2')
                    while True:
                        rows = cur.fetchmany(1000)
                        if not rows:
                            break
                        self.db.executemany('INSERT INTO genre_matches_v2 VALUES (?,?,?)',
                                            [(k,json.dumps(d,ensure_ascii=False),ts) for k,d,ts in rows])
            for kind, data in self.remote.execute('SELECT kind,data FROM iptv_genre_maps'):
                self.db.execute('INSERT INTO genre_maps VALUES (?,?)',(kind,json.dumps(data,ensure_ascii=False)))

    def put(self, key, match):
        ts = time.time()
        # Persist remotely FIRST. A restart must not lose completed work.
        upsert_match(self.remote, key, match, ts)
        self.db.execute('INSERT OR REPLACE INTO genre_matches_v2 VALUES (?,?,?)',
                        (key,json.dumps(match,ensure_ascii=False),ts))
        self.db.commit()

    def maps(self, api):
        result = super().maps(api)
        for kind,data in result.items():
            self.remote.execute('''INSERT INTO iptv_genre_maps VALUES (%s,%s::jsonb)
                ON CONFLICT(kind) DO UPDATE SET data=excluded.data''',
                (kind,json.dumps(data,ensure_ascii=False)))
        return result

    def close(self):
        try:
            super().close()
        finally:
            self.remote.close()
