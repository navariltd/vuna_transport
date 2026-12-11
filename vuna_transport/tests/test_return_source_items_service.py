"""Source-aware Get Items must preserve edits and reuse stock-unit validation."""

import unittest
from unittest.mock import patch

import frappe

from vuna_transport.services.execution import return_source_items_service as service
from vuna_transport.tests.test_return_reference_service import Row


class TestReturnSourceItems(unittest.TestCase):
	def setUp(self):
		self.framework = self.enterContext(patch.object(service, "frappe"))
		self.framework._dict = frappe._dict
		self.framework.db.get_value.return_value = 0
		self.enterContext(patch.object(service, "_", side_effect=lambda value: value))

		def fail(message, *args, **kwargs):
			raise ValueError(message)

		self.framework.throw.side_effect = fail
		self.permission = self.enterContext(patch.object(service, "require_document_permission"))
		self.create = self.enterContext(patch.object(service, "require_doctype_permission"))
		self.sources = [self.source("DN-1"), self.source("DN-2"), self.source("DN-3")]
		self.resolve = self.enterContext(
			patch.object(service, "resolve_source_documents", return_value=self.sources)
		)
		self.balance = self.enterContext(
			patch.object(service.returns, "get_remaining_returnable_quantity", return_value=2)
		)
		self.enterContext(patch.object(service, "get_single_delivery_note_item_batch", return_value=None))
		self.enterContext(
			patch.object(
				service.returns, "_round_return_request_qty", side_effect=lambda value: round(value, 3)
			)
		)
		self.request = Row(
			name="new-rr",
			docstatus=0,
			company="Company",
			customer="Customer",
			return_context="Customer",
			source_documents=[],
			return_documents=[],
			items=[],
			__islocal=True,
		)
		self.request.precision = lambda _field: 3

	def source(self, name, kind="Delivery Note"):
		return Row(
			doctype=kind,
			name=name,
			posting_date="2026-11-27",
			customer="Customer",
			items=[
				Row(
					name=f"{name}-ITEM",
					item_code="MILK",
					item_name="Milk",
					qty=2,
					uom="Carton",
					stock_uom="Pcs",
					conversion_factor=12,
				)
			],
		)

	def populate(self):
		return service.populate_source_items(self.request)

	def test_three_sources_load_same_item_as_three_distinct_rows(self):
		self.assertEqual(self.populate(), 3)
		self.assertEqual([row.source_document for row in self.request.items], ["DN-1", "DN-2", "DN-3"])
		self.assertEqual(len(self.request.source_documents), 3)
		self.assertIsNone(self.request.get("delivery_note"))
		self.create.assert_called_once_with("Return Request", "create")

	def test_initial_mandatory_table_placeholder_does_not_block_get_items(self):
		self.request.items = [
			Row(
				name="new-item",
				idx=1,
				doctype="Return Request Item",
				parent="new-rr",
				parenttype="Return Request",
				parentfield="items",
				docstatus=0,
				conversion_factor=1,
				received_qty=0,
				accepted_return_qty=0,
				rejected_return_qty=0,
				resolution_qty=0,
				__islocal=1,
			)
		]
		self.assertEqual(self.populate(), 3)
		self.assertEqual(len(self.request.items), 3)
		self.assertEqual([row.source_document for row in self.request.items], ["DN-1", "DN-2", "DN-3"])

	def test_blank_rows_among_valid_edited_items_are_removed_without_replacing_edits(self):
		self.populate()
		item = self.request.items[0]
		item.requested_return_qty, item.return_reason = 1, "Damaged"
		self.request.items.append(Row(name="new-placeholder", conversion_factor=1))
		self.assertEqual(self.populate(), 0)
		self.assertEqual(len(self.request.items), 3)
		self.assertIs(self.request.items[0], item)
		self.assertEqual((item.requested_return_qty, item.return_reason), (1, "Damaged"))

	def test_incomplete_user_entered_rows_are_not_silently_discarded(self):
		for values in (
			{"item_code": "MILK"},
			{"requested_return_qty": 1},
			{"return_reason": "Damaged"},
			{"source_document": "DN-1"},
			{"conversion_factor": 2},
			{"custom_notes": "Keep this entry"},
		):
			row = Row(**values)
			self.request.items = [row]
			with self.subTest(values=values), self.assertRaisesRegex(ValueError, "selected source"):
				self.populate()
			self.assertIs(self.request.items[0], row)

	def test_refetch_preserves_quantity_uom_reason_and_row_identity(self):
		self.populate()
		row = self.request.items[0]
		row.uom, row.conversion_factor, row.requested_return_qty = "Pcs", 1, 5
		row.return_reason = "Damaged"
		self.assertEqual(self.populate(), 0)
		self.assertIs(self.request.items[0], row)
		self.assertEqual(
			(row.uom, row.conversion_factor, row.requested_return_qty, row.return_reason),
			("Pcs", 1, 5, "Damaged"),
		)

	def test_zero_balance_is_not_added(self):
		self.balance.return_value = 0
		self.assertEqual(self.populate(), 0)

	def test_partial_carton_defaults_to_pieces_without_over_returning(self):
		self.balance.return_value = 1 / 12
		self.populate()
		row = self.request.items[0]
		self.assertEqual((row.uom, row.conversion_factor, row.requested_return_qty), ("Pcs", 1, 1))

	def test_single_source_keeps_legacy_integrations(self):
		self.sources[:] = self.sources[:1]
		self.populate()
		self.assertEqual(self.request.delivery_note, "DN-1")

	def test_stock_invoice_keeps_typed_invoice_row_link(self):
		self.sources[:] = [self.source("INV-1", "Sales Invoice")]
		with patch.object(service.returns, "get_remaining_returnable_sales_invoice_quantity", return_value=2):
			self.populate()
		self.assertEqual(self.request.sales_invoice, "INV-1")
		self.assertEqual(self.request.items[0].sales_invoice_item, "INV-1-ITEM")

	def test_removed_source_requires_explicit_item_removal(self):
		self.populate()
		self.sources.pop()
		with self.assertRaisesRegex(ValueError, "Remove stale items"):
			self.populate()
		self.assertEqual(len(self.request.items), 3)

	def test_generic_source_fields_cannot_forge_membership(self):
		self.request.items = [
			Row(source_document="DN-1", source_item="DN-1-ITEM", delivery_note_item="FOREIGN")
		]
		with self.assertRaisesRegex(ValueError, "selected source"):
			self.populate()

	def test_more_than_one_typed_source_link_is_rejected(self):
		self.request.items = [Row(delivery_note_item="DN-1-ITEM", sales_invoice_item="INVOICE-ITEM")]
		with self.assertRaisesRegex(ValueError, "one selected source"):
			self.populate()

	def test_duplicate_customer_source_row_is_rejected_even_with_another_uom_or_batch(self):
		self.populate()
		self.request.items.append(Row(**vars(self.request.items[0])))
		self.request.items[-1].uom = "Pcs"
		self.request.items[-1].batch_no = "OTHER"
		with self.assertRaisesRegex(ValueError, "appear only once"):
			self.populate()

	def test_real_source_reference_cannot_be_used_for_an_unrelated_item(self):
		self.populate()
		self.request.items[0].item_code = "UNRELATED"
		with self.assertRaisesRegex(ValueError, "does not match its original"):
			self.populate()

	def test_same_depot_source_batch_cannot_be_duplicated_but_distinct_batches_are_valid(self):
		stock = self.source("STE", "Stock Entry")
		self.request.items = [
			Row(stock_entry_detail="STE-ITEM", item_code="MILK", batch_no="B1"),
			Row(stock_entry_detail="STE-ITEM", item_code="MILK", batch_no="B2"),
		]
		groups = service._source_rows(self.request, [stock])
		self.assertEqual(len(groups[("Stock Entry", "STE")]), 2)
		self.request.items[-1].batch_no = "B1"
		with self.assertRaisesRegex(ValueError, "appear only once"):
			service._source_rows(self.request, [stock])

	def test_proof_and_submitted_documents_cannot_get_items(self):
		for values in ({"docstatus": 1}, {"proof_of_delivery": "POD"}, {"shipment_diversion": "SD"}):
			with self.subTest(values=values):
				request = Row(**{**self.request.__dict__, **values})
				with self.assertRaisesRegex(ValueError, "manual draft"):
					service.populate_source_items(request)

	def test_existing_draft_requires_write_access_and_uses_own_exclusion(self):
		self.request.set("__islocal", False)
		self.framework.get_doc.return_value = Row(docstatus=0)
		self.populate()
		self.permission.assert_called_once_with(self.framework.get_doc.return_value, "write")
		self.balance.assert_any_call("DN-1-ITEM", "new-rr")

	def test_stored_submitted_document_cannot_be_disguised_as_draft(self):
		self.request.set("__islocal", False)
		self.framework.get_doc.return_value = Row(docstatus=1)
		with self.assertRaisesRegex(ValueError, "Only manual draft"):
			self.populate()

	def test_depot_remaining_quantity_excludes_other_requests_and_serials(self):
		self.sources[:] = [self.source("SE-1", "Stock Entry")]
		self.request.return_context, self.request.source_warehouse = "Depot", "Depot"
		option = frappe._dict(
			stock_entry_detail="SE-1-ITEM",
			batch_no="B",
			serial_no="S1\nS2",
			delivered_qty=2,
			conversion_factor=1,
			uom="Pcs",
			stock_uom="Pcs",
		)
		with (
			patch.object(service, "source_options", return_value=[option]),
			patch.object(
				service,
				"_depot_reservations",
				return_value=[
					Row(
						stock_entry_detail="SE-1-ITEM",
						batch_no="B",
						serial_no="S1",
						requested_return_qty=1,
						conversion_factor=1,
					)
				],
			),
		):
			self.populate()
		self.assertEqual(self.request.items[0].requested_return_qty, 1)
		self.assertEqual(self.request.items[0].serial_no, "S2")

	def test_multi_source_validation_runs_existing_checks_for_each_source(self):
		self.populate()
		with (
			patch("vuna_transport.services.demand.delivery_method_service.validate_source_delivery_method"),
			patch.object(service.returns, "_validate_return_warehouse"),
			patch.object(service.returns, "_validate_items") as validate,
		):
			service.validate_source_draft(self.request)
		self.assertEqual(validate.call_count, 3)
		for call, source in zip(validate.call_args_list, self.sources, strict=True):
			self.assertEqual(call.args[0].items[0].source_document, source.name)
			self.assertIs(call.args[0].items[0], self.request.items[self.sources.index(source)])
		self.resolve.assert_called_with(self.request, lock=True)
		self.assertEqual(self.request.status, "Draft")
		self.assertEqual(self.request.expected_return_qty, 6)

	def test_multi_source_submission_requires_items_from_every_selected_source(self):
		self.populate()
		self.request.items.pop()
		self.request.docstatus = 1
		self.request.get_doc_before_save = lambda: None
		with patch("vuna_transport.services.demand.delivery_method_service.validate_source_delivery_method"):
			with self.assertRaisesRegex(ValueError, "each selected source"):
				service.validate_source_draft(self.request)

	def test_multi_source_depot_validation_uses_each_incoming_voucher(self):
		self.sources[:] = [self.source("SE-1", "Stock Entry"), self.source("SE-2", "Stock Entry")]
		self.request.return_context = "Depot"
		self.request.items = [
			Row(stock_entry_detail=f"{source.name}-ITEM", requested_return_qty=1) for source in self.sources
		]
		with (
			patch("vuna_transport.services.demand.delivery_method_service.validate_source_delivery_method"),
			patch.object(service.returns, "_validate_return_warehouse"),
			patch.object(service, "validate_manual_depot_return") as validate,
		):
			service.validate_source_draft(self.request)
		self.assertEqual(
			[call.args[0].source_stock_entry for call in validate.call_args_list], ["SE-1", "SE-2"]
		)
		self.assertTrue(all(call.kwargs == {"update_state": False} for call in validate.call_args_list))
		self.assertIsNone(self.request.source_stock_entry)

	def test_new_get_items_is_post_only(self):
		from vuna_transport.vuna_transport.doctype.return_request.return_request import ReturnRequest

		self.assertEqual(
			tuple(frappe.allowed_http_methods_for_whitelisted_func[ReturnRequest.get_items]), ("POST",)
		)
