"""Consistent, bounded Settings backups and transactional local restoration."""

from __future__ import annotations

import io
import json
import os
import sqlite3
import stat
import zipfile
import zlib
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from connections_hub import MAX_VAULT_BYTES, ConnectionError, ConnectionsHub
from custom_skills import SETTING as CUSTOM_AGENTS_SETTING
from custom_skills import validate_profiles
from database import DEFAULT_SETTINGS, Database
from privacy import SecretRedactor

MAX_DATABASE_BYTES = 64 * 1024 * 1024
MAX_BACKUP_BYTES = MAX_DATABASE_BYTES + MAX_VAULT_BYTES + 1024 * 1024
_DB = "superai.db"
_VAULT = "connections.enc"
_ARCHIVE_LIMITS = {_DB: MAX_DATABASE_BYTES, _VAULT: MAX_VAULT_BYTES}
_JOURNAL = ".settings-restore-rollback"
_META = "restore.json"
_SQLITE_MAGIC = b"SQLite format 3\x00"


class BackupError(ValueError):
    """An invalid backup or failed Settings backup operation."""


@dataclass(frozen=True)
class _Table:
    name: str
    read: str
    insert: str


_TABLES = (
    _Table("projects", "SELECT id,name,pinned,created_at FROM projects NOT INDEXED",
           "INSERT INTO projects(id,name,pinned,created_at) VALUES (?,?,?,?)"),
    _Table("threads", "SELECT id,title,project_id,quarantined,private_locked,created_at,updated_at FROM threads NOT INDEXED",
           "INSERT INTO threads(id,title,project_id,quarantined,private_locked,created_at,updated_at) VALUES (?,?,?,?,?,?,?)"),
    _Table("messages", "SELECT id,thread_id,role,content,model,sources,cloud_safe,interrupted,created_at FROM messages NOT INDEXED",
           "INSERT INTO messages(id,thread_id,role,content,model,sources,cloud_safe,interrupted,created_at) "
           "VALUES (?,?,?,?,?,?,?,?,?)"),
    _Table("settings", "SELECT name,value FROM settings NOT INDEXED", "INSERT INTO settings(name,value) VALUES (?,?)"),
    _Table("memory", "SELECT id,content,created_at FROM memory NOT INDEXED", "INSERT INTO memory(id,content,created_at) VALUES (?,?,?)"),
    _Table("pins", "SELECT id,title,content,created_at FROM pins NOT INDEXED",
           "INSERT INTO pins(id,title,content,created_at) VALUES (?,?,?,?)"),
    _Table("documents", "SELECT id,thread_id,name,chunk_count,created_at FROM documents NOT INDEXED",
           "INSERT INTO documents(id,thread_id,name,chunk_count,created_at) VALUES (?,?,?,?,?)"),
    _Table("chunks", "SELECT id,document_id,name,chunk_index,content FROM chunks NOT INDEXED",
           "INSERT INTO chunks(id,document_id,name,chunk_index,content) VALUES (?,?,?,?,?)"),
)
_SEQUENCES = frozenset(table.name for table in _TABLES if table.name not in {"settings", "chunks"})


def _sync_write(path: Path, payload: bytes) -> None:
    with path.open("xb") as stream:
        stream.write(payload)
        stream.flush()
        os.fsync(stream.fileno())


def _is_reparse(info: os.stat_result) -> bool:
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & 0x400)


def _checked_file(path: Path, maximum: int) -> os.stat_result:
    info = path.lstat()
    if _is_reparse(info) or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise BackupError("The backup storage contains an unexpected file type.")
    if not 0 < info.st_size <= maximum:
        raise BackupError("The backup contains a file with an unsupported size.")
    return info


def _sqlite_reader(path: Path) -> sqlite3.Connection:
    _checked_file(path, MAX_DATABASE_BYTES)
    with path.open("rb") as stream:
        if stream.read(len(_SQLITE_MAGIC)) != _SQLITE_MAGIC:
            raise BackupError("The backup does not contain a valid SQLite database.")
    db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)
    try:
        db.execute("PRAGMA trusted_schema = OFF")
        db.execute("PRAGMA query_only = ON")
        db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, MAX_DATABASE_BYTES)
        return db
    except sqlite3.Error:
        db.close()
        raise


def _catalog(db: sqlite3.Connection) -> set[tuple[Any, ...]]:
    return {tuple(row) for row in db.execute("SELECT type, name, tbl_name FROM main.sqlite_schema")}


