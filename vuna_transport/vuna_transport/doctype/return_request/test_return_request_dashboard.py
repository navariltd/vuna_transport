# Copyright (c) 2026, Yovuna Technologies Limited and contributors
# See license.txt

from types import SimpleNamespace
from unittest.mock import patch

import frappe
from frappe.desk import notifications
from frappe.tests import UnitTestCase

from vuna_transport.vuna_transport.doctype.return_request.return_request_dashboard import get_data


class TestReturnRequestDashboard(UnitTestCase):
	def test_generated_return_documents_are_available_as_connections(self):
		data = get_data()

		self.assertEqual(data["fieldname"], "vuna_return_request")
		self.assertEqual(data["internal_links"]["Delivery Note"], "return_stock_document")
		self.assertEqual(data["internal_links"]["Quality Inspection"], ["items", "quality_inspection"])
		self.assertEqual(data["internal_links"]["Sales Invoice"], "credit_note")
		self.assertEqual(data["internal_links"]["Sales Order"], "replacement_sales_order")
		self.assertEqual(data["internal_links"]["Payment Entry"], "refund_payment_entry")
		self.assertNotIn("Delivery Order", data["internal_links"])
		self.assertEqual(data["non_standard_fieldnames"]["Transport Demand"], "source_document")

	def test_pickup_proofs_use_the_reverse_link_not_only_the_original_header(self):
		data = get_data()
		self.assertNotIn("Proof of Delivery", data["internal_links"])
		self.assertEqual(data["non_standard_fieldnames"]["Proof of Delivery"], "return_request")

	def test_native_connections_count_original_and_multiple_pickups_for_this_request_only(self):
		proofs = [
			frappe._dict(name="ORIGINAL", return_request="RR-1"),
			frappe._dict(name="PICKUP-1", return_request="RR-1"),
			frappe._dict(name="PICKUP-2", return_request="RR-1"),
			frappe._dict(name="OTHER-PICKUP", return_request="RR-2"),
		]
		doc = SimpleNamespace(
			proof_of_delivery="ORIGINAL",
			meta=SimpleNamespace(custom=False, get_dashboard_data=lambda: frappe._dict(get_data())),
		)

		def query(doctype, filters, **kwargs):
			self.assertEqual(doctype, "Proof of Delivery")
			self.assertEqual(filters, {"return_request": "RR-1"})
			return [row for row in proofs if row.return_request == filters["return_request"]]

		with (
			patch.object(notifications.frappe, "get_lazy_doc", return_value=doc),
			patch.object(notifications.frappe, "get_all", side_effect=query),
			patch.object(notifications.frappe, "get_meta_module", return_value=SimpleNamespace()),
			patch.object(notifications, "get_child_doctypes_with_field", return_value=[]),
			patch.object(notifications, "get_filters_for", return_value=None),
		):
			result = notifications._get_linked_document_counts(
				"Return Request", "RR-1", ["Proof of Delivery"]
			)["count"]
			self.assertEqual(result["internal_links_found"], [])
			self.assertEqual(result["external_links_found"][0]["count"], 3)
			self.assertEqual(result["external_links_found"][0]["fieldname"], "return_request")
			# Manual requests have no originating rejection POD, but still show
			# every later collection. No header overwrite is needed.
			doc.proof_of_delivery = None
			proofs.pop(0)
			result = notifications._get_linked_document_counts(
				"Return Request", "RR-1", ["Proof of Delivery"]
			)["count"]
			self.assertEqual(result["external_links_found"][0]["count"], 2)
