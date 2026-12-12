import unittest
from dataclasses import replace
from datetime import datetime

from hackerspace_backend.domain.event_proposal import (
    EventPreview,
    EventProposalDraft,
    PublicEvent,
)


class EventApprovalTest(unittest.TestCase):
    def setUp(self) -> None:
        self.event = PublicEvent(
            title="Знакомство с электроникой",
            description="Собираем простую схему",
            starts_at=datetime.fromisoformat("2026-12-17T19:00:00+05:00"),
            ends_at=datetime.fromisoformat("2026-12-17T21:00:00+05:00"),
            venue="hall",
            fee_kzt=4000,
            payment_instructions="оплата на входе",
            public_contact="организатор митапа",
        )
        self.preview = EventPreview(self.event, "main", "caption", "poster-v1")
        self.draft = EventProposalDraft("proposal-1", "701").with_preview(self.preview)

    def test_both_approvals_select_the_same_public_package(self) -> None:
        with self.assertRaisesRegex(ValueError, "author approval"):
            self.draft.approve_admin("702", 1, {"main": "702"})
        with self.assertRaisesRegex(ValueError, "author"):
            self.draft.approve_author("702", 1)
        reviewed = self.draft.approve_author("701", 1)

        with self.assertRaisesRegex(ValueError, "channel admin"):
            reviewed.approve_admin("703", 1, {"main": "702", "dnd": "703"})

        approved = reviewed.approve_admin("702", 1, {"main": "702"})
        self.assertEqual(self.preview, approved.preview)
        self.assertEqual("proposal-1", approved.proposal_id)
        self.assertEqual(1, approved.revision)

    def test_new_poster_invalidates_both_old_approval_references(self) -> None:
        reviewed = self.draft.approve_author("701", 1)
        changed = replace(self.preview, cover_ref="poster-v2")
        revised = reviewed.with_preview(changed)
        with self.assertRaisesRegex(ValueError, "version"):
            revised.approve_author("701", 1)
        with self.assertRaisesRegex(ValueError, "version"):
            revised.approve_admin("702", 1, {"main": "702"})
        with self.assertRaisesRegex(ValueError, "author approval"):
            revised.approve_admin("702", 2, {"main": "702"})

        approved = revised.approve_author("701", 2).approve_admin("702", 2, {"main": "702"})
        self.assertEqual(changed, approved.preview)

    def test_card_requires_an_ordered_interval_and_known_paid_terms(self) -> None:
        with self.assertRaisesRegex(ValueError, "after"):
            replace(self.event, ends_at=self.event.starts_at)
        with self.assertRaisesRegex(ValueError, "timezone"):
            replace(self.event, ends_at=self.event.ends_at.replace(tzinfo=None))
        with self.assertRaisesRegex(ValueError, "price"):
            replace(self.event, fee_kzt=0)
        with self.assertRaisesRegex(ValueError, "payment instructions"):
            replace(self.event, payment_instructions=" ")
