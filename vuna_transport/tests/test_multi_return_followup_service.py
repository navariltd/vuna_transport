"""Source isolation, pickup custody and per-voucher commercial completion."""

import unittest
from unittest.mock import Mock, patch

import frappe

from vuna_transport.services.execution import multi_return_receiving_service as receiving
from vuna_transport.services.execution import return_followup_service as service
from vuna_transport.services.execution import transfer_proof_service
from vuna_transport.tests.test_return_reference_service import Row


class TestReturnFollowups(unittest.TestCase):
	def setUp(self):
		self.framework = self.enterContext(patch.object(service, "frappe"))
		self.framework._dict = frappe._dict
		self.framework.throw.side_effect = lambda message, *a, **kw: (_ for _ in ()).throw(
			ValueError(message)
		)
		self.enterContext(patch.object(service, "_", side_effect=lambda message: message))
		self.enterContext(patch.object(service, "require_document_permission"))
		self.enterContext(patch.object(service, "require_doctype_permission"))
		self.documents = []
		self.enterContext(
			patch.object(service, "linked_documents", side_effect=lambda *a, **kw: self.documents)
		)
		self.commercial = []
		self.enterContext(
			patch.object(service, "commercial_documents", side_effect=lambda *a: self.commercial)
		)
		self.source = Row(
			document_type="Delivery Note", source_document="DN-1", commercial_resolution="Pending"
		)
		self.item = Row(
			name="RRI-1",
			source_document_type="Delivery Note",
			source_document="DN-1",
			delivery_note_item="ORIGINAL-1",
			requested_return_qty=2,
			conversion_factor=12,
		)
		self.request = Row(
			name="RR-1",
			docstatus=1,
			return_context="Customer",
			source_documents=[self.source],
			items=[self.item],
			is_new=lambda: False,
		)
		self.enterContext(patch.object(service, "posted_stock", return_value={"ORIGINAL-1": 24}))

	def test_invoice_inspection_uses_invoice_reference(self):
		self.assertEqual(service.inspection_filter(Row(doctype="Sales Invoice")), "sales_return_invoice")

	def test_stock_receipt_uses_original_request_item_source(self):
		doc = Row(doctype="Stock Entry", items=[Row(vuna_return_request_item="RRI-1")])
		self.assertEqual(service.receipt_source_key(self.request, doc), ("Delivery Note", "DN-1"))

	def test_undecided_source_does_not_close_after_physical_receipt(self):
		self.assertFalse(service.source_commercial_complete(self.request, self.source))

	def test_legacy_declines_do_not_reduce_required_credit_quantities(self):
		self.request.receipt_outcomes = [
			Row(
				return_request_item=self.item.name,
				received_qty=1,
				refused_qty=1,
				status="Recorded",
				resolution="Return Declined",
			)
		]
		rows = service.source_returned_rows(self.request, ("Delivery Note", "DN-1"))
		self.assertEqual(rows[0].requested_return_qty, 2)
		self.assertEqual(self.item.requested_return_qty, 2)  # The approved request remains unchanged.
		self.source.commercial_resolution = "Credit Customer"
		with patch.object(service, "_credit_quantities", return_value={"ORIGINAL-1": 12}):
			self.assertFalse(service.source_commercial_complete(self.request, self.source))

	def test_legacy_declines_cannot_complete_an_unreceived_source(self):
		self.request.receipt_outcomes = [
			Row(
				return_request_item=self.item.name,
				received_qty=0,
				refused_qty=2,
				status="Recorded",
				resolution="Return Declined",
			)
		]
		with patch.object(service, "posted_stock", return_value={}):
			self.assertFalse(service.source_commercial_complete(self.request, self.source))

	def test_no_further_action_requires_audit_and_explanation(self):
		self.source.commercial_resolution = "No Further Action"
		self.assertFalse(service.source_commercial_complete(self.request, self.source))
		self.source.update(
			dict(
				resolution_remarks="Customer accepted exchange elsewhere",
				resolved_by="manager",
				resolved_on="2026-11-27",
			)
		)
		self.assertTrue(service.source_commercial_complete(self.request, self.source))

	def test_source_cannot_close_before_all_its_goods_arrive(self):
		self.source.update(
			dict(
				commercial_resolution="No Further Action",
				resolution_remarks="Reason",
				resolved_by="manager",
				resolved_on="2026-11-27",
			)
		)
		with patch.object(service, "posted_stock", return_value={"ORIGINAL-1": 12}):
			self.assertFalse(service.source_commercial_complete(self.request, self.source))

	def test_replacement_completion_uses_stock_units_and_posted_orders_only(self):
		self.source.commercial_resolution = "Replacement"
		doc = Row(
			doctype="Sales Order",
			docstatus=0,
			vuna_return_source_type="Delivery Note",
			vuna_return_source="DN-1",
			items=[Row(vuna_return_request_item="RRI-1", qty=2, stock_qty=24, conversion_factor=12)],
		)
		self.commercial.append(doc)
		self.assertFalse(service.source_commercial_complete(self.request, self.source))
		doc.docstatus = 1
		self.assertTrue(service.source_commercial_complete(self.request, self.source))

	def test_other_source_replacement_does_not_close_this_source(self):
		self.source.commercial_resolution = "Replacement"
		self.commercial.append(
			Row(
				doctype="Sales Order",
				docstatus=1,
				vuna_return_source_type="Delivery Note",
				vuna_return_source="DN-2",
				items=[Row(vuna_return_request_item="RRI-1", stock_qty=24)],
			)
		)
		self.assertFalse(service.source_commercial_complete(self.request, self.source))

	def test_manual_warehouse_return_has_no_pickup_cap(self):
		self.framework.get_all.return_value = []
		self.framework.db.exists.return_value = False
		self.assertIsNone(service.collection_stock(self.request))

	def test_assigned_but_uncollected_return_has_zero_receivable_quantity(self):
		self.framework.get_all.return_value = []
		self.framework.db.exists.return_value = True
		self.assertEqual(service.collection_stock(self.request), {})

	def test_partial_pickup_caps_receipt_to_actual_stock_quantity(self):
		self.framework.get_all.side_effect = [["POD-1"], [Row(source_row="RRI-1", stock_qty=12)]]
		self.assertEqual(service.collection_stock(self.request), {"RRI-1": 12})

	def test_inspection_progress_tracks_each_receipt_and_original_row(self):
		self.documents = [
			Row(
				doctype="Sales Invoice",
				name="CREDIT-1",
				docstatus=1,
				items=[Row(name="RECEIVED-1", sales_invoice_item="ORIGINAL-1")],
			)
		]
		inspection = Row(
			stock_entry=None,
			results=[Row(sales_invoice_item="RECEIVED-1", result="Accepted", inspection_qty=24)],
		)
		self.framework.db.get_value.return_value = "INSPECTION-1"
		self.framework.get_doc.return_value = inspection
		with patch(
			"vuna_transport.services.execution.inspection_transfer_service.is_disposed", return_value=False
		):
			progress = service.inspection_progress(self.request)
		self.assertTrue(progress["complete"])
		self.assertFalse(progress["disposed"])
		self.assertEqual(progress["accepted"], {"ORIGINAL-1": 24})


