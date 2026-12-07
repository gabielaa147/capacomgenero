"""Importa resultados locais do gerador v2/v3/v4 para o Neon, sem apagar registros."""
import argparse
import json
import os
import sqlite3
from pathlib import Path
from dotenv import load_dotenv
from persistence import setup


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('cache',type=Path)
    args=p.parse_args()
    load_dotenv(Path(__file__).resolve().parent/'.env')
    dsn=os.getenv('DATABASE_URL','').strip()
    if not dsn or not args.cache.is_file():
        p.error('Configure DATABASE_URL e informe um SQLite existente')
    import psycopg
    src=sqlite3.connect(args.cache.resolve().as_uri()+'?mode=ro',uri=True)
    count=0
    try:
        with psycopg.connect(dsn,connect_timeout=15) as conn:
            setup(conn)
            cur=src.execute('SELECT k,data,ts FROM genre_matches_v2')
            while rows:=cur.fetchmany(500):
                with conn.cursor() as pg:
                    pg.executemany('''INSERT INTO iptv_genre_matches_v2(k,data,ts) VALUES (%s,%s::jsonb,%s)
                    ON CONFLICT(k) DO UPDATE SET data=excluded.data,ts=excluded.ts
                    WHERE iptv_genre_matches_v2.ts < excluded.ts''', rows)
                conn.commit()
                count+=len(rows)
                print(f'Registros processados: {count}',flush=True)
            for kind,data in src.execute('SELECT kind,data FROM genre_maps'):
                conn.execute('INSERT INTO iptv_genre_maps VALUES (%s,%s::jsonb) ON CONFLICT(kind) DO NOTHING',(kind,data))
            conn.commit()
        print('Importação concluída. O SQLite original não foi modificado.')
    except (sqlite3.Error,psycopg.Error) as e:
        print('Falha na importação:',type(e).__name__,'; lotes confirmados foram preservados.')
        return 1
    finally:
        src.close()
    return 0

if __name__=='__main__':
    raise SystemExit(main())
