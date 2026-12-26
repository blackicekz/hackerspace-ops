import logging
from dataclasses import replace
from datetime import date

from hackerspace_backend.application.budget import (
    Budget,
    BudgetCase,
    BudgetTurn,
    ExpenseSourceConflict,
    InabilityReason,
    ReceiptEvidence,
    RecipientMismatch,
)
from hackerspace_backend.domain.budget_dnd import DndEntry
from hackerspace_backend.domain.budget_expense import ExpensePurpose
from hackerspace_backend.domain.budget_payment import AllocationLine, Purpose, ReceiptStatus
from hackerspace_backend.domain.budget_refund import ContributionSource, RefundLimit, RefundLine

from hackerspace_agent.budget_arguments import validate_arguments
from hackerspace_agent.budget_loop import Call, Json, Outcome, Tool, ToolResult
from hackerspace_agent.budget_trace import trace
from hackerspace_agent.infrastructure.budget_analytics import AnalyticsTurn
from hackerspace_agent.infrastructure.budget_statistics import (
    JOURNAL_TOOL,
    MONTHLY_CONTRIBUTIONS_TOOL,
    RESIDENT_COUNT_TOOL,
    MemberCount,
    monthly_contributions,
    read_journal,
    resident_count,
)
from hackerspace_agent.resources import RESOURCES_SCREEN


def _schema(properties: dict[str, Json], required: list[Json]) -> dict[str, Json]:
    return {
        "type": "object",
        "properties": properties,
        "required": required,
        "additionalProperties": False,
    }


_DECISION_TOOLS = frozenset(
    {"record_known_receipt", "confirm_receipt", "confirm_receipts", "mark_not_received"}
)
_DECISION_REJECTED = "Решение о поступлении не записано. Проверьте выбранный платёж, сумму и дату."
_EXPENSE_REJECTED = "Расход не записан. Проверьте дату, сумму, статью и описание расхода."

