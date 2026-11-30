from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
import sqlite3

from Phase1 import main1

SCHEMA = """
CREATE TABLE IF NOT EXISTS opd_whatsapp_messages (
    id TEXT PRIMARY KEY,
    sent INTEGER NOT NULL,
    updated INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS patient_visits (
    ticket_id TEXT PRIMARY KEY,
    department TEXT NOT NULL,
    priority TEXT NOT NULL,
    arrival_time TEXT NOT NULL,
    status TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS consultations (
    consultation_id INTEGER PRIMARY KEY AUTOINCREMENT,
    ticket_id TEXT NOT NULL UNIQUE REFERENCES patient_visits(ticket_id),
    consultation_started_at TEXT,
    consultation_completed_at TEXT,
    consultation_station INTEGER,
    consultation_duration_minutes REAL
);
CREATE INDEX IF NOT EXISTS opd_visits_by_department_status ON patient_visits(department, status);
CREATE TABLE IF NOT EXISTS opd_backend_ticket_access (
    ticket_id TEXT PRIMARY KEY REFERENCES patient_visits(ticket_id),
    nonce TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS opd_backend_receipts (
    receipt_id TEXT PRIMARY KEY,
    token_digest TEXT NOT NULL,
    ticket_id TEXT UNIQUE REFERENCES patient_visits(ticket_id)
);
CREATE TABLE IF NOT EXISTS opd_backend_registrations (
    key_digest TEXT PRIMARY KEY,
    request_digest TEXT NOT NULL,
    ticket_id TEXT NOT NULL REFERENCES patient_visits(ticket_id),
    result TEXT NOT NULL
);
"""


class QueueDataError(Exception):
    pass


class QueueStorage:
    def __init__(self, path: Path):
        self.path = path

    @contextmanager
    def transaction(self, *, write=False):
        connection = sqlite3.connect(self.path, timeout=5, isolation_level=None)
        try:
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield connection
            connection.commit()
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection.close()

    def initialize(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(self.path, timeout=5)
        try:
            connection.executescript("BEGIN IMMEDIATE;\n" + SCHEMA + "\nCOMMIT;")
        finally:
            connection.close()

    @staticmethod
    def visit(connection, ticket_id):
        return connection.execute(
            """
            SELECT v.ticket_id, v.department, v.priority, v.status,
                   c.consultation_station, c.consultation_started_at, c.consultation_completed_at
            FROM patient_visits AS v
            LEFT JOIN consultations AS c ON c.ticket_id = v.ticket_id
            WHERE v.ticket_id = ?
            """,
            (ticket_id,),
        ).fetchone()

    @staticmethod
    def active_queue(connection, department):
        rows = connection.execute(
            """
            SELECT v.ticket_id, v.department, v.priority, v.arrival_time, v.status,
                   c.consultation_station, c.consultation_started_at
            FROM patient_visits AS v
            LEFT JOIN consultations AS c ON c.ticket_id = v.ticket_id
            WHERE v.department = ? AND v.status IN ('WAITING', 'IN_CONSULTATION')
            ORDER BY v.rowid
            """,
            (department,),
        )
        queue = []
        occupied = set()
        try:
            for row in rows:
                patient = dict(row)
                patient["arrival_time"] = sqlite_time(patient["arrival_time"])
                if patient["status"] == "IN_CONSULTATION":
                    station = patient["consultation_station"]
                    if type(station) is not int or station < 1 or station in occupied:
                        raise ValueError("Invalid persisted station")
                    occupied.add(station)
                    patient["consultation_started_at"] = sqlite_time(patient["consultation_started_at"])
                queue.append(patient)
            queue.sort(key=lambda patient: (main1.QUEUE_PRIORITY_ORDER[patient["priority"]], patient["arrival_time"]))
        except (KeyError, TypeError, ValueError) as error:
            raise QueueDataError("Active queue requires staff review") from error
        return {department: queue}

    @staticmethod
    def save_visit(connection, ticket):
        connection.execute(
            """
            INSERT INTO patient_visits(ticket_id, department, priority, arrival_time, status)
            VALUES (?, ?, ?, ?, ?)
            """,
            (ticket["ticket_id"], ticket["department"], ticket["priority"],
             ticket["arrival_time"].isoformat(sep=" "), ticket["status"]),
        )

    @staticmethod
    def save_consultation(connection, patient):
        ticket_id = patient["ticket_id"]
        if patient["status"] == "IN_CONSULTATION":
            connection.execute(
                """
                INSERT INTO consultations(ticket_id, consultation_started_at, consultation_station)
                VALUES (?, ?, ?)
                """,
                (ticket_id, patient["consultation_started_at"].isoformat(sep=" "), patient["consultation_station"]),
            )
        else:
            connection.execute(
                """
                UPDATE consultations SET consultation_completed_at = ?, consultation_duration_minutes = ?
                WHERE ticket_id = ?
                """,
                (patient["consultation_completed_at"].isoformat(sep=" "),
                 patient["consultation_duration_minutes"], ticket_id),
            )
        connection.execute("UPDATE patient_visits SET status = ? WHERE ticket_id = ?", (patient["status"], ticket_id))


def sqlite_time(value):
    result = datetime.fromisoformat(value)
    return result if result.tzinfo is None else result.astimezone().replace(tzinfo=None)