class TestSplitReturnReceiving(unittest.TestCase):
	def setUp(self):
		self.framework = self.enterContext(patch.object(receiving, "frappe"))
		self.framework._dict = frappe._dict
		self.framework.throw.side_effect = lambda message, *a, **kw: (_ for _ in ()).throw(
			ValueError(message)
		)
		self.enterContext(patch.object(receiving, "_", side_effect=lambda value: value))
		self.enterContext(patch.object(receiving, "require_document_permission"))
		self.request = Row(
			name="RR",
			items=[Row(name="RRI-1", source_document_type="Stock Entry", source_document="ORIGINAL-1")],
		)

	def test_non_pickup_proof_does_not_resolve_an_arbitrary_request(self):
		self.assertIsNone(receiving.request_for_proof(Row(dispatch_stock_entry=None)))
		self.framework.db.get_value.assert_not_called()

	def test_receipt_group_retains_original_document_and_actual_holding_warehouse(self):
		self.assertEqual(
			receiving._group_for_row(
				self.request, Row(vuna_return_request_item="RRI-1", t_warehouse="Quarantine")
			),
			("Stock Entry", "ORIGINAL-1", "Quarantine"),
		)

	def test_unknown_request_item_cannot_be_borrowed_from_another_return(self):
		with self.assertRaisesRegex(ValueError, "original Return Request Item"):
			receiving._group_for_row(
				self.request, Row(vuna_return_request_item="FOREIGN", t_warehouse="Quarantine")
			)

	def test_one_posted_split_receipt_does_not_complete_a_multi_source_proof(self):
		groups = [
			Row(result=Row(name="P1", conversion_factor=12), kind="Accepted", qty=1),
			Row(result=Row(name="P2", conversion_factor=12), kind="Accepted", qty=1),
		]
		self.framework.get_all.return_value = ["SE-1"]
		self.framework.get_doc.return_value = Row(
			items=[
				Row(vuna_transport_proof_item="P1", vuna_transport_proof_outcome="Accepted", transfer_qty=12)
			]
		)
		with patch(
			"vuna_transport.services.execution.depot_custody_service.receipt_groups", return_value=groups
		):
			self.assertFalse(receiving.receiving_complete(Row(name="POD")))
			self.framework.get_doc.return_value.items.append(
				Row(vuna_transport_proof_item="P2", vuna_transport_proof_outcome="Accepted", transfer_qty=12)
			)
			self.assertTrue(receiving.receiving_complete(Row(name="POD")))

	def test_posting_failure_rolls_back_all_split_receipts(self):
		first, second = Mock(docstatus=0), Mock(docstatus=0)
		second.submit.side_effect = ValueError("stock validation failed")
		with patch.object(receiving, "prepare_receipts", return_value=[first, second]):
			with self.assertRaisesRegex(ValueError, "stock validation failed"):
				receiving.post_receipts(Row(name="POD"))
		self.framework.db.rollback.assert_called_once_with(save_point="post_split_receipts")

	def test_pickup_receipt_failure_rolls_back_the_whole_batch(self):
		with patch.object(receiving, "_create_pickup_receipts", side_effect=ValueError("invalid source")):
			with self.assertRaisesRegex(ValueError, "invalid source"):
				receiving.create_pickup_receipts(self.request)
		self.framework.db.rollback.assert_called_once_with(save_point="pickup_return_receipts")

	def test_mapped_receipts_defer_bundles_until_individual_documents_are_inserted(self):
		self.enterContext(patch.object(receiving, "request_for_proof", return_value=self.request))
		self.framework.get_all.return_value = []
		row = Row(vuna_return_request_item="RRI-1", t_warehouse="Holding")
		doc = Row(docstatus=0, flags=Row(), set=lambda *a: None, insert=lambda **kw: None)
		self.framework.copy_doc.return_value = doc
		with patch.object(
			transfer_proof_service, "_make_receipt_stock_entry", return_value=Row(items=[row])
		) as mapper:
			receiving.prepare_receipts(Row(name="POD"))
		self.assertTrue(mapper.call_args.kwargs["defer_bundles"])
		self.assertEqual((doc.vuna_return_source_type, doc.vuna_return_source), ("Stock Entry", "ORIGINAL-1"))


