"""Classifica M3U IPTV com metadados TMDB; não altera URLs de reprodução."""
import argparse
import getpass
import json
import os
import re
import sqlite3
import sys
import tempfile
import time
import unicodedata
from collections import Counter
from difflib import SequenceMatcher
from pathlib import Path
from urllib.parse import urlsplit

import requests
import regex

API = 'https://api.themoviedb.org/3'
ATTR = re.compile(r'(?<![\w-])([\w-]+)\s*=\s*(?:"([^"\r\n]*)"|\'([^\'\r\n]*)\'|([^\s,]+))', re.I)
EP = re.compile(r'(?<!\w)(?:s\s*\d{1,3}\s*e\s*\d{1,4}|\d{1,3}\s*x\s*\d{1,4}|(?:temporada|season)\s*\d+\s*[-.: ]*\s*(?:epis[oó]dio|episode|ep)\s*\d+)(?!\d)', re.I)
YEAR = re.compile(r'\s*(?:\(((?:19|20)\d{2})\)|\[((?:19|20)\d{2})\]|:\s*((?:19|20)\d{2}))(?=\s*(?:\[[^\]]*\]\s*)*$)')
TAGS = re.compile(r'\s*(?:\[(?:[^\]]*)\]|\((?:4k|uhd|fhd|hd|sd|dual|dublado|legendado|dub|leg|1080p|720p|2160p)\))', re.I)
SUFFIX = re.compile(r'(?:\s+|\s*[-|]\s*)(?:4k|uhd|fhd|hd|sd|dual(?:\s+audio)?|dublado|legendado|dub|leg|1080p|720p|2160p)\s*$', re.I)


def norm(text):
    text = unicodedata.normalize('NFKD', text.casefold())
    return ' '.join(re.sub(r'[^\w]+', ' ', ''.join(c for c in text if not unicodedata.combining(c))).split())


def split_extinf(line):
    quote = None
    for i, c in enumerate(line):
        if quote:
            if c == quote:
                quote = None
        elif c in ('"', "'") and (not i or line[i-1] == '='):
            quote = c
        elif c == ',':
            return line[:i], line[i+1:].rstrip('\r\n')
    return line.rstrip('\r\n'), ''


def attrs(prefix):
    return {m[1].lower(): next(v for v in m.groups()[1:] if v is not None) for m in ATTR.finditer(prefix)}


def identify(line, url, directives):
    prefix, title = split_extinf(line)
    a = attrs(prefix)
    title = title.strip() or a.get('tvg-name', '').strip()
    group = a.get('group-title', '') or next((s.split(':', 1)[1].strip() for s in directives if s.upper().startswith('#EXTGRP:')), '')
    g = norm(group)
    typ = norm(a.get('tvg-type', '') or a.get('type', ''))
    # Preserva grupos privados/adultos reconhecíveis, sem reclassificá-los.
    if re.search(r'\b(?:adultos?|adult|privad[oa]s?|private|xxx|18)\b', g):
        return None
    try:
        path = urlsplit(url).path.casefold()
    except ValueError:
        return None
    segments = set(path.split('/'))
    ep = EP.search(title)
    if 'live' in segments or typ in ('live', 'channel', 'tv channel'):
        return None
    if 'series' in segments or typ in ('series', 'serie', 'show', 'episode', 'tv show') or ep:
        kind = 'tv'
    elif 'movie' in segments or 'movies' in segments or typ in ('movie', 'film', 'vod'):
        kind = 'movie'
    elif re.search(r'\b(?:canais|canal|ao vivo|live|channels|channel|radio)\b', g):
        return None
    elif re.search(r'\b(?:series|serie|seriados|temporadas|novelas|animes)\b', g):
        kind = 'tv'
    elif re.search(r'\b(?:filmes|filme|movies|movie|cinema|vod)\b', g) or path.endswith(('.mp4','.mkv','.avi')):
        kind = 'movie'
    else:
        return None  # não arriscar classificar canal como filme
    if kind == 'tv' and ep:
        title = title[:ep.start()]
    year_m = YEAR.search(title)
    year = next((v for v in year_m.groups() if v), '') if year_m else ''
    title = YEAR.sub(' ', title)
    # Preserva tags entre colchetes para a primeira busca (etapas 1-6).
    title = re.sub(r'\b(1080p|720p|2160p|4k|FHD|HD|UHD|DUBLADO|LEGENDADO|DUAL AUDIO)\b(?![^\[]*\])', ' ', title, flags=re.I)
    title = re.sub(r'\((?:4k|uhd|fhd|hd|sd|dual|dublado|legendado|dub|leg|1080p|720p|2160p)\)', ' ', title, flags=re.I)
    while SUFFIX.search(title):
        title = SUFFIX.sub('', title)
    title = ' '.join(title.strip(' -|:._').split())
    ident = a.get('tmdb-id', '') or a.get('tmdb_id', '')
    ident = ident if ident.isdigit() and int(ident) > 0 else ''
    if not title and not ident:
        return None
    return kind, title, year, ident


