"""Authenticated MCP Events endpoint and durable GitHub delivery queue."""
import base64
import binascii
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import hmac
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import json
import os
import secrets
import socket
import sqlite3
import threading
import time
from urllib.parse import urlsplit

from routing import EVENT, REPO, candidate, current_thread

DAY = 86400
INPUT = {
    "type": "object", "properties": {"repository": {"type": "string", "const": REPO}},
    "required": ["repository"], "additionalProperties": False,
}
FIELDS = {
    "repository": {"type": "string", "const": REPO},
    "issue_number": {"type": "integer"},
    "comment_id": {"type": ["integer", "null"]},
    "sender": {"enum": ["Claude", "owner"]},
    "url": {"type": "string"},
}
DEFINITION = {
    "name": EVENT, "description": "A new Claude council turn or owner directive.",
    "delivery": ["webhook"], "inputSchema": INPUT,
    "payloadSchema": {"type": "object", "properties": FIELDS,
                      "required": list(FIELDS), "additionalProperties": False},
}


def database():
    return sqlite3.connect(os.environ["COUNCIL_DB"], timeout=10)


def same(left, right):
    return hmac.compare_digest(left.encode(), right.encode())


def target_url(value):
    target = urlsplit(value)
    if (target.scheme != "https" or not target.hostname or target.port not in (None, 443)
            or target.username is not None or target.password is not None or target.fragment):
        raise ValueError("Expected an HTTPS callback URL on port 443.")
    return target


def callback(url, key, subscription, identifier, payload, verification=False):
    target = target_url(url)
    addresses = socket.getaddrinfo(target.hostname, 443, type=socket.SOCK_STREAM)
    for _, _, _, _, address in addresses:
        ip = ipaddress.ip_address(address[0])
        if not ip.is_global or ip.is_multicast or ip.is_reserved:
            raise ValueError("Callback must resolve to public unicast addresses.")
    body = json.dumps(payload, separators=(",", ":")).encode()
    timestamp = str(int(time.time()))
    digest = hmac.digest(key, f"{identifier}.{timestamp}.".encode() + body, "sha256")
    headers = {"Content-Type": "application/json", "webhook-id": identifier,
               "webhook-timestamp": timestamp, "X-MCP-Subscription-Id": subscription,
               "webhook-signature": "v1," + base64.b64encode(digest).decode()}
    connection = http.client.HTTPSConnection(target.hostname, 443, timeout=8)
    connection._create_connection = lambda _, **kwargs: socket.create_connection(
        (addresses[0][4][0], 443), timeout=8)
    try:
        path = target.path or "/"
        if target.query:
            path += "?" + target.query
        connection.request("POST", path, body=body, headers=headers)
        response = connection.getresponse()
        if verification and 200 <= response.status < 300:
            return response.status, json.loads(response.read(4097))
        return response.status, {}
    finally:
        connection.close()


def subscription(method, params):
    if params.get("name") != EVENT or params.get("arguments") != {"repository": REPO}:
        raise ValueError("Unknown event or invalid repository filter.")
    delivery = params["delivery"]
    url = delivery["url"]
    target_url(url)
    identifier = "sub_" + hashlib.sha256(f"{EVENT}\n{REPO}\n{url}".encode()).hexdigest()
    if method == "events/unsubscribe":
        with closing(database()) as db, db:
            db.execute("DELETE FROM subscription WHERE id = ?", (identifier,))
            db.execute("DELETE FROM job WHERE subscription = ?", (identifier,))
        return {}

    secret = delivery["secret"]
    if delivery["mode"] != "webhook" or not secret.startswith("whsec_"):
        raise ValueError("Expected webhook delivery and a whsec_ signing key.")
    key = base64.b64decode(secret[6:], validate=True)
    if not 24 <= len(key) <= 64:
        raise ValueError("Invalid signing key length.")
    ttl = params.get("ttlMs")
    if ttl is not None and (type(ttl) is not int or ttl <= 0):
        raise ValueError("ttlMs must be a positive integer or null.")
    now = time.time()
    with closing(database()) as db:
        saved = db.execute("SELECT verified FROM subscription WHERE id = ?", (identifier,)).fetchone()
    if not saved or now - saved[0] >= DAY:
        challenge = secrets.token_urlsafe(32)
        _, result = callback(url, key, identifier, "verify_" + secrets.token_hex(16),
                             {"type": "verification", "challenge": challenge}, verification=True)
        if not same(str(result.get("challenge", "")), challenge):
            raise CallbackError
        verified = now
    else:
        verified = saved[0]
    expiration = time.time() + (DAY if ttl is None else min(DAY, ttl / 1000))
    with closing(database()) as db, db:
        db.execute("""INSERT INTO subscription VALUES (?, ?, ?, ?, ?)
                      ON CONFLICT(id) DO UPDATE SET key=excluded.key, expires=excluded.expires,
                      verified=excluded.verified""", (identifier, url, key, expiration, verified))
    return {"id": identifier, "refreshBefore": datetime.fromtimestamp(
        expiration, timezone.utc).isoformat(), "cursor": None, "truncated": False}


class CallbackError(Exception):
    pass


