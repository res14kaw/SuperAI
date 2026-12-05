"""SQLite storage for chats, personal settings, and thread document indexes."""

import json
import re
import sqlite3
from collections.abc import Callable
from contextlib import contextmanager
from pathlib import Path
from threading import RLock

DEFAULT_SETTINGS = {
    "model": "qwen2.5-coder:7b",
    "system_prompt": "You are SuperAI, a helpful local AI assistant. Be accurate and clear.",
    "temperature": 0.7,
    "num_ctx": 8192,
    "mode": "safe",
    "routing_mode": "auto",
}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS projects (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL COLLATE NOCASE UNIQUE,
    pinned INTEGER NOT NULL DEFAULT 0 CHECK (pinned IN (0,1)),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);
CREATE TABLE IF NOT EXISTS threads (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    project_id INTEGER REFERENCES projects(id) ON DELETE SET NULL,
    quarantined INTEGER NOT NULL DEFAULT 0,
    private_locked INTEGER NOT NULL DEFAULT 0 CHECK (private_locked IN (0,1)),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    thread_id INTEGER NOT NULL REFERENCES threads(id) ON DELETE CASCADE,
    role TEXT NOT NULL CHECK (role IN ('user','assistant','system')),
    content TEXT NOT NULL,
    model TEXT NOT NULL,
    sources TEXT NOT NULL DEFAULT '[]',
    cloud_safe INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);
