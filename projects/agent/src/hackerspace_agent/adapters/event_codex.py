import asyncio
import json
from collections.abc import Callable
from typing import cast

from hackerspace_agent.budget_loop import Json

_EVENT_TEXT_FIELDS = (
    "title",
    "description",
    "starts_at",
    "ends_at",
    "start_local_time",
    "end_local_time",
    "venue",
    "public_contact",
    "payment_instructions",
)
_EVENT_FIELDS: dict[str, Json] = {
    **{key: {"type": ["string", "null"]} for key in _EVENT_TEXT_FIELDS},
    "channel": {"type": ["string", "null"], "enum": ["main", "dnd", None]},
    "participation": {
        "type": ["string", "null"],
        "enum": ["paid", "minimum", "free", "donation", None],
    },
    "weekly_count": {"type": ["integer", "null"]},
    "fee_kzt": {"type": ["integer", "null"]},
    "cover_date_color": {"type": ["string", "null"], "enum": ["white", "red", "green", None]},
    "missing": {"type": "array", "items": {"type": "string"}},
}
_INSTRUCTIONS = (
    "Extract public facts for one event in the Black Ice hackerspace. "
    "Use the supplied current draft and the new message. Keep established facts unless "
    "the author changes them. Review feedback is context for the author's requested changes; "
    "Exclude internal remarks from public fields. Interpret dates relative to the local time in "
    "Asia/Almaty, and return ISO 8601 timestamps with offsets. For an unclear or missing "
    "value return null and include the field name in missing if needed to publish. "
    "Preserve known local clock times in start_local_time and end_local_time as HH:MM, "
    "even if the calendar date is unresolved. When the author supplies just a date, "
    "combine it with those existing times to populate starts_at and ends_at. "
    "Set venue_code: hall (холл), meetup-room (митапхана), dnd-room (дндшная), "
    "museum (музей), kitchen (кухня), snack-bar (закусочная), whole-space (весь спейс), "
    "or off-site (outside the hackerspace). If unclear, ask and leave it null. "
    "Use venue for the public place label or the off-site address. "
    "For a single event set weekly_count to 1. For a weekly series use the first "
    "meeting dates and the finite total meeting count (2 to 26). If the request repeats "
    "but the pattern or number is unclear or unsupported, set weekly_count to null and "
    "include weekly_count in missing; do not silently turn a series into one meeting. "
    "Participation defaults to paid unless the organizer explicitly says free or allows "
    "entry without payment with an optional donation. A mandatory minimum is minimum even "
    "when called a donation. If a donation is mentioned and free entry is unclear, return "
    "participation=null and list it in missing. For free set price and payment instructions "
    "to null. For donation the price is an optional recommendation and instructions are optional. "
    "Use channel main for Black Ice and general meetups, dnd for D&D and other tabletop "
    "role-playing games. Honor an explicit destination. If both fit or the choice is unclear, "
    "return channel=null and list it in missing. "
    "Public contact is optional. Omit private terms and arrangements, including sponsor "
    "or speaker splits, from all values. The poster date color may be white, red or green. "
    "Return structured data only."
)


