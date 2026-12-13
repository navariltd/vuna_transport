"""Customer invoice references resolve to stock-owning Delivery Notes, not credit notes."""

from unittest import TestCase
from unittest.mock import Mock, patch

import frappe

from vuna_transport.services.execution import return_reference_service as service
from vuna_transport.services.execution import return_source_items_service as items
from vuna_transport.tests.test_return_reference_service import Row


class TestInvoiceReturnSources(TestCase):
	def setUp(self):
		self.framework = self.enterContext(patch.object(service, "frappe"))
		self.framework._dict = frappe._dict
		self.framework.flags.mute_messages = False
		self.framework.ValidationError = frappe.ValidationError
		self.framework.PermissionError = frappe.PermissionError
		self.framework.DoesNotExistError = frappe.DoesNotExistError
		self.framework.throw.side_effect = lambda message, *args: (_ for _ in ()).throw(ValueError(message))
		self.framework.get_all.return_value = []
		self.framework.db.get_value.return_value = 0
		self.permission = self.enterContext(patch.object(service, "require_document_permission"))
		self.enterContext(patch.object(service, "require_company_access"))
		self.enterContext(patch.object(items, "_is_stock_item", side_effect=lambda code: code != "SERVICE"))
		self.balance = self.enterContext(
			patch.object(items.returns, "get_remaining_returnable_quantity", return_value=3)
		)
		self.notes = [self.note("DN-1"), self.note("DN-2")]
		self.invoice = Row(
			doctype="Sales Invoice",
			name="SI-1",
			company="Company",
			customer="Customer",
			docstatus=1,
			is_return=0,
			update_stock=0,
			items=[
				Row(delivery_note="DN-1"),
				Row(delivery_note="DN-2"),
				Row(item_code="SERVICE", delivery_note=None),
			],
		)
		self.docs = {
			("Sales Invoice", "SI-1"): self.invoice,
			**{("Delivery Note", doc.name): doc for doc in self.notes},
		}
		self.framework.get_doc.side_effect = lambda kind, name: self.docs[(kind, name)]
		self.request = Row(
			name="new-rr",
			__islocal=True,
			docstatus=0,
			company="Company",
			customer="Customer",
			return_context="Customer",
			source_documents=[Row(document_type="Sales Invoice", source_document="SI-1")],
			invoice_references=[],
			items=[],
			return_documents=[],
		)
		self.framework.get_cached_value.side_effect = lambda kind, name, field: 0 if name == "SERVICE" else 1

	def note(self, name):
		return Row(
			doctype="Delivery Note",
			name=name,
			company="Company",
			customer="Customer",
			docstatus=1,
			is_return=0,
			posting_date="2026-12-12",
			shipping_address_name=None,
			items=[
				Row(
					name=name + "-ROW",
					item_code="MILK",
					item_name="Milk",
					qty=5,
					uom="Pcs",
					stock_uom="Pcs",
					conversion_factor=1,
				)
			],
		)

	def resolve(self, **kwargs):
		return service.resolve_source_documents(self.request, **kwargs)

	def test_invoice_expands_to_each_delivery_note_and_remains_a_read_only_reference(self):
		self.assertEqual(self.resolve(), self.notes)
		self.assertEqual(
			[(row.document_type, row.source_document) for row in self.request.source_documents],
			[("Delivery Note", "DN-1"), ("Delivery Note", "DN-2")],
		)
		self.assertEqual([row.sales_invoice for row in self.request.invoice_references], ["SI-1"])

	def test_overlapping_invoice_and_direct_note_selection_deduplicates_physical_sources(self):
		invoice2 = Row(**{**vars(self.invoice), "name": "SI-2", "items": [Row(delivery_note="DN-2")]})
		self.docs[("Sales Invoice", "SI-2")] = invoice2
		existing = Row(
			document_type="Delivery Note", source_document="DN-2", pickup_address="Approved custom location"
		)
		self.request.source_documents.extend(
			[Row(document_type="Sales Invoice", source_document="SI-2"), existing]
		)
		self.assertEqual(len(self.resolve()), 2)
		self.assertIs(self.request.source_documents[1], existing)
		self.assertEqual(existing.pickup_address, "Approved custom location")
		self.assertEqual([row.sales_invoice for row in self.request.invoice_references], ["SI-1", "SI-2"])

	def test_invoice_first_delivery_notes_are_discovered_via_their_standard_backlink(self):
		self.invoice.items = [Row(delivery_note=None)]
		self.framework.get_all.return_value = ["DN-2", "DN-2"]
		self.assertEqual(self.resolve(), [self.notes[1]])
		self.framework.get_all.assert_called_with(
			"Delivery Note Item",
			filters={"against_sales_invoice": "SI-1", "docstatus": 1},
			pluck="parent",
			order_by="parent, idx",
		)

	def test_get_items_uses_note_stock_rows_remaining_balances_and_preserves_repeat_edits(self):
		self.notes[0].items.append(Row(name="SERVICE-ROW", item_code="SERVICE", qty=1))
		self.notes[0].shipping_address_name = "Meru"
		self.notes[1].shipping_address_name = "Nairobi"
		with (
			patch(
				"vuna_transport.services.execution.return_pickup_address_service.validate_customer_address"
			),
			patch.object(items, "frappe", self.framework),
			patch.object(items, "require_doctype_permission"),
			patch.object(items, "get_single_delivery_note_item_batch", return_value=None),
			patch.object(items.returns, "get_remaining_returnable_quantity", return_value=3) as balance,
			patch.object(items.returns, "_round_return_request_qty", side_effect=lambda qty: round(qty, 3)),
		):
			self.assertEqual(items.populate_source_items(self.request), 2)
			self.assertEqual(
				[row.pickup_address for row in self.request.source_documents], ["Meru", "Nairobi"]
			)
			self.assertEqual([row.delivery_note_item for row in self.request.items], ["DN-1-ROW", "DN-2-ROW"])
			self.assertEqual([row.requested_return_qty for row in self.request.items], [3, 3])
			self.assertEqual(
				[row.source_document_type for row in self.request.items], ["Delivery Note", "Delivery Note"]
			)
			self.request.items[0].requested_return_qty = 1
			self.assertEqual(items.populate_source_items(self.request), 0)
			self.assertEqual(self.request.items[0].requested_return_qty, 1)
			self.assertEqual(len(self.request.invoice_references), 1)
			self.assertNotIn("SERVICE-ROW", [call.args[0] for call in balance.call_args_list])

	def test_service_only_invoice_or_cancelled_delivery_notes_cannot_supply_stock(self):
		self.invoice.items = [Row(item_code="SERVICE", delivery_note=None)]
		with self.assertRaisesRegex(ValueError, "no submitted Delivery Notes"):
			self.resolve()
		self.assertEqual(self.request.source_documents[0].document_type, "Sales Invoice")
		self.invoice.items = [Row(delivery_note="DN-1")]
		self.notes[0].docstatus = 2
		with self.assertRaisesRegex(ValueError, "no submitted Delivery Notes"):
			self.resolve()

	def test_other_customer_company_and_unreadable_notes_are_rejected(self):
		for field in ("customer", "company"):
			with self.subTest(field=field):
				self.notes[0].set(field, "Other")
				with self.assertRaisesRegex(ValueError, "another customer or company"):
					self.resolve()
				self.notes[0].set(field, "Customer" if field == "customer" else "Company")
		self.permission.side_effect = (
			lambda doc, permission: (_ for _ in ()).throw(frappe.PermissionError())
			if doc.name == "DN-2"
			else None
		)
		with self.assertRaises(frappe.PermissionError):
			self.resolve()

	def test_locking_rechecks_invoice_state_and_stocks_still_use_delivery_note_locks(self):
		self.resolve(lock=True)
		self.assertEqual(
			[call.args[:2] for call in self.framework.db.get_value.call_args_list],
			[("Sales Invoice", "SI-1"), ("Delivery Note", "DN-1"), ("Delivery Note", "DN-2")],
		)
		self.assertTrue(
			all(call.kwargs.get("for_update") for call in self.framework.db.get_value.call_args_list)
		)

	def test_invoice_cancelled_while_waiting_for_lock_is_not_expanded(self):
		self.invoice.reload = lambda: self.invoice.set("docstatus", 2)
		with self.assertRaisesRegex(ValueError, "invoice changed"):
			self.resolve(lock=True)

	def test_stock_updating_invoice_remains_the_physical_source(self):
		self.invoice.update_stock = 1
		self.assertEqual(self.resolve(), [self.invoice])
		self.assertEqual(self.request.invoice_references, [])
		self.assertFalse(self.framework.flags.mute_messages)

	def test_a_cancelled_historical_invoice_reference_does_not_block_valid_note_sources(self):
		self.resolve()
		self.invoice.docstatus = 2
		self.framework.throw.side_effect = lambda message, *args: (_ for _ in ()).throw(
			frappe.ValidationError(message)
		)
		self.assertEqual(self.resolve(), self.notes)
		self.assertEqual(self.request.invoice_references, [])

	def test_exhausted_delivery_notes_are_not_added_as_empty_required_sources(self):
		self.balance.side_effect = lambda row, exclude=None: 0 if row == "DN-1-ROW" else 3
		self.assertEqual(self.resolve(), [self.notes[1]])
		self.assertEqual(len(self.request.source_documents), 1)

	def test_service_lines_on_a_delivery_note_do_not_make_an_invoice_returnable(self):
		for note in self.notes:
			note.items = [Row(name=note.name + "-SERVICE", item_code="SERVICE")]
		with self.assertRaisesRegex(ValueError, "no remaining returnable stock"):
			self.resolve()

	def test_nonstock_invoice_selection_does_not_guess_a_consolidated_pickup_address(self):
		from vuna_transport.services.execution import return_pickup_address_service as address

		with (
			patch.object(address, "frappe", self.framework),
			patch.object(address, "require_doctype_permission"),
			patch.object(address, "require_document_permission"),
		):
			self.assertEqual(
				address.get_source_pickup_details("Sales Invoice", "SI-1", "Customer", "Company"),
				{"shipping_address": None, "pickup_address": None},
			)
