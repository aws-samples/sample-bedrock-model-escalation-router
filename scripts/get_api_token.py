"""Get an access token for the router's standard model endpoint (E16) by signing in in the browser.

    python scripts/get_api_token.py --pool-id <user pool id> --client-id <API client id> [--region us-west-2]

The token is the API key for any OpenAI-compatible client (base URL and model from
scripts/deploy_gateway.sh). It is valid for 60 minutes; run this again for a new one (the browser
usually stays signed in, so it is one click).

How it works: authorization code flow with PKCE against the user pool's own sign-in page (the same
users as the hosted UI). A one-shot listener on 127.0.0.1 receives the browser's redirect, checks
the state value, and exchanges the code for tokens. No AWS credentials and no password pass
through this script; nothing is written to disk. Only the access token is printed (stdout).
"""

import argparse
import base64
import hashlib
import http.server
import json
import secrets
import sys
import threading
import urllib.parse
import urllib.request
import webbrowser


def discovery(region: str, pool_id: str) -> dict:
    url = f"https://cognito-idp.{region}.amazonaws.com/{pool_id}/.well-known/openid-configuration"
    with urllib.request.urlopen(url, timeout=10) as r:
        return json.load(r)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--pool-id", required=True)
    ap.add_argument("--client-id", required=True)
    ap.add_argument("--region", default=None, help="default: taken from the pool id")
    ap.add_argument("--port", type=int, default=8976, help="callback port registered on the API client")
    ap.add_argument("--timeout", type=int, default=300, help="seconds to wait for sign-in")
    a = ap.parse_args()
    region = a.region or a.pool_id.split("_", 1)[0]

    oidc = discovery(region, a.pool_id)
    redirect = f"http://localhost:{a.port}/callback"
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    state = secrets.token_urlsafe(24)
    result = {}

    class Callback(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            parsed = urllib.parse.urlparse(self.path)
            q = urllib.parse.parse_qs(parsed.query)
            if parsed.path != "/callback":
                self.send_response(404); self.end_headers(); return
            if q.get("state", [""])[0] != state:
                result["error"] = "state mismatch (ignored a redirect that this sign-in did not start)"
            elif "error" in q:
                result["error"] = q["error"][0]
            else:
                result["code"] = q.get("code", [""])[0]
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write(b"Signed in. You can close this tab and return to the terminal." if "code" in result
                             else b"Sign-in failed. Return to the terminal.")

        def log_message(self, *args):   # keep the code out of the terminal
            pass

    server = http.server.HTTPServer(("127.0.0.1", a.port), Callback)   # loopback only
    server.timeout = a.timeout
    url = oidc["authorization_endpoint"] + "?" + urllib.parse.urlencode({
        "response_type": "code", "client_id": a.client_id, "redirect_uri": redirect, "scope": "openid",
        "state": state, "code_challenge": challenge, "code_challenge_method": "S256"})
    print("Opening the sign-in page in your browser. If it does not open, visit:\n  " + url, file=sys.stderr)
    threading.Thread(target=webbrowser.open, args=(url,), daemon=True).start()
    server.handle_request()
    server.server_close()
    if "code" not in result:
        sys.exit(f"Sign-in did not complete: {result.get('error', 'timed out')}")

    body = urllib.parse.urlencode({"grant_type": "authorization_code", "client_id": a.client_id,
                                   "code": result["code"], "redirect_uri": redirect,
                                   "code_verifier": verifier}).encode()
    req = urllib.request.Request(oidc["token_endpoint"], data=body, method="POST",
                                 headers={"Content-Type": "application/x-www-form-urlencoded"})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            tokens = json.load(r)
    except urllib.error.HTTPError as e:
        sys.exit(f"Token exchange failed: HTTP {e.code}")
    print(f"Access token valid for {tokens.get('expires_in', 3600) // 60} minutes.", file=sys.stderr)
    print(tokens["access_token"])


if __name__ == "__main__":
    main()