class TestSplitReceiptValidation(unittest.TestCase):
	def setUp(self):
		self.framework = self.enterContext(patch.object(receiving, "frappe"))
		self.framework._dict = frappe._dict
		self.framework.throw.side_effect = lambda message, *a, **kw: (_ for _ in ()).throw(
			ValueError(message)
		)
		self.enterContext(patch.object(receiving, "_", side_effect=lambda value: value))
		self.request = Row(
			name="RR",
			docstatus=1,
			return_context="Depot",
			company="Company",
			items=[Row(name="RRI-1", source_document_type="Stock Entry", source_document="ORIGINAL-1")],
		)
		self.loading = Row(
			name="LOADING",
			to_warehouse="Vehicle",
			items=[Row(name="LOADED-1", vuna_return_request_item="RRI-1")],
		)
		self.proof = Row(
			name="POD",
			docstatus=1,
			proof_type="Transfer Receipt",
			transport_trip_task="TASK",
			rejected_goods_warehouse="Rejected",
		)
		self.row = Row(
			ste_detail="LOADED-1",
			against_stock_entry="LOADING",
			item_code="MILK",
			uom="Carton",
			stock_uom="Pcs",
			conversion_factor=12,
			qty=1,
			s_warehouse="Vehicle",
			t_warehouse="Holding",
			vuna_return_request_item="RRI-1",
			vuna_transport_proof_item="RESULT",
			vuna_transport_proof_outcome="Accepted",
		)
		self.doc = Row(
			name="RECEIPT",
			docstatus=0,
			vuna_return_request="RR",
			add_to_transit=0,
			outgoing_stock_entry="LOADING",
			company="Company",
			purpose="Material Transfer",
			vuna_return_source_type="Stock Entry",
			vuna_return_source="ORIGINAL-1",
			to_warehouse="Holding",
			items=[self.row],
		)
		self.group = Row(
			result=Row(
				name="RESULT",
				source_row="LOADED-1",
				item_code="MILK",
				uom="Carton",
				stock_uom="Pcs",
				conversion_factor=12,
				batch_no="BATCH",
			),
			kind="Accepted",
			qty=1,
			serial_no="",
		)
		self.framework.get_doc.side_effect = (
			lambda kind, name: Row(transport_demand="DEMAND")
			if kind == "Transport Trip Task"
			else Row(destination_warehouse="Holding")
		)
		self.framework.db.exists.return_value = False
		self.enterContext(
			patch.object(transfer_proof_service, "proof_context", return_value=(Row(), self.loading))
		)
		self.enterContext(
			patch(
				"vuna_transport.services.execution.depot_custody_service.receipt_groups",
				return_value=[self.group],
			)
		)
		self.enterContext(
			patch.object(
				transfer_proof_service,
				"stock_identities",
				return_value={"BATCH": {"stock_qty": 12, "serials": []}},
			)
		)
		self.balance = self.enterContext(patch.object(receiving, "_validate_approved_balance"))

	def test_exact_source_subset_is_validated_against_approved_balance(self):
		receiving.validate_receipt(self.doc, self.proof, self.request)
		self.balance.assert_called_once_with(self.doc, self.request)

	def test_same_item_from_another_loading_row_is_not_interchangeable(self):
		self.loading.items.append(Row(name="LOADED-2", vuna_return_request_item="RRI-1"))
		self.row.ste_detail = "LOADED-2"
		with self.assertRaisesRegex(ValueError, "exact source row"):
			receiving.validate_receipt(self.doc, self.proof, self.request)

	def test_source_header_cannot_claim_another_original_document(self):
		self.doc.vuna_return_source = "FOREIGN"
		with self.assertRaisesRegex(ValueError, "original source"):
			receiving.validate_receipt(self.doc, self.proof, self.request)

	def test_warehouse_and_quantities_must_match_physical_proof(self):
		for field, value in (("t_warehouse", "Elsewhere"), ("qty", 2), ("s_warehouse", "Original Depot")):
			original = self.row.get(field)
			self.row.set(field, value)
			with self.subTest(field=field), self.assertRaises(ValueError):
				receiving.validate_receipt(self.doc, self.proof, self.request)
			self.row.set(field, original)

	def test_duplicate_active_receipt_for_same_source_is_rejected(self):
		self.framework.db.exists.return_value = True
		with self.assertRaisesRegex(ValueError, "already has an active receipt"):
			receiving.validate_receipt(self.doc, self.proof, self.request)

	def test_same_proof_group_cannot_appear_twice(self):
		self.doc.items.append(self.row)
		with self.assertRaisesRegex(ValueError, "source-specific proof"):
			receiving.validate_receipt(self.doc, self.proof, self.request)
