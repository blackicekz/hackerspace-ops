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
    "local_date",
    "start_local_time",
    "end_local_time",
    "venue",
    "public_contact",
    "payment_instructions",
    "speaker",
    "game_system",
    "difficulty",
    "preparation",
    "venue_url",
    "description_highlight",
)
DND_EMOJI_DEFAULTS = {
    "title": "🎲",
    "date": "📅",
    "gm": "🧙",
    "system": "🎮",
    "difficulty": "🪓",
    "price": "💰",
    "seats": "🪄",
    "preparation": "🎒",
    "venue": "📍",
    "booking": "🗡️",
}

_EVENT_FIELDS: dict[str, Json] = {
    **{key: {"type": ["string", "null"]} for key in _EVENT_TEXT_FIELDS},
    "channel": {"type": ["string", "null"], "enum": ["main", "dnd", None]},
    "participation": {
        "type": ["string", "null"],
        "enum": ["paid", "minimum", "free", "donation", None],
    },
    "weekly_count": {"type": ["integer", "null"]},
    "fee_kzt": {"type": ["integer", "null"]},
    "open_seats": {"type": ["integer", "null"], "minimum": 0},
    "dnd_emoji": {
        "type": ["object", "null"],
        "properties": {key: {"type": ["string", "null"]} for key in DND_EMOJI_DEFAULTS},
        "required": list(DND_EMOJI_DEFAULTS),
        "additionalProperties": False,
    },
    "cover_font": {
        "type": ["string", "null"],
        "enum": ["default", "sans", "serif", "mono", None],
    },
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
    "Resolve the calendar day independently of clock times. Store it in local_date as "
    "YYYY-MM-DD as soon as known, including an unambiguous relative day such as next Sunday. "
    "Preserve known clock times as HH:MM. Calculate end_local_time from a given start "
    "and duration. A later explicit end time supersedes the earlier duration. Use "
    "the saved local_date and clocks to populate starts_at and ends_at when both are known. "
    "If only the date is unknown, list local_date as missing. "
    "Set venue_code: hall (холл), meetup-room (митапхана), dnd-room (дндшная), "
    "museum (музей), kitchen (кухня), snack-bar (закусочная), whole-space (весь спейс), "
    "or off-site (outside the hackerspace). For a new D&D or other tabletop RPG game "
    "with no stated location, set venue_code=dnd-room and venue=Дндшная. For a meetup, "
    "workshop, master class, talk, lecture or similar event with no stated location, "
    "set venue_code=meetup-room and venue=Митапхана. Infer from the event kind, not the "
    "announcement channel. Keep an established location and honor an explicit other room, "
    "whole-space booking or off-site venue. Ask if the actual venue is ambiguous. "
    "Use venue for the public place label or the off-site address. "
    "For a single event set weekly_count to 1. For a weekly series use the first "
    "meeting dates and the finite total meeting count (2 to 26). If the request repeats "
    "but the pattern or number is unclear or unsupported, set weekly_count to null and "
    "include weekly_count in missing; do not silently turn a series into one meeting. "
    "Participation defaults to paid unless the organizer explicitly says free or allows "
    "entry without payment with an optional donation. A mandatory minimum is minimum even "
    "when called a donation. If a donation is mentioned and free entry is unclear, return "
    "participation=null and list it in missing. For free set price and payment instructions "
    "to null. For donation the price is an optional recommendation. Payment instructions "
    "are optional for every participation type. Never ask for them or add them to missing. "
    "Use channel main for Black Ice and general meetups, dnd for D&D and other tabletop "
    "role-playing games. Honor an explicit destination. If both fit or the choice is unclear, "
    "return channel=null and list it in missing. "
    "For main-channel announcements follow the Black Ice editorial guide. Start with "
    "the event name as a standalone title. Use one or two short paragraphs in plain Russian "
    "about what visitors will actually do or learn. Keep the whole caption around one mobile "
    "screen by cutting repetition, filler and extra emoji. One relevant emoji may help scanning. "
    "The renderer adds logistics, speaker, visitor preparation and contact lines. "
    "Do not repeat these details in the description. "
    "For description_highlight choose one short, exact, important phrase from description "
    "to be bolded, or null if no phrase needs emphasis. Use no Markdown or HTML in values. "
    "For an off-site venue capture the organizer's exact 2GIS link in venue_url. "
    "An omitted map link is an editorial warning. Never invent a map link. "
    "Respect intentional style choices explicitly requested by the author. "
    "Put a space after emoji. Verify the caption against supplied dates, names, price "
    "and venue. Correct spelling and stylistic errors without changing facts. "
    "When asked to expand a short description into two paragraphs, give each a different "
    "function. For a workshop introduce the activity, then give a separate practical takeaway "
    "or detail from the source. For a game set the scene first, then give the players a distinct "
    "objective or choice supported by the premise. Never pad by restating the first paragraph. "
    "If there is only one usable idea, prefer a short description over repetition or invented "
    "specifics. Preserve every unrelated draft field. "
    "For an RPG announcement, open with an atmospheric hook specific to the supplied premise. "
    "Follow with what players will do and, if supported by the premise, a distinctive stake "
    "or a short invitation. Use short paragraphs separated by a blank line. Keep logistics "
    "and booking out of the prose because the renderer adds the game details and booking block. "
    "Keep the title as plain text. For D&D, dnd_emoji can override the title and each "
    "details line with any single emoji that fits the game or the author's preference. "
    "The customary defaults are suggestions only: "
    f"{json.dumps(DND_EMOJI_DEFAULTS, ensure_ascii=False)}. "
    "Leave a slot null to use its default. Keep the current choices on unrelated edits. "
    "Emoji in the description are also allowed when they fit. Capture an explicitly given speaker "
    "or game master in speaker, game rules and edition in game_system, experience level in "
    "difficulty, available places in open_seats and visitor requirements in preparation. "
    "These fields and public_contact are optional. Keep existing values during revisions. "
    "Never invent names, seats, rules, requirements or booking contacts. "
    "Public contact is optional. Omit private terms and arrangements, including sponsor "
    "or speaker splits, from all values. The poster date color may be white, red or green. "
    "For cover_font use sans for a clean modern heading, serif for a literary or fantasy "
    "heading, and mono for a terminal or retro technical heading. When the author requests "
    "a visual mood or lets you choose the typography, pick the closest supported option. "
    "Use default if they ask to restore the original font. Keep an existing choice on "
    "unrelated edits. For a new draft with no font preference, use null. "
    "This field only controls the poster headline. Return structured data only."
)


