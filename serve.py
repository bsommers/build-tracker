"""Serve the tracker. Usage: serve.py [--host 0.0.0.0] [--port 8791] [--dir DIR] [--tokens-dir DIR]
index.html is served from this script's dir; status.json is read from --dir (default: here).
GET /tokens.json aggregates --tokens-dir/*.json (default: DIR/tokens) with list-price costs."""
import argparse, functools, http.server, json, pathlib, shutil, sys
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import track  # noqa: E402  (pricing + token aggregation)


class Handler(http.server.SimpleHTTPRequestHandler):
    tokens_dir = None
    status_file = None

    def do_GET(self):
        if self.path.split("?")[0] != "/tokens.json":
            return super().do_GET()
        try:
            st = json.loads(self.status_file.read_text())
            models = {t["id"]: t.get("model", "") for t in st.get("tasks", [])}
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            models = {}
        body = json.dumps(track.collect_tokens(self.tokens_dir, models)).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def make_handler(d, tokens_dir):
    H = type("H", (Handler,), {"tokens_dir": pathlib.Path(tokens_dir), "status_file": d / "status.json"})
    return functools.partial(H, directory=str(d))


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--host", default="0.0.0.0"); p.add_argument("--port", type=int, default=8791)
    p.add_argument("--dir", default=str(pathlib.Path(__file__).parent))
    p.add_argument("--tokens-dir")
    a = p.parse_args()
    d = pathlib.Path(a.dir).resolve()
    if d != pathlib.Path(__file__).parent.resolve():
        shutil.copy(pathlib.Path(__file__).with_name("index.html"), d / "index.html")
    H = make_handler(d, a.tokens_dir or d / "tokens")
    http.server.ThreadingHTTPServer((a.host, a.port), H).serve_forever()
