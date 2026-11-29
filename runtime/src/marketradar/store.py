from __future__ import annotations

import base64
import hashlib
import json
import os
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path

from .models import (
    Account,
    AccountInput,
    Profile,
    ReviewStatus,
    Run,
    Signal,
    SignalInput,
    Source,
    SourceInput,
    utcnow,
)


class RadarError(Exception):
    def __init__(self, code: str, message: str, next_action: str, retryable: bool = False):
        super().__init__(message)
        self.code, self.next_action, self.retryable = code, next_action, retryable


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:20]}"


class Store:
    def __init__(self, path: Path | str):
        self.path = Path(path).expanduser().resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            if db.execute("PRAGMA user_version").fetchone()[0] > 1:
                raise RadarError(
                    "SCHEMA_TOO_NEW",
                    "Database was created by a newer MarketRadar version",
                    "Use the MarketRadar version that owns this database",
                )
            db.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS accounts (
                    id TEXT PRIMARY KEY, domain TEXT NOT NULL UNIQUE, data TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS sources (id TEXT PRIMARY KEY, data TEXT NOT NULL);
                CREATE UNIQUE INDEX IF NOT EXISTS source_identity ON sources(
                    json_extract(data,'$.account_id'), json_extract(data,'$.kind'), json_extract(data,'$.url'));
                CREATE TABLE IF NOT EXISTS signals (
                    id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL UNIQUE,
                    account_id TEXT NOT NULL REFERENCES accounts(id), source_id TEXT REFERENCES sources(id),
                    observed_at TEXT NOT NULL, status TEXT NOT NULL, data TEXT NOT NULL);
                CREATE INDEX IF NOT EXISTS signals_order ON signals(observed_at DESC,id DESC);
                CREATE INDEX IF NOT EXISTS signals_account ON signals(account_id);
                CREATE TABLE IF NOT EXISTS runs (
                    id TEXT PRIMARY KEY, source_id TEXT NOT NULL REFERENCES sources(id),
                    status TEXT NOT NULL, started_at TEXT NOT NULL, data TEXT NOT NULL);
                CREATE UNIQUE INDEX IF NOT EXISTS runs_one_active ON runs(source_id) WHERE status='running';
                CREATE TABLE IF NOT EXISTS snapshots (source_id TEXT PRIMARY KEY, body TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS audit (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL,
                    action TEXT NOT NULL, entity_id TEXT NOT NULL, detail TEXT NOT NULL);
                PRAGMA user_version=1;
            """)
        os.chmod(self.path, 0o600)

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        try:
            with db:
                yield db
        finally:
            db.close()

    @staticmethod
    def audit(db, action: str, entity_id: str, detail: dict):
        db.execute(
            "INSERT INTO audit(at,action,entity_id,detail) VALUES(?,?,?,?)",
            (utcnow().isoformat(), action, entity_id, json.dumps(detail)),
        )

    def get_setting(self, key: str):
        with self.connect() as db:
            row = db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else None

    def set_setting(self, key: str, value):
        with self.connect() as db:
            db.execute(
                "INSERT INTO settings VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, json.dumps(value)),
            )

    def profile(self) -> Profile:
        return Profile.model_validate(self.get_setting("profile") or {})

    def upsert_account(self, value: AccountInput) -> Account:
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT data FROM accounts WHERE domain=?", (value.domain,)).fetchone()
            old = Account.model_validate_json(row[0]) if row else None
            account = Account(
                **value.model_dump(),
                id=old.id if old else new_id("acc"),
                created_at=old.created_at if old else utcnow(),
                updated_at=utcnow(),
            )
            db.execute(
                "INSERT INTO accounts VALUES(?,?,?) ON CONFLICT(id) DO UPDATE SET data=excluded.data",
                (account.id, account.domain, account.model_dump_json()),
            )
            self.audit(db, "account.upsert", account.id, {"suppressed": account.suppressed})
        return account

    def get(self, table: str, entity_id: str, model):
        assert table in ("accounts", "sources", "signals", "runs")
        with self.connect() as db:
            row = db.execute(f"SELECT data FROM {table} WHERE id=?", (entity_id,)).fetchone()
        if not row:
            raise RadarError(
                "NOT_FOUND", f"No {table} record with this ID", f"List {table} to obtain a valid ID"
            )
        return model.model_validate_json(row[0])

    def accounts(self) -> list[Account]:
        with self.connect() as db:
            return [
                Account.model_validate_json(r[0]) for r in db.execute("SELECT data FROM accounts ORDER BY id")
            ]

    def sources(self) -> list[Source]:
        with self.connect() as db:
            return [
                Source.model_validate_json(r[0]) for r in db.execute("SELECT data FROM sources ORDER BY id")
            ]

    def save_source(self, source: Source, reset_snapshot=False, definition_only=False):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if definition_only:
                row = db.execute("SELECT data FROM sources WHERE id=?", (source.id,)).fetchone()
                if not row:
                    raise RadarError("NOT_FOUND", "Source was not found", "List sources first")
                current = Source.model_validate_json(row[0])
                if current.account_id != source.account_id:
                    raise RadarError(
                        "ACCOUNT_IMMUTABLE", "Source account cannot be changed", "Create a separate source"
                    )
                if db.execute(
                    "SELECT 1 FROM runs WHERE source_id=? AND status='running'", (source.id,)
                ).fetchone():
                    raise RadarError(
                        "SOURCE_BUSY",
                        "Source is collecting",
                        "Wait for completion, then update the source",
                        True,
                    )
                reset_snapshot = (source.url, source.selector, source.kind) != (
                    current.url,
                    current.selector,
                    current.kind,
                )
                source = Source(
                    **{**current.model_dump(), **source.model_dump(include=set(SourceInput.model_fields))}
                )
            try:
                db.execute(
                    "INSERT INTO sources VALUES(?,?) ON CONFLICT(id) DO UPDATE SET data=excluded.data",
                    (source.id, source.model_dump_json()),
                )
            except sqlite3.IntegrityError:
                raise RadarError(
                    "SOURCE_EXISTS",
                    "An account already monitors this URL with this collector",
                    "Reuse or update the existing source",
                ) from None
            if reset_snapshot:
                db.execute("DELETE FROM snapshots WHERE source_id=?", (source.id,))
            self.audit(db, "source.save", source.id, {})
        return source

    def set_schedule(self, source_id: str, schedule):
        from .scheduling import next_tick

        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT data FROM sources WHERE id=?", (source_id,)).fetchone()
            if not row:
                raise RadarError("NOT_FOUND", "Source was not found", "List sources first")
            source = Source.model_validate_json(row[0])
            source.schedule = schedule
            source.next_run_at = next_tick(schedule) if schedule.enabled else None
            db.execute("UPDATE sources SET data=? WHERE id=?", (source.model_dump_json(), source_id))
            self.audit(db, "schedule.set", source_id, {"enabled": schedule.enabled})
        return source

    def insert_signal(self, value: SignalInput, source_id: str | None = None) -> tuple[Signal, bool]:
        self.get("accounts", value.account_id, Account)
        fingerprint = hashlib.sha256(
            json.dumps([value.account_id, value.provider, value.external_id], separators=(",", ":")).encode()
        ).hexdigest()
        now = utcnow()
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT data FROM signals WHERE fingerprint=?", (fingerprint,)).fetchone()
            if row:
                signal = Signal.model_validate_json(row[0])
                signal.last_seen_at = now
                # Preserve original evidence and human decisions on repeated deliveries.
                db.execute("UPDATE signals SET data=? WHERE id=?", (signal.model_dump_json(), signal.id))
                return signal, False
            signal = Signal(
                **value.model_dump(),
                id=new_id("sig"),
                source_id=source_id,
                observed_at=now,
                last_seen_at=now,
                score=0,
                score_reasons=[],
                scored_at=now,
                suppressed=False,
            )
            db.execute(
                "INSERT INTO signals VALUES(?,?,?,?,?,?,?)",
                (
                    signal.id,
                    fingerprint,
                    signal.account_id,
                    source_id,
                    now.isoformat(),
                    signal.status.value,
                    signal.model_dump_json(),
                ),
            )
            self.audit(db, "signal.ingested", signal.id, {"source_id": source_id})
        return signal, True

    def signals_by_evidence_url(self, evidence_url: str) -> list[Signal]:
        """Read up to two exact matches to distinguish a unique URL from an ambiguous one."""
        with self.connect() as db:
            rows = db.execute(
                "SELECT data FROM signals WHERE json_extract(data,'$.evidence_url') = ? LIMIT 2",
                (evidence_url,),
            )
            return [Signal.model_validate_json(row[0]) for row in rows]

    def list_signals(
        self, account_id=None, status=None, signal_type=None, limit=50, cursor=None, *,
        title_contains: str | None = None,
    ):
        filters, params = [], []
        scope_filters = [account_id, status, signal_type]
        folded_title = title_contains.strip().casefold() if title_contains else ""
        if folded_title:
            scope_filters.append(folded_title)
            filters.append("instr(casefold(json_extract(data,'$.title')), ?) > 0")
            params.append(folded_title)
        scope = hashlib.sha256(json.dumps(scope_filters).encode()).hexdigest()[:16]
        for name, value in (("account_id", account_id), ("status", status)):
            if value:
                filters.append(f"{name}=?")
                params.append(value)
        if signal_type:
            filters.append("json_extract(data,'$.signal_type')=?")
            params.append(signal_type)
        if cursor:
            try:
                payload = json.loads(base64.urlsafe_b64decode(cursor))
                if payload["scope"] != scope:
                    raise ValueError()
                filters.append("(observed_at,id)<(?,?)")
                params += [payload["at"], payload["id"]]
            except (ValueError, KeyError, TypeError):
                raise RadarError(
                    "INVALID_CURSOR",
                    "Cursor is invalid or belongs to other filters",
                    "Start a new list request without cursor",
                ) from None
        where = " WHERE " + " AND ".join(filters) if filters else ""
        with self.connect() as db:
            if folded_title:
                db.create_function("casefold", 1, str.casefold, deterministic=True)
            rows = list(
                db.execute(
                    f"SELECT data FROM signals{where} ORDER BY observed_at DESC,id DESC LIMIT ?",
                    (*params, limit + 1),
                )
            )
        values = [Signal.model_validate_json(row[0]) for row in rows[:limit]]
        next_cursor = None
        if len(rows) > limit and values:
            last = values[-1]
            next_cursor = base64.urlsafe_b64encode(
                json.dumps({"scope": scope, "at": last.observed_at.isoformat(), "id": last.id}).encode()
            ).decode()
        return values, next_cursor

    def review(self, signal_id: str, status: ReviewStatus, note: str, expected_version: int) -> Signal:
        allowed = {
            "new": {"qualified", "dismissed"},
            "qualified": {"new", "dismissed", "actioned"},
            "dismissed": {"new"},
            "actioned": {"new"},
        }
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT data FROM signals WHERE id=?", (signal_id,)).fetchone()
            if not row:
                raise RadarError("NOT_FOUND", "Signal was not found", "List signals first")
            signal = Signal.model_validate_json(row[0])
            if signal.version != expected_version:
                raise RadarError(
                    "VERSION_CONFLICT",
                    "Signal changed since it was read",
                    "Get the signal and review its current version",
                )
            if signal.status == status and signal.review_note == note:
                return signal
            if status.value not in allowed[signal.status.value]:
                raise RadarError(
                    "INVALID_TRANSITION",
                    f"Cannot move {signal.status.value} to {status.value}",
                    "Reopen to new, qualify, then mark actioned after completing the follow-up",
                )
            account = Account.model_validate_json(
                db.execute("SELECT data FROM accounts WHERE id=?", (signal.account_id,)).fetchone()[0]
            )
            if account.suppressed and status in (ReviewStatus.qualified, ReviewStatus.actioned):
                raise RadarError(
                    "ACCOUNT_SUPPRESSED",
                    "Account is suppressed",
                    "Review the suppression before qualifying this account",
                )
            signal.status, signal.review_note = status, note
            signal.version += 1
            db.execute(
                "UPDATE signals SET status=?,data=? WHERE id=?",
                (status.value, signal.model_dump_json(), signal.id),
            )
            self.audit(db, "signal.reviewed", signal.id, {"status": status.value, "version": signal.version})
        return signal

    def claim_run(self, source_id: str, due_only: bool = False) -> Run | None:
        now = utcnow()
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT data FROM sources WHERE id=?", (source_id,)).fetchone()
            if not row:
                raise RadarError("NOT_FOUND", "Source was not found", "List sources first")
            source = Source.model_validate_json(row[0])
            if due_only and (
                not source.schedule
                or not source.schedule.enabled
                or not source.next_run_at
                or source.next_run_at > now
            ):
                return None
            old = db.execute(
                "SELECT data FROM runs WHERE source_id=? AND status='running'", (source_id,)
            ).fetchone()
            if old:
                run = Run.model_validate_json(old[0])
                if now - run.started_at < timedelta(minutes=10):
                    raise RadarError(
                        "SOURCE_BUSY",
                        "A collection run is already active",
                        "Wait for the run to finish",
                        True,
                    )
                run.status, run.finished_at = "interrupted", now
                run.error_code, run.message = "LEASE_EXPIRED", "Previous worker stopped before finishing"
                db.execute(
                    "UPDATE runs SET status=?,data=? WHERE id=?", (run.status, run.model_dump_json(), run.id)
                )
            run = Run(id=new_id("run"), source_id=source_id, status="running", started_at=now)
            db.execute(
                "INSERT INTO runs VALUES(?,?,?,?,?)",
                (run.id, source_id, run.status, now.isoformat(), run.model_dump_json()),
            )
            return run

    def finish_run(self, run: Run, source: Source, snapshot: str | None = None):
        from .scheduling import next_tick

        run.finished_at = utcnow()
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            # Reload so a schedule edit during collection is preserved.
            current = Source.model_validate_json(
                db.execute("SELECT data FROM sources WHERE id=?", (source.id,)).fetchone()[0]
            )
            current.last_run_at = run.finished_at
            current.next_run_at = (
                next_tick(current.schedule) if current.schedule and current.schedule.enabled else None
            )
            db.execute("UPDATE sources SET data=? WHERE id=?", (current.model_dump_json(), source.id))
            db.execute(
                "UPDATE runs SET status=?,data=? WHERE id=?", (run.status, run.model_dump_json(), run.id)
            )
            if snapshot is not None and run.status == "succeeded":
                db.execute(
                    "INSERT INTO snapshots VALUES(?,?) ON CONFLICT(source_id) DO UPDATE SET body=excluded.body",
                    (source.id, snapshot),
                )
            self.audit(db, "run.finished", run.id, {"status": run.status, "inserted": run.inserted})

    def snapshot(self, source_id: str) -> str | None:
        with self.connect() as db:
            row = db.execute("SELECT body FROM snapshots WHERE source_id=?", (source_id,)).fetchone()
        return row[0] if row else None

    def runs(self, source_id: str | None, limit: int) -> list[Run]:
        with self.connect() as db:
            rows = db.execute(
                "SELECT data FROM runs "
                + ("WHERE source_id=? " if source_id else "")
                + "ORDER BY started_at DESC,id DESC LIMIT ?",
                (source_id, limit) if source_id else (limit,),
            )
            return [Run.model_validate_json(row[0]) for row in rows]