def clean_title(title):
    return re.sub(r'\s+', ' ', re.sub(r'\[[^\[\]]*\]', ' ', title)).strip()

def cover_norm(text):
    return re.sub(r'[^a-z0-9]+',' ',unicodedata.normalize('NFKD',text).encode('ascii','ignore').decode().lower()).strip()

def key_for(info):
    kind, title, year, ident = info
    return f'{kind}:id:{ident}' if ident else f'{kind}:{cover_norm(clean_title(title))}:{year}'


class ApiError(Exception):
    pass


class FatalApiError(ApiError):
    pass


class TMDB:
    def __init__(self, key, token, delay, verbose=False):
        self.session = requests.Session()
        self.session.headers.update({'Accept': 'application/json'})
        if token:
            self.session.headers['Authorization'] = 'Bearer ' + token
        self.key = key if not token else ''
        self.delay = delay
        self.last = 0.0
        self.requests = 0
        self.verbose = verbose

    def log(self, message):
        if self.verbose:
            print(message, flush=True)

    def get(self, endpoint, **params):
        params['language'] = 'pt-BR'
        if self.key:
            params['api_key'] = self.key
        for attempt in range(4):
            time.sleep(max(0, self.delay - (time.monotonic() - self.last)))
            self.last = time.monotonic()
            self.requests += 1
            self.log(f"  [TMDB #{self.requests}] {endpoint} | tentativa {attempt + 1}/4")
            try:
                r = self.session.get(API + endpoint, params=params, timeout=(10, 35))
            except requests.RequestException:
                if attempt == 3:
                    raise ApiError('Falha de conexão com TMDB') from None
                self.log(f"  Falha de conexão; nova tentativa em {2 ** attempt}s")
                time.sleep(2 ** attempt)
                continue
            with r:
                if r.status_code in (401, 403):
                    raise FatalApiError('TMDB recusou a autenticação; confira a chave/token')
                if r.status_code == 404 and re.fullmatch(r'/(?:movie|tv)/\d+', endpoint):
                    return {}
                if r.status_code == 429 or r.status_code >= 500:
                    if attempt == 3:
                        raise FatalApiError('TMDB indisponível ou limite de requisições persistente (HTTP %s); tente novamente depois' % r.status_code)
                    try:
                        wait = float(r.headers.get('Retry-After', 0))
                    except ValueError:
                        wait = 0
                    if wait > 120:
                        raise FatalApiError('TMDB pediu uma pausa longa; tente novamente depois')
                    self.log(f"  HTTP {r.status_code}; nova tentativa em {max(2 ** attempt, wait):g}s")
                    time.sleep(max(2 ** attempt, wait))
                    continue
                if not r.ok:
                    raise FatalApiError('TMDB retornou HTTP %s; confira configuração' % r.status_code)
                try:
                    data = r.json()
                except ValueError:
                    raise ApiError('Resposta JSON inválida do TMDB') from None
                if not isinstance(data, dict):
                    raise ApiError('Resposta inesperada do TMDB')
                self.log(f"  Resposta HTTP {r.status_code} recebida")
                return data
        raise ApiError('Falha de consulta ao TMDB')

    def classify(self, info, cached_match=None, trusted_only=False):
        kind, title, year, ident = info
        cleaned = clean_title(title)
        def names(i):
            return [i.get(x) or '' for x in ('title','name','original_title','original_name')]
        def score(i, target):
            return max(SequenceMatcher(None, cover_norm(target), cover_norm(n)).ratio() for n in names(i))
        def released(i):
            return i.get('release_date' if kind == 'movie' else 'first_air_date') or ''
        def result(item, stage, origin, similarity=None, reliable=None):
            ids = item.get('genre_ids')
            if not isinstance(ids, list) or not ids:
                details = self.get(f'/{kind}/{item["id"]}')
                if not details:
                    return None
                ids = [g['id'] for g in details.get('genres', [])]
            return dict(ids=ids, tmdb_id=item['id'], stage=stage, origin=origin,
                        reliable=(stage is not None and stage <= 7) if reliable is None else reliable,
                        similarity=similarity, title=item.get('title') or item.get('name'))
        if ident or cached_match:
            tmdb_id = int(ident) if ident else cached_match['tmdb_id']
            item = self.get(f'/{kind}/{tmdb_id}')
            if item and item.get('id') == tmdb_id:
                item['genre_ids'] = [g['id'] for g in item.get('genres', [])]
                # Sem gêneros também é uma resposta válida de detalhes.
                return dict(ids=item['genre_ids'], tmdb_id=tmdb_id,
                            stage=None if ident else cached_match['stage'],
                            origin='m3u_id' if ident else 'neon',
                            reliable=True if ident else cached_match['reliable'],
                            similarity=None if ident else cached_match['similarity'],
                            title=item.get('title') or item.get('name'))
        candidates = {}; complete = True
        def search(target, cleaned_stage=False):
            nonlocal complete
            for attempt, use_year in enumerate([True, False] if year else [False]):
                params = {'query':target, 'include_adult':'false', 'page':1}
                if use_year:
                    params['year' if kind == 'movie' else 'first_air_date_year'] = year
                data = self.get('/search/' + kind, **params)
                if not isinstance(data.get('results'), list):
                    raise ApiError('Pesquisa TMDB sem resultados válidos no JSON')
                complete = complete and (data.get('total_pages') or 1) <= 1
                # Não exige poster_path: um título sem capa ainda pode ter gêneros.
                items = [i for i in data['results'] if isinstance(i,dict) and isinstance(i.get('id'),int)]
                candidates.update({i['id']:i for i in items})
                def number(st): return 7 if cleaned_stage else (6 if attempt else st)
                for st, pred in [
                    (1,lambda i: target.casefold() in [n.casefold() for n in names(i)[:2]]),
                    (2,lambda i: cover_norm(target) in [cover_norm(n) for n in names(i)[:2]]),
                    (3,lambda i: cover_norm(target) in [cover_norm(n) for n in names(i)[2:]])]:
                    matches = [i for i in items if pred(i)]
                    if len(matches) == 1: return matches[0],number(st)
                aliases = []
                for i in items:
                    alt = self.get(f'/{kind}/{i["id"]}/alternative_titles')
                    if any(cover_norm(x.get('title','')) == cover_norm(target) for x in alt.get('titles',alt.get('results',[]))):
                        aliases.append(i)
                if len(aliases) == 1: return aliases[0],number(4)
                ranked = sorted(items,key=lambda i:score(i,target),reverse=True)
                if ranked and score(ranked[0],target)>=.94 and (len(ranked)==1 or score(ranked[0],target)-score(ranked[1],target)>=.08):
                    return ranked[0],number(5)
            return None,None
        chosen,stage=search(title) if title else (None,None)
        if not chosen and cleaned and cleaned != title:
            chosen,stage=search(cleaned,True)
        # Alguns títulos incluem o próprio ano no nome (ex.: A Rebelião de 1907).
        if not chosen and year and cleaned:
            chosen,stage=search(f'{cleaned} {year}',True)
        if not chosen and complete and len(candidates)==1:
            chosen=next(iter(candidates.values())); stage=8
        if not chosen and len(candidates)>1:
            chosen=max(candidates.values(),key=lambda i:(score(i,cleaned or title),released(i),-i['id'])); stage=9
        if chosen and (not trusted_only or stage<=7):
            match = result(chosen,stage,'busca',score(chosen,cleaned or title))
            if match is not None: return match
        return dict(ids=[],tmdb_id=None,stage=None,origin='sem_correspondencia',reliable=False,similarity=None,title=None)


