"""Bounded same-user coordination for existing local MSS stdio connections.

This registry is coordination between trusted local clients, not an OS sandbox.
It stores no Remote credentials, command arguments, clipboard data or document text.
Native commands continue to use the existing Makepad Remote client.
"""

from contextlib import closing, contextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
from time import monotonic, sleep, time
from uuid import uuid4


TERMINAL = {"APPLIED", "DISPATCHED", "FAILED", "CANCELLED", "OUTCOME_UNKNOWN"}
TERMINAL_RECEIPT_LIMIT = 128
MAX_ATTESTATION_BYTES = 16 * 1024
MAX_EVIDENCE_BYTES = 16 * 1024 * 1024
EVIDENCE_SOURCE = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
EVIDENCE_REVISION = re.compile(r"[0-9a-zA-Z][0-9a-zA-Z._:-]{0,79}")
SHA256 = re.compile(r"[0-9a-f]{64}")
TERMINAL_RECEIPT_FILTER_SQL = "state IN (" + ",".join(f"'{state}'" for state in sorted(TERMINAL)) + ")"
MUTATIONS = {
    "mss_ui_act", "mss_ui_type", "mss_ui_key", "mss_ui_mouse",
    "mss_ui_drop", "mss_resize", "mss_transfer_fragment",
    "mss_close_app", "mss_ui_snap",
    "mss_activate_build", "mss_save_document",
}
OWNER_ONLY_MUTATIONS = {
    "mss_close_app", "mss_activate_build", "mss_transfer_fragment", "mss_ui_snap", "mss_save_document",
}

# Bound the owner lookups when many registrations persist without ready shares.
DISCOVERY_OWNER_LOOKUP_LIMIT = 32
MAX_PARTICIPANT_PAGE = 128
MAX_PARTICIPANT_CURSOR_LENGTH = 128

# Match the exact index expression when selecting the current Windows session.
CONNECTION_SESSION_SQL = """CASE WHEN json_valid(identity) THEN
    CASE WHEN json_type(identity, '$.windows_session') = 'integer'
         THEN json_extract(identity, '$.windows_session') END
END"""


class SharedError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


class OperationAlreadyUnknown(SharedError):
    """A prior observation settled this submitting connection's operation as unknown."""

    def __init__(self, receipt):
        super().__init__("OPERATION_NOT_RUNNING", "The operation already has an unknown outcome.")
        self.receipt = receipt


class AdmissionFailure(sqlite3.Error):
    """An attempted insert whose transaction result was lost before dispatch."""

    def __init__(self, operation_id, attempted_sequence, receipt, *, reconciliation_failed=False):
        super().__init__("Coordination failed during admission.")
        self.operation_id = operation_id
        self.attempted_sequence = attempted_sequence
        self.receipt = receipt
        self.reconciliation_failed = reconciliation_failed


class CancellationFailure(sqlite3.Error):
    """The exact attempted cancellation receipt could not be confirmed."""


class AttachmentAdmissionFailure(sqlite3.Error):
    """The transaction result was lost after inserting a new participant."""


def require(condition, code, message):
    if not condition:
        raise SharedError(code, message)


