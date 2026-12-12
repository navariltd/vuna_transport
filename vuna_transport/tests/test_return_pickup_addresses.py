"""Pickup geography follows source vouchers, not an arbitrary request-wide address."""

from copy import deepcopy
from unittest import TestCase
from unittest.mock import patch

import frappe

from vuna_transport.services.execution import return_pickup_address_service as service
from vuna_transport.tests.test_return_reference_service import Row


class TestSourcePickupAddresses(TestCase):
	def setUp(self):
		self.framework = self.enterContext(patch.object(service, "frappe"))
		self.framework.throw.side_effect = lambda message, *a: (_ for _ in ()).throw(ValueError(message))
		self.enterContext(patch.object(service, "_", side_effect=lambda value: value))
		self.enterContext(patch.object(service, "require_document_permission"))
		self.enterContext(patch.object(service, "require_doctype_permission"))
		self.request = Row(
			name="RR",
			docstatus=0,
			return_context="Customer",
			customer="Customer",
			company="Company",
			source_documents=[
				Row(document_type="Delivery Note", source_document="DN1"),
				Row(document_type="Delivery Note", source_document="DN2"),
			],
			items=[
				Row(name="R1", source_document_type="Delivery Note", source_document="DN1"),
				Row(name="R2", source_document_type="Delivery Note", source_document="DN2"),
			],
			get_doc_before_save=lambda: None,
		)
		self.sources = [
			Row(
				doctype="Delivery Note", name="DN1", shipping_address_name="Meru", customer_address="Billing"
			),
			Row(
				doctype="Delivery Note", name="DN2", shipping_address_name="Kisii", customer_address="Billing"
			),
		]
		self.original_address_check = service.validate_customer_address
		self.address_check = self.enterContext(patch.object(service, "validate_customer_address"))

	def test_defaults_use_each_shipping_address_not_billing(self):
		service.refresh_source_addresses(self.request, self.sources)
		self.assertEqual([row.pickup_address for row in self.request.source_documents], ["Meru", "Kisii"])
		self.assertEqual(service.item_address(self.request, self.request.items[1]), "Kisii")
		self.assertFalse(service.missing_address(self.request))

	def test_explicit_pickup_override_is_preserved_but_shipping_snapshot_is_authoritative(self):
		self.request.source_documents[0].pickup_address = "Customer Hub"
		self.request.source_documents[0].shipping_address = "FORGED"
		service.refresh_source_addresses(self.request, self.sources)
		row = self.request.source_documents[0]
		self.assertEqual((row.shipping_address, row.pickup_address), ("Meru", "Customer Hub"))
		self.address_check.assert_any_call("Customer Hub", "Customer")

	def test_missing_shipping_requires_explicit_location_not_another_branch_or_billing(self):
		self.sources[1].shipping_address_name = None
		self.request.pickup_address = "Old Header"
		service.refresh_source_addresses(self.request, self.sources)
		self.request.docstatus = 1
		with patch(
			"vuna_transport.services.demand.delivery_method_service.source_uses_company_transport",
			return_value=True,
		):
			with self.assertRaisesRegex(ValueError, "each customer source"):
				service.validate_pickup_locations(self.request)

	def test_approved_pickup_location_cannot_be_changed_through_api(self):
		service.refresh_source_addresses(self.request, self.sources)
		previous = deepcopy(self.request)
		previous.docstatus = 1
		self.request.get_doc_before_save = lambda: previous
		self.request.source_documents[0].pickup_address = "Kisii"
		with self.assertRaisesRegex(ValueError, "cannot change after submission"):
			service.guard_approved_addresses(self.request)

	def test_unrelated_customer_address_is_rejected(self):
		self.framework.get_doc.return_value = Row(links=[Row(link_doctype="Customer", link_name="Other")])
		with self.assertRaisesRegex(ValueError, "linked to the Return Request customer"):
			self.original_address_check("Other Branch", "Customer")

	def test_approved_invoice_references_cannot_be_rewritten_through_api(self):
		self.request.invoice_references = [Row(sales_invoice="SI-1")]
		previous = deepcopy(self.request)
		previous.docstatus = 1
		self.request.get_doc_before_save = lambda: previous
		self.request.invoice_references = [Row(sales_invoice="OTHER-INVOICE")]
		with self.assertRaisesRegex(ValueError, "Approved invoice references cannot change"):
			service.guard_approved_addresses(self.request)

	def test_submitted_snapshot_does_not_follow_later_source_changes(self):
		service.refresh_source_addresses(self.request, self.sources)
		previous = deepcopy(self.request)
		previous.docstatus = 1
		self.request.get_doc_before_save = lambda: previous
		self.sources[0].shipping_address_name = "New Place"
		service.refresh_source_addresses(self.request, self.sources)
		self.assertEqual(self.request.source_documents[0].pickup_address, "Meru")

	def test_migration_preserves_approved_consolidated_pickup_and_defaults_drafts(self):
		parents = [
			frappe._dict(name="RR-OLD", docstatus=1, pickup_address="Approved Hub"),
			frappe._dict(name="RR-DRAFT", docstatus=0),
		]
		rows = [
			frappe._dict(name="S1", document_type="Delivery Note", source_document="DN1"),
			frappe._dict(name="S2", document_type="Delivery Note", source_document="DN2"),
		]
		self.framework.get_all.side_effect = [parents, rows, rows]
		self.framework.db.get_value.side_effect = (
			lambda kind, name, field: "Meru" if name == "DN1" else "Kisii"
		)
		service.backfill_source_addresses()
		calls = self.framework.db.set_value.call_args_list
		self.assertEqual(
			[call.args[2]["pickup_address"] for call in calls],
			["Approved Hub", "Approved Hub", "Meru", "Kisii"],
		)
		self.assertTrue(all(call.kwargs["update_modified"] is False for call in calls))

	def test_stock_entry_sources_do_not_keep_customer_addresses(self):
		self.request.return_context = "Depot"
		self.request.source_documents = [
			Row(
				document_type="Stock Entry",
				source_document="STE",
				shipping_address="Wrong",
				pickup_address="Wrong",
			)
		]
		service.refresh_source_addresses(self.request, [Row(doctype="Stock Entry")])
		self.assertIsNone(self.request.source_documents[0].pickup_address)

	def test_source_lookup_checks_document_party_status_and_shipping_only(self):
		source = Row(
			company="Company",
			customer="Customer",
			docstatus=1,
			is_return=0,
			shipping_address_name="Meru",
			customer_address="Billing",
		)
		self.framework.get_doc.return_value = source
		self.assertEqual(
			service.get_source_pickup_details("Delivery Note", "DN", "Customer", "Company")["pickup_address"],
			"Meru",
		)
		source.customer = "Other"
		with self.assertRaisesRegex(ValueError, "for this customer and company"):
			service.get_source_pickup_details("Delivery Note", "DN", "Customer", "Company")