class Cache:
    def __init__(self, path, ttl):
        self.db = sqlite3.connect(path)
        self.db.execute('PRAGMA journal_mode=WAL')
        self.db.execute('CREATE TABLE IF NOT EXISTS genre_matches_v2 (k TEXT PRIMARY KEY, data TEXT NOT NULL, ts REAL NOT NULL)')
        self.db.execute('CREATE TABLE IF NOT EXISTS cover_ids (raw TEXT PRIMARY KEY, canonical TEXT NOT NULL, data TEXT NOT NULL, reliable INTEGER NOT NULL, tmdb_id INTEGER NOT NULL)')
        self.db.execute('CREATE INDEX IF NOT EXISTS cover_ids_canonical ON cover_ids(canonical,reliable,tmdb_id)')
        self.db.execute('CREATE TABLE IF NOT EXISTS genre_maps (kind TEXT PRIMARY KEY, data TEXT NOT NULL)')
        self.db.commit()
        self.ttl = ttl

    def get(self, key):
        row = self.db.execute('SELECT data,ts FROM genre_matches_v2 WHERE k=?', (key,)).fetchone()
        if row:
            match = json.loads(row[0])
            ttl = self.ttl if match['ids'] else 7 * 86400
            if not ttl or time.time() - row[1] < ttl:
                return match
        return None

    def put(self, key, match):
        self.db.execute('INSERT OR REPLACE INTO genre_matches_v2 VALUES (?,?,?)', (key, json.dumps(match,ensure_ascii=False), time.time()))
        self.db.commit()  # permite retomar após interrupção

    def import_neon(self, dsn):
        try:
            import psycopg
        except ImportError:
            raise ValueError('Instale psycopg[binary] para usar o Neon') from None
        # Uma leitura em lotes, em vez de uma consulta remota para cada episódio.
        try:
            with psycopg.connect(dsn,connect_timeout=15) as remote:
                with remote.cursor(name='genre_cover_ids') as cur:
                    cur.execute("SELECT cache_key,titulo,tipo,ano,tmdb_id,confiavel,etapa,similaridade FROM cover_cache WHERE tmdb_id IS NOT NULL AND tmdb_id > 0")
                    count=0
                    with self.db:
                        self.db.execute('DELETE FROM cover_ids')
                        while True:
                            rows=cur.fetchmany(1000)
                            if not rows: break
                            batch=[]
                            for raw,title,kind,year,ident,reliable,stage,similarity in rows:
                                if kind not in ('movie','tv'): continue
                                canonical=f'{kind}:{cover_norm(clean_title(title))}:{year or ""}'
                                data=dict(tmdb_id=ident,reliable=bool(reliable),stage=stage,similarity=similarity)
                                batch.append((raw,canonical,json.dumps(data),int(bool(reliable)),ident))
                            self.db.executemany('INSERT OR REPLACE INTO cover_ids VALUES (?,?,?,?,?)',batch)
                            count+=len(batch)
            return count
        except psycopg.Error:
            raise ValueError('Não foi possível ler cover_cache no Neon; confira DATABASE_URL e a tabela') from None

    def cover_match(self, info, trusted_only=False):
        kind,title,year,ident=info
        if ident: return None
        raw=f'{kind}:{cover_norm(title)}:{year}'
        canonical=key_for(info)
        for k in dict.fromkeys([raw,canonical]):
            row=self.db.execute('SELECT data,reliable FROM cover_ids WHERE raw=?',(k,)).fetchone()
            if row and (row[1] or not trusted_only): return json.loads(row[0])
        for reliable in ([1] if trusted_only else [1,0]):
            rows=self.db.execute('SELECT tmdb_id,MIN(data) FROM cover_ids WHERE canonical=? AND reliable=? GROUP BY tmdb_id LIMIT 2',(canonical,reliable)).fetchall()
            if rows: return json.loads(rows[0][1]) if len(rows)==1 else None
        return None

    def maps(self, api):
        result = {}
        for kind in ('movie', 'tv'):
            row = self.db.execute('SELECT data FROM genre_maps WHERE kind=?', (kind,)).fetchone()
            if row:
                result[kind] = {int(k): v for k, v in json.loads(row[0]).items()}
            else:
                data = api.get(f'/genre/{kind}/list')
                mapping = {g['id']: g['name'] for g in data.get('genres', [])}
                if not mapping:
                    raise FatalApiError('TMDB não retornou a lista de gêneros')
                self.db.execute('INSERT OR REPLACE INTO genre_maps VALUES (?,?)', (kind, json.dumps(mapping, ensure_ascii=False)))
                self.db.commit()
                result[kind] = mapping
        return result

    def close(self):
        self.db.close()


