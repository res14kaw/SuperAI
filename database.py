"""SQLite storage for chats, personal settings, and thread document indexes."""

import json
import re
import sqlite3
from collections.abc import Callable
from contextlib import contextmanager
from heapq import nlargest
from pathlib import Path
from threading import RLock
from typing import Literal
from unicodedata import category, normalize

from chat_sync import ChatChange
from local_state import DEFAULT_MODEL

DEFAULT_SETTINGS = {
    "model": DEFAULT_MODEL,
    "system_prompt": "You are SuperAI, a helpful local AI assistant. Be accurate and clear.",
    "temperature": 0.6,
    "repeat_penalty": 1.1,
    "num_ctx": 8192,
    "mode": "safe",
    "routing_mode": "auto",
    "weather_location": "Pasig, Metro Manila, Philippines",
    "system_agent_network": False,
    "system_agent_browser": False,
    "system_agent_health": False,
    "system_agent_organizer": False,
    "system_agent_screen": False,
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
    cloud_override INTEGER NOT NULL DEFAULT 0 CHECK (cloud_override IN (0,1)),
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
    interrupted INTEGER NOT NULL DEFAULT 0 CHECK (interrupted IN (0,1)),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);
CREATE INDEX IF NOT EXISTS messages_by_thread ON messages(thread_id, id);
CREATE TABLE IF NOT EXISTS settings (
    name TEXT PRIMARY KEY,
    value TEXT NOT NULL
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS schema_meta (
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
"""
_CHUNK_FTS_TABLES = {"chunk_search": """CREATE VIRTUAL TABLE IF NOT EXISTS chunk_search USING fts5(
    name, content, content=chunks, content_rowid=id, tokenize='unicode61')"""}
_CHUNK_FTS_TRIGGERS = {
    "chunks_insert": """CREATE TRIGGER IF NOT EXISTS chunks_insert AFTER INSERT ON chunks BEGIN
        INSERT INTO chunk_search(rowid, name, content) VALUES (new.id, new.name, new.content);
    END""",
    "chunks_delete": """CREATE TRIGGER IF NOT EXISTS chunks_delete AFTER DELETE ON chunks BEGIN
        INSERT INTO chunk_search(chunk_search,rowid,name,content) VALUES ('delete',old.id,old.name,old.content);
    END""",
    "chunks_update": """CREATE TRIGGER IF NOT EXISTS chunks_update AFTER UPDATE OF name, content ON chunks
        WHEN old.name IS NOT new.name OR old.content IS NOT new.content BEGIN
        INSERT INTO chunk_search(chunk_search,rowid,name,content) VALUES ('delete',old.id,old.name,old.content);
        INSERT INTO chunk_search(rowid,name,content) VALUES (new.id,new.name,new.content);
    END""",
}
_CHUNK_FTS_REBUILD = ("INSERT INTO chunk_search(chunk_search) VALUES ('rebuild')",)
_HISTORY_FTS_TABLES = {
    "threads_fts": """CREATE VIRTUAL TABLE IF NOT EXISTS threads_fts USING fts5(
        title, content='', tokenize='trigram case_sensitive 1')""",
    "messages_fts": """CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
        content, content='', tokenize='trigram case_sensitive 1')""",
}
_HISTORY_FTS_TRIGGERS = {
    "threads_fts_insert": """CREATE TRIGGER IF NOT EXISTS threads_fts_insert AFTER INSERT ON threads BEGIN
        INSERT INTO threads_fts(rowid,title) VALUES (new.id,casefold(new.title));
    END""",
    "threads_fts_delete": """CREATE TRIGGER IF NOT EXISTS threads_fts_delete AFTER DELETE ON threads BEGIN
        INSERT INTO threads_fts(threads_fts,rowid,title) VALUES ('delete',old.id,casefold(old.title));
    END""",
    "threads_fts_update": """CREATE TRIGGER IF NOT EXISTS threads_fts_update AFTER UPDATE OF title ON threads
        WHEN old.title IS NOT new.title BEGIN
        INSERT INTO threads_fts(threads_fts,rowid,title) VALUES ('delete',old.id,casefold(old.title));
        INSERT INTO threads_fts(rowid,title) VALUES (new.id,casefold(new.title));
    END""",
    "messages_fts_insert": """CREATE TRIGGER IF NOT EXISTS messages_fts_insert AFTER INSERT ON messages BEGIN
        INSERT INTO messages_fts(rowid,content) VALUES (new.id,casefold(new.content));
    END""",
    "messages_fts_delete": """CREATE TRIGGER IF NOT EXISTS messages_fts_delete AFTER DELETE ON messages BEGIN
        INSERT INTO messages_fts(messages_fts,rowid,content) VALUES ('delete',old.id,casefold(old.content));
    END""",
    "messages_fts_update": """CREATE TRIGGER IF NOT EXISTS messages_fts_update AFTER UPDATE OF content ON messages
        WHEN old.content IS NOT new.content BEGIN
        INSERT INTO messages_fts(messages_fts,rowid,content) VALUES ('delete',old.id,casefold(old.content));
        INSERT INTO messages_fts(rowid,content) VALUES (new.id,casefold(new.content));
    END""",
}
_HISTORY_FTS_REBUILD = (
    "INSERT INTO threads_fts(threads_fts) VALUES ('delete-all')",
    "INSERT INTO messages_fts(messages_fts) VALUES ('delete-all')",
    "INSERT INTO threads_fts(rowid,title) SELECT id,casefold(title) FROM threads",
    "INSERT INTO messages_fts(rowid,content) SELECT id,casefold(content) FROM messages",
)
_SCRUB_VERSION = 1
_SCRUB_METADATA = "sensitive_scrub_version"
_CHAT_CHANGE_LIMIT = 32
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
        conn.create_function("casefold", 1, _casefold, deterministic=True)
    except sqlite3.Error:
        conn.close()
        raise
    return conn


def _casefold(value):
    return value.casefold() if isinstance(value, str) else ""


def _fts_available(conn, *, trigram=False):
    statement = ("CREATE VIRTUAL TABLE temp.superai_fts_probe USING fts5(content, tokenize='trigram case_sensitive 1')"
                 if trigram else "CREATE VIRTUAL TABLE temp.superai_fts_probe USING fts5(content)")
    try:
        conn.execute(statement)
    except sqlite3.OperationalError as exc:
        if "no such module" in str(exc) or "no such tokenizer" in str(exc):
            return False
        raise
    conn.execute("DROP TABLE temp.superai_fts_probe")
    return True


def _run_statements(conn, statements):
    for statement in statements:
        conn.execute(statement)


def _configure_index(conn, supported, tables, triggers, rebuild, *, rebuild_now=False):
    if not supported:
        # An older SQLite library may still open a DB containing FTS tables, but its triggers cannot update them.
        for trigger in triggers:
            conn.execute(f"DROP TRIGGER IF EXISTS {trigger}")
        return
    existing = {row[0] for row in conn.execute("SELECT name FROM sqlite_schema WHERE type IN ('table','trigger')")}
    _run_statements(conn, tables.values())
    if rebuild_now or not existing.issuperset(tables.keys() | triggers.keys()):
        _run_statements(conn, rebuild)
    _run_statements(conn, triggers.values())


def _thread_record(row):
    return dict(row, private_locked=bool(row["private_locked"]), cloud_override=bool(row["cloud_override"]))


def _read_sources(value):
    try:
        sources = json.loads(value)
    except (TypeError, ValueError):
        return []
    return [source for source in sources if isinstance(source, dict)] if isinstance(sources, list) else []


def _message_record(row):
    return dict(row, sources=_read_sources(row["sources"]), cloud_safe=bool(row["cloud_safe"]),
                interrupted=bool(row["interrupted"]))


def _without_marks(text):
    return "".join(character for character in normalize("NFD", text.casefold()) if category(character) != "Mn")


def _rank_document_chunks(conn, thread_id, terms, bigrams, limit):
    if not terms and not bigrams:
        return []
    terms = {_without_marks(term) for term in terms}
    chunks = conn.execute("""SELECT documents.id AS document_id, documents.name, chunks.chunk_index, chunks.content
            FROM chunks JOIN documents ON documents.id=chunks.document_id WHERE documents.thread_id=? ORDER BY chunks.id""",
            (thread_id,))

    def matching_chunks():
        for row in chunks:
            body = row["content"]
            name = row["name"]
            score = sum(token in body or token in name for token in bigrams)
            if terms:
                score += 2 * len(terms.intersection(_WORD.findall(_without_marks(body))))
                score += len(terms.intersection(_WORD.findall(_without_marks(name))))
            if score:
                yield score, row

    return [row for _, row in nlargest(limit, matching_chunks(), key=lambda match: match[0])]


class Database:
    def __init__(self, path, *, redact: Callable[[str], str] = str,
                 chat_sync: Callable[[tuple[ChatChange, ...]], None] | None = None):
        if str(path) != ":memory:":
            path = Path(path)
            path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = RLock()
        self._redact = redact
        self._chat_sync = chat_sync
        self._chat_changes: dict[int | None, ChatChange] = {}
        self._connection = open_database(path, check_same_thread=False)
        self._connection.row_factory = sqlite3.Row
        self._history_fts = self._chunk_fts = False
        try:
            self.ensure_schema()
            if self._chat_sync is not None:
                self._install_chat_notifications()
        except Exception:
            self._connection.close()
            raise

    def ensure_schema(self):
        """Migrate a newly opened or restored database and synchronize available search indexes."""
        with self._transaction() as conn:
            conn.executescript("BEGIN IMMEDIATE;\n" + _SCHEMA)
            columns = {row["name"] for row in conn.execute("PRAGMA table_info(threads)")}
            if "project_id" not in columns:
                conn.execute("ALTER TABLE threads ADD COLUMN project_id INTEGER REFERENCES projects(id) ON DELETE SET NULL")
            if "quarantined" not in columns:
                conn.execute("ALTER TABLE threads ADD COLUMN quarantined INTEGER NOT NULL DEFAULT 0")
            if "private_locked" not in columns:
                conn.execute("ALTER TABLE threads ADD COLUMN private_locked INTEGER NOT NULL DEFAULT 0 CHECK (private_locked IN (0,1))")
            if "cloud_override" not in columns:
                conn.execute("ALTER TABLE threads ADD COLUMN cloud_override INTEGER NOT NULL DEFAULT 0 CHECK (cloud_override IN (0,1))")
            message_columns = {row["name"] for row in conn.execute("PRAGMA table_info(messages)")}
            if "cloud_safe" not in message_columns:
                conn.execute("ALTER TABLE messages ADD COLUMN cloud_safe INTEGER NOT NULL DEFAULT 0")
            if "interrupted" not in message_columns:
                conn.execute("ALTER TABLE messages ADD COLUMN interrupted INTEGER NOT NULL DEFAULT 0 CHECK (interrupted IN (0,1))")
            conn.execute("CREATE INDEX IF NOT EXISTS threads_by_project ON threads(project_id)")
            chunk_fts = _fts_available(conn)
            history_fts = chunk_fts and _fts_available(conn, trigram=True)
            _configure_index(conn, chunk_fts, _CHUNK_FTS_TABLES, _CHUNK_FTS_TRIGGERS, _CHUNK_FTS_REBUILD)
            if not history_fts:
                _configure_index(conn, False, _HISTORY_FTS_TABLES, _HISTORY_FTS_TRIGGERS, _HISTORY_FTS_REBUILD)
            # Scrub legacy rows with the active secret filter before seeding new history indexes.
            _, changed = self._scrub_rows(conn) if self._redact is not str else (False, False)
            if history_fts:
                _configure_index(conn, True, _HISTORY_FTS_TABLES, _HISTORY_FTS_TRIGGERS, _HISTORY_FTS_REBUILD,
                                 rebuild_now=changed)
            self._history_fts, self._chunk_fts = history_fts, chunk_fts
        if changed:
            self._checkpoint_scrub()

    @contextmanager
    def _transaction(self):
        with self._lock:
            try:
                with self._connection:
                    yield self._connection
                if self._chat_sync is not None and self._chat_changes:
                    self._chat_sync(tuple(self._chat_changes.values()))
            finally:
                self._chat_changes.clear()

    def _install_chat_notifications(self):
        # TEMP triggers observe every app writer without modifying the database
        # schema exported by backups. Publish their data only after commit.
        self._connection.create_function("superai_chat_change", 3, self._record_chat_change)
        tracked = (("threads", "thread", "id"), ("messages", "message", "thread_id"),
                   ("documents", "thread", "thread_id"), ("projects", "project", None))
        for table, kind, id_column in tracked:
            for action, row in (("insert", "new"), ("update", "new"), ("delete", "old")):
                identifier = f"{row}.{id_column}" if id_column else "NULL"
                deleted = int(table == "threads" and action == "delete")
                self._connection.execute(  # nosec B608 - trigger names and expressions are fixed above
                    f"CREATE TEMP TRIGGER chat_sync_{table}_{action} AFTER {action} ON main.{table} "
                    f"BEGIN SELECT superai_chat_change('{kind}',{identifier},{deleted}); END"
                )

    def _record_chat_change(self, kind: Literal["thread", "message", "project"],
                            thread_id: int | None, deleted: int) -> None:
        changes = self._chat_changes
        if changes.get(None, {}).get("kind") == "reset":
            return
        previous = changes.get(thread_id)
        if previous and (previous.get("deleted") or (previous["kind"] == "message" and kind == "thread" and not deleted)):
            return
        if thread_id not in changes and len(changes) >= _CHAT_CHANGE_LIMIT:
            changes.clear()
            changes[None] = {"kind": "reset"}
            return
        change: ChatChange = {"kind": kind}
        if thread_id is not None:
            change["thread_id"] = thread_id
        if deleted:
            change["deleted"] = True
        changes[thread_id] = change

    def close(self):
        with self._lock:
            self._connection.close()

    @contextmanager
    def backup_connection(self):
        """Hold the app lock around SQLite Online Backup without starting a transaction."""
        with self._lock:
            yield self._connection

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

    def create_checkpoint_thread(self, title, project_id, context):
        """Commit the privacy flags and resumed project note in one transaction."""
        title, context = self._redact(title), self._redact(context)
        with self._transaction() as conn:
            row = conn.execute(
                """INSERT INTO threads(title,project_id,quarantined,private_locked)
                   VALUES (?,?,1,1) RETURNING id""",
                (title, project_id),
            ).fetchone()
            identifier = row["id"]
            conn.execute(
                """INSERT INTO messages(thread_id,role,content,model)
                   VALUES (?,'user',?,'')""",
                (identifier, context),
            )
            return identifier

    def list_threads(self, query=""):
        term = query.strip().casefold()
        with self._transaction() as conn:
            if not term:
                rows = conn.execute("SELECT * FROM threads ORDER BY updated_at DESC,id DESC")
            elif self._history_fts and len(term) >= 3 and "\0" not in term:
                literal = '"' + term.replace('"', '""') + '"'
                rows = conn.execute("""SELECT * FROM threads WHERE id IN (
                       SELECT rowid FROM threads_fts WHERE threads_fts MATCH ?
                       UNION SELECT messages.thread_id FROM messages_fts
                           JOIN messages ON messages.id=messages_fts.rowid WHERE messages_fts MATCH ?
                    ) ORDER BY updated_at DESC,id DESC""", (literal, literal))
            elif "\0" in term:
                rows = conn.execute("""SELECT * FROM threads WHERE instr(casefold(title),?) > 0 OR EXISTS (
                       SELECT 1 FROM messages WHERE thread_id=threads.id AND instr(casefold(content),?) > 0
                    ) ORDER BY updated_at DESC,id DESC""", (term, term))
            else:
                pattern = "%" + term.replace("!", "!!").replace("%", "!%").replace("_", "!_") + "%"
                # LIKE stops at an embedded NUL, so only those legacy values use instr instead.
                rows = conn.execute("""SELECT * FROM threads WHERE
                       CASE WHEN instr(title,char(0))>0 THEN instr(casefold(title),?)>0
                            ELSE casefold(title) LIKE ? ESCAPE '!' END OR EXISTS (
                       SELECT 1 FROM messages WHERE thread_id=threads.id AND
                           CASE WHEN instr(content,char(0))>0 THEN instr(casefold(content),?)>0
                                ELSE casefold(content) LIKE ? ESCAPE '!' END
                    ) ORDER BY updated_at DESC,id DESC""", (term, pattern, term, pattern))
            return [_thread_record(row) for row in rows]

    def get_thread(self, thread_id):
        with self._transaction() as conn:
            row = conn.execute("SELECT * FROM threads WHERE id = ?", (thread_id,)).fetchone()
            return _thread_record(row) if row is not None else None

    def thread_snapshot(self, thread_id):
        with self._lock:
            thread = self.get_thread(thread_id)
            if thread is None:
                return None
            return {"thread": thread, "messages": self.list_messages(thread_id), "documents": self.list_documents(thread_id)}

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
                """UPDATE threads SET private_locked=1, cloud_override=0
                   WHERE id=? AND (private_locked=0 OR cloud_override=1)""", (thread_id,),
            ).rowcount == 1

    def set_cloud_override(self, thread_id, enabled=True):
        """Record explicit permission for eligible future turns while preserving provenance."""
        with self._transaction() as conn:
            row = conn.execute(
                "UPDATE threads SET cloud_override=? WHERE id=? RETURNING *", (bool(enabled), thread_id),
            ).fetchone()
            return _thread_record(row) if row is not None else None

    def list_messages(self, thread_id):
        with self._transaction() as conn:
            rows = conn.execute("SELECT * FROM messages WHERE thread_id = ? ORDER BY id", (thread_id,))
            return [_message_record(row) for row in rows]

    def branch_thread(self, thread_id, message_id, action, content=None):
        """Fork messages and the attachments available when the selected message was saved."""
        with self._transaction() as conn:
            original = conn.execute("SELECT * FROM threads WHERE id=?", (thread_id,)).fetchone()
            anchor = conn.execute("SELECT * FROM messages WHERE id=? AND thread_id=?", (message_id, thread_id)).fetchone()
            if original is None or anchor is None or anchor["role"] == "system":
                return None

            prompt_row = None
            if action == "regenerate":
                if anchor["role"] != "assistant":
                    raise ValueError("Select an assistant reply to regenerate.")
                prompt_row = conn.execute(
                    "SELECT * FROM messages WHERE thread_id=? AND id<? AND role='user' ORDER BY id DESC LIMIT 1",
                    (thread_id, message_id),
                ).fetchone()
                if prompt_row is None:
                    raise ValueError("This reply has no user message to regenerate from.")
            elif action == "edit" and anchor["role"] == "user":
                prompt_row = anchor

            edited_reply = action == "edit" and prompt_row is None
            if action == "edit" and not (content and content.strip()):
                raise ValueError("Enter the edited message.")
            title = original["title"][:111] + " (branch)"
            branch = conn.execute(
                """INSERT INTO threads(title,project_id,quarantined,private_locked)
                   VALUES (?,?,?,?) RETURNING *""",
                (title, original["project_id"], original["quarantined"],
                 bool(original["private_locked"] or edited_reply)),
            ).fetchone()
            branch_id = branch["id"]
            end_id = prompt_row["id"] - 1 if prompt_row is not None else message_id - int(edited_reply)
            conn.execute(
                """INSERT INTO messages(thread_id,role,content,model,sources,cloud_safe,interrupted,created_at)
                   SELECT ?,role,content,model,sources,cloud_safe,interrupted,created_at
                   FROM messages WHERE thread_id=? AND id<=? ORDER BY id""",
                (branch_id, thread_id, end_id),
            )
            if edited_reply:
                conn.execute("INSERT INTO messages(thread_id,role,content,model) VALUES (?,'assistant',?,?)",
                             (branch_id, self._redact(content or ""), anchor["model"]))
            documents = conn.execute(
                "SELECT * FROM documents WHERE thread_id=? AND created_at<=? ORDER BY id",
                (thread_id, anchor["created_at"]),
            ).fetchall()
            for document in documents:
                copy = conn.execute(
                    "INSERT INTO documents(thread_id,name,chunk_count,created_at) VALUES (?,?,?,?) RETURNING id",
                    (branch_id, document["name"], document["chunk_count"], document["created_at"]),
                ).fetchone()
                conn.execute(
                    """INSERT INTO chunks(document_id,name,chunk_index,content)
                       SELECT ?,name,chunk_index,content FROM chunks WHERE document_id=? ORDER BY chunk_index""",
                    (copy["id"], document["id"]),
                )

            prompt = None
            resume_id = None
            if prompt_row is not None:
                prompt = self._redact(content if content is not None else prompt_row["content"])
                captures = [source for source in _read_sources(prompt_row["sources"]) if source.get("kind") == "snap_screen"]
                if captures:
                    conn.execute("INSERT INTO messages(thread_id,role,content,model,sources) VALUES (?,'user',?,?,?)",
                                 (branch_id, prompt, prompt_row["model"], json.dumps(captures, ensure_ascii=False)))
                    resume_id = conn.execute(
                        """INSERT INTO messages(thread_id,role,content,model,interrupted)
                           VALUES (?,'assistant','',?,1) RETURNING id""", (branch_id, anchor["model"]),
                    ).fetchone()["id"]
                    prompt = None
            return {"thread": _thread_record(branch), "prompt": prompt, "resume_id": resume_id}

    def _redact_sources(self, sources):
        return [{key: self._redact(value) if isinstance(value, str) else value for key, value in source.items()}
                for source in sources]

    def add_message(self, thread_id, role, content, model="", sources=None, *, cloud_user_id=None, interrupted=False):
        if interrupted and role != "assistant":
            raise ValueError("Only an assistant message can be interrupted.")
        content = self._redact(content)
        sources = self._redact_sources(sources or [])
        cloud_safe = bool(cloud_user_id) and not interrupted
        with self._transaction() as conn:
            row = conn.execute(
                """INSERT INTO messages(thread_id,role,content,model,sources,cloud_safe,interrupted)
                   VALUES (?,?,?,?,?,?,?) RETURNING *""",
                (thread_id, role, content, self._redact(model), json.dumps(sources, ensure_ascii=False), cloud_safe, interrupted),
            ).fetchone()
            conn.execute("UPDATE threads SET updated_at = ? WHERE id = ?", (row["created_at"], thread_id))
            if cloud_safe:
                conn.execute("UPDATE messages SET cloud_safe=1 WHERE id=? AND thread_id=? AND role='user'",
                             (cloud_user_id, thread_id))
            return _message_record(row)

    def get_interrupted_message(self, thread_id, message_id=None):
        with self._transaction() as conn:
            row = conn.execute("""SELECT * FROM messages
                WHERE id=(SELECT max(id) FROM messages WHERE thread_id=?)
                AND role='assistant' AND interrupted=1 AND (? IS NULL OR id=?)""",
                (thread_id, message_id, message_id)).fetchone()
            return _message_record(row) if row is not None else None

    def update_interrupted_message(self, thread_id, message_id, content, *, expected_content, interrupted=False, model=None, sources=None):
        if not content.startswith(expected_content):
            raise ValueError("A continuation must preserve the interrupted response.")
        encoded_sources = json.dumps(self._redact_sources(sources), ensure_ascii=False) if sources is not None else None
        with self._transaction() as conn:
            row = conn.execute("""UPDATE messages SET content=?,model=coalesce(?,model),sources=coalesce(?,sources),
                    interrupted=?,cloud_safe=0 WHERE id=? AND thread_id=? AND role='assistant' AND interrupted=1
                    AND content=? AND id=(SELECT max(id) FROM messages WHERE thread_id=?) RETURNING *""",
                    (self._redact(content), self._redact(model) if model is not None else None,
                     encoded_sources, interrupted, message_id, thread_id, expected_content, thread_id)).fetchone()
            if row is None:
                return None
            conn.execute("UPDATE threads SET updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE id=?", (thread_id,))
            return _message_record(row)

    def _scrub_rows(self, conn, *, force=False):
        row = conn.execute("SELECT value FROM schema_meta WHERE name=?", (_SCRUB_METADATA,)).fetchone()
        try:
            applied = int(row[0]) if row else 0
        except (ValueError, TypeError):
            applied = 0
        if applied >= _SCRUB_VERSION and not force:
            return False, False
        changed = False
        for row in conn.execute("SELECT id,content,model,sources FROM messages ORDER BY id"):
            content, model = self._redact(row["content"]), self._redact(row["model"])
            sources = json.dumps(self._redact_sources(_read_sources(row["sources"])), ensure_ascii=False)
            if (content, model, sources) != (row["content"], row["model"], row["sources"]):
                conn.execute("UPDATE messages SET content=?,model=?,sources=?,cloud_safe=0 WHERE id=?",
                             (content, model, sources, row["id"]))
                changed = True
        for row in conn.execute("SELECT id,title FROM threads ORDER BY id"):
            title = self._redact(row["title"])
            if title != row["title"]:
                conn.execute("UPDATE threads SET title=? WHERE id=?", (title, row["id"]))
                changed = True
        for row in conn.execute("SELECT id,content FROM memory ORDER BY id"):
            content = self._redact(row["content"])
            if content != row["content"]:
                conn.execute("UPDATE memory SET content=? WHERE id=?", (content, row["id"]))
                changed = True
        for row in conn.execute("SELECT id,title,content FROM pins ORDER BY id"):
            title, content = self._redact(row["title"]), self._redact(row["content"])
            if (title, content) != (row["title"], row["content"]):
                conn.execute("UPDATE pins SET title=?,content=? WHERE id=?", (title, content, row["id"]))
                changed = True
        conn.execute("""INSERT INTO schema_meta(name,value) VALUES (?,?)
                     ON CONFLICT(name) DO UPDATE SET value=excluded.value""",
                     (_SCRUB_METADATA, str(max(applied, _SCRUB_VERSION))))
        return True, changed

    def _checkpoint_scrub(self):
        with self._lock:
            self._connection.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()

    def scrub_sensitive(self, *, force=False):
        """Apply a new scrub version once, or rescan after credential changes."""
        if self._redact is str:
            return False
        with self._transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            scanned, changed = self._scrub_rows(conn, force=force)
            if changed and self._history_fts:
                _run_statements(conn, _HISTORY_FTS_REBUILD)
        if changed:
            self._checkpoint_scrub()
        return scanned

    def get_settings(self):
        with self._transaction() as conn:
            return self._read_settings(conn)

    def get_setting(self, name, default=None):
        with self._transaction() as conn:
            row = conn.execute("SELECT value FROM settings WHERE name=?", (name,)).fetchone()
            return default if row is None else json.loads(row["value"])

    def change_setting(self, name, update):
        with self._transaction() as conn:
            row = conn.execute("SELECT value FROM settings WHERE name=?", (name,)).fetchone()
            old = None if row is None else json.loads(row["value"])
            value = update(old)
            if value != old:
                conn.execute("""INSERT INTO settings(name,value) VALUES (?,?)
                             ON CONFLICT(name) DO UPDATE SET value=excluded.value""",
                             (name, json.dumps(value, ensure_ascii=False)))
            return value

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
            ).fetchall() if pattern and self._chunk_fts else []
            if not rows:
                # Unicode word boundaries do not segment unspaced East Asian prose.
                phrase = match.group(0) if (match := _CJK.search(query)) else ""
                bigrams = list(dict.fromkeys(phrase[i:i+2] for i in range(len(phrase)-1)))[:24]
                rows = _rank_document_chunks(conn, thread_id, terms if not self._chunk_fts else (), bigrams, limit)
            return [dict(row, title=row["name"]) for row in rows]
