#!/usr/bin/env python3
"""Tiny one-shot local OAuth callback server for reconnecting NoMercyClips to PeakCut.
Auto-exits immediately after saving YT_ACCOUNTS_JSON to GitHub Secrets (0% idle RAM).
"""
import html
import http.server
import json
import secrets
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
APPS = json.loads((ROOT / "data" / "apps.json").read_text(encoding="utf-8"))["google"]
CLIENT_ID = APPS["id"]
CLIENT_SECRET = APPS["secret"]
PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 8765
REPO = "hashimwani849-sys/PeakCut"
REDIRECT_URI = f"http://127.0.0.1:{PORT}/oauth/youtube/callback"
SCOPES = " ".join([
    "https://www.googleapis.com/auth/youtube.upload",
    "https://www.googleapis.com/auth/youtube.readonly",
    "https://www.googleapis.com/auth/youtube.force-ssl",
])
STATE = secrets.token_urlsafe(16)

auth_url = "https://accounts.google.com/o/oauth2/v2/auth?" + urllib.parse.urlencode({
    "client_id": CLIENT_ID,
    "redirect_uri": REDIRECT_URI,
    "response_type": "code",
    "scope": SCOPES,
    "access_type": "offline",
    "prompt": "consent",
    "state": STATE,
})


class Handler(http.server.BaseHTTPRequestHandler):
    done = False

    def log_message(self, fmt, *args):
        pass

    def _html(self, status, title, body):
        payload = f"<!doctype html><html><body style='font-family:sans-serif;max-width:520px;margin:40px auto;padding:20px'><h2>{html.escape(title)}</h2><p>{body}</p></body></html>".encode()
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path in ("/", "/start"):
            self.send_response(302)
            self.send_header("Location", auth_url)
            self.end_headers()
            return
        if parsed.path != "/oauth/youtube/callback":
            self._html(200, "PeakCut NoMercyClips Connect", f'<a href="{html.escape(auth_url)}">Click here to sign in with Google</a>')
            return
        qs = urllib.parse.parse_qs(parsed.query)
        if "error" in qs:
            self._html(400, "Sign-in cancelled", html.escape(qs["error"][0]))
            return
        code = (qs.get("code") or [""])[0]
        state = (qs.get("state") or [""])[0]
        if not code or state != STATE:
            self._html(400, "Invalid or expired state", "Ask the assistant for a fresh sign-in link.")
            return
        try:
            tok_req = urllib.request.Request(
                "https://oauth2.googleapis.com/token",
                data=urllib.parse.urlencode({
                    "code": code,
                    "client_id": CLIENT_ID,
                    "client_secret": CLIENT_SECRET,
                    "redirect_uri": REDIRECT_URI,
                    "grant_type": "authorization_code",
                }).encode(),
                method="POST",
            )
            tok = json.loads(urllib.request.urlopen(tok_req, timeout=30).read().decode())
            access_token = tok["access_token"]
            refresh_token = tok.get("refresh_token", "")
            if not refresh_token:
                raise RuntimeError("No refresh_token returned — remove app access in myaccount.google.com/permissions and retry.")
            ch_req = urllib.request.Request(
                "https://www.googleapis.com/youtube/v3/channels?part=snippet&mine=true",
                headers={"Authorization": f"Bearer {access_token}"},
            )
            ch = json.loads(urllib.request.urlopen(ch_req, timeout=30).read().decode())
            item = ch["items"][0]
            acc = [{
                "id": f"yt_{item['id']}",
                "platform": "youtube",
                "name": item["snippet"]["title"],
                "added": time.time(),
                "refresh_token": refresh_token,
                "access_token": access_token,
                "expires": time.time() + tok.get("expires_in", 3600) - 60,
            }]
            payload = json.dumps(acc)
            subprocess.run(["gh", "secret", "set", "YT_ACCOUNTS_JSON", "-R", REPO, "-b", payload], check=True)
            acc_file = ROOT / "data" / "users" / "u_local" / "accounts" / "accounts.json"
            acc_file.parent.mkdir(parents=True, exist_ok=True)
            acc_file.write_text(payload, encoding="utf-8")
            self._html(200, "Connected NoMercyClips!", f"Channel <b>{html.escape(item['snippet']['title'])}</b> ({html.escape(item['id'])}) updated in PeakCut cloud. You can close this tab.")
            print(f"[OAUTH-DONE] Connected {item['snippet']['title']} ({item['id']})", flush=True)
            Handler.done = True
        except Exception as e:
            self._html(500, "Error connecting channel", html.escape(str(e)))
            print(f"[OAUTH-ERR] {e}", flush=True)


if __name__ == "__main__":
    srv = http.server.HTTPServer(("127.0.0.1", PORT), Handler)
    print(f"OPEN_URL=http://127.0.0.1:{PORT}/start", flush=True)
    srv.timeout = 1.0
    deadline = time.time() + 900
    while not Handler.done and time.time() < deadline:
        srv.handle_request()
