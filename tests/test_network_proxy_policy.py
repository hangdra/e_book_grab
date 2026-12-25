"""Application networking: only the explicit crawler proxy may be used.

All traffic here stays on random loopback ports. Public-looking host names and
a documentation-only IP resolve to the fixture, never to the Internet.
"""
import importlib
import io
import json
import os
from pathlib import Path
import socket
import subprocess
import time
import urllib.request
from urllib.error import HTTPError
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qs
import wave

from ebook_crawler.fetcher import Fetcher
from ebook_crawler import book_sync,translator
from ebook_crawler.database import Database
from ebook_crawler.narration import Narration
from reader_app import server,worker
from synthesis.src.novel_tts.platform import net
from synthesis.src.novel_tts.cli import doctor,models
cli=importlib.import_module("synthesis.src.novel_tts.cli.main")


class NetworkProxyPolicyTests(unittest.TestCase):
    def setUp(self):
        self.root=Path(self.enterContext(tempfile.TemporaryDirectory(prefix="network-policy-test-"))).resolve()
        self.direct=[];self.trap=[];self.crawler=[];self.header_records=[]

        self_outer=self
        def make_handler(records,kind):
            class Handler(BaseHTTPRequestHandler):
                def log_message(self,*a):pass
                def emit(self,status,body,typ="text/plain",headers=None):
                    self.send_response(status);self.send_header("Content-Type",typ)
                    self.send_header("Content-Length",str(len(body)))
                    for k,v in (headers or {}).items():self.send_header(k,v)
                    self.end_headers();self.wfile.write(body)
                def do_GET(self):
                    records.append((self.command,self.path,self.headers.get("Host")))
                    if kind=="direct":self_outer.header_records.append(dict(self.headers))
                    if kind=="trap":return self.emit(502,b"unexpected system proxy")
                    if kind=="crawler":return self.emit(200,b"<html><body>crawler proxy</body></html>","text/html")
                    if self.path.endswith("/shelf/redirect"):
                        return self.emit(302,b"",headers={"Location":f"http://different.test.invalid:{self.server.server_port}/redirect-target"})
                    if self.path.endswith("/shelf/html"):
                        return self.emit(200,b"<script>alert(1)</script>","text/html")
                    if self.path.endswith("/audio") and self.headers.get("Range"):
                        return self.emit(206,b"234", "audio/wav",{"Content-Range":"bytes 2-4/10","Accept-Ranges":"bytes","Set-Cookie":"secret=wrong"})
                    if self.path.endswith("/audio"):
                        return self.emit(200,b"0123456789","audio/wav")
                    if self.path.startswith("/pool-transfer?redirect"):
                        return self.emit(302,b"",headers={"Location":f"http://different.test.invalid:{self.server.server_port}/redirect-target"})
                    if self.path.startswith("/redirect"):
                        return self.emit(302,b"",headers={"Location":f"http://different.test.invalid:{self.server.server_port}/healthz"})
                    if self.path.startswith("/pool-transfer"):
                        return self.emit(200,b"original compressed bytes","application/zip")
                    return self.emit(200,b'{"status":"ok"}',"application/json")
                def do_POST(self):
                    n=int(self.headers.get("Content-Length") or 0)
                    body=self.rfile.read(n)
                    records.append((self.command,self.path,self.headers.get("Host")))
                    if kind=="trap":return self.emit(502,b"unexpected system proxy")
                    if self.path.startswith("/api/sync/"):
                        value={"protocol":"books-1","ok":True}
                        return self.emit(200,json.dumps(value).encode(),"application/json")
                    if self.path.startswith("/api/v1/tts/prefetch"):
                        return self.emit(200,b'{"window_id":"fixture","status":"active"}',"application/json")
                    if self.path.startswith("/api/v1/tts"):
                        wav=io.BytesIO()
                        with wave.open(wav,"wb") as f:
                            f.setnchannels(1);f.setsampwidth(2);f.setframerate(24000);f.writeframes(b"\0\0"*100)
                        return self.emit(200,wav.getvalue(),"audio/wav")
                    if self.path.startswith("/bmcx"):
                        return self.emit(200,"繁体".encode())
                    if self.path.startswith("/baidu"):
                        src=parse_qs(body.decode()).get("query",["繁體"])[0]
                        value={"data":[{"src":src,"dst":"繁体"}],"status":0,"from":"cht","to":"zh","type":2}
                        return self.emit(200,json.dumps(value,ensure_ascii=False).encode(),"application/json")
                    return self.emit(200,b'{"status":"ok"}',"application/json")
                def do_PUT(self):return self.do_POST()
                def do_DELETE(self):
                    records.append((self.command,self.path,self.headers.get("Host")))
                    return self.emit(200,b'{"status":"cancelled"}',"application/json")
            return Handler

        def serve(records,kind):
            http=ThreadingHTTPServer(("127.0.0.1",0),make_handler(records,kind))
            t=threading.Thread(target=http.serve_forever,daemon=True);t.start()
            def close():http.shutdown();http.server_close();t.join(5)
            self.addCleanup(close)
            return http.server_port
        self.direct_port=serve(self.direct,"direct")
        self.trap_port=serve(self.trap,"trap")
        self.crawler_port=serve(self.crawler,"crawler")
        self.base=f"http://reader.test.invalid:{self.direct_port}"
        self.ip_base=f"http://203.0.113.7:{self.direct_port}"
        self.loopback=f"http://127.0.0.1:{self.direct_port}"
        self.trap_url=f"http://127.0.0.1:{self.trap_port}"
        self.crawler_url=f"http://127.0.0.1:{self.crawler_port}"
        real_getaddrinfo=socket.getaddrinfo
        def dns(host,*args,**kwargs):
            if host in {"reader.test.invalid","different.test.invalid","203.0.113.7","translation.test.invalid"}:
                host="127.0.0.1"
            elif host=="crawler.test.invalid":
                raise OSError("crawler destination must use explicit test proxy")
            return real_getaddrinfo(host,*args,**kwargs)
        self.enterContext(patch("socket.getaddrinfo",side_effect=dns))
        self.enterContext(patch.dict(os.environ,{k:self.trap_url for k in
            ("http_proxy","https_proxy","all_proxy","HTTP_PROXY","HTTPS_PROXY","ALL_PROXY")}|{"no_proxy":"","NO_PROXY":"","EBOOK_PROXY_URL":self.crawler_url}))
        # Simulated OS proxy survives even if process environment is ignored.
        self.enterContext(patch("urllib.request.getproxies",return_value={"http":self.trap_url,"https":self.trap_url}))

    def tearDown(self):
        self.assertEqual(self.trap,[], "a non-crawler accidentally contacted the system/environment proxy")

    def test_reader_all_hosts_get_post_probe_and_direct_redirect(self):
        lib=server.Library(self.root/"reader")
        for base in (self.base,self.ip_base,self.loopback):
            self.assertEqual(lib._tts_get_json(base,"/healthz")["status"],"ok")
            self.assertEqual(lib._tts_post_json(base,"/test",{"fixture":1})["status"],"ok")
            self.assertEqual(lib._tts_get_bytes(base,"/pool-transfer?ok=1")[0],b"original compressed bytes")
            self.assertEqual(lib._tts_get_json(base,"/redirect")["status"],"ok")
            with self.assertRaises(server.ApiError) as error:lib._tts_get_bytes(base,"/pool-transfer?redirect=1")
            self.assertEqual(error.exception.extra["remote_status"],302)
        self.assertFalse(any(row[1]=="/redirect-target" for row in self.direct))
        server.write_json_file(lib.services_file,{"services":[dict(id="svc",name="test",url=self.base)]},backup=False)
        probe=lib.probe_service("svc")
        self.assertTrue(probe["ok"],probe)
        self.assertTrue(any("reader.test.invalid" in r[2] for r in self.direct))
        self.assertTrue(any("203.0.113.7" in r[2] for r in self.direct))

    def test_actual_book_sync_narration_and_non_crawler_translation_are_direct(self):
        self.assertTrue(book_sync.remote(self.loopback,"compare",{"fixture":1})["ok"])
        db=Database(self.root/"narration.sqlite3")
        with patch.dict(os.environ,EBOOK_TTS_URL=self.base,EBOOK_TTS_VOICE="test"):
            narration=Narration(db);key=narration.key("测试句。")
            self.assertTrue(narration.render(key,"测试句。"))
            self.assertTrue(narration.path(key).exists())
        translation=f"http://translation.test.invalid:{self.direct_port}"
        # Even an obsolete explicit translator proxy argument cannot route
        # chapter-cleaning traffic to the configured crawler proxy.
        with (patch.object(translator,"BMCX_ENDPOINT",translation+"/bmcx"),
              patch.object(translator,"BAIDU_ENDPOINT",translation+"/baidu"),
              patch.object(translator,"_BAIDU_WARMUP_URLS",(translation+"/warmup",))):
            self.assertEqual(translator.BmcxTranslator(proxy_url=self.crawler_url,retries=0,delay=0).convert("繁體"),"繁体")
            self.assertEqual(translator.BaiduTranslator(proxy_url=self.crawler_url,retries=0,delay=0).convert("繁體"),"繁体")
        self.assertEqual(self.crawler,[])
        self.assertTrue(any("/warmup" in r[1] for r in self.direct))
        self.assertTrue(any("/baidu" in r[1] for r in self.direct))
        self.assertTrue(any("/bmcx" in r[1] for r in self.direct))

    def test_crawler_explicit_proxy_http1_http2_and_disabled_mode(self):
        crawler=Fetcher(("crawler.test.invalid",),"test",proxy_url=self.crawler_url,delay=0,retries=0,http2_hosts=())
        self.assertEqual(crawler.get("http://crawler.test.invalid/chapter").status_code,200)
        crawler_http2=Fetcher(("crawler.test.invalid",),"test",proxy_url=self.crawler_url,delay=0,retries=0,http2_hosts=("crawler.test.invalid",))
        self.assertEqual(crawler_http2.get("http://crawler.test.invalid/chapter").status_code,200)
        from ebook_crawler import fetcher as fetcher_module
        if fetcher_module.httpx is not None:self.assertIsNotNone(getattr(crawler_http2._local,"http2_client",None))
        self.assertEqual(len(self.crawler),2)
        self.assertTrue(all("http://crawler.test.invalid/" in row[1] for row in self.crawler))
        no_proxy=Fetcher(("reader.test.invalid",),"test",proxy_url=None,delay=0,retries=0,http2_hosts=())
        self.assertEqual(no_proxy.get(self.base+"/healthz").status_code,200)
        self.assertEqual(len(self.crawler),2)
        self.assertEqual(os.environ["EBOOK_PROXY_URL"],self.crawler_url)

    def test_tts_health_helpers_and_worker_child_do_not_inherit_proxy(self):
        self.assertTrue(cli._health_ok("reader.test.invalid",self.direct_port))
        with patch.object(cli.net,"lan_urls",return_value=(self.base+"/",)):
            self.assertTrue(cli._lan_reachable("0.0.0.0",self.direct_port))
        self.assertEqual(doctor._port_status("127.0.0.1",self.direct_port),(True,"已有 novel-tts 在运行"))
        fake_db=SimpleNamespace(path=self.root/"library.sqlite3",get_app_setting=lambda _:None)
        with patch.dict(os.environ,EBOOK_TTS_DATA_DIR=str(self.root/"worker")):
            proc=worker.LocalSpeech(fake_db)
            with patch.object(worker.subprocess,"Popen",return_value=SimpleNamespace(poll=lambda:None)) as spawn:
                self.assertTrue(proc.control("start")["running"])
                env=spawn.call_args.kwargs["env"]
                self.assertEqual(env["NO_PROXY"],"*");self.assertEqual(env["no_proxy"],"*")
                self.assertFalse(any(k.lower().endswith("_proxy") and k.lower()!="no_proxy" for k in env))
                self.assertEqual(env["EBOOK_PROXY_URL"],self.crawler_url)
                self.assertEqual(os.environ["HTTP_PROXY"],self.trap_url)

    def test_explicit_model_proxy_rejected_and_only_fake_child_sanitized(self):
        # Real child process imports a local inert test SDK, never Hugging Face.
        package=self.root/"fake-sdk";package.mkdir()
        (package/"huggingface_hub.py").write_text(
            "import os,json,pathlib\n"
            "def snapshot_download(**kwargs):\n"
            " p=pathlib.Path(kwargs['local_dir']);p.mkdir(parents=True,exist_ok=True)\n"
            " (p/'test-marker.json').write_text(json.dumps({'proxy':{k:v for k,v in os.environ.items() if k.lower().endswith('_proxy')},'repo':kwargs['repo_id']}))\n")
        dest=self.root/"fixture-model"
        with patch.object(models,"target_dir",return_value=dest),patch.dict(os.environ,PYTHONPATH=str(package)):
            self.assertEqual(models.download("qwen3tts",proxy=self.trap_url),2)
            self.assertFalse(dest.exists())
            self.assertEqual(models.download("qwen3tts"),0)
        marker=json.loads((dest/"test-marker.json").read_text())
        self.assertEqual(marker["proxy"],{"NO_PROXY":"*","no_proxy":"*"})
        self.assertEqual(os.environ["HTTP_PROXY"],self.trap_url)

    def start_reader(self,actual_base=None):
        lib=server.Library(self.root/"remote-reader")
        server.write_json_file(lib.services_file,{"version":1,"services":[dict(id="svc_fixture",name="direct fixture",url=actual_base or self.base,is_default=True)]},backup=False)
        http=server.AppServer(("127.0.0.1",0),server.Handler,lib)
        t=threading.Thread(target=http.serve_forever,daemon=True);t.start()
        def close():http.shutdown();http.server_close();t.join(5)
        self.addCleanup(close)
        return f"http://127.0.0.1:{http.server_port}"

    def test_same_origin_reader_gateway_exact_paths_headers_range_and_errors(self):
        app=self.start_reader()
        prefix=app+"/api/library/services/svc_fixture/direct"
        with net.direct_urlopen(prefix+"/healthz",timeout=4) as r:
            self.assertEqual(json.load(r)["status"],"ok")
        origin={"Origin":app,"Sec-Fetch-Site":"same-origin","Content-Type":"application/json"}
        put=urllib.request.Request(prefix+"/api/v1/reader/books/bk_test",method="PUT",data=b"{}",headers=origin)
        with net.direct_urlopen(put,timeout=4) as r:self.assertEqual(r.status,200)
        cancel=urllib.request.Request(prefix+"/api/v1/tts/prefetch/fixture?session_id=s",method="DELETE",headers=origin)
        with net.direct_urlopen(cancel,timeout=4) as r:self.assertEqual(json.load(r)["status"],"cancelled")
        audio=urllib.request.Request(prefix+"/api/v1/reader/books/bk_test/chapters/0/chunks/0/audio",headers={
            "Range":"bytes=2-4","Authorization":"Bearer should-not-forward","Cookie":"secret=private",
            "Proxy-Authorization":"Basic ignored","X-Forwarded-For":"fake","Sec-Fetch-Site":"same-origin"})
        with net.direct_urlopen(audio,timeout=4) as r:
            self.assertEqual(r.status,206);self.assertEqual(r.read(),b"234")
            self.assertEqual(r.headers["Content-Range"],"bytes 2-4/10");self.assertNotIn("Set-Cookie",r.headers)
        for k in ("Authorization","Cookie","Proxy-Authorization","X-Forwarded-For"):
            self.assertNotIn(k,self.header_records[-1])
        self.assertEqual(self.header_records[-1]["Host"],f"reader.test.invalid:{self.direct_port}")
        before=len(self.direct)
        cases=[
            (prefix+"/api/v1/reader/internal/canonical-purge",None,{},403),
            (prefix+"/api/v1/system/performance",None,{},403),
            (app+"/api/library/services/missing/direct/healthz",None,{},404),
            (prefix+"/healthz",None,{"Sec-Fetch-Site":"cross-site"},403),
            (prefix+"/api/v1/tts",b"{}",{"Origin":"http://evil.invalid","Content-Type":"application/json"},403),
            (prefix+"/api/v1/tts",b"{}",{"Content-Type":"application/json"},403),
        ]
        for url,data,headers,status in cases:
            with self.assertRaises(HTTPError) as err:net.direct_urlopen(urllib.request.Request(url,data=data,headers=headers),timeout=4)
            self.assertEqual(err.exception.code,status,url);err.exception.close()
        self.assertEqual(len(self.direct),before)
        for suffix in ("/api/v1/reader/shelf/redirect","/api/v1/reader/shelf/html"):
            with self.assertRaises(HTTPError) as err:net.direct_urlopen(prefix+suffix,timeout=4)
            self.assertEqual(err.exception.code,502);err.exception.close()
        self.assertFalse(any(r[1]=="/redirect-target" for r in self.direct))

    def test_chromium_actual_reader_uses_same_origin_saved_service(self):
        from tests.manage_cdp import chromium,connect
        from tests.test_batch_progress_layout import CDP
        browser=chromium()
        if not browser:self.skipTest("Chromium unavailable")
        app=self.start_reader()
        # Browser itself must not be able to resolve/direct-connect this
        # deliberately public-looking .invalid host; server fixture DNS can.
        profile=self.root/"chrome"
        proc=subprocess.Popen([browser,"--headless=new","--disable-gpu","--disable-background-networking",
           "--disable-extensions","--no-first-run","--no-default-browser-check","--no-proxy-server","--mute-audio",
           "--host-resolver-rules=MAP reader.test.invalid ~NOTFOUND,MAP different.test.invalid ~NOTFOUND",
           "--user-data-dir="+str(profile),"--remote-debugging-port=0","about:blank"],
           stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,env=net.direct_child_env())
        try:
            end=time.monotonic()+12
            while not (profile/"DevToolsActivePort").exists() and time.monotonic()<end:time.sleep(.05)
            port=(profile/"DevToolsActivePort").read_text().splitlines()[0]
            with net.direct_urlopen("http://127.0.0.1:"+port+"/json/list",timeout=3) as res:
                tab=next(t for t in json.load(res) if t["type"]=="page")
            real_spawn=subprocess.Popen
            def cdp_spawn(*a,**kw):
                kw.setdefault("env",net.direct_child_env());return real_spawn(*a,**kw)
            with patch("tests.manage_cdp.subprocess.Popen",side_effect=cdp_spawn),connect(tab["webSocketDebuggerUrl"],proxy=None) as ws:
                c=CDP(ws);c.call("Runtime.enable");c.call("Page.enable")
                c.call("Page.navigate",url=app+"/reader")
                c.until("document.querySelector('#svcStatus')?.textContent.includes('已连接')")
                self.assertTrue(any(r[1]=="/healthz" for r in self.direct))
                urls=c.js("performance.getEntriesByType('resource').map(e=>e.name)")
                self.assertTrue(any("/api/library/services/svc_fixture/direct/healthz" in u for u in urls),urls)
                self.assertFalse(any(u.startswith(self.base) for u in urls),urls)
                # An explicit address selection saves it first. The newly
                # assigned ID is used by the same-origin route, never the
                # browser's remote network stack.
                other=f"http://different.test.invalid:{self.direct_port}"
                c.js("document.querySelector('#svcUrl').value="+json.dumps(other))
                c.js("document.querySelector('#svcCheck').click()")
                c.until("document.querySelector('#svcStatus')?.textContent.includes('已连接') && document.querySelector('#svcStatus')?.textContent.includes('different.test.invalid')")
                fresh=c.js("performance.getEntriesByType('resource').map(e=>e.name)")
                self.assertTrue(any("/api/library/services/touch" in u for u in fresh),fresh)
                self.assertTrue(any("/direct/healthz" in u and "/svc_fixture/" not in u for u in fresh),fresh)
                self.assertFalse(any(u.startswith(other) for u in fresh),fresh)
                self.assertFalse(c.errors,c.errors)
        finally:
            proc.terminate();proc.wait(10)

    def test_merged_admin_gateway_direct_remote_is_not_local_worker(self):
        from ebook_crawler.config import Settings
        from ebook_crawler.service import LibraryService
        from ebook_crawler.server import AdminServer,AdminHandler
        project=Path(__file__).resolve().parents[1]
        service=LibraryService(Settings(data_dir=self.root/"admin",web_dir=project/"web"),start_workers=False)
        self.addCleanup(service.shutdown)
        admin=AdminServer(("127.0.0.1",0),AdminHandler,service,project/"web")
        admin.lan_pages=True
        server.write_json_file(admin.library.services_file,{"version":1,"services":[dict(id="svc_fixture",name="fixture",url=self.base,is_default=True)]},backup=False)
        t=threading.Thread(target=admin.serve_forever,daemon=True);t.start()
        def stop():admin.shutdown();admin.server_close();t.join(5)
        self.addCleanup(stop)
        app=f"http://127.0.0.1:{admin.server_port}"
        route=app+"/api/library/services/svc_fixture/direct"
        self.assertIsNone(admin.local_speech.proxy_target())
        with net.direct_urlopen(route+"/healthz",timeout=4) as r:self.assertEqual(json.load(r)["status"],"ok")
        request=urllib.request.Request(route+"/api/v1/tts/prefetch",data=b"{}",headers={"Origin":app,"Content-Type":"application/json"},method="POST")
        with net.direct_urlopen(request,timeout=4) as r:self.assertEqual(r.status,200)
        self.assertIsNone(admin.local_speech.proxy_target())
        self.assertTrue(any(row[1]=="/api/v1/tts/prefetch" for row in self.direct))
