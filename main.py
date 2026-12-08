"""Web service for one configured M3U source. Run with one Uvicorn worker."""
import hashlib
import logging
import os
import secrets
import tempfile
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException
from fastapi.responses import StreamingResponse

from gerar_generos import TMDB, ApiError, download, process
from persistence import NeonCache

load_dotenv(Path(__file__).resolve().parent / '.env')
logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
log = logging.getLogger('generos')

def boolenv(name, default=False):
    return os.getenv(name, '1' if default else '0').strip().lower() in ('1','true','yes','sim')

class Service:
    def __init__(self):
        self.source = os.getenv('IPTV_URL','').strip()
        self.dsn = os.getenv('DATABASE_URL','').strip()
        self.key = os.getenv('TMDB_API_KEY','').strip()
        self.read_token = os.getenv('TMDB_READ_TOKEN','').strip()
        self.token = os.getenv('PLAYLIST_TOKEN','').strip()
        self.interval = int(os.getenv('UPDATE_SECONDS','86400'))
        self.retry = int(os.getenv('RETRY_SECONDS','900'))
        self.delay = float(os.getenv('TMDB_DELAY','0'))
        self.mode = os.getenv('GENRE_MODE','todos').strip().lower()
        self.keep = boolenv('KEEP_ORIGINAL_CATEGORIES', True)
        self.trusted = boolenv('TRUSTED_ONLY')
        self.use_neon = boolenv('REUSE_COVER_CACHE', True)
        self.ttl = int(os.getenv('GENRE_VALIDITY_DAYS','0'))
        if not (self.source.startswith(('https://','http://')) and self.dsn and self.token and (self.key or self.read_token)):
            raise ValueError('Configure IPTV_URL, DATABASE_URL, PLAYLIST_TOKEN e TMDB_API_KEY ou TMDB_READ_TOKEN')
        if self.interval < 300 or self.retry < 60 or self.delay < 0 or self.ttl < 0 or self.mode not in ('principal','todos'):
            raise ValueError('Intervalos, validade ou GENRE_MODE inválidos')
        self.root = Path(os.getenv('DATA_DIR','data')).resolve()
        self.root.mkdir(parents=True,exist_ok=True)
        fingerprint = hashlib.sha256(repr(("category-clean-v1",self.source,self.mode,self.keep,self.trusted,self.use_neon)).encode()).hexdigest()[:20]
        self.out = self.root / f'playlist-{fingerprint}.m3u'
        self.lock = threading.Lock()
        self.stop = threading.Event()
        self.thread = None
        self.state = dict(updating=False, phase='idle', updated_at=int(self.out.stat().st_mtime) if self.out.exists() else None,
                          last_attempt=None, next_update_at=None, error=None, stats={}, tmdb_requests=0,
                          cover_ids_loaded=0, published_entries=None)

    def update(self, **kw):
        with self.lock:
            self.state.update(kw)

    def snapshot(self):
        with self.lock:
            return {**self.state,'stats':dict(self.state['stats']),
                        'ready':self.out.is_file(),'update_seconds':self.interval,'genre_mode':self.mode,'keep_original_categories':self.keep}

    def refresh(self):
        self.update(updating=True,phase='downloading',last_attempt=int(time.time()),next_update_at=None,
                    error=None,stats={},tmdb_requests=0,cover_ids_loaded=0)
        api = TMDB(self.key,self.read_token,self.delay,False)
        cache = None
        part = None
        try:
            with tempfile.TemporaryDirectory(prefix='genre-work-',dir=self.root) as work:
                work = Path(work)
                source = work / 'source.m3u'
                download(self.source, source)
                self.update(phase='loading_cache')
                cache = NeonCache(work/'mirror.sqlite',self.dsn,self.ttl*86400)
                if self.use_neon:
                    # A new Neon database can be used without cover_cache.
                    exists = cache.remote.execute("SELECT to_regclass('cover_cache') IS NOT NULL").fetchone()[0]
                    if exists:
                        self.update(cover_ids_loaded=cache.import_neon(self.dsn))
                    else:
                        log.info('Tabela cover_cache ausente; usando busca TMDB')
                maps = cache.maps(api)
                self.update(phase='classifying')
                def progress(stats):
                    self.update(stats=stats,tmdb_requests=api.requests)
                with tempfile.NamedTemporaryFile(mode='w',encoding='utf-8',newline='\n',dir=self.root,
                                                 prefix='playlist-',suffix='.part',delete=False) as dst:
                    part=Path(dst.name)
                    with source.open(encoding='utf-8-sig',errors='strict',newline=None) as src:
                        stats=process(src,dst,api,cache,maps,self.mode,self.keep,100,self.trusted,self.use_neon,
                                      progress_callback=progress,stop_event=self.stop)
                    dst.flush()
                    os.fsync(dst.fileno())
                if self.stop.is_set():
                    raise InterruptedError('Atualização interrompida')
                with self.lock:
                    os.replace(part,self.out)
                    self.state.update(updated_at=int(time.time()),published_entries=stats['saida'],stats=dict(stats),
                                      tmdb_requests=api.requests,phase='ready',error=None)
                log.info('Playlist publicada: %d entradas, %d classificadas, %d erros de consulta',stats['saida'],stats['classificados'],stats['erro'])
                return True
        except Exception as e:
            # No raw exceptions: HTTP/DB errors may contain URLs or credentials.
            message = str(e) if isinstance(e,ApiError) else {
                'ValueError':'M3U inválido, falha de download ou configuração do banco',
                'UnicodeDecodeError':'M3U não está em UTF-8 válido',
                'InterruptedError':'Atualização interrompida',
            }.get(type(e).__name__, type(e).__name__)
            self.update(error=message,phase='error',tmdb_requests=api.requests)
            log.warning('Atualização falhou: %s',message)
            return False
        finally:
            if part is not None:
                part.unlink(missing_ok=True)
            if cache is not None:
                cache.close()
            api.session.close()
            self.update(updating=False)

    def run(self):
        # On persistent disk, don't redo an already fresh output on restart.
        if self.out.exists():
            remaining=max(0,self.interval-(time.time()-self.out.stat().st_mtime))
            self.update(phase='ready',next_update_at=int(time.time()+remaining))
            if self.stop.wait(remaining): return
        while not self.stop.is_set():
            try:
                success=self.refresh()
            except Exception as e:
                self.update(updating=False,phase='error',error=type(e).__name__)
                success=False
            wait=self.interval if success else self.retry
            self.update(next_update_at=int(time.time()+wait))
            self.stop.wait(wait)

