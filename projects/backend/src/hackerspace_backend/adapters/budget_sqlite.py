import json
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, replace
from datetime import date
from pathlib import Path

from hackerspace_backend.application.budget import (
    AdminNotification,
    AllocationEditSource,
    BudgetCase,
    DirectSpaceReceipt,
    ExpenseSourceConflict,
    InabilityReason,
    IntermediaryTransfer,
    ReceiptEvidence,
)
from hackerspace_backend.domain.budget_dnd import DndCollection, DndEntry
from hackerspace_backend.domain.budget_expense import Expense, ExpensePurpose
from hackerspace_backend.domain.budget_payment import (
    AllocationLine,
    Payment,
    Purpose,
    ReceiptDecision,
    ReceiptStatus,
)
from hackerspace_backend.domain.budget_refund import (
    AllocatedRefund,
    ContributionSource,
    Refund,
    RefundLimit,
    RefundLine,
)

CHAT_HISTORY_LIMIT = 30


class _ReceiptConflictWithRoutingEvidence(ValueError):
    def __init__(
        self,
        fingerprint: str | None,
        message: str = "existing intermediary route requires manual reconciliation",
    ) -> None:
        super().__init__(message)
        self.fingerprint = fingerprint


_SCHEMA = """
CREATE TABLE IF NOT EXISTS budget_chat_message (
    chat_id INTEGER NOT NULL,
    message_id INTEGER NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('user', 'assistant')),
    text TEXT NOT NULL,
    contribution_month TEXT,
    PRIMARY KEY (chat_id, message_id)
);
CREATE TABLE IF NOT EXISTS budget_group_message (
    chat_id INTEGER NOT NULL,
    message_id INTEGER NOT NULL,
    parent_id INTEGER,
    role TEXT NOT NULL CHECK (role IN ('user', 'assistant')),
    text TEXT NOT NULL,
    contribution_month TEXT,
    PRIMARY KEY (chat_id, message_id),
    FOREIGN KEY (chat_id, parent_id) REFERENCES budget_group_message(chat_id, message_id),
    CHECK (
        (parent_id IS NOT NULL AND parent_id < message_id)
        OR (parent_id IS NULL AND role = 'user')
    )
);
CREATE TABLE IF NOT EXISTS budget_group_context (
    chat_id INTEGER NOT NULL,
    message_id INTEGER NOT NULL,
    kind TEXT NOT NULL,
    text TEXT NOT NULL,
    slot TEXT,
    PRIMARY KEY (chat_id, message_id, kind),
    UNIQUE (chat_id, slot)
);
CREATE TABLE IF NOT EXISTS budget_telegram_identity (
    actor_id INTEGER PRIMARY KEY,
    username TEXT UNIQUE COLLATE NOCASE,
    is_resident INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS budget_case (
    id TEXT PRIMARY KEY,
    submitted_by INTEGER NOT NULL,
    claimed_amount INTEGER NOT NULL,
    paid_on TEXT NOT NULL,
    recipient_ref TEXT,
    transaction_ref TEXT,
    payer_label TEXT,
    submitter_label TEXT,
    cash_handover INTEGER NOT NULL DEFAULT 0,
    UNIQUE (recipient_ref, transaction_ref)
);
CREATE TABLE IF NOT EXISTS budget_intermediary (
    id TEXT PRIMARY KEY,
    source_ref TEXT NOT NULL UNIQUE,
    resident_id INTEGER NOT NULL,
    intermediary_id INTEGER NOT NULL,
    asset TEXT NOT NULL,
    reported_amount TEXT NOT NULL,
    period TEXT,
    case_id TEXT UNIQUE REFERENCES budget_case(id)
);
CREATE TABLE IF NOT EXISTS budget_intermediary_attachment (
    route_id TEXT PRIMARY KEY REFERENCES budget_intermediary(id) ON DELETE CASCADE,
    fingerprint TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS budget_intermediary_attachment_fingerprint
ON budget_intermediary_attachment(fingerprint);
CREATE TABLE IF NOT EXISTS budget_receipt_fingerprint (
    fingerprint TEXT PRIMARY KEY,
    case_id TEXT NOT NULL REFERENCES budget_case(id)
);
CREATE TABLE IF NOT EXISTS budget_direct_route_source (
    source_ref TEXT PRIMARY KEY
);
CREATE TABLE IF NOT EXISTS budget_direct_route_fingerprint (
    fingerprint TEXT PRIMARY KEY
);
CREATE TABLE IF NOT EXISTS budget_claim_source (
    source_ref TEXT PRIMARY KEY,
    case_id TEXT NOT NULL REFERENCES budget_case(id)
);
CREATE TABLE IF NOT EXISTS budget_receipt_decision (
    case_id TEXT NOT NULL REFERENCES budget_case(id),
    position INTEGER NOT NULL,
    status TEXT NOT NULL,
    source_ref TEXT NOT NULL,
    actor_id INTEGER NOT NULL,
    received_amount INTEGER,
    received_on TEXT,
    PRIMARY KEY (case_id, position)
);
CREATE TABLE IF NOT EXISTS budget_allocation_edit (
    id INTEGER PRIMARY KEY,
    payment_id TEXT NOT NULL REFERENCES budget_case(id),
    actor_id INTEGER NOT NULL,
    source_ref TEXT NOT NULL,
    reason TEXT,
    recorded_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    previous_lines TEXT NOT NULL,
    replacement_lines TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS budget_allocation (
    case_id TEXT NOT NULL REFERENCES budget_case(id),
    kind TEXT NOT NULL,
    position INTEGER NOT NULL,
    purpose TEXT NOT NULL,
    amount INTEGER NOT NULL,
    period TEXT,
    resident_id TEXT,
    tariff_version_id TEXT,
    comment TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (case_id, kind, position)
);
CREATE TABLE IF NOT EXISTS budget_admin_notification (
    source_ref TEXT PRIMARY KEY,
    destination INTEGER NOT NULL,
    case_id TEXT,
    reason TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS budget_notification_delivery (
    source_ref TEXT PRIMARY KEY REFERENCES budget_admin_notification(source_ref)
);
CREATE TABLE IF NOT EXISTS budget_journal_revision (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    revision INTEGER NOT NULL
);
INSERT OR IGNORE INTO budget_journal_revision VALUES (1, 0);
CREATE TABLE IF NOT EXISTS budget_projection_checkpoint (
    destination TEXT PRIMARY KEY,
    fingerprint TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS budget_provider_notice (
    actor_id INTEGER PRIMARY KEY
);
CREATE TABLE IF NOT EXISTS budget_provider_notice_exemption (
    actor_id INTEGER PRIMARY KEY,
    granted_on TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS budget_accountant_card (
    source_ref TEXT PRIMARY KEY
);
CREATE TABLE IF NOT EXISTS budget_accountant_card_message (
    case_id TEXT PRIMARY KEY REFERENCES budget_case(id),
    message_id INTEGER NOT NULL,
    has_caption INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS budget_message_binding (
    message_ref TEXT PRIMARY KEY,
    case_id TEXT NOT NULL REFERENCES budget_case(id)
);
CREATE TABLE IF NOT EXISTS budget_receipt_confirmation_notice (
    case_id TEXT PRIMARY KEY REFERENCES budget_case(id)
);
CREATE TABLE IF NOT EXISTS budget_contribution_post (
    case_id TEXT PRIMARY KEY REFERENCES budget_case(id),
    claimed INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS budget_receipt_media (
    case_id TEXT PRIMARY KEY REFERENCES budget_case(id),
    file_id TEXT NOT NULL,
    media_type TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS budget_dnd_collection (
    id TEXT PRIMARY KEY,
    source_ref TEXT NOT NULL UNIQUE,
    paid_on TEXT NOT NULL,
    target_month TEXT NOT NULL,
    master TEXT,
    entries TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS budget_expense (
    id TEXT PRIMARY KEY,
    source_ref TEXT NOT NULL UNIQUE,
    paid_on TEXT NOT NULL,
    target_month TEXT NOT NULL,
    amount INTEGER NOT NULL,
    article TEXT NOT NULL,
    purpose TEXT NOT NULL,
    comment TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS budget_refund (
    id TEXT PRIMARY KEY,
    amount INTEGER NOT NULL,
    paid_on TEXT NOT NULL,
    recipient TEXT NOT NULL,
    source_ref TEXT NOT NULL UNIQUE,
    cash_location TEXT
);
CREATE TABLE IF NOT EXISTS budget_refund_limit (
    payment_id TEXT REFERENCES budget_case(id),
    position INTEGER NOT NULL,
    amount INTEGER NOT NULL,
    decision_ref TEXT NOT NULL,
    PRIMARY KEY (payment_id, position)
);
CREATE TABLE IF NOT EXISTS budget_refund_line (
    refund_id TEXT REFERENCES budget_refund(id),
    payment_id TEXT NOT NULL,
    position INTEGER NOT NULL,
    amount INTEGER NOT NULL,
    PRIMARY KEY (refund_id, payment_id, position),
    FOREIGN KEY (payment_id, position) REFERENCES budget_refund_limit(payment_id, position)
);
"""


