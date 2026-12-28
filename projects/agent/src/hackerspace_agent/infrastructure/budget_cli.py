import argparse
import asyncio
import hashlib
import json
import mimetypes
import os
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path
from uuid import uuid4
from zoneinfo import ZoneInfo

from hackerspace_backend.application.budget import Budget, BudgetRoles, BudgetTurn
from hackerspace_backend.domain.budget_payment import Payment

from hackerspace_agent.budget_loop import BudgetLoop, Json, Request
from hackerspace_agent.infrastructure.budget_bridge import BUDGET_TOOLS, BudgetBridge
from hackerspace_agent.infrastructure.budget_runtime import build_budget_components
from hackerspace_agent.infrastructure.budget_telegram import ReceiptReader
from hackerspace_agent.infrastructure.config import ConfigurationError, load_budget_config

_ROLE_IDS = {"resident": 201, "guest": 205, "accountant": 202, "admin": 203, "events": 204}
# The offline CLI cannot read Telegram chat membership.
CLI_TOOLS = tuple(tool for tool in BUDGET_TOOLS if tool.name != "read_resident_count")


def _actor(role: str | None, actor_id: int | None, roles: BudgetRoles) -> tuple[int, bool]:
    configured = {
        "accountant": roles.accountant_id,
        "admin": roles.administrator_id,
        "events": roles.events_lead_id,
    }
    actor = (
        actor_id if actor_id is not None else configured.get(role or "", _ROLE_IDS[role or "guest"])
    )
    if actor <= 0:
        raise ValueError("actor ID must be positive")
    if role in configured and actor != configured[role]:
        raise ValueError("set the matching role ID or omit --actor-id")
    if role in {"resident", "guest"} and actor in configured.values():
        raise ValueError("resident or guest ID conflicts with a privileged role")
    return actor, role == "resident"


def _settings(path: Path, env: Mapping[str, str]) -> dict[str, str]:
    settings: dict[str, str] = {}
    if path.is_file():
        for line in path.read_text(encoding="utf-8").splitlines():
            key, sep, value = line.removeprefix("export ").partition("=")
            if sep and key.startswith("HACKERSPACE_"):
                settings[key] = value.strip().strip("'" + '"')
    return settings | dict(env)


def _payment_state(payment: Payment) -> dict[str, Json]:
    return {
        "status": payment.decision.status,
        "plan_kzt": payment.plan_amount,
        "cash_kzt": payment.cash_amount,
        "factual_lines": [
            {
                "amount": line.amount,
                "purpose": line.purpose,
                "month": line.period.isoformat() if line.period else None,
            }
            for line in payment.factual_lines
        ],
    }


async def run_turn(
    service: Budget,
    loop: BudgetLoop,
    reader: ReceiptReader,
    turn: BudgetTurn,
    message: str,
    attachment: Path | None,
) -> dict[str, Json]:
    receipt = None
    fingerprint = None
    if attachment is not None:
        media = mimetypes.guess_type(str(attachment))[0]
        if media not in {"application/pdf", "image/jpeg", "image/png", "image/webp"}:
            raise ValueError("receipt must be a PDF, JPEG, PNG or WEBP")
        content = attachment.read_bytes()
        receipt = await reader.extract(content, media)
        fingerprint = hashlib.sha256(content).hexdigest()
    bridge = BudgetBridge(service, turn, receipt, fingerprint)
    result = await loop.run(Request(message, receipt), bridge)
    output: dict[str, Json] = {
        "reply": result.reply,
        "case": bridge.payment_id,
        "inability": result.inability,
        "tools": [
            {"name": exchange.call.name, "outcome": exchange.result.outcome}
            for exchange in result.exchanges
        ],
    }
    if bridge.payment_id and result.inability is None:
        from dataclasses import replace

        case = service.read_case(replace(turn, payment_id=bridge.payment_id))
        output["payment"] = _payment_state(case.payment)
    return output


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Exercise the budget agent with local test actors."
    )
    parser.add_argument(
        "--db", type=Path, required=True, help="SQLite database for this local test"
    )
    parser.add_argument("--env-file", type=Path, default=Path(".env"))
    parser.add_argument("--role", choices=tuple(_ROLE_IDS))
    parser.add_argument("--actor-id", type=int)
    parser.add_argument("--accountant-id", type=int, default=_ROLE_IDS["accountant"])
    parser.add_argument("--admin-id", type=int, default=_ROLE_IDS["admin"])
    parser.add_argument("--events-id", type=int, default=_ROLE_IDS["events"])
    parser.add_argument("--recipient", help="expected space recipient as printed on the receipt")
    parser.add_argument("--case", help="case ID returned by a previous invocation")
    parser.add_argument("--source-ref", help="reuse this value to replay the same incoming turn")
    parser.add_argument("--receipt", type=Path)
    parser.add_argument("message", nargs="?", default="")
    args = parser.parse_args()
    if args.role is None and args.actor_id is None:
        parser.error("provide --role or --actor-id")
    if not args.message and args.receipt is None:
        parser.error("provide a message, --receipt, or both")
    roles = BudgetRoles(args.accountant_id, args.admin_id, args.events_id)
    if len({roles.accountant_id, roles.administrator_id, roles.events_lead_id}) != 3:
        parser.error("configure distinct test role IDs")
    settings = _settings(args.env_file, os.environ)
    settings.update(
        HACKERSPACE_BUDGET_ENABLED="1",
        HACKERSPACE_BUDGET_DB=str(args.db),
        HACKERSPACE_ACCOUNTANT_ID=str(roles.accountant_id),
        HACKERSPACE_BOT_ADMIN_ID=str(roles.administrator_id),
        HACKERSPACE_EVENTS_LEAD_ID=str(roles.events_lead_id),
        HACKERSPACE_RESIDENT_CHAT_ID="-1",
    )
    if args.recipient:
        settings["HACKERSPACE_BUDGET_RECIPIENTS"] = args.recipient
    try:
        actor, resident = _actor(args.role, args.actor_id, roles)
        config = load_budget_config(settings)
        assert config is not None
        service, _, provider = build_budget_components(config)
        turn = BudgetTurn(
            actor,
            f"cli:{args.source_ref or uuid4().hex}",
            resident,
            args.case,
            datetime.now(ZoneInfo("Asia/Almaty")).date(),
            f"test-{actor}",
        )
        output = asyncio.run(
            run_turn(
                service,
                BudgetLoop(provider, CLI_TOOLS),
                provider,
                turn,
                args.message,
                args.receipt,
            )
        )
    except (ConfigurationError, OSError, ValueError, KeyError, PermissionError) as error:
        parser.error(str(error))
    print(json.dumps(output, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