@asynccontextmanager
async def lifespan(app):
    svc=Service()
    app.state.service=svc
    svc.thread=threading.Thread(target=svc.run,daemon=True,name='genre-worker')
    svc.thread.start()
    try:
        yield
    finally:
        svc.stop.set()

app=FastAPI(lifespan=lifespan,docs_url=None,redoc_url=None,openapi_url=None)

@app.api_route('/', methods=['GET', 'HEAD'])
@app.api_route('/status', methods=['GET', 'HEAD'])
def status():
    return app.state.service.snapshot()

@app.get('/playlist.m3u')
@app.get('/playlist/{token}.m3u')
def playlist(token: str = ''):
    svc=app.state.service
    if not secrets.compare_digest(token.encode(),svc.token.encode()):
        raise HTTPException(404)
    with svc.lock:
        try:
            f=svc.out.open('rb')
        except FileNotFoundError:
            raise HTTPException(503,'Playlist ainda em preparação; consulte /status') from None
        size=os.fstat(f.fileno()).st_size
    # Keep this particular file open while sending, even if a refresh replaces it.
    def chunks():
        try:
            while chunk:=f.read(256*1024): yield chunk
        finally:
            f.close()
    return StreamingResponse(chunks(),media_type='audio/x-mpegurl',headers={
        'Content-Length':str(size),'Cache-Control':'no-store'})