def _column_types(db: sqlite3.Connection, table: _Table) -> dict[str, str]:
    rows = db.execute("SELECT name, type, hidden FROM pragma_table_xinfo(?, 'main')", (table.name,))
    return {name: declared.upper() for name, declared, hidden in rows if hidden == 0}


def _settings_value(key: str, value: str, redactor: SecretRedactor) -> str:
    decoded = json.loads(value)
    if key == CUSTOM_AGENTS_SETTING:
        try:
            profiles = validate_profiles(redactor.data(decoded))
        except ValueError as exc:
            raise BackupError("The backup contains invalid custom agents.") from exc
        return json.dumps([profile.model_dump() for profile in profiles], ensure_ascii=False)
    default = DEFAULT_SETTINGS.get(key)
    if key == "temperature":
        valid = type(decoded) in {int, float} and 0 <= decoded <= 2
    elif key == "repeat_penalty":
        valid = type(decoded) in {int, float} and 0.1 <= decoded <= 2
    elif key == "num_ctx":
        valid = type(decoded) is int and 2048 <= decoded <= 16384
    elif key == "mode":
        valid = decoded in ("safe", "autonomous")
    elif key == "routing_mode":
        valid = decoded in ("sol-ultra", "auto", "turbo", "offline")
    elif isinstance(default, bool):
        valid = type(decoded) is bool
        decoded = False
    else:
        valid = isinstance(default, str) and isinstance(decoded, str)
    if not valid:
        raise BackupError("The backup contains an unsupported SuperAI setting.")
    return json.dumps(redactor.data(decoded), ensure_ascii=False)


def _clean_row(table: _Table, names: tuple[str, ...], columns: dict[str, str], row: tuple[Any, ...],
               redactor: SecretRedactor) -> tuple[Any, ...]:
    if table.name == "settings":
        key, value = row
        if not isinstance(key, str) or not isinstance(value, str):
            raise BackupError("The backup contains an invalid setting record.")
        return key, _settings_value(key, value, redactor)
    result = []
    for column, value in zip(names, row, strict=True):
        if columns[column] == "INTEGER":
            if type(value) is not int and not (column == "project_id" and value is None):
                raise BackupError("The backup contains a database value with an unsupported type.")
        elif not isinstance(value, str):
            raise BackupError("The backup contains a database value with an unsupported type.")
        elif column == "sources":
            sources = json.loads(value)
            if not isinstance(sources, list) or not all(isinstance(item, dict) for item in sources):
                raise BackupError("The backup contains invalid chat sources.")
            value = json.dumps(redactor.data(sources), ensure_ascii=False)
        else:
            value = redactor.text(value)
        result.append(value)
    if table.name == "messages":
        if result[names.index("interrupted")] and result[names.index("role")] != "assistant":
            raise BackupError("Only assistant responses can be interrupted.")
        if tuple(result) != row:
            result[names.index("cloud_safe")] = 0
    return tuple(result)


def _copy_rows(source: sqlite3.Connection, target: sqlite3.Connection, redactor: SecretRedactor, *, validate: bool) -> None:
    if validate and _catalog(source) != _catalog(target):
        raise BackupError("The SQLite file is not a supported SuperAI Settings backup.")
    # Only fixed, known table/column identifiers appear in these statements.
    # The archive's SQL, triggers, indexes, and FTS pages are never installed.
    # Runtime migration/scrubbing metadata is regenerated by the app.
    with target:
        for table in _TABLES:
            columns = _column_types(target, table)
            if validate and columns != _column_types(source, table):
                raise BackupError("The backup uses an unsupported SuperAI database schema.")
            rows = source.execute(table.read)
            if rows.description is None:
                raise BackupError("A required table could not be read from the backup.")
            names = tuple(item[0] for item in rows.description)
            target.executemany(table.insert, (_clean_row(table, names, columns, tuple(row), redactor) for row in rows))
        for name, sequence in source.execute("SELECT name, seq FROM sqlite_sequence"):
            if not isinstance(name, str) or name not in _SEQUENCES or type(sequence) is not int or sequence < 0:
                raise BackupError("The backup contains an invalid SQLite sequence.")
            updated = target.execute("UPDATE sqlite_sequence SET seq=max(seq, ?) WHERE name=?", (sequence, name))
            if not updated.rowcount:
                target.execute("INSERT INTO sqlite_sequence(name,seq) VALUES (?,?)", (name, sequence))
    if validate and source.execute("PRAGMA quick_check(1)").fetchone()[0] != "ok":
        raise BackupError("The backup's SQLite database failed its integrity check.")