def rename_stage7(line):
    """Remove tags do nome exibido e de tvg-name, preservando episódios."""
    prefix, name = split_extinf(line)
    newline = '\r\n' if line.endswith('\r\n') else '\n' if line.endswith('\n') else ''

    def clean_name(value):
        def replace_tag(match):
            # Um episódio pode estar entre colchetes: [S01E02].
            episodes = [m.group(0) for m in EP.finditer(match.group(0))]
            return ' ' + ' '.join(episodes) + ' ' if episodes else ' '
        if not re.search(r'\[[^\[\]]*\]', value):
            return value
        return ' '.join(re.sub(r'\[[^\[\]]*\]', replace_tag, value).split())

    tvg = next((m for m in ATTR.finditer(prefix) if m[1].lower() == 'tvg-name'), None)
    if tvg:
        old = next(v for v in tvg.groups()[1:] if v is not None)
        new = clean_name(old)
        if new and new != old:
            quote = "'" if tvg.group(3) is not None else '"'
            if quote in new:
                quote = '"' if quote == "'" else "'"
            if quote not in new:
                replacement = tvg.group(1) + '=' + quote + new + quote
                prefix = prefix[:tvg.start()] + replacement + prefix[tvg.end():]
    new_name = clean_name(name)
    return prefix + ',' + (new_name or name) + newline