class StorageQuota:
    """One persistent admission budget for cooperative writers on a data root."""

    _MANAGED = (
        "proof/mss-universal/connections",
        "proof/human-action-recording",
        "proof/codex-demonstration-handoff",
        "proof/explorer-dialogs",
    )
    _DATABASE = "MSS_MCP/profiles/local.shared/storage-quota.sqlite3"
    _POLICY = "mss-storage-quota.json"
    _MAX_BYTES = (1 << 63) - 1
    _MAX_ENTRIES = 100_000
    _MAX_RESERVATIONS = 4096
    _SCAN_SECONDS = 2.0
    _LOCK_SECONDS = 2.0
    _DOS_NAME = re.compile(r"(?i)(?:CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|(?:COM|LPT)[1-9¹²³])")

    def __init__(self, root):
        self.root = Path(root)

    @staticmethod
    def _leaf(path):
        """Validate a metadata path before SQLite or Python opens it by name."""
        try:
            metadata = path.lstat()
        except FileNotFoundError:
            return False
        if (not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1
                or getattr(metadata, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            raise ValueError("Quota metadata must be a regular file with one link.")
        return True

    def _paths(self):
        from mss_profiles import local_directory

        root = local_directory(self.root)
        database = root / self._DATABASE
        local_directory(database.parent)
        return root, database

    def _ledger_exists(self, database):
        exists = self._leaf(database)
        sidecars = [self._leaf(database.with_name(database.name + extension))
                    for extension in ("-journal", "-wal", "-shm")]
        if not exists and any(sidecars):
            if not self._leaf(database):
                raise ValueError("Quota database is missing while its artifacts remain.")
            exists = True
        return exists

    def _limit(self, path):
        from mss_profiles import hold_regular_read

        if not self._leaf(path):
            raise ValueError("The enabled quota policy is missing.")
        with hold_regular_read(path, share_delete=True, expected_path=path) as source:
            if os.fstat(source.fileno()).st_nlink != 1:
                raise ValueError("Quota policy must have one link.")
            data = source.read(1025)
        if len(data) > 1024:
            raise ValueError("Quota policy exceeds its byte budget.")
        fields = json.loads(data, object_pairs_hook=tuple)
        if (not isinstance(fields, tuple) or len(fields) != 1 or fields[0][0] != "max_bytes"
                or type(fields[0][1]) is not int or not 1 <= fields[0][1] <= self._MAX_BYTES):
            raise ValueError("Expected one positive signed 64-bit max_bytes in the quota policy.")
        return fields[0][1]

    @contextmanager
    def _transaction(self, database, *, existing_only=False):
        address = f"{database.as_uri()}?mode=rw" if existing_only else database
        with closing(sqlite3.connect(address, timeout=self._LOCK_SECONDS, isolation_level=None,
                                     uri=existing_only)) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                yield db
                db.commit()
            except BaseException:
                if db.in_transaction:
                    db.rollback()
                raise

    def _fits_existing_files(self, root, available):
        from mss_profiles import local_directory

        visited = 0
        deadline = monotonic() + self._SCAN_SECONDS
        directories = []
        for scope in self._MANAGED:
            directory = local_directory(root / scope)
            try:
                directory.lstat()
            except FileNotFoundError:
                continue
            directories.append(directory)
        while directories:
            directory = local_directory(directories.pop())
            with os.scandir(directory) as entries:
                for entry in entries:
                    visited += 1
                    if visited > self._MAX_ENTRIES or monotonic() >= deadline:
                        raise ValueError("Quota inventory exceeds its verification budget.")
                    self._check_entry_name(entry.name)
                    metadata = entry.stat(follow_symlinks=False)
                    if getattr(metadata, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                        raise ValueError("Quota inventory contains a reparse point.")
                    if stat.S_ISDIR(metadata.st_mode):
                        directories.append(Path(entry.path))
                    elif stat.S_ISREG(metadata.st_mode):
                        # Each path contributes logical bytes, even for a multiply linked file.
                        available -= metadata.st_size
                        if available < 0:
                            return False
                    else:
                        raise ValueError("Unexpected file type in quota inventory.")
        if monotonic() >= deadline:
            raise ValueError("Quota inventory exceeds its verification budget.")
        return True

    def _check_entry_name(self, name):
        stem = name.split(".", 1)[0].rstrip(" ")
        if (name.endswith((".", " ")) or any(char in name for char in ':<>"/\\|?*')
                or self._DOS_NAME.fullmatch(stem)):
            raise ValueError("Ambiguous Windows path in quota inventory.")

    def reserve(self, write_bytes):
        """Commit permission for new bytes before dispatch or file allocation."""
        require(type(write_bytes) is int and 1 <= write_bytes <= self._MAX_BYTES,
                "STORAGE_QUOTA_UNVERIFIED", "Invalid storage reservation size.")
        try:
            from mss_profiles import local_directory

            root, database = self._paths()
            policy = root / self._POLICY
            if not self._leaf(policy):
                if not self._ledger_exists(database):
                    return None
                raise ValueError("The enabled quota policy is missing.")

            local_directory(database.parent, create=True)
            self._ledger_exists(database)
            token = uuid4().hex
            with self._transaction(database) as db:
                limit = self._limit(policy)
                db.execute("""CREATE TABLE IF NOT EXISTS quota_policy (
                    singleton INTEGER PRIMARY KEY CHECK(singleton = 1),
                    max_bytes INTEGER NOT NULL CHECK(max_bytes > 0))""")
                db.execute("""CREATE TABLE IF NOT EXISTS quota_reservations (
                    token TEXT PRIMARY KEY NOT NULL, bytes INTEGER NOT NULL CHECK(bytes > 0)) WITHOUT ROWID""")
                previous = db.execute("SELECT max_bytes FROM quota_policy WHERE singleton=1").fetchone()
                count, pending = db.execute("SELECT COUNT(*), COALESCE(SUM(bytes), 0) FROM quota_reservations").fetchone()
                if count and (previous is None or previous[0] != limit):
                    raise ValueError("Quota policy changed while storage reservations were outstanding.")
                if count >= self._MAX_RESERVATIONS:
                    raise ValueError("Too many unsettled quota reservations.")
                available = limit - pending - write_bytes
                require(available >= 0 and self._fits_existing_files(root, available),
                        "STORAGE_QUOTA_EXHAUSTED", "The MSS data-root storage quota cannot admit this write.")
                db.execute("""INSERT INTO quota_policy VALUES(1, ?)
                    ON CONFLICT(singleton) DO UPDATE SET max_bytes=excluded.max_bytes""", (limit,))
                db.execute("INSERT INTO quota_reservations VALUES(?, ?)", (token, write_bytes))
            return token
        except (OSError, ValueError, RecursionError, sqlite3.Error) as error:
            raise SharedError("STORAGE_QUOTA_UNVERIFIED",
                              "The MSS data-root storage quota could not be verified.") from error

    def release(self, token):
        """Forget an exact reservation only after its producer can no longer write."""
        if token is None:
            return
        require(isinstance(token, str) and re.fullmatch(r"[a-f0-9]{32}", token) is not None,
                "STORAGE_QUOTA_UNVERIFIED", "Invalid storage reservation token.")
        try:
            _, database = self._paths()
            if not self._ledger_exists(database):
                raise ValueError("The quota database is missing.")
            with self._transaction(database, existing_only=True) as db:
                db.execute("DELETE FROM quota_reservations WHERE token=?", (token,))
        except (OSError, ValueError, sqlite3.Error) as error:
            raise SharedError("STORAGE_QUOTA_UNVERIFIED",
                              "Could not settle the MSS data-root storage reservation.") from error


class Store:
    """Short SQLite transactions; waiting never retains a database write lock."""

    def __init__(self, path, connection_id, identity, is_live, queue_limit=8, *,
                 check_admission=None, record_registration_attempt=None):
        require(isinstance(connection_id, str) and 1 <= len(connection_id) <= 128,
                "INVALID_ARGUMENT", "Invalid connection identity.")
        require(isinstance(identity, dict) and all(type(identity.get(k)) is int for k in
                ("pid", "birth", "windows_session")) and identity["pid"] > 0 and identity["birth"] > 0
                and identity["windows_session"] >= 0, "IDENTITY_UNVERIFIED", "Missing process identity.")
        require(type(queue_limit) is int and 1 <= queue_limit <= 64,
                "INVALID_ARGUMENT", "Invalid pending queue limit.")
        self.path = Path(path)
        self.connection_id = connection_id
        self.identity = dict(identity)
        self.is_live = is_live
        self.queue_limit = queue_limit
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._transaction() as db:
            if check_admission is not None:
                check_admission()
            db.executescript("""
                CREATE TABLE IF NOT EXISTS connections (
                    connection_id TEXT PRIMARY KEY, identity TEXT NOT NULL,
                    active INTEGER NOT NULL, created_at REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS apps (
                    app_id TEXT PRIMARY KEY, owner TEXT NOT NULL, record TEXT NOT NULL,
                    mode TEXT NOT NULL, state TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS participants (
                    app_id TEXT NOT NULL, connection_id TEXT NOT NULL, mode TEXT NOT NULL,
                    PRIMARY KEY(app_id, connection_id));
                CREATE INDEX IF NOT EXISTS participants_connection ON participants(connection_id);
                CREATE TABLE IF NOT EXISTS operations (
                    sequence INTEGER PRIMARY KEY AUTOINCREMENT, operation_id TEXT UNIQUE NOT NULL,
                    app_id TEXT NOT NULL, connection_id TEXT NOT NULL, tool TEXT NOT NULL,
                    state TEXT NOT NULL, queued_at REAL NOT NULL, deadline REAL NOT NULL,
                    started_at REAL, completed_at REAL, code TEXT, effect TEXT NOT NULL);
                CREATE INDEX IF NOT EXISTS operation_app_order ON operations(app_id, sequence);
                CREATE INDEX IF NOT EXISTS operations_active_app_order ON operations(app_id, sequence)
                    WHERE state IN ('QUEUED','RUNNING');
                CREATE INDEX IF NOT EXISTS operations_pending_connection ON operations(connection_id, state, app_id)
                    WHERE state='QUEUED' OR state='RUNNING';
                CREATE INDEX IF NOT EXISTS apps_owner_order ON apps(owner, app_id);
                CREATE INDEX IF NOT EXISTS apps_shared_ready_order ON apps(app_id, owner)
                    WHERE mode IN ('read', 'control') AND state = 'READY';
                CREATE TABLE IF NOT EXISTS operation_bindings (
                    operation_id TEXT PRIMARY KEY, binding TEXT NOT NULL,
                    dispatch TEXT NOT NULL, application TEXT
                ) WITHOUT ROWID;
                CREATE TRIGGER IF NOT EXISTS prune_operation_binding
                    AFTER DELETE ON operations BEGIN
                        DELETE FROM operation_bindings WHERE operation_id=OLD.operation_id;
                    END;
                CREATE TABLE IF NOT EXISTS operation_independent_evidence (
                    operation_id TEXT PRIMARY KEY, evidence TEXT NOT NULL
                ) WITHOUT ROWID;
                CREATE TRIGGER IF NOT EXISTS prune_operation_independent_evidence
                    AFTER DELETE ON operations BEGIN
                        DELETE FROM operation_independent_evidence WHERE operation_id=OLD.operation_id;
                    END;
                CREATE TABLE IF NOT EXISTS meta_clockversion (version TEXT PRIMARY KEY);
            """)
            db.execute("BEGIN IMMEDIATE")
            if check_admission is not None:
                check_admission()
            clock_versions = [row["version"] for row in db.execute("SELECT version FROM meta_clockversion")]
            require(clock_versions in ([], ["monotonic-v1"]),
                    "CLOCK_VERSION_MISMATCH", "The coordination deadline version is unsupported.")
            if not clock_versions:
                # Old queued tickets used UTC epoch deadlines. Never reinterpret them
                # as monotonic deadlines and accidentally dispatch expired work.
                affected = db.execute("SELECT DISTINCT app_id FROM operations WHERE state='QUEUED'").fetchall()
                for row in affected:
                    app_id = row["app_id"]
                    cancelled = self._cancel_queued(db, "app_id=?", (app_id,), "DEADLINE_CLOCK_MIGRATED")
                    self._prune(db, app_id, [op["operation_id"] for op in cancelled])
                db.execute("INSERT INTO meta_clockversion VALUES('monotonic-v1')")
            db.execute(f"""CREATE INDEX IF NOT EXISTS connections_active_session
                           ON connections({CONNECTION_SESSION_SQL}, connection_id)
                           WHERE active = 1""")
            db.execute("""CREATE INDEX IF NOT EXISTS apps_shared_ready_owner_order
                          ON apps(owner, app_id)
                          WHERE mode IN ('read', 'control') AND state = 'READY'""")
            self._ensure_retirement_index(db)
            # Observe FIFO claims even from older routers using this same database.
            # Receipt retention and cancelled requests must not rewind a frame sequence.
            db.execute("""CREATE TABLE IF NOT EXISTS app_frame_sequences (
                              app_id TEXT PRIMARY KEY, sequence INTEGER NOT NULL
                          ) WITHOUT ROWID""")
            db.execute("""CREATE TRIGGER IF NOT EXISTS app_frame_sequence_claim
                          AFTER UPDATE OF state ON operations
                          WHEN OLD.state='QUEUED' AND NEW.state='RUNNING'
                          BEGIN
                              INSERT INTO app_frame_sequences VALUES(NEW.app_id, NEW.sequence)
                              ON CONFLICT(app_id) DO UPDATE SET sequence=excluded.sequence;
                          END""")
            encoded = self._encoded_identity()
            previous = db.execute("SELECT identity,active FROM connections WHERE connection_id=?",
                                  (connection_id,)).fetchone()
            require(previous is None or (previous["identity"] == encoded and previous["active"]),
                    "CONNECTION_CONFLICT", "Connection identity cannot be reused.")
            if check_admission is not None:
                check_admission()
            if record_registration_attempt is not None:
                record_registration_attempt(self)
            db.execute("INSERT OR IGNORE INTO connections VALUES(?,?,1,?)", (connection_id, encoded, time()))

    def _encoded_identity(self):
        return json.dumps(self.identity, sort_keys=True, separators=(",", ":"))

    @staticmethod
    def _ensure_retirement_index(db):
        # Install and populate the derived index in the caller's write transaction.
        # Keep the positional apps INSERT and the older named index usable by old writers.
        db.execute("""CREATE INDEX IF NOT EXISTS apps_unsettled_owner_order ON apps(owner,app_id)
                      WHERE state <> 'CLOSED' AND state <> 'OWNER_LOST'""")
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='active_owned_apps'").fetchone():
            return
        db.execute("""CREATE INDEX apps_unclosed_owner_order ON apps(owner,app_id)
                      WHERE state<>'CLOSED'""")
        db.execute("""CREATE TABLE active_owned_apps (
                          owner TEXT NOT NULL, app_id TEXT NOT NULL, PRIMARY KEY(owner,app_id)
                      ) WITHOUT ROWID""")
        db.execute("""INSERT OR IGNORE INTO active_owned_apps
                      SELECT apps.owner, apps.app_id
                      FROM operations INDEXED BY operations_active_app_order CROSS JOIN apps
                      WHERE operations.state IN ('QUEUED','RUNNING') AND apps.app_id=operations.app_id""")
        db.execute("""CREATE TRIGGER active_owned_apps_insert AFTER INSERT ON operations
                      WHEN NEW.state IN ('QUEUED','RUNNING')
                      BEGIN
                          INSERT OR IGNORE INTO active_owned_apps
                          SELECT owner,app_id FROM apps WHERE app_id=NEW.app_id;
                      END""")
        db.execute("""CREATE TRIGGER active_owned_apps_state AFTER UPDATE OF state ON operations
                      WHEN (OLD.state IN ('QUEUED','RUNNING')) <> (NEW.state IN ('QUEUED','RUNNING'))
                      BEGIN
                          INSERT OR IGNORE INTO active_owned_apps
                          SELECT owner,app_id FROM apps
                          WHERE app_id=NEW.app_id AND NEW.state IN ('QUEUED','RUNNING');
                          DELETE FROM active_owned_apps
                          WHERE (owner,app_id)=(SELECT owner,app_id FROM apps WHERE app_id=OLD.app_id)
                            AND NEW.state NOT IN ('QUEUED','RUNNING')
                            AND NOT EXISTS (SELECT 1 FROM operations WHERE app_id=OLD.app_id
                                            AND state IN ('QUEUED','RUNNING'));
                      END""")
        db.execute("""CREATE TRIGGER active_owned_apps_delete AFTER DELETE ON operations
                      WHEN OLD.state IN ('QUEUED','RUNNING')
                      BEGIN
                          DELETE FROM active_owned_apps
                          WHERE (owner,app_id)=(SELECT owner,app_id FROM apps WHERE app_id=OLD.app_id)
                            AND NOT EXISTS (SELECT 1 FROM operations WHERE app_id=OLD.app_id
                                            AND state IN ('QUEUED','RUNNING'));
                      END""")

    @contextmanager
    def _transaction(self, timeout=5, *, write=True, existing_only=False):
        database = self.path
        if existing_only:
            mode = "rw" if write else "ro"
            database = f"{self.path.as_uri()}?mode={mode}"
        db = sqlite3.connect(database, timeout=timeout, isolation_level=None, uri=existing_only)
        db.row_factory = sqlite3.Row
        try:
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def _connection_live(self, db, connection_id):
        row = db.execute("SELECT identity,active FROM connections WHERE connection_id=?", (connection_id,)).fetchone()
        if row is None or not row["active"]:
            return False
        if connection_id == self.connection_id and (
                row["active"] != 1 or row["identity"] != self._encoded_identity()):
            return False
        try:
            return bool(self.is_live(json.loads(row["identity"])))
        except Exception:
            return False

    def _current(self, db):
        require(self._connection_live(db, self.connection_id), "CONNECTION_CLOSED", "Connection is unavailable.")

    def _row(self, db, app_id):
        row = db.execute("SELECT * FROM apps WHERE app_id=?", (app_id,)).fetchone()
        require(row is not None, "UNKNOWN_APP", "Unknown managed app ID.")
        return row

    def _record(self, row):
        return json.loads(row["record"]) | {
            "app_id": row["app_id"], "owner_connection_id": row["owner"],
            "share_mode": row["mode"], "state": row["state"],
        }

    def _authorize(self, db, app_id, control=False, owner=False):
        self._current(db)
        row = self._row(db, app_id)
        if row["owner"] == self.connection_id:
            mode = "owner"
        else:
            member = db.execute("SELECT mode FROM participants WHERE app_id=? AND connection_id=?",
                                (app_id, self.connection_id)).fetchone()
            require(member is not None, "NOT_ATTACHED", "Attach through an owner-enabled share first.")
            mode = member["mode"]
        require(not owner or mode == "owner", "OWNER_REQUIRED", "Only the process owner may perform this operation.")
        require(not control or mode in {"owner", "control"}, "CONTROL_REQUIRED", "Shared control was not granted.")
        return row, mode

    def _cancel_queued(self, db, where, params, code):
        condition = " WHERE state='QUEUED' AND " + where
        rows = db.execute("SELECT app_id,operation_id FROM operations" + condition, params).fetchall()
        if rows:
            db.execute("UPDATE operations SET state='CANCELLED',completed_at=?,code=?" + condition,
                       (time(), code, *params))
        return rows

    def _apply_app_state(self, db, row, state):
        app_id, owner = row["app_id"], row["owner"]
        if state != row["state"]:
            db.execute("UPDATE apps SET state=? WHERE app_id=?", (state, app_id))
        if state in {"OUTCOME_UNKNOWN", "TRANSPORT_LOST"}:
            return self._cancel_queued(db, "app_id=? AND (tool<>'mss_close_app' OR connection_id<>?)",
                                       (app_id, owner), state)
        if state != "READY":
            return self._cancel_queued(db, "app_id=?", (app_id,), state)
        return ()

    def _quarantine_unknown(self, db, app_id):
        row = self._row(db, app_id)
        if row["state"] in {"CLOSED", "OWNER_LOST"}:
            state = row["state"]
        else:
            state = "OUTCOME_UNKNOWN" if self._connection_live(db, row["owner"]) else "OWNER_LOST"
        return self._apply_app_state(db, row, state)

    def _sweep(self, db, app_id, *, observed_operation_id=None):
        row = self._row(db, app_id)
        retained = set()
        now = time()
        state = row["state"]
        active = db.execute("SELECT * FROM operations WHERE app_id=? AND state IN ('QUEUED','RUNNING')",
                            (app_id,)).fetchall()
        # Settled closed records cannot change from an owner liveness sample.
        owner_live = (state != "CLOSED" or bool(active)) and self._connection_live(db, row["owner"])
        if not owner_live and state != "CLOSED":
            state = "OWNER_LOST"
        for op in active:
            if (op["state"] == "QUEUED" and op["tool"] == "mss_transfer_fragment"
                    and op["connection_id"] != row["owner"]):
                # A previous router could enqueue this operation for a participant.
                db.execute("UPDATE operations SET state='CANCELLED',completed_at=?,code='OWNER_REQUIRED' "
                           "WHERE operation_id=?", (now, op["operation_id"]))
                retained.add(op["operation_id"])
                continue
            live = owner_live if op["connection_id"] == row["owner"] else self._connection_live(db, op["connection_id"])
            if op["state"] == "RUNNING" and not live:
                db.execute("UPDATE operations SET state='OUTCOME_UNKNOWN',completed_at=?,code='CALLER_LOST',"
                           "effect='OUTCOME_UNKNOWN' WHERE operation_id=?", (now, op["operation_id"]))
                retained.add(op["operation_id"])
                if state not in {"CLOSED", "OWNER_LOST"}:
                    state = "OUTCOME_UNKNOWN"
            elif op["state"] == "QUEUED" and (not live or monotonic() >= op["deadline"]):
                db.execute("UPDATE operations SET state='CANCELLED',completed_at=?,code=? WHERE operation_id=?",
                           (now, "DEADLINE_EXPIRED" if live else "CALLER_LOST", op["operation_id"]))
                retained.add(op["operation_id"])
        retained.update(op["operation_id"] for op in self._apply_app_state(db, row, state))
        if observed_operation_id is not None:
            observed = self._operation(db, observed_operation_id)
            if observed["state"] in TERMINAL:
                retained.add(observed_operation_id)
        self._prune(db, app_id, retained)
        return retained

    def _prune(self, db, app_id, retain_ids=()):
        # Keep the receipts produced or observed by this transaction within the existing cap.
        # The first overflow sequence is a cutoff. At the cap there is no row to delete.
        retain_ids = tuple(retain_ids)
        require(len(retain_ids) <= TERMINAL_RECEIPT_LIMIT,
                "COORDINATION_UNAVAILABLE", "Receipt retention capacity exceeded.")
        terminal = "app_id=? AND " + TERMINAL_RECEIPT_FILTER_SQL
        if retain_ids:
            terminal += " AND operation_id NOT IN (" + ",".join("?" for _ in retain_ids) + ")"
        params = (app_id, *retain_ids)
        cutoff = db.execute("SELECT sequence FROM operations WHERE " + terminal
                            + " ORDER BY sequence DESC LIMIT 1 OFFSET ?",
                            (*params, TERMINAL_RECEIPT_LIMIT - len(retain_ids))).fetchone()
        if cutoff is not None:
            db.execute("DELETE FROM operations WHERE " + terminal + " AND sequence <= ?",
                       (*params, cutoff["sequence"]))

    def publish(self, app_id, record, *, before_insert=None):
        require(isinstance(app_id, str) and re.fullmatch(r"app_[a-zA-Z0-9_-]{1,128}", app_id),
                "INVALID_ARGUMENT", "Invalid managed app ID.")
        require(isinstance(record, dict), "INVALID_ARGUMENT", "Expected an app record.")
        # Only admitted metadata fields can enter the shared coordination database.
        allowed = {"app_id", "profile", "state", "pid", "app", "build_id", "app_sha256",
                   "app_birth_utc", "artifact_dir", "launcher_receipt", "directory", "windows_session",
                   "app_image", "app_birth", "remote_sha256", "makepad_revision", "windows_session_id",
                   "os_identity", "identity", "native_tools", "launch_policy", "remote_endpoint_sha256",
                   "profile_sha256", "launch_mode"}
        require(set(record) <= allowed, "INVALID_ARGUMENT", "Only process metadata may be published.")
        require(record.get("launch_mode", "hidden") in ("hidden", "visible"),
                "INVALID_ARGUMENT", "Invalid managed app launch mode.")
        encoded = json.dumps(record, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        with self._transaction() as db:
            self._current(db)
            require(db.execute("SELECT 1 FROM apps WHERE app_id=?", (app_id,)).fetchone() is None,
                    "APP_EXISTS", "An app ID cannot be republished or taken over.")
            if before_insert is not None:
                before_insert()
            db.execute("INSERT INTO apps VALUES(?,?,?,'private',?)",
                       (app_id, self.connection_id, encoded, record.get("state", "READY")))
            return self._record(self._row(db, app_id))

    def app(self, app_id, *, require_access=False, timeout=5):
        with self._transaction(timeout=timeout) as db:
            if require_access:
                self._authorize(db, app_id)
            else:
                self._current(db)
            self._sweep(db, app_id)
            return self._record(self._row(db, app_id))

    @staticmethod
    def _frame_sequence(db, app_id):
        row = db.execute("SELECT sequence FROM app_frame_sequences WHERE app_id=?", (app_id,)).fetchone()
        return row["sequence"] if row is not None else 0

    def frame_sequence(self, app_id, *, timeout=0.25):
        # Sample state with no sweep, pruning or write reservation.
        with self._transaction(timeout=timeout, write=False) as db:
            row, mode = self._authorize(db, app_id)
            if (mode not in {"owner", "control"} or row["state"] != "READY"
                    or not self._connection_live(db, row["owner"])):
                return None
            running = db.execute("SELECT 1 FROM operations WHERE app_id=? AND state='RUNNING'",
                                 (app_id,)).fetchone()
            return None if running else self._frame_sequence(db, app_id)

    def owned_app_snapshot(self, app_id):
        # Read persisted publication state without sweeping an unverified record.
        with self._transaction(write=False) as db:
            row, _ = self._authorize(db, app_id, owner=True)
            return self._record(row)

    def _instance_candidates(self, db, *, shared_ready_only):
        parameters = {"connection_id": self.connection_id, "windows_session": self.identity["windows_session"]}
        current_session = f"connections.active = 1 AND ({CONNECTION_SESSION_SQL}) = :windows_session"
        many_owners = db.execute(f"""
            SELECT 1 FROM connections INDEXED BY connections_active_session
            WHERE {current_session} LIMIT 1 OFFSET :owner_limit
        """, parameters | {"owner_limit": DISCOVERY_OWNER_LOOKUP_LIMIT}).fetchone() is not None
        # A bounded session-first join skips foreign shares. With more registrations,
        # visit ready shares first so idle registrations cannot dominate the query.
        if many_owners:
            tables = "apps INDEXED BY apps_shared_ready_order CROSS JOIN connections"
        else:
            tables = ("connections INDEXED BY connections_active_session "
                      "CROSS JOIN apps INDEXED BY apps_shared_ready_owner_order")
        shared = f"""
            SELECT apps.app_id, apps.owner, 1 AS needs_sweep
            FROM {tables} ON apps.owner = connections.connection_id
            WHERE {current_session} AND apps.mode IN ('read', 'control') AND apps.state = 'READY'
        """
        if shared_ready_only:
            query = shared
        else:
            parameters["terminal_limit"] = TERMINAL_RECEIPT_LIMIT
            query = f"""
                SELECT app_id, owner, CASE
                    WHEN apps.state NOT IN ('CLOSED','OWNER_LOST') THEN 1
                    WHEN EXISTS(
                        SELECT 1 FROM operations
                        WHERE operations.app_id=apps.app_id AND state IN ('QUEUED','RUNNING')
                    ) THEN 1
                    ELSE EXISTS(
                        SELECT 1 FROM operations
                        WHERE operations.app_id=apps.app_id AND {TERMINAL_RECEIPT_FILTER_SQL}
                        LIMIT 1 OFFSET :terminal_limit
                    )
                END AS needs_sweep
                FROM apps WHERE owner = :connection_id
                UNION ALL
            """ + shared + " AND apps.owner <> :connection_id"
        candidates = db.execute(query + " ORDER BY app_id", parameters)
        for row in candidates:
            yield row["app_id"], row["owner"] == self.connection_id, row["needs_sweep"]

    def _list_and_sweep_instances(self, db, *, shared_ready_only, fields):
        self._current(db)
        # Keep only IDs and flags from this snapshot while individual sweeps update rows.
        candidates = list(self._instance_candidates(db, shared_ready_only=shared_ready_only))
        visible = []
        for app_id, owned, needs_sweep in candidates:
            if needs_sweep:
                self._sweep(db, app_id)
            row = self._row(db, app_id)
            if row["state"] == "READY" or (owned and not shared_ready_only):
                record = self._record(row)
                visible.append(record if fields is None else {key: record.get(key) for key in fields})
        return visible

    def list_instances(self, *, shared_ready_only=False, fields=None):
        # Empty discovery needs no writes. If upgrading the read snapshot
        # fails, rollback the database-only sweep and recheck from scratch.
        try:
            with self._transaction(write=False) as db:
                return self._list_and_sweep_instances(db, shared_ready_only=shared_ready_only, fields=fields)
        except sqlite3.OperationalError as error:
            code = getattr(error, "sqlite_errorcode", 0)
            if code & 0xFF != sqlite3.SQLITE_BUSY:
                raise
        with self._transaction() as db:
            return self._list_and_sweep_instances(db, shared_ready_only=shared_ready_only, fields=fields)

    def share(self, app_id, mode, *, before_change=None, record_change_attempt=None):
        require(mode in {"read", "control", "private"}, "INVALID_ARGUMENT", "Share mode must be read, control or private.")
        with self._transaction() as db:
            if before_change is not None:
                before_change()
            self._authorize(db, app_id, owner=True)
            retained = self._sweep(db, app_id)
            require(self._row(db, app_id)["state"] == "READY", "APP_UNAVAILABLE", "Only a live ready app can be shared.")
            if before_change is not None:
                before_change()
            if record_change_attempt is not None:
                record_change_attempt()
            db.execute("UPDATE apps SET mode=? WHERE app_id=?", (mode, app_id))
            if mode == "private":
                db.execute("DELETE FROM participants WHERE app_id=?", (app_id,))
            else:
                db.execute("UPDATE participants SET mode=? WHERE app_id=?", (mode, app_id))
            if mode != "control":
                code = "SHARE_REVOKED" if mode == "private" else "CONTROL_REVOKED"
                cancelled = self._cancel_queued(db, "app_id=? AND connection_id<>?", (app_id, self.connection_id), code)
                if cancelled:
                    retained.update(op["operation_id"] for op in cancelled)
                    self._prune(db, app_id, retained)
            return self._record(self._row(db, app_id))

    def attach(self, app_id, *, fresh=False):
        created = False
        try:
            with self._transaction() as db:
                self._current(db)
                row = self._row(db, app_id)
                require(row["owner"] != self.connection_id, "ALREADY_OWNER", "The owner does not need to attach.")
                require(row["mode"] in {"read", "control"}, "SHARE_DISABLED", "The owner has not shared this app.")
                owner = db.execute("SELECT identity FROM connections WHERE connection_id=?", (row["owner"],)).fetchone()
                require(owner is not None and json.loads(owner["identity"])["windows_session"] == self.identity["windows_session"],
                        "SESSION_MISMATCH", "Shared attachment requires the same Windows session.")
                self._sweep(db, app_id)
                require(self._row(db, app_id)["state"] == "READY", "APP_UNAVAILABLE", "The app owner or channel is unavailable.")
                if fresh:
                    existing = db.execute("SELECT 1 FROM participants WHERE app_id=? AND connection_id=?",
                                          (app_id, self.connection_id)).fetchone()
                    require(existing is None, "ALREADY_ATTACHED", "This connection already has membership.")
                db.execute("INSERT INTO participants VALUES(?,?,?) ON CONFLICT(app_id,connection_id) DO UPDATE SET mode=excluded.mode",
                           (app_id, self.connection_id, row["mode"]))
                created = fresh
                return {"app_id": app_id, "connection_id": self.connection_id, "mode": row["mode"]}
        except sqlite3.Error as error:
            if created:
                raise AttachmentAdmissionFailure("Coordination failed during attachment admission.") from error
            raise

    def detach(self, app_id, *, timeout=5):
        with self._transaction(timeout=timeout) as db:
            row, _ = self._authorize(db, app_id)
            require(row["owner"] != self.connection_id, "OWNER_CANNOT_DETACH", "The process owner must close its own app.")
            db.execute("DELETE FROM participants WHERE app_id=? AND connection_id=?", (app_id, self.connection_id))
            cancelled = self._cancel_queued(db, "app_id=? AND connection_id=?", (app_id, self.connection_id), "DETACHED")
            if cancelled:
                self._prune(db, app_id, [op["operation_id"] for op in cancelled])
            return {"app_id": app_id, "connection_id": self.connection_id, "state": "DETACHED"}

    def attachment_membership(self, app_id):
        with self._transaction(timeout=0.25, write=False) as db:
            _, mode = self._authorize(db, app_id)
            require(mode in {"read", "control"}, "OWNER_CANNOT_DETACH",
                    "Only an attached participant can release membership.")

    def participants(self, app_id, *, owner=False, limit=None, after_connection_id=None):
        require(limit is None or type(limit) is int and 1 <= limit <= MAX_PARTICIPANT_PAGE,
                "INVALID_ARGUMENT", f"limit must be an integer from 1 to {MAX_PARTICIPANT_PAGE}.")
        require(after_connection_id is None or (
                    limit is not None and isinstance(after_connection_id, str)
                    and 1 <= len(after_connection_id) <= MAX_PARTICIPANT_CURSOR_LENGTH
                    and "\0" not in after_connection_id),
                "INVALID_ARGUMENT", "after_connection_id requires limit and a valid connection ID cursor.")
        size = MAX_PARTICIPANT_PAGE if limit is None else limit
        with self._transaction(write=False) as db:
            row, _ = self._authorize(db, app_id, owner=owner)
            query = "SELECT connection_id, mode FROM participants WHERE app_id=?"
            params = (app_id,)
            if after_connection_id is not None:
                query += " AND connection_id>?"
                params += (after_connection_id,)
            rows = db.execute(query + " ORDER BY connection_id LIMIT ?", (*params, size + 1)).fetchall()
            more = len(rows) > size
            require(limit is not None or not more, "ROSTER_PAGE_REQUIRED",
                    "Use limit and the returned next_after_connection_id to read this participant roster.")
            members = [{"connection_id": row["owner"], "mode": "owner", "owner": True,
                        "live": self._connection_live(db, row["owner"])}]
            members.extend({"connection_id": part["connection_id"], "mode": part["mode"], "owner": False,
                            "live": self._connection_live(db, part["connection_id"])} for part in rows[:size])
            result = {"app_id": app_id, "owner_connection_id": row["owner"], "share_mode": row["mode"],
                      "participants": members}
            if limit is not None:
                result["next_after_connection_id"] = rows[size - 1]["connection_id"] if more else None
            return result

    def permission(self, app_id, control=False, owner=False, *, timeout=5):
        with self._transaction(timeout=timeout) as db:
            _, mode = self._authorize(db, app_id, control=control, owner=owner)
            self._sweep(db, app_id)
            row = self._row(db, app_id)
            if control:
                require(row["state"] == "READY", row["state"] if row["state"] == "OUTCOME_UNKNOWN" else "APP_UNAVAILABLE",
                        "The managed app is not ready for mutations.")
            return mode

    def require_observation_access(self, app_id, *, allow_closed=False, timeout=0.25):
        """Read current participant authority and app state without modifying the journal."""
        with self._transaction(timeout=timeout, write=False) as db:
            row, mode = self._authorize(db, app_id)
            require(mode in {"read", "control"} and row["mode"] in {"read", "control"},
                    "NOT_ATTACHED", "The app is no longer shared with this connection.")
            if row["state"] == "CLOSED":
                require(allow_closed, "CLOSED", "The owner closed this application.")
                return "CLOSED", False
            require(row["state"] != "OWNER_LOST" and self._connection_live(db, row["owner"]),
                    "OWNER_LOST", "The process owner disconnected.")
            require(row["state"] in {"READY", "OUTCOME_UNKNOWN"},
                    "APP_UNAVAILABLE", "The app is no longer available for observation.")
            return row["state"], mode == row["mode"] == "control" and row["state"] == "READY"

    def update_state(self, app_id, state):
        require(state in {"STARTING", "READY", "CLOSED", "OUTCOME_UNKNOWN", "TRANSPORT_LOST", "CLEANUP_PENDING", "OWNER_LOST"},
                "INVALID_ARGUMENT", "Invalid managed app state.")
        with self._transaction() as db:
            row, _ = self._authorize(db, app_id, owner=True)
            require(not (row["state"] in {"CLOSED", "OUTCOME_UNKNOWN", "OWNER_LOST"} and state == "READY"),
                    "RECOVERY_REQUIRED", "A terminal or quarantined instance cannot be silently reopened.")
            cancelled = self._apply_app_state(db, row, state)
            if cancelled:
                self._prune(db, app_id, [op["operation_id"] for op in cancelled])
            return self._record(self._row(db, app_id))

    def _active_registration_matches(self, db, identity, *, allow_missing=False):
        row = db.execute("SELECT identity,active FROM connections WHERE connection_id=?",
                         (self.connection_id,)).fetchone()
        if row is None:
            require(allow_missing, "CONNECTION_CONFLICT", "The registered connection is missing.")
            return False
        require(row["identity"] == identity and row["active"] in (0, 1),
                "CONNECTION_CONFLICT", "The observed registration does not match this connection.")
        return bool(row["active"])

    def retire_unconfirmed_registration(self, *, timeout=0.25):
        """Observe an attempted registration without creating or initializing a database."""
        deadline = monotonic() + timeout
        identity = self._encoded_identity()
        with self._transaction(timeout=timeout, write=False, existing_only=True) as db:
            if not self._active_registration_matches(db, identity, allow_missing=True):
                return
        with self._transaction(timeout=max(0, deadline - monotonic()), existing_only=True) as db:
            if self._active_registration_matches(db, identity, allow_missing=True):
                db.execute("UPDATE connections SET active=0 WHERE connection_id=? AND identity=? AND active=1",
                           (self.connection_id, identity))

    def retire_connection(self):
        identity = self._encoded_identity()
        with self._transaction(existing_only=True) as db:
            if self._active_registration_matches(db, identity):
                retired = db.execute("UPDATE connections SET active=0 WHERE connection_id=? AND identity=? AND active=1",
                                     (self.connection_id, identity))
                require(retired.rowcount == 1, "CONNECTION_CONFLICT", "Connection retirement was not recorded.")
            affected = db.execute("""
                SELECT app_id FROM apps INDEXED BY apps_unsettled_owner_order
                WHERE owner = ? AND state <> 'CLOSED' AND state <> 'OWNER_LOST'
                UNION
                SELECT app_id FROM active_owned_apps WHERE owner = ?
                UNION
                SELECT app_id FROM operations WHERE connection_id = ? AND (state='QUEUED' OR state='RUNNING')
            """, (self.connection_id,) * 3).fetchall()
            for row in affected:
                self._sweep(db, row["app_id"])
            db.execute("DELETE FROM participants WHERE connection_id=?", (self.connection_id,))

    def retirement_confirmed(self, *, timeout):
        """Observe the exact retired connection after a possibly committed retirement."""
        connection = self.connection_id
        with self._transaction(timeout=timeout, write=False, existing_only=True) as db:
            return bool(db.execute("""
                SELECT EXISTS(SELECT 1 FROM connections WHERE connection_id=? AND identity=? AND active=0)
                AND NOT EXISTS(SELECT 1 FROM participants WHERE connection_id=?)
                AND NOT EXISTS(SELECT 1 FROM operations WHERE connection_id=? AND state IN ('QUEUED','RUNNING'))
                AND NOT EXISTS(SELECT 1 FROM apps INDEXED BY apps_unsettled_owner_order
                               WHERE owner=? AND state <> 'CLOSED' AND state <> 'OWNER_LOST')
            """, (connection, self._encoded_identity(), connection, connection, connection)).fetchone()[0])

    def cancel_pending(self, *, timeout=5):
        """Stop waiting work at EOF while retaining authority for owner cleanup.

        Running tickets require the request worker to reconcile dispatch. Close tickets
        remain available to the process owner until retire_connection is called.
        """
        with self._transaction(timeout) as db:
            self._current(db)
            cancelled = self._cancel_queued(db, "connection_id=? AND tool<>'mss_close_app'",
                                            (self.connection_id,), "CONNECTION_CLOSING")
            by_app = {}
            for op in cancelled:
                by_app.setdefault(op["app_id"], []).append(op["operation_id"])
            for app_id, operation_ids in by_app.items():
                self._prune(db, app_id, operation_ids)
            return {"connection_id": self.connection_id, "cancelled": len(cancelled)}

    def _operation(self, db, operation_id):
        row = db.execute("SELECT * FROM operations WHERE operation_id=?", (operation_id,)).fetchone()
        require(row is not None, "UNKNOWN_OPERATION", "Unknown operation ID.")
        return dict(row) | {"deadline_clock": "monotonic"}

    def enqueue(self, app_id, tool, timeout_ms=10000, *, deadline=None, target=None):
        require(tool in MUTATIONS, "INVALID_ARGUMENT", "Only supported GUI mutations may enter this queue.")
        require(type(timeout_ms) is int and 1 <= timeout_ms <= 60000, "INVALID_ARGUMENT", "Invalid queue deadline.")
        timeout = timeout_ms / 1000
        now = monotonic()
        if deadline is None:
            deadline = now + timeout
        else:
            deadline = min(deadline, now + timeout)
            timeout = deadline - now
            require(timeout > 0, "DEADLINE_EXPIRED", "The queue deadline expired before admission.")
        attempted = None
        try:
            with self._transaction(timeout=min(5, timeout)) as db:
                closing = tool == "mss_close_app"
                owner_only = tool in OWNER_ONLY_MUTATIONS
                row, _ = self._authorize(db, app_id, control=not owner_only, owner=owner_only)
                self._sweep(db, app_id)
                state = self._row(db, app_id)["state"]
                require(state == "READY" or closing and state in {"OUTCOME_UNKNOWN", "TRANSPORT_LOST"},
                        state if state == "OUTCOME_UNKNOWN" else "APP_UNAVAILABLE", "The app cannot accept mutations.")
                count = db.execute("SELECT count(*) FROM operations WHERE app_id=? AND state='QUEUED'", (app_id,)).fetchone()[0]
                require(count < self.queue_limit, "QUEUE_FULL", "The app's pending queue is full.")
                operation_id = "op_" + uuid4().hex
                now = time()
                require(monotonic() < deadline, "DEADLINE_EXPIRED", "The queue deadline expired before admission.")
                cursor = db.execute(
                    "INSERT INTO operations(operation_id,app_id,connection_id,tool,state,queued_at,deadline,effect) "
                    "VALUES(?,?,?,?,'QUEUED',?,?,'NOT_VERIFIED')",
                    (operation_id, app_id, self.connection_id, tool, now, deadline))
                attempted = (operation_id, cursor.lastrowid)
                record = self._record(row)
                identity = record.get("identity") or {}
                binding = {key: record[key] for key in ("profile", "pid", "app_birth_utc",
                           "app_sha256", "windows_session_id") if record.get(key) is not None}
                if identity.get("session_id") is not None:
                    binding["session_id"] = identity["session_id"]
                if target:
                    binding["target"] = target
                db.execute("INSERT INTO operation_bindings VALUES(?,?,'NOT_DISPATCHED',NULL)",
                           (operation_id, json.dumps(binding, allow_nan=False)))
                return self._operation(db, operation_id)
        except sqlite3.Error as error:
            if attempted is None:
                raise
            operation_id, attempted_sequence = attempted
            try:
                receipt = self._cancel_unconfirmed_admission(operation_id, app_id, tool)
            except sqlite3.Error:
                raise AdmissionFailure(operation_id, attempted_sequence, None, reconciliation_failed=True) from error
            raise AdmissionFailure(operation_id, attempted_sequence, receipt) from error

    def reconcile_close_admission(self, operation_id, app_id, *, timeout):
        """Settle an exact uncertain owner close insertion without claiming it."""
        return self._cancel_unconfirmed_admission(operation_id, app_id, "mss_close_app",
                                                  timeout=timeout, verify_close=True)

    def _cancel_unconfirmed_admission(self, operation_id, app_id, tool, *, timeout=0.25, verify_close=False):
        with self._transaction(timeout=timeout) as db:
            row = db.execute("SELECT state,deadline,app_id,connection_id,tool FROM operations WHERE operation_id=?",
                             (operation_id,)).fetchone()
            if row is None:
                return None
            matches = (row["app_id"], row["connection_id"], row["tool"]) == (app_id, self.connection_id, tool)
            if verify_close:
                require(matches, "UNKNOWN_OPERATION", "The attempted close ticket identity changed.")
                self._authorize(db, app_id, owner=True)
                require(row["state"] != "RUNNING", "CANNOT_CANCEL", "A running close cannot be reconciled as admission.")
                if row["state"] in TERMINAL:
                    return self._operation(db, operation_id)
            if not matches or row["state"] not in {"QUEUED", "CANCELLED"}:
                return None
            if row["state"] == "QUEUED":
                code = "DEADLINE_EXPIRED" if monotonic() >= row["deadline"] else "COORDINATION_UNAVAILABLE"
                db.execute("UPDATE operations SET state='CANCELLED',completed_at=?,code=?,"
                           "effect='NOT_APPLIED' WHERE operation_id=?", (time(), code, operation_id))
                self._prune(db, app_id, (operation_id,))
            return self._operation(db, operation_id)

    def wait_turn(self, operation_id, *, stop_requested=None, admission=None, if_frame_sequence=None):
        """Wait in ticket order using the original deadline and rechecking the stored ticket."""
        op = admission
        if op is None:
            # Without an admitted receipt there is no known budget for the first read.
            with closing(sqlite3.connect(self.path, timeout=0)) as reader:
                reader.row_factory = sqlite3.Row
                op = self._operation(reader, operation_id)
        require(op["operation_id"] == operation_id and op["connection_id"] == self.connection_id,
                "OPERATION_OWNER_REQUIRED", "Only the submitting connection may dispatch its exact ticket.")
        deadline = op["deadline"]
        can_stop = stop_requested is not None and op["tool"] != "mss_close_app"
        poll_interval = 0.01

        while True:
            lock_budget = max(0, min(5, deadline - monotonic()))
            if can_stop and stop_requested():
                lock_budget = min(lock_budget, 0.25)
            with self._transaction(timeout=lock_budget) as db:
                op = self._operation(db, operation_id)
                require(op["connection_id"] == self.connection_id, "OPERATION_OWNER_REQUIRED", "Only the submitting connection may dispatch.")
                require(admission is None or all(op[key] == admission[key] for key in
                        ("app_id", "tool", "sequence", "deadline")),
                        "OPERATION_IDENTITY_UNVERIFIED", "Admitted operation does not match its stored ticket.")
                retained = self._sweep(db, op["app_id"], observed_operation_id=operation_id)
                op = self._operation(db, operation_id)
                if op["state"] != "QUEUED":
                    return op
                # Membership may have been revoked after the request was queued.
                owner_only = op["tool"] in OWNER_ONLY_MUTATIONS
                self._authorize(db, op["app_id"], control=not owner_only, owner=owner_only)
                head = db.execute("SELECT operation_id FROM operations WHERE app_id=? AND state IN ('QUEUED','RUNNING') "
                                  "ORDER BY sequence LIMIT 1", (op["app_id"],)).fetchone()
                cancel_code = None
                if monotonic() >= op["deadline"]:
                    cancel_code = "DEADLINE_EXPIRED"
                elif can_stop and op["tool"] != "mss_close_app" and stop_requested():
                    cancel_code = "CONNECTION_CLOSING"
                is_head = head["operation_id"] == operation_id
                if (cancel_code is None and is_head and if_frame_sequence is not None
                        and self._frame_sequence(db, op["app_id"]) != if_frame_sequence):
                    cancel_code = "STALE_FRAME"
                if cancel_code is not None:
                    self._cancel_queued(db, "operation_id=? AND connection_id=? AND tool=?",
                                        (operation_id, self.connection_id, op["tool"]), cancel_code)
                    retained.add(operation_id)
                    self._prune(db, op["app_id"], retained)
                    return self._operation(db, operation_id)
                if is_head:
                    db.execute("UPDATE operations SET state='RUNNING',started_at=? WHERE operation_id=?", (time(), operation_id))
                    return self._operation(db, operation_id)
            sleep(max(0, min(poll_interval, op["deadline"] - monotonic())))
            poll_interval = min(0.04, 2 * poll_interval)

    def mark_operation_dispatch(self, operation_id, *, deadline):
        """Fence the first possible dispatch before any side effect is attempted."""
        with self._transaction(timeout=max(0, min(0.25, deadline - monotonic()))) as db:
            op = self._operation(db, operation_id)
            require(op["connection_id"] == self.connection_id, "OPERATION_OWNER_REQUIRED",
                    "Only the submitting connection may dispatch this operation.")
            if op["state"] == "OUTCOME_UNKNOWN":
                raise OperationAlreadyUnknown(op)
            require(op["state"] == "RUNNING", "OPERATION_NOT_RUNNING", "Only a running operation may dispatch.")
            owner_only = op["tool"] in OWNER_ONLY_MUTATIONS
            self._authorize(db, op["app_id"], control=not owner_only, owner=owner_only)
            require(op["tool"] == "mss_close_app" or self._row(db, op["app_id"])["state"] == "READY",
                    "APP_UNAVAILABLE", "The app cannot accept this dispatch.")
            require(monotonic() < op["deadline"], "DEADLINE_EXPIRED", "The dispatch deadline passed.")
            cursor = db.execute("UPDATE operation_bindings SET dispatch='DISPATCH_POSSIBLE' "
                                "WHERE operation_id=? AND dispatch='NOT_DISPATCHED'", (operation_id,))
            require(cursor.rowcount == 1, "OPERATION_IDENTITY_UNVERIFIED",
                    "The operation's dispatch binding is unavailable.")

    def finish(self, operation_id, state, code=None, effect="NOT_VERIFIED", *, timeout=5,
               dispatched=None, application=None):
        require(state in {"APPLIED", "DISPATCHED", "FAILED", "OUTCOME_UNKNOWN"}, "INVALID_ARGUMENT", "Invalid completion state.")
        require(code is None or isinstance(code, str) and re.fullmatch(r"[A-Z0-9_]{1,80}", code),
                "INVALID_ARGUMENT", "Completion codes must contain metadata only.")
        require(effect in {"NOT_VERIFIED", "VERIFIED", "NOT_APPLIED", "OUTCOME_UNKNOWN"},
                "INVALID_ARGUMENT", "Invalid effect classification.")
        with self._transaction(timeout=timeout) as db:
            op = self._operation(db, operation_id)
            require(op["connection_id"] == self.connection_id, "OPERATION_OWNER_REQUIRED", "Only the submitting connection may complete.")
            if op["state"] == "OUTCOME_UNKNOWN":
                raise OperationAlreadyUnknown(op)
            require(op["state"] == "RUNNING", "OPERATION_NOT_RUNNING", "Only running operations may complete.")
            db.execute("UPDATE operations SET state=?,completed_at=?,code=?,effect=? WHERE operation_id=?",
                       (state, time(), code, effect, operation_id))
            if dispatched is not None:
                if state == "OUTCOME_UNKNOWN":
                    dispatch = "OUTCOME_UNKNOWN"
                elif application is not None:
                    require(dispatched, "OPERATION_IDENTITY_UNVERIFIED",
                            "An application response must have a dispatcher observation.")
                    dispatch = "RESPONSE_RECEIVED"
                    stored = db.execute("SELECT binding FROM operation_bindings WHERE operation_id=?",
                                        (operation_id,)).fetchone()
                    binding = json.loads(stored["binding"]) if stored is not None else {}
                    if not all(binding.get(key) for key in ("profile", "pid", "app_birth_utc",
                                                           "app_sha256", "session_id")):
                        # Old publications may lack the identity needed to attach evidence.
                        application = None
                else:
                    dispatch = "DISPATCH_ATTEMPTED" if dispatched else "NOT_DISPATCHED"
                db.execute("UPDATE operation_bindings SET dispatch=?,application=? WHERE operation_id=?",
                           (dispatch, json.dumps(application, allow_nan=False) if application else None, operation_id))
            retained = [operation_id]
            if state == "OUTCOME_UNKNOWN":
                retained.extend(row["operation_id"] for row in self._quarantine_unknown(db, op["app_id"]))
            self._prune(db, op["app_id"], retained)
            return self._operation(db, operation_id)

    def recover_operation(self, operation_id, *, dispatched, deadline_refused=False, expected=None, timeout=0.25):
        """Reconcile a coordination fault without dispatching or overwriting a final receipt."""
        with self._transaction(timeout=timeout) as db:
            op = self._operation(db, operation_id)
            require(op["connection_id"] == self.connection_id, "OPERATION_OWNER_REQUIRED",
                    "Only the submitting connection may reconcile its operation.")
            if expected is not None:
                identity = (op["app_id"], op["tool"], op["sequence"], op["connection_id"])
                require(identity == expected, "UNKNOWN_OPERATION", "The admitted operation identity changed.")
            if op["state"] in TERMINAL:
                return op
            code = "COORDINATION_UNAVAILABLE"
            retained = [operation_id]
            if dispatched:
                require(op["state"] == "RUNNING", "OPERATION_NOT_RUNNING",
                        "A dispatched operation must have a running receipt.")
                db.execute("UPDATE operations SET state='OUTCOME_UNKNOWN',completed_at=?,code=?,"
                           "effect='OUTCOME_UNKNOWN' WHERE operation_id=?", (time(), code, operation_id))
                retained.extend(row["operation_id"] for row in self._quarantine_unknown(db, op["app_id"]))
            else:
                state = "CANCELLED"
                if deadline_refused and op["state"] == "RUNNING":
                    # The router had already observed expiry before the side effect.
                    state, code = "FAILED", "DEADLINE_EXPIRED"
                elif op["state"] == "QUEUED" and monotonic() >= op["deadline"]:
                    code = "DEADLINE_EXPIRED"
                db.execute("UPDATE operations SET state=?,completed_at=?,code=?,"
                           "effect='NOT_APPLIED' WHERE operation_id=?", (state, time(), code, operation_id))
            db.execute("UPDATE operation_bindings SET dispatch=? WHERE operation_id=?",
                       ("OUTCOME_UNKNOWN" if dispatched else "NOT_DISPATCHED", operation_id))
            self._prune(db, op["app_id"], retained)
            return self._operation(db, operation_id)

    def operations(self, app_id, *, owner=False, timeout=5, include_binding=False):
        with self._transaction(timeout=timeout) as db:
            app, _ = self._authorize(db, app_id, owner=owner)
            self._sweep(db, app_id)
            if include_binding:
                return self._bound_receipts(db, app, observed_id=None)
            return [dict(row) | {"deadline_clock": "monotonic"}
                    for row in db.execute("SELECT * FROM operations WHERE app_id=? ORDER BY sequence", (app_id,))]

    def operation(self, app_id, operation_id, *, owner=False, timeout=5, include_binding=False):
        with self._transaction(timeout=timeout) as db:
            app, _ = self._authorize(db, app_id, owner=owner)
            op = self._operation(db, operation_id)
            require(op["app_id"] == app_id, "UNKNOWN_OPERATION", "This operation does not belong to the selected app.")
            self._sweep(db, app_id, observed_operation_id=operation_id)
            if include_binding:
                return self._bound_receipts(db, app, observed_id=operation_id)[0]
            return self._operation(db, operation_id)

    def attach_independent_evidence(self, app_id, operation_id, *, attestation, pinned_sha256, result_bytes):
        """For an operator-admitted adapter. The MCP request surface cannot supply the trust pin."""
        require(type(attestation) is bytes and 0 < len(attestation) <= MAX_ATTESTATION_BYTES
                and type(result_bytes) is bytes and 0 < len(result_bytes) <= MAX_EVIDENCE_BYTES,
                "INVALID_EVIDENCE", "Evidence exceeds the permitted byte budget.")
        require(isinstance(pinned_sha256, str) and SHA256.fullmatch(pinned_sha256)
                and sha256(attestation).hexdigest() == pinned_sha256,
                "EVIDENCE_UNTRUSTED", "The receipt does not match the operator's admitted bytes.")
        try:
            proof = json.loads(attestation.decode("utf-8"))
        except (ValueError, RecursionError) as error:
            raise SharedError("INVALID_EVIDENCE", "The independent attestation is invalid.") from error
        keys = {"version", "source", "subject", "result_revision", "result_sha256"}
        require(type(proof) is dict and proof.keys() == keys and type(proof["version"]) is int
                and proof["version"] == 1 and type(proof["subject"]) is dict
                and isinstance(proof["source"], str) and EVIDENCE_SOURCE.fullmatch(proof["source"])
                and isinstance(proof["result_revision"], str)
                and EVIDENCE_REVISION.fullmatch(proof["result_revision"]),
                "INVALID_EVIDENCE", "The attestation schema is invalid.")
        digest = sha256(result_bytes).hexdigest()
        require(proof["result_sha256"] == digest,
                "EVIDENCE_BYTES_MISMATCH", "The attestation describes different result bytes.")
        with self._transaction() as db:
            app, _ = self._authorize(db, app_id, owner=True)
            op = self._operation(db, operation_id)
            require(op["app_id"] == app_id and op["connection_id"] == self.connection_id,
                    "EVIDENCE_BINDING_MISMATCH", "The operation is not owned by this app and connection.")
            stored = db.execute("SELECT binding,dispatch,application FROM operation_bindings WHERE operation_id=?",
                                (operation_id,)).fetchone()
            require(stored is not None and op["state"] in {"DISPATCHED", "APPLIED", "OUTCOME_UNKNOWN"}
                    and stored["dispatch"] != "NOT_DISPATCHED",
                    "EVIDENCE_OPERATION_INELIGIBLE", "A dispatched operation with recorded identity is required.")
            binding = json.loads(stored["binding"])
            target = binding.get("target", {})
            require(all(binding.get(key) for key in ("profile", "pid", "app_birth_utc", "app_sha256", "session_id"))
                    and "windows_session_id" in binding
                    and all(key in target for key in ("object_kind", "object_id", "expected_revision")),
                    "EVIDENCE_BINDING_MISMATCH", "The stored launch or document binding is incomplete.")
            subject = {"app_id": app_id, "operation_id": operation_id, "connection_id": self.connection_id,
                       "tool": op["tool"], **binding}
            # JSON representation preserves the distinction between true and 1.
            require(json.dumps(proof["subject"], sort_keys=True) == json.dumps(subject, sort_keys=True),
                    "EVIDENCE_BINDING_MISMATCH", "The evidence belongs to a different launch, operation or target.")
            application = json.loads(stored["application"]) if stored["application"] else {}
            reported_revision = application.get("application", {}).get("revision")
            revision = proof["result_revision"]
            require((reported_revision is None or reported_revision == revision)
                    and ("expected_result_revision" not in target or target["expected_result_revision"] == revision),
                    "EVIDENCE_REVISION_MISMATCH", "The independently observed subject revision conflicts.")
            evidence = {
                "id": "evidence_" + pinned_sha256, "kind": "INDEPENDENT_ATTESTATION",
                "source": proof["source"], "attestation_sha256": pinned_sha256,
                "sha256": digest, "size_bytes": len(result_bytes), "result_revision": revision,
            }
            encoded = json.dumps(evidence, sort_keys=True)
            prior = db.execute("SELECT evidence FROM operation_independent_evidence WHERE operation_id=?",
                               (operation_id,)).fetchone()
            if prior is None:
                db.execute("INSERT INTO operation_independent_evidence VALUES(?,?)", (operation_id, encoded))
            else:
                require(prior["evidence"] == encoded, "EVIDENCE_CONFLICT",
                        "The operation already has different independent evidence.")
            return self._bound_receipts(db, app, observed_id=operation_id)[0]

    def _bound_receipts(self, db, app, *, observed_id):
        condition = "o.app_id=?"
        params = (app["app_id"],)
        if observed_id is not None:
            condition += " AND o.operation_id=?"
            params += (observed_id,)
        receipts = []
        for row in db.execute("SELECT o.*,b.binding,b.dispatch,b.application,e.evidence FROM operations o "
                              "LEFT JOIN operation_bindings b USING(operation_id) "
                              "LEFT JOIN operation_independent_evidence e USING(operation_id) "
                              "WHERE " + condition + " ORDER BY o.sequence", params):
            op = dict(row)
            binding = op.pop("binding")
            dispatch = op.pop("dispatch")
            application = op.pop("application")
            independent = op.pop("evidence")
            if binding is not None and self.connection_id in {app["owner"], op["connection_id"]}:
                if op["state"] == "CANCELLED":
                    dispatch = "NOT_DISPATCHED"
                elif op["state"] in TERMINAL and dispatch == "DISPATCH_POSSIBLE":
                    dispatch = "DISPATCH_ATTEMPTED"
                elif op["state"] == "OUTCOME_UNKNOWN":
                    dispatch = "OUTCOME_UNKNOWN"
                app_result = json.loads(application) if application is not None else {}
                receipt = {
                    "version": 1, **json.loads(binding), "dispatch": dispatch,
                    "application": {"status": "NOT_VERIFIED"},
                    "verification": {"status": "NOT_VERIFIED", "evidence": []},
                    "reason": op["code"],
                }
                if app_result:
                    receipt.update(app_result)
                if independent is not None:
                    evidence = json.loads(independent)
                    receipt["verification"].update(status="VERIFIED", scope="SUBJECT_RESULT",
                                                   result_revision=evidence["result_revision"])
                    receipt["verification"]["evidence"].append(evidence)
                op["verified_receipt"] = receipt
            receipts.append(op | {"deadline_clock": "monotonic"})
        return receipts

    def _authorized_cancel_target(self, db, app_id, operation_id, *, owner):
        row, _ = self._authorize(db, app_id, owner=owner)
        op = self._operation(db, operation_id)
        require(op["app_id"] == app_id, "UNKNOWN_OPERATION", "This operation does not belong to the selected app.")
        require(op["connection_id"] == self.connection_id or row["owner"] == self.connection_id,
                "OPERATION_OWNER_REQUIRED", "Only the submitter or app owner may cancel.")
        return op

    def cancel(self, app_id, operation_id, *, owner=False, timeout=5):
        expected = None
        try:
            with self._transaction(timeout=timeout) as db:
                op = self._authorized_cancel_target(db, app_id, operation_id, owner=owner)
                require(op["state"] != "RUNNING", "CANNOT_CANCEL", "An already dispatched action cannot be cancelled.")
                if op["state"] != "QUEUED":
                    return op
                code = "DEADLINE_EXPIRED" if monotonic() >= op["deadline"] else "CANCELLED_BY_CALLER"
                self._cancel_queued(db, "operation_id=?", (operation_id,), code)
                self._prune(db, app_id, (operation_id,))
                expected = self._operation(db, operation_id)
                return expected
        except sqlite3.Error as error:
            if expected is not None:
                try:
                    # Recheck the receipt without sweeping or attempting another cancellation.
                    with self._transaction(timeout=0.25, write=False) as db:
                        observed = self._authorized_cancel_target(db, app_id, operation_id, owner=owner)
                    if observed == expected:
                        return observed
                except (sqlite3.Error, SharedError):
                    pass
            raise CancellationFailure("The cancellation receipt could not be confirmed.") from error
