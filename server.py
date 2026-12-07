import argparse
import json
import sqlite3
import sys
from contextlib import closing
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

BASE_DIR = Path(__file__).resolve().parent
APP_FILE = BASE_DIR / "app.html"
DB_DIR = BASE_DIR / "data"
DB_PATH = DB_DIR / "petage.db"
ANIMALS = {"cat", "dog", "hamster", "parrot", "tortoise"}
MAX_BODY = 16 * 1024


def db():
    conn = sqlite3.connect(DB_PATH, timeout=5)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


def init_db():
    DB_DIR.mkdir(parents=True, exist_ok=True)
    with closing(db()) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS posts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                author TEXT NOT NULL CHECK (length(author) BETWEEN 1 AND 24),
                body TEXT NOT NULL DEFAULT '' CHECK (length(body) <= 280),
                animal TEXT CHECK (animal IS NULL OR animal IN ('cat','dog','hamster','parrot','tortoise')),
                pet_name TEXT CHECK (pet_name IS NULL OR length(pet_name) <= 20),
                pet_human INTEGER CHECK (pet_human IS NULL OR (pet_human BETWEEN 0 AND 300)),
                status TEXT CHECK (status IS NULL OR length(status) <= 120),
                created_at TEXT NOT NULL
            )
            """
        )
        conn.commit()


def clean_text(value, limit):
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError("Поле должно быть строкой.")
    value = value.strip()
    if len(value) > limit:
        raise ValueError("Поле слишком длинное.")
    return value


def parse_post(data):
    if not isinstance(data, dict):
        raise ValueError("Ожидается объект.")

    author = clean_text(data.get("author"), 24) or "Аноним"
    body = clean_text(data.get("body"), 280)

    animal = data.get("animal")
    if animal in ("", None):
        animal = None
    elif not isinstance(animal, str) or animal not in ANIMALS:
        raise ValueError("Неизвестный вид.")

    pet_name = clean_text(data.get("pet_name"), 20) or None
    status = clean_text(data.get("status"), 120) or None

    human = data.get("pet_human")
    if human in ("", None):
        human = None
    else:
        try:
            human = int(human)
        except (TypeError, ValueError):
            raise ValueError("Возраст должен быть числом.")
        if human < 0 or human > 300:
            raise ValueError("Возраст вне диапазона.")

    if not body and not pet_name:
        raise ValueError("Нужен текст или паспорт.")
    if pet_name and not animal:
        raise ValueError("Для паспорта нужен вид.")

    return {
        "author": author,
        "body": body,
        "animal": animal,
        "pet_name": pet_name,
        "pet_human": human,
        "status": status,
    }


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "PetAge/1.0"

    def end_headers(self):
        self.send_header("Cache-Control", "no-store")
        super().end_headers()

    def send_json(self, data, status=200):
        payload = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def send_app(self):
        try:
            payload = APP_FILE.read_bytes()
        except OSError:
            self.send_json({"error": "app.html not found"}, 500)
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def same_origin(self):
        origin = self.headers.get("Origin")
        if not origin:
            return True
        host = self.headers.get("Host", "")
        return origin == "http://" + host

    def do_GET(self):
        path = urlparse(self.path).path
        if path == "/api/health":
            self.send_json({"ok": True})
        elif path == "/api/posts":
            self.get_posts()
        elif path in ("/", "/index.html", "/app.html"):
            self.send_app()
        else:
            self.send_json({"error": "not found"}, 404)

    def get_posts(self):
        query = parse_qs(urlparse(self.path).query)
        try:
            limit = int(query.get("limit", ["50"])[0])
        except ValueError:
            limit = 50
        limit = max(1, min(limit, 100))

        with closing(db()) as conn:
            rows = conn.execute(
                "SELECT id, author, body, animal, pet_name, pet_human, status, created_at "
                "FROM posts ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        self.send_json([dict(row) for row in rows])

    def do_POST(self):
        if urlparse(self.path).path != "/api/posts":
            self.send_json({"error": "not found"}, 404)
            return
        if not self.same_origin():
            self.send_json({"error": "cross-origin request blocked"}, 403)
            return

        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0
        if length <= 0 or length > MAX_BODY:
            self.send_json({"error": "bad body size"}, 400)
            return

        try:
            data = json.loads(self.rfile.read(length).decode("utf-8"))
            post = parse_post(data)
        except (UnicodeDecodeError, json.JSONDecodeError):
            self.send_json({"error": "invalid json"}, 400)
            return
        except ValueError as exc:
            self.send_json({"error": str(exc)}, 400)
            return

        created_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        try:
            with closing(db()) as conn:
                cur = conn.execute(
                    "INSERT INTO posts (author, body, animal, pet_name, pet_human, status, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        post["author"],
                        post["body"],
                        post["animal"],
                        post["pet_name"],
                        post["pet_human"],
                        post["status"],
                        created_at,
                    ),
                )
                conn.commit()
                row = conn.execute(
                    "SELECT id, author, body, animal, pet_name, pet_human, status, created_at "
                    "FROM posts WHERE id = ?",
                    (cur.lastrowid,),
                ).fetchone()
        except sqlite3.IntegrityError:
            self.send_json({"error": "post rejected"}, 400)
            return

        self.send_json([dict(row)], 201)


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def main():
    parser = argparse.ArgumentParser(description="PetAge local server")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()

    init_db()
    try:
        httpd = Server((args.host, args.port), Handler)
    except OSError as exc:
        print(f"Port {args.port} is busy: {exc}", file=sys.stderr)
        return 1

    print("PetAge server")
    print(f"DB: {DB_PATH}")
    if args.host == "0.0.0.0":
        print(f"Open: http://localhost:{args.port} (LAN: http://<your-ip>:{args.port})")
    else:
        print(f"Open: http://{args.host}:{args.port}")

    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped")
    finally:
        httpd.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