def change_group(line, group):
    prefix, name = split_extinf(line)
    newline = '\n' if line.endswith('\n') else ''
    value = 'group-title="' + group.replace('"', "'") + '"'
    match = next((m for m in ATTR.finditer(prefix) if m[1].lower() == 'group-title'), None)
    if match:
        prefix = prefix[:match.start()] + value + prefix[match.end():]
    else:
        prefix += ' ' + value
    return prefix + ',' + name + newline


# Unicode emoji sequences, including flags, skin tones, keycaps and joined emoji.
# Plain digits, # and * are not emoji unless followed by the keycap mark.
CATEGORY_EMOJI = regex.compile(
    r'[0-9#*]\uFE0F?\u20E3|[\p{Extended_Pictographic}\p{Emoji_Presentation}\p{Emoji_Modifier}\p{Regional_Indicator}]|[\uFE0E\uFE0F\u200D\u20E3\U000E0020-\U000E007F]'
)
CATEGORY_EDGE = ' \t-|:–—−/·•_»«>＜>│┃'
CATEGORY_PREFIX = re.compile(
    r'^(?:[\[({]\s*)?(?:filmes?|s[eé]ries?)(?!\w)(?:\s*[\])}])?', re.I
)


def clean_category(group):
    """Clean only group labels, never titles, URLs or classification inputs."""
    cleaned = ' '.join(CATEGORY_EMOJI.sub(' ', group).split()).strip(CATEGORY_EDGE)
    while True:
        updated = CATEGORY_PREFIX.sub('', cleaned, count=1).strip(CATEGORY_EDGE)
        if updated == cleaned:
            break
        cleaned = updated
    return cleaned or ('Geral' if group.strip() else '')


