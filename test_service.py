import asyncio
import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from fastapi import HTTPException
from gerar_generos import Cache, process
import main

M3U='#EXTM3U\n#EXTINF:-1 group-title="Canais",Canal\nhttps://example.com/live/1\n#EXTINF:-1 group-title="Filmes" tvg-name="Teste [L]",Teste [L]\nhttps://example.com/movie/1.mp4\n#EXTINF:-1 group-title="Séries",Serie S01E01\nhttps://example.com/series/1.mp4\n#EXTINF:-1 group-title="Séries",Serie S01E02\nhttps://example.com/series/2.mp4\n'
MAPS={'movie':{12:'Aventura',18:'Drama'},'tv':{18:'Drama'}}
class FakeApi:
    def __init__(self,*a):
        self.requests=0
        self.session=self
    def close(self): pass
    def classify(self,info,cover,trusted):
        self.requests+=1
        return dict(ids=[12,18] if info[0]=='movie' else [18],tmdb_id=1,stage=7,origin='busca',reliable=True,similarity=1,title=info[1])

class FakeCache(Cache):
    shared=None
    def __init__(self,path,dsn,ttl):
        super().__init__(self.shared,ttl)
    def maps(self,api): return MAPS

class TestService(unittest.TestCase):
    def test_incremental_and_rename(self):
        with tempfile.TemporaryDirectory() as t:
            cache=Cache(Path(t)/'cache.db',0)
            api=FakeApi()
            try:
                out=io.StringIO(); p=[]
                a=process(io.StringIO(M3U),out,api,cache,MAPS,'todos',report_every=1,progress_callback=p.append)
                self.assertEqual(api.requests,2)
                self.assertEqual(a['saida'],5)
                self.assertEqual(a['renomeados_etapa_7'],1)
                self.assertIn('tvg-name="Teste",Teste',out.getvalue())
                self.assertIn('group-title="Canais"',out.getvalue())
                self.assertEqual(len(p),4)
                new=M3U+'#EXTINF:-1 group-title="Filmes",Outro\nhttps://example.com/movie/2.mp4\n'
                b=process(io.StringIO(new),io.StringIO(),api,cache,MAPS,'todos',report_every=0)
                self.assertEqual(api.requests,3)
                self.assertEqual(b['cache'],3)
            finally: cache.close()
    def test_service_publication_and_failure(self):
        with tempfile.TemporaryDirectory() as t, patch.dict(os.environ,{'IPTV_URL':'https://example.com/list','DATABASE_URL':'test','PLAYLIST_TOKEN':'secret','TMDB_API_KEY':'test','REUSE_COVER_CACHE':'0','DATA_DIR':t,'GENRE_MODE':'todos'}):
            FakeCache.shared=Path(t)/'persistent-sim.db'
            svc=main.Service()
            def download(url,path): path.write_text(M3U,encoding='utf-8')
            with patch.object(main,'NeonCache',FakeCache),patch.object(main,'TMDB',FakeApi),patch.object(main,'download',download):
                self.assertTrue(svc.refresh())
                original=svc.out.read_bytes()
                self.assertEqual(svc.snapshot()['published_entries'],5)
                self.assertTrue(svc.refresh())
                self.assertEqual(svc.snapshot()['tmdb_requests'],0)
                with patch.object(main,'download',side_effect=ValueError('bad source')):
                    self.assertFalse(svc.refresh())
                self.assertEqual(svc.out.read_bytes(),original)
                self.assertTrue(svc.snapshot()['ready'])
                self.assertEqual(svc.snapshot()['phase'],'error')
                main.app.state.service=svc
                with self.assertRaises(HTTPException) as err: main.playlist('wrong')
                self.assertEqual(err.exception.status_code,404)
                response=main.playlist('secret')
                async def collect():
                    return b''.join([chunk async for chunk in response.body_iterator])
                self.assertEqual(asyncio.run(collect()),original)
    def test_stop_and_empty(self):
        with tempfile.TemporaryDirectory() as t:
            cache=Cache(Path(t)/'cache.db',0)
            try:
                with self.assertRaises(ValueError): process(io.StringIO('#EXTM3U\n'),io.StringIO(),FakeApi(),cache,MAPS)
                import threading
                stop=threading.Event();stop.set()
                with self.assertRaises(InterruptedError): process(io.StringIO(M3U),io.StringIO(),FakeApi(),cache,MAPS,stop_event=stop)
            finally: cache.close()

if __name__=='__main__': unittest.main()