_TEXT: dict[str, Json] = {"type": "string"}
_VALUE_TEXT: dict[str, Json] = {"type": "string", "minLength": 1}
_AMOUNT: dict[str, Json] = {"type": "integer", "minimum": 1}
_LINE = _schema(
    {
        "purpose": {"type": "string", "enum": ["contribution", "donation"]},
        "amount": _AMOUNT,
        "period": _VALUE_TEXT,
        "resident_id": _TEXT,
        "tariff_version_id": _TEXT,
        "comment": _TEXT,
    },
    ["purpose", "amount"],
)
_SOURCE_FIELDS: dict[str, Json] = {
    "payment_id": _VALUE_TEXT,
    "position": {"type": "integer", "minimum": 0},
}
_REFUND_LINE = _schema({**_SOURCE_FIELDS, "amount": _AMOUNT}, ["position", "amount"])
BUDGET_TOOLS = (
    RESIDENT_COUNT_TOOL,
    MONTHLY_CONTRIBUTIONS_TOOL,
    Tool(
        "show_resources",
        "Show the static Black Ice directory for the budget link, channel, address, directions "
        "or questions about current events.",
        _schema({}, []),
    ),
    JOURNAL_TOOL,
    Tool(
        "record_claim",
        "Record the reported transfer. Omit receipt fields when an attachment is present. "
        "For a text statement supply amount, ISO date and the actual recipient reference.",
        _schema(
            {
                "amount": _AMOUNT,
                "paid_on": _VALUE_TEXT,
                "recipient": _TEXT,
                "transaction_ref": _TEXT,
                "payer_label": _TEXT,
                "currency": _VALUE_TEXT,
                "route_id": _TEXT,
            },
            [],
        ),
    ),
    Tool(
        "record_cash_claim",
        "Record a resident's explicit statement that they actually handed KZT cash "
        "to Nikolay, the accountant. No receipt or account number is needed. "
        "Use the stated date when supplied. Otherwise the backend uses the local message date.",
        _schema({"amount": _AMOUNT, "paid_on": _VALUE_TEXT}, ["amount"]),
    ),
    Tool(
        "record_intermediary_transfer",
        "Record a transfer to an intermediary without creating a space receipt. "
        "Ask for the intermediary @username, asset and amount when absent.",
        _schema(
            {
                "intermediary_id": _AMOUNT,
                "intermediary_username": _TEXT,
                "asset": _TEXT,
                "reported_amount": _TEXT,
                "period": _VALUE_TEXT,
            },
            ["asset", "reported_amount"],
        ),
    ),
    Tool(
        "record_allocation",
        "Record the proposed or agreed split. Contribution periods are first-of-month ISO dates. "
        "Omit period for donations; the backend uses the payment month. "
        "When the submitter explicitly says the contribution is for themself, use resident_id "
        "'self' even if their resident role is unavailable. For another resident use the stated "
        "@username. Do not infer self when the beneficiary is unclear.",
        _schema({"lines": {"type": "array", "items": _LINE}, "reason": _TEXT}, ["lines"]),
    ),
    Tool(
        "record_known_receipt",
        "Record a confirmed incoming transfer reported directly by the accountant. "
        "Use confirm_receipt if the turn is already bound to a payment. Omit receipt fields "
        "when there is an attachment. For text supply amount, ISO date and the payer name.",
        _schema(
            {
                "amount": _AMOUNT,
                "received_on": _VALUE_TEXT,
                "payer_label": _TEXT,
                "currency": _VALUE_TEXT,
                "recipient": _TEXT,
                "transaction_ref": _TEXT,
            },
            [],
        ),
    ),
    Tool(
        "select_payment",
        "Bind this turn to a payment by its exact ID explicitly supplied by the accountant "
        "or selected from backend results. Read the payment and its factual contribution "
        "positions before confirming, rejecting or allocating a refund.",
        _schema({"payment_id": _TEXT}, ["payment_id"]),
    ),
    Tool(
        "confirm_receipt",
        "Record the accountant's explicit confirmation of actual receipt with an ISO date.",
        _schema({"amount": _AMOUNT, "received_on": _TEXT}, ["amount", "received_on"]),
    ),
    Tool(
        "list_pending_receipts",
        "List all payments awaiting the accountant, with case IDs, payers, amounts and dates.",
        _schema({}, []),
    ),
    Tool(
        "confirm_receipts",
        "Confirm a selected batch of payments at the reported amounts and dates. "
        "Use only case IDs from the backend or supplied explicitly by the accountant. "
        "This confirms receipt; it does not agree allocation.",
        _schema(
            {"payment_ids": {"type": "array", "minItems": 1, "items": _TEXT}},
            ["payment_ids"],
        ),
    ),
    Tool("mark_not_received", "Record the accountant's explicit nonreceipt.", _schema({}, [])),
    Tool(
        "record_dnd_collection",
        "Record an actual D&D collection reported by the accountant. "
        "Use one row per reported payment, one batch per report, and an explicit cash location. "
        "For a group paying one total, keep one row with the named payer and agreed total. "
        "Never use this for a game master's settlement or for resident dues.",
        _schema(
            {
                "paid_on": _TEXT,
                "target_month": _TEXT,
                "cash_location": {"type": "string", "enum": ["space", "game_master"]},
                "master": _TEXT,
                "lines": {
                    "type": "array",
                    "minItems": 1,
                    "items": _schema({"player": _TEXT, "amount": _AMOUNT}, ["player", "amount"]),
                },
            },
            ["paid_on", "target_month", "cash_location", "lines"],
        ),
    ),
    Tool(
        "record_expense",
        "Record a completed expense. Requires accountant or expense_recorder in context.roles. "
        "For rent, utilities, internet, "
        "cleaning and supplies use Аренда, Коммуналка, Интернет, Клининг or Хознужды. "
        "For purchases use Мебель, Оборудование or Хобби. Use Депозит or a specific article "
        "for other one-off payments. For supplies, purchases and one-off payments include "
        "a comment. Use ISO dates. Omit amount and paid_on when the current KZT receipt "
        "contains them. The target period defaults to the month of payment.",
        _schema(
            {
                "amount": _AMOUNT,
                "paid_on": _VALUE_TEXT,
                "target_month": _VALUE_TEXT,
                "article": _TEXT,
                "purpose": {"type": "string", "enum": [item.value for item in ExpensePurpose]},
                "comment": _TEXT,
            },
            ["article", "purpose"],
        ),
    ),
    Tool(
        "record_refund",
        "Record only a refund the accountant says was actually paid. Return its reference.",
        _schema(
            {"amount": _AMOUNT, "paid_on": _TEXT, "recipient": _TEXT},
            ["amount", "paid_on", "recipient"],
        ),
    ),
    Tool(
        "set_refund_limit",
        "Set the accountant's total eligibility limit for an identified factual contribution.",
        _schema(
            {**_SOURCE_FIELDS, "amount": {"type": "integer", "minimum": 0}}, ["position", "amount"]
        ),
    ),
    Tool(
        "allocate_refund",
        "Associate an actual refund with factual contribution rows. Use the refund reference "
        "provided by the accountant or returned by record_refund in this turn.",
        _schema(
            {"refund_id": _VALUE_TEXT, "lines": {"type": "array", "items": _REFUND_LINE}},
            ["lines"],
        ),
    ),
)