def _make_database(path: Path, source: sqlite3.Connection, redactor: SecretRedactor, *, validate: bool) -> None:
    rebuilt = Database(path)
    try:
        with rebuilt.backup_connection() as connection:
            _copy_rows(source, connection, redactor, validate=validate)
            connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            mode = connection.execute("PRAGMA journal_mode = DELETE").fetchone()[0]
            if mode.lower() != "delete":
                raise BackupError("The backup SQLite file could not be made self-contained.")
    finally:
        rebuilt.close()
    _checked_file(path, MAX_DATABASE_BYTES)


def create_backup(database: Database, connections: ConnectionsHub) -> bytes:
    """Export a WAL-consistent SQLite database and any encrypted vault."""
    try:
        with TemporaryDirectory(prefix=".settings-export-", dir=connections.state_dir, ignore_cleanup_errors=True) as name:
            path = Path(name) / _DB
            with closing(sqlite3.connect(":memory:")) as snapshot:
                with database.backup_connection() as source, connections.backup_lock():
                    vault = connections.backup_vault_payload()
                    redactor = SecretRedactor(connections.backup_vault_secrets(vault))
                    page_count = source.execute("PRAGMA page_count").fetchone()[0]
                    page_size = source.execute("PRAGMA page_size").fetchone()[0]
                    if page_count * page_size > MAX_DATABASE_BYTES:
                        raise BackupError("The database exceeds the Settings backup size limit.")
                    source.backup(snapshot)
                _make_database(path, snapshot, redactor, validate=False)
            with io.BytesIO() as result:
                with zipfile.ZipFile(result, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=4) as archive:
                    archive.write(path, _DB)
                    if vault is not None:
                        archive.writestr(_VAULT, vault)
                return result.getvalue()
    except (OSError, sqlite3.Error, ConnectionError, ValueError) as exc:
        if isinstance(exc, BackupError):
            raise
        raise BackupError("SuperAI could not create a verified Settings backup.") from exc


def _extract(payload: bytes, directory: Path) -> bytes | None:
    if not 0 < len(payload) <= MAX_BACKUP_BYTES or not payload.startswith(b"PK\x03\x04"):
        raise BackupError("Choose a valid SuperAI backup ZIP within the size limit.")
    with zipfile.ZipFile(io.BytesIO(payload)) as archive:
        names = set()
        for member in archive.infolist():
            name = member.filename
            mode = stat.S_IFMT(member.external_attr >> 16)
            if (name not in _ARCHIVE_LIMITS or name in names or member.orig_filename != name or member.is_dir()
                    or mode not in (0, stat.S_IFREG) or member.external_attr & 0x10 or member.flag_bits & 1
                    or member.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
                    or not 0 < member.file_size <= _ARCHIVE_LIMITS[name]):
                raise BackupError("This ZIP contains an unsupported, duplicate, or oversized backup member.")
            names.add(name)
        if _DB not in names:
            raise BackupError("The Settings backup ZIP is missing its database.")
        with archive.open(_DB) as source, (directory / _DB).open("xb") as target:
            total = 0
            while block := source.read(256 * 1024):
                total += len(block)
                if total > MAX_DATABASE_BYTES:
                    raise BackupError("The backup database exceeds the size limit.")
                target.write(block)
            if total != archive.getinfo(_DB).file_size:
                raise BackupError("The backup database member is incomplete.")
        if _VAULT in names:
            with archive.open(_VAULT) as source:
                vault = source.read(MAX_VAULT_BYTES + 1)
            if len(vault) != archive.getinfo(_VAULT).file_size:
                raise BackupError("The encrypted vault member is incomplete.")
            return vault
    return None


def _journal_path(connections: ConnectionsHub) -> Path:
    return connections.state_dir.resolve() / _JOURNAL


