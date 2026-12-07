"""Receipt refusal decisions must never turn into stock, credit or lost quantities."""

import unittest
from collections import defaultdict
from unittest.mock import Mock, patch

import frappe

from vuna_transport.services.execution import return_receipt_outcome_service as service
from vuna_transport.services.execution.multi_source_return_service import uses_document_workflow
from vuna_transport.tests.test_return_reference_service import Row


class TestReturnReceiptOutcomes(unittest.TestCase):
	def setUp(self):
		self.framework = self.enterContext(patch.object(service, "frappe"))
		self.framework._dict = frappe._dict
		self.framework.flags = frappe._dict()
		self.framework.PermissionError = frappe.PermissionError
		self.framework.session.user = "receiver@example.com"
		self.framework.get_roles.return_value = ["Stock Manager"]
		self.framework.get_cached_value.return_value = 0
		self.framework.as_json.side_effect = frappe.as_json
		self.framework.parse_json.side_effect = frappe.parse_json
		self.framework.throw.side_effect = lambda message, *args: (_ for _ in ()).throw(ValueError(message))
		self.enterContext(patch.object(service, "_", side_effect=lambda text: text))
		self.item = Row(
			name="RRI-1",
			item_code="MILK",
			item_name="Milk",
			requested_return_qty=10,
			uom="Pcs",
			conversion_factor=1,
			delivery_note_item="DNI-1",
			source_document="DN-1",
		)
		self.request = Row(
			name="RR-1",
			doctype="Return Request",
			docstatus=1,
			status="Awaiting Sales Return",
			return_context="Customer",
			company="Company",
			customer="Customer",
			return_warehouse="Returns",
			delivery_note="DN-1",
			items=[self.item],
			receipt_outcomes=[],
		)
		self.load = self.enterContext(patch.object(service, "_request", return_value=self.request))
		self.refresh = self.enterContext(patch.object(service, "_refresh"))
		self.stock = self.enterContext(
			patch.object(service, "committed_stock", return_value=defaultdict(float))
		)
		self.created = []

		def document(values):
			row = Row(**values, name=f"OUT-{len(self.created) + 1}")
			row.insert = Mock(side_effect=lambda **kwargs: self.created.append(row))
			return row

		self.framework.get_doc.side_effect = document

	def outcome(self, received=6, refused=4, resolution=None, status="Recorded"):
		row = Row(
			name="OUT-1",
			return_request_item=self.item.name,
			received_qty=received,
			refused_qty=refused,
			status=status,
			resolution=resolution,
			uom="Pcs",
			item_code="MILK",
		)
		row.db_set = Mock(side_effect=lambda values, **kwargs: row.update(values))
		self.request.receipt_outcomes.append(row)
		return row

	def record(self, **kwargs):
		values = dict(
			return_request="RR-1",
			return_request_item="RRI-1",
			received_qty=6,
			refused_qty=4,
			reason="Wrong Product",
			custody="Customer",
			custodian="Customer receiving desk",
		)
		values.update(kwargs)
		return service.record_receipt_outcome(**values)

	def test_six_received_four_refused_records_custody_without_posting_stock(self):
		self.assertEqual(self.record(), "OUT-1")
		row = self.created[0]
		self.assertEqual((row.received_qty, row.refused_qty, row.reason), (6, 4, "Wrong Product"))
		self.assertEqual(
			(row.custody, row.custodian, row.return_warehouse),
			("Customer", "Customer receiving desk", "Returns"),
		)
		self.assertEqual(row.source_document, "DN-1")
		self.refresh.assert_called_once_with(self.request)
		self.assertIsNone(self.framework.flags.get("recording_return_receipt_outcome"))
		self.assertEqual(len(self.created), 1)
		self.assertEqual(row.doctype, "Return Receipt Outcome")

	def test_reverse_diversion_link_is_sent_to_desk_even_without_header_link(self):
		from vuna_transport.vuna_transport.doctype.return_request.return_request import ReturnRequest

		self.request.shipment_diversion = None
		self.framework.db.exists.return_value = "SD-1"
		self.request.set_onload = Mock()
		with patch(
			"vuna_transport.services.execution.return_action_service.get_return_action_context",
			return_value={"actions": {}},
		):
			ReturnRequest.onload(self.request)
		self.request.set_onload.assert_any_call("has_receipt_diversion", True)
		self.request.set_onload.assert_any_call("return_actions", {"actions": {}})
		self.framework.db.exists.assert_called_once_with(
			"Shipment Diversion", {"return_request": "RR-1", "docstatus": ["!=", 2]}
		)

	def test_cancelled_diversions_do_not_block_receipts_and_direct_links_still_do(self):
		self.framework.db.exists.return_value = None
		self.assertFalse(service.has_receipt_diversion(self.request))
		self.framework.db.exists.assert_called_once_with(
			"Shipment Diversion", {"return_request": "RR-1", "docstatus": ["!=", 2]}
		)
		self.framework.db.exists.reset_mock()
		self.request.shipment_diversion = "SD-1"
		self.assertTrue(service.has_receipt_diversion(self.request))
		self.framework.db.exists.assert_not_called()

	def batch_items(self):
		self.request.items.append(
			Row(
				name="RRI-2",
				item_code="MILK",
				item_name="Milk",
				requested_return_qty=5,
				uom="Carton",
				conversion_factor=12,
				delivery_note_item="DNI-2",
				source_document="DN-2",
			)
		)
		return [
			{
				"return_request_item": "RRI-1",
				"received_qty": 6,
				"refused_qty": 4,
				"reason": "Wrong Product",
				"custody": "Customer",
				"custodian": "Customer desk",
			},
			{
				"return_request_item": "RRI-2",
				"received_qty": 3,
				"refused_qty": 2,
				"reason": "Wrong Product",
				"custody": "Customer",
				"custodian": "Customer desk",
			},
		]

	def test_batch_preserves_source_identity_and_uom_for_every_item(self):
		rows = self.batch_items()
		names = service.record_receipt_outcomes("RR-1", rows, request_id="batch-1")
		self.assertEqual(names, ["OUT-1", "OUT-2"])
		self.assertEqual(
			[(r.source_document, r.uom, r.conversion_factor) for r in self.created],
			[("DN-1", "Pcs", 1), ("DN-2", "Carton", 12)],
		)
		self.assertEqual([r.idx for r in self.created], [1, 2])
		self.assertNotEqual(self.created[0].request_id, self.created[1].request_id)
		self.refresh.assert_called_once_with(self.request)

	def test_bad_later_row_leaves_all_items_unrecorded(self):
		rows = self.batch_items()
		rows[1]["reason"] = None
		with self.assertRaisesRegex(ValueError, "Refusal Reason"):
			service.record_receipt_outcomes("RR-1", rows)
		self.assertFalse(self.created)
		self.refresh.assert_not_called()

	def test_existing_receipt_allowances_are_checked_against_the_entire_batch(self):
		rows = self.batch_items()
		self.stock.return_value.update({("Delivery Note", "DNI-1"): 6, ("Delivery Note", "DNI-2"): 36})
		service.record_receipt_outcomes("RR-1", rows)
		self.assertEqual(len(self.created), 2)

	def test_duplicate_item_cannot_spend_its_remaining_quantity_twice(self):
		rows = self.batch_items()
		rows[1] = dict(rows[0])
		with self.assertRaisesRegex(ValueError, "only once"):
			service.record_receipt_outcomes("RR-1", rows)
		self.assertFalse(self.created)

	def test_batch_retry_reuses_all_existing_outcomes(self):
		rows = self.batch_items()
		first = service.record_receipt_outcomes("RR-1", rows, request_id="batch-1")
		self.request.receipt_outcomes = list(self.created)
		second = service.record_receipt_outcomes("RR-1", rows, request_id="batch-1")
		self.assertEqual(first, second)
		self.assertEqual(len(self.created), 2)
		self.refresh.assert_called_once()

	def test_failure_after_insert_rolls_back_the_entire_batch_for_non_http_callers(self):
		rows = self.batch_items()
		self.refresh.side_effect = ValueError("Cannot recalculate")
		with self.assertRaisesRegex(ValueError, "Cannot recalculate"):
			service.record_receipt_outcomes("RR-1", rows)
		self.framework.db.rollback.assert_called_once_with(save_point="receipt_outcome_batch")
		self.assertIsNone(self.framework.flags.get("recording_return_receipt_outcome"))

	def test_refusal_requires_reason_and_named_custody(self):
		for changes in (
			{"reason": None},
			{"custody": None},
			{"custodian": " "},
			{"custody": "Vehicle", "vehicle": None},
		):
			with self.subTest(changes=changes), self.assertRaises(ValueError):
				self.record(**changes)
		self.assertFalse(self.created)

	def test_decisions_cannot_exceed_requested_or_reuse_an_unresolved_refusal(self):
		with self.assertRaisesRegex(ValueError, "exceeds"):
			self.record(received_qty=7)
		self.outcome()
		with self.assertRaisesRegex(ValueError, "exceeds"):
			self.record(received_qty=4, refused_qty=0)

	def test_nonfinite_negative_and_fractional_whole_units_are_rejected(self):
		for value in (float("nan"), float("inf"), -1):
			with self.subTest(value=value), self.assertRaises(ValueError):
				service._quantity(value, "Pcs")
		self.framework.get_cached_value.return_value = 1
		with self.assertRaisesRegex(ValueError, "whole-number"):
			service._quantity(0.5, "Pcs")

	def test_other_request_items_cannot_receive_an_outcome(self):
		with self.assertRaisesRegex(ValueError, "belonging"):
			self.record(return_request_item="FOREIGN")

	def test_retry_does_not_record_the_same_outcome_twice(self):
		row = self.outcome()
		row.request_id = "same-action"
		self.assertEqual(self.record(request_id="same-action"), row.name)
		self.assertFalse(self.created)
		with self.assertRaisesRegex(ValueError, "already been used"):
			self.record(request_id="same-action", received_qty=5)

	def test_existing_draft_or_posted_receipt_cannot_be_retrospectively_refused(self):
		self.stock.return_value[service.source_key(self.item)] = 10
		with self.assertRaisesRegex(ValueError, "Active return documents exceed"):
			self.record()

	def test_stock_limit_converts_received_quantity_not_requested_or_refused_quantity(self):
		self.item.conversion_factor = 24
		self.outcome()
		self.assertEqual(service.receipt_stock_limit(self.request, self.item), 144)
		self.request.receipt_outcomes[0].status = "Cancelled"
		self.assertEqual(service.receipt_stock_limit(self.request, self.item), 0)
		self.request.receipt_outcomes = []
		self.assertIsNone(service.receipt_stock_limit(self.request, self.item))

	def test_manual_return_cannot_receive_refused_quantity_even_in_another_uom(self):
		self.item.conversion_factor = 24
		self.outcome()
		doc = Row(
			doctype="Delivery Note",
			name="RET-1",
			is_return=1,
			docstatus=0,
			items=[Row(dn_detail="DNI-1", stock_qty=-145)],
		)
		with self.assertRaisesRegex(ValueError, "exceeds the quantity received"):
			service.validate_receipt_document(doc, self.request)
		doc.items[0].stock_qty = -144
		service.validate_receipt_document(doc, self.request)

	def test_two_receipts_cannot_spend_the_same_received_allowance(self):
		self.outcome()
		self.stock.return_value[service.source_key(self.item)] = 4
		doc = Row(
			doctype="Delivery Note",
			name="RET-2",
			is_return=1,
			docstatus=0,
			items=[Row(dn_detail="DNI-1", stock_qty=-3)],
		)
		with self.assertRaises(ValueError):
			service.validate_receipt_document(doc, self.request)
		doc.items[0].stock_qty = -2
		service.validate_receipt_document(doc, self.request)

	def test_financial_credit_notes_do_not_spend_the_stock_receipt_allowance(self):
		self.outcome()
		service.validate_receipt_document(
			Row(doctype="Sales Invoice", is_return=1, update_stock=0), self.request
		)
		self.stock.assert_not_called()

	def test_cancel_is_blocked_until_receipts_are_reduced_or_cancelled(self):
		row = self.outcome()
		self.stock.return_value[service.source_key(self.item)] = 6
		with self.assertRaisesRegex(ValueError, "Reduce or cancel"):
			service.review_receipt_outcome("RR-1", row.name, "Cancel", "Wrong count")
		self.assertEqual(row.status, "Recorded")
		self.stock.return_value.clear()
		service.review_receipt_outcome("RR-1", row.name, "Cancel", "Wrong count")
		self.assertEqual(row.status, "Cancelled")
		self.assertEqual(row.cancelled_by, "receiver@example.com")

	def test_refusals_need_manager_review_and_final_custody_confirmation(self):
		row = self.outcome()
		self.framework.get_roles.return_value = ["Transport Dispatcher"]
		with self.assertRaisesRegex(ValueError, "manager"):
			service.review_receipt_outcome("RR-1", row.name, "Return Declined", "Not eligible")
		self.framework.get_roles.return_value = ["Stock Manager"]
		for custody, confirmed in (("Vehicle", True), ("Customer", False)):
			with self.assertRaisesRegex(ValueError, "final custodian"):
				service.review_receipt_outcome(
					"RR-1",
					row.name,
					"Return Declined",
					"Not eligible",
					custody=custody,
					custodian="Receiver",
					custody_confirmed=confirmed,
				)
		service.review_receipt_outcome(
			"RR-1",
			row.name,
			"Return Declined",
			"Not eligible",
			custody="Customer",
			custodian="Receiver",
			custody_confirmed=True,
		)
		self.assertEqual(service.totals(self.request)[self.item.name]["declined"], 4)

	def test_representing_goods_releases_only_refused_quantity_for_a_new_decision(self):
		row = self.outcome()
		service.review_receipt_outcome(
			"RR-1", row.name, "Re-presented for Receipt", "Customer corrected documents"
		)
		values = service.totals(self.request)[self.item.name]
		self.assertEqual((values["received"], values["open"], values["declined"]), (6, 0, 0))
		self.record(received_qty=4, refused_qty=0)
		self.assertEqual(self.created[0].received_qty, 4)
		self.assertEqual(row.refused_qty, 4)  # History remains intact.

	def test_unresolved_refusal_keeps_request_open_and_posted_quantity_unchanged(self):
		self.outcome()
		state = service.apply_state(
			self.request, dict(status="Resolved", expected_return_qty=10, returned_qty=6)
		)
		self.assertEqual(
			(state["status"], state["returned_qty"], state["open_refused_qty"]), ("Awaiting Receipt", 6, 4)
		)
		self.assertEqual(state["return_difference_qty"], 4)
		self.request.receipt_outcomes[0].resolution = "Return Declined"
		state = service.apply_state(
			self.request, dict(status="Awaiting Inspection", expected_return_qty=10, returned_qty=6)
		)
		self.assertEqual(state["return_difference_qty"], 0)
		self.assertEqual(state["status"], "Awaiting Inspection")  # Does not bypass inspection/credit.

	def test_single_source_receipt_history_uses_multi_receipt_followup_workflow(self):
		self.request.source_documents = [Row(document_type="Delivery Note", source_document="DN-1")]
		self.assertFalse(uses_document_workflow(self.request))
		self.outcome()
		self.assertTrue(uses_document_workflow(self.request))
		self.assertFalse(uses_document_workflow(None))

	def test_direct_history_edit_is_rejected(self):
		original = Mock()
		original.as_dict.return_value = {"name": "OUT-1", "refused_qty": 4}
		changed = Mock()
		changed.as_dict.return_value = {"name": "OUT-1", "refused_qty": 0}
		previous = Row(receipt_outcomes=[original])
		request = Row(receipt_outcomes=[changed], get_doc_before_save=lambda: previous)
		with self.assertRaisesRegex(ValueError, "cannot be edited directly"):
			service.guard_history(request)
		request.receipt_outcomes = [original]
		service.guard_history(request)

	def test_normal_parent_save_metadata_does_not_look_like_history_tampering(self):
		original, current = Mock(), Mock()
		original.as_dict.return_value = {
			"name": "OUT-1",
			"received_qty": 6.0,
			"modified": "2026-12-04 10:00:00",
		}
		current.as_dict.return_value = {"name": "OUT-1", "received_qty": 6, "modified": "2026-12-04 11:00:00"}
		previous = Row(receipt_outcomes=[original])
		service.guard_history(Row(receipt_outcomes=[current], get_doc_before_save=lambda: previous))