def _text(data: dict[str, Json], key: str) -> str | None:
    value = data.get(key)
    if value is None or isinstance(value, str):
        return value
    raise ValueError(f"{key} must be text")


def _required_text(data: dict[str, Json], key: str) -> str:
    value = _text(data, key)
    if not value:
        raise ValueError(f"{key} is required")
    return value


def _integer(data: dict[str, Json], key: str, *, minimum: int) -> int:
    value = data.get(key)
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ValueError(f"{key} must be an integer of at least {minimum}")
    return value


def _amount(data: dict[str, Json]) -> int:
    return _integer(data, "amount", minimum=1)


def _rows(data: dict[str, Json]) -> tuple[dict[str, Json], ...]:
    rows = data.get("lines")
    if not isinstance(rows, list):
        raise ValueError("allocation lines are required")
    objects = []
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("invalid allocation line")
        objects.append(row)
    return tuple(objects)


def _attachment_recipient(attachment: dict[str, Json]) -> str | None:
    return _text(attachment, "recipient_account") or _text(attachment, "recipient")


def _receipt_evidence(
    data: dict[str, Json],
    attachment: dict[str, Json] | None,
    date_key: str,
) -> ReceiptEvidence:
    if attachment is None:
        return ReceiptEvidence(
            _amount(data),
            date.fromisoformat(_required_text(data, date_key)),
            _text(data, "recipient"),
            _text(data, "transaction_ref"),
            _text(data, "payer_label"),
            (_text(data, "currency") or "KZT").upper(),
        )
    amount = _required_text(attachment, "amount")
    currency = _required_text(attachment, "currency").upper()
    return ReceiptEvidence(
        int(amount),
        date.fromisoformat(_required_text(attachment, "date")),
        _attachment_recipient(attachment),
        _text(attachment, "transaction_ref"),
        _text(attachment, "sender"),
        currency,
    )


def _allocation(data: dict[str, Json]) -> tuple[AllocationLine, ...]:
    lines = []
    for row in _rows(data):
        period = _text(row, "period")
        lines.append(
            AllocationLine(
                Purpose(_required_text(row, "purpose")),
                _amount(row),
                date.fromisoformat(period) if period is not None else None,
                _text(row, "resident_id"),
                _text(row, "tariff_version_id"),
                _text(row, "comment") or "",
            )
        )
    return tuple(lines)


def _view(case: BudgetCase) -> dict[str, Json]:
    payment = case.payment
    lines = payment.candidate or payment.agreed
    return {
        "case_id": payment.id,
        "status": payment.decision.status,
        "claimed_amount": payment.claimed_amount,
        "payer_label": case.evidence.payer_label,
        "method": "cash" if case.evidence.cash_handover else "transfer",
        "confirmed_amount": payment.cash_amount,
        "factual_contributions": [
            {"position": position, "amount": line.amount, "period": line.period.isoformat()}
            for position, line in enumerate(payment.factual_lines)
            if line.purpose is Purpose.CONTRIBUTION and line.period is not None
        ],
        "allocation_state": "proposed" if payment.candidate else "agreed" if lines else "missing",
        "lines": [
            {
                "position": position,
                "purpose": line.purpose,
                "amount": line.amount,
                "period": line.period.isoformat() if line.period is not None else None,
                "resident_id": line.resident_id,
                "tariff_version_id": line.tariff_version_id,
                "comment": line.comment,
            }
            for position, line in enumerate(lines)
        ],
    }


