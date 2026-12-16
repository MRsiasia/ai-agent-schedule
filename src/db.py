import hashlib
import json
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Optional

from src.schemas import CommitActionInput, ToolResponse

DEFAULT_DB_PATH = Path("storage/agent_state.db")


def _encode(payload: dict) -> str:
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _payload_hash(payload: dict) -> str:
    return hashlib.sha256(_encode(payload).encode()).hexdigest()


class ScheduleDB:
    def __init__(self, db_path: Path = DEFAULT_DB_PATH):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_tables()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_tables(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS calendar_meta (
                    user_id TEXT PRIMARY KEY,
                    current_version TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS approvals (
                    approval_id TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL,
                    status TEXT NOT NULL,
                    expected_version TEXT NOT NULL,
                    payload_hash TEXT
                );
                CREATE TABLE IF NOT EXISTS committed_actions (
                    idempotency_key TEXT PRIMARY KEY,
                    event_id TEXT NOT NULL,
                    user_id TEXT NOT NULL,
                    approval_id TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    committed_at TEXT NOT NULL
                );
                """
            )
            # Older HW3 databases lack payload_hash. Serialize the migration across starts.
            conn.execute("BEGIN IMMEDIATE")
            if "payload_hash" not in {row["name"] for row in conn.execute("PRAGMA table_info(approvals)")}:
                conn.execute("ALTER TABLE approvals ADD COLUMN payload_hash TEXT")

    def ensure_version(self, user_id: str, initial_version: str) -> str:
        return self.calendar_snapshot(user_id, initial_version)[0]

    def calendar_snapshot(self, user_id: str, initial_version: str) -> tuple[str, list[dict]]:
        """Read a version and matching set of committed events in one snapshot."""
        with self._connect() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO calendar_meta (user_id, current_version) VALUES (?, ?)",
                (user_id, initial_version),
            )
            row = conn.execute(
                "SELECT current_version FROM calendar_meta WHERE user_id = ?", (user_id,)
            ).fetchone()
            events = conn.execute(
                """SELECT payload_json FROM committed_actions WHERE user_id = ?
                   ORDER BY committed_at, idempotency_key""",
                (user_id,),
            ).fetchall()
            return (
                row["current_version"],
                [json.loads(event["payload_json"]) for event in events],
            )

    def get_current_version(self, user_id: str) -> Optional[str]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT current_version FROM calendar_meta WHERE user_id = ?", (user_id,)
            ).fetchone()
            return row["current_version"] if row else None

    def bump_version(self, user_id: str, new_version: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO calendar_meta (user_id, current_version) VALUES (?, ?)",
                (user_id, new_version),
            )

    def record_approval(
        self, approval_id: str, user_id: str, expected_version: str, status: str = "APPROVED", *,
        payload: Optional[dict] = None,
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """INSERT OR REPLACE INTO approvals
                   (approval_id, user_id, status, expected_version, payload_hash) VALUES (?, ?, ?, ?, ?)""",
                (approval_id, user_id, status, expected_version, _payload_hash(payload) if payload is not None else None),
            )

    def get_approval(self, approval_id: str) -> Optional[dict]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM approvals WHERE approval_id = ?", (approval_id,)
            ).fetchone()
            return dict(row) if row else None

    def get_committed_by_key(self, idempotency_key: str) -> Optional[dict]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM committed_actions WHERE idempotency_key = ?", (idempotency_key,)
            ).fetchone()
            return dict(row) if row else None

    def commit_approved(self, params: CommitActionInput, user_id: str) -> ToolResponse:
        """Check approval and version, then advance the calendar in the same transaction."""
        payload = params.action_payload.model_dump()
        payload_hash = _payload_hash(payload)
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            approval = conn.execute(
                "SELECT * FROM approvals WHERE approval_id = ?", (params.approval_id,),
            ).fetchone()
            if (
                not approval
                or approval["status"] != "APPROVED"
                or approval["user_id"] != user_id
                or approval["expected_version"] != params.expected_version
                or approval["payload_hash"] not in (None, payload_hash)
            ):
                return ToolResponse(
                    status="DENIED",
                    error={"code": "INVALID_APPROVAL", "message": "核准紀錄與身分、版本或提案內容不符。"},
                )

            existing = conn.execute(
                "SELECT * FROM committed_actions WHERE idempotency_key = ?", (params.idempotency_key,),
            ).fetchone()
            if existing:
                if existing["user_id"] == user_id and _payload_hash(json.loads(existing["payload_json"])) == payload_hash:
                    return ToolResponse(status="OK", data={
                        "event_id": existing["event_id"],
                        "write_status": "IDEMPOTENT_REPLAY",
                        "message": "已略過相同提案的重複寫入。",
                    })
                return ToolResponse(
                    status="FAIL",
                    error={"code": "IDEMPOTENCY_CONFLICT", "message": "冪等鍵已對應其他提案。"},
                )

            row = conn.execute(
                "SELECT current_version FROM calendar_meta WHERE user_id = ?", (user_id,),
            ).fetchone()
            current_version = row["current_version"] if row else None
            if current_version != params.expected_version:
                return ToolResponse(status="FAIL", error={
                    "code": "VERSION_CONFLICT",
                    "message": f"行事曆版本已變動（預期 {params.expected_version}，目前為 {current_version}），請重新檢核。",
                })
            event_id = params.action_payload.event_id
            if conn.execute(
                "SELECT 1 FROM committed_actions WHERE user_id = ? AND event_id = ?", (user_id, event_id),
            ).fetchone():
                return ToolResponse(status="FAIL", error={"code": "DUPLICATE_EVENT", "message": "事件 ID 已存在。"})

            new_version = f"{current_version}_updated"
            conn.execute(
                """
                INSERT INTO committed_actions
                (idempotency_key, event_id, user_id, approval_id, payload_json, committed_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    params.idempotency_key, event_id, user_id, params.approval_id, _encode(payload),
                    datetime.now().isoformat(timespec="seconds"),
                ),
            )
            conn.execute(
                "UPDATE calendar_meta SET current_version = ? WHERE user_id = ?", (new_version, user_id),
            )
            conn.execute(
                "UPDATE approvals SET payload_hash = ? WHERE approval_id = ?", (payload_hash, params.approval_id),
            )
        return ToolResponse(
            status="OK",
            data={"event_id": event_id, "write_status": "COMMITTED", "new_version": new_version},
            evidence=[{"approval_id": params.approval_id, "previous_version": current_version}],
        )
