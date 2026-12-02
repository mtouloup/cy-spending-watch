"""Vercel serverless function: create a GitHub issue from the suggest form."""
import json, os, urllib.request, urllib.error
from http.server import BaseHTTPRequestHandler

GITHUB_TOKEN = os.environ.get("GITHUB_TOKEN", "")
REPO = "mtouloup/cy-spending-watch"


class handler(BaseHTTPRequestHandler):
    def do_OPTIONS(self):
        self._send(200, {})

    def do_POST(self):
        if not GITHUB_TOKEN:
            self._send(500, {"error": "not configured"})
            return
        length = int(self.headers.get("Content-Length", 0))
        try:
            data = json.loads(self.rfile.read(length))
        except Exception:
            self._send(400, {"error": "bad request"})
            return
        title = str(data.get("title", "")).strip()[:200] or "Αίτημα χωρίς τίτλο"
        body = str(data.get("body", "")).strip()[:5000] or "(χωρίς περιγραφή)"
        payload = json.dumps({
            "title": title,
            "body": body + "\n\n---\n*Υποβλήθηκε μέσω cy-spending-watch*",
            "labels": ["feature-request"],
        }).encode()
        req = urllib.request.Request(
            f"https://api.github.com/repos/{REPO}/issues",
            data=payload,
            headers={
                "Authorization": f"Bearer {GITHUB_TOKEN}",
                "Accept": "application/vnd.github+json",
                "Content-Type": "application/json",
                "X-GitHub-Api-Version": "2022-11-28",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req) as r:
                result = json.loads(r.read())
            self._send(200, {"url": result["html_url"]})
        except urllib.error.HTTPError as e:
            self._send(500, {"error": f"GitHub error {e.code}"})

    def _send(self, code, data):
        body = json.dumps(data).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_):
        pass