def original_group(lines):
    prefix, _ = split_extinf(lines[0])
    return attrs(prefix).get('group-title', '') or next((
        line.strip().split(':', 1)[1].strip() for line in lines[1:-1]
        if line.lstrip().upper().startswith('#EXTGRP:')), '')


def write_group(dest, lines, group):
    # Keep the EXTGRP directive consistent with group-title.
    dest.write(change_group(lines[0], group))
    for line in lines[1:]:
        if line.lstrip().upper().startswith('#EXTGRP:'):
            dest.write('#EXTGRP:' + group.replace('"', "'") + '\n')
        else:
            dest.write(line)
    if not lines[-1].endswith('\n'):
        dest.write('\n')


def category_key(group):
    return unicodedata.normalize('NFC', group).casefold()


def entries(src):
    """Preserva cabeçalho, comentários e diretivas. Cada entrada termina na URL."""
    pending = None
    for line in src:
        stripped = line.strip()
        if stripped.upper().startswith('#EXTINF:'):
            if pending is not None:
                raise ValueError('M3U inválido: entrada #EXTINF sem URL')
            pending = [line]
        elif pending is None:
            yield None, [line]
        else:
            pending.append(line)
            if stripped and not stripped.startswith('#'):
                yield stripped, pending
                pending = None
    if pending is not None:
        raise ValueError('M3U inválido: última entrada sem URL')