class SqliteBudgetStore:
    def __init__(self, path: Path) -> None:
        self._path = path
        with self._connection() as connection:
            connection.executescript(_SCHEMA)
        with self._connection(write=True) as connection:
            chat_columns = {
                row[1] for row in connection.execute("PRAGMA table_info(budget_chat_message)")
            }
            if "contribution_month" not in chat_columns:
                connection.execute(
                    "ALTER TABLE budget_chat_message ADD COLUMN contribution_month TEXT"
                )
            case_columns = {row[1] for row in connection.execute("PRAGMA table_info(budget_case)")}
            if "payer_label" not in case_columns:
                connection.execute("ALTER TABLE budget_case ADD COLUMN payer_label TEXT")
            if "submitter_label" not in case_columns:
                connection.execute("ALTER TABLE budget_case ADD COLUMN submitter_label TEXT")
            if "cash_handover" not in case_columns:
                connection.execute(
                    "ALTER TABLE budget_case ADD COLUMN cash_handover INTEGER NOT NULL DEFAULT 0"
                )
            columns = connection.execute("PRAGMA table_info(budget_allocation)")
            if all(column[1] != "comment" for column in columns):
                connection.execute(
                    "ALTER TABLE budget_allocation ADD COLUMN comment TEXT NOT NULL DEFAULT ''"
                )

    @contextmanager
    def _connection(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(self._path)
        try:
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            with connection:
                yield connection
        finally:
            connection.close()

    def record_intermediary(
        self,
        transfer: IntermediaryTransfer,
        *,
        receipt_fingerprint: str | None = None,
        bound_payment_id: str | None = None,
    ) -> IntermediaryTransfer:
        with self._connection(write=True) as connection:
            if not self._reconcile_direct_route(
                connection,
                transfer.source_ref,
                transfer.resident_id,
                receipt_fingerprint,
                bound_payment_id,
            ):
                return self._save_intermediary(connection, transfer, receipt_fingerprint)
        # Commit the routing fact even when the caller receives a refusal.
        raise DirectSpaceReceipt("the source or attachment identifies a direct receipt")

    def remember_direct_route(
        self,
        source_ref: str,
        resident_id: int,
        fingerprint: str | None,
        *,
        retire_provisional: bool = True,
    ) -> None:
        with self._connection(write=True) as connection:
            self._retain_direct_routing_evidence(
                connection,
                source_ref,
                resident_id,
                fingerprint,
                retire_provisional=retire_provisional,
            )

    def remember_known_direct_source(
        self,
        source_ref: str,
        resident_id: int,
        fingerprint: str | None,
        bound_payment_id: str | None,
    ) -> None:
        with self._connection(write=True) as connection:
            self._reconcile_direct_route(
                connection,
                source_ref,
                resident_id,
                fingerprint,
                bound_payment_id,
                retire_provisional=False,
            )

    def _reconcile_direct_route(
        self,
        connection: sqlite3.Connection,
        source_ref: str,
        resident_id: int,
        fingerprint: str | None,
        bound_payment_id: str | None,
        *,
        retire_provisional: bool = True,
    ) -> bool:
        direct_file = connection.execute(
            "SELECT 1 FROM budget_direct_route_fingerprint WHERE fingerprint = ? "
            "UNION ALL SELECT 1 FROM budget_receipt_fingerprint AS file "
            "JOIN budget_case AS receipt ON receipt.id = file.case_id "
            "WHERE file.fingerprint = ? AND receipt.cash_handover = 0",
            (fingerprint, fingerprint),
        ).fetchone()
        direct_source = connection.execute(
            "SELECT 1 FROM budget_direct_route_source WHERE source_ref = ? "
            "UNION ALL SELECT 1 FROM budget_claim_source AS claim "
            "JOIN budget_case AS receipt ON receipt.id = claim.case_id "
            "WHERE claim.source_ref = ? AND receipt.cash_handover = 0 "
            "UNION ALL SELECT 1 FROM budget_case WHERE id = ? AND cash_handover = 0",
            (source_ref, source_ref, bound_payment_id),
        ).fetchone()
        if direct_file is None and direct_source is None:
            return False
        self._retain_direct_routing_evidence(
            connection,
            source_ref,
            resident_id,
            fingerprint if direct_file is not None else None,
            retire_provisional=retire_provisional,
        )
        return True

    @staticmethod
    def _retain_direct_routing_evidence(
        connection: sqlite3.Connection,
        source_ref: str,
        resident_id: int,
        fingerprint: str | None,
        *,
        retire_provisional: bool = True,
    ) -> None:
        connection.execute(
            "INSERT OR IGNORE INTO budget_direct_route_source VALUES (?)", (source_ref,)
        )
        if fingerprint is not None:
            connection.execute(
                "INSERT OR IGNORE INTO budget_direct_route_fingerprint VALUES (?)", (fingerprint,)
            )
            connection.execute(
                "INSERT OR IGNORE INTO budget_direct_route_source "
                "SELECT source_ref FROM budget_intermediary AS route "
                "JOIN budget_intermediary_attachment AS file ON file.route_id = route.id "
                "WHERE file.fingerprint = ?",
                (fingerprint,),
            )
        if retire_provisional:
            connection.execute(
                "DELETE FROM budget_intermediary WHERE resident_id = ? AND case_id IS NULL AND ("
                "source_ref = ? OR id IN (SELECT route_id FROM budget_intermediary_attachment "
                "WHERE fingerprint = ?))",
                (resident_id, source_ref, fingerprint),
            )

    def _save_intermediary(
        self,
        connection: sqlite3.Connection,
        transfer: IntermediaryTransfer,
        fingerprint: str | None,
    ) -> IntermediaryTransfer:
        connection.execute(
            "INSERT INTO budget_intermediary VALUES (?, ?, ?, ?, ?, ?, ?, NULL) "
            "ON CONFLICT (source_ref) DO NOTHING",
            (
                transfer.id,
                transfer.source_ref,
                transfer.resident_id,
                transfer.intermediary_id,
                transfer.asset,
                transfer.reported_amount,
                transfer.period.isoformat() if transfer.period else None,
            ),
        )
        (route_id,) = connection.execute(
            "SELECT id FROM budget_intermediary WHERE source_ref = ?", (transfer.source_ref,)
        ).fetchone()
        if fingerprint is not None:
            connection.execute(
                "INSERT OR IGNORE INTO budget_intermediary_attachment VALUES (?, ?)",
                (route_id, fingerprint),
            )
        return self._read_intermediary(connection, str(route_id))

    def get_intermediary(self, transfer_id: str) -> IntermediaryTransfer:
        with self._connection() as connection:
            return self._read_intermediary(connection, transfer_id)

    @staticmethod
    def _read_intermediary(
        connection: sqlite3.Connection, transfer_id: str
    ) -> IntermediaryTransfer:
        row = connection.execute(
            "SELECT source_ref, resident_id, intermediary_id, asset, reported_amount, period "
            "FROM budget_intermediary WHERE id = ?",
            (transfer_id,),
        ).fetchone()
        if row is None:
            raise KeyError(transfer_id)
        source_ref, resident, intermediary, asset, amount, period = row
        return IntermediaryTransfer(
            transfer_id,
            source_ref,
            resident,
            intermediary,
            asset,
            amount,
            date.fromisoformat(period) if period is not None else None,
        )

    @staticmethod
    def _replace_provisional_routes(
        connection: sqlite3.Connection,
        source: str,
        submitter: int,
        onward_route_id: str | None,
        fingerprint: str | None,
    ) -> None:
        routes = connection.execute(
            "SELECT id, resident_id, case_id, source_ref FROM budget_intermediary "
            "WHERE source_ref = ? OR id IN "
            "(SELECT route_id FROM budget_intermediary_attachment WHERE fingerprint = ?)",
            (source, fingerprint),
        ).fetchall()
        if any(
            owner != submitter or linked_receipt is not None or route_id == onward_route_id
            for route_id, owner, linked_receipt, _ in routes
        ):
            raise _ReceiptConflictWithRoutingEvidence(fingerprint)
        connection.executemany(
            "INSERT OR IGNORE INTO budget_direct_route_source VALUES (?)",
            ((route[3],) for route in routes),
        )
        connection.executemany(
            "DELETE FROM budget_intermediary WHERE id = ?", ((route[0],) for route in routes)
        )

    @staticmethod
    def _bind_receipt_fingerprint(
        connection: sqlite3.Connection, fingerprint: str | None, payment_id: str
    ) -> None:
        if fingerprint is None:
            return
        connection.execute(
            "INSERT OR IGNORE INTO budget_receipt_fingerprint VALUES (?, ?)",
            (fingerprint, payment_id),
        )
        (owner,) = connection.execute(
            "SELECT case_id FROM budget_receipt_fingerprint WHERE fingerprint = ?", (fingerprint,)
        ).fetchone()
        if owner != payment_id:
            raise ValueError("receipt identifiers point to different payments")

    @contextmanager
    def _claim_connection(self, case: BudgetCase) -> Iterator[sqlite3.Connection]:
        conflict: _ReceiptConflictWithRoutingEvidence | None = None
        with self._connection(write=True) as connection:
            connection.execute("SAVEPOINT receipt_claim")
            try:
                yield connection
            except _ReceiptConflictWithRoutingEvidence as error:
                # Keep the same write lock while rolling back the ledger, not the routing fact.
                connection.execute("ROLLBACK TO receipt_claim")
                conflict = error
                if not case.evidence.cash_handover and case.evidence.recipient_ref is not None:
                    self._retain_direct_routing_evidence(
                        connection,
                        case.payment.decision.source_ref,
                        case.submitted_by,
                        error.fingerprint,
                        retire_provisional=False,
                    )
            connection.execute("RELEASE receipt_claim")
        if conflict is not None:
            raise conflict

    def record_claim(
        self, case: BudgetCase, *, route_id: str | None = None, fingerprint: str | None = None
    ) -> BudgetCase:
        evidence = case.evidence
        source = case.payment.decision.source_ref
        submitter = case.submitted_by
        with self._claim_connection(case) as connection:
            matched = connection.execute(
                "SELECT case_id FROM budget_claim_source WHERE source_ref = ?", (source,)
            ).fetchone()
            if matched is not None:
                existing = self._read(connection, str(matched[0]))
                verified_fingerprint = (
                    fingerprint if self._same_receipt(existing.evidence, evidence) else None
                )
                self._check_route(connection, route_id, existing.payment.id, fingerprint)
                if not evidence.cash_handover and not existing.evidence.cash_handover:
                    self._bind_receipt_fingerprint(
                        connection, verified_fingerprint, existing.payment.id
                    )
                    self._replace_provisional_routes(
                        connection, source, submitter, route_id, verified_fingerprint
                    )
                if (
                    verified_fingerprint is None
                    and fingerprint is not None
                    and not evidence.cash_handover
                    and evidence.recipient_ref is not None
                ):
                    # A direct attachment is not necessarily evidence for the case at this source.
                    self._retain_direct_routing_evidence(
                        connection, source, submitter, fingerprint, retire_provisional=False
                    )
                return existing

            matched = connection.execute(
                "SELECT id FROM budget_case WHERE recipient_ref = ? AND transaction_ref = ?",
                (evidence.recipient_ref, evidence.transaction_ref),
            ).fetchone()
            byte_match = connection.execute(
                "SELECT case_id FROM budget_receipt_fingerprint WHERE fingerprint = ?",
                (fingerprint,),
            ).fetchone()
            if matched is not None and byte_match is not None and matched[0] != byte_match[0]:
                raise ValueError("receipt identifiers point to different payments")
            matched = matched or byte_match
            if matched is not None:
                existing = self._read(connection, str(matched[0]))
                decision = case.payment.decision
                known_receipt = decision.status is ReceiptStatus.CONFIRMED
                if not self._same_receipt(existing.evidence, evidence):
                    message = "existing transaction requires manual reconciliation"
                    if fingerprint is not None:
                        raise _ReceiptConflictWithRoutingEvidence(fingerprint, message)
                    raise ValueError(message)
                if (
                    not known_receipt
                    and existing.submitted_by != case.submitted_by
                    and not existing.credits(case.submitted_by)
                ):
                    raise _ReceiptConflictWithRoutingEvidence(
                        fingerprint, "existing transaction requires manual reconciliation"
                    )
                self._check_route(connection, route_id, existing.payment.id, fingerprint)
                if known_receipt and existing.payment.decision.status is ReceiptStatus.CLAIMED:
                    existing = replace(existing, payment=existing.payment.decide(decision))
                    self._write_payment(connection, existing.payment)
                if known_receipt and existing.payment.decision.status is ReceiptStatus.NOT_RECEIVED:
                    raise _ReceiptConflictWithRoutingEvidence(
                        fingerprint, "changing a final receipt decision requires manual review"
                    )
                case = existing
            else:
                connection.execute(
                    "INSERT INTO budget_case VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        case.payment.id,
                        case.submitted_by,
                        evidence.amount,
                        evidence.paid_on.isoformat(),
                        evidence.recipient_ref,
                        evidence.transaction_ref,
                        evidence.payer_label,
                        case.submitter_label,
                        evidence.cash_handover,
                    ),
                )
                self._write_payment(connection, case.payment)
                if route_id is not None:
                    if (
                        connection.execute(
                            "SELECT 1 FROM budget_intermediary AS route "
                            "JOIN budget_direct_route_source AS direct USING (source_ref) "
                            "WHERE route.id = ?",
                            (route_id,),
                        ).fetchone()
                        is not None
                    ):
                        raise _ReceiptConflictWithRoutingEvidence(fingerprint)
                    linked = connection.execute(
                        "UPDATE budget_intermediary SET case_id = ? "
                        "WHERE id = ? AND case_id IS NULL",
                        (case.payment.id, route_id),
                    )
                    if linked.rowcount != 1:
                        raise _ReceiptConflictWithRoutingEvidence(
                            fingerprint, "intermediary route already has a different space receipt"
                        )
            connection.execute(
                "INSERT INTO budget_claim_source VALUES (?, ?)", (source, case.payment.id)
            )
            self._bind_receipt_fingerprint(connection, fingerprint, case.payment.id)
            if not evidence.cash_handover and not case.evidence.cash_handover:
                self._replace_provisional_routes(
                    connection, source, submitter, route_id, fingerprint
                )
            return case

    @staticmethod
    def _check_route(
        connection: sqlite3.Connection,
        route_id: str | None,
        payment_id: str,
        fingerprint: str | None,
    ) -> None:
        if (
            route_id is not None
            and connection.execute(
                "SELECT 1 FROM budget_intermediary WHERE id = ? AND case_id = ?",
                (route_id, payment_id),
            ).fetchone()
            is None
        ):
            raise _ReceiptConflictWithRoutingEvidence(
                fingerprint, "existing receipt needs manual reconciliation with the route"
            )

    @staticmethod
    def _same_receipt(original: ReceiptEvidence, repeated: ReceiptEvidence) -> bool:
        return replace(original, payer_label=None) == replace(repeated, payer_label=None) and (
            not original.payer_label
            or not repeated.payer_label
            or original.payer_label == repeated.payer_label
        )

    def get(self, payment_id: str) -> BudgetCase:
        with self._connection() as connection:
            return self._read(connection, payment_id)

    def contribution_history(self, resident_id: str) -> dict[date, int]:
        cases, refunds = self.report_snapshot()
        returned: dict[ContributionSource, int] = {}
        for refund in refunds:
            for refund_line in refund.lines:
                returned[refund_line.source] = (
                    returned.get(refund_line.source, 0) + refund_line.amount
                )

        totals: dict[date, int] = {}
        for case in cases:
            for position, line in enumerate(case.payment.factual_lines):
                if (
                    line.purpose is Purpose.CONTRIBUTION
                    and line.resident_id == resident_id
                    and line.period is not None
                ):
                    source = ContributionSource(case.payment.id, position)
                    net = line.amount - returned.get(source, 0)
                    totals[line.period] = totals.get(line.period, 0) + net
        return totals

    def observe_telegram_identity(
        self, actor_id: int, username: str | None, *, resident: bool
    ) -> None:
        with self._connection(write=True) as connection:
            if username is not None:
                connection.execute(
                    "UPDATE budget_telegram_identity SET username = NULL "
                    "WHERE username = ? AND actor_id <> ?",
                    (username, actor_id),
                )
            connection.execute(
                "INSERT INTO budget_telegram_identity VALUES (?, ?, ?) "
                "ON CONFLICT (actor_id) DO UPDATE "
                "SET username = excluded.username, is_resident = excluded.is_resident",
                (actor_id, username, resident),
            )

    def resident_display_names(self) -> dict[str, str]:
        with self._connection() as connection:
            return {
                str(actor_id): f"@{username}"
                for actor_id, username in connection.execute(
                    "SELECT actor_id, username FROM budget_telegram_identity "
                    "WHERE username IS NOT NULL"
                )
            }

    def resident_by_username(self, username: str) -> int | None:
        with self._connection() as connection:
            row = connection.execute(
                "SELECT actor_id FROM budget_telegram_identity "
                "WHERE username = ? AND is_resident = 1",
                (username,),
            ).fetchone()
            return int(row[0]) if row is not None else None

    def recent_claims(self, limit: int | None = 10) -> tuple[BudgetCase, ...]:
        with self._connection() as connection:
            rows = connection.execute(
                "SELECT payment.id FROM budget_case AS payment "
                "WHERE 'claimed' = ("
                "SELECT decision.status FROM budget_receipt_decision AS decision "
                "WHERE decision.case_id = payment.id ORDER BY decision.position DESC LIMIT 1"
                ") ORDER BY payment.rowid DESC LIMIT ?",
                (limit if limit is not None else -1,),
            )
            return tuple(self._read(connection, payment_id) for (payment_id,) in rows)

    def snapshot(self) -> tuple[BudgetCase, ...]:
        with self._connection() as connection:
            ids = connection.execute("SELECT id FROM budget_case ORDER BY rowid")
            return tuple(self._read(connection, case_id) for (case_id,) in ids)

    def update(
        self,
        payment_id: str,
        change: Callable[[BudgetCase], BudgetCase],
        *,
        allocation_edit: AllocationEditSource | None = None,
    ) -> BudgetCase:
        with self._connection(write=True) as connection:
            before = self._read(connection, payment_id)
            after = change(before)
            if after.payment.factual_lines != before.payment.factual_lines:
                linked = connection.execute(
                    "SELECT 1 FROM budget_refund_line WHERE payment_id = ?", (payment_id,)
                ).fetchone()
                if linked is not None:
                    raise ValueError("changing a contribution linked to a refund needs review")
                connection.execute(
                    "DELETE FROM budget_refund_limit WHERE payment_id = ?", (payment_id,)
                )
            previous, replacement = before.payment.agreed, after.payment.agreed
            if allocation_edit is not None and previous and previous != replacement:
                connection.execute(
                    "INSERT INTO budget_allocation_edit "
                    "(payment_id, actor_id, source_ref, reason, previous_lines, replacement_lines) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        payment_id,
                        allocation_edit.actor_id,
                        allocation_edit.source_ref,
                        allocation_edit.reason,
                        json.dumps([asdict(line) for line in previous], default=str),
                        json.dumps([asdict(line) for line in replacement], default=str),
                    ),
                )
            if after != before:
                self._write_payment(connection, after.payment)
            return after

    @staticmethod
    def _dnd_collection(row: tuple[str, str, str, str, str | None, str]) -> DndCollection:
        identifier, source, paid, month, master, entries = row
        return DndCollection(
            identifier,
            source,
            date.fromisoformat(paid),
            date.fromisoformat(month),
            master,
            tuple(DndEntry(item["player"], item["amount"]) for item in json.loads(entries)),
        )

    def record_dnd_collection(self, collection: DndCollection) -> DndCollection:
        with self._connection(write=True) as connection:
            existing = connection.execute(
                "SELECT * FROM budget_dnd_collection WHERE source_ref = ?", (collection.source_ref,)
            ).fetchone()
            if existing is not None:
                stored = self._dnd_collection(existing)
                if stored != replace(collection, id=stored.id):
                    raise ValueError("this source already records a different D&D collection")
                return stored
            connection.execute(
                "INSERT INTO budget_dnd_collection VALUES (?, ?, ?, ?, ?, ?)",
                (
                    collection.id,
                    collection.source_ref,
                    collection.paid_on.isoformat(),
                    collection.target_month.isoformat(),
                    collection.master,
                    json.dumps([asdict(line) for line in collection.entries], ensure_ascii=False),
                ),
            )
            return collection

    def dnd_snapshot(self) -> tuple[DndCollection, ...]:
        with self._connection() as connection:
            return tuple(
                self._dnd_collection(row)
                for row in connection.execute("SELECT * FROM budget_dnd_collection ORDER BY rowid")
            )

    def record_expense(self, expense: Expense) -> Expense:
        with self._connection(write=True) as connection:
            existing = connection.execute(
                "SELECT * FROM budget_expense WHERE source_ref = ?", (expense.source_ref,)
            ).fetchone()
            if existing is not None:
                stored = self._expense_from_row(existing)
                if stored != replace(expense, id=stored.id):
                    raise ExpenseSourceConflict("this source already records a different expense")
                return stored
            connection.execute(
                "INSERT INTO budget_expense VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    expense.id,
                    expense.source_ref,
                    expense.paid_on.isoformat(),
                    expense.target_month.isoformat(),
                    expense.amount,
                    expense.article,
                    expense.purpose,
                    expense.comment,
                ),
            )
            return expense

    def expense_snapshot(self) -> tuple[Expense, ...]:
        with self._connection() as connection:
            return tuple(
                self._expense_from_row(row)
                for row in connection.execute("SELECT * FROM budget_expense ORDER BY rowid")
            )

    @staticmethod
    def _expense_from_row(row: tuple[str, str, str, str, int, str, str, str]) -> Expense:
        expense_id, source, paid_on, month, amount, article, purpose, comment = row
        return Expense(
            expense_id,
            source,
            date.fromisoformat(paid_on),
            date.fromisoformat(month),
            amount,
            article,
            ExpensePurpose(purpose),
            comment,
        )

    def record_refund(self, refund: Refund) -> Refund:
        with self._connection(write=True) as connection:
            row = connection.execute(
                "SELECT id, amount, paid_on, recipient, source_ref, cash_location "
                "FROM budget_refund WHERE source_ref = ?",
                (refund.source_ref,),
            ).fetchone()
            if row is not None:
                existing = self._refund_from_row(*row)
                if existing != replace(refund, id=existing.id):
                    raise ValueError("source already identifies a different refund")
                return existing
            connection.execute(
                "INSERT INTO budget_refund VALUES (?, ?, ?, ?, ?, ?)",
                (
                    refund.id,
                    refund.amount,
                    refund.paid_on.isoformat(),
                    refund.recipient,
                    refund.source_ref,
                    refund.cash_location,
                ),
            )
            return refund

    def set_refund_limit(self, limit: RefundLimit) -> None:
        with self._connection(write=True) as connection:
            source = limit.source
            lines = self._read(connection, source.payment_id).payment.factual_lines
            if not 0 <= source.position < len(lines):
                raise ValueError("refund source must be a factual contribution")
            line = lines[source.position]
            if line.purpose is not Purpose.CONTRIBUTION or not 0 <= limit.amount <= line.amount:
                raise ValueError("refund limit must be within the factual contribution")
            if limit.amount < self._used_limit(connection, source):
                raise ValueError("limit cannot be below allocated refunds")
            connection.execute(
                "INSERT INTO budget_refund_limit VALUES (?, ?, ?, ?) "
                "ON CONFLICT (payment_id, position) DO UPDATE "
                "SET amount = excluded.amount, decision_ref = excluded.decision_ref",
                (source.payment_id, source.position, limit.amount, limit.decision_ref),
            )

    def allocate_refund(self, refund_id: str, lines: tuple[RefundLine, ...]) -> None:
        totals: dict[ContributionSource, int] = {}
        for line in lines:
            totals[line.source] = totals.get(line.source, 0) + line.amount
        with self._connection(write=True) as connection:
            payout = connection.execute(
                "SELECT amount FROM budget_refund WHERE id = ?", (refund_id,)
            ).fetchone()
            if payout is None:
                raise KeyError(refund_id)
            if sum(totals.values()) != payout[0]:
                raise ValueError("allocation must equal the actual refund")
            for source, amount in totals.items():
                limit = connection.execute(
                    "SELECT amount FROM budget_refund_limit WHERE payment_id = ? AND position = ?",
                    (source.payment_id, source.position),
                ).fetchone()
                if (
                    limit is None
                    or amount + self._used_limit(connection, source, excluding=refund_id) > limit[0]
                ):
                    raise ValueError("refund exceeds the agreed source limit")
            connection.execute("DELETE FROM budget_refund_line WHERE refund_id = ?", (refund_id,))
            connection.executemany(
                "INSERT INTO budget_refund_line VALUES (?, ?, ?, ?)",
                (
                    (refund_id, source.payment_id, source.position, amount)
                    for source, amount in totals.items()
                ),
            )

    def projection_checkpoint(self, destination: str) -> str | None:
        with self._connection() as connection:
            row = connection.execute(
                "SELECT fingerprint FROM budget_projection_checkpoint WHERE destination = ?",
                (destination,),
            ).fetchone()
            return str(row[0]) if row is not None else None

    def journal_revision(self) -> int:
        with self._connection() as connection:
            row = connection.execute(
                "SELECT revision FROM budget_journal_revision WHERE id = 1"
            ).fetchone()
            return int(row[0])

    def record_projection_checkpoint(self, destination: str, fingerprint: str) -> None:
        with self._connection(write=True) as connection:
            connection.execute(
                "INSERT INTO budget_projection_checkpoint VALUES (?, ?) "
                "ON CONFLICT (destination) DO UPDATE SET fingerprint = excluded.fingerprint",
                (destination, fingerprint),
            )
            connection.execute(
                "UPDATE budget_journal_revision SET revision = revision + 1 WHERE id = 1"
            )

    def report_snapshot(self) -> tuple[tuple[BudgetCase, ...], tuple[AllocatedRefund, ...]]:
        with self._connection() as connection:
            cases = tuple(
                self._read(connection, case_id)
                for (case_id,) in connection.execute("SELECT id FROM budget_case ORDER BY rowid")
            )
            refunds = []
            for row in connection.execute(
                "SELECT id, amount, paid_on, recipient, source_ref, cash_location "
                "FROM budget_refund ORDER BY rowid"
            ):
                refund = self._refund_from_row(*row)
                lines = tuple(
                    RefundLine(ContributionSource(payment_id, position), amount)
                    for payment_id, position, amount in connection.execute(
                        "SELECT payment_id, position, amount FROM budget_refund_line "
                        "WHERE refund_id = ? ORDER BY payment_id, position",
                        (refund.id,),
                    )
                )
                refunds.append(AllocatedRefund(refund, lines))
            return cases, tuple(refunds)

    @staticmethod
    def _used_limit(
        connection: sqlite3.Connection, source: ContributionSource, *, excluding: str | None = None
    ) -> int:
        (amount,) = connection.execute(
            "SELECT COALESCE(SUM(amount), 0) FROM budget_refund_line "
            "WHERE payment_id = ? AND position = ? AND (? IS NULL OR refund_id <> ?)",
            (source.payment_id, source.position, excluding, excluding),
        ).fetchone()
        return int(amount)

    @staticmethod
    def _refund_from_row(
        refund_id: str,
        amount: int,
        paid_on: str,
        recipient: str,
        source: str,
        cash_location: str | None,
    ) -> Refund:
        return Refund(
            refund_id, amount, date.fromisoformat(paid_on), recipient, source, cash_location
        )

    def record_once(self, notification: AdminNotification) -> None:
        with self._connection(write=True) as connection:
            connection.execute(
                "INSERT INTO budget_admin_notification VALUES (?, ?, ?, ?) "
                "ON CONFLICT (source_ref) DO NOTHING",
                (
                    notification.source_ref,
                    notification.destination,
                    notification.payment_id,
                    notification.reason,
                ),
            )

    def record_chat_message(
        self,
        chat_id: int,
        message_id: int,
        role: str,
        text: str,
        *,
        contribution_month: str | None = None,
    ) -> None:
        with self._connection(write=True) as connection:
            connection.execute(
                "INSERT OR IGNORE INTO budget_chat_message VALUES (?, ?, ?, ?, ?)",
                (chat_id, message_id, role, text, contribution_month),
            )
            connection.execute(
                "DELETE FROM budget_chat_message WHERE chat_id = ? AND message_id IN ("
                "SELECT message_id FROM budget_chat_message WHERE chat_id = ? "
                "ORDER BY message_id DESC LIMIT -1 OFFSET ?)",
                (chat_id, chat_id, CHAT_HISTORY_LIMIT),
            )

    def last_reply_contribution_month(self, chat_id: int, *, before: int) -> str | None:
        with self._connection() as connection:
            row = connection.execute(
                "SELECT contribution_month FROM budget_chat_message "
                "WHERE chat_id = ? AND message_id < ? AND role = 'assistant' "
                "ORDER BY message_id DESC LIMIT 1",
                (chat_id, before),
            ).fetchone()
            return str(row[0]) if row is not None and row[0] is not None else None

    def chat_history(self, chat_id: int, *, before: int) -> tuple[tuple[str, str], ...]:
        with self._connection() as connection:
            rows = connection.execute(
                "SELECT role, text FROM budget_chat_message "
                "WHERE chat_id = ? AND message_id < ? ORDER BY message_id",
                (chat_id, before),
            )
            return tuple((str(role), str(text)) for role, text in rows)

    def record_group_exchange(
        self,
        chat_id: int,
        parent_id: int | None,
        message_id: int,
        text: str,
        reply_id: int,
        reply: str,
        *,
        contribution_month: str | None = None,
    ) -> None:
        with self._connection(write=True) as connection:
            connection.executemany(
                "INSERT OR IGNORE INTO budget_group_message VALUES (?, ?, ?, ?, ?, ?)",
                (
                    (chat_id, message_id, parent_id, "user", text, None),
                    (chat_id, reply_id, message_id, "assistant", reply, contribution_month),
                ),
            )

    def record_group_context(
        self, chat_id: int, message_id: int, kind: str, text: str, slot: str | None = None
    ) -> None:
        with self._connection(write=True) as connection:
            connection.execute(
                "INSERT OR IGNORE INTO budget_group_context VALUES (?, ?, ?, ?, ?)",
                (chat_id, message_id, kind, text, slot),
            )

    def group_context(self, chat_id: int, kind: str, *, before: int = 2**63 - 1) -> tuple[str, ...]:
        with self._connection() as connection:
            rows = connection.execute(
                "SELECT text FROM budget_group_context "
                "WHERE chat_id = ? AND kind = ? AND message_id < ? "
                "ORDER BY message_id DESC LIMIT 10",
                (chat_id, kind, before),
            ).fetchall()
        return tuple(str(row[0]) for row in reversed(rows))

    def group_assistant_message(self, chat_id: int, message_id: int) -> str | None:
        with self._connection() as connection:
            row = connection.execute(
                "SELECT text FROM budget_group_context "
                "WHERE chat_id = ? AND message_id = ? AND kind = 'assistant'",
                (chat_id, message_id),
            ).fetchone()
            return str(row[0]) if row else None

    def group_publication_exists(self, chat_id: int, slot: str) -> bool:
        with self._connection() as connection:
            return (
                connection.execute(
                    "SELECT 1 FROM budget_group_context WHERE chat_id = ? AND slot = ?",
                    (chat_id, slot),
                ).fetchone()
                is not None
            )

    def group_reply_path(
        self, chat_id: int, message_id: int
    ) -> tuple[tuple[str, str, str | None], ...]:
        with self._connection() as connection:
            rows = connection.execute(
                """
                WITH RECURSIVE path AS (
                    SELECT * FROM budget_group_message WHERE chat_id = ? AND message_id = ?
                    UNION ALL
                    SELECT parent.* FROM budget_group_message AS parent JOIN path
                    ON parent.chat_id = path.chat_id AND parent.message_id = path.parent_id
                )
                SELECT role, text, contribution_month FROM path ORDER BY message_id
                """,
                (chat_id, message_id),
            )
            return tuple(
                (str(role), str(text), str(month) if month is not None else None)
                for role, text, month in rows
            )

    def accept_provider_notice(self, actor_id: int) -> None:
        with self._connection(write=True) as connection:
            connection.execute(
                "INSERT OR IGNORE INTO budget_provider_notice VALUES (?)", (actor_id,)
            )

    def has_provider_notice(self, actor_id: int) -> bool:
        with self._connection() as connection:
            return (
                connection.execute(
                    "SELECT 1 FROM budget_provider_notice WHERE actor_id = ?", (actor_id,)
                ).fetchone()
                is not None
            )

    def grant_provider_notice_exemptions(
        self, actor_ids: tuple[int, ...], granted_on: date
    ) -> None:
        with self._connection(write=True) as connection:
            connection.executemany(
                "INSERT OR IGNORE INTO budget_provider_notice_exemption VALUES (?, ?)",
                ((actor_id, granted_on.isoformat()) for actor_id in actor_ids),
            )

    def can_skip_provider_notice(self, actor_id: int) -> bool:
        with self._connection() as connection:
            return (
                connection.execute(
                    "SELECT 1 FROM budget_provider_notice WHERE actor_id = ? "
                    "UNION ALL SELECT 1 FROM budget_provider_notice_exemption WHERE actor_id = ?",
                    (actor_id, actor_id),
                ).fetchone()
                is not None
            )

    def has_accountant_card(self, source_ref: str) -> bool:
        with self._connection() as connection:
            return (
                connection.execute(
                    "SELECT 1 FROM budget_accountant_card WHERE source_ref = ?", (source_ref,)
                ).fetchone()
                is not None
            )

    def accountant_card_message(self, payment_id: str) -> tuple[int, bool] | None:
        with self._connection() as connection:
            row = connection.execute(
                "SELECT message_id, has_caption FROM budget_accountant_card_message "
                "WHERE case_id = ?",
                (payment_id,),
            ).fetchone()
            return (int(row[0]), bool(row[1])) if row is not None else None

    def record_accountant_card(
        self, source_ref: str, chat_id: int, message_id: int, payment_id: str, *, has_caption: bool
    ) -> None:
        with self._connection(write=True) as connection:
            connection.execute(
                "INSERT OR IGNORE INTO budget_message_binding VALUES (?, ?)",
                (f"telegram:{chat_id}:{message_id}", payment_id),
            )
            connection.execute(
                "INSERT OR IGNORE INTO budget_accountant_card VALUES (?)", (source_ref,)
            )
            connection.execute(
                "INSERT OR IGNORE INTO budget_accountant_card_message VALUES (?, ?, ?)",
                (payment_id, message_id, has_caption),
            )

    def bind_message(self, message_ref: str, payment_id: str) -> None:
        with self._connection(write=True) as connection:
            connection.execute(
                "INSERT INTO budget_message_binding VALUES (?, ?) "
                "ON CONFLICT (message_ref) DO NOTHING",
                (message_ref, payment_id),
            )

    def confirmations_from(self, source: str, accountant_id: int) -> tuple[BudgetCase, ...]:
        with self._connection() as connection:
            rows = connection.execute(
                "SELECT DISTINCT d.case_id FROM budget_receipt_decision AS d "
                "JOIN budget_case AS c ON c.id = d.case_id "
                "WHERE d.source_ref = ? AND d.actor_id = ? AND d.status = 'confirmed' "
                "AND c.submitted_by != ? AND EXISTS (SELECT 1 FROM budget_receipt_decision AS p "
                "WHERE p.case_id = d.case_id AND p.status = 'claimed')",
                (source, accountant_id, accountant_id),
            )
            return tuple(self._read(connection, case_id) for (case_id,) in rows)

    def queue_contribution_post(self, payment_id: str) -> None:
        with self._connection(write=True) as connection:
            connection.execute(
                "INSERT OR IGNORE INTO budget_contribution_post(case_id) VALUES (?)", (payment_id,)
            )

    def pending_contribution_posts(self) -> tuple[BudgetCase, ...]:
        with self._connection() as connection:
            rows = connection.execute(
                "SELECT case_id FROM budget_contribution_post WHERE claimed = 0 ORDER BY rowid"
            )
            return tuple(self._read(connection, case_id) for (case_id,) in rows)

    def claim_contribution_post(self, payment_id: str) -> bool:
        with self._connection(write=True) as connection:
            return (
                connection.execute(
                    "UPDATE budget_contribution_post SET claimed = 1 "
                    "WHERE case_id = ? AND claimed = 0",
                    (payment_id,),
                ).rowcount
                == 1
            )

    def confirmation_notice_claimed(self, payment_id: str) -> bool:
        with self._connection() as connection:
            return (
                connection.execute(
                    "SELECT 1 FROM budget_receipt_confirmation_notice WHERE case_id = ?",
                    (payment_id,),
                ).fetchone()
                is not None
            )

    def claim_confirmation_notice(self, payment_id: str) -> bool:
        with self._connection(write=True) as connection:
            return (
                connection.execute(
                    "INSERT OR IGNORE INTO budget_receipt_confirmation_notice VALUES (?)",
                    (payment_id,),
                ).rowcount
                == 1
            )

    def bind_receipt_media(self, payment_id: str, file_id: str, media_type: str) -> None:
        with self._connection(write=True) as connection:
            connection.execute(
                "INSERT OR IGNORE INTO budget_receipt_media VALUES (?, ?, ?)",
                (payment_id, file_id, media_type),
            )

    def receipt_media_for_payment(self, payment_id: str) -> tuple[str, str] | None:
        with self._connection() as connection:
            row = connection.execute(
                "SELECT file_id, media_type FROM budget_receipt_media WHERE case_id = ?",
                (payment_id,),
            ).fetchone()
            return (str(row[0]), str(row[1])) if row is not None else None

    def unambiguous_claim_for_actor(self, actor_id: int) -> str | None:
        with self._connection() as connection:
            rows = connection.execute(
                "SELECT payment.id FROM budget_case AS payment "
                "WHERE submitted_by = ? AND 'claimed' = ("
                "SELECT decision.status FROM budget_receipt_decision AS decision "
                "WHERE decision.case_id = payment.id ORDER BY decision.position DESC LIMIT 1"
                ") LIMIT 2",
                (actor_id,),
            ).fetchall()
            return str(rows[0][0]) if len(rows) == 1 else None

    def payment_for_message(self, message_ref: str) -> str | None:
        with self._connection() as connection:
            row = connection.execute(
                "SELECT case_id FROM budget_message_binding WHERE message_ref = ?",
                (message_ref,),
            ).fetchone()
            return str(row[0]) if row is not None else None

    def mark_notification_delivered(self, source_ref: str) -> None:
        with self._connection(write=True) as connection:
            connection.execute(
                "INSERT OR IGNORE INTO budget_notification_delivery VALUES (?)",
                (source_ref,),
            )

    def notifications(self, *, pending_only: bool = False) -> tuple[AdminNotification, ...]:
        with self._connection() as connection:
            rows = connection.execute(
                "SELECT destination, source_ref, case_id, reason "
                "FROM budget_admin_notification AS notification "
                "WHERE NOT ? OR NOT EXISTS ("
                "SELECT 1 FROM budget_notification_delivery AS delivery "
                "WHERE delivery.source_ref = notification.source_ref"
                ") ORDER BY rowid",
                (pending_only,),
            )
            return tuple(
                AdminNotification(destination, source, case_id, InabilityReason(reason))
                for destination, source, case_id, reason in rows
            )

    @staticmethod
    def _read(connection: sqlite3.Connection, payment_id: str) -> BudgetCase:
        case = connection.execute(
            "SELECT submitted_by, claimed_amount, paid_on, recipient_ref, "
            "transaction_ref, payer_label, submitter_label, cash_handover "
            "FROM budget_case WHERE id = ?",
            (payment_id,),
        ).fetchone()
        if case is None:
            raise KeyError(payment_id)
        submitted_by, amount, paid_on, recipient_ref, transaction_ref, payer, submitter, cash = case
        decision_rows = connection.execute(
            "SELECT status, source_ref, actor_id, received_amount, received_on "
            "FROM budget_receipt_decision WHERE case_id = ? ORDER BY position",
            (payment_id,),
        )
        decisions = tuple(
            ReceiptDecision(
                ReceiptStatus(status),
                source_ref,
                actor_id,
                received_amount,
                date.fromisoformat(received_on) if received_on is not None else None,
            )
            for status, source_ref, actor_id, received_amount, received_on in decision_rows
        )
        allocations: dict[str, list[AllocationLine]] = {"candidate": [], "agreed": []}
        for kind, purpose, value, period, resident_id, tariff_id, comment in connection.execute(
            "SELECT kind, purpose, amount, period, resident_id, tariff_version_id, comment "
            "FROM budget_allocation WHERE case_id = ? ORDER BY position",
            (payment_id,),
        ):
            allocations[kind].append(
                AllocationLine(
                    Purpose(purpose),
                    value,
                    date.fromisoformat(period) if period is not None else None,
                    resident_id,
                    tariff_id,
                    comment,
                )
            )
        payment = Payment(
            payment_id,
            amount,
            decisions,
            tuple(allocations["candidate"]),
            tuple(allocations["agreed"]),
        )
        return BudgetCase(
            payment,
            submitted_by,
            ReceiptEvidence(
                amount,
                date.fromisoformat(paid_on),
                recipient_ref,
                transaction_ref,
                payer,
                cash_handover=bool(cash),
            ),
            submitter,
        )

    @staticmethod
    def _write_payment(connection: sqlite3.Connection, payment: Payment) -> None:
        connection.executemany(
            "INSERT INTO budget_receipt_decision VALUES (?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT (case_id, position) DO NOTHING",
            (
                (
                    payment.id,
                    index,
                    decision.status,
                    decision.source_ref,
                    decision.actor_id,
                    decision.received_amount,
                    decision.received_on.isoformat() if decision.received_on else None,
                )
                for index, decision in enumerate(payment.decisions)
            ),
        )
        connection.execute("DELETE FROM budget_allocation WHERE case_id = ?", (payment.id,))
        connection.executemany(
            "INSERT INTO budget_allocation VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                (
                    payment.id,
                    kind,
                    index,
                    line.purpose,
                    line.amount,
                    line.period.isoformat() if line.period else None,
                    line.resident_id,
                    line.tariff_version_id,
                    line.comment,
                )
                for kind, lines in (("candidate", payment.candidate), ("agreed", payment.agreed))
                for index, line in enumerate(lines)
            ),
        )
