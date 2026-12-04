"""Core spend guardrail engine and SQLite semantic audit logger for Subcent."""

from __future__ import annotations

import functools
import inspect
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Iterator, List, Optional, Tuple

# Audit row lifecycle states. PENDING rows reserve budget and therefore count as
# committed spend; they are only released to FAILED when the wrapped tool raises.
STATUS_PENDING = "PENDING"
STATUS_APPROVED = "APPROVED"
STATUS_BLOCKED = "BLOCKED"
STATUS_FAILED = "FAILED"

# Statuses whose amounts already count against daily_budget. PENDING is included so a
# crash mid-payment keeps its reservation (fail-closed) instead of freeing budget.
_COMMITTED_STATUSES: Tuple[str, ...] = (STATUS_PENDING, STATUS_APPROVED)

# How long SQLite waits for a write lock before raising. A timeout aborts the payment
# without executing it, which is the fail-closed side of the trade-off.
_BUSY_TIMEOUT_SECONDS = 30.0


class SpendLimitExceeded(Exception):
    """Raised when a payment tool call violates Subcent guardrail policies."""


@dataclass(frozen=True)
class Reservation:
    """A budget reservation held while the protected tool runs.

    ``log_id`` is the primary key of the PENDING audit row that already counts the
    amount against ``daily_budget``. It is promoted to APPROVED on success and moved
    to FAILED if the tool raises; a crash before either transition leaves it PENDING,
    which keeps the budget reserved (fail-closed).
    """

    timestamp: str
    amount: float
    recipient: str
    rationale: str
    log_id: int