def _prepare_rollback(live: sqlite3.Connection, staging: Path, journal: Path, vault: bytes | None, change_vault: bool) -> None:
    if journal.exists() or journal.is_symlink():
        raise BackupError("A prior Settings restore requires recovery before another restore.")
    prepared = staging / "prepared"
    prepared.mkdir()
    with closing(sqlite3.connect(prepared / _DB)) as previous:
        live.backup(previous)
        previous.execute("PRAGMA journal_mode = DELETE")
    _checked_file(prepared / _DB, MAX_DATABASE_BYTES)
    if change_vault and vault is not None:
        _sync_write(prepared / _VAULT, vault)
    _sync_write(prepared / _META, json.dumps({"change_vault": change_vault, "had_vault": vault is not None}).encode())
    prepared.rename(journal)


def _rollback(live: sqlite3.Connection, connections: ConnectionsHub, journal: Path) -> None:
    info = journal.lstat()
    if _is_reparse(info) or not stat.S_ISDIR(info.st_mode):
        raise BackupError("The Settings restore recovery directory is invalid.")
    _checked_file(journal / _META, 1024)
    metadata = json.loads((journal / _META).read_text(encoding="utf-8"))
    if (not isinstance(metadata, dict) or set(metadata) != {"change_vault", "had_vault"}
            or not all(type(value) is bool for value in metadata.values())):
        raise BackupError("The Settings restore recovery record is invalid.")
    vault = None
    if metadata["change_vault"] and metadata["had_vault"]:
        _checked_file(journal / _VAULT, MAX_VAULT_BYTES)
        vault = (journal / _VAULT).read_bytes()
    with closing(_sqlite_reader(journal / _DB)) as previous:
        previous.backup(live)
    if metadata["change_vault"] and connections.backup_vault_payload() != vault:
        connections.write_backup_vault(vault)


def recover_interrupted_restore(database: Database, connections: ConnectionsHub) -> bool:
    """Roll back an interrupted restore before the app serves requests."""
    journal = _journal_path(connections)
    if not journal.exists() and not journal.is_symlink():
        return False
    try:
        with (database.backup_connection() as live, connections.backup_lock(),
              TemporaryDirectory(prefix=".settings-recovery-", dir=journal.parent, ignore_cleanup_errors=True) as cleanup):
            if not journal.exists() and not journal.is_symlink():
                return False
            _rollback(live, connections, journal)
            journal.rename(Path(cleanup) / "complete")
            connections.invalidate_backup_approvals()
            return True
    except (OSError, sqlite3.Error, ConnectionError, ValueError) as exc:
        raise BackupError("SuperAI could not recover a previous Settings restore.") from exc


def restore_backup(payload: bytes, database: Database, connections: ConnectionsHub) -> dict[str, bool]:
    """Validate and restore a Settings ZIP without reopening the live database."""
    journal = _journal_path(connections)
    try:
        with TemporaryDirectory(prefix=".settings-import-", dir=journal.parent, ignore_cleanup_errors=True) as name:
            staging = Path(name)
            incoming_vault = _extract(payload, staging)
            clean = staging / "validated.db"
            with database.backup_connection() as live, connections.backup_lock():
                old_vault = connections.backup_vault_payload()
                # A backup made for another DPAPI key fails before any write.
                redactor = SecretRedactor((*connections.backup_vault_secrets(old_vault),
                                           *connections.backup_vault_secrets(incoming_vault)))
                with closing(_sqlite_reader(staging / _DB)) as source:
                    _make_database(clean, source, redactor, validate=True)
                _prepare_rollback(live, staging, journal, old_vault, incoming_vault is not None)
                try:
                    with closing(_sqlite_reader(clean)) as verified:
                        verified.backup(live)
                    if incoming_vault is not None:
                        connections.write_backup_vault(incoming_vault)
                    journal.rename(staging / "complete")
                except (OSError, sqlite3.Error, ConnectionError, ValueError) as exc:
                    try:
                        _rollback(live, connections, journal)
                        journal.rename(staging / "reverted")
                    except (OSError, sqlite3.Error, ConnectionError, ValueError) as rollback_error:
                        raise BackupError("The restore was interrupted and requires recovery on restart.") from rollback_error
                    raise BackupError("The restore failed and the previous state was recovered.") from exc
                connections.invalidate_backup_approvals()
        return {"restored": True, "vault_restored": incoming_vault is not None}
    except (OSError, sqlite3.Error, ConnectionError, ValueError, zipfile.BadZipFile, zlib.error, RuntimeError) as exc:
        if isinstance(exc, BackupError):
            raise
        raise BackupError("The Settings backup could not be validated for this Windows account.") from exc
