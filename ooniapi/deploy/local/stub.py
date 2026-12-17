# Stand-in for an API service in the local test stack (docker-compose.local.yml).
#
# Answers every request on :80 with "<service> <tag> <container>". Query
# parameters let tests shape the response:
#   cc=<value>    send it as Cache-Control
#   sleep=<s>     wait before answering
#   size=<bytes>  pad the body
# It refuses to start when its tag equals STUB_FAIL_TAG, to simulate a broken
# release.
import http.server, itertools, os, socket, sys, time, urllib.parse

NAME = os.environ.get("STUB_NAME", "?")
TAG = os.environ.get("STUB_TAG", "?")
if TAG == os.environ.get("STUB_FAIL_TAG"):
    sys.exit(f"{NAME}: tag {TAG} is marked broken (STUB_FAIL_TAG)")
time.sleep(3)  # services take a few seconds to start
counter = itertools.count(1)


class Handler(http.server.BaseHTTPRequestHandler):
    def answer(self):
        q = dict(urllib.parse.parse_qsl(urllib.parse.urlparse(self.path).query))
        time.sleep(float(q.get("sleep", 0)))
        body = (
            f"{NAME} {TAG} {socket.gethostname()} n={next(counter)}"
            f" xff={self.headers.get('X-Forwarded-For')}\n" + "x" * int(q.get("size", 0))
        ).encode()
        self.send_response(200)
        if "cc" in q:
            self.send_header("Cache-Control", q["cc"])
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    do_GET = do_POST = do_PUT = do_DELETE = do_HEAD = do_OPTIONS = answer

    def log_message(self, *args):
        pass


http.server.ThreadingHTTPServer(("0.0.0.0", 80), Handler).serve_forever()