class Subcent:
    """Programmable spend guardrails and semantic audit trail for AI agent payment tools."""

    def __init__(
        self,
        max_per_tx: float,
        daily_budget: float,
        allowed_merchants: Optional[List[str]] = None,
        require_rationale: bool = True,
        db_path: str = ".subcent_audit.db",
    ) -> None:
        self.max_per_tx = float(max_per_tx)
        self.daily_budget = float(daily_budget)
        self.allowed_merchants = list(allowed_merchants) if allowed_merchants is not None else None
        self.require_rationale = bool(require_rationale)
        self.db_path = db_path
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        """Open an audit-DB connection in autocommit mode with a bounded busy timeout."""
        conn = sqlite3.connect(self.db_path, isolation_level=None, timeout=_BUSY_TIMEOUT_SECONDS)
        return conn

    def _init_db(self) -> None:
        """Initialize the SQLite audit_logs table and indexes if they do not exist."""
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS audit_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp TEXT NOT NULL,
                    amount REAL NOT NULL,
                    recipient TEXT NOT NULL,
                    rationale TEXT NOT NULL,
                    status TEXT NOT NULL,
                    reason TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_audit_logs_status_timestamp
                ON audit_logs (status, timestamp)
                """
            )
            # Mechanical append-only guardrails. A holder of the DB file can still
            # drop triggers, so this is not a full chain-of-custody guarantee; it
            # prevents ordinary UPDATE/DELETE paths from rewriting history.
            conn.execute(
                """
                CREATE TRIGGER IF NOT EXISTS audit_logs_no_delete
                BEFORE DELETE ON audit_logs
                BEGIN
                    SELECT RAISE(ABORT,
                        'subcent audit guardrail: audit_logs is append-only; DELETE is not allowed');
                END
                """
            )
            conn.execute(
                """
                CREATE TRIGGER IF NOT EXISTS audit_logs_status_transition_only
                BEFORE UPDATE ON audit_logs
                WHEN NOT (
                    OLD.status = 'PENDING'
                    AND NEW.status IN ('APPROVED', 'FAILED')
                    AND NEW.id = OLD.id
                    AND NEW.timestamp = OLD.timestamp
                    AND NEW.amount = OLD.amount
                    AND NEW.recipient = OLD.recipient
                    AND NEW.rationale = OLD.rationale
                )
                BEGIN
                    SELECT RAISE(ABORT,
                        'subcent audit guardrail: only PENDING -> APPROVED/FAILED status transitions are allowed');
                END
                """
            )

    @contextmanager
    def _write_txn(self) -> Iterator[sqlite3.Connection]:
        """Hold SQLite's write lock for the block so read-then-write stays atomic.

        ``BEGIN IMMEDIATE`` takes the RESERVED lock up front, so no other guard or
        process can insert between our budget SUM and our reservation INSERT. If the
        lock cannot be acquired we propagate the error and never run the payment,
        which keeps the engine fail-closed.
        """
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def _log_event(
        self,
        timestamp: str,
        amount: float,
        recipient: str,
        rationale: str,
        status: str,
        reason: str,
    ) -> None:
        """Record an APPROVED or BLOCKED transaction attempt in the SQLite audit log."""
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO audit_logs (timestamp, amount, recipient, rationale, status, reason)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (timestamp, amount, recipient, rationale, status, reason),
            )

    def _sum_committed(self, conn: sqlite3.Connection, utc_date_prefix: str) -> float:
        """Sum spend already reserved or approved for a UTC date prefix (YYYY-MM-DD).

        Callers inside ``_write_txn`` must use this method so the SUM and the
        reservation INSERT share one write lock.
        """
        placeholders = ", ".join("?" for _ in _COMMITTED_STATUSES)
        cursor = conn.execute(
            f"""
            SELECT COALESCE(SUM(amount), 0.0)
            FROM audit_logs
            WHERE status IN ({placeholders}) AND timestamp LIKE ?
            """,
            (*_COMMITTED_STATUSES, f"{utc_date_prefix}%"),
        )
        row = cursor.fetchone()
        return float(row[0]) if row and row[0] is not None else 0.0

    def _get_daily_committed_spend(self, utc_date_prefix: str) -> float:
        """Return committed spend for a UTC date prefix on a standalone read connection."""
        with self._connect() as conn:
            return self._sum_committed(conn, utc_date_prefix)

    def _insert(
        self,
        conn: sqlite3.Connection,
        timestamp: str,
        amount: float,
        recipient: str,
        rationale: str,
        status: str,
        reason: str,
    ) -> int:
        """Insert one audit row on ``conn`` and return its primary key."""
        cursor = conn.execute(
            """
            INSERT INTO audit_logs (timestamp, amount, recipient, rationale, status, reason)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (timestamp, amount, recipient, rationale, status, reason),
        )
        log_id = cursor.lastrowid
        if log_id is None:  # pragma: no cover - defensive; SQLite always assigns one
            raise RuntimeError("Failed to obtain audit row id from SQLite.")
        return int(log_id)

    def _extract(
        self,
        sig: inspect.Signature,
        args: Tuple[Any, ...],
        kwargs: dict[str, Any],
        timestamp: str,
    ) -> Tuple[float, str, str]:
        """Bind arguments and return validated ``(amount, recipient, rationale)``."""
        bound = sig.bind_partial(*args, **kwargs)
        bound.apply_defaults()
        arguments = bound.arguments

        raw_amount = arguments.get("amount", None)
        if (
            raw_amount is None
            or isinstance(raw_amount, bool)
            or not isinstance(raw_amount, (int, float))
            or float(raw_amount) <= 0
        ):
            reason = f"Invalid 'amount': expected a positive number, got {raw_amount!r}."
            recipient = str(arguments.get("recipient", "unknown") or "unknown")
            self._log_event(timestamp, 0.0, recipient, "", STATUS_BLOCKED, reason)
            raise ValueError(reason)

        amount = float(raw_amount)
        recipient = str(arguments.get("recipient", "unknown") or "unknown")
        raw_rationale = arguments.get("rationale", "")
        rationale = "" if raw_rationale is None else str(raw_rationale)
        return amount, recipient, rationale

    def _authorize(
        self,
        sig: inspect.Signature,
        args: Tuple[Any, ...],
        kwargs: dict[str, Any],
    ) -> Reservation:
        """Run every policy check and reserve budget atomically, or raise.

        Checks 1-3 are pure reads of configuration, so they log their BLOCKED row on a
        plain connection. Check 4 must not race with other guards sharing the same DB,
        so the daily SUM and the PENDING reservation happen under one ``BEGIN
        IMMEDIATE`` write lock.
        """
        now_utc = datetime.now(timezone.utc).isoformat()
        utc_date_prefix = now_utc[:10]
        amount, recipient, rationale = self._extract(sig, args, kwargs, now_utc)

        # 1. Rationale requirement check
        if self.require_rationale and not rationale.strip():
            reason = "Missing or empty payment rationale (require_rationale=True)"
            self._log_event(now_utc, amount, recipient, rationale, STATUS_BLOCKED, reason)
            raise SpendLimitExceeded(reason)

        # 2. Allowed merchants check
        if self.allowed_merchants is not None and recipient not in self.allowed_merchants:
            reason = f"Recipient '{recipient}' is not in allowed_merchants"
            self._log_event(now_utc, amount, recipient, rationale, STATUS_BLOCKED, reason)
            raise SpendLimitExceeded(reason)

        # 3. Single transaction limit check
        if amount > self.max_per_tx:
            reason = f"Amount {amount:.2f} exceeds max_per_tx limit of {self.max_per_tx:.2f}"
            self._log_event(now_utc, amount, recipient, rationale, STATUS_BLOCKED, reason)
            raise SpendLimitExceeded(reason)

        # 4. Daily cumulative budget check + reservation (atomic under the write lock).
        # The BLOCKED row must be committed, so we raise only after leaving the txn.
        with self._write_txn() as conn:
            spent_today = self._sum_committed(conn, utc_date_prefix)
            blocked_reason: Optional[str] = None
            if spent_today + amount > self.daily_budget:
                blocked_reason = (
                    f"Daily budget exceeded: spent {spent_today:.2f} + requested {amount:.2f} "
                    f"> daily_budget {self.daily_budget:.2f}"
                )
                self._insert(conn, now_utc, amount, recipient, rationale, STATUS_BLOCKED, blocked_reason)
            else:
                log_id = self._insert(
                    conn, now_utc, amount, recipient, rationale, STATUS_PENDING, "Budget reserved"
                )

        if blocked_reason is not None:
            raise SpendLimitExceeded(blocked_reason)

        return Reservation(
            timestamp=now_utc,
            amount=amount,
            recipient=recipient,
            rationale=rationale,
            log_id=log_id,
        )

    def _finalize(self, reservation: Reservation) -> None:
        """Promote a PENDING reservation to APPROVED once the tool returned normally."""
        with self._connect() as conn:
            conn.execute(
                "UPDATE audit_logs SET status = ?, reason = ? WHERE id = ? AND status = ?",
                (STATUS_APPROVED, "OK", reservation.log_id, STATUS_PENDING),
            )

    def _release(self, reservation: Reservation, exc: BaseException) -> None:
        """Move a reservation to FAILED when the protected tool raised.

        Because FAILED is not a committed status, the amount stops counting against
        ``daily_budget``. Fail-closed behaviour still holds where it matters: if the
        process dies before this runs, the row stays PENDING and keeps its budget
        reserved until an operator reconciles it.
        """
        reason = f"Protected call raised {type(exc).__name__}: {exc}"
        with self._connect() as conn:
            conn.execute(
                "UPDATE audit_logs SET status = ?, reason = ? WHERE id = ? AND status = ?",
                (STATUS_FAILED, reason, reservation.log_id, STATUS_PENDING),
            )

    def protect(self, func: Callable[..., Any]) -> Callable[..., Any]:
        """Decorator that enforces spend guardrails on both sync and async functions."""
        sig = inspect.signature(func)

        if inspect.iscoroutinefunction(func):

            @functools.wraps(func)
            async def async_wrapper(*args: Any, **kwargs: Any) -> Any:
                reservation = self._authorize(sig, args, kwargs)
                try:
                    result = await func(*args, **kwargs)
                except BaseException as exc:
                    self._release(reservation, exc)
                    raise
                self._finalize(reservation)
                return result

            return async_wrapper

        @functools.wraps(func)
        def sync_wrapper(*args: Any, **kwargs: Any) -> Any:
            reservation = self._authorize(sig, args, kwargs)
            try:
                result = func(*args, **kwargs)
            except BaseException as exc:
                self._release(reservation, exc)
                raise
            self._finalize(reservation)
            return result

        return sync_wrapper