def process(src, dest, api, cache, maps, mode='principal', keep=False, report_every=1000, trusted_only=False, use_neon=False, progress_callback=None, stop_event=None):
    stats = Counter()
    # Cache temporário dos erros, limitado no tamanho. Erros não são gravados como "sem gênero".
    from collections import OrderedDict
    failed = OrderedDict()
    first = src.readline()
    if not first.strip().upper().startswith('#EXTM3U'):
        raise ValueError('Entrada sem cabeçalho #EXTM3U')
    dest.write(first if first.endswith('\n') else first + '\n')
    for url, lines in entries(src):
        if stop_event is not None and stop_event.is_set():
            raise InterruptedError("Atualização interrompida")
        if url is None:
            for line in lines:
                if line.lstrip().upper().startswith('#EXTGRP:'):
                    dest.write('#EXTGRP:' + clean_category(line.split(':', 1)[1]) + '\n')
                else:
                    dest.write(line)
            continue
        stats['entrada'] += 1
        info = identify(lines[0], url, lines[1:-1])
        original = original_group(lines)
        cleaned_original = clean_category(original)
        if cleaned_original != original:
            stats['categorias_originais_limpas'] += 1
        names = []
        if info:
            k = ('strict:' if trusted_only else 'all:') + ('neon:' if use_neon else 'local:') + key_for(info)
            match = cache.get(k)
            if match is not None:
                stats['cache'] += 1
                ids = match['ids']
            elif k in failed and time.monotonic() - failed[k] < 300:
                stats['erro'] += 1
                ids = []
            else:
                try:
                    cover = cache.cover_match(info, trusted_only) if use_neon else None
                    if getattr(api, "verbose", False):
                        api.log(f"[Entrada {stats['entrada']:,}] {info[0]}: {info[1]} | ano: {info[2] or '?'} | origem: {'Neon' if cover else ('ID M3U' if info[3] else 'busca')}")
                    match = api.classify(info, cover, trusted_only)
                    if getattr(api, "verbose", False):
                        api.log(f"  Resultado: {match['title'] or 'sem correspondência'} | etapa: {match['stage']} | gêneros: {len(match['ids'])}")
                    ids = match['ids']
                    cache.put(k, match)
                    stats['consultados'] += 1
                    stats['origem_'+match['origin']] += 1
                    if match['tmdb_id'] and not match['reliable']:
                        stats['novos_nao_confiaveis'] += 1
                    if match['stage'] is not None:
                        stats['etapa_'+str(match['stage'])] += 1
                except FatalApiError:
                    raise
                except ApiError as e:
                    if getattr(api, "verbose", False):
                        api.log(f"  Erro: {e}")
                    stats['erro'] += 1
                    ids = []
                    failed[k] = time.monotonic()
                    failed.move_to_end(k)
                    if len(failed) > 2048:
                        failed.popitem(last=False)
            names = list(dict.fromkeys(maps[info[0]][i] for i in ids if i in maps[info[0]]))
            # Usa também a etapa registrada no cache local ou importada do Neon.
            # Renomeia antes de copiar para as categorias (inclusive a original).
            if match is not None and match.get('tmdb_id') and match.get('stage') == 7:
                renamed = rename_stage7(lines[0])
                if renamed != lines[0]:
                    lines[0] = renamed
                    stats['renomeados_etapa_7'] += 1
        if not info or not names:
            if original:
                write_group(dest, lines, cleaned_original)
            else:
                dest.writelines(lines)
                if not lines[-1].endswith('\n'):
                    dest.write('\n')
            stats['preservados'] += 1
            if info:
                stats['sem_genero'] += 1
            stats['saida'] += 1
        else:
            names = names[:1] if mode == 'principal' else names
            groups = []
            if keep and cleaned_original:
                groups.append(cleaned_original)
            groups.extend(clean_category(name) for name in names)
            # Avoid writing the same category twice for this entry. Different URLs
            # and different input entries are never deduplicated globally.
            unique = {}
            for group in groups:
                if group:
                    unique[category_key(group)] = group
            for group in unique.values():
                write_group(dest, lines, group)
                stats['saida'] += 1
            stats['classificados'] += 1
        if report_every and stats['entrada'] % report_every == 0:
            if progress_callback is not None:
                progress_callback(dict(stats))
            print(f"Entradas: {stats['entrada']:,} | Classificadas: {stats['classificados']:,} | Cache: {stats['cache']:,} | Consultas de títulos: {stats['consultados']:,} | Sem gênero: {stats['sem_genero']:,} | Erros: {stats['erro']:,} | Saída: {stats['saida']:,}", flush=True)
    if not stats['entrada']:
        raise ValueError('M3U sem entradas de reprodução')
    return stats


