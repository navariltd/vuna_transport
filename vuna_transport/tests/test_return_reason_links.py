"""Optional reason codes preserve historical and generated free-text explanations."""

import json
import unittest
from pathlib import Path
from types import SimpleNamespace

from vuna_transport.patches.migrate_return_reason_links import _legacy_values
from vuna_transport.services.execution.return_service import (
	_get_pod_item_return_reason,
	_get_pod_item_return_reason_notes,
)


class TestReturnReasonLinks(unittest.TestCase):
	def test_reason_is_optional_link_with_separate_notes(self):
		path = (
			Path(__file__).parents[1] / "vuna_transport/doctype/return_request_item/return_request_item.json"
		)
		definition = json.loads(path.read_text())
		reason = next(field for field in definition["fields"] if field["fieldname"] == "return_reason")
		self.assertEqual((reason["fieldtype"], reason["options"]), ("Link", "Rejection Reason"))
		self.assertFalse(reason.get("reqd") or reason.get("mandatory_depends_on"))
		notes = next(field for field in definition["fields"] if field["fieldname"] == "return_reason_notes")
		self.assertEqual(notes["fieldtype"], "Small Text")

	def test_known_reason_codes_are_not_changed(self):
		self.assertIsNone(_legacy_values("Damaged", "Existing note", {"Damaged"}))

	def test_unknown_free_text_is_preserved_without_creating_a_reason(self):
		text = "Historical free-text explanation " * 30
		self.assertEqual(
			_legacy_values(text, None, set()), {"return_reason": None, "return_reason_notes": text}
		)

	def test_existing_notes_are_preserved(self):
		self.assertEqual(
			_legacy_values("Historical text", "User note", set())["return_reason_notes"],
			"User note\nHistorical text",
		)

	def test_migration_is_repeatable_and_does_not_duplicate_notes(self):
		self.assertEqual(_legacy_values("Text", "Text", set())["return_reason_notes"], "Text")
		self.assertIsNone(_legacy_values(None, "Text", set()))

	def test_migration_runs_before_link_column_conversion(self):
		patches = (Path(__file__).parents[1] / "patches.txt").read_text()
		self.assertLess(
			patches.index("vuna_transport.patches.migrate_return_reason_links"),
			patches.index("[post_model_sync]"),
		)

	def test_generated_reason_does_not_use_remarks_as_link(self):
		pod = SimpleNamespace(rejection_reasons=[], remarks="Free-form explanation", notes=None)
		item = SimpleNamespace(rejection_reason=None, rejection_reason_remarks="Item explanation")
		self.assertIsNone(_get_pod_item_return_reason(pod, item))
		self.assertEqual(
			_get_pod_item_return_reason_notes(pod, item), "Item explanation\nFree-form explanation"
		)

	def test_single_parent_reason_can_be_used_as_a_link(self):
		pod = SimpleNamespace(
			rejection_reasons=[SimpleNamespace(rejection_reason="Damaged")], remarks=None, notes=None
		)
		item = SimpleNamespace(rejection_reason=None, rejection_reason_remarks=None)
		self.assertEqual(_get_pod_item_return_reason(pod, item), "Damaged")

	def test_item_reason_and_explanation_are_kept_separate(self):
		pod = SimpleNamespace(rejection_reasons=[], remarks=None, notes=None)
		item = SimpleNamespace(rejection_reason="Damaged", rejection_reason_remarks="Wet carton")
		self.assertEqual(_get_pod_item_return_reason(pod, item), "Damaged")
		self.assertEqual(_get_pod_item_return_reason_notes(pod, item), "Wet carton")