class BudgetBridge:
    """Compose the assistant's tools with backend use cases in the local runtime."""

    def __init__(
        self,
        budget: Budget,
        turn: BudgetTurn,
        attachment: dict[str, Json] | None = None,
        attachment_fingerprint: str | None = None,
        *,
        member_count: MemberCount | None = None,
        last_contribution_month: str | None = None,
        analytics: AnalyticsTurn | None = None,
        referenced_residents: tuple[str, ...] = (),
    ) -> None:
        self._budget = budget
        self._turn = turn
        self._attachment = attachment
        self._attachment_fingerprint = attachment_fingerprint
        self._refund_id: str | None = None
        self.newly_factual_payment_id: str | None = None
        self._member_count = member_count
        self._last_contribution_month = last_contribution_month
        self._analytics = analytics
        self._referenced_residents = referenced_residents

    @property
    def payment_id(self) -> str | None:
        return self._turn.payment_id

    def _receipt_destination(self) -> str:
        recipient = _attachment_recipient(self._attachment) if self._attachment else None
        if recipient is None:
            return "unknown"
        return "space" if self._budget.is_configured_recipient(recipient) else "different"

    async def read_context(self) -> dict[str, Json]:
        context: dict[str, Json] = {"roles": list(self._budget.capabilities(self._turn))}
        if self._referenced_residents:
            context["referenced_residents"] = list(self._referenced_residents)
        if self._attachment is not None:
            context["receipt_destination"] = self._receipt_destination()
        context["tariffs"] = [
            {"id": tariff.id, "name": tariff.name, "amount": tariff.amount}
            for tariff in self._budget.tariff_options(self._turn)
        ]
        context["contributions_by_month"] = {
            period.strftime("%Y-%m"): amount
            for period, amount in self._budget.contribution_history(self._turn).items()
        }
        if self._last_contribution_month is not None:
            context["last_contribution_summary_month"] = self._last_contribution_month
        if self._turn.local_date is not None:
            context["today"] = self._turn.local_date.isoformat()
        if self.payment_id is not None:
            context["payment"] = _view(self._budget.read_case(self._turn))
        return context

    def _record_expense(self, data: dict[str, Json]) -> ToolResult:
        receipt = self._attachment or {}
        kzt_receipt = (_text(receipt, "currency") or "").upper() == "KZT"
        paid = _text(data, "paid_on")
        if paid is None and kzt_receipt:
            paid = _text(receipt, "date")
        if paid is None:
            return ToolResult(
                Outcome.CLARIFY,
                {"reason": "expense_payment_date_missing"},
                "Расход не записан. Уточните дату оплаты.",
            )
        if data.get("amount") is None:
            receipt_amount = _text(receipt, "amount") if kzt_receipt else None
            if receipt_amount is None:
                return ToolResult(
                    Outcome.CLARIFY,
                    {"reason": "expense_amount_missing"},
                    "Расход не записан. Уточните сумму в тенге.",
                )
            amount = int(receipt_amount)
        else:
            amount = _amount(data)
        target = _text(data, "target_month")
        expense = self._budget.record_expense(
            self._turn,
            paid_on=date.fromisoformat(paid),
            amount=amount,
            article=_required_text(data, "article"),
            purpose=ExpensePurpose(_required_text(data, "purpose")),
            target_month=date.fromisoformat(target) if target is not None else None,
            comment=_text(data, "comment") or "",
        )
        formatted_amount = f"{expense.amount:,}".replace(",", "\u202f")
        return ToolResult(
            Outcome.OK,
            {
                "expense_id": expense.id,
                "status": "Факт",
                "amount_kzt": expense.amount,
                "paid_on": expense.paid_on.isoformat(),
                "target_month": expense.target_month.isoformat(),
            },
            f"Расход записан: {formatted_amount} ₸. "
            f"Дата оплаты: {expense.paid_on:%d.%m.%Y}. "
            f"Месяц учёта: {expense.target_month:%m.%Y}.",
        )

    async def execute(self, call: Call) -> ToolResult:
        if call.name == "report_journal" and self._analytics is not None:
            return await self._analytics.execute(self._budget, self._turn, call)
        data = call.arguments
        try:
            match call.name:
                case _ if (invalid := validate_arguments(call, BUDGET_TOOLS)) is not None:
                    if call.name == "record_expense":
                        field = invalid.data["field"]
                        message = _EXPENSE_REJECTED
                        if field == "paid_on":
                            message = "Расход не записан. Проверьте дату оплаты."
                        elif field == "amount":
                            message = "Расход не записан. Проверьте сумму в тенге."
                        return replace(invalid, final_reply=message)
                    if call.name in _DECISION_TOOLS:
                        return replace(invalid, final_reply=_DECISION_REJECTED)
                    return invalid
                case "read_resident_count":
                    return await resident_count(self._budget, self._turn, self._member_count)
                case "read_monthly_contributions":
                    return monthly_contributions(self._budget, self._turn, call)
                case "show_resources":
                    return ToolResult(Outcome.OK, {"directory": RESOURCES_SCREEN})
                case "read_journal":
                    return read_journal(self._budget, self._turn, call)
                case "record_claim":
                    case = self._budget.record_assertion(
                        self._turn,
                        _receipt_evidence(data, self._attachment, "paid_on"),
                        route_id=_text(data, "route_id"),
                        fingerprint=self._attachment_fingerprint,
                    )
                    self._turn = replace(self._turn, payment_id=case.payment.id)
                case "record_cash_claim":
                    if self._attachment is not None:
                        raise ValueError("record cash handover from a text statement")
                    paid_on = _text(data, "paid_on")
                    case = self._budget.record_cash_claim(
                        self._turn,
                        amount=_amount(data),
                        paid_on=date.fromisoformat(paid_on) if paid_on is not None else None,
                    )
                    self._turn = replace(self._turn, payment_id=case.payment.id)
                case "record_intermediary_transfer":
                    if self._receipt_destination() == "space":
                        trace("receipt.intermediary_rejected", reason="configured_recipient")
                        return ToolResult(
                            Outcome.CLARIFY,
                            {"reason": "direct_space_receipt", "next_tool": "record_claim"},
                        )
                    period = _text(data, "period")
                    transfer = self._budget.record_intermediary(
                        self._turn,
                        intermediary_id=(
                            _integer(data, "intermediary_id", minimum=1)
                            if data.get("intermediary_id") is not None
                            else None
                        ),
                        intermediary_username=_text(data, "intermediary_username"),
                        asset=_required_text(data, "asset"),
                        reported_amount=_required_text(data, "reported_amount"),
                        period=date.fromisoformat(period) if period else None,
                    )
                    return ToolResult(
                        Outcome.OK,
                        {"route_id": transfer.id, "status": "awaiting_space_transfer"},
                    )
                case "record_allocation":
                    before = self._budget.read_case(self._turn) if self.payment_id else None
                    case = self._budget.record_allocation(
                        self._turn, _allocation(data), reason=_text(data, "reason")
                    )
                    if (
                        before is not None
                        and not before.payment.factual_lines
                        and case.payment.factual_lines
                    ):
                        self.newly_factual_payment_id = case.payment.id
                case "record_known_receipt":
                    case = self._budget.record_known_receipt(
                        self._turn,
                        _receipt_evidence(data, self._attachment, "received_on"),
                        fingerprint=self._attachment_fingerprint,
                    )
                    self._turn = replace(self._turn, payment_id=case.payment.id)
                case "select_payment":
                    payment_id = _required_text(data, "payment_id")
                    case = self._budget.select_accountant_case(self._turn, payment_id)
                    self._turn = replace(self._turn, payment_id=case.payment.id)
                case "confirm_receipt":
                    case = self._budget.record_receipt_decision(
                        self._turn,
                        ReceiptStatus.CONFIRMED,
                        received_amount=_amount(data),
                        received_on=date.fromisoformat(_required_text(data, "received_on")),
                    )
                case "list_pending_receipts":
                    pending = self._budget.pending_receipts(self._turn)
                    return ToolResult(
                        Outcome.OK,
                        {
                            "pending": [
                                {
                                    "case_id": item.payment.id,
                                    "amount": item.payment.claimed_amount,
                                    "reported_date": item.evidence.paid_on.isoformat(),
                                    "payer": item.evidence.payer_label or item.submitter_label,
                                    "submitted_by": item.submitted_by,
                                }
                                for item in pending
                            ]
                        },
                    )
                case "confirm_receipts":
                    ids = data.get("payment_ids")
                    if not isinstance(ids, list) or not all(isinstance(item, str) for item in ids):
                        raise ValueError("provide the selected payment IDs")
                    results = self._budget.confirm_receipts(
                        self._turn, tuple(item for item in ids if isinstance(item, str))
                    )
                    return ToolResult(
                        Outcome.OK,
                        {
                            "results": [
                                {
                                    "case_id": item.payment_id,
                                    "status": item.status,
                                    "cash_kzt": item.cash_kzt,
                                    "has_factual_rows": item.has_factual_rows,
                                }
                                for item in results
                            ]
                        },
                    )
                case "mark_not_received":
                    case = self._budget.record_receipt_decision(
                        self._turn, ReceiptStatus.NOT_RECEIVED
                    )
                case "record_dnd_collection":
                    location = _required_text(data, "cash_location")
                    master = _text(data, "master")
                    if location == "game_master":
                        master = _required_text(data, "master")
                    elif location == "space":
                        master = None
                    else:
                        raise ValueError("choose who received the D&D collection")
                    collection = self._budget.record_dnd_collection(
                        self._turn,
                        paid_on=date.fromisoformat(_required_text(data, "paid_on")),
                        target_month=date.fromisoformat(_required_text(data, "target_month")),
                        master=master,
                        entries=tuple(
                            DndEntry(_required_text(row, "player"), _amount(row))
                            for row in _rows(data)
                        ),
                    )
                    return ToolResult(
                        Outcome.OK,
                        {
                            "status": "Факт",
                            "rows": len(collection.entries),
                            "turnover_kzt": collection.turnover,
                            "cash_location": location,
                        },
                    )
                case "record_expense":
                    return self._record_expense(data)
                case "record_refund":
                    refund = self._budget.record_refund(
                        self._turn,
                        amount=_amount(data),
                        paid_on=date.fromisoformat(_required_text(data, "paid_on")),
                        recipient=_required_text(data, "recipient"),
                    )
                    self._refund_id = refund.id
                    return ToolResult(
                        Outcome.OK, {"refund_id": refund.id, "actual_refund": refund.amount}
                    )
                case "set_refund_limit":
                    source = self._contribution_source(data)
                    amount = _integer(data, "amount", minimum=0)
                    self._budget.set_refund_limit(
                        self._turn, RefundLimit(source, amount, self._turn.source_ref)
                    )
                    return ToolResult(Outcome.OK, {"refund_limit": amount})
                case "allocate_refund":
                    refund_id = _text(data, "refund_id") or self._refund_id
                    if not refund_id:
                        raise ValueError("identify the actual refund before allocating it")
                    refund_lines = tuple(
                        RefundLine(self._contribution_source(row), _amount(row))
                        for row in _rows(data)
                    )
                    self._budget.allocate_refund(self._turn, refund_id, refund_lines)
                    return ToolResult(Outcome.OK, {"refund_id": refund_id, "allocated": True})
                case _:
                    return ToolResult(Outcome.UNSUPPORTED, {})
        except PermissionError:
            return ToolResult(Outcome.FORBIDDEN, {})
        except RecipientMismatch:
            question = (
                "Получатель в чеке отличается от реквизитов спейса. "
                "Вы уверены, что это правильная квитанция?"
            )
            return ToolResult(
                Outcome.CLARIFY,
                {"reason": "recipient_mismatch", "question": question},
                final_reply=question if call.name == "record_known_receipt" else None,
            )
        except ExpenseSourceConflict:
            return ToolResult(
                Outcome.CLARIFY,
                {"reason": "expense_source_conflict"},
                "По этому сообщению уже записан расход с другими данными. Запись не изменена.",
            )
        except OSError as error:
            trace("backend.io_error", level=logging.ERROR, error=error)
            return ToolResult(Outcome.FAILED, {})
        except (ValueError, KeyError) as error:
            if call.name == "record_expense":
                return ToolResult(
                    Outcome.CLARIFY,
                    {"reason": "invalid_expense_details"},
                    _EXPENSE_REJECTED,
                )
            return ToolResult(
                Outcome.CLARIFY,
                {"detail": str(error)},
                final_reply=_DECISION_REJECTED if call.name in _DECISION_TOOLS else None,
            )
        return ToolResult(Outcome.OK, _view(case))

    def _contribution_source(self, data: dict[str, Json]) -> ContributionSource:
        payment_id = _text(data, "payment_id") or self.payment_id
        if not payment_id:
            raise ValueError("identify the source payment")
        return ContributionSource(payment_id, _integer(data, "position", minimum=0))

    async def report_inability(self, reason: Outcome) -> None:
        self._budget.report_inability(self._turn, InabilityReason(reason.value))
