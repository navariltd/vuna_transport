"""Return Inspection records quality directly; old QI references are audit-only."""

from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

import frappe

from vuna_transport.services.execution import return_inspection_quality_service as service


class TestStandaloneReturnInspection(TestCase):
	def inspection(self, previous=None, **values):
		return frappe._dict(
			inspection_required=1,
			results=[frappe._dict(name="ROW-1", quality_inspection="CLIENT-QI")],
			get_doc_before_save=lambda: previous,
			**values,
		)

	def test_new_inspection_does_not_accept_a_separate_qi(self):
		inspection = self.inspection()
		service.preserve_legacy_quality_links(inspection)
		self.assertEqual(inspection.inspection_required, 0)
		self.assertIsNone(inspection.results[0].quality_inspection)

	def test_historical_links_are_preserved_not_replaced(self):
		previous = frappe._dict(results=[frappe._dict(name="ROW-1", quality_inspection="HISTORICAL-QI")])
		inspection = self.inspection(previous)
		service.preserve_legacy_quality_links(inspection)
		self.assertEqual(inspection.results[0].quality_inspection, "HISTORICAL-QI")

	def test_new_rows_cannot_borrow_another_rows_historical_link(self):
		previous = frappe._dict(results=[frappe._dict(name="ROW-1", quality_inspection="HISTORICAL-QI")])
		inspection = self.inspection(previous)
		inspection.results.append(frappe._dict(name="ROW-2", quality_inspection="HISTORICAL-QI"))
		service.preserve_legacy_quality_links(inspection)
		self.assertIsNone(inspection.results[1].quality_inspection)

	def test_validation_does_not_load_or_create_quality_inspections(self):
		with (
			patch.object(service.frappe, "get_doc") as get_doc,
			patch.object(service.frappe, "new_doc") as new_doc,
		):
			service.preserve_legacy_quality_links(self.inspection())
		get_doc.assert_not_called()
		new_doc.assert_not_called()

	def test_stale_create_action_explains_the_replacement_workflow_without_writes(self):
		with (
			patch.object(service.frappe, "throw", side_effect=ValueError) as fail,
			patch.object(service.frappe, "new_doc") as new_doc,
		):
			with self.assertRaises(ValueError):
				service.create_quality_inspections("RIN-1", ["ROW-1"], "2026-12-01")
		fail.assert_called_once()
		self.assertIn("directly on Return Inspection", fail.call_args.args[0])
		new_doc.assert_not_called()


class TestQualityInspectionIsolation(TestCase):
	def test_row_qis_do_not_overwrite_standard_receipt_backlinks(self):
		from vuna_transport.overrides.quality_inspection import ReturnQualityInspectionMixin

		with patch("vuna_transport.overrides.quality_inspection.frappe.db.exists", return_value=True):
			qi = SimpleNamespace(name="QI-1", flags={})
			ReturnQualityInspectionMixin.update_qc_reference(qi)

	def test_submitted_customer_and_depot_evidence_cannot_be_removed(self):
		from vuna_transport.services.execution.return_v2_service import (
			prepare_return_quality_inspection_removal,
		)

		with (
			patch("frappe.get_all", return_value=[frappe._dict(name="GROUP-1", parent="RIN-1", docstatus=1)]),
			patch("frappe.db.set_value") as update,
		):
			with self.assertRaises(frappe.ValidationError):
				prepare_return_quality_inspection_removal(frappe._dict(name="QI-1"))
			update.assert_not_called()