_REVISION_INSTRUCTIONS = (
    " For revisions, changed_fields is the list of fields affected by the author's newest "
    "message. Include fields explicitly requested or directly implied by the change, such as "
    "local_date, starts_at and ends_at when moving a date, or venue_code and venue. "
    "or description_highlight when rewriting the description. Feedback is context only. "
    "Do not include other fields even when a default would differ or their values could be "
    "rewritten. In particular, a prose or cover edit never reopens confirmed admission, "
    "availability, dates, venue, channel or booking. "
    "For a change to admission, include only the price or payment fields affected by it. "
    "Use null for an affected field only when the author asks to remove it or the new "
    "value really needs clarification. An existing optional field being unmentioned does not "
    "mean it was removed. To change an individual D&D emoji, use dnd_emoji.<slot> in "
    "changed_fields and return the new value in that slot of dnd_emoji, or null to restore "
    "its default. Use dnd_emoji alone only for a whole-set replacement or reset. "
    "List missing only for affected fields still needing clarification."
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

    async def wants_new_event(self, message: str) -> bool:
        result = await self._structured(
            json.dumps({"message": message}, ensure_ascii=False),
            "new_event_intent",
            {"new_event": {"type": "boolean"}},
            "Return true when the sender wants to organize, announce or submit a new "
            "Black Ice event, even if details are missing. A draft announcement supplied "
            "as a proposal also qualifies. Return false for calendar questions, existing "
            "event edits, attendance, ordinary chat, receipts, reports of money already "
            "paid or collected, and other budget requests. If unclear, return false.",
        )
        return result.get("new_event") is True

    async def draft_intent(self, message: str, current: dict[str, Json]) -> Json:
        result = await self._structured(
            json.dumps({"message": message, "current_draft": current}, ensure_ascii=False),
            "event_draft_intent",
            {"intent": {"type": "string", "enum": ["continue", "new", "approve", "other"]}},
            "Route this private message while the user has an editable event draft. "
            "Return continue for details or edits referring to the draft, including short "
            "replies supplying date, end time, place, price, or cover directions. "
            "Return new only for a clearly separate new event. Return approve for explicit "
            "approval of the draft. Return other for finance, payments already made, "
            "calendar questions, unrelated text, or ambiguity.",
        )
        return result.get("intent")

    async def extract(
        self, message: str, current: dict[str, Json], local_now: str
    ) -> dict[str, Json]:
        prompt = json.dumps(
            {"message": message, "current_draft": current, "local_now": local_now},
            ensure_ascii=False,
        )
        if not current:
            return await self._structured(prompt, "event_draft", self._draft_fields, _INSTRUCTIONS)

        editable = set(self._draft_fields) - {"missing"}
        emoji_slots = {f"dnd_emoji.{slot}" for slot in DND_EMOJI_DEFAULTS}
        allowed_changes: list[Json] = [*sorted(editable | emoji_slots)]
        fields: dict[str, Json] = {
            **self._draft_fields,
            "changed_fields": {
                "type": "array",
                "items": {"type": "string", "enum": allowed_changes},
            },
        }
        result = await self._structured(
            prompt, "event_revision", fields, _INSTRUCTIONS + _REVISION_INSTRUCTIONS
        )
        changed = result.get("changed_fields")
        if not isinstance(changed, list):
            return current
        requested = {key for key in changed if isinstance(key, str)}
        updated = current | {key: result[key] for key in requested & editable}

        if requested & emoji_slots and "dnd_emoji" not in requested:
            before = current.get("dnd_emoji")
            after = result.get("dnd_emoji")
            emojis = dict(before) if isinstance(before, dict) else {}
            for key in requested & emoji_slots:
                slot = key.removeprefix("dnd_emoji.")
                emojis[slot] = after.get(slot) if isinstance(after, dict) else None
            updated["dnd_emoji"] = emojis

        previous_missing = current.get("missing")
        new_missing = result.get("missing")
        missing: list[Json] = []
        if isinstance(previous_missing, list):
            missing.extend(
                key for key in previous_missing if isinstance(key, str) and key not in requested
            )
        if isinstance(new_missing, list):
            missing.extend(key for key in new_missing if isinstance(key, str) and key in requested)
        updated["missing"] = missing
        return updated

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

    async def admin_decision(
        self, message: str, local_now: str, reviews: list[dict[str, Json]] | None = None
    ) -> dict[str, Json]:
        return await self._structured(
            json.dumps(
                {"message": message, "local_now": local_now, "active_reviews": reviews},
                ensure_ascii=False,
            ),
            "event_admin_decision",
            {
                "action": {
                    "type": "string",
                    "enum": [
                        "publish_now",
                        "schedule",
                        "pause",
                        "close",
                        "return",
                        "unclear",
                        "other",
                    ],
                },
                "publish_at": {"type": ["string", "null"]},
            },
            "Interpret the channel admin's reply to an event review. "
            "An explicit immediate approval is publish_now. Explicit approval with a "
            "publication date and time is schedule. Return publish_at only for schedule, "
            "as ISO 8601 with offset. Use Asia/Almaty by default. If day or time is missing "
            "return unclear. An open question or a request to hold publication is pause. "
            "Explicitly resolving all questions without changing the approved package is close. "
            "Requests for edits and negative editorial feedback about the announcement or "
            "cover (e.g. «Картинка не подходит») are return. A request to hold rather than "
            "revise is pause. When active_reviews is supplied, the message may refer to an "
            "active review without naming it. Return other for a separate event proposal, "
            "finance, casual chat, references to entirely different events or unrelated text. "
            "Never interpret a bare affirmation as permission to publish. Ambiguous "
            "review-related messages are unclear.",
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
                "venue_url": {"type": ["string", "null"]},
            },
            "Extract only a move or cancellation. Preserve unspecified event facts. "
            "Scope selected applies to the displayed meeting. Use series for the whole "
            "series or multiple meetings, different for a different original meeting, "
            "and unclear if the scope cannot be decided. A new destination date for a "
            "move does not change the selected original meeting. "
            "For moves use ISO 8601 offsets, Asia/Almaty by default. When only the new start "
            "is supplied, preserve the original duration. If an explicit time or venue is "
            "unclear return kind=unclear. Use the public venue name and the matching room code. "
            "Capture a supplied 2GIS link to the replacement venue in venue_url. "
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