class CodexEventExtractor:
    def __init__(
        self,
        model: str,
        respond: Callable[[dict[str, Json]], dict[str, Json]],
        venue_codes: tuple[str, ...],
    ) -> None:
        self._model = model
        self._respond = respond
        self._draft_fields: dict[str, Json] = {
            **_EVENT_FIELDS,
            "venue_code": {"type": ["string", "null"], "enum": [*venue_codes, None]},
        }

    async def extract(
        self, message: str, current: dict[str, Json], local_now: str
    ) -> dict[str, Json]:
        prompt = json.dumps(
            {"message": message, "current_draft": current, "local_now": local_now},
            ensure_ascii=False,
        )
        return await self._structured(prompt, "event_draft", self._draft_fields, _INSTRUCTIONS)

    async def approves(self, message: str, action: str) -> bool:
        prompt = json.dumps({"message": message, "role": action}, ensure_ascii=False)
        result = await self._structured(
            prompt,
            "event_approval",
            {"approve": {"type": "boolean"}},
            "Determine whether this Telegram reply explicitly approves the exact preview it "
            "replies to. For the author, explicit permission to send this preview to the "
            "admin for review is approval. Example: «Да, этот вариант отправляй на проверку». "
            "For an admin, approve only immediate publication. Return false for "
            "edits, conditional approvals, scheduling requests, or ambiguous statements.",
        )
        return result["approve"] is True

    async def admin_decision(self, message: str, local_now: str) -> dict[str, Json]:
        return await self._structured(
            json.dumps({"message": message, "local_now": local_now}, ensure_ascii=False),
            "event_admin_decision",
            {
                "action": {
                    "type": "string",
                    "enum": ["publish_now", "schedule", "pause", "close", "return", "unclear"],
                },
                "publish_at": {"type": ["string", "null"]},
            },
            "Interpret the channel admin's reply to an event review. "
            "An explicit immediate approval is publish_now. Explicit approval with a "
            "publication date and time is schedule. Return publish_at only for schedule, "
            "as ISO 8601 with offset. Use Asia/Almaty by default. If day or time is missing "
            "return unclear. An open question or a request to hold publication is pause. "
            "Explicitly resolving all questions without changing the approved package is close. "
            "Explicit requests to return the proposal to its author for edits are return. "
            "Ambiguous replies are unclear.",
        )

    async def amendment(
        self, text: str, local_now: str, current: dict[str, Json]
    ) -> dict[str, Json]:
        return await self._structured(
            json.dumps(
                {"message": text, "local_now": local_now, "current_event": current},
                ensure_ascii=False,
            ),
            "event_amendment",
            {
                "kind": {"type": "string", "enum": ["move", "cancel", "unclear"]},
                "scope": {"type": "string", "enum": ["selected", "series", "different", "unclear"]},
                "starts_at": {"type": ["string", "null"]},
                "ends_at": {"type": ["string", "null"]},
                "venue": {"type": ["string", "null"]},
                "venue_code": self._draft_fields["venue_code"],
            },
            "Extract only a move or cancellation. Preserve unspecified event facts. "
            "Scope selected applies to the displayed meeting. Use series for the whole "
            "series or multiple meetings, different for a different original meeting, "
            "and unclear if the scope cannot be decided. A new destination date for a "
            "move does not change the selected original meeting. "
            "For moves use ISO 8601 offsets, Asia/Almaty by default. When only the new start "
            "is supplied, preserve the original duration. If an explicit time or venue is "
            "unclear return kind=unclear. Use the public venue name and the matching room code. "
            "No private notes or reasons in any public field.",
        )

    async def _structured(
        self, prompt: str, name: str, fields: dict[str, Json], instructions: str
    ) -> dict[str, Json]:
        result = await asyncio.to_thread(
            self._respond,
            {
                "model": self._model,
                "instructions": instructions,
                "input": [{"role": "user", "content": [{"type": "input_text", "text": prompt}]}],
                "text": {
                    "format": {
                        "type": "json_schema",
                        "name": name,
                        "strict": True,
                        "schema": {
                            "type": "object",
                            "properties": fields,
                            "required": list(fields),
                            "additionalProperties": False,
                        },
                    }
                },
            },
        )
        outputs = result.get("output")
        if isinstance(outputs, list):
            for message_item in outputs:
                content = message_item.get("content") if isinstance(message_item, dict) else None
                if not isinstance(content, list):
                    continue
                for item in content:
                    if isinstance(item, dict) and item.get("type") == "output_text":
                        payload = item.get("text")
                        if isinstance(payload, str):
                            decoded = json.loads(payload)
                            if isinstance(decoded, dict) and set(decoded) == set(fields):
                                return cast(dict[str, Json], decoded)
        raise ValueError("Codex did not return the event draft")
