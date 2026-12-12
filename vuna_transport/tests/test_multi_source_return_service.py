"""Separate vouchers, cumulative stock limits and source-aware return progress."""

import copy
import unittest
from unittest.mock import Mock, patch

import frappe

from vuna_transport.services.execution import multi_source_return_service as service
from vuna_transport.tests.test_return_reference_service import Row


class TestMultiSourceReturns(unittest.TestCase):
	def setUp(self):
		self.enterContext(
			patch(
				"vuna_transport.services.execution.return_source_items_service._is_stock_item",
				return_value=True,
			)
		)
		self.framework = self.enterContext(patch.object(service, "frappe"))
		self.framework._dict = frappe._dict
		self.enterContext(patch.object(service, "_", side_effect=lambda value: value))

		def fail(message, *args, **kwargs):
			raise ValueError(message)

		self.framework.throw.side_effect = fail
		self.framework.db.get_value.return_value = None
		self.permission = self.enterContext(patch.object(service, "require_document_permission"))
		self.collection = self.enterContext(
			patch(
				"vuna_transport.services.execution.return_followup_service.collection_stock",
				return_value=None,
			)
		)
		self.create = self.enterContext(patch.object(service, "require_doctype_permission"))
		self.documents = []
		self.linked = self.enterContext(
			patch.object(
				service,
				"linked_documents",
				side_effect=lambda request, omit=None: [
					doc for doc in self.documents if (doc.doctype, doc.name) != omit
				],
			)
		)
		self.sources = [
			Row(
				doctype="Delivery Note",
				name=f"DN-{idx}",
				items=[
					Row(
						name=f"DNI-{idx}",
						item_code="MILK",
						qty=10,
						stock_qty=120,
						conversion_factor=12,
						batch_no=None,
						serial_no="",
					)
				],
			)
			for idx in (1, 2, 3)
		]
		self.request = Row(
			doctype="Return Request",
			name="RR-1",
			company="Company",
			customer="Customer",
			return_context="Customer",
			return_warehouse="Holding",
			status="Awaiting Sales Return",
			docstatus=1,
			source_documents=[
				Row(document_type="Delivery Note", source_document=source.name) for source in self.sources
			],
			return_documents=[],
			items=[
				Row(
					name=f"RRI-{idx}",
					item_code="MILK",
					delivery_note_item=f"DNI-{idx}",
					source_document_type="Delivery Note",
					source_document=f"DN-{idx}",
					source_item=f"DNI-{idx}",
					uom="Pcs",
					stock_uom="Pcs",
					conversion_factor=1,
					requested_return_qty=5,
					batch_no=None,
					serial_no="",
					precision=lambda field: 3,
				)
				for idx in (1, 2, 3)
			],
			reload=Mock(),
			__islocal=False,
			get_doc_before_save=lambda: None,
		)
		self.framework.get_doc.return_value = self.request
		self.resolve = self.enterContext(
			patch.object(service, "resolve_source_documents", return_value=self.sources)
		)
		self.enterContext(
			patch.object(service.returns, "_has_completed_commercial_resolution", return_value=False)
		)
		self.enterContext(patch.object(service.returns, "_map_split_sales_return_rows"))
		self.enterContext(patch.object(service.returns, "_map_split_credit_note_rows"))

	def document(self, idx=1, qty=-5, *, status=1, source=None):
		return Row(
			doctype="Delivery Note",
			name=f"RETURN-{idx}",
			company="Company",
			customer="Customer",
			return_against=source or f"DN-{idx}",
			is_return=1,
			docstatus=status,
			vuna_return_request=self.request.name,
			items=[
				Row(
					dn_detail=f"DNI-{idx}",
					item_code="MILK",
					uom="Pcs",
					stock_uom="Pcs",
					conversion_factor=1,
					warehouse="Holding",
					qty=qty,
					stock_qty=qty,
					batch_no=None,
					serial_no="",
					precision=lambda field: 3,
				)
			],
		)

	def test_legacy_and_mock_documents_do_not_accidentally_enter_multi_source_workflow(self):
		self.assertFalse(service.is_multi_source(Row()))
		self.assertFalse(service.is_multi_source(Mock()))
		self.assertTrue(service.is_multi_source(self.request))

	def test_legacy_receipt_decisions_do_not_cap_generated_sales_returns(self):
		self.request.receipt_outcomes = [
			Row(
				return_request_item="RRI-1", received_qty=3, refused_qty=2, status="Recorded", resolution=None
			)
		]
		with (
			patch.object(
				service,
				"_sales_target",
				return_value=Row(doctype="Delivery Note", name="RETURN-1", insert=Mock()),
			) as target,
			patch.object(service, "refresh_document_index"),
			patch.object(service.returns, "recalculate_return_request"),
		):
			result = service.create_return_documents(self.request.name)
		self.assertEqual(len(result), 3)
		self.assertEqual(
			{key: qty for call in target.call_args_list for key, qty in call.args[3].items()},
			{"RRI-1": 5, "RRI-2": 5, "RRI-3": 5},
		)

	def test_legacy_declines_cannot_resolve_unreceived_returns(self):
		self.request.receipt_outcomes = [
			Row(
				return_request_item=row.name,
				received_qty=0,
				refused_qty=row.requested_return_qty,
				status="Recorded",
				resolution="Return Declined",
			)
			for row in self.request.items
		]
		with (
			patch(
				"vuna_transport.services.execution.return_followup_service.source_commercial_complete",
				return_value=True,
			),
			patch(
				"vuna_transport.services.execution.return_followup_service.inspection_progress",
				return_value={"complete": True, "disposed": True, "accepted": {}, "rejected": {}},
			),
		):
			result = service.returns.get_return_request_state(self.request)
		self.assertEqual(
			(result["status"], result["returned_qty"], result["return_difference_qty"]),
			("Awaiting Sales Return", 0, 15),
		)

	def test_partially_received_returns_keep_the_real_remaining_quantity_despite_legacy_declines(self):
		self.documents = [self.document(idx, -3) for idx in (1, 2, 3)]
		self.request.receipt_outcomes = [
			Row(
				return_request_item=row.name,
				received_qty=3,
				refused_qty=2,
				status="Recorded",
				resolution="Return Declined",
			)
			for row in self.request.items
		]
		with (
			patch(
				"vuna_transport.services.execution.return_followup_service.source_commercial_complete",
				return_value=True,
			),
			patch(
				"vuna_transport.services.execution.return_followup_service.inspection_progress",
				return_value={"complete": False, "disposed": False, "accepted": {}, "rejected": {}},
			),
		):
			result = service.returns.get_return_request_state(self.request)
		self.assertEqual(
			(result["status"], result["returned_qty"], result["return_difference_qty"]),
			("Partially Received", 9, 6),
		)

	def test_stock_units_from_separate_documents_use_each_return_uom(self):
		self.documents = [self.document(1, -2), self.document(2, -3)]
		self.request.items[1].uom, self.request.items[1].conversion_factor = "Carton", 12
		state = service.state(self.request)
		self.assertEqual(state["returned_by_item"], {"DNI-1": 2, "DNI-2": 0.25, "DNI-3": 0})
		self.assertEqual(state["returned_stock_by_item"]["DNI-2"], 3)

	def test_partial_receipts_do_not_advance_past_missing_source_quantities(self):
		self.documents = [self.document(1)]
		state = service.state(self.request)
		self.assertEqual(state["status"], "Awaiting Sales Return")
		self.assertEqual(state["returned_qty"], 5)
		self.assertEqual(state["return_difference_qty"], 10)

	def test_drafts_are_visible_but_are_not_stock_receipts(self):
		self.documents = [self.document(1, status=0)]
		state = service.state(self.request)
		self.assertEqual((state["status"], state["returned_qty"]), ("Awaiting Return Submission", 0))

	def test_all_sources_received_require_inspection_for_every_receipt(self):
		self.documents = [self.document(idx) for idx in (1, 2, 3)]
		self.assertEqual(service.state(self.request)["status"], "Awaiting Inspection")
		self.assertEqual(service.state(self.request)["returned_qty"], 15)

	def test_inspections_without_posted_dispositions_do_not_resolve_request(self):
		self.documents = [self.document(idx) for idx in (1, 2, 3)]
		with patch(
			"vuna_transport.services.execution.return_followup_service.inspection_progress",
			return_value={"complete": True, "disposed": False, "accepted": {}, "rejected": {}},
		):
			self.assertEqual(service.state(self.request)["status"], "Awaiting Disposition")

	def test_cancellation_removes_only_its_own_contribution(self):
		self.documents = [self.document(1), self.document(2), self.document(3, status=2)]
		state = service.state(self.request)
		self.assertEqual((state["returned_qty"], state["return_difference_qty"]), (10, 5))

	def test_valid_source_specific_return_passes(self):
		service.validate_target(self.document(), self.request)
		self.resolve.assert_called_once_with(self.request, lock=True)

	def test_voucher_cannot_include_an_item_from_another_selected_source(self):
		doc = self.document(1)
		doc.items[0].dn_detail = "DNI-2"
		with self.assertRaisesRegex(ValueError, "approved source"):
			service.validate_target(doc, self.request)

	def test_voucher_source_must_be_selected(self):
		with self.assertRaisesRegex(ValueError, "exactly one selected source"):
			service.validate_target(self.document(source="UNRELATED"), self.request)

	def test_other_customers_and_non_returns_are_rejected(self):
		for changes in ({"customer": "Another"}, {"is_return": 0}, {"company": "Other"}):
			doc = self.document().update(changes)
			with self.subTest(changes=changes), self.assertRaises(ValueError):
				service.validate_target(doc, self.request)

	def test_positive_sales_return_and_nonfinite_quantity_are_rejected(self):
		for qty in (0, 2, float("nan"), float("inf")):
			with self.subTest(qty=qty), self.assertRaises(ValueError):
				service.validate_target(self.document(qty=qty), self.request)

	def test_cumulative_quantity_includes_previous_partial_receipts(self):
		self.documents = [self.document(1, -3)]
		doc = self.document(1, -3)
		doc.name = "SECOND-PARTIAL"
		with self.assertRaisesRegex(ValueError, "Cumulative returned"):
			service.validate_target(doc, self.request)

	def test_split_rows_are_summed_before_quantity_check(self):
		doc = self.document(qty=-3)
		doc.items.append(copy.deepcopy(doc.items[0]))
		with self.assertRaisesRegex(ValueError, "Cumulative returned"):
			service.validate_target(doc, self.request)

	def test_editing_current_voucher_does_not_count_it_twice(self):
		doc = self.document()
		self.documents = [doc]
		service.validate_target(doc, self.request)

	def test_uom_factor_warehouse_and_item_cannot_be_forged(self):
		for field, value in (
			("uom", "Carton"),
			("conversion_factor", 12),
			("warehouse", "Elsewhere"),
			("item_code", "OTHER"),
		):
			doc = self.document()
			setattr(doc.items[0], field, value)
			with self.subTest(field=field), self.assertRaises(ValueError):
				service.validate_target(doc, self.request)

	def test_approved_source_selection_and_quantities_cannot_change(self):
		previous = copy.deepcopy(self.request)
		self.request.get_doc_before_save = lambda: previous
		service.validate_approved_sources(self.request)
		self.request.items[0].requested_return_qty = 6
		with self.assertRaisesRegex(ValueError, "cannot change"):
			service.validate_approved_sources(self.request)

	def test_removing_sources_after_submission_is_rejected(self):
		previous = copy.deepcopy(self.request)
		self.request.get_doc_before_save = lambda: previous
		self.request.source_documents = self.request.source_documents[:1]
		with self.assertRaisesRegex(ValueError, "cannot change"):
			service.validate_approved_sources(self.request)

	def test_request_cannot_cancel_with_active_drafts_or_receipts(self):
		self.documents = [self.document(status=0)]
		with self.assertRaisesRegex(ValueError, "Cancel or delete all"):
			service.guard_request_cancellation(self.request)

	def test_document_index_is_rebuilt_from_real_reverse_links(self):
		self.request.return_documents = [Row(document_type="Delivery Note", document_name="FORGED")]
		self.documents = [self.document(status=0)]
		service.refresh_document_index(self.request)
		row = self.request.return_documents[0]
		self.assertEqual(
			(row.document_name, row.source_document, row.document_status), ("RETURN-1", "DN-1", "Draft")
		)

	def test_creation_reuses_existing_drafts_for_each_source(self):
		self.documents = [self.document(idx, status=0) for idx in (1, 2, 3)]
		with (
			patch.object(service, "refresh_document_index"),
			patch.object(service.returns, "recalculate_return_request"),
			patch.object(service, "_sales_target") as target,
		):
			result = service.create_return_documents(self.request.name)
		target.assert_not_called()
		self.assertEqual([row["name"] for row in result], ["RETURN-1", "RETURN-2", "RETURN-3"])

	def test_creation_skips_fully_received_sources(self):
		self.documents = [self.document(idx) for idx in (1, 2, 3)]
		with (
			patch.object(service, "refresh_document_index"),
			patch.object(service.returns, "recalculate_return_request"),
			patch.object(service, "_sales_target") as target,
		):
			self.assertEqual(service.create_return_documents(self.request.name), [])
		target.assert_not_called()

	def test_creation_rolls_back_entire_batch_if_a_later_source_fails(self):
		target = Row(doctype="Delivery Note", name="CREATED", insert=Mock())
		with patch.object(service, "_sales_target", side_effect=[target, ValueError("mapping failed")]):
			with self.assertRaisesRegex(ValueError, "mapping failed"):
				service.create_return_documents(self.request.name)
		self.framework.db.rollback.assert_called_once_with(save_point="multi_return_creation")

	def test_creation_checks_all_permissions_before_creating_any_documents(self):
		self.create.side_effect = ValueError("not allowed")
		with patch.object(service, "_sales_target") as target:
			with self.assertRaisesRegex(ValueError, "not allowed"):
				service.create_return_documents(self.request.name)
		target.assert_not_called()

	def test_legacy_commercial_actions_require_an_explicit_source(self):
		with self.assertRaisesRegex(ValueError, "Choose an individual source"):
			service.require_single_source_workflow(self.request)

	def depot_document(self):
		self.request.return_context, self.request.source_warehouse = "Depot", "Depot"
		for source, selected, item in zip(
			self.sources, self.request.source_documents, self.request.items, strict=True
		):
			source.doctype = selected.document_type = "Stock Entry"
			if item.get("delivery_note_item"):
				item.stock_entry_detail, item.delivery_note_item = item.delivery_note_item, None
			item.source_document_type = "Stock Entry"
		return Row(
			doctype="Stock Entry",
			name="RECEIPT-1",
			docstatus=0,
			company="Company",
			purpose="Material Transfer",
			add_to_transit=0,
			outgoing_stock_entry=None,
			items=[
				Row(
					vuna_return_request_item="RRI-1",
					against_stock_entry="DN-1",
					ste_detail="DNI-1",
					item_code="MILK",
					qty=5,
					transfer_qty=5,
					conversion_factor=1,
					uom="Pcs",
					stock_uom="Pcs",
					s_warehouse="Depot",
					t_warehouse="Holding",
					batch_no=None,
					serial_no="",
					precision=lambda field: 3,
				)
			],
		)

	def test_depot_voucher_preserves_one_source_and_approved_stock_lineage(self):
		service.validate_target(self.depot_document(), self.request)

	def test_single_source_depot_receipt_uses_the_same_strict_validation(self):
		doc = self.depot_document()
		self.request.source_documents = self.request.source_documents[:1]
		self.request.items = self.request.items[:1]
		self.resolve.return_value = self.sources[:1]
		doc.vuna_return_request = self.request.name
		doc.get_doc_before_save = lambda: None
		service.validate_linked_document(doc)
		doc.items[0].s_warehouse = "Wrong Depot"
		with self.assertRaisesRegex(ValueError, "pickup warehouse"):
			service.validate_linked_document(doc)

	def test_desk_receipt_cannot_move_original_stock_after_pickup_is_assigned(self):
		doc = self.depot_document()
		self.collection.return_value = {}
		with self.assertRaisesRegex(ValueError, "transit Stock Entry"):
			service.validate_target(doc, self.request)

	def test_existing_single_source_transit_receipts_keep_their_own_validation_path(self):
		doc = self.depot_document()
		self.request.source_documents = self.request.source_documents[:1]
		doc.vuna_return_request = self.request.name
		doc.outgoing_stock_entry = "PICKUP"
		doc.get_doc_before_save = lambda: None
		with patch.object(service, "validate_target") as validate:
			service.validate_linked_document(doc)
		validate.assert_not_called()

	def test_inspection_removal_releases_only_its_derived_navigation_backlink(self):
		self.request.source_documents = self.request.source_documents[:1]
		doc = Row(doctype="Return Inspection", name="RIN", return_request=self.request.name)
		service.prepare_document_removal(doc)
		self.framework.db.delete.assert_called_once_with(
			"Return Request Document",
			{
				"parent": self.request.name,
				"parenttype": "Return Request",
				"document_type": "Return Inspection",
				"document_name": "RIN",
			},
		)

	def test_depot_voucher_cannot_mix_receipts_from_two_sources(self):
		doc = self.depot_document()
		second = copy.deepcopy(doc.items[0])
		second.against_stock_entry = "DN-2"
		doc.items.append(second)
		with self.assertRaisesRegex(ValueError, "exactly one selected source"):
			service.validate_target(doc, self.request)

	def test_depot_receipt_must_preserve_source_warehouse_and_original_row(self):
		for field, value in (
			("s_warehouse", "Another"),
			("ste_detail", "FOREIGN"),
			("t_warehouse", "Another"),
		):
			with self.subTest(field=field):
				doc = self.depot_document()
				setattr(doc.items[0], field, value)
				with self.assertRaises(ValueError):
					service.validate_target(doc, self.request)

	def test_depot_receipt_cannot_load_transit_stock(self):
		doc = self.depot_document()
		doc.add_to_transit = 1
		with self.assertRaisesRegex(ValueError, "ordinary receiving"):
			service.validate_target(doc, self.request)

	def test_saved_document_cannot_be_moved_to_a_single_source_request(self):
		doc = self.document()
		doc.vuna_return_request = "OTHER-REQUEST"
		doc.get_doc_before_save = lambda: Row(vuna_return_request=self.request.name)
		with self.assertRaisesRegex(ValueError, "link cannot change"):
			service.validate_linked_document(doc)

	def test_client_cannot_reuse_a_foreign_metadata_child_name(self):
		self.request.return_documents = [
			Row(name="FOREIGN-CHILD", document_type="Delivery Note", document_name="RETURN-1")
		]
		self.documents = [self.document(status=0)]
		self.framework.get_all.return_value = []
		service.refresh_document_index(self.request)
		self.assertIsNone(self.request.return_documents[0].get("name"))

	def test_invoice_stock_is_aggregated_without_a_legacy_credit_header(self):
		for item in self.request.items:
			item.sales_invoice_item, item.delivery_note_item = item.delivery_note_item, None
		doc = self.document(1, -2)
		doc.doctype = "Sales Invoice"
		doc.items[0].sales_invoice_item = "DNI-1"
		doc.items[0].dn_detail = None
		self.documents = [doc]
		self.assertEqual(service.posted_stock(self.request)["DNI-1"], 2)
		self.assertEqual(service.state(self.request)["returned_qty"], 2)

	def test_creation_endpoint_requires_post(self):
		self.assertEqual(
			tuple(frappe.allowed_http_methods_for_whitelisted_func[service.create_return_documents]),
			("POST",),
		)
