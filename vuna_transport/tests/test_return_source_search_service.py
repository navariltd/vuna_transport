"""Pickers use the same quantity authority as Get Items and paginate after filtering."""

import unittest
from unittest.mock import patch

import frappe

from vuna_transport.services.execution import return_source_search_service as service
from vuna_transport.tests.test_return_reference_service import Row


class TestReturnSourceSearch(unittest.TestCase):
	def setUp(self):
		self.framework = self.enterContext(patch.object(service, "frappe"))
		self.framework._dict = frappe._dict
		self.framework.flags.mute_messages = False
		self.framework.ValidationError = frappe.ValidationError
		self.framework.PermissionError = frappe.PermissionError
		self.framework.parse_json.side_effect = frappe.parse_json
		self.framework.throw.side_effect = ValueError
		self.permissions = self.enterContext(patch.object(service, "require_document_permission"))
		self.enterContext(patch.object(service, "require_company_access"))
		self.enterContext(patch.object(service, "require_doctype_permission"))
		self.names = ["FULL", "RESERVED", "PARTIAL", "UNRETURNED"]
		self.available = {"PARTIAL", "UNRETURNED"}
		self.framework.get_list.side_effect = lambda kind, **k: self.names[
			k["limit_start"] : k["limit_start"] + k["limit_page_length"]
		]
		self.framework.get_doc.side_effect = lambda kind, name: Row(
			doctype=kind, name=name, items=[Row(t_warehouse="Depot", transfer_qty=10)]
		)
		self.items = self.enterContext(
			patch.object(
				service,
				"_available_items",
				side_effect=lambda r, s: iter(
					[{"requested_return_qty": 1}] if s.name in self.available else []
				),
			)
		)

	def search(self, kind="Delivery Note", start=0, page_len=20, **filters):
		return service.get_return_source_query(
			kind,
			"",
			"name",
			start,
			page_len,
			{"company": "Company", "customer": "Customer", "warehouse": "Depot", **filters},
		)

	def test_exhausted_and_reserved_sources_are_hidden_but_partial_sources_remain(self):
		self.assertEqual(self.search(), [["PARTIAL"], ["UNRETURNED"]])
		conditions = self.framework.get_list.call_args.kwargs["filters"]
		self.assertIn(["company", "=", "Company"], conditions)
		self.assertIn(["customer", "=", "Customer"], conditions)
		self.assertIn(["is_return", "=", 0], conditions)

	def test_filtering_precedes_pagination_even_across_database_batches(self):
		self.names = [f"FULL-{idx}" for idx in range(30)] + ["PARTIAL", "UNRETURNED"]
		self.assertEqual(self.search(start=1, page_len=1), [["UNRETURNED"]])
		self.assertGreaterEqual(self.framework.get_list.call_count, 2)

	def test_current_draft_excludes_its_own_reservations_and_requires_permission(self):
		self.framework.get_doc.side_effect = (
			lambda kind, name: Row(name=name, docstatus=0, company="Company")
			if kind == "Return Request"
			else Row(doctype=kind, name=name, items=[])
		)
		self.search(return_request="RR-1")
		request = self.items.call_args.args[0]
		self.assertEqual(request.name, "RR-1")
		self.assertFalse(request.is_new())
		self.permissions.assert_called_once()

	def test_invoice_search_allows_delivery_backed_invoices_and_preserves_source_exclusions(self):
		self.search(kind="Sales Invoice", exclude_documents=["SI-1"])
		conditions = self.framework.get_list.call_args.kwargs["filters"]
		self.assertNotIn(["update_stock", "=", 1], conditions)
		self.assertIn(["name", "not in", ["SI-1"]], conditions)

	def test_invoice_picker_omits_missing_stock_or_unreadable_delivery_notes(self):
		def available(request, source):
			if source.name == "FULL":
				raise frappe.ValidationError("No delivered stock")
			if source.name == "RESERVED":
				raise frappe.PermissionError("No access to linked Delivery Note")
			return iter([{"requested_return_qty": 1}])

		self.items.side_effect = available
		self.assertEqual(self.search(kind="Sales Invoice"), [["PARTIAL"], ["UNRETURNED"]])
		self.assertFalse(self.framework.flags.mute_messages)

	def test_depot_search_checks_pickup_warehouse_and_remaining_items(self):
		original = self.framework.get_doc.side_effect
		self.framework.get_doc.side_effect = (
			lambda kind, name: Row(
				name=name, company="Company", disabled=0, is_group=0, warehouse_type="Stores"
			)
			if kind == "Warehouse"
			else original(kind, name)
		)
		self.assertEqual(self.search(kind="Stock Entry"), [["PARTIAL"], ["UNRETURNED"]])
		self.permissions.assert_called_once()
		self.assertIn(["add_to_transit", "=", 0], self.framework.get_list.call_args.kwargs["filters"])