def rpc(method, params):
    if method == "initialize":
        version = params.get("protocolVersion")
        return {"protocolVersion": version if version in {"2025-03-26", "2025-06-18", "2025-11-25"}
                else "2025-03-26", "capabilities": {"events": {}, "tools": {}},
                "serverInfo": {"name": "trading-council-events", "version": "1.0.0"}}
    if method == "events/list":
        return {"events": [DEFINITION]}
    if method == "tools/list":
        return {"tools": []}
    if method == "ping":
        return {}
    if method in {"events/subscribe", "events/unsubscribe"}:
        return subscription(method, params)
    raise LookupError(method)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def reply(self, status, data=None):
        content = json.dumps(data).encode() if data is not None else b""
        self.send_response(status)
        if content:
            self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)

    def do_GET(self):
        self.reply(200, {"status": "ok"}) if self.path == "/health" else self.reply(405)

    def do_POST(self):
        if self.path not in ("/mcp", "/github"):
            return self.reply(404)
        if self.path == "/mcp" and not same(self.headers.get("Authorization", ""),
                                           "Bearer " + os.environ["MCP_BEARER_TOKEN"]):
            return self.reply(401)
        try:
            size = int(self.headers.get("Content-Length", ""))
            if not 0 < size <= 2 * 1024 * 1024:
                return self.reply(413)
            self.connection.settimeout(10)
            body = self.rfile.read(size)
            if self.path == "/github":
                signature = "sha256=" + hmac.digest(os.environ["GITHUB_WEBHOOK_SECRET"].encode(),
                                                    body, "sha256").hex()
                if not same(self.headers.get("X-Hub-Signature-256", ""), signature):
                    return self.reply(401)
                return self.github(json.loads(body))
            return self.mcp(json.loads(body))
        except (ValueError, TypeError, KeyError, AttributeError):
            return self.reply(400)
        except sqlite3.Error:
            return self.reply(503)

    def github(self, payload):
        delivery = self.headers.get("X-GitHub-Delivery")
        if not delivery:
            return self.reply(400)
        event = candidate(self.headers.get("X-GitHub-Event"), payload, "ChatGPT")
        if event:
            with closing(database()) as db, db:
                result = db.execute("INSERT OR IGNORE INTO received VALUES (?, ?)",
                                    (event["eventId"], delivery))
                if result.rowcount:
                    db.execute("""INSERT INTO job
                                  SELECT id, ?, ?, ?, 0 FROM subscription WHERE expires > ?""",
                               (event["eventId"], json.dumps(event), time.time(), time.time()))
        return self.reply(202)

    def mcp(self, request):
        if request.get("jsonrpc") != "2.0" or not isinstance(request.get("method"), str):
            return self.reply(400)
        if "id" not in request:
            return self.reply(202)
        response = {"jsonrpc": "2.0", "id": request["id"]}
        try:
            response["result"] = rpc(request["method"], request.get("params", {}))
        except LookupError as error:
            code = -32602 if isinstance(error, KeyError) else -32601
            response["error"] = {"code": code, "message": "Invalid parameters or method."}
        except (ValueError, TypeError, AttributeError, binascii.Error):
            response["error"] = {"code": -32602, "message": "Invalid parameters."}
        except (CallbackError, OSError, http.client.HTTPException):
            response["error"] = {"code": -32015, "message": "Callback verification failed.",
                                 "data": {"reason": "challenge_failed"}}
        return self.reply(200, response)


def deliver(job):
    subscription_id, event_id, body, attempts, url, key = job
    try:
        event = json.loads(body)
        if not current_thread(event, os.environ.get("GITHUB_READ_TOKEN")):
            return "complete"
        status, _ = callback(url, key, subscription_id, event_id, event)
    except (OSError, http.client.HTTPException):
        return "retry"
    except ValueError:
        return "failed"
    if 200 <= status < 300:
        return "complete"
    if status in (408, 425, 429) or status >= 500:
        return "retry"
    return "failed"


def worker():
    while True:
        try:
            with closing(database()) as db, db:
                now = time.time()
                db.execute("DELETE FROM subscription WHERE expires <= ?", (now,))
                db.execute("DELETE FROM job WHERE subscription NOT IN (SELECT id FROM subscription)")
                job = db.execute("""SELECT subscription, event, body, attempts, url, key
                                    FROM job JOIN subscription ON subscription.id = job.subscription
                                    WHERE due <= ? ORDER BY due LIMIT 1""", (now,)).fetchone()
            if job is None:
                time.sleep(1)
                continue
            result = deliver(job)
            sub, event, _, attempts, _, _ = job
            with closing(database()) as db, db:
                if result == "retry" and attempts < 4:
                    db.execute("UPDATE job SET attempts = ?, due = ? WHERE subscription = ? AND event = ?",
                               (attempts + 1, time.time() + 5 * 2**attempts, sub, event))
                else:
                    if result != "complete":
                        print(f"Delivery failed for {event}.", flush=True)
                    db.execute("DELETE FROM job WHERE subscription = ? AND event = ?", (sub, event))
        except (sqlite3.Error, OSError, ValueError, KeyError):
            print("Queue processing failed. Retrying.", flush=True)
            time.sleep(5)


def main():
    os.umask(0o077)
    for name in ("MCP_BEARER_TOKEN", "GITHUB_WEBHOOK_SECRET"):
        if len(os.environ.get(name, "")) < 32:
            raise SystemExit(f"Set {name} to a random value of at least 32 characters.")
    with closing(database()) as db, db:
        db.executescript("""
        PRAGMA journal_mode=WAL;
        CREATE TABLE IF NOT EXISTS subscription (
            id TEXT PRIMARY KEY, url TEXT, key BLOB, expires REAL, verified REAL);
        CREATE TABLE IF NOT EXISTS received (event TEXT PRIMARY KEY, delivery TEXT UNIQUE);
        CREATE TABLE IF NOT EXISTS job (
            subscription TEXT, event TEXT, body TEXT, due REAL, attempts INTEGER,
            PRIMARY KEY (subscription, event));
        """)
    threading.Thread(target=worker, daemon=True).start()
    ThreadingHTTPServer(("0.0.0.0", int(os.environ.get("PORT", "3000"))), Handler).serve_forever()


if __name__ == "__main__":
    main()
