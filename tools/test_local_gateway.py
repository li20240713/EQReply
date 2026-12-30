import unittest,threading,json
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
from unittest.mock import patch
from core import runtime,fast,llm

class LocalGateway(unittest.TestCase):
    def test_real_sdk(self):
        calls=[]
        body='{"high":"等你带我","medium":"打工","low":"没"}'
        class Handler(BaseHTTPRequestHandler):
            def log_message(self,*args):pass
            def do_POST(self):
                req=json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                calls.append((self.path,req['stream']))
                if len(calls)==1:
                    self.send_response(503)
                    self.send_header('Content-Type','application/json')
                    self.end_headers()
                    self.wfile.write(b'{"error":{"message":"busy"}}')
                    return
                self.send_response(200)
                self.send_header('Content-Type','text/event-stream')
                self.end_headers()
                for part in [body[:18],body[18:]]:
                    obj=dict(id="mock",object="chat.completion.chunk",created=1,model="mock",choices=[dict(index=0,delta=dict(content=part))])
                    self.wfile.write(('data: '+json.dumps(obj)+'\n\n').encode())
                self.wfile.write(b'data: [DONE]\n\n')
        server=ThreadingHTTPServer(('127.0.0.1',0),Handler)
        threading.Thread(target=server.serve_forever,daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.addCleanup(llm._fast_client.cache_clear)
        previews=[]
        with patch.object(runtime,'pool',runtime.Scheduler()), patch.object(fast.draft,'_api_key',return_value='mock'),patch.dict('os.environ',{'NO_PROXY':'127.0.0.1'}):
            result=fast.generate([('her','老同学，在哪发财呢',None,1)],'',provider='custom_openai',base_url=f'http://127.0.0.1:{server.server_port}/v1',model='mock',keep=20,note='',target=None,memory=None,timeout=30,on_preview=previews.append)
        self.assertEqual(calls,[('/v1/chat/completions',True)]*2)
        self.assertEqual(len(previews),1)
        self.assertEqual(result['local'],[])

