"""Retired receipt decisions stay immutable but cannot gate ordinary returns."""

import json
from unittest import TestCase
from unittest.mock import Mock, patch

import frappe

from vuna_transport.services.execution import return_receipt_outcome_service as service
from vuna_transport.tests.test_return_reference_service import Row


class TestRetiredReceiptOutcomes(TestCase):
	def setUp(self):
		self.framework = self.enterContext(patch.object(service, "frappe"))
		self.framework.throw.side_effect = lambda message, *args: (_ for _ in ()).throw(ValueError(message))
		self.framework.as_json.side_effect = frappe.as_json
		self.framework.parse_json.side_effect = json.loads
		self.request = Row(name="RR", items=[], receipt_outcomes=[])

	def test_old_record_and_review_endpoints_cannot_create_or_change_history(self):
		for call in (
			lambda: service.record_receipt_outcome("RR", "ROW", 6, 4),
			lambda: service.record_receipt_outcomes(
				"RR", [{"return_request_item": "ROW", "received_qty": 6}]
			),
			lambda: service.review_receipt_outcome("RR", "OUT", "Return Declined", "Review"),
			lambda: service.get_receipt_outcome_context("RR"),
		):
			with self.assertRaisesRegex(ValueError, "retired"):
				call()
		self.framework.get_doc.assert_not_called()
		self.framework.db.set_value.assert_not_called()
		self.framework.db.commit.assert_not_called()

	def test_legacy_outcomes_no_longer_limit_receipts_or_count_as_returned_goods(self):
		history = Row(
			return_request_item="ROW",
			received_qty=6,
			refused_qty=4,
			resolution="Return Declined",
			status="Recorded",
		)
		self.request.receipt_outcomes = [history]
		self.assertIsNone(service.receipt_stock_limit(self.request, Row(name="ROW", conversion_factor=12)))
		self.assertEqual(
			service.totals(self.request)["ROW"], {"received": 0, "refused": 0, "open": 0, "declined": 0}
		)
		state = {
			"status": "Awaiting Sales Return",
			"expected_return_qty": 10,
			"returned_qty": 0,
			"return_difference_qty": 10,
		}
		self.assertIs(service.apply_state(self.request, state), state)
		self.assertEqual(state["return_difference_qty"], 10)
		self.assertEqual(history.refused_qty, 4)
		service.validate_receipt_document(Row(is_return=1), self.request)
		self.framework.throw.assert_not_called()

	def test_reverse_diversion_link_still_protects_the_real_diversion_workflow(self):
		self.request.shipment_diversion = None
		self.framework.db.exists.return_value = "SD"
		self.assertTrue(service.has_receipt_diversion(self.request))
		self.framework.db.exists.assert_called_once_with(
			"Shipment Diversion", {"return_request": "RR", "docstatus": ["!=", 2]}
		)

	def test_direct_history_edit_is_rejected_but_normal_parent_metadata_updates_are_allowed(self):
		original = Mock()
		original.as_dict.return_value = {"name": "OUT", "received_qty": 6.0, "modified": "old"}
		current = Mock()
		current.as_dict.return_value = {"name": "OUT", "received_qty": 6, "modified": "new"}
		previous = Row(receipt_outcomes=[original])
		request = Row(receipt_outcomes=[current], get_doc_before_save=lambda: previous)
		service.guard_history(request)
		current.as_dict.return_value = {"name": "OUT", "received_qty": 10}
		with self.assertRaisesRegex(ValueError, "read-only"):
			service.guard_history(request)

	def test_removing_historical_rows_is_not_an_allowed_cleanup(self):
		original = Mock()
		original.as_dict.return_value = {"name": "OUT", "received_qty": 6}
		request = Row(receipt_outcomes=[], get_doc_before_save=lambda: Row(receipt_outcomes=[original]))
		with self.assertRaisesRegex(ValueError, "read-only"):
			service.guard_history(request)

	def test_migration_recalculates_only_existing_legacy_parents_without_deleting_history(self):
		from vuna_transport.patches import retire_return_receipt_outcomes as migration

		with (
			patch.object(migration, "frappe") as framework,
			patch(
				"vuna_transport.services.execution.return_service.recalculate_return_request"
			) as recalculate,
		):
			framework.db.table_exists.return_value = True
			framework.get_all.return_value = ["RR-2", "RR-1", "RR-1", "", None]
			framework.db.exists.return_value = True
			migration.execute()
			self.assertEqual([call.args[0] for call in recalculate.call_args_list], ["RR-1", "RR-2"])
			framework.delete_doc.assert_not_called()
			framework.db.delete.assert_not_called()
			framework.db.commit.assert_not_called()