CREATE INDEX IF NOT EXISTS messages_by_thread ON messages(thread_id, id);
CREATE TABLE IF NOT EXISTS settings (
    name TEXT PRIMARY KEY,
    value TEXT NOT NULL
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS memory (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    content TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);
CREATE TABLE IF NOT EXISTS pins (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    content TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);
CREATE TABLE IF NOT EXISTS documents (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    thread_id INTEGER NOT NULL REFERENCES threads(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    chunk_count INTEGER NOT NULL,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);
CREATE INDEX IF NOT EXISTS documents_by_thread ON documents(thread_id, id);
CREATE TABLE IF NOT EXISTS chunks (
    id INTEGER PRIMARY KEY,
    document_id INTEGER NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    chunk_index INTEGER NOT NULL,
    content TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS chunks_by_document ON chunks(document_id, chunk_index);
CREATE VIRTUAL TABLE IF NOT EXISTS chunk_search USING fts5(
    name, content, content=chunks, content_rowid=id, tokenize='unicode61'
);
CREATE TRIGGER IF NOT EXISTS chunks_insert AFTER INSERT ON chunks BEGIN
    INSERT INTO chunk_search(rowid, name, content) VALUES (new.id, new.name, new.content);
END;
CREATE TRIGGER IF NOT EXISTS chunks_delete AFTER DELETE ON chunks BEGIN
    INSERT INTO chunk_search(chunk_search, rowid, name, content)
    VALUES ('delete', old.id, old.name, old.content);
END;
"""
_STOP_WORDS = frozenset(["a", "an", "and", "are", "can", "could", "do", "does", "for", "from", "had", "has", "have", "how", "i", "in", "is", "it", "me", "of", "on", "or", "our", "please", "should", "show", "tell", "than", "that", "the", "their", "them", "there", "these", "they", "this", "to", "up", "use", "was", "were", "what", "when", "where", "which", "who", "will", "with", "would", "you", "your"])
_WORD = re.compile(r"[^\W_]+", re.UNICODE)
_CJK = re.compile(r"[\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af]{2,}")
_UNSET = object()


def open_database(path, *, check_same_thread=True):
    conn = sqlite3.connect(path, timeout=5, check_same_thread=check_same_thread)
    try:
        conn.execute("PRAGMA busy_timeout = 5000")
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = NORMAL")
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA secure_delete = ON")
    except sqlite3.Error:
        conn.close()
        raise
    return conn


def _thread_record(row):
    return dict(row, private_locked=bool(row["private_locked"]))


class Database:
    def __init__(self, path, *, redact: Callable[[str], str] = str):
        if str(path) != ":memory:":
            path = Path(path)
            path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = RLock()
        self._redact = redact
        self._connection = open_database(path, check_same_thread=False)
        self._connection.row_factory = sqlite3.Row
        self._connection.create_function("casefold", 1, str.casefold, deterministic=True)
        with self._transaction() as conn:
            conn.executescript(_SCHEMA)
            conn.execute("BEGIN IMMEDIATE")
            columns = {row["name"] for row in conn.execute("PRAGMA table_info(threads)")}
            if "project_id" not in columns:
                conn.execute("ALTER TABLE threads ADD COLUMN project_id INTEGER REFERENCES projects(id) ON DELETE SET NULL")
            if "quarantined" not in columns:
                conn.execute("ALTER TABLE threads ADD COLUMN quarantined INTEGER NOT NULL DEFAULT 0")
            if "private_locked" not in columns:
                conn.execute("ALTER TABLE threads ADD COLUMN private_locked INTEGER NOT NULL DEFAULT 0 CHECK (private_locked IN (0,1))")
                # Earlier versions shared the quarantine flag for public and connected sources.
                conn.execute("""UPDATE threads SET private_locked=1 WHERE quarantined=1 OR EXISTS
                    (SELECT 1 FROM documents WHERE thread_id=threads.id)""")
            message_columns = {row["name"] for row in conn.execute("PRAGMA table_info(messages)")}
            if "cloud_safe" not in message_columns:
                conn.execute("ALTER TABLE messages ADD COLUMN cloud_safe INTEGER NOT NULL DEFAULT 0")
            conn.execute("CREATE INDEX IF NOT EXISTS threads_by_project ON threads(project_id)")

    @contextmanager
    def _transaction(self):
        with self._lock, self._connection:
            yield self._connection

    def close(self):
        with self._lock:
            self._connection.close()

    def list_projects(self):
        with self._transaction() as conn:
            rows = conn.execute("""
                SELECT p.*, COUNT(t.id) AS thread_count FROM projects AS p
                LEFT JOIN threads AS t ON t.project_id = p.id
                GROUP BY p.id ORDER BY p.pinned DESC, casefold(p.name), p.id
            """)
            return [dict(row, pinned=bool(row["pinned"])) for row in rows]

    def create_project(self, name, pinned=False):
        with self._transaction() as conn:
            row = conn.execute("INSERT INTO projects(name,pinned) VALUES (?,?) RETURNING *", (name, pinned)).fetchone()
            return dict(row, pinned=bool(row["pinned"]), thread_count=0)

    def update_project(self, project_id, *, name=None, pinned=None):
        with self._transaction() as conn:
            row = conn.execute("""
                UPDATE projects SET name=coalesce(?,name), pinned=coalesce(?,pinned) WHERE id=?
                RETURNING *, (SELECT count(*) FROM threads WHERE project_id=?) AS thread_count
            """, (name, pinned, project_id, project_id)).fetchone()
            return dict(row, pinned=bool(row["pinned"])) if row is not None else None

    def delete_project(self, project_id):
        with self._transaction() as conn:
            return conn.execute("DELETE FROM projects WHERE id = ?", (project_id,)).rowcount > 0

    def create_thread(self, title="New chat", project_id=None):
        title = self._redact(title)
        with self._transaction() as conn:
            row = conn.execute("INSERT INTO threads(title, project_id) VALUES (?, ?) RETURNING *", (title, project_id))
            return _thread_record(row.fetchone())

    def list_threads(self, query=""):
        with self._transaction() as conn:
            rows = conn.execute(
                """SELECT * FROM threads
                   WHERE ? = '' OR instr(casefold(title), ?) > 0 OR EXISTS (
                       SELECT 1 FROM messages WHERE thread_id = threads.id
                       AND instr(casefold(content), ?) > 0
                   ) ORDER BY updated_at DESC, id DESC""",
                (query.strip().casefold(),) * 3,
            )
            return [_thread_record(row) for row in rows]

    def get_thread(self, thread_id):
        with self._transaction() as conn:
            row = conn.execute("SELECT * FROM threads WHERE id = ?", (thread_id,)).fetchone()
            return _thread_record(row) if row is not None else None

    def update_thread(self, thread_id, title=None, *, project_id=_UNSET):
        if title is not None:
            title = self._redact(title)
        with self._transaction() as conn:
            row = conn.execute(
                """UPDATE threads SET title=coalesce(?,title),
                   project_id=CASE WHEN ? THEN ? ELSE project_id END,
                   updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now')
                   WHERE id = ? RETURNING *""",
                (title, project_id is not _UNSET, project_id if project_id is not _UNSET else None, thread_id),
            ).fetchone()
            return _thread_record(row) if row is not None else None

    def delete_thread(self, thread_id):
        with self._transaction() as conn:
            return conn.execute("DELETE FROM threads WHERE id = ?", (thread_id,)).rowcount > 0

    def quarantine_thread(self, thread_id):
        with self._transaction() as conn:
            conn.execute("UPDATE threads SET quarantined=1 WHERE id=?", (thread_id,))

    def lock_private_thread(self, thread_id):
        with self._transaction() as conn:
            return conn.execute(
                "UPDATE threads SET private_locked=1 WHERE id=? AND private_locked=0", (thread_id,),
            ).rowcount == 1

    def list_messages(self, thread_id):
        with self._transaction() as conn:
            rows = conn.execute("SELECT * FROM messages WHERE thread_id = ? ORDER BY id", (thread_id,))
            return [dict(row, sources=json.loads(row["sources"])) for row in rows]

    def add_message(self, thread_id, role, content, model="", sources=None, *, cloud_user_id=None):
        content = self._redact(content)
        sources = [{key: self._redact(value) if isinstance(value, str) else value for key, value in source.items()}
                   for source in (sources or [])]
        with self._transaction() as conn:
            row = conn.execute(
                """INSERT INTO messages(thread_id,role,content,model,sources,cloud_safe)
                   VALUES (?,?,?,?,?,?) RETURNING *""",
                (thread_id, role, content, self._redact(model), json.dumps(sources, ensure_ascii=False), bool(cloud_user_id)),
            ).fetchone()
            conn.execute("UPDATE threads SET updated_at = ? WHERE id = ?", (row["created_at"], thread_id))
            if cloud_user_id:
                conn.execute("UPDATE messages SET cloud_safe=1 WHERE id=? AND thread_id=? AND role='user'",
                             (cloud_user_id, thread_id))
            return dict(row, sources=sources)

    def scrub_sensitive(self):
        with self._transaction() as conn:
            for row in conn.execute("SELECT id,content,sources FROM messages"):
                content = self._redact(row["content"])
                sources = json.loads(row["sources"])
                updated = [{key: self._redact(value) if isinstance(value, str) else value for key, value in source.items()}
                           for source in sources]
                if content != row["content"] or updated != sources:
                    conn.execute("UPDATE messages SET content=?,sources=?,cloud_safe=0 WHERE id=?",
                                 (content, json.dumps(updated, ensure_ascii=False), row["id"]))
            for row in conn.execute("SELECT id,title FROM threads"):
                title = self._redact(row["title"])
                if title != row["title"]:
                    conn.execute("UPDATE threads SET title=? WHERE id=?", (title, row["id"]))
            for row in conn.execute("SELECT id,content FROM memory"):
                content = self._redact(row["content"])
                if content != row["content"]:
                    conn.execute("UPDATE memory SET content=? WHERE id=?", (content, row["id"]))
            for row in conn.execute("SELECT id,title,content FROM pins"):
                title, content = self._redact(row["title"]), self._redact(row["content"])
                if (title, content) != (row["title"], row["content"]):
                    conn.execute("UPDATE pins SET title=?,content=? WHERE id=?", (title, content, row["id"]))

    def get_settings(self):
        with self._transaction() as conn:
            return self._read_settings(conn)

    @staticmethod
    def _read_settings(conn):
        return DEFAULT_SETTINGS | {
            row["name"]: json.loads(row["value"]) for row in conn.execute("SELECT * FROM settings")
        }

    def update_settings(self, values):
        with self._transaction() as conn:
            conn.executemany(
                """INSERT INTO settings(name,value) VALUES (?,?)
                   ON CONFLICT(name) DO UPDATE SET value=excluded.value""",
                [(name, json.dumps(self._redact(value) if isinstance(value, str) else value, ensure_ascii=False))
                 for name, value in values.items()],
            )
            return self._read_settings(conn)

    def list_memory(self):
        with self._transaction() as conn:
            return [dict(row) for row in conn.execute("SELECT * FROM memory ORDER BY id DESC")]

    def add_memory(self, content):
        content = self._redact(content)
        with self._transaction() as conn:
            return dict(conn.execute("INSERT INTO memory(content) VALUES (?) RETURNING *", (content,)).fetchone())

    def update_memory(self, memory_id, content):
        content = self._redact(content)
        with self._transaction() as conn:
            row = conn.execute("UPDATE memory SET content = ? WHERE id = ? RETURNING *", (content, memory_id)).fetchone()
            return dict(row) if row is not None else None

    def delete_memory(self, memory_id):
        with self._transaction() as conn:
            return conn.execute("DELETE FROM memory WHERE id = ?", (memory_id,)).rowcount > 0

    def list_pins(self):
        with self._transaction() as conn:
            return [dict(row) for row in conn.execute("SELECT * FROM pins ORDER BY id DESC")]

    def add_pin(self, title, content):
        title, content = self._redact(title), self._redact(content)
        with self._transaction() as conn:
            return dict(conn.execute("INSERT INTO pins(title,content) VALUES (?,?) RETURNING *", (title, content)).fetchone())

    def update_pin(self, pin_id, title, content):
        title, content = self._redact(title), self._redact(content)
        with self._transaction() as conn:
            row = conn.execute("UPDATE pins SET title = ?, content = ? WHERE id = ? RETURNING *", (title, content, pin_id)).fetchone()
            return dict(row) if row is not None else None

    def delete_pin(self, pin_id):
        with self._transaction() as conn:
            return conn.execute("DELETE FROM pins WHERE id = ?", (pin_id,)).rowcount > 0

    def list_documents(self, thread_id):
        with self._transaction() as conn:
            rows = conn.execute("SELECT * FROM documents WHERE thread_id = ? ORDER BY id DESC", (thread_id,))
            return [dict(row) for row in rows]

    def add_document(self, thread_id, name, chunks):
        with self._transaction() as conn:
            row = conn.execute(
                "INSERT INTO documents(thread_id,name,chunk_count) VALUES (?,?,?) RETURNING *",
                (thread_id, name, len(chunks)),
            ).fetchone()
            conn.executemany(
                "INSERT INTO chunks(document_id,name,chunk_index,content) VALUES (?,?,?,?)",
                ((row["id"], name, index, content) for index, content in enumerate(chunks)),
            )
            conn.execute("UPDATE threads SET private_locked=1 WHERE id=?", (thread_id,))
            return dict(row)

    def delete_document(self, thread_id, document_id):
        with self._transaction() as conn:
            cursor = conn.execute("DELETE FROM documents WHERE id = ? AND thread_id = ?", (document_id, thread_id))
            return cursor.rowcount > 0

    def retrieve(self, thread_id, query, limit=5):
        tokens = dict.fromkeys(word for word in _WORD.findall(query.casefold())
                               if 1 < len(word) <= 64 and word not in _STOP_WORDS)
        terms = list(tokens)[-24:]
        pattern = " OR ".join(f'"{word}"' for word in terms)
        limit = min(max(limit, 1), 20)
        with self._transaction() as conn:
            rows = conn.execute(
                """SELECT documents.id AS document_id, documents.name, chunks.chunk_index, chunks.content
                   FROM chunk_search JOIN chunks ON chunks.id = chunk_search.rowid
                   JOIN documents ON documents.id = chunks.document_id
                   WHERE chunk_search MATCH ? AND documents.thread_id = ?
                   ORDER BY bm25(chunk_search, 0.6, 1.0), chunks.id LIMIT ?""",
                (pattern, thread_id, limit),
            ).fetchall() if pattern else []
            if not rows and (cjk := _CJK.search(query)):
                # Unicode word boundaries do not segment unspaced East Asian prose.
                phrase = cjk.group(0)
                bigrams = list(dict.fromkeys(phrase[i:i+2] for i in range(len(phrase)-1)))[:24]
                ranked = []
                chunks = conn.execute(
                    """SELECT documents.id AS document_id, documents.name, chunks.chunk_index, chunks.content
                       FROM chunks JOIN documents ON documents.id = chunks.document_id
                       WHERE documents.thread_id = ?""",
                    (thread_id,),
                )
                for row in chunks:
                    hits = sum(token in row["content"] for token in bigrams)
                    if hits:
                        ranked.append((hits, row))
                ranked.sort(key=lambda hit: hit[0], reverse=True)
                rows = [row for _, row in ranked[:limit]]
            return [dict(row, title=row["name"]) for row in rows]