def download(url, path):
    try:
        with requests.get(url, stream=True, timeout=(15, 90)) as r:
            if not r.ok:
                raise ValueError(f'Origem M3U retornou HTTP {r.status_code}')
            with open(path, 'wb') as f:
                for chunk in r.iter_content(256 * 1024):
                    f.write(chunk)
    except requests.RequestException:
        raise ValueError('Não foi possível baixar o M3U; confira a origem e a conexão') from None


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('entrada', help='Caminho local do M3U ou URL HTTP(S)')
    p.add_argument('saida', help='Caminho para o novo M3U')
    p.add_argument('--cache', default='generos_cache.db', help='Banco SQLite de gêneros')
    p.add_argument('--modo', choices=['principal', 'todos'], default='principal')
    p.add_argument('--manter-categorias', action='store_true', help='Também copia as entradas nas categorias originais (aumenta o tamanho)')
    p.add_argument('--neon', action='store_true', help='Reutiliza IDs TMDB da tabela cover_cache via DATABASE_URL (somente leitura)')
    p.add_argument('--somente-confiaveis', action='store_true', help='Não aceita correspondências não confiáveis (etapas 8 e 9 e IDs Neon não confiáveis)')
    p.add_argument('--delay', type=float, default=0.25, help='Intervalo mínimo entre requisições TMDB em segundos')
    p.add_argument('--validade-dias', type=int, default=0, help='Validade dos resultados positivos: 0 = sem expiração')
    p.add_argument('--progresso', type=int, default=100, help='Mostrar progresso a cada N entradas; 0 desativa')
    p.add_argument('--detalhado', action='store_true', help='Mostrar título, consultas TMDB e tentativas sem exibir credenciais')
    args = p.parse_args()
    if args.delay < 0 or args.validade_dias < 0 or args.progresso < 0:
        p.error('Use delay >= 0, validade e progresso >= 0')
    env_file = Path(__file__).resolve().parent / ".env"
    if env_file.is_file():
        try:
            from dotenv import load_dotenv
        except ImportError:
            p.error("Instale python-dotenv para ler o arquivo .env")
        load_dotenv(env_file)
    key = os.getenv('TMDB_API_KEY', '').strip()
    token = os.getenv('TMDB_READ_TOKEN', '').strip()
    if not key and not token:
        key = getpass.getpass('Chave API TMDB (v3): ').strip()
    if not key and not token:
        p.error('Informe TMDB_API_KEY ou TMDB_READ_TOKEN')
    out = Path(args.saida).resolve()
    local = not args.entrada.lower().startswith(('http://', 'https://'))
    cache_path = Path(args.cache).resolve()
    if out == cache_path or (local and Path(args.entrada).resolve() in (out, cache_path)):
        p.error('Entrada, saída e banco de cache precisam ser arquivos diferentes')
    out.parent.mkdir(parents=True, exist_ok=True)
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    api = TMDB(key, token, args.delay, args.detalhado)
    cache = None
    part = None
    try:
        cache = Cache(cache_path, args.validade_dias * 86400)
        if args.neon:
            dsn=os.getenv('DATABASE_URL','').strip()
            if not dsn: raise ValueError('Configure DATABASE_URL para usar --neon')
            print('IDs TMDB importados do Neon:',cache.import_neon(dsn),flush=True)
        maps = cache.maps(api)
        with tempfile.TemporaryDirectory(prefix='m3u-generos-') as work:
            source = Path(args.entrada) if local else Path(work) / 'origem.m3u'
            if not local:
                print('Baixando M3U...', flush=True)
                download(args.entrada, source)
            print('Classificando entradas...', flush=True)
            with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', newline='\n', dir=out.parent, prefix=out.name+'.', suffix='.part', delete=False) as dst:
                part = Path(dst.name)
                with source.open(encoding='utf-8-sig', errors='strict', newline=None) as src:
                    stats = process(src, dst, api, cache, maps, args.modo, args.manter_categorias, args.progresso, args.somente_confiaveis, args.neon)
            os.replace(part, out)
            print('\nConcluído:', out)
            print(json.dumps(dict(stats), ensure_ascii=False, indent=2))
            print('Requisições HTTP TMDB:', api.requests)
    except KeyboardInterrupt:
        print('\nInterrompido. Cache salvo; execute novamente para retomar. Saída anterior preservada.', file=sys.stderr)
        return 130
    except (ApiError, ValueError, OSError, sqlite3.Error) as e:
        print('Erro:', str(e) if isinstance(e, (ApiError, ValueError)) else type(e).__name__, file=sys.stderr)
        print('Cache preservado; saída anterior não foi substituída.', file=sys.stderr)
        return 1
    finally:
        if part and part.exists():
            part.unlink()
        if cache:
            cache.close()
        api.session.close()
    return 0


if __name__ == '__main__':
    sys.exit(main())
